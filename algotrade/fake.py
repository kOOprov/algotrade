"""Синтетический источник котировок: проверить весь конвейер без токена T-Invest.

DATA_SOURCE=fake в .env. Цены детерминированы (одинаковы при повторном запросе),
торги — по будням 07:00–20:00 UTC, история — последние 30 дней минуток и 3 года
дневок, поток отдаёт обновление текущих свечей раз в секунду.
"""

from __future__ import annotations

import asyncio
import hashlib
import math
import uuid
from datetime import datetime, timedelta, timezone
from typing import AsyncIterator

from . import timeframes
from .models import CandleData, InstrumentInfo, InstrumentNotFound, StreamCandle, StreamStatus

NS = uuid.UUID("6f1c1d2e-7a55-4c43-9a51-3f0f5a7a0b11")
OPEN_H, CLOSE_H = 7, 20


def _rand(*parts) -> float:
    h = hashlib.blake2b("|".join(map(str, parts)).encode(), digest_size=8).digest()
    return int.from_bytes(h, "big") / 2**64


def _trading(t: datetime) -> bool:
    return t.weekday() < 5 and OPEN_H <= t.hour < CLOSE_H


def price_at(uid: str, minute: int) -> float:
    """Цена на начало минуты (минуты от эпохи)."""
    base = 50 + 450 * _rand(uid, "base")
    phase = 6.28 * _rand(uid, "phase")
    t = minute * 60
    trend = 0.25 * math.sin(t / (86400 * 90) * 6.28 + phase) + 0.08 * math.sin(t / (86400 * 7) * 6.28 + phase * 2)
    wave = 0.01 * math.sin(t / 3600 * 6.28 + phase * 3)
    noise = 0.004 * (_rand(uid, minute) - 0.5)
    return round(base * (1 + trend + wave + noise), 2)


def make_candle(uid: str, tf: timeframes.TF, start: datetime, until: datetime | None = None) -> CandleData | None:
    end = tf.period_end(start)
    if until is not None:
        end = min(end, until)
    m0 = int(start.timestamp()) // 60
    m1 = max(m0 + 1, int(end.timestamp()) // 60)
    step = max(1, (m1 - m0) // 240)  # не больше 240 точек на свечу
    prices, volume = [], 0
    for m in range(m0, m1, step):
        t = datetime.fromtimestamp(m * 60, tz=timezone.utc)
        if tf.intraday and not _trading(t):
            continue
        if not tf.intraday and t.weekday() >= 5:
            continue
        prices.append(price_at(uid, m))
        volume += int(100 + 900 * _rand(uid, "v", m)) * step
    if not prices:
        return None
    return CandleData(ts=start, open=prices[0], high=max(prices), low=min(prices), close=prices[-1], volume=volume)


class FakeStream:
    def __init__(self, source: "FakeSource") -> None:
        self.source = source
        self.pairs: set[tuple[str, str]] = set()
        self._pending: list[StreamStatus] = []
        self._closed = False

    def subscribe(self, pairs):
        for p in pairs:
            self.pairs.add(tuple(p))
            self._pending.append(StreamStatus("subscribed", p[0], p[1], "SUBSCRIPTION_STATUS_SUCCESS"))

    def unsubscribe(self, pairs):
        for p in pairs:
            self.pairs.discard(tuple(p))

    def close(self):
        self._closed = True

    async def events(self) -> AsyncIterator[StreamCandle | StreamStatus]:
        while not self._closed:
            while self._pending:
                yield self._pending.pop(0)
            now = datetime.now(timezone.utc)
            for uid, code in list(self.pairs):
                tf = timeframes.get(code)
                start = tf.chunk_start(now) if code == "1mo" else _period_start(tf, now)
                c = make_candle(uid, tf, start, until=now + timedelta(minutes=1))
                if c is None or (tf.intraday and not _trading(now)):
                    continue
                c.close = round(c.close * (1 + 0.0005 * math.sin(now.timestamp())), 2)
                c.high, c.low = max(c.high, c.close), min(c.low, c.close)
                c.is_complete, c.last_trade_ts = False, now
                yield StreamCandle(uid, code, c)
            yield StreamStatus("ping")
            await asyncio.sleep(1)


def _period_start(tf: timeframes.TF, t: datetime) -> datetime:
    sec = int(t.timestamp())
    return datetime.fromtimestamp(sec - sec % tf.seconds, tz=timezone.utc)


class FakeSource:
    name = "tinvest"  # в БД — тот же брокер, чтобы интерфейс и API работали как с настоящим

    def __init__(self, minute_days: int = 30, day_years: int = 3) -> None:
        self.minute_days = minute_days
        self.day_years = day_years
        self.requests = 0

    async def start(self) -> None:
        pass

    async def close(self) -> None:
        pass

    async def resolve(self, ident: str) -> InstrumentInfo:
        if "_" not in ident:
            raise InstrumentNotFound(f"{ident}: ожидается TICKER_CLASSCODE")
        ticker, class_code = ident.upper().rsplit("_", 1)
        uid = str(uuid.uuid5(NS, f"{ticker}_{class_code}"))
        now = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
        return InstrumentInfo(
            uid=uid, ticker=ticker, class_code=class_code, figi=f"FAKE{ticker}", name=f"{ticker} (синтетика)",
            instrument_type="share", currency="rub", lot=10, min_price_increment=0.01, exchange="MOEX",
            trading_schedule="FAKE", first_1min_candle_date=now - timedelta(days=self.minute_days),
            first_1day_candle_date=now - timedelta(days=365 * self.day_years),
        )

    async def find(self, query: str) -> list[dict]:
        q = query.upper().strip()
        return [{"symbol": f"{q}_TQBR", "name": f"{q} (синтетика)", "type": "share"}] if q else []

    async def listing(self, kind: str) -> list[dict]:
        from . import config

        return [{"symbol": s, "name": s, "class_code": "TQBR", "tradable": True} for s in config.INITIAL_WATCHLIST]

    async def get_candles(self, uid: str, tf: str, start: datetime, end: datetime) -> list[CandleData]:
        self.requests += 1
        await asyncio.sleep(0.005)
        t = timeframes.get(tf)
        now = datetime.now(timezone.utc)
        cur = _period_start(t, start) if t.code != "1mo" else start
        if cur < start:
            cur += t.delta
        out = []
        while cur < end and cur < now:
            c = make_candle(uid, t, cur)
            if c is not None:
                c.is_complete = t.period_end(cur) <= now
                out.append(c)
            cur = t.period_end(cur)
        return out

    def open_stream(self) -> FakeStream:
        return FakeStream(self)


def make_source():
    """Источник по настройке DATA_SOURCE: tinvest (по умолчанию) или fake."""
    from . import config

    if config.DATA_SOURCE == "fake":
        return FakeSource()
    from .tinvest import TInvestSource

    return TInvestSource()
