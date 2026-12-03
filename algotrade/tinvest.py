"""T-Invest API через официальный Python SDK (t_tech.invest из приложенной папки invest-python).

Вся работа с SDK собрана в этом файле: справочник инструментов, история свечей,
поток свечей в реальном времени и заявки робота. Остальной проект видит только
типы из models.py, поэтому другой брокер подключается ещё одним таким файлом.
"""

from __future__ import annotations

import asyncio
import logging
import re
import warnings
from datetime import datetime, timezone
from typing import AsyncIterator

warnings.filterwarnings("ignore", category=DeprecationWarning, module=r"t_tech\..*")

from grpc import StatusCode  # noqa: E402
from t_tech.invest import AsyncClient  # noqa: E402
from t_tech.invest.schemas import (  # noqa: E402
    CandleInstrument,
    CandleInterval,
    CandleSource,
    InstrumentIdType,
    InstrumentStatus,
    MarketDataRequest,
    OrderDirection,
    OrderExecutionReportStatus,
    OrderType,
    SubscribeCandlesRequest,
    SubscriptionAction,
    SubscriptionInterval,
)
from t_tech.invest.constants import INVEST_GRPC_API, INVEST_GRPC_API_SANDBOX  # noqa: E402
from t_tech.invest.exceptions import AioRequestError  # noqa: E402
from t_tech.invest.schemas import Candle, MoneyValue, Ping, PingDelaySettings, Quotation, SubscribeCandlesResponse  # noqa: E402

from . import config, timeframes  # noqa: E402
from .models import (  # noqa: E402
    CandleData,
    InstrumentInfo,
    InstrumentNotFound,
    OrderResult,
    RateLimited,
    StreamCandle,
    StreamStatus,
)

log = logging.getLogger(__name__)

if not config.TINVEST_SDK_ERROR_REPORTS:
    import t_tech.invest.clients as _sdk_clients

    async def _no_error_hub(_client) -> None:
        return None

    _sdk_clients.async_init_error_hub = _no_error_hub

_UID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
_REAL_EXCHANGE = {1: "MOEX", 2: "SPB", 3: "OTC", 4: "DEALER"}
_SUB_TO_TF = {tf.subscription_interval: tf.code for tf in timeframes.ALL.values()}
_STATUS = {
    OrderExecutionReportStatus.EXECUTION_REPORT_STATUS_FILL: "fill",
    OrderExecutionReportStatus.EXECUTION_REPORT_STATUS_REJECTED: "rejected",
    OrderExecutionReportStatus.EXECUTION_REPORT_STATUS_CANCELLED: "cancelled",
    OrderExecutionReportStatus.EXECUTION_REPORT_STATUS_NEW: "new",
    OrderExecutionReportStatus.EXECUTION_REPORT_STATUS_PARTIALLYFILL: "partiallyfill",
}


def q2f(q: Quotation | MoneyValue | None) -> float | None:
    if q is None or not hasattr(q, "units"):
        return None
    return q.units + q.nano / 1_000_000_000


def _opt_int(x) -> int | None:
    return int(x) if isinstance(x, int) and x else None


def _utc(dt: datetime | None) -> datetime | None:
    if not isinstance(dt, datetime) or dt.year < 1980:  # пустой Timestamp приходит как 1970-01-01
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _rate_limited(exc: AioRequestError) -> RateLimited | None:
    if exc.code != StatusCode.RESOURCE_EXHAUSTED:
        return None
    reset = getattr(exc.metadata, "ratelimit_reset", None) if exc.metadata else None
    try:
        delay = float(reset) if reset else 5.0
    except (TypeError, ValueError):
        delay = 5.0
    return RateLimited(max(1.0, delay))


def _error_text(exc: AioRequestError) -> str:
    message = getattr(exc.metadata, "message", None) if exc.metadata else None
    return f"{exc.code.name}: {message or exc.details}"


def _candle_source():
    return CandleSource[config.CANDLE_SOURCE] if config.CANDLE_SOURCE else None


