"""Тесты без БД и без сети: таймфреймы, синтетический источник, сигналы стратегий, логика сборщика, SDK."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from algotrade import config, timeframes
from algotrade.collector.backfill import PRIO_DEEP, PRIO_GAP, PRIO_URGENT, Backfiller, Inst, Job, RateLimiter
from algotrade.collector.stream import LiveBook
from algotrade.fake import FakeSource
from algotrade.models import CandleData
from algotrade.strategy.runner import run_job

UTC = timezone.utc


# ── таймфреймы ──────────────────────────────────────────────────────────────
def test_chunks_aligned():
    tf = timeframes.get("1m")
    t = datetime(2024, 3, 5, 13, 37, tzinfo=UTC)
    assert tf.chunk_start(t) == datetime(2024, 3, 5, tzinfo=UTC)
    chunks = list(timeframes.iter_chunks(tf, t - timedelta(days=1), t))
    assert chunks[0][0] == datetime(2024, 3, 4, tzinfo=UTC) and chunks[-1][1] == datetime(2024, 3, 6, tzinfo=UTC)
    h = timeframes.get("1h")
    assert (h.chunk_end(h.chunk_start(t)) - h.chunk_start(t)) == timedelta(days=7)


def test_period_end_month():
    m = timeframes.get("1mo")
    assert m.period_end(datetime(2024, 1, 31, tzinfo=UTC)) == datetime(2024, 2, 29, tzinfo=UTC)


def test_pick_base_and_chart():
    codes = ["1m", "5m", "1h", "1d"]
    assert timeframes.pick_base(14400, codes).code == "1h"
    assert timeframes.pick_base(900, codes).code == "5m"
    assert timeframes.pick_base(604800, codes).code == "1d"
    assert timeframes.pick_base(30, codes) is None
    labels = [t.code for t in timeframes.chart_timeframes(codes)]
    assert "4h" in labels and "1w" in labels and "1mo" not in labels


def test_tinvest_enum_names_exist():
    from t_tech.invest import CandleInterval, SubscriptionInterval

    for tf in timeframes.ALL.values():
        CandleInterval[tf.candle_interval]
        SubscriptionInterval[tf.subscription_interval]


def test_tinvest_stream_requests():
    from algotrade.tinvest import TInvestStream

    s = TInvestStream(client=None)
    s.subscribe([(f"uid-{i}", "1m") for i in range(650)])
    reqs = []
    while not s._queue.empty():
        reqs.append(s._queue.get_nowait())
    assert [len(r.subscribe_candles_request.instruments) for r in reqs] == [300, 300, 50]
    assert reqs[0].subscribe_candles_request.instruments[0].instrument_id == "uid-0"
    assert reqs[0].subscribe_candles_request.waiting_close is False


# ── синтетический источник ──────────────────────────────────────────────────
def test_fake_source_deterministic():
    async def run():
        src = FakeSource()
        info = await src.resolve("SBER_TQBR")
        start = datetime(2024, 3, 5, tzinfo=UTC)
        a = await src.get_candles(info.uid, "1m", start, start + timedelta(days=1))
        b = await src.get_candles(info.uid, "1m", start, start + timedelta(days=1))
        assert a and [(c.ts, c.close) for c in a] == [(c.ts, c.close) for c in b]
        assert all(7 <= c.ts.hour < 20 for c in a)
        assert all(c.low <= min(c.open, c.close) and c.high >= max(c.open, c.close) for c in a)
        weekend = await src.get_candles(info.uid, "1m", datetime(2024, 3, 9, tzinfo=UTC), datetime(2024, 3, 10, tzinfo=UTC))
        assert weekend == []

    asyncio.run(run())


# ── сигналы стратегий для робота ────────────────────────────────────────────
def _candles(prices):
    return [{"time": 1_700_000_000 + i * 3600, "open": p, "high": p + 1, "low": p - 1, "close": p, "volume": 100}
            for i, p in enumerate(prices)]


PY_CROSS = """
PARAMS = {"n": 3}
def init(bt):
    bt.ma = ta.sma(bt.close, bt.params["n"])
