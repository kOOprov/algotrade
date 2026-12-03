"""Тесты с настоящим PostgreSQL: SQL, сборщик, интерфейс, API данных, клиент для моделей.

Запускаются, только если задан TEST_PG_DSN, например:
    set TEST_PG_DSN=postgresql://algotrade:пароль@127.0.0.1:5432/algotrade
    .venv\\Scripts\\python -m pytest -q tests\\test_db.py
Каждый тест работает в своей временной схеме (test_xxxxxxxx) и удаляет её в конце —
таблицы проекта в схеме public не затрагиваются.
"""

from __future__ import annotations

import asyncio
import io
import os
import secrets
from datetime import datetime, timedelta, timezone

import pytest

from algotrade import config
from algotrade.db.store import Store
from algotrade.fake import FakeSource
from algotrade.models import CandleData

DSN = os.environ.get("TEST_PG_DSN")
pytestmark = pytest.mark.skipif(not DSN, reason="TEST_PG_DSN не задан")
UTC = timezone.utc


async def temp_store() -> tuple[Store, str]:
    import asyncpg

    schema = f"test_{secrets.token_hex(4)}"
    conn = await asyncpg.connect(DSN)
    await conn.execute(f"CREATE SCHEMA {schema}")
    await conn.close()
    store = await Store.connect(DSN, server_settings={"search_path": schema})
    await store.apply_schema()
    return store, schema


async def drop(store: Store, schema: str) -> None:
    await store.pool.execute(f"DROP SCHEMA {schema} CASCADE")
    await store.close()


def run(coro):
    return asyncio.run(coro)


def test_store_roundtrip():
    async def body():
        store, schema = await temp_store()
        try:
            src = FakeSource()
            info = await src.resolve("SBER_TQBR")
            iid = await store.upsert_instrument(info)
            assert iid == await store.upsert_instrument(info)  # повторно — та же строка
            row = await store.instrument(symbol="sber_tqbr")
            assert row["exchange"] == "MOEX" and row["broker"] == "tinvest" and (await store.instrument(symbol="SBER"))["id"] == iid
            assert await store.watch_add([iid]) == 1 and await store.watch_add([iid]) == 0
            assert [r["id"] for r in await store.watchlist()] == [iid]

            t0 = datetime(2024, 3, 5, 10, tzinfo=UTC)
            cs = [CandleData(t0 + timedelta(minutes=i), 1, 2, 0.5, 1.5, 10) for i in range(5)]
            assert await store.upsert_candles(iid, "1m", cs) == (5, 0)
            assert await store.upsert_candles(iid, "1m", cs) == (0, 0)        # без изменений — не трогаем
            cs[0].close = 1.7
            assert await store.upsert_candles(iid, "1m", cs) == (0, 1)        # исправлена одна свеча
            # свеча из потока не перетирает сверенную с историей
            cs[1].close = 9.9
            await store.upsert_candles(iid, "1m", [cs[1]], src=1)
            rows = await store.candles(iid, "1m")
            assert [r["close"] for r in rows][:2] == [1.7, 1.5]
            assert [r["ts"] for r in await store.candles(iid, "1m", limit=2, newest=True)] == [cs[3].ts, cs[4].ts]
            assert await store.last_candle_ts(iid, "1m") == cs[4].ts
            assert (await store.prev_closes([iid], "1m", t0 + timedelta(minutes=3)))[iid] == 1.5

            day = timedelta(days=1)
            first = datetime(2024, 3, 1, tzinfo=UTC)
            missing = await store.missing_chunks(iid, "1m", first, first + 4 * day, 86400, 100)
            assert len(missing) == 5 and missing[0] == first + 4 * day  # новые — первыми
            await store.mark_chunks([(iid, "1m", first + day, first + 2 * day, 0, 0)])
            assert len(await store.missing_chunks(iid, "1m", first, first + 4 * day, 86400, 100)) == 4
            cov = await store.coverage([iid], ["1m", "1h"])
            assert {r["tf"]: r["chunks"] for r in cov} == {"1m": 1, "1h": 0}
            stale = await store.stale_chunks([iid], ["1m"], datetime.now(UTC) + timedelta(seconds=1), 10)
            assert len(stale) == 1

            await store.upsert_live([(iid, "1m", t0, 1, 2, 0.5, 1.5, 10, t0)])
            await store.upsert_live([(iid, "1m", t0 - timedelta(minutes=1), 1, 2, 0.5, 1.0, 10, t0)])  # старее — игнор
            assert (await store.live("1m"))[0]["ts"] == t0
            await store.delete_live([(iid, "1m", t0)])
            assert await store.live() == []

            rid = await store.add_robot(name="r", instrument_id=iid, tf="1m", strategy="sma_trend", params={"fast": 5})
            await store.update_robot(rid, mode="sandbox", enabled=False)
            r = (await store.robots())[0]
            assert r["mode"] == "sandbox" and not r["enabled"] and r["last_signal"] is None
            sid = await store.add_signal(rid, t0, 1, 0, 2, 100.0, None)
            assert sid and await store.add_signal(rid, t0, 1, 0, 2, 100.0, None) is None  # одна свеча — один сигнал
            await store.set_status("collector", {"x": 1})
            assert (await store.statuses())["collector"]["x"] == 1

            await store.watch_remove([iid])
            assert await store.watchlist() == []
        finally:
            await drop(store, schema)

    run(body())