class TInvestStream:
    """Один двунаправленный стрим MarketDataStream: подписки по ходу работы без переподключения."""

    def __init__(self, client) -> None:
        self._client = client
        self._queue: asyncio.Queue[MarketDataRequest | None] = asyncio.Queue()

    def _request(self, action: SubscriptionAction, pairs: list[tuple[str, str]]) -> list[MarketDataRequest]:
        out = []
        for i in range(0, len(pairs), 300):
            instruments = [
                CandleInstrument(
                    instrument_id=uid,
                    interval=SubscriptionInterval[timeframes.get(tf).subscription_interval],
                )
                for uid, tf in pairs[i : i + 300]
            ]
            req = SubscribeCandlesRequest(subscription_action=action, instruments=instruments, waiting_close=False)
            if source := _candle_source():
                req.candle_source_type = source
            out.append(MarketDataRequest(subscribe_candles_request=req))
        return out

    def subscribe(self, pairs: list[tuple[str, str]]) -> None:
        for req in self._request(SubscriptionAction.SUBSCRIPTION_ACTION_SUBSCRIBE, pairs):
            self._queue.put_nowait(req)

    def unsubscribe(self, pairs: list[tuple[str, str]]) -> None:
        for req in self._request(SubscriptionAction.SUBSCRIPTION_ACTION_UNSUBSCRIBE, pairs):
            self._queue.put_nowait(req)

    def close(self) -> None:
        self._queue.put_nowait(None)

    async def _requests(self) -> AsyncIterator[MarketDataRequest]:
        # ping раз в 30 с: по его отсутствию видно, что соединение умерло
        yield MarketDataRequest(ping_settings=PingDelaySettings(ping_delay_ms=30_000))
        while True:
            req = await self._queue.get()
            if req is None:
                return
            yield req

    async def events(self) -> AsyncIterator[StreamCandle | StreamStatus]:
        try:
            async for resp in self._client.market_data_stream.market_data_stream(self._requests()):
                if isinstance(resp.candle, Candle):
                    c = resp.candle
                    tf = _SUB_TO_TF.get(SubscriptionInterval(c.interval).name)
                    if tf is None:
                        continue
                    yield StreamCandle(
                        uid=c.instrument_uid,
                        tf=tf,
                        candle=CandleData(
                            ts=_utc(c.time),
                            open=q2f(c.open),
                            high=q2f(c.high),
                            low=q2f(c.low),
                            close=q2f(c.close),
                            volume=int(c.volume),
                            volume_buy=_opt_int(c.volume_buy),
                            volume_sell=_opt_int(c.volume_sell),
                            is_complete=False,
                            last_trade_ts=_utc(c.last_trade_ts),
                        ),
                    )
                elif isinstance(resp.subscribe_candles_response, SubscribeCandlesResponse):
                    for sub in resp.subscribe_candles_response.candles_subscriptions:
                        tf = _SUB_TO_TF.get(SubscriptionInterval(sub.interval).name, "")
                        ok = sub.subscription_status.name == "SUBSCRIPTION_STATUS_SUCCESS"
                        yield StreamStatus("subscribed" if ok else "failed", sub.instrument_uid, tf, sub.subscription_status.name)
                elif isinstance(resp.ping, Ping):
                    yield StreamStatus("ping")
        except AioRequestError as exc:
            raise ConnectionError(f"стрим T-Invest: {_error_text(exc)}") from exc


