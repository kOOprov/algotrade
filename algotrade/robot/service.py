"""Торговый робот (по образцу investRobot, но на данных из БД и с несколькими стратегиями).

Робот = стратегия + инструмент из watch-листа + таймфрейм + размер позиции в лотах.
На каждой закрытой свече (NOTIFY candle_closed от сборщика):
  1. берёт из БД последние ROBOT_LOOKBACK_BARS закрытых свечей;
  2. прогоняет стратегию (тот же файл, что и в бэктесте на странице) в отдельном
     процессе и получает желаемую позицию: лонг / нет позиции / шорт;
  3. сравнивает с текущей позицией и, если нужно, ставит рыночную заявку.

Режимы:
  signals — только сигналы в robot_signals (позиция — виртуальная);
  sandbox — заявки в песочнице T-Invest (TINVEST_ACCOUNT_ID — счёт песочницы);
  real    — заявки на боевом счёте; работает, только если ALLOW_REAL_TRADING=1 в .env.

Как и в investRobot: перед торговлей проверяется счёт (открыт, есть доступ),
состояние выставленных заявок опрашивается, пока они не исполнятся или не отклонятся.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from datetime import datetime, timezone

from .. import config, timeframes
from ..db.store import Listener, Store
from ..strategy.service import bars_for, load_strategy, run_strategy_process

log = logging.getLogger(__name__)
TARGET_NAMES = {1: "лонг", 0: "без позиции", -1: "шорт"}


class RobotService:
    def __init__(self, store: Store) -> None:
        self.store = store
        self.robots: dict[int, dict] = {}
        self.locks: dict[int, asyncio.Lock] = {}
        self.traders: dict[tuple[bool, str], object] = {}
        self.validated: dict[tuple[bool, str], str | None] = {}
        self.errors: dict[int, str] = {}
        self.runs = 0

    async def reload(self) -> None:
        self.robots = {r["id"]: dict(r) for r in await self.store.robots(enabled_only=True)}
        log.info("роботы: %d активных", len(self.robots))

    # ── счёт и заявки ───────────────────────────────────────────────────────
    async def _trader(self, robot: dict):
        from ..tinvest import TInvestTrader  # SDK нужен только для sandbox/real

        sandbox = robot["mode"] == "sandbox"
        account = robot["account_id"] or config.TINVEST_ACCOUNT_ID or ""
        key = (sandbox, account)
        if key not in self.traders:
            self.traders[key] = TInvestTrader(sandbox=sandbox, account_id=account)
        trader = self.traders[key]
        if key not in self.validated:
            try:
                await trader.validate_account()
                self.validated[key] = None
            except Exception as exc:  # noqa: BLE001
                self.validated[key] = str(exc)
        if self.validated[key]:
            raise RuntimeError(self.validated[key])
        return trader

    async def _virtual_position(self, robot: dict) -> int:
        rows = await self.store.signals(robot["id"], limit=1)
        return int(rows[0]["target"]) * int(robot["lots"]) if rows else 0

    # ── шаг робота на закрытой свече ────────────────────────────────────────
    async def on_closed(self, payload: str) -> None:
        items = json.loads(payload)
        for robot in list(self.robots.values()):
            for it in items:
                if it["i"] == robot["instrument_id"] and it["tf"] == robot["tf"]:
                    bar_ts = datetime.fromisoformat(it["t"])
                    asyncio.get_running_loop().create_task(self.step(robot, bar_ts))

    async def step(self, robot: dict, bar_ts: datetime) -> dict | None:
        lock = self.locks.setdefault(robot["id"], asyncio.Lock())
        async with lock:
            try:
                return await self._step(robot, bar_ts)
            except Exception as exc:  # noqa: BLE001
                self.errors[robot["id"]] = f"{datetime.now(timezone.utc):%H:%M:%S} {exc}"
                log.error("робот %s: %s", robot["name"], exc)
                await self.store.log_event("ERROR", f"робот «{robot['name']}»: {exc}")
                return None

    async def _step(self, robot: dict, bar_ts: datetime) -> dict | None:
        self.runs += 1
        tf = timeframes.get(robot["tf"])
        strategy = load_strategy(robot["strategy"])
        bars = await bars_for(self.store, robot["instrument_id"], tf.seconds, config.ROBOT_LOOKBACK_BARS,
                              end=tf.period_end(bar_ts))
        if not bars or bars[-1]["time"] != int(bar_ts.timestamp()):
            log.warning("робот %s: свеча %s ещё не в БД, пропуск", robot["name"], bar_ts)
            return None
        params = robot["params"] if isinstance(robot["params"], dict) else json.loads(robot["params"] or "{}")
        res = await run_strategy_process({
            "lang": strategy["lang"], "code": strategy["code"], "candles": bars, "tf": tf.seconds,
            "settings": {"allow_short": bool(robot["allow_short"])}, "params": params, "mode": "live",
        }, timeout=60)
        if res.get("error"):
            raise RuntimeError(f"стратегия {robot['strategy']}: {res['error']}")
        target = int(res["target"])
        if target < 0 and not robot["allow_short"]:
            target = 0
        mode, note = robot["mode"], None
        if mode == "real" and not config.ALLOW_REAL_TRADING:
            mode, note = "signals", "боевые заявки выключены (ALLOW_REAL_TRADING=0) — только сигнал"
        trader = None
        if mode in ("sandbox", "real"):
            trader = await self._trader(robot)
            position = await trader.position_lots(robot["uid"], int(robot["lot"] or 1))
        else:
            position = await self._virtual_position(robot)
        order_lots = target * int(robot["lots"]) - position
        if trader and order_lots and await self._has_open_orders(robot["id"]):
            note, order_lots = "есть неисполненная заявка — новая не ставится", 0
        signal_id = await self.store.add_signal(robot["id"], bar_ts, target, position, order_lots, res.get("last_close"), note)
        if signal_id is None:
            return None  # эта свеча уже обработана
        self.errors.pop(robot["id"], None)
        log.info("робот %s: %s %s → %s, позиция %d, заявка %+d лот.", robot["name"], robot["ticker"], bar_ts,
                 TARGET_NAMES[target], position, order_lots)
        if trader and order_lots:
            await self._place(robot, trader, signal_id, order_lots)
        return {"target": target, "position": position, "order_lots": order_lots}

    async def _has_open_orders(self, robot_id: int) -> bool:
        return any(o["robot_id"] == robot_id for o in await self.store.open_orders())

    async def _place(self, robot: dict, trader, signal_id: int, lots: int) -> None:
        client_id = uuid.uuid4()
        pk = await self.store.add_order(
            robot_id=robot["id"], signal_id=signal_id, broker_id=await self.store.broker_id("tinvest"),
            account_id=trader.account_id, sandbox=trader.sandbox, instrument_id=robot["instrument_id"],
            client_order_id=client_id, direction="buy" if lots > 0 else "sell", lots=abs(lots), status="new",
        )
        try:
            r = await trader.post_market_order(robot["uid"], lots, str(client_id))
        except Exception as exc:  # noqa: BLE001
            await self.store.update_order(pk, status="error", error=str(exc))
            raise
        await self.store.update_order(pk, order_id=r.order_id, status=r.status, lots_executed=r.lots_executed,
                                      executed_price=r.executed_price, total_amount=r.total_amount, commission=r.commission)
        log.info("робот %s: заявка %s %+d лот., статус %s", robot["name"], r.order_id, lots, r.status)

    async def poll_orders(self) -> None:
        """Как _check_trade_orders в investRobot: обновить состояние неисполненных заявок."""
        for o in await self.store.open_orders():
            key = (o["sandbox"], o["account_id"])
            trader = self.traders.get(key)
            if trader is None:
                continue
            try:
                r = await trader.order_state(o["order_id"])
            except Exception as exc:  # noqa: BLE001
                log.warning("состояние заявки %s: %s", o["order_id"], exc)
                continue
            if r.status != o["status"] or r.lots_executed != o["lots_executed"]:
                await self.store.update_order(o["id"], status=r.status, lots_executed=r.lots_executed,
                                              executed_price=r.executed_price, total_amount=r.total_amount, commission=r.commission)

    async def _poll_loop(self) -> None:
        while True:
            await asyncio.sleep(15)
            try:
                await self.poll_orders()
                await self.store.set_status("robot", {
                    "robots": len(self.robots), "runs": self.runs, "errors": {str(k): v for k, v in self.errors.items()},
                    "real_trading_allowed": config.ALLOW_REAL_TRADING,
                })
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                log.warning("робот: %s", exc)

    async def run(self) -> None:
        await self.reload()
        listener = Listener(self.store.dsn, {"candle_closed": self.on_closed, "robots": lambda _: self.reload()},
                            on_reconnect=self.reload)
        tasks = [asyncio.create_task(listener.run(), name="robot-listen"), asyncio.create_task(self._poll_loop(), name="robot-poll")]
        try:
            await asyncio.gather(*tasks)
        finally:
            for t in tasks:
                t.cancel()
            for trader in self.traders.values():
                try:
                    await trader.close()
                except Exception:  # noqa: BLE001
                    pass


async def robot_stats(store: Store, robot_id: int) -> dict:
    """Итоги робота по исполненным заявкам (как BalanceCalculator в investRobot)."""
    orders = [o for o in await store.orders(robot_id, limit=100_000) if o["lots_executed"]]
    cash = sum((o["total_amount"] or 0) * (1 if o["direction"] == "sell" else -1) for o in orders)
    fees = sum(o["commission"] or 0 for o in orders)
    lots = sum(o["lots_executed"] * (1 if o["direction"] == "buy" else -1) for o in orders)
    signals = await store.signals(robot_id, limit=100_000)
    last_price = signals[0]["price"] if signals else None
    robot = next((r for r in await store.robots() if r["id"] == robot_id), None)
    lot = int(robot["lot"] or 1) if robot else 1
    value = lots * lot * last_price if last_price is not None else 0.0
    return {
        "signals": len(signals),
        "orders_executed": len(orders),
        "position_lots": lots,
        "cash_flow": round(cash, 2),
        "commission": round(fees, 2),
        "position_value": round(value, 2),
        # total_order_amount у T-Invest уже включает комиссии, поэтому отдельно их не вычитаем
        "income": round(cash + value, 2),
    }
