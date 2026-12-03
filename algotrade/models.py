"""Общие типы данных: инструмент, свеча, события потока. Не зависят от SDK брокера."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import AsyncIterator, Protocol


@dataclass
class InstrumentInfo:
    uid: str
    ticker: str
    class_code: str
    figi: str = ""
    isin: str = ""
    name: str = ""
    instrument_type: str = ""
    currency: str = ""
    lot: int = 1
    min_price_increment: float | None = None
    exchange: str = "UNKNOWN"  # MOEX, SPB, OTC, DEALER, UNKNOWN
    trading_schedule: str = ""
    first_1min_candle_date: datetime | None = None
    first_1day_candle_date: datetime | None = None
    api_trade_available: bool = True
    for_qual_investor: bool = False
    logo_name: str = ""
    broker: str = "tinvest"

    @property
    def symbol(self) -> str:
        return f"{self.ticker}_{self.class_code}"


@dataclass
class CandleData:
    ts: datetime  # начало периода, UTC
    open: float
    high: float
    low: float
    close: float
    volume: int
    volume_buy: int | None = None
    volume_sell: int | None = None
    is_complete: bool = True
    last_trade_ts: datetime | None = None


@dataclass
class StreamCandle:
    uid: str
    tf: str
    candle: CandleData


@dataclass
class StreamStatus:
    kind: str  # subscribed | failed | ping
    uid: str = ""
    tf: str = ""
    message: str = ""


@dataclass
class OrderResult:
    order_id: str
    status: str  # new, fill, partiallyfill, rejected, cancelled
    lots_requested: int
    lots_executed: int
    executed_price: float | None = None
    total_amount: float | None = None
    commission: float | None = None
    raw: dict = field(default_factory=dict)


class RateLimited(Exception):
    """Источник просит подождать (лимит запросов)."""

    def __init__(self, retry_after: float, message: str = "") -> None:
        super().__init__(message or f"лимит запросов, повтор через {retry_after:.0f} с")
        self.retry_after = retry_after


class InstrumentNotFound(Exception):
    pass


class MarketStream(Protocol):
    def subscribe(self, pairs: list[tuple[str, str]]) -> None: ...
    def unsubscribe(self, pairs: list[tuple[str, str]]) -> None: ...
    def events(self) -> AsyncIterator[StreamCandle | StreamStatus]: ...
    def close(self) -> None: ...


class MarketSource(Protocol):
    """Источник рыночных данных (T-Invest или синтетический для проверки)."""

    name: str

    async def start(self) -> None: ...
    async def close(self) -> None: ...
    async def resolve(self, ident: str) -> InstrumentInfo: ...
    async def find(self, query: str) -> list[dict]: ...
    async def listing(self, kind: str) -> list[dict]: ...
    async def get_candles(self, uid: str, tf: str, start: datetime, end: datetime) -> list[CandleData]: ...
    def open_stream(self) -> MarketStream: ...
