"""Проверка наличия данных и параллельная догрузка истории.

Единица работы — кусок истории (окно одного запроса GetCandles, см. timeframes.py).
Кусок, сверенный с T-Invest после своего окончания, записывается в sync_chunks.
Отсюда четыре источника задач, все в одну очередь с приоритетами:

  0  обрыв потока     — сразу после переподключения: весь период обрыва;
  1  последние сутки  — раз в RECENT_CHECK_EVERY (и при старте);
  2  пропуски         — раз в GAP_SCAN_EVERY: куски за HISTORY_YEARS лет, которых нет в sync_chunks;
  3  старая история   — раз в DEEP_RECHECK_EVERY: давно не сверявшиеся куски.

Задачи выполняют BACKFILL_WORKERS воркеров параллельно, с общим лимитом
CANDLES_REQUESTS_PER_MINUTE. Пишутся только свечи, которые отдал источник:
пустой кусок (выходной, ночь) — тоже результат, он помечается сверенным.

Все интервалы и лимиты читаются из config на ходу: их меняют в интерфейсе
(окно «Настройки»), и новое значение действует в течение нескольких секунд.
"""

from __future__ import annotations

import asyncio
import itertools
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Callable

from .. import config, timeframes
from ..db.store import Store
from ..models import MarketSource, RateLimited

log = logging.getLogger(__name__)

PRIO_URGENT, PRIO_RECENT, PRIO_GAP, PRIO_DEEP = 0, 1, 2, 3
PRIO_NAMES = {PRIO_URGENT: "обрыв потока", PRIO_RECENT: "последние свечи", PRIO_GAP: "пропуски", PRIO_DEEP: "перепроверка"}
MAX_ATTEMPTS = 5


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


@dataclass
class Inst:
    """Инструмент watch-листа в том виде, который нужен сборщику."""

    id: int
    uid: str
    symbol: str
    first_1min: datetime | None
    first_1day: datetime | None

    def history_start(self, tf: timeframes.TF, now: datetime) -> datetime:
        start = now - timedelta(days=365.25 * config.HISTORY_YEARS)
        first = self.first_1min if tf.intraday else self.first_1day
        return max(start, first) if first else start


@dataclass(order=True)
class Job:
    priority: int
    seq: int
    instrument_id: int = field(compare=False)
    tf: str = field(compare=False)
    chunk_start: datetime = field(compare=False)
    attempts: int = field(default=0, compare=False)

    @property
    def key(self) -> tuple:
        return self.instrument_id, self.tf, self.chunk_start


class RateLimiter:
    """Не чаще per_minute запросов в минуту на все воркеры; pause() — когда источник просит подождать."""

    def __init__(self, per_minute: int) -> None:
        self.set_rate(per_minute)
        self._next = 0.0
        self._lock = asyncio.Lock()

    def set_rate(self, per_minute: int) -> None:
        self.interval = 60.0 / max(per_minute, 1)

    async def wait(self) -> None:
        async with self._lock:
            now = time.monotonic()
            at = max(now, self._next)
            self._next = at + self.interval
        if at > now:
            await asyncio.sleep(at - now)

    def pause(self, seconds: float) -> None:
        self._next = max(self._next, time.monotonic() + seconds)