def on_bar(bt, i):
    if ta.crossed_above(bt.close, bt.ma, i):
        bt.buy()
    elif ta.crossed_below(bt.close, bt.ma, i):
        bt.sell()
"""


def test_live_target_from_pending_order():
    # рост, затем падение (шорт), а на последнем баре резкий рост — пересечение вверх на последнем баре
    prices = [100 + i for i in range(15)] + [115 - i for i in range(15)] + [130]
    res = run_job({"lang": "python", "code": PY_CROSS, "candles": _candles(prices), "tf": 3600, "mode": "live",
                   "settings": {"allow_short": True}})
    assert res.get("error") is None, res
    assert res["target"] == 1 and res["position"] < 0  # был шорт, приказ на покупку на следующем баре


def test_live_target_short_disabled():
    prices = [100 + i for i in range(30)] + [80]
    res = run_job({"lang": "python", "code": PY_CROSS, "candles": _candles(prices), "tf": 3600, "mode": "live",
                   "settings": {"allow_short": False}})
    assert res["target"] == 0


def test_live_mode_keeps_position_open():
    prices = [100 - i for i in range(10)] + [100 + i for i in range(20)]
    live = run_job({"lang": "python", "code": PY_CROSS, "candles": _candles(prices), "tf": 3600, "mode": "live"})
    bt = run_job({"lang": "python", "code": PY_CROSS, "candles": _candles(prices), "tf": 3600})
    assert live["target"] == 1 and live["position"] > 0
    assert bt["trades"] and bt["trades"][-1]["exit_reason"] == "end"  # бэктест закрывает позицию в конце данных


def test_bundled_strategies_run_live():
    import math

    prices = [100 + 10 * math.sin(i / 7) + i * 0.05 for i in range(400)]
    for strat in config.STRATEGIES_DIR.iterdir():
        if strat.suffix not in (".py", ".pine"):
            continue
        res = run_job({"lang": "pine" if strat.suffix == ".pine" else "python", "code": strat.read_text("utf-8"),
                       "candles": _candles(prices), "tf": 3600, "mode": "live", "settings": {"allow_short": True}})
        assert res.get("error") is None, (strat.name, res)
        assert res["target"] in (-1, 0, 1)


# ── сборщик: логика без БД ──────────────────────────────────────────────────
class StubStore:
    def __init__(self):
        self.candles, self.live_rows, self.deleted, self.notified, self.chunks = [], [], [], [], []

    async def upsert_candle_records(self, records, overwrite_history=True):
        self.candles += records
        return len(records), 0

    async def upsert_candles(self, iid, tf, candles, src=2):
        self.candles += [(iid, tf, c.ts, c.close, src) for c in candles]
        return len(candles), 0

    async def notify_list(self, channel, items):
        self.notified.append((channel, items))

    async def delete_live(self, keys):
        self.deleted += keys

    async def upsert_live(self, rows):
        self.live_rows += rows

    async def live(self, tf=None):
        return []

    async def mark_chunks(self, rows):
        self.chunks += rows

    async def log_event(self, *a):
        pass


def _c(ts, price=10.0):
    return CandleData(ts=ts, open=price, high=price, low=price, close=price, volume=1, is_complete=False)


def test_livebook_closes_on_next_period_and_timeout():
    async def run():
        store = StubStore()
        book = LiveBook(store, "1m")
        t0 = datetime(2024, 3, 5, 10, 0, tzinfo=UTC)
        book.on_candle(1, "1m", _c(t0, 10))
        book.on_candle(1, "1m", _c(t0, 11))           # обновление той же свечи
        book.on_candle(1, "1m", _c(t0 + timedelta(minutes=1), 12))  # новая свеча — прошлая закрылась
        book.on_candle(1, "1m", _c(t0, 9))            # запоздавшее обновление закрытой — игнор
        await book.flush()
        assert [(r[2], r[6]) for r in store.candles] == [(t0, 11)]
        assert store.notified[0][0] == "candle_closed" and store.notified[1][0] == "candle_live"
        assert store.live_rows[-1][2] == t0 + timedelta(minutes=1)
        # сделок больше нет: свеча закрывается по времени
        book.finalize(t0 + timedelta(minutes=2) + config.CLOSE_GRACE)
        await book.flush()
        assert len(store.candles) == 2 and not book.live

    asyncio.run(run())


def test_backfiller_priorities_and_marking():
    async def run():
        store = StubStore()
        src = FakeSource()
        info = await src.resolve("SBER_TQBR")
        insts = {1: Inst(1, info.uid, "SBER_TQBR", info.first_1min_candle_date, info.first_1day_candle_date)}
        bf = Backfiller(store, src, lambda: insts, ["1m", "1h"])
        day = datetime(2024, 3, 5, tzinfo=UTC)
        assert bf.enqueue(1, "1m", day, PRIO_DEEP)
        assert not bf.enqueue(1, "1m", day, PRIO_DEEP)      # дубль
        assert bf.enqueue(1, "1m", day, PRIO_URGENT)        # срочнее — встаёт заново
        assert bf.pending[(1, "1m", day)] == PRIO_URGENT
        job = bf.queue.get_nowait()
        assert job.priority == PRIO_URGENT
        await bf._run(job)
        assert store.chunks and store.chunks[0][:3] == (1, "1m", day)  # прошедший кусок помечен сверенным
        assert len(store.candles) == store.chunks[0][4] > 0
        # текущий кусок не помечается: он ещё не закончился
        store.chunks.clear()
        today = timeframes.get("1m").chunk_start(datetime.now(UTC))
        bf.enqueue(1, "1m", today, PRIO_GAP)
        job = [j for j in [bf.queue.get_nowait() for _ in range(bf.queue.qsize())] if j.chunk_start == today][0]
        await bf._run(job)
        assert store.chunks == []

    asyncio.run(run())


def test_request_range_covers_gap():
    bf = Backfiller(StubStore(), FakeSource(), lambda: {}, ["1m", "1h"])
    since = datetime.now(UTC) - timedelta(hours=30)
    n = bf.request_range([(1, "1m"), (1, "1h")], since)
    assert n >= 3
    assert all(p == PRIO_URGENT for p in bf.pending.values())


def test_rate_limiter():
    async def run():
        rl = RateLimiter(per_minute=600)  # 0.1 с между запросами
        loop = asyncio.get_running_loop()
        t = loop.time()
        for _ in range(5):
            await rl.wait()
        assert loop.time() - t >= 0.35

    asyncio.run(run())


# ── обёртка T-Invest на поддельном клиенте с настоящими классами SDK ────────
def test_tinvest_wrapper_conversions():
    from types import SimpleNamespace

    from t_tech.invest.schemas import (
        BrandData, Candle, CandleSubscription, GetCandlesResponse, HistoricCandle, Instrument, InstrumentResponse,
        MarketDataResponse, Ping, Quotation, RealExchange, SubscribeCandlesResponse, SubscriptionInterval, SubscriptionStatus,
    )

    from algotrade.tinvest import TInvestSource, TInvestStream

    t = datetime(2024, 3, 5, 10, 0, tzinfo=UTC)

    class Instruments:
        async def get_instrument_by(self, **kw):
            assert kw["class_code"] == "TQBR" and kw["id"] == "SBER"
            return InstrumentResponse(instrument=Instrument(
                uid="11111111-2222-3333-4444-555555555555", figi="BBG004730N88", ticker="SBER", class_code="TQBR",
                isin="RU0009029540", name="Сбербанк", instrument_type="share", currency="rub", lot=10,
                min_price_increment=Quotation(units=0, nano=10_000_000), real_exchange=RealExchange.REAL_EXCHANGE_MOEX,
                exchange="MOEX_EVENING_WEEKEND", first_1min_candle_date=datetime(2018, 3, 7, tzinfo=UTC),
                api_trade_available_flag=True, for_qual_investor_flag=False, brand=BrandData(logo_name="sber.png")))

    class MarketData:
        async def get_candles(self, **kw):
            assert kw["instrument_id"] and kw["interval"].name == "CANDLE_INTERVAL_1_MIN"
            return GetCandlesResponse(candles=[HistoricCandle(
                open=Quotation(units=300, nano=500_000_000), high=Quotation(units=301, nano=0), low=Quotation(units=299, nano=0),
                close=Quotation(units=300, nano=0), volume=1234, time=t, is_complete=True)])

    class Streams:
        async def market_data_stream(self, requests):
            first = [r async for r in _take(requests, 2)]
            assert first[0].ping_settings.ping_delay_ms == 30000 and first[1].subscribe_candles_request
            yield MarketDataResponse(subscribe_candles_response=SubscribeCandlesResponse(candles_subscriptions=[
                CandleSubscription(instrument_uid="u1", interval=SubscriptionInterval.SUBSCRIPTION_INTERVAL_ONE_MINUTE,
                                   subscription_status=SubscriptionStatus.SUBSCRIPTION_STATUS_SUCCESS)]))
            yield MarketDataResponse(candle=Candle(
                instrument_uid="u1", interval=SubscriptionInterval.SUBSCRIPTION_INTERVAL_FIVE_MINUTES,
                open=Quotation(units=1, nano=0), high=Quotation(units=2, nano=0), low=Quotation(units=1, nano=0),
                close=Quotation(units=1, nano=500_000_000), volume=7, time=t, last_trade_ts=t + timedelta(seconds=3)))
            yield MarketDataResponse(ping=Ping(time=t))

    async def _take(it, n):
        k = 0
        async for x in it:
            yield x
            k += 1
            if k == n:
                return

    async def run():
        src = TInvestSource(token="test")
        src.client = SimpleNamespace(instruments=Instruments(), market_data=MarketData(), market_data_stream=Streams())
        info = await src.resolve("sber_tqbr")
        assert (info.symbol, info.exchange, info.lot, info.min_price_increment, info.logo_name) == ("SBER_TQBR", "MOEX", 10, 0.01, "sber.png")
        assert info.first_1min_candle_date.year == 2018 and info.first_1day_candle_date is None
        candles = await src.get_candles(info.uid, "1m", t, t + timedelta(days=1))
        assert candles[0].open == 300.5 and candles[0].volume == 1234 and candles[0].is_complete
        stream = TInvestStream(src.client)
        stream.subscribe([("u1", "1m")])
        events = [e async for e in stream.events()]
        assert events[0].kind == "subscribed" and events[0].tf == "1m"
        assert events[1].tf == "5m" and events[1].candle.close == 1.5 and events[1].candle.last_trade_ts.second == 3
        assert events[2].kind == "ping"

    asyncio.run(run())


def test_gap_scan_respects_budget(monkeypatch):
    class Store(StubStore):
        def __init__(self):
            super().__init__()
            self.limits = []

        async def missing_chunks(self, iid, tf, first, last, step, limit):
            assert limit > 0
            self.limits.append(limit)
            return [last - timedelta(seconds=step * k) for k in range(limit)]

    monkeypatch.setattr(config, "GAP_SCAN_MAX_JOBS", 120)
    store = Store()
    insts = {i: Inst(i, f"u{i}", f"T{i}_TQBR", None, None) for i in range(1, 6)}
    bf = Backfiller(store, FakeSource(), lambda: insts, ["1m", "5m", "1h"])
    found = asyncio.run(bf.scan_gaps())
    assert found == 120 and len(bf.pending) == 120


def test_api_auth_and_parquet_writer(monkeypatch):
    import tempfile

    import pyarrow as pa
    import pyarrow.parquet as pq
    from aiohttp.test_utils import TestClient, TestServer

    from algotrade.web.dataapi import SCHEMA, create_api

    # Parquet во временный файл-в-памяти, как в /api/v1/candles
    row = {"ts": datetime(2024, 1, 1, tzinfo=UTC), "ticker": "SBER", "class_code": "TQBR", "instrument_uid": "u",
           "broker": "tinvest", "exchange": "MOEX", "tf": "1m", "open": 1.0, "high": 2.0, "low": 0.5, "close": 1.5,
           "volume": 10, "volume_shares": 100, "currency": "rub", "closed": True}
    with tempfile.SpooledTemporaryFile(max_size=1024 * 1024) as tmp:
        w = pq.ParquetWriter(tmp, SCHEMA, compression="zstd")
        w.write_batch(pa.RecordBatch.from_pylist([row], schema=SCHEMA))
        w.close()
        tmp.seek(0)
        assert pq.read_table(tmp).to_pylist()[0]["close"] == 1.5

    monkeypatch.setattr(config, "API_TOKENS", ["secret-token"])

    async def run():
        async with TestClient(TestServer(create_api(store=None))) as api:
            assert (await api.get("/api/v1/health")).status == 401
            assert (await api.get("/api/v1/health", headers={"Authorization": "Bearer wrong"})).status == 401
            ok = await api.get("/api/v1/health", headers={"Authorization": "Bearer secret-token"})
            assert ok.status == 200 and (await ok.json())["ok"]
            assert (await api.get("/api/v1/timeframes", params={"token": "secret-token"})).status == 200

    asyncio.run(run())
    monkeypatch.setattr(config, "API_TOKENS", [])

    async def run_disabled():
        async with TestClient(TestServer(create_api(store=None))) as api:
            assert (await api.get("/api/v1/health")).status == 503

    asyncio.run(run_disabled())


# ── настройки из интерфейса ─────────────────────────────────────────────────
@pytest.fixture
def clean_settings():
    from algotrade import settings

    yield settings
    settings.apply({})  # вернуть config к значениям по умолчанию


def test_settings_parse_and_apply(clean_settings):
    settings = clean_settings
    spec = settings.BY_KEY
    assert settings.parse(spec["GAP_SCAN_EVERY"], 10) == timedelta(minutes=10)
    assert settings.parse(spec["DEEP_RECHECK_MAX_AGE"], "7") == timedelta(days=7)
    assert settings.parse(spec["TIMEFRAMES"], ["1h", "1m", "1h"]) == ["1m", "1h"]
    assert settings.parse(spec["LIVE_FLUSH_SECONDS"], "0,5") == 0.5
    for key, bad in [("BACKFILL_WORKERS", 0), ("BACKFILL_WORKERS", 2.5), ("HISTORY_YEARS", "abc"),
                     ("TIMEFRAMES", []), ("TIMEFRAMES", ["7m"]), ("GAP_SCAN_EVERY", float("nan"))]:
        with pytest.raises(ValueError):
            settings.parse(spec[key], bad)

    changed = settings.apply({"GAP_SCAN_EVERY": 2, "BACKFILL_WORKERS": 3, "TIMEFRAMES": ["5m", "1m"], "HISTORY_YEARS": "oops"})
    assert changed == {"GAP_SCAN_EVERY", "BACKFILL_WORKERS", "TIMEFRAMES"}  # ошибочное значение не применяется
    assert config.GAP_SCAN_EVERY == timedelta(minutes=2) and config.BACKFILL_WORKERS == 3 and config.TIMEFRAMES == ["1m", "5m"]
    d = {it["key"]: it for it in settings.describe()["items"]}
    assert d["GAP_SCAN_EVERY"]["value"] == 2 and d["GAP_SCAN_EVERY"]["default"] == 5 and d["GAP_SCAN_EVERY"]["changed"]
    assert d["RECENT_CHECK_WINDOW"]["value"] == 24 and d["RECENT_CHECK_WINDOW"]["unit"] == "ч"
    assert settings.apply({}) == {"GAP_SCAN_EVERY", "BACKFILL_WORKERS", "TIMEFRAMES"}
    assert config.TIMEFRAMES == settings.DEFAULTS["TIMEFRAMES"]


def test_settings_save_and_reload(clean_settings):
    settings = clean_settings

    class Store:
        def __init__(self):
            self.rows, self.notified = {}, 0

        async def settings(self):
            return dict(self.rows)

        async def save_settings(self, values, reset):
            for k in reset:
                self.rows.pop(k, None)
            self.rows.update(values)
            self.notified += 1

        async def robots(self):
            return [{"id": 7, "tf": "1h", "enabled": True}, {"id": 8, "tf": "15m", "enabled": False}]

    seen = []
    settings.subscribe(seen.append)
    try:
        store = Store()
        res = asyncio.run(settings.save(store, {"CANDLES_REQUESTS_PER_MINUTE": 120, "GAP_SCAN_EVERY": 5}))
        assert store.rows == {"CANDLES_REQUESTS_PER_MINUTE": 120}  # 5 мин — умолчание, в БД не пишется
        assert config.CANDLES_REQUESTS_PER_MINUTE == 120 and seen == [{"CANDLES_REQUESTS_PER_MINUTE"}]
        assert next(i for i in res["items"] if i["key"] == "CANDLES_REQUESTS_PER_MINUTE")["changed"]
        with pytest.raises(ValueError, match="#7"):  # 1h нужен включённому роботу
            asyncio.run(settings.save(store, {"TIMEFRAMES": ["1m", "5m"]}))
        with pytest.raises(ValueError, match="неизвестные"):
            asyncio.run(settings.save(store, {"PG_DSN": "x"}))
        asyncio.run(settings.save(store, {"TIMEFRAMES": ["1m", "1h"]}))
        assert config.TIMEFRAMES == ["1m", "1h"] and store.rows["TIMEFRAMES"] == ["1m", "1h"]
        asyncio.run(settings.save(store, {"CANDLES_REQUESTS_PER_MINUTE": settings.DEFAULTS["CANDLES_REQUESTS_PER_MINUTE"]}))
        assert "CANDLES_REQUESTS_PER_MINUTE" not in store.rows
        assert asyncio.run(settings.reload(store)) == set()  # повторное уведомление — ничего не меняет
    finally:
        settings.unsubscribe(seen.append)


def test_backfill_applies_settings_live(monkeypatch):
    """Интервал, число воркеров, лимит и таймфреймы меняются без перезапуска догрузки."""
    calls = []

    class Store(StubStore):
        async def missing_chunks(self, iid, tf, first, last, step, limit):
            calls.append(tf)
            return []

        async def stale_chunks(self, *a):
            return []

    monkeypatch.setattr(config, "BACKFILL_WORKERS", 2)
    monkeypatch.setattr(config, "GAP_SCAN_EVERY", timedelta(hours=6))
    monkeypatch.setattr(config, "RECENT_CHECK_EVERY", timedelta(hours=6))

    async def body():
        insts = {1: Inst(1, "u1", "SBER_TQBR", None, None)}
        bf = Backfiller(Store(), FakeSource(), lambda: insts, ["1m", "1h"])
        task = asyncio.create_task(bf.run())
        await asyncio.sleep(0.1)
        assert len(bf._workers) == 2 and len(calls) == 2  # первый поиск пропусков сразу
        bf.pending.clear()
        while not bf.queue.empty():
            bf.queue.get_nowait()

        # интервал поиска 6 ч → 1 с: новый поиск без перезапуска, в пределах ~5 с проверки
        monkeypatch.setattr(config, "GAP_SCAN_EVERY", timedelta(seconds=1))
        for _ in range(80):
            await asyncio.sleep(0.1)
            if len(calls) >= 4:
                break
        assert len(calls) >= 4

        monkeypatch.setattr(config, "BACKFILL_WORKERS", 5)
        monkeypatch.setattr(config, "CANDLES_REQUESTS_PER_MINUTE", 30)
        bf.apply_settings()
        assert len(bf._workers) == 5 and bf.limiter.interval == 2.0

        # число воркеров уменьшили: лишние завершаются, вернув задачу в очередь
        monkeypatch.setattr(config, "BACKFILL_WORKERS", 1)
        for _ in range(4):
            bf.queue.put_nowait(Job(9, 0, 99, "1m", datetime(2020, 1, 1, tzinfo=UTC)))
        await asyncio.sleep(0.1)
        assert set(bf._workers) == {0}

        # таймфрейм убрали — его задачи снимаются
        bf.enqueue(1, "1h", datetime(2024, 1, 1, tzinfo=UTC), PRIO_GAP)
        bf.enqueue(1, "1m", datetime(2024, 1, 1, tzinfo=UTC), PRIO_GAP)
        bf.set_timeframes(["1m"])
        assert all(k[1] == "1m" for k in bf.pending) and bf.tfs == ["1m"]
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        assert not bf._workers

    asyncio.run(body())


def test_collector_applies_timeframes(monkeypatch):
    from algotrade.collector.service import Collector

    monkeypatch.setattr(config, "TIMEFRAMES", ["1m", "1h"])

    async def body():
        col = Collector(StubStore(), FakeSource())
        col.insts = {1: Inst(1, "u1", "SBER_TQBR", None, None)}
        col.uids = {"u1": 1}
        col.streams.set_pairs({("u1", tf) for tf in col.tfs})
        col.book.on_candle(1, "1m", CandleData(datetime(2024, 1, 1, tzinfo=UTC), 1, 1, 1, 1, 1))
        monkeypatch.setattr(config, "TIMEFRAMES", ["1h", "5m"])
        await col.apply_settings({"TIMEFRAMES"})
        assert col.tfs == ["5m", "1h"] and col.book.base_tf == "5m" and col.backfill.tfs == ["5m", "1h"]
        assert set().union(*(s.pairs for s in col.streams.shards)) == {("u1", "5m"), ("u1", "1h")}
        assert not col.book.live  # текущая свеча убранного 1m больше не ведётся
        assert any(k[1] == "5m" for k in col.backfill.pending)  # новый таймфрейм сразу в сверку
        await col.streams.close()

    asyncio.run(body())


def test_web_settings_endpoints(clean_settings):
    """Окно «Настройки» в интерфейсе: GET/POST /settings (БД заменена заглушкой)."""
    from aiohttp.test_utils import TestClient, TestServer

    from algotrade.web.server import create_app

    class Store:
        dsn = "postgresql://nobody@127.0.0.1:9/none"  # LISTEN в этом тесте не нужен — пусть не подключается

        def __init__(self):
            self.rows = {}

        async def watchlist(self):
            return []

        async def settings(self):
            return dict(self.rows)

        async def save_settings(self, values, reset):
            for k in reset:
                self.rows.pop(k, None)
            self.rows.update(values)

        async def robots(self):
            return []

    async def body():
        store = Store()
        async with TestClient(TestServer(create_app(store, None))) as ui:
            page = await (await ui.get("/")).text()
            assert 'id="settingsBtn"' in page and 'id="settingsDlg"' in page
            desc = await (await ui.get("/settings")).json()
            gap = next(i for i in desc["items"] if i["key"] == "GAP_SCAN_EVERY")
            assert gap["unit"] == "мин" and gap["value"] == gap["default"] == 5
            res = await ui.post("/settings", json={"values": {"GAP_SCAN_EVERY": 1, "TIMEFRAMES": ["1m", "4h"]}})
            assert res.status == 200 and store.rows == {"GAP_SCAN_EVERY": 1, "TIMEFRAMES": ["1m", "4h"]}
            cfg = await (await ui.get("/config")).json()
            assert cfg["collected"] == ["1m", "4h"]  # график сразу видит новые таймфреймы
            bad = await ui.post("/settings", json={"values": {"RECENT_CHECK_WINDOW": -1}})
            assert bad.status == 400 and "допустимо" in (await bad.json())["error"]

    asyncio.run(body())
