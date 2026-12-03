"""Доступ к PostgreSQL (asyncpg): инструменты, watch-лист, свечи, учёт сверки, роботы.

Сервисы общаются через БД: сборщик пишет свечи и шлёт NOTIFY, интерфейс и робот
слушают LISTEN. Поэтому части проекта можно запускать и вместе, и по отдельности.

Каналы NOTIFY:
  watchlist      — изменился watch-лист (payload пустой)
  candle_live    — обновились текущие свечи базового таймфрейма (JSON-массив)
  candle_closed  — закрылись свечи (JSON-массив {i, tf, t})
  service_log    — предупреждения сервисов для интерфейса (JSON)
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Iterable

import asyncpg

from ..models import CandleData, InstrumentInfo

log = logging.getLogger(__name__)
SCHEMA = Path(__file__).with_name("schema.sql")
NOTIFY_LIMIT = 7000  # байт; предел PostgreSQL — 8000

_CANDLE_COLS = ("instrument_id", "tf", "ts", "open", "high", "low", "close", "volume", "volume_buy", "volume_sell", "src")
_INSTRUMENT_SELECT = """
    SELECT i.*, b.code AS broker, coalesce(e.code, 'UNKNOWN') AS exchange, e.name AS exchange_name
    FROM instruments i JOIN brokers b ON b.id = i.broker_id LEFT JOIN exchanges e ON e.id = i.exchange_id
