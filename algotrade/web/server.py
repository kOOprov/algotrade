"""Веб-интерфейс: страница из TradingBot (графики TradingView Lightweight Charts,
индикаторы, редактор стратегий и бэктест) поверх данных из PostgreSQL.

Протокол страницы тот же, что в TradingBot (/ws, /history, /search, /backtest...),
но вместо источников котировок — БД: история берётся из таблицы candles, живые
свечи — из NOTIFY candle_live сборщика, watch-лист — из таблицы watchlist.
Добавлено: состояние сбора данных (/status) и роботы (/robots).
"""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import time
import webbrowser
from collections import deque
from datetime import datetime, timedelta, timezone
from pathlib import Path

from aiohttp import WSMsgType, web

from .. import config, settings, timeframes
from ..db.store import Listener, Store
from ..models import MarketSource
from ..status import full_status
from ..strategy import service as strategies

log = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).parent / "static"
SOURCE_ID = "tinvest"
HUB = web.AppKey("hub", object)


def fmt_price(x: float | None) -> str | None:
    if x is None:
        return None
    return f"{x:.6f}".rstrip("0").rstrip(".")


def logo_urls(row) -> list[str]:
    urls = []
    if row["logo_name"]:
        urls.append(f"https://invest-brands.cdn-tinkoff.ru/{row['logo_name'].rsplit('.', 1)[0]}x160.png")
    if row["isin"]:
        urls.append(f"https://invest-brands.cdn-tinkoff.ru/{row['isin']}x160.png")
    return urls


class _BroadcastLog(logging.Handler):
    """Предупреждения этого процесса — внизу страницы."""

    def __init__(self, hub: "Hub") -> None:
        super().__init__(level=logging.WARNING)
        self.hub = hub

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.hub.log_event({"level": record.levelname, "msg": record.getMessage(), "ts": record.created})
        except RuntimeError:
            pass


