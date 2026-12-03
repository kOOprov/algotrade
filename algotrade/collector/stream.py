"""Поток свечей в реальном времени: T-Invest MarketDataStream → PostgreSQL.

Текущая свеча (ещё не закрытая) хранится в candles_live и рассылается графику
(NOTIFY candle_live) каждые LIVE_FLUSH_SECONDS. В таблицу candles свеча попадает
после закрытия: когда пришла свеча следующего периода либо когда период кончился
и прошло CLOSE_GRACE. Позже сверка с историей (backfill) уточняет её значения.

После обрыва стрим переподключается с паузой 1→60 с, а период обрыва сразу
ставится в догрузку — параллельно с уже восстановленным потоком.
"""

from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from datetime import datetime, timezone
from typing import Callable

from .. import config, timeframes
from ..db.store import Store
from ..models import CandleData, MarketSource, StreamCandle, StreamStatus

log = logging.getLogger(__name__)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class LiveBook:
    """Текущие свечи по (instrument_id, tf) и закрытие свечей."""

    def __init__(self, store: Store, base_tf: str) -> None:
        self.store = store
        self.base_tf = base_tf
        self.live: dict[tuple[int, str], CandleData] = {}
        self._dirty: set[tuple[int, str]] = set()
        self._closed: list[tuple[int, str, CandleData]] = []
        self._removed: list[tuple[int, str, datetime]] = []
        self.closed_total = 0
        self.updates_total = 0
        self.last_update: datetime | None = None

    async def restore(self) -> None:
        """После перезапуска: незакрытые свечи из candles_live — обратно в память."""
        for r in await self.store.live():
            c = CandleData(ts=r["ts"], open=r["open"], high=r["high"], low=r["low"], close=r["close"],
                           volume=r["volume"], is_complete=False, last_trade_ts=r["last_trade_ts"])
            self.live[(r["instrument_id"], r["tf"])] = c
        self.finalize(utcnow())

    def on_candle(self, iid: int, tf: str, c: CandleData) -> None:
        key = (iid, tf)
        cur = self.live.get(key)
        if cur is not None:
            if c.ts < cur.ts:
                return  # запоздавшее обновление уже закрытой свечи
            if c.ts > cur.ts:
                self._close(iid, tf, cur)
        self.live[key] = c
        self._dirty.add(key)
        self.updates_total += 1
        self.last_update = utcnow()

    def _close(self, iid: int, tf: str, c: CandleData) -> None:
        c.is_complete = True
        self._closed.append((iid, tf, c))
        self._removed.append((iid, tf, c.ts))

    def finalize(self, now: datetime) -> None:
        """Закрыть свечи, период которых закончился (новых сделок могло и не быть)."""
        for key, c in list(self.live.items()):
            if timeframes.get(key[1]).period_end(c.ts) + config.CLOSE_GRACE <= now:
                del self.live[key]
                self._dirty.discard(key)
                self._close(key[0], key[1], c)

    def drop(self, instrument_ids: set[int]) -> None:
        for key in [k for k in self.live if k[0] in instrument_ids]:
            del self.live[key]
            self._dirty.discard(key)

    def drop_timeframes(self, keep: set[str]) -> None:
        """Таймфрейм убрали из сбора: его текущие свечи больше не ведём."""
        for key in [k for k in self.live if k[1] not in keep]:
            del self.live[key]
            self._dirty.discard(key)

    async def flush(self) -> None:
        closed, self._closed = self._closed, []
        removed, self._removed = self._removed, []
        dirty, self._dirty = self._dirty, set()
        if closed:
            records = [(iid, tf, c.ts, c.open, c.high, c.low, c.close, c.volume, c.volume_buy, c.volume_sell, 1)
                       for iid, tf, c in closed]
            await self.store.upsert_candle_records(records, overwrite_history=False)
            self.closed_total += len(closed)
            await self.store.notify_list("candle_closed", [{"i": iid, "tf": tf, "t": c.ts.isoformat()} for iid, tf, c in closed])
        if removed:
            await self.store.delete_live(removed)
        rows = [(k, self.live[k]) for k in dirty if k in self.live]
        if rows:
            await self.store.upsert_live([
                (iid, tf, c.ts, c.open, c.high, c.low, c.close, c.volume, c.last_trade_ts) for (iid, tf), c in rows
            ])
            await self.store.notify_list("candle_live", [
                {"i": iid, "t": int(c.ts.timestamp()), "o": c.open, "h": c.high, "l": c.low, "c": c.close, "v": c.volume,
                 "lt": c.last_trade_ts.timestamp() if c.last_trade_ts else None}
                for (iid, tf), c in rows if tf == self.base_tf
            ])