def test_collector_pipeline(monkeypatch):
    """Сборщик на синтетике: история догружается, куски помечаются сверенными, поток пишет текущие свечи."""
    from algotrade.collector.service import Collector
    from algotrade.status import coverage_report

    monkeypatch.setattr(config, "TIMEFRAMES", ["1m", "1h", "1d"])
    monkeypatch.setattr(config, "CANDLES_REQUESTS_PER_MINUTE", 60_000)
    monkeypatch.setattr(config, "LIVE_FLUSH_SECONDS", 0.2)

    async def body():
        store, schema = await temp_store()
        try:
            src = FakeSource(minute_days=4, day_years=1)
            for sym in ("SBER_TQBR", "GAZP_TQBR"):
                await store.watch_add([await store.upsert_instrument(await src.resolve(sym))])
            col = Collector(store, src)
            task = asyncio.create_task(col.run())
            for _ in range(60):
                await asyncio.sleep(0.5)
                if col.backfill.stats["chunks_marked"] >= 2 * (4 + 1 + 0) and not col.backfill.pending:
                    break
            n1m = await store.pool.fetchval("SELECT count(*) FROM candles WHERE tf = '1m'")
            n1d = await store.pool.fetchval("SELECT count(*) FROM candles WHERE tf = '1d'")
            chunks = await store.pool.fetchval("SELECT count(*) FROM sync_chunks")
            assert n1m > 500 and n1d > 100 and chunks >= 8, (n1m, n1d, chunks, col.backfill.status())
            cov = await coverage_report(store)
            assert {c["symbol"] for c in cov} == {"SBER_TQBR", "GAZP_TQBR"}
            assert all(c["pct"] == 100.0 for c in cov if c["tf"] == "1m"), cov
            status = (await store.statuses())["collector"]
            assert status["instruments"] == 2 and status["streams"][0]["subscriptions"] == 6
            # обрыв потока: период обрыва ставится в догрузку
            col._on_gap([(src_uid, "1m") for src_uid in col.uids], datetime.now(UTC) - timedelta(hours=2))
            assert col.backfill.status()["queued"] >= 1
            # удаление из watch-листа — отписка без перезапуска
            gazp = await store.instrument(symbol="GAZP_TQBR")
            await store.watch_remove([gazp["id"]])
            for _ in range(20):
                await asyncio.sleep(0.25)
                if len(col.insts) == 1:
                    break
            assert len(col.insts) == 1 and sum(len(s.pairs) for s in col.streams.shards) == 3
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        finally:
            await drop(store, schema)

    run(body())