class Hub:
    def __init__(self, store: Store, source: MarketSource | None, flush_every: float = 0.15) -> None:
        self.store = store
        self.source = source
        self.base_tf = timeframes.configured(config.TIMEFRAMES)[0]
        self.flush_every = flush_every
        self.watch: list[dict] = []
        self.by_id: dict[int, dict] = {}
        self.series: dict[str, dict] = {}
        self.clients: set[web.WebSocketResponse] = set()
        self.logs: deque[dict] = deque(maxlen=50)
        self._pending: dict[tuple[str, int], dict] = {}

    # ── состояние из БД ─────────────────────────────────────────────────────
    async def load(self) -> None:
        rows = await self.store.watchlist()
        self.watch = [
            {"source": SOURCE_ID, "symbol": f"{r['ticker']}_{r['class_code']}", "name": r["name"], "currency": r["currency"],
             "exchange": r["exchange"], "type": r["instrument_type"], "id": r["id"]}
            for r in rows
        ]
        self.by_id = {e["id"]: e for e in self.watch}
        ids = list(self.by_id)
        series: dict[str, dict] = {}
        if ids:
            live = {r["instrument_id"]: r for r in await self.store.live(self.base_tf.code)}
            last = await self.store.last_candles(ids, self.base_tf.code)
            day_start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
            prev_tf = "1d" if "1d" in config.TIMEFRAMES else self.base_tf.code
            prev = await self.store.prev_closes(ids, prev_tf, day_start)
            for iid, e in self.by_id.items():
                r = live.get(iid) or last.get(iid)
                if r is None:
                    continue
                key = f"{SOURCE_ID}:{e['symbol']}"
                lt = r["last_trade_ts"] if "last_trade_ts" in r.keys() and r["last_trade_ts"] else r["ts"]
                series[key] = {
                    "key": key,
                    "candle": {"time": int(r["ts"].timestamp()), "open": r["open"], "high": r["high"], "low": r["low"],
                               "close": r["close"], "volume": r["volume"]},
                    "last": {"price": fmt_price(r["close"]), "ts": lt.isoformat(), "currency": e["currency"]},
                    "first": prev.get(iid, r["open"]),
                }
        self.series = series

    async def resync(self) -> None:
        await self.load()
        await self._broadcast(json.dumps(self._init_msg()))

    def _init_msg(self) -> dict:
        return {"type": "init", "watchlist": self.watch, "series": list(self.series.values()), "logs": list(self.logs)}

    # ── уведомления сборщика ────────────────────────────────────────────────
    def on_live(self, payload: str) -> None:
        for it in json.loads(payload):
            e = self.by_id.get(it["i"])
            if e is None:
                continue
            key = f"{SOURCE_ID}:{e['symbol']}"
            candle = {"time": it["t"], "open": it["o"], "high": it["h"], "low": it["l"], "close": it["c"], "volume": it["v"]}
            ts = datetime.fromtimestamp(it["lt"] or it["t"], tz=timezone.utc).isoformat()
            last = {"price": fmt_price(it["c"]), "ts": ts, "currency": e["currency"]}
            s = self.series.setdefault(key, {"key": key, "first": it["o"]})
            s["candle"], s["last"] = candle, last
            self._pending[(key, it["t"])] = {"key": key, "candle": candle, "last": last}

    async def on_watchlist(self, _payload: str = "") -> None:
        await self.load()
        await self._broadcast(json.dumps({"type": "watchlist", "items": self.watch}))

    async def on_settings(self, changed: set[str]) -> None:
        """Настройки изменили: при смене таймфреймов страницы перечитывают /config."""
        if "TIMEFRAMES" in changed:
            self.base_tf = timeframes.configured(config.TIMEFRAMES)[0]
            await self.load()
        await self._broadcast(json.dumps({"type": "settings", "changed": sorted(changed)}))

    def on_service_log(self, payload: str) -> None:
        self.log_event(json.loads(payload))

    def log_event(self, item: dict) -> None:
        self.logs.append(item)
        if self.clients:
            asyncio.get_running_loop().create_task(self._broadcast(json.dumps({"type": "log", "item": item})))

    async def flusher(self) -> None:
        while True:
            await asyncio.sleep(self.flush_every)
            if self._pending:
                items, self._pending = list(self._pending.values()), {}
                await self._broadcast(json.dumps({"type": "batch", "items": items}))

    async def _broadcast(self, data: str) -> None:
        for ws in list(self.clients):
            try:
                await ws.send_str(data)
            except (ConnectionError, RuntimeError):
                self.clients.discard(ws)

    # ── изменения watch-листа со страницы ───────────────────────────────────
    async def add(self, items: list[dict]) -> str | None:
        if self.source is None:
            return "источник T-Invest не настроен (TINVEST_TOKEN)"
        ids, errors = [], []
        for it in items:
            try:
                info = await self.source.resolve(it["symbol"])
                ids.append(await self.store.upsert_instrument(info))
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{it['symbol']}: {exc}")
        if ids:
            await self.store.watch_add(ids)
        return "; ".join(errors) or None

    async def remove(self, keys: list[str]) -> None:
        ids = []
        for key in keys:
            row = await self.store.instrument(symbol=key.partition(":")[2])
            if row:
                ids.append(row["id"])
        await self.store.watch_remove(ids)

    async def ws_handler(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse(heartbeat=30, max_msg_size=8 * 1024 * 1024, compress=False)
        await ws.prepare(request)
        await ws.send_str(json.dumps(self._init_msg()))
        self.clients.add(ws)
        try:
            async for msg in ws:
                if msg.type is WSMsgType.ERROR:
                    break
                if msg.type is not WSMsgType.TEXT:
                    continue
                cmd = json.loads(msg.data)
                error = None
                if cmd.get("type") == "add":
                    error = await self.add(cmd["items"])
                elif cmd.get("type") == "remove":
                    await self.remove(cmd["keys"])
                if error:
                    await ws.send_str(json.dumps({"type": "error", "msg": error}))
        finally:
            self.clients.discard(ws)
        return ws


def _json(data, status: int = 200) -> web.Response:
    return web.json_response(data, status=status, dumps=lambda d: json.dumps(d, default=str, ensure_ascii=False))


LOOPBACK = {"127.0.0.1", "::1", "localhost"}
COOKIE = "algotrade_token"


@web.middleware
async def remote_auth(request: web.Request, handler):
    """С этого компьютера — без пароля. С других — только с токеном из API_TOKENS:
    один раз открыть http://адрес:порт/?token=..., дальше токен хранится в cookie."""
    if request.remote in LOOPBACK:
        return await handler(request)
    token = request.query.get("token") or request.cookies.get(COOKIE)
    if not config.API_TOKENS or not any(hmac.compare_digest(token or "", t) for t in config.API_TOKENS):
        return web.Response(status=401, text="401: откройте страницу как /?token=<токен из API_TOKENS>")
    response = await handler(request)
    if request.query.get("token") and not response.prepared:
        response.set_cookie(COOKIE, token, httponly=True, samesite="Strict", max_age=30 * 86400)
    return response


def create_app(store: Store, source: MarketSource | None) -> web.Application:
    hub = Hub(store, source)
    app = web.Application(client_max_size=8 * 1024 * 1024, middlewares=[remote_auth])
    app[HUB] = hub

    async def guarded(coro, empty: dict) -> web.Response:
        try:
            return _json(await coro)
        except Exception as exc:  # noqa: BLE001 — причину видно на странице, сервер живёт дальше
            log.warning("%s", exc)
            return _json({**empty, "error": f"{exc}"})

    async def instrument_of(key: str):
        row = await store.instrument(symbol=key.partition(":")[2])
        if row is None:
            raise ValueError(f"инструмент {key} не найден в БД")
        return row

    async def index(_):
        return web.FileResponse(STATIC_DIR / "index.html", headers={"Cache-Control": "no-cache"})

    async def page_config(_):
        tfs = timeframes.chart_timeframes(config.TIMEFRAMES)
        return _json({"timeframes": [[t.label, t.seconds] for t in tfs], "collected": config.TIMEFRAMES,
                      "collected_seconds": [t.seconds for t in timeframes.configured(config.TIMEFRAMES)],
                      "base": hub.base_tf.seconds, "source": config.DATA_SOURCE})

    async def history(request: web.Request):
        """GET /history?key=tinvest:SBER_TQBR&tf=3600&before=<unix> — свечи базового таймфрейма старше before."""
        q = request.query
        tf = int(q.get("tf", 60))
        before = int(q.get("before") or time.time() + 1)

        async def run():
            row = await instrument_of(q.get("key", ""))
            base = timeframes.pick_base(tf, config.TIMEFRAMES)
            if base is None:
                return {"candles": [], "done": True, "unsupported": True}
            ratio = max(1, tf // base.seconds)
            limit = min(max(600, 300 * ratio), 20_000)
            end = datetime.fromtimestamp(before, tz=timezone.utc)
            rows = await store.candles(row["id"], base.code, end=end, limit=limit, newest=True)
            candles = [{"time": int(r["ts"].timestamp()), "open": r["open"], "high": r["high"], "low": r["low"],
                        "close": r["close"], "volume": r["volume"]} for r in rows]
            if end > datetime.now(timezone.utc) - timedelta(minutes=1):  # первая страница — с текущей свечой
                live = await store.pool.fetchrow("SELECT * FROM candles_live WHERE instrument_id = $1 AND tf = $2", row["id"], base.code)
                if live and (not candles or int(live["ts"].timestamp()) > candles[-1]["time"]):
                    candles.append({"time": int(live["ts"].timestamp()), "open": live["open"], "high": live["high"],
                                    "low": live["low"], "close": live["close"], "volume": live["volume"]})
            return {"candles": candles, "base": base.seconds, "done": len(rows) < limit, "source": SOURCE_ID}

        return await guarded(run(), {"candles": [], "done": True})

    async def live(_):
        return _json({"candles": []})  # текущая свеча приходит вместе с историей

    async def sources(_):
        ready = source is not None
        return _json({"items": [{
            "id": SOURCE_ID, "title": "Т-Инвестиции", "group": "Брокеры", "ready": ready, "need": "TINVEST_TOKEN",
            "note": "Мосбиржа и СПБ Биржа, реальное время" + (" (синтетика)" if config.DATA_SOURCE == "fake" else ""),
            "presets": [{"id": "starter", "title": f"Стартовый список ({len(config.INITIAL_WATCHLIST)})"},
                        {"id": "shares", "title": "Все акции TQBR"}, {"id": "etfs", "title": "Все фонды TQTF"}],
        }], "us_tickers": []})

    async def search(request: web.Request):
        async def run():
            if source is None:
                raise RuntimeError("источник не настроен")
            return {"items": await source.find(request.query.get("q", ""))}

        return await guarded(run(), {"items": []})

    async def preset(request: web.Request):
        async def run():
            pid = request.query.get("id", "")
            if pid == "starter":
                return {"symbols": list(config.INITIAL_WATCHLIST)}
            if source is None:
                raise RuntimeError("источник не настроен")
            kind, cls = {"shares": ("shares", "TQBR"), "etfs": ("etfs", "TQTF")}[pid]
            return {"symbols": [i["symbol"] for i in await source.listing(kind) if i["class_code"] == cls and i["tradable"]]}

        return await guarded(run(), {"symbols": []})

    async def alternatives(_):
        return _json({"items": []})

    async def logos(request: web.Request):
        items = (await request.json()).get("items", [])[:2000]
        out = {}
        for it in items:
            row = await store.instrument(symbol=it.get("symbol", ""))
            out[f"{it.get('source')}:{it.get('symbol')}"] = {"urls": logo_urls(row) if row else [], "kind": "stock"}
        return _json({"logos": out})

    async def backtest(request: web.Request):
        job = await request.json()
        tf = int(job.get("tf") or 3600)
        count = max(50, min(int(job.get("bars") or 2000), 20000))

        async def run():
            started = time.time()
            row = await instrument_of(job.get("key", ""))
            candles = await strategies.bars_for(store, row["id"], tf, count, tz_shift=int(job.get("tz_shift") or 0))
            if len(candles) < 2:
                return {"error": "в БД пока нет истории для бэктеста — дождитесь догрузки"}
            payload = {k: job.get(k) for k in ("lang", "code", "settings", "params")}
            payload.update({"candles": candles, "tf": tf})
            report = await strategies.run_strategy_process(payload)
            report["elapsed"] = round(time.time() - started, 2)
            report["candles"] = candles
            report["data_source"] = "PostgreSQL"
            return report

        return await guarded(run(), {})

    async def strategies_list(_):
        return _json({"items": strategies.list_strategies()})

    async def strategies_save(request: web.Request):
        data = await request.json()
        try:
            return _json({"name": strategies.save_strategy(data.get("name", ""), data.get("lang"), data.get("code", ""))})
        except ValueError as exc:
            return _json({"error": str(exc)}, status=400)

    async def strategies_delete(request: web.Request):
        strategies.delete_strategy(request.query.get("name", ""))
        return _json({"ok": True})

    async def status(_):
        return await guarded(full_status(store), {})

    async def settings_get(_):
        return _json(settings.describe())

    async def settings_save(request: web.Request):
        data = await request.json()
        try:
            return _json(await settings.save(store, data.get("values") or {}))
        except ValueError as exc:
            return _json({"error": str(exc)}, status=400)

    async def robots_list(_):
        rows = await store.robots()
        return _json({"items": [{**dict(r), "params": json.loads(r["params"]) if isinstance(r["params"], str) else r["params"],
                                 "last_signal": json.loads(r["last_signal"]) if r["last_signal"] else None} for r in rows]})

    async def robots_create(request: web.Request):
        data = await request.json()

        async def run():
            row = await instrument_of(data.get("key", ""))
            tf = data.get("tf")
            tf_code = timeframes.BY_SECONDS[int(tf)].code if str(tf).isdigit() else str(tf)
            if tf_code not in config.TIMEFRAMES:
                raise ValueError(f"робот работает на собираемом таймфрейме: {', '.join(config.TIMEFRAMES)}")
            strategies.load_strategy(data.get("strategy", ""))  # проверка, что файл есть
            mode = data.get("mode") or "signals"
            if mode not in ("signals", "sandbox", "real"):
                raise ValueError("режим: signals, sandbox или real")
            rid = await store.add_robot(
                name=data.get("name") or f"{data['strategy']} {row['ticker']} {tf_code}", instrument_id=row["id"], tf=tf_code,
                strategy=strategies.safe_name(data["strategy"]), params=data.get("params") or {}, lots=int(data.get("lots") or 1),
                allow_short=bool(data.get("allow_short")), mode=mode, account_id=data.get("account_id") or None,
            )
            return {"id": rid}

        return await guarded(run(), {})

    async def robots_update(request: web.Request):
        await store.update_robot(int(request.match_info["id"]), **(await request.json()))
        return _json({"ok": True})

    async def robots_delete(request: web.Request):
        await store.delete_robot(int(request.match_info["id"]))
        return _json({"ok": True})

    async def robot_signals(request: web.Request):
        rid = int(request.match_info["id"])
        return _json({"signals": [dict(r) for r in await store.signals(rid, 50)], "orders": [dict(r) for r in await store.orders(rid, 50)]})

    async def background(app: web.Application):
        handler = _BroadcastLog(hub)
        logging.getLogger().addHandler(handler)
        await hub.load()
        settings.subscribe(hub.on_settings)
        listener = Listener(store.dsn, {"candle_live": hub.on_live, "watchlist": hub.on_watchlist,
                                        "service_log": hub.on_service_log}, on_reconnect=hub.resync)
        tasks = [asyncio.create_task(hub.flusher()), asyncio.create_task(listener.run())]
        yield
        logging.getLogger().removeHandler(handler)
        settings.unsubscribe(hub.on_settings)
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for ws in list(hub.clients):
            await ws.close()

    r = app.router
    r.add_get("/", index)
    r.add_get("/ws", hub.ws_handler)
    r.add_get("/config", page_config)
    r.add_get("/history", history)
    r.add_get("/live", live)
    r.add_get("/sources", sources)
    r.add_get("/search", search)
    r.add_get("/preset", preset)
    r.add_get("/alternatives", alternatives)
    r.add_post("/logos", logos)
    r.add_post("/backtest", backtest)
    r.add_get("/strategies", strategies_list)
    r.add_post("/strategies", strategies_save)
    r.add_delete("/strategies", strategies_delete)
    r.add_get("/status", status)
    r.add_get("/settings", settings_get)
    r.add_post("/settings", settings_save)
    r.add_get("/robots", robots_list)
    r.add_post("/robots", robots_create)
    r.add_patch("/robots/{id}", robots_update)
    r.add_delete("/robots/{id}", robots_delete)
    r.add_get("/robots/{id}/signals", robot_signals)
    r.add_static("/static/", STATIC_DIR, append_version=True)
    app.cleanup_ctx.append(background)
    return app


async def start_web(store: Store, source: MarketSource | None, *, host: str, port: int, open_browser: bool = False) -> web.AppRunner:
    runner = web.AppRunner(create_app(store, source), access_log=None)
    await runner.setup()
    await web.TCPSite(runner, host, port).start()
    url = f"http://{'127.0.0.1' if host in ('0.0.0.0', '') else host}:{port}/"
    log.info("интерфейс: %s", url)
    if open_browser:
        webbrowser.open(url)
    return runner