"""


class Store:
    def __init__(self, pool: asyncpg.Pool, dsn: str) -> None:
        self.pool = pool
        self.dsn = dsn
        self._broker_ids: dict[str, int] = {}
        self._exchange_ids: dict[str, int] = {}

    @classmethod
    async def connect(cls, dsn: str, *, min_size: int = 2, max_size: int = 12, server_settings: dict | None = None) -> "Store":
        pool = await asyncpg.create_pool(dsn, min_size=min_size, max_size=max_size, command_timeout=600,
                                         server_settings=server_settings)
        return cls(pool, dsn)

    async def close(self) -> None:
        await self.pool.close()

    async def apply_schema(self) -> None:
        async with self.pool.acquire() as conn:
            await conn.execute(SCHEMA.read_text(encoding="utf-8"))

    # ── справочники ─────────────────────────────────────────────────────────
    async def broker_id(self, code: str) -> int:
        if code not in self._broker_ids:
            self._broker_ids[code] = await self.pool.fetchval(
                "INSERT INTO brokers (code, name) VALUES ($1, $1) ON CONFLICT (code) DO UPDATE SET code = EXCLUDED.code RETURNING id",
                code,
            )
        return self._broker_ids[code]

    async def exchange_id(self, code: str) -> int:
        code = code or "UNKNOWN"
        if code not in self._exchange_ids:
            self._exchange_ids[code] = await self.pool.fetchval(
                "INSERT INTO exchanges (code, name) VALUES ($1, $1) ON CONFLICT (code) DO UPDATE SET code = EXCLUDED.code RETURNING id",
                code,
            )
        return self._exchange_ids[code]

    async def upsert_instrument(self, info: InstrumentInfo) -> int:
        broker_id = await self.broker_id(info.broker)
        exchange_id = await self.exchange_id(info.exchange)
        return await self.pool.fetchval(
            """
            INSERT INTO instruments (broker_id, uid, figi, ticker, class_code, isin, name, instrument_type, currency, lot,
                min_price_increment, exchange_id, trading_schedule, first_1min_candle_date, first_1day_candle_date,
                api_trade_available, for_qual_investor, logo_name, updated_at)
            VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16,$17,$18, now())
            ON CONFLICT (broker_id, uid) DO UPDATE SET
                figi = EXCLUDED.figi, ticker = EXCLUDED.ticker, class_code = EXCLUDED.class_code, isin = EXCLUDED.isin,
                name = EXCLUDED.name, instrument_type = EXCLUDED.instrument_type, currency = EXCLUDED.currency,
                lot = EXCLUDED.lot, min_price_increment = EXCLUDED.min_price_increment, exchange_id = EXCLUDED.exchange_id,
                trading_schedule = EXCLUDED.trading_schedule, first_1min_candle_date = EXCLUDED.first_1min_candle_date,
                first_1day_candle_date = EXCLUDED.first_1day_candle_date, api_trade_available = EXCLUDED.api_trade_available,
                for_qual_investor = EXCLUDED.for_qual_investor, logo_name = EXCLUDED.logo_name, updated_at = now()
            RETURNING id
            """,
            broker_id, info.uid, info.figi, info.ticker, info.class_code, info.isin, info.name, info.instrument_type,
            info.currency, info.lot, info.min_price_increment, exchange_id, info.trading_schedule,
            info.first_1min_candle_date, info.first_1day_candle_date, info.api_trade_available, info.for_qual_investor,
            info.logo_name,
        )

    async def instrument(self, *, id: int | None = None, symbol: str | None = None, uid: str | None = None) -> asyncpg.Record | None:
        if id is not None:
            return await self.pool.fetchrow(_INSTRUMENT_SELECT + " WHERE i.id = $1", id)
        if uid is not None:
            return await self.pool.fetchrow(_INSTRUMENT_SELECT + " WHERE i.uid = $1", uid)
        if symbol:
            if "_" in symbol:
                ticker, class_code = symbol.rsplit("_", 1)
                return await self.pool.fetchrow(
                    _INSTRUMENT_SELECT + " WHERE upper(i.ticker) = upper($1) AND upper(i.class_code) = upper($2)", ticker, class_code
                )
            # только тикер: сначала из watch-листа, потом любой
            return await self.pool.fetchrow(
                _INSTRUMENT_SELECT + " LEFT JOIN watchlist w ON w.instrument_id = i.id WHERE upper(i.ticker) = upper($1)"
                " ORDER BY (w.instrument_id IS NULL), i.id LIMIT 1",
                symbol,
            )
        return None

    async def instruments(self, *, watchlist_only: bool = False) -> list[asyncpg.Record]:
        q = _INSTRUMENT_SELECT.replace("SELECT i.*", "SELECT i.*, w.enabled AS watched, w.added_at") + \
            " LEFT JOIN watchlist w ON w.instrument_id = i.id"
        if watchlist_only:
            q += " WHERE w.enabled"
        return await self.pool.fetch(q + " ORDER BY i.ticker")

    # ── watch-лист ──────────────────────────────────────────────────────────
    async def watchlist(self) -> list[asyncpg.Record]:
        return await self.pool.fetch(
            _INSTRUMENT_SELECT.replace("SELECT i.*", "SELECT i.*, w.added_at")
            + " JOIN watchlist w ON w.instrument_id = i.id WHERE w.enabled ORDER BY w.added_at, i.ticker"
        )

    async def watch_add(self, instrument_ids: Iterable[int]) -> int:
        added = 0
        async with self.pool.acquire() as conn:
            for iid in instrument_ids:
                status = await conn.execute(
                    "INSERT INTO watchlist (instrument_id) VALUES ($1) ON CONFLICT (instrument_id) DO UPDATE SET enabled = true"
                    " WHERE NOT watchlist.enabled",
                    iid,
                )
                added += int(status.split()[-1])
            if added:
                await conn.execute("SELECT pg_notify('watchlist', '')")
        return added

    async def watch_remove(self, instrument_ids: Iterable[int]) -> int:
        ids = list(instrument_ids)
        async with self.pool.acquire() as conn:
            status = await conn.execute("DELETE FROM watchlist WHERE instrument_id = ANY($1::int[])", ids)
            removed = int(status.split()[-1])
            if removed:
                await conn.execute("DELETE FROM candles_live WHERE instrument_id = ANY($1::int[])", ids)
                await conn.execute("SELECT pg_notify('watchlist', '')")
        return removed

    # ── свечи ───────────────────────────────────────────────────────────────
    async def upsert_candles(self, instrument_id: int, tf: str, candles: list[CandleData], src: int = 2) -> tuple[int, int]:
        """Записать закрытые свечи. Возвращает (добавлено, исправлено); совпадающие не трогаются."""
        if not candles:
            return 0, 0
        records = [
            (instrument_id, tf, c.ts, c.open, c.high, c.low, c.close, c.volume, c.volume_buy, c.volume_sell, src)
            for c in candles
        ]
        return await self.upsert_candle_records(records, overwrite_history=src == 2)

    async def upsert_candle_records(self, records: list[tuple], *, overwrite_history: bool = True) -> tuple[int, int]:
        # Свеча из потока (src=1) не перетирает уже сверенную с историей (src=2).
        guard = "" if overwrite_history else " AND candles.src = 1"
        async with self.pool.acquire() as conn, conn.transaction():
            await conn.execute(
                "CREATE TEMP TABLE IF NOT EXISTS tmp_candles (LIKE candles INCLUDING DEFAULTS) ON COMMIT DELETE ROWS"
            )
            await conn.copy_records_to_table("tmp_candles", records=records, columns=_CANDLE_COLS)
            rows = await conn.fetch(
                f"""
                INSERT INTO candles ({", ".join(_CANDLE_COLS)})
                SELECT DISTINCT ON (instrument_id, tf, ts) {", ".join(_CANDLE_COLS)} FROM tmp_candles
                ORDER BY instrument_id, tf, ts
                ON CONFLICT (instrument_id, tf, ts) DO UPDATE SET
                    open = EXCLUDED.open, high = EXCLUDED.high, low = EXCLUDED.low, close = EXCLUDED.close,
                    volume = EXCLUDED.volume, volume_buy = EXCLUDED.volume_buy, volume_sell = EXCLUDED.volume_sell,
                    src = EXCLUDED.src, updated_at = now()
                WHERE (candles.open, candles.high, candles.low, candles.close, candles.volume, candles.src)
                      IS DISTINCT FROM (EXCLUDED.open, EXCLUDED.high, EXCLUDED.low, EXCLUDED.close, EXCLUDED.volume, EXCLUDED.src){guard}
                RETURNING (xmax = 0) AS inserted
                """
            )
        inserted = sum(1 for r in rows if r["inserted"])
        return inserted, len(rows) - inserted

    async def candles(
        self, instrument_id: int, tf: str, *, start: datetime | None = None, end: datetime | None = None,
        limit: int | None = None, newest: bool = False,
    ) -> list[asyncpg.Record]:
        """Закрытые свечи [start, end). newest=True — последние limit свечей (в порядке времени)."""
        where, args = ["instrument_id = $1", "tf = $2"], [instrument_id, tf]
        if start is not None:
            args.append(start)
            where.append(f"ts >= ${len(args)}")
        if end is not None:
            args.append(end)
            where.append(f"ts < ${len(args)}")
        q = f"SELECT ts, open, high, low, close, volume FROM candles WHERE {' AND '.join(where)} ORDER BY ts {'DESC' if newest else ''}"
        if limit:
            q += f" LIMIT {int(limit)}"
        rows = await self.pool.fetch(q, *args)
        return list(reversed(rows)) if newest else rows

    async def last_candle_ts(self, instrument_id: int, tf: str) -> datetime | None:
        return await self.pool.fetchval(
            "SELECT ts FROM candles WHERE instrument_id = $1 AND tf = $2 ORDER BY ts DESC LIMIT 1", instrument_id, tf
        )

    async def prev_closes(self, instrument_ids: list[int], tf: str, before: datetime) -> dict[int, float]:
        """Цена закрытия последней свечи tf до момента before — база для «изменения за день»."""
        rows = await self.pool.fetch(
            """
            SELECT x.id, c.close FROM unnest($1::int[]) AS x(id)
            CROSS JOIN LATERAL (SELECT close FROM candles WHERE instrument_id = x.id AND tf = $2 AND ts < $3
                                ORDER BY ts DESC LIMIT 1) c
            """,
            instrument_ids, tf, before,
        )
        return {r["id"]: r["close"] for r in rows}

    async def last_candles(self, instrument_ids: list[int], tf: str) -> dict[int, asyncpg.Record]:
        rows = await self.pool.fetch(
            """
            SELECT x.id, c.* FROM unnest($1::int[]) AS x(id)
            CROSS JOIN LATERAL (SELECT ts, open, high, low, close, volume FROM candles WHERE instrument_id = x.id AND tf = $2
                                ORDER BY ts DESC LIMIT 1) c
            """,
            instrument_ids, tf,
        )
        return {r["id"]: r for r in rows}

    # ── текущие свечи ───────────────────────────────────────────────────────
    async def upsert_live(self, records: list[tuple]) -> None:
        """records: (instrument_id, tf, ts, open, high, low, close, volume, last_trade_ts)."""
        if not records:
            return
        await self.pool.executemany(
            """
            INSERT INTO candles_live (instrument_id, tf, ts, open, high, low, close, volume, last_trade_ts, updated_at)
            VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9, now())
            ON CONFLICT (instrument_id, tf) DO UPDATE SET ts = EXCLUDED.ts, open = EXCLUDED.open, high = EXCLUDED.high,
                low = EXCLUDED.low, close = EXCLUDED.close, volume = EXCLUDED.volume,
                last_trade_ts = EXCLUDED.last_trade_ts, updated_at = now()
            WHERE candles_live.ts <= EXCLUDED.ts
            """,
            records,
        )

    async def delete_live(self, keys: list[tuple[int, str, datetime]]) -> None:
        if keys:
            await self.pool.executemany("DELETE FROM candles_live WHERE instrument_id = $1 AND tf = $2 AND ts = $3", keys)

    async def live(self, tf: str | None = None) -> list[asyncpg.Record]:
        if tf:
            return await self.pool.fetch("SELECT * FROM candles_live WHERE tf = $1", tf)
        return await self.pool.fetch("SELECT * FROM candles_live")

    # ── учёт сверки с источником ────────────────────────────────────────────
    async def mark_chunks(self, rows: list[tuple]) -> None:
        """rows: (instrument_id, tf, chunk_start, chunk_end, candles, changed)."""
        if rows:
            await self.pool.executemany(
                """
                INSERT INTO sync_chunks (instrument_id, tf, chunk_start, chunk_end, candles, changed, checked_at)
                VALUES ($1,$2,$3,$4,$5,$6, now())
                ON CONFLICT (instrument_id, tf, chunk_start) DO UPDATE SET chunk_end = EXCLUDED.chunk_end,
                    candles = EXCLUDED.candles, changed = EXCLUDED.changed, checked_at = now()
                """,
                rows,
            )

    async def missing_chunks(
        self, instrument_id: int, tf: str, first: datetime, last: datetime, step_seconds: int, limit: int
    ) -> list[datetime]:
        """Начала кусков от first до last (включительно, шаг step), которых нет в sync_chunks; новые — первыми."""
        rows = await self.pool.fetch(
            """
            SELECT g AS chunk_start FROM generate_series($3::timestamptz, $4::timestamptz, make_interval(secs => $5)) g
            WHERE NOT EXISTS (SELECT 1 FROM sync_chunks s WHERE s.instrument_id = $1 AND s.tf = $2 AND s.chunk_start = g)
            ORDER BY g DESC LIMIT $6
            """,
            instrument_id, tf, first, last, float(step_seconds), limit,
        )
        return [r["chunk_start"] for r in rows]

    async def stale_chunks(self, instrument_ids: list[int], tfs: list[str], checked_before: datetime, limit: int) -> list[asyncpg.Record]:
        return await self.pool.fetch(
            """
            SELECT instrument_id, tf, chunk_start, chunk_end FROM sync_chunks
            WHERE instrument_id = ANY($1::int[]) AND tf = ANY($2::text[]) AND checked_at < $3
            ORDER BY checked_at LIMIT $4
            """,
            instrument_ids, tfs, checked_before, limit,
        )

    async def coverage(self, instrument_ids: list[int], tfs: list[str]) -> list[asyncpg.Record]:
        """По каждому инструменту и таймфрейму: сверено кусков, свечей, последняя свеча, последняя сверка."""
        return await self.pool.fetch(
            """
            SELECT x.id AS instrument_id, t.tf, s.chunks, s.candles, s.first_chunk, s.checked_at, s.changed, lc.last_ts
            FROM unnest($1::int[]) AS x(id) CROSS JOIN unnest($2::text[]) AS t(tf)
            LEFT JOIN LATERAL (SELECT count(*) AS chunks, sum(candles) AS candles, min(chunk_start) AS first_chunk,
                                      max(checked_at) AS checked_at, sum(changed) AS changed
                               FROM sync_chunks WHERE instrument_id = x.id AND tf = t.tf) s ON true
            LEFT JOIN LATERAL (SELECT ts AS last_ts FROM candles WHERE instrument_id = x.id AND tf = t.tf
                               ORDER BY ts DESC LIMIT 1) lc ON true
            """,
            instrument_ids, tfs,
        )

    # ── состояние сервисов, уведомления ─────────────────────────────────────
    async def set_status(self, name: str, payload: dict) -> None:
        await self.pool.execute(
            "INSERT INTO service_status (name, payload, updated_at) VALUES ($1, $2::jsonb, now())"
            " ON CONFLICT (name) DO UPDATE SET payload = EXCLUDED.payload, updated_at = now()",
            name, json.dumps(payload, default=str, ensure_ascii=False),
        )

    async def statuses(self) -> dict[str, dict]:
        rows = await self.pool.fetch("SELECT name, payload, updated_at FROM service_status")
        return {r["name"]: {**json.loads(r["payload"]), "updated_at": r["updated_at"].isoformat()} for r in rows}

    async def settings(self) -> dict[str, Any]:
        rows = await self.pool.fetch("SELECT key, value FROM settings")
        return {r["key"]: json.loads(r["value"]) for r in rows}

    async def save_settings(self, values: dict[str, Any], reset: list[str]) -> None:
        """values — записать, reset — удалить (вернуть значение по умолчанию); затем NOTIFY settings."""
        async with self.pool.acquire() as conn, conn.transaction():
            if reset:
                await conn.execute("DELETE FROM settings WHERE key = ANY($1::text[])", reset)
            for key, value in values.items():
                await conn.execute(
                    "INSERT INTO settings (key, value, updated_at) VALUES ($1, $2::jsonb, now())"
                    " ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now()",
                    key, json.dumps(value),
                )
            await conn.execute("SELECT pg_notify('settings', '')")

    async def notify(self, channel: str, payload: Any = "") -> None:
        text = payload if isinstance(payload, str) else json.dumps(payload, default=str, ensure_ascii=False, separators=(",", ":"))
        await self.pool.execute("SELECT pg_notify($1, $2)", channel, text)

    async def notify_list(self, channel: str, items: list) -> None:
        """Массив отправляется несколькими NOTIFY, чтобы не упереться в предел размера."""
        batch, size = [], 2
        for item in items:
            text = json.dumps(item, default=str, ensure_ascii=False, separators=(",", ":"))
            if batch and size + len(text.encode()) + 1 > NOTIFY_LIMIT:
                await self.notify(channel, "[" + ",".join(batch) + "]")
                batch, size = [], 2
            batch.append(text)
            size += len(text.encode()) + 1
        if batch:
            await self.notify(channel, "[" + ",".join(batch) + "]")

    async def log_event(self, level: str, msg: str) -> None:
        try:
            await self.notify("service_log", {"level": level, "msg": msg, "ts": datetime.now(timezone.utc).timestamp()})
        except Exception:  # noqa: BLE001 — лог не должен ронять сервис
            pass

    # ── роботы ──────────────────────────────────────────────────────────────
    async def robots(self, *, enabled_only: bool = False) -> list[asyncpg.Record]:
        q = """
            SELECT r.*, i.uid, i.ticker, i.class_code, i.lot, i.currency,
                   (SELECT row_to_json(s) FROM (SELECT bar_ts, target, order_lots, price, note, created_at FROM robot_signals
                    WHERE robot_id = r.id ORDER BY bar_ts DESC LIMIT 1) s) AS last_signal
            FROM robots r JOIN instruments i ON i.id = r.instrument_id
        """
        if enabled_only:
            q += " WHERE r.enabled"
        return await self.pool.fetch(q + " ORDER BY r.id")

    async def add_robot(self, **kw) -> int:
        cols = ["name", "instrument_id", "tf", "strategy", "params", "lots", "allow_short", "mode", "account_id", "enabled"]
        vals = [kw.get(c) for c in cols]
        vals[cols.index("params")] = json.dumps(kw.get("params") or {})
        vals[cols.index("enabled")] = kw.get("enabled", True)
        vals[cols.index("lots")] = int(kw.get("lots") or 1)
        vals[cols.index("allow_short")] = bool(kw.get("allow_short"))
        vals[cols.index("mode")] = kw.get("mode") or "signals"
        rid = await self.pool.fetchval(
            f"INSERT INTO robots ({', '.join(cols)}) VALUES ({', '.join(f'${i + 1}' for i in range(len(cols)))}) RETURNING id", *vals
        )
        await self.notify("robots", "")
        return rid

    async def update_robot(self, robot_id: int, **kw) -> None:
        allowed = {"enabled", "mode", "lots", "allow_short", "params", "name", "account_id"}
        sets, args = [], []
        for k, v in kw.items():
            if k in allowed:
                args.append(json.dumps(v) if k == "params" else v)
                sets.append(f"{k} = ${len(args)}")
        if sets:
            args.append(robot_id)
            await self.pool.execute(f"UPDATE robots SET {', '.join(sets)} WHERE id = ${len(args)}", *args)
            await self.notify("robots", "")

    async def delete_robot(self, robot_id: int) -> None:
        await self.pool.execute("DELETE FROM robots WHERE id = $1", robot_id)
        await self.notify("robots", "")

    async def add_signal(self, robot_id: int, bar_ts: datetime, target: int, position_lots: int | None,
                         order_lots: int, price: float | None, note: str | None) -> int | None:
        return await self.pool.fetchval(
            """
            INSERT INTO robot_signals (robot_id, bar_ts, target, position_lots, order_lots, price, note)
            VALUES ($1,$2,$3,$4,$5,$6,$7) ON CONFLICT (robot_id, bar_ts) DO NOTHING RETURNING id
            """,
            robot_id, bar_ts, target, position_lots, order_lots, price, note,
        )

    async def signals(self, robot_id: int, limit: int = 100) -> list[asyncpg.Record]:
        return await self.pool.fetch(
            "SELECT * FROM robot_signals WHERE robot_id = $1 ORDER BY bar_ts DESC LIMIT $2", robot_id, limit
        )

    async def add_order(self, **kw) -> int:
        cols = list(kw)
        return await self.pool.fetchval(
            f"INSERT INTO robot_orders ({', '.join(cols)}) VALUES ({', '.join(f'${i + 1}' for i in range(len(cols)))}) RETURNING id",
            *kw.values(),
        )

    async def update_order(self, order_pk: int, **kw) -> None:
        sets = [f"{k} = ${i + 1}" for i, k in enumerate(kw)]
        await self.pool.execute(
            f"UPDATE robot_orders SET {', '.join(sets)}, updated_at = now() WHERE id = ${len(kw) + 1}", *kw.values(), order_pk
        )

    async def open_orders(self) -> list[asyncpg.Record]:
        return await self.pool.fetch("SELECT * FROM robot_orders WHERE status IN ('new', 'partiallyfill') AND order_id IS NOT NULL")

    async def orders(self, robot_id: int | None = None, limit: int = 200) -> list[asyncpg.Record]:
        if robot_id is None:
            return await self.pool.fetch("SELECT * FROM robot_orders ORDER BY id DESC LIMIT $1", limit)
        return await self.pool.fetch("SELECT * FROM robot_orders WHERE robot_id = $1 ORDER BY id DESC LIMIT $2", robot_id, limit)


class Listener:
    """LISTEN на отдельном соединении с переподключением.

    on_reconnect вызывается после восстановления связи: за время обрыва уведомления
    потеряны, и подписчику нужно перечитать состояние из таблиц.
    """

    def __init__(self, dsn: str, handlers: dict[str, Callable[[str], Awaitable[None] | None]],
                 on_reconnect: Callable[[], Awaitable[None]] | None = None) -> None:
        self.dsn = dsn
        self.handlers = handlers
        self.on_reconnect = on_reconnect
        self.conn: asyncpg.Connection | None = None

    async def run(self) -> None:
        first = True
        while True:
            try:
                self.conn = await asyncpg.connect(self.dsn)
                for channel in self.handlers:
                    await self.conn.add_listener(channel, self._dispatch)
                if not first and self.on_reconnect:
                    await self.on_reconnect()
                first = False
                while not self.conn.is_closed():
                    await asyncio.sleep(5)
                    await self.conn.execute("SELECT 1")  # проверка, что соединение живо
            except asyncio.CancelledError:
                if self.conn is not None and not self.conn.is_closed():
                    await self.conn.close()
                raise
            except Exception as exc:  # noqa: BLE001
                log.warning("LISTEN: нет связи с БД (%s), переподключаюсь", exc)
            finally:
                if self.conn is not None and not self.conn.is_closed():
                    try:
                        await self.conn.close()
                    except Exception:  # noqa: BLE001
                        pass
            await asyncio.sleep(3)

    def _dispatch(self, _conn, _pid, channel: str, payload: str) -> None:
        handler = self.handlers.get(channel)
        if handler is None:
            return
        res = handler(payload)
        if asyncio.iscoroutine(res):
            task = asyncio.get_running_loop().create_task(res)
            task.add_done_callback(_log_task_error)


def _log_task_error(task: asyncio.Task) -> None:
    if not task.cancelled() and task.exception() is not None:
        log.error("обработчик уведомления упал: %r", task.exception())
