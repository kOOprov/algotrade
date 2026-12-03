"""Сборщик данных: поток реального времени + проверка наличия данных и догрузка.

Watch-лист читается из БД; при его изменении (NOTIFY watchlist от интерфейса или
команды `watch`) подписки меняются на лету, а по новым инструментам сразу
запускается сверка последних свечей и поиск пропусков истории.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone

from .. import config, settings, timeframes
from ..db.store import Listener, Store
from ..models import MarketSource
from .backfill import PRIO_URGENT, Backfiller, Inst
from .stream import LiveBook, StreamManager

log = logging.getLogger(__name__)


class Collector:
    def __init__(self, store: Store, source: MarketSource, tfs: list[str] | None = None) -> None:
        self.store = store
        self.source = source
        self.tfs = [tf.code for tf in timeframes.configured(tfs or config.TIMEFRAMES)]
        self.base_tf = self.tfs[0]
        self.insts: dict[int, Inst] = {}
        self.uids: dict[str, int] = {}
        self.book = LiveBook(store, self.base_tf)
        self.backfill = Backfiller(store, source, lambda: self.insts, self.tfs)
        self.streams = StreamManager(source, self.book, lambda: self.uids, self._on_gap, store)
        self.started_at = datetime.now(timezone.utc)

    def _on_gap(self, pairs: list[tuple[str, str]], since: datetime) -> None:
        ids = [(self.uids[uid], tf) for uid, tf in pairs if uid in self.uids]
        n = self.backfill.request_range(ids, since, priority=PRIO_URGENT)
        log.info("обрыв потока с %s: %d кусков на догрузку", since, n)

    async def reload_watchlist(self) -> None:
        rows = await self.store.watchlist()
        insts = {
            r["id"]: Inst(r["id"], r["uid"], f"{r['ticker']}_{r['class_code']}", r["first_1min_candle_date"], r["first_1day_candle_date"])
            for r in rows
        }
        added = set(insts) - set(self.insts)
        removed = set(self.insts) - set(insts)
        self.insts = insts
        self.uids = {i.uid: i.id for i in insts.values()}
        self.streams.set_pairs({(i.uid, tf) for i in insts.values() for tf in self.tfs})
        if removed:
            self.book.drop(removed)
        if added:
            log.info("watch-лист: %d инструментов (+%d, -%d)", len(insts), len(added), len(removed))
            self.backfill.check_recent(sorted(added))
            self.backfill.trigger_scan()
        elif removed:
            log.info("watch-лист: %d инструментов (-%d)", len(insts), len(removed))

    async def apply_settings(self, changed: set[str]) -> None:
        """Настройки изменили в интерфейсе (см. settings.py)."""
        self.backfill.apply_settings()
        if "TIMEFRAMES" in changed:
            tfs = [tf.code for tf in timeframes.configured(config.TIMEFRAMES)]
            added = set(tfs) - set(self.tfs)
            self.tfs = tfs
            self.base_tf = self.book.base_tf = tfs[0]
            self.book.drop_timeframes(set(tfs))
            self.backfill.set_timeframes(tfs)
            self.streams.set_pairs({(i.uid, tf) for i in self.insts.values() for tf in tfs})
            log.info("таймфреймы сбора: %s", ", ".join(tfs))
            if added:
                self.backfill.check_recent()
        if changed & {"TIMEFRAMES", "HISTORY_YEARS", "GAP_SCAN_MAX_JOBS"}:
            self.backfill.trigger_scan()

    async def _flusher(self) -> None:
        while True:
            await asyncio.sleep(config.LIVE_FLUSH_SECONDS)
            try:
                self.book.finalize(datetime.now(timezone.utc))
                await self.book.flush()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                log.exception("запись текущих свечей: %s", exc)

    def status(self) -> dict:
        return {
            "source": config.DATA_SOURCE,
            "started_at": self.started_at,
            "timeframes": self.tfs,
            "instruments": len(self.insts),
            "streams": self.streams.status(),
            "failed_subscriptions": [f"{uid} {tf}: {msg}" for (uid, tf), msg in list(self.streams.failed().items())[:20]],
            "live_candles": len(self.book.live),
            "live_updates": self.book.updates_total,
            "last_update": self.book.last_update,
            "closed_candles": self.book.closed_total,
            "backfill": self.backfill.status(),
        }

    async def _status_loop(self) -> None:
        while True:
            try:
                await self.store.set_status("collector", self.status())
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                log.warning("не удалось записать состояние сборщика: %s", exc)
            await asyncio.sleep(5)

    async def run(self) -> None:
        await self.source.start()
        await self.book.restore()
        await self.reload_watchlist()
        if not self.insts:
            log.warning("watch-лист пуст: добавьте инструменты в интерфейсе или `python -m algotrade watch add SBER_TQBR`")
        self.backfill.check_recent()  # всё, что накопилось, пока сборщик не работал
        listener = Listener(self.store.dsn, {"watchlist": lambda _: self.reload_watchlist()}, on_reconnect=self.reload_watchlist)
        settings.subscribe(self.apply_settings)
        tasks = [
            asyncio.create_task(self.backfill.run(), name="backfill"),
            asyncio.create_task(self._flusher(), name="live-flush"),
            asyncio.create_task(self._status_loop(), name="collector-status"),
            asyncio.create_task(listener.run(), name="collector-listen"),
        ]
        log.info("сборщик запущен: %d инструментов × %s, источник %s", len(self.insts), ", ".join(self.tfs), config.DATA_SOURCE)
        try:
            await asyncio.gather(*tasks)
        finally:
            settings.unsubscribe(self.apply_settings)
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await self.streams.close()
            try:
                self.book.finalize(datetime.now(timezone.utc))
                await self.book.flush()
            except Exception:  # noqa: BLE001
                pass
            await self.source.close()