class Backfiller:
    def __init__(self, store: Store, source: MarketSource, instruments: Callable[[], dict[int, Inst]], tfs: list[str]) -> None:
        self.store = store
        self.source = source
        self.instruments = instruments
        self.tfs = [tf.code for tf in timeframes.configured(tfs)]
        self.limiter = RateLimiter(config.CANDLES_REQUESTS_PER_MINUTE)
        self._workers: dict[int, asyncio.Task] = {}
        self.queue: asyncio.PriorityQueue[Job] = asyncio.PriorityQueue()
        self.pending: dict[tuple, int] = {}
        self._seq = itertools.count()
        self._scan_now = asyncio.Event()
        self.stats = {"requests": 0, "candles_written": 0, "chunks_marked": 0, "errors": 0, "rate_limited": 0,
                      "last_error": None, "last_scan": None, "last_recent": None, "last_deep": None, "missing_found": 0}

    # ── постановка задач ────────────────────────────────────────────────────
    def enqueue(self, instrument_id: int, tf: str, chunk_start: datetime, priority: int) -> bool:
        key = (instrument_id, tf, chunk_start)
        if key in self.pending and self.pending[key] <= priority:
            return False
        self.pending[key] = priority
        self.queue.put_nowait(Job(priority, next(self._seq), instrument_id, tf, chunk_start))
        return True

    def request_range(self, pairs: list[tuple[int, str]], start: datetime, end: datetime | None = None,
                      priority: int = PRIO_URGENT) -> int:
        """Сверить с источником период [start, end) — например, время обрыва потока."""
        end = end or utcnow()
        n = 0
        for iid, code in pairs:
            tf = timeframes.get(code)
            for cs, _ in timeframes.iter_chunks(tf, start - tf.delta, end):
                n += self.enqueue(iid, code, cs, priority)
        return n

    def check_recent(self, instrument_ids: list[int] | None = None) -> int:
        now = utcnow()
        insts = self.instruments()
        n = 0
        for iid in instrument_ids or list(insts):
            for code in self.tfs:
                tf = timeframes.get(code)
                window = max(config.RECENT_CHECK_WINDOW, 3 * tf.delta)
                for cs, _ in timeframes.iter_chunks(tf, now - window, now):
                    n += self.enqueue(iid, code, cs, PRIO_RECENT)
        self.stats["last_recent"] = now
        return n

    async def scan_gaps(self) -> int:
        """Найти куски, которых нет в sync_chunks, и поставить их в очередь (новые — первыми)."""
        now = utcnow()
        insts = list(self.instruments().values())
        budget = config.GAP_SCAN_MAX_JOBS - len(self.pending)
        if budget <= 0 or not insts:
            return 0
        per_pair = max(50, budget // max(1, len(insts) * len(self.tfs)))
        found = 0
        # крупные таймфреймы первыми: дёшево (один запрос — год дневок) и сразу полезно
        for code in sorted(self.tfs, key=lambda c: -timeframes.get(c).seconds):
            tf = timeframes.get(code)
            last = tf.chunk_start(now) - timedelta(seconds=tf.window)  # последний закончившийся кусок
            for inst in insts:
                if budget <= 0:
                    break
                first = tf.chunk_start(inst.history_start(tf, now))
                if last < first:
                    continue
                missing = await self.store.missing_chunks(inst.id, code, first, last, tf.window, min(per_pair, budget))
                for cs in missing:
                    if self.enqueue(inst.id, code, cs, PRIO_GAP):
                        found += 1
                        budget -= 1
        self.stats["last_scan"] = now
        self.stats["missing_found"] = found
        if found:
            log.info("догрузка: найдено %d несверенных кусков истории", found)
        return found

    async def recheck_old(self) -> int:
        insts = self.instruments()
        if not insts:
            return 0
        rows = await self.store.stale_chunks(list(insts), self.tfs, utcnow() - config.DEEP_RECHECK_MAX_AGE, config.DEEP_RECHECK_BATCH)
        n = sum(self.enqueue(r["instrument_id"], r["tf"], r["chunk_start"], PRIO_DEEP) for r in rows)
        self.stats["last_deep"] = utcnow()
        if n:
            log.info("перепроверка старой истории: %d кусков в очереди", n)
        return n

    def trigger_scan(self) -> None:
        self._scan_now.set()

    def set_timeframes(self, tfs: list[str]) -> None:
        """Таймфреймы изменили в настройках: задачи убранных отбрасываются воркерами, новые найдёт поиск пропусков."""
        self.tfs = [tf.code for tf in timeframes.configured(tfs)]
        for key in [k for k in self.pending if k[1] not in self.tfs]:
            del self.pending[key]

    def apply_settings(self) -> None:
        """Перечитать лимит запросов и число воркеров из config."""
        self.limiter.set_rate(config.CANDLES_REQUESTS_PER_MINUTE)
        if self._workers:
            self._resize_workers()

    def _resize_workers(self) -> None:
        for i in range(config.BACKFILL_WORKERS):
            t = self._workers.get(i)
            if t is None or t.done():
                self._workers[i] = asyncio.create_task(self._worker(i), name=f"backfill-{i}")
        # лишние воркеры (номер >= BACKFILL_WORKERS) завершаются сами, вернув взятую задачу в очередь

    # ── выполнение ──────────────────────────────────────────────────────────
    async def _worker(self, n: int = 0) -> None:
        while True:
            job = await self.queue.get()
            if n >= config.BACKFILL_WORKERS:  # число воркеров уменьшили в настройках
                self.queue.put_nowait(job)
                self._workers.pop(n, None)
                return
            if self.pending.get(job.key) != job.priority:
                continue  # устаревший дубль: этот кусок уже стоит с более высоким приоритетом или сделан
            if job.instrument_id not in self.instruments() or job.tf not in self.tfs:
                self.pending.pop(job.key, None)
                continue  # инструмент убрали из watch-листа или таймфрейм — из настроек
            try:
                await self._run(job)
            except asyncio.CancelledError:
                raise
            except RateLimited as exc:
                self.stats["rate_limited"] += 1
                self.limiter.pause(exc.retry_after)
                self._requeue(job, 0)
                continue
            except Exception as exc:  # noqa: BLE001
                job.attempts += 1
                self.stats["errors"] += 1
                self.stats["last_error"] = f"{utcnow():%H:%M:%S} {job.tf} {job.chunk_start:%Y-%m-%d}: {exc}"
                if job.attempts < MAX_ATTEMPTS:
                    log.warning("догрузка %s %s с %s: %s (повтор %d)", job.instrument_id, job.tf, job.chunk_start, exc, job.attempts)
                    self._requeue(job, min(300, 5 * 2**job.attempts))
                else:
                    log.error("догрузка %s %s с %s не удалась: %s", job.instrument_id, job.tf, job.chunk_start, exc)
                    await self.store.log_event("ERROR", f"догрузка {job.tf} с {job.chunk_start:%Y-%m-%d} не удалась: {exc}")
                    self.pending.pop(job.key, None)
                continue
            self.pending.pop(job.key, None)

    def _requeue(self, job: Job, delay: float) -> None:
        def put() -> None:
            if self.pending.get(job.key) == job.priority:
                self.queue.put_nowait(Job(job.priority, next(self._seq), job.instrument_id, job.tf, job.chunk_start, job.attempts))

        if delay:
            asyncio.get_running_loop().call_later(delay, put)
        else:
            put()

    async def _run(self, job: Job) -> None:
        inst = self.instruments()[job.instrument_id]
        tf = timeframes.get(job.tf)
        now = utcnow()
        chunk_end = tf.chunk_end(job.chunk_start)
        end = min(chunk_end, now)
        await self.limiter.wait()
        self.stats["requests"] += 1
        candles = await self.source.get_candles(inst.uid, job.tf, job.chunk_start, end)
        closed = [c for c in candles if c.is_complete and tf.period_end(c.ts) <= now and job.chunk_start <= c.ts < chunk_end]
        inserted, updated = await self.store.upsert_candles(job.instrument_id, job.tf, closed, src=2)
        self.stats["candles_written"] += inserted + updated
        complete = len(closed) == len([c for c in candles if job.chunk_start <= c.ts < chunk_end])
        if chunk_end <= now - config.CLOSE_GRACE and complete:
            await self.store.mark_chunks([(job.instrument_id, job.tf, job.chunk_start, chunk_end, len(closed), inserted + updated)])
            self.stats["chunks_marked"] += 1
        if (inserted or updated) and job.priority in (PRIO_URGENT, PRIO_DEEP):
            log.info("%s %s с %s: добавлено %d, исправлено %d (%s)", inst.symbol, job.tf, job.chunk_start,
                     inserted, updated, PRIO_NAMES[job.priority])

    # ── циклы ───────────────────────────────────────────────────────────────
    async def run(self) -> None:
        self._resize_workers()
        loops = [
            asyncio.create_task(self._periodic(self._recent_async, lambda: config.RECENT_CHECK_EVERY), name="recent-check"),
            asyncio.create_task(self._periodic(self.scan_gaps, lambda: config.GAP_SCAN_EVERY, wake=self._scan_now), name="gap-scan"),
            asyncio.create_task(self._periodic(self.recheck_old, lambda: config.DEEP_RECHECK_EVERY, first_delay=600), name="deep-recheck"),
        ]
        try:
            await asyncio.gather(*loops)
        finally:
            for t in loops + list(self._workers.values()):
                t.cancel()
            await asyncio.gather(*loops, *self._workers.values(), return_exceptions=True)
            self._workers.clear()

    async def _recent_async(self) -> int:
        return self.check_recent()

    async def _periodic(self, fn, interval: Callable[[], timedelta], first_delay: float = 0,
                        wake: asyncio.Event | None = None) -> None:
        """fn раз в interval(). Интервал перечитывается каждые ≤5 с — его можно поменять в настройках на ходу;
        wake — событие, по которому fn запускается сразу."""
        if first_delay:
            await asyncio.sleep(first_delay)
        while True:
            if wake is not None:
                wake.clear()
            started = time.monotonic()
            try:
                await fn()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                log.exception("%s: %s", getattr(fn, "__name__", fn), exc)
            while (left := interval().total_seconds() - (time.monotonic() - started)) > 0:
                if wake is None:
                    await asyncio.sleep(min(left, 5))
                    continue
                try:
                    await asyncio.wait_for(wake.wait(), min(left, 5))
                    break
                except asyncio.TimeoutError:
                    pass

    def status(self) -> dict:
        by_prio: dict[str, int] = {}
        for prio in self.pending.values():
            by_prio[PRIO_NAMES[prio]] = by_prio.get(PRIO_NAMES[prio], 0) + 1
        return {**self.stats, "queued": len(self.pending), "queued_by_reason": by_prio,
                "workers": len(self._workers), "requests_per_minute": config.CANDLES_REQUESTS_PER_MINUTE}