def test_web_api_and_client(monkeypatch, tmp_path):
    """Интерфейс (протокол TradingBot), API данных (Parquet) и клиент algodata на одной БД."""
    from aiohttp.test_utils import TestClient, TestServer

    from algotrade.web.dataapi import create_api
    from algotrade.web.server import create_app

    token = secrets.token_urlsafe(16)
    monkeypatch.setattr(config, "API_TOKENS", [token])
    monkeypatch.setattr(config, "TIMEFRAMES", ["1m", "1h"])

    async def body():
        store, schema = await temp_store()
        try:
            src = FakeSource(minute_days=2)
            info = await src.resolve("SBER_TQBR")
            iid = await store.upsert_instrument(info)
            await store.watch_add([iid])
            end = datetime.now(UTC).replace(second=0, microsecond=0)
            for tf, days in (("1m", 3), ("1h", 60)):
                cs = await src.get_candles(info.uid, tf, end - timedelta(days=days), end)
                await store.upsert_candles(iid, tf, [c for c in cs if c.is_complete])

            async with TestClient(TestServer(create_app(store, src))) as ui:
                cfg = await (await ui.get("/config")).json()
                assert ["1ч", 3600] in cfg["timeframes"] and ["4ч", 14400] in cfg["timeframes"]
                h = await (await ui.get("/history", params={"key": "tinvest:SBER_TQBR", "tf": "14400"})).json()
                assert h["base"] == 3600 and len(h["candles"]) > 100 and "error" not in h
                st = await (await ui.get("/status")).json()
                assert st["coverage"][0]["symbol"] == "SBER_TQBR"
                bt = await (await ui.post("/backtest", json={
                    "key": "tinvest:SBER_TQBR", "tf": 3600, "bars": 500, "lang": "python",
                    "code": (config.STRATEGIES_DIR / "sma_trend.py").read_text("utf-8"), "params": {"fast": 5, "slow": 20}})).json()
                assert "metrics" in bt, bt
                async with ui.ws_connect("/ws") as ws:
                    init = await ws.receive_json()
                    assert init["type"] == "init" and init["watchlist"][0]["symbol"] == "SBER_TQBR"
                    await ws.send_json({"type": "add", "items": [{"source": "tinvest", "symbol": "GAZP_TQBR"}]})
                    msg = await ws.receive_json(timeout=10)
                    assert msg["type"] == "watchlist" and len(msg["items"]) == 2
                r = await (await ui.post("/robots", json={"key": "tinvest:SBER_TQBR", "tf": 3600, "strategy": "sma_trend",
                                                         "lots": 2, "mode": "signals"})).json()
                assert r.get("id"), r
                robots = await (await ui.get("/robots")).json()
                assert robots["items"][0]["strategy"] == "sma_trend"

                # окно «Настройки»: сохранение пишет в таблицу settings и сразу меняет config
                desc = await (await ui.get("/settings")).json()
                assert {i["key"] for i in desc["items"]} >= {"GAP_SCAN_EVERY", "TIMEFRAMES", "BACKFILL_WORKERS"}
                saved = await (await ui.post("/settings", json={"values": {"GAP_SCAN_EVERY": 3, "BACKFILL_WORKERS": 4}})).json()
                assert "error" not in saved, saved
                assert config.GAP_SCAN_EVERY == timedelta(minutes=3) and config.BACKFILL_WORKERS == 4
                assert await store.settings() == {"GAP_SCAN_EVERY": 3, "BACKFILL_WORKERS": 4}
                busy = await ui.post("/settings", json={"values": {"TIMEFRAMES": ["1m", "5m"]}})  # 1h нужен роботу
                assert busy.status == 400 and "робот" in (await busy.json())["error"]
                bad = await ui.post("/settings", json={"values": {"BACKFILL_WORKERS": 0}})
                assert bad.status == 400
                await (await ui.post("/settings", json={"values": {"GAP_SCAN_EVERY": 5}})).json()  # = умолчанию
                assert await store.settings() == {"BACKFILL_WORKERS": 4}

            async with TestClient(TestServer(create_api(store))) as api:
                assert (await api.get("/api/v1/health")).status == 401
                hdr = {"Authorization": f"Bearer {token}"}
                inst = await (await api.get("/api/v1/instruments", headers=hdr, params={"watchlist": "1"})).json()
                assert {i["ticker"] for i in inst["items"]} == {"SBER", "GAZP"}
                resp = await api.get("/api/v1/candles", headers=hdr, params={"symbols": "SBER", "tf": "1m"})
                assert resp.status == 200, await resp.text()
                import pandas as pd

                df = pd.read_parquet(io.BytesIO(await resp.read()))
                assert len(df) > 500 and set(df["exchange"]) == {"MOEX"} and set(df["broker"]) == {"tinvest"}
                assert df["ts"].is_monotonic_increasing and str(df["ts"].dt.tz) == "UTC"
                js = await (await api.get("/api/v1/candles", headers=hdr, params={"symbols": "SBER_TQBR", "tf": "1h",
                                                                                   "format": "json", "start": "2000-01-01"})).json()
                assert js["rows"] > 100
                bad = await api.get("/api/v1/candles", headers=hdr, params={"symbols": "NOPE", "tf": "1m"})
                assert bad.status == 400

                # клиент для моделей ходит по HTTP — проверяем его на этом же сервере
                import sys

                sys.path.insert(0, str(config.PROJECT_DIR / "client"))
                from algodata import AlgoData

                url = str(api.make_url("")).rstrip("/")
                client = AlgoData(url, token)
                loop = asyncio.get_running_loop()
                df2 = await loop.run_in_executor(None, lambda: client.candles(["SBER"], tf="1h", index=True))
                assert len(df2) > 100 and df2.index.names == ["ticker", "ts"]
                path = await loop.run_in_executor(None, lambda: client.download("SBER_TQBR", tf="1m", path=tmp_path / "s.parquet"))
                assert len(pd.read_parquet(path)) == len(df)
        finally:
            from algotrade import settings

            settings.apply({})
            await drop(store, schema)

    run(body())