class StreamShard:
    """Один стрим T-Invest на часть подписок (не больше STREAM_MAX_SUBSCRIPTIONS)."""

    def __init__(self, n: int, source: MarketSource, book: LiveBook, uid_map: Callable[[], dict[str, int]],
                 on_gap: Callable[[list[tuple[str, str]], datetime], None], store: Store) -> None:
        self.n = n
        self.source = source
        self.book = book
        self.uid_map = uid_map
        self.on_gap = on_gap
        self.store = store
        self.pairs: set[tuple[str, str]] = set()
        self.stream = None
        self.connected = False
        self.reconnects = 0
        self.last_message: datetime | None = None
        self.last_error: str | None = None
        self.failed: dict[tuple[str, str], str] = {}

    def add(self, pairs: set[tuple[str, str]]) -> None:
        new = pairs - self.pairs
        self.pairs |= new
        if new and self.stream is not None:
            self.stream.subscribe(sorted(new))

    def remove(self, pairs: set[tuple[str, str]]) -> None:
        gone = pairs & self.pairs
        self.pairs -= gone
        for p in gone:
            self.failed.pop(p, None)
        if gone and self.stream is not None:
            self.stream.unsubscribe(sorted(gone))

    async def run(self) -> None:
        backoff = 1.0
        down_since: datetime | None = None
        while True:
            stream = None
            try:
                while not self.pairs:
                    await asyncio.sleep(1)
                stream = self.source.open_stream()
                self.stream = stream
                stream.subscribe(sorted(self.pairs))
                events = stream.events().__aiter__()
                while True:
                    ev = await asyncio.wait_for(events.__anext__(), config.STREAM_IDLE_TIMEOUT.total_seconds())
                    self.last_message = utcnow()
                    if not self.connected:
                        self.connected, backoff = True, 1.0
                        if down_since is not None:
                            # период обрыва — в догрузку, параллельно с восстановленным потоком
                            log.info("стрим %d восстановлен; догружаю период обрыва с %s", self.n, down_since)
                            await self.store.log_event("INFO", f"поток восстановлен, догружаю данные с {down_since:%H:%M:%S} UTC")
                            self.on_gap(sorted(self.pairs), down_since)
                            down_since = None
                    self._handle(ev)
            except asyncio.CancelledError:
                raise
            except StopAsyncIteration:
                self.last_error = "стрим закрыт сервером"
            except asyncio.TimeoutError:
                self.last_error = f"нет данных и ping дольше {idle:.0f} с"
            except Exception as exc:  # noqa: BLE001
                self.last_error = str(exc) or type(exc).__name__
            finally:
                self.stream = None
                if stream is not None:
                    stream.close()
            if self.connected or down_since is None:
                down_since = self.last_message or utcnow()
            self.connected = False
            self.reconnects += 1
            log.warning("стрим %d: %s — переподключение через %.0f с", self.n, self.last_error, backoff)
            await self.store.log_event("WARNING", f"поток T-Invest прервался: {self.last_error}; переподключаюсь")
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 60.0)

    def _handle(self, ev: StreamCandle | StreamStatus) -> None:
        if isinstance(ev, StreamCandle):
            iid = self.uid_map().get(ev.uid)
            if iid is not None and (ev.uid, ev.tf) in self.pairs and ev.candle.ts is not None:
                self.book.on_candle(iid, ev.tf, ev.candle)
        elif ev.kind == "failed":
            self.failed[(ev.uid, ev.tf)] = ev.message
            log.warning("подписка %s %s не удалась: %s", ev.uid, ev.tf, ev.message)
        elif ev.kind == "subscribed":
            self.failed.pop((ev.uid, ev.tf), None)

    def status(self) -> dict:
        return {"n": self.n, "subscriptions": len(self.pairs), "connected": self.connected, "reconnects": self.reconnects,
                "last_message": self.last_message, "last_error": self.last_error, "failed": len(self.failed)}


class StreamManager:
    """Раскладывает подписки по стримам и меняет их на лету при изменении watch-листа."""

    def __init__(self, source: MarketSource, book: LiveBook, uid_map, on_gap, store: Store) -> None:
        self.source, self.book, self.uid_map, self.on_gap, self.store = source, book, uid_map, on_gap, store
        self.shards: list[StreamShard] = []
        self.tasks: list[asyncio.Task] = []

    def set_pairs(self, desired: set[tuple[str, str]]) -> None:
        current = set().union(*(s.pairs for s in self.shards)) if self.shards else set()
        for shard in self.shards:
            shard.remove(current - desired)
        todo = sorted(desired - current)
        cap = config.STREAM_MAX_SUBSCRIPTIONS
        for shard in self.shards:
            free = cap - len(shard.pairs)
            if free > 0 and todo:
                shard.add(set(todo[:free]))
                todo = todo[free:]
        while todo:
            shard = StreamShard(len(self.shards) + 1, self.source, self.book, self.uid_map, self.on_gap, self.store)
            shard.add(set(todo[:cap]))
            todo = todo[cap:]
            self.shards.append(shard)
            self.tasks.append(asyncio.create_task(shard.run(), name=f"stream-{shard.n}"))

    def status(self) -> list[dict]:
        return [s.status() for s in self.shards]

    def failed(self) -> dict[tuple[str, str], str]:
        out: dict = defaultdict(str)
        for s in self.shards:
            out.update(s.failed)
        return dict(out)

    async def close(self) -> None:
        for t in self.tasks:
            t.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
