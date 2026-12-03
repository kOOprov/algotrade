"""Командная строка проекта.

    python -m algotrade initdb                  создать таблицы и залить стартовый watch-лист
    python -m algotrade run                     сборщик + интерфейс + API данных + робот
    python -m algotrade run --only collector    только сборщик (или web, api, robot — через запятую)
    python -m algotrade watch list|add|remove SBER_TQBR ...
    python -m algotrade status                  сколько истории сверено, последние свечи
    python -m algotrade export --symbols SBER,GAZP --tf 1m --start 2024-01-01
    python -m algotrade backtest --strategy sma_trend --symbol SBER --tf 1h
    python -m algotrade robot list|add|enable|disable|delete|stats|step ...
    python -m algotrade sandbox open|accounts
    python -m algotrade token                   сгенерировать токен для API_TOKENS
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import secrets
import sys
from datetime import datetime, timezone
from pathlib import Path

from . import config, settings, timeframes
from .db.store import Listener, Store

log = logging.getLogger("algotrade")
COMPONENTS = ("collector", "web", "api", "robot")


def setup_logging(verbose: bool, to_file: bool = False) -> None:
    from logging.handlers import RotatingFileHandler

    handlers: list[logging.Handler] = []
    if sys.stderr is not None:  # под pythonw.exe (автозапуск) консоли нет
        handlers.append(logging.StreamHandler())
    if to_file:
        logs = config.PROJECT_DIR / "logs"
        logs.mkdir(exist_ok=True)
        fh = RotatingFileHandler(logs / "algotrade.log", maxBytes=10_000_000, backupCount=5, encoding="utf-8")
        fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s"))
        handlers.append(fh)
    logging.basicConfig(level=logging.DEBUG if verbose else logging.INFO, handlers=handlers or [logging.NullHandler()],
                        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s", datefmt="%H:%M:%S")
    for noisy in ("asyncio", "grpc", "aiohttp.access", "t_tech"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


async def connect() -> Store:
    """Подключение к БД; заодно настройки, изменённые в интерфейсе, записываются в config."""
    try:
        store = await Store.connect(config.PG_DSN)
    except Exception as exc:  # noqa: BLE001
        raise SystemExit(f"нет подключения к PostgreSQL ({config.PG_DSN.split('@')[-1]}): {exc}\n"
                         "Проверьте, что сервер запущен и PG_DSN в .env верный (см. README).") from exc
    await settings.reload(store)
    return store


def make_source(required: bool = True):
    from .fake import make_source as _make

    try:
        return _make()
    except RuntimeError as exc:
        if required:
            raise SystemExit(str(exc)) from exc
        log.warning("%s — поиск и добавление активов в интерфейсе недоступны", exc)
        return None


# ── команды ─────────────────────────────────────────────────────────────────
async def cmd_initdb(args) -> None:
    store = await connect()
    try:
        await store.apply_schema()
        print("схема БД применена")
        if args.no_seed:
            return
        if await store.watchlist():
            print("watch-лист уже не пуст — стартовый список не заливаю")
            return
        await _watch_add(store, config.INITIAL_WATCHLIST)
    finally:
        await store.close()


async def _watch_add(store: Store, symbols: list[str]) -> None:
    source = make_source()
    await source.start()
    ids = []
    try:
        for sym in symbols:
            try:
                info = await source.resolve(sym)
            except Exception as exc:  # noqa: BLE001
                print(f"  {sym}: {exc}")
                continue
            ids.append(await store.upsert_instrument(info))
            print(f"  {info.symbol:<14} {info.name} · {info.exchange} · лот {info.lot}")
    finally:
        await source.close()
    added = await store.watch_add(ids)
    print(f"в watch-лист добавлено: {added}")


async def cmd_watch(args) -> None:
    store = await connect()
    try:
        if args.action == "list":
            rows = await store.watchlist()
            for r in rows:
                print(f"{r['ticker']}_{r['class_code']:<10} {r['name'] or '':<40} {r['exchange']:<7} {r['broker']}  uid={r['uid']}")
            print(f"всего: {len(rows)}")
        elif args.action == "add":
            await _watch_add(store, args.symbols)
        elif args.action == "remove":
            ids = []
            for s in args.symbols:
                row = await store.instrument(symbol=s)
                if row is None:
                    print(f"  {s}: нет в БД")
                else:
                    ids.append(row["id"])
            print(f"убрано из watch-листа: {await store.watch_remove(ids)} (свечи в БД остаются)")
    finally:
        await store.close()


async def cmd_status(args) -> None:
    from .status import full_status

    store = await connect()
    try:
        st = await full_status(store)
    finally:
        await store.close()
    if args.json:
        print(json.dumps(st, ensure_ascii=False, indent=2, default=str))
        return
    for name, s in st["services"].items():
        print(f"[{name}] {'работает' if s['alive'] else 'не отвечает'} (обновлено {s['updated_at'][:19]})")
        if name == "collector":
            for sh in s.get("streams", []):
                print(f"  стрим {sh['n']}: подписок {sh['subscriptions']}, {'на связи' if sh['connected'] else 'нет связи'},"
                      f" переподключений {sh['reconnects']}, последнее сообщение {str(sh['last_message'])[:19]}")
            b = s.get("backfill", {})
            print(f"  догрузка: в очереди {b.get('queued')} {b.get('queued_by_reason')}, запросов {b.get('requests')},"
                  f" записано свечей {b.get('candles_written')}, ошибок {b.get('errors')}")
            if b.get("last_error"):
                print(f"  последняя ошибка: {b['last_error']}")
    print(f"\n{'инструмент':<14} {'ТФ':<4} {'сверено':>16} {'свечей':>10}  последняя свеча (UTC)")
    for c in st["coverage"]:
        last = (c["last_candle"] or "—")[:16].replace("T", " ")
        print(f"{c['symbol']:<14} {c['tf']:<4} {c['chunks_done']:>6}/{c['chunks_expected']:<6}{c['pct']:>5.1f}% {c['candles']:>10}  {last}")


async def cmd_export(args) -> None:
    import pyarrow.parquet as pq

    from .web.dataapi import SCHEMA, iter_batches, parse_time, resolve_symbols

    store = await connect()
    try:
        insts = await resolve_symbols(store, args.symbols) if args.symbols else await store.watchlist()
        out = Path(args.out)
        for tf in args.tf.split(","):
            timeframes.get(tf)
            folder = out / f"tf={tf}"
            folder.mkdir(parents=True, exist_ok=True)
            for inst in insts:
                path = folder / f"{inst['ticker']}_{inst['class_code']}.parquet"
                writer, rows = pq.ParquetWriter(path, SCHEMA, compression="zstd"), 0
                async for b in iter_batches(store, [inst], tf, parse_time(args.start), parse_time(args.end), False):
                    writer.write_batch(b)
                    rows += b.num_rows
                writer.close()
                print(f"{path}: {rows} строк")
    finally:
        await store.close()


async def cmd_backtest(args) -> None:
    from .strategy.service import bars_for, load_strategy, run_strategy_process

    store = await connect()
    try:
        row = await store.instrument(symbol=args.symbol)
        if row is None:
            raise SystemExit(f"{args.symbol}: нет в БД")
        tf = timeframes.get(args.tf)
        strat = load_strategy(args.strategy)
        bars = await bars_for(store, row["id"], tf.seconds, args.bars)
    finally:
        await store.close()
    if len(bars) < 2:
        raise SystemExit("в БД мало свечей для бэктеста — дождитесь догрузки истории")
    res = await run_strategy_process({"lang": strat["lang"], "code": strat["code"], "candles": bars, "tf": tf.seconds,
                                      "settings": {"allow_short": args.short}, "params": json.loads(args.params or "{}")})
    if res.get("error"):
        raise SystemExit(f"ошибка стратегии: {res['error']} (строка {res.get('line')})")
    fmt = lambda t: datetime.fromtimestamp(t, tz=timezone.utc).strftime("%Y-%m-%d %H:%M")  # noqa: E731
    print(f"{strat['name']} · {row['ticker']} {tf.code} · {res['bars']} баров ({fmt(res['from'])} — {fmt(res['to'])} UTC)")
    for k, v in res["metrics"].items():
        print(f"  {k:<18} {v if v is None else round(v, 3)}")


async def cmd_robot(args) -> None:
    from .robot.service import RobotService, robot_stats

    store = await connect()
    try:
        if args.action == "list":
            for r in await store.robots():
                sig = json.loads(r["last_signal"]) if r["last_signal"] else None
                print(f"#{r['id']} {r['name']}: {r['strategy']} {r['ticker']} {r['tf']} лотов {r['lots']} режим {r['mode']}"
                      f" {'вкл' if r['enabled'] else 'выкл'}" + (f" · сигнал {sig['target']} на {sig['bar_ts'][:16]}" if sig else ""))
        elif args.action == "add":
            row = await store.instrument(symbol=args.symbol)
            if row is None:
                raise SystemExit(f"{args.symbol}: нет в БД — сначала `watch add`")
            if args.tf not in config.TIMEFRAMES:
                raise SystemExit(f"робот работает на собираемом таймфрейме: {config.TIMEFRAMES}")
            from .strategy.service import load_strategy

            load_strategy(args.strategy)
            rid = await store.add_robot(name=args.name or f"{args.strategy} {row['ticker']} {args.tf}", instrument_id=row["id"],
                                        tf=args.tf, strategy=args.strategy, params=json.loads(args.params or "{}"),
                                        lots=args.lots, allow_short=args.short, mode=args.mode, account_id=args.account)
            print(f"робот #{rid} создан (режим {args.mode})")
        elif args.action in ("enable", "disable"):
            await store.update_robot(args.id, enabled=args.action == "enable")
        elif args.action == "delete":
            await store.delete_robot(args.id)
        elif args.action == "stats":
            print(json.dumps(await robot_stats(store, args.id), ensure_ascii=False, indent=2))
        elif args.action == "step":  # посчитать сигнал на последней закрытой свече (проверка без ожидания)
            robot = next((dict(r) for r in await store.robots() if r["id"] == args.id), None)
            if robot is None:
                raise SystemExit(f"робота #{args.id} нет")
            last = await store.last_candle_ts(robot["instrument_id"], robot["tf"])
            if last is None:
                raise SystemExit("в БД нет свечей этого таймфрейма")
            svc = RobotService(store)
            print(await svc.step(robot, last) or "сигнал на этой свече уже был или не посчитан (см. лог)")
            for t in svc.traders.values():
                await t.close()
    finally:
        await store.close()


async def cmd_sandbox(args) -> None:
    from .tinvest import TInvestTrader

    trader = TInvestTrader(sandbox=args.action != "real-accounts")
    try:
        if args.action == "open":
            acc = await trader.open_sandbox_account(args.rub)
            print(f"счёт песочницы: {acc} (пополнен на {args.rub:,.0f} ₽). Впишите в .env: TINVEST_ACCOUNT_ID={acc}")
        else:
            for a in await trader.accounts():
                print(a)
    finally:
        await trader.close()


async def cmd_run(args) -> None:
    only = set(args.only.split(",")) if args.only else set(COMPONENTS)
    if unknown := only - set(COMPONENTS):
        raise SystemExit(f"неизвестные компоненты: {unknown}; доступны: {COMPONENTS}")
    store = await connect()
    await store.apply_schema()
    await settings.reload(store)
    # настройки из интерфейса: каждое сохранение (NOTIFY settings) сразу применяется в этом процессе
    settings_listener = Listener(store.dsn, {"settings": lambda _: settings.reload(store)},
                                 on_reconnect=lambda: settings.reload(store))
    tasks, runners, sources = [], [], []
    tasks.append(asyncio.create_task(settings_listener.run(), name="settings"))
    try:
        if "collector" in only:
            from .collector.service import Collector

            src = make_source()
            sources.append(src)
            tasks.append(asyncio.create_task(Collector(store, src).run(), name="collector"))
        if "web" in only:
            from .web.server import start_web

            web_src = make_source(required=False)
            if web_src is not None:
                sources.append(web_src)
            runners.append(await start_web(store, web_src, host=config.WEB_HOST, port=config.WEB_PORT, open_browser=args.open))
        if "api" in only:
            from .web.dataapi import start_api

            runners.append(await start_api(store, host=config.API_HOST, port=config.API_PORT))
        if "robot" in only:
            from .robot.service import RobotService

            tasks.append(asyncio.create_task(RobotService(store).run(), name="robot"))
        log.info("запущено: %s. Остановка — Ctrl+C", ", ".join(c for c in COMPONENTS if c in only))
        if tasks:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_EXCEPTION)
            for t in done:
                if t.exception():
                    raise t.exception()
        else:
            await asyncio.Event().wait()
    finally:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for r in runners:
            await r.cleanup()
        for s in sources:
            try:
                await s.close()
            except Exception:  # noqa: BLE001
                pass
        await store.close()


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="python -m algotrade", description="Алготрейдинг на T-Invest: сбор данных, интерфейс, API, робот")
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("initdb", help="создать таблицы и залить стартовый watch-лист")
    s.add_argument("--no-seed", action="store_true")
    s.set_defaults(fn=cmd_initdb)

    s = sub.add_parser("run", help="запустить сервисы")
    s.add_argument("--only", help="collector,web,api,robot (по умолчанию все)")
    s.add_argument("--open", action="store_true", help="открыть интерфейс в браузере")
    s.set_defaults(fn=cmd_run)

    s = sub.add_parser("watch", help="watch-лист")
    s.add_argument("action", choices=["list", "add", "remove"])
    s.add_argument("symbols", nargs="*", help="SBER_TQBR GAZP_TQBR ...")
    s.set_defaults(fn=cmd_watch)

    s = sub.add_parser("status", help="состояние сбора данных")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_status)

    s = sub.add_parser("export", help="выгрузить свечи из БД в Parquet")
    s.add_argument("--symbols", help="SBER_TQBR,GAZP (по умолчанию весь watch-лист)")
    s.add_argument("--tf", default=",".join(config.TIMEFRAMES), help="таймфреймы через запятую")
    s.add_argument("--start")
    s.add_argument("--end")
    s.add_argument("--out", default=str(config.EXPORT_DIR))
    s.set_defaults(fn=cmd_export)

    s = sub.add_parser("backtest", help="бэктест стратегии на данных из БД")
    s.add_argument("--strategy", required=True)
    s.add_argument("--symbol", required=True)
    s.add_argument("--tf", default="1h")
    s.add_argument("--bars", type=int, default=5000)
    s.add_argument("--short", action="store_true")
    s.add_argument("--params", help='JSON, например {"fast": 20}')
    s.set_defaults(fn=cmd_backtest)

    s = sub.add_parser("robot", help="торговые роботы")
    s.add_argument("action", choices=["list", "add", "enable", "disable", "delete", "stats", "step"])
    s.add_argument("id", nargs="?", type=int)
    s.add_argument("--strategy")
    s.add_argument("--symbol")
    s.add_argument("--tf", default="1h")
    s.add_argument("--lots", type=int, default=1)
    s.add_argument("--mode", choices=["signals", "sandbox", "real"], default="signals")
    s.add_argument("--short", action="store_true")
    s.add_argument("--params")
    s.add_argument("--account")
    s.add_argument("--name")
    s.set_defaults(fn=cmd_robot)

    s = sub.add_parser("sandbox", help="песочница T-Invest")
    s.add_argument("action", choices=["open", "accounts", "real-accounts"])
    s.add_argument("--rub", type=float, default=1_000_000)
    s.set_defaults(fn=cmd_sandbox)

    s = sub.add_parser("token", help="сгенерировать токен для API_TOKENS")
    s.set_defaults(fn=None)

    args = p.parse_args(argv)
    setup_logging(args.verbose, to_file=args.cmd == "run")
    if args.cmd == "token":
        print(secrets.token_urlsafe(32))
        return
    if args.cmd == "robot" and args.action in ("enable", "disable", "delete", "stats", "step") and args.id is None:
        p.error("укажите id робота")
    if args.cmd == "robot" and args.action == "add" and not (args.strategy and args.symbol):
        p.error("нужны --strategy и --symbol")
    try:
        asyncio.run(args.fn(args))
    except KeyboardInterrupt:
        print("остановлено")
    except SystemExit:
        raise
    except Exception as exc:  # noqa: BLE001
        log.debug("ошибка", exc_info=True)
        sys.exit(f"ошибка: {exc}")


if __name__ == "__main__":
    main()