class TInvestSource:
    """Рыночные данные T-Invest: справочник, история, поток."""

    name = "tinvest"

    def __init__(self, token: str | None = None) -> None:
        self.token = token or config.TINVEST_TOKEN
        if not self.token:
            raise RuntimeError("не задан TINVEST_TOKEN (см. .env.example)")
        self._cm: AsyncClient | None = None
        self.client = None
        self._instruments: dict[str, InstrumentInfo] = {}

    async def start(self) -> None:
        if self.client is None:
            self._cm = AsyncClient(self.token, app_name=config.APP_NAME, target=INVEST_GRPC_API)
            self.client = await self._cm.__aenter__()

    async def close(self) -> None:
        if self._cm is not None:
            await self._cm.__aexit__(None, None, None)
            self._cm = self.client = None

    async def _call(self, coro):
        try:
            return await coro
        except AioRequestError as exc:
            if limited := _rate_limited(exc):
                raise limited from exc
            if exc.code in (StatusCode.NOT_FOUND, StatusCode.INVALID_ARGUMENT):
                raise InstrumentNotFound(_error_text(exc)) from exc
            raise RuntimeError(f"T-Invest: {_error_text(exc)}") from exc

    # ── справочник ──
    async def resolve(self, ident: str) -> InstrumentInfo:
        ident = ident.strip()
        if ident in self._instruments:
            return self._instruments[ident]
        await self.start()
        if _UID_RE.match(ident):
            kw = {"id_type": InstrumentIdType.INSTRUMENT_ID_TYPE_UID, "id": ident}
        elif "_" in ident:
            ticker, class_code = ident.rsplit("_", 1)
            kw = {"id_type": InstrumentIdType.INSTRUMENT_ID_TYPE_TICKER, "class_code": class_code.upper(), "id": ticker.upper()}
        else:
            kw = {"id_type": InstrumentIdType.INSTRUMENT_ID_TYPE_FIGI, "id": ident.upper()}
        try:
            resp = await self._call(self.client.instruments.get_instrument_by(**kw))
        except InstrumentNotFound as exc:
            raise InstrumentNotFound(f"{ident}: инструмент не найден ({exc}); формат — TICKER_CLASSCODE, например SBER_TQBR") from exc
        i = resp.instrument
        brand = getattr(i, "brand", None)
        info = InstrumentInfo(
            uid=i.uid,
            ticker=i.ticker,
            class_code=i.class_code,
            figi=i.figi,
            isin=i.isin,
            name=i.name,
            instrument_type=i.instrument_type,
            currency=i.currency,
            lot=i.lot or 1,
            min_price_increment=q2f(i.min_price_increment),
            exchange=_REAL_EXCHANGE.get(int(getattr(i.real_exchange, "value", i.real_exchange) or 0), "UNKNOWN"),
            trading_schedule=i.exchange,
            first_1min_candle_date=_utc(i.first_1min_candle_date),
            first_1day_candle_date=_utc(i.first_1day_candle_date),
            api_trade_available=bool(i.api_trade_available_flag),
            for_qual_investor=bool(i.for_qual_investor_flag),
            logo_name=getattr(brand, "logo_name", "") or "",
        )
        self._instruments[ident] = self._instruments[info.uid] = info
        return info

    async def find(self, query: str) -> list[dict]:
        await self.start()
        resp = await self._call(self.client.instruments.find_instrument(query=query, api_trade_available_flag=True))
        return [
            {
                "symbol": f"{i.ticker}_{i.class_code}",
                "name": i.name,
                "type": i.instrument_type,
                "uid": i.uid,
                "qual_only": bool(i.for_qual_investor_flag),
            }
            for i in resp.instruments
        ]

    async def listing(self, kind: str) -> list[dict]:
        """Справочник: shares | etfs | futures | currencies."""
        await self.start()
        method = {"shares": "shares", "etfs": "etfs", "futures": "futures", "currencies": "currencies"}[kind]
        resp = await self._call(getattr(self.client.instruments, method)(instrument_status=InstrumentStatus.INSTRUMENT_STATUS_BASE))
        return [
            {
                "symbol": f"{i.ticker}_{i.class_code}",
                "name": i.name,
                "class_code": i.class_code,
                "tradable": bool(i.api_trade_available_flag),
                "qual_only": bool(i.for_qual_investor_flag),
            }
            for i in resp.instruments
        ]

    # ── история ──
    async def get_candles(self, uid: str, tf: str, start: datetime, end: datetime) -> list[CandleData]:
        await self.start()
        resp = await self._call(
            self.client.market_data.get_candles(
                instrument_id=uid,
                from_=start,
                to=end,
                interval=CandleInterval[timeframes.get(tf).candle_interval],
                candle_source_type=_candle_source(),
            )
        )
        return [
            CandleData(
                ts=_utc(c.time),
                open=q2f(c.open),
                high=q2f(c.high),
                low=q2f(c.low),
                close=q2f(c.close),
                volume=int(c.volume),
                volume_buy=_opt_int(c.volume_buy),
                volume_sell=_opt_int(c.volume_sell),
                is_complete=bool(c.is_complete),
            )
            for c in resp.candles
        ]

    # ── поток ──
    def open_stream(self) -> TInvestStream:
        if self.client is None:
            raise RuntimeError("TInvestSource.start() не вызван")
        return TInvestStream(self.client)


class TInvestTrader:
    """Заявки и позиции робота: боевой счёт или песочница (как в investRobot)."""

    def __init__(self, sandbox: bool, account_id: str | None = None, token: str | None = None) -> None:
        self.sandbox = sandbox
        self.token = token or (config.TINVEST_SANDBOX_TOKEN if sandbox else None) or config.TINVEST_TOKEN
        if not self.token:
            raise RuntimeError("не задан TINVEST_TOKEN")
        self.account_id = account_id or config.TINVEST_ACCOUNT_ID
        self._cm = None
        self.client = None

    async def start(self) -> None:
        if self.client is None:
            target = INVEST_GRPC_API_SANDBOX if self.sandbox else INVEST_GRPC_API
            self._cm = AsyncClient(self.token, app_name=config.APP_NAME, target=target)
            self.client = await self._cm.__aenter__()

    async def close(self) -> None:
        if self._cm is not None:
            await self._cm.__aexit__(None, None, None)
            self._cm = self.client = None

    async def accounts(self) -> list[dict]:
        await self.start()
        resp = await (self.client.sandbox.get_sandbox_accounts() if self.sandbox else self.client.users.get_accounts())
        return [
            {"id": a.id, "name": a.name, "type": a.type.name, "status": a.status.name, "access": a.access_level.name}
            for a in resp.accounts
        ]

    async def validate_account(self) -> None:
        """Счёт существует, открыт и доступен на торговлю (проверки из investRobot)."""
        if not self.account_id:
            raise RuntimeError("не задан счёт: TINVEST_ACCOUNT_ID в .env или account_id робота")
        accounts = {a["id"]: a for a in await self.accounts()}
        acc = accounts.get(self.account_id)
        if acc is None:
            where = "песочнице" if self.sandbox else "боевом контуре"
            raise RuntimeError(f"счёт {self.account_id} не найден в {where}")
        if acc["status"] != "ACCOUNT_STATUS_OPEN":
            raise RuntimeError(f"счёт {self.account_id} не открыт: {acc['status']}")
        if not self.sandbox and acc["access"] != "ACCOUNT_ACCESS_LEVEL_FULL_ACCESS":
            raise RuntimeError(f"токен не даёт торговать по счёту {self.account_id}: {acc['access']}")

    async def open_sandbox_account(self, rub: float = 1_000_000) -> str:
        await self.start()
        acc = await self.client.sandbox.open_sandbox_account()
        units = int(rub)
        await self.client.sandbox.sandbox_pay_in(account_id=acc.account_id, amount=MoneyValue(currency="rub", units=units, nano=0))
        return acc.account_id

    async def position_lots(self, uid: str, lot: int) -> int:
        await self.start()
        get = self.client.sandbox.get_sandbox_positions if self.sandbox else self.client.operations.get_positions
        resp = await get(account_id=self.account_id)
        for sec in resp.securities:
            if sec.instrument_uid == uid:
                return int(sec.balance) // max(lot, 1)
        return 0

    async def post_market_order(self, uid: str, lots: int, client_order_id: str) -> OrderResult:
        """lots > 0 — покупка, < 0 — продажа."""
        await self.start()
        post = self.client.sandbox.post_sandbox_order if self.sandbox else self.client.orders.post_order
        try:
            r = await post(
                instrument_id=uid,
                quantity=abs(lots),
                direction=OrderDirection.ORDER_DIRECTION_BUY if lots > 0 else OrderDirection.ORDER_DIRECTION_SELL,
                account_id=self.account_id,
                order_type=OrderType.ORDER_TYPE_MARKET,
                order_id=client_order_id,
            )
        except AioRequestError as exc:
            raise RuntimeError(f"заявка отклонена: {_error_text(exc)}") from exc
        return self._order_result(r)

    async def order_state(self, order_id: str) -> OrderResult:
        await self.start()
        get = self.client.sandbox.get_sandbox_order_state if self.sandbox else self.client.orders.get_order_state
        return self._order_result(await get(account_id=self.account_id, order_id=order_id))

    @staticmethod
    def _order_result(r) -> OrderResult:
        return OrderResult(
            order_id=r.order_id,
            status=_STATUS.get(r.execution_report_status, "new"),
            lots_requested=int(r.lots_requested),
            lots_executed=int(r.lots_executed),
            executed_price=q2f(getattr(r, "executed_order_price", None)),
            total_amount=q2f(getattr(r, "total_order_amount", None)),
            commission=q2f(getattr(r, "executed_commission", None)),
        )
