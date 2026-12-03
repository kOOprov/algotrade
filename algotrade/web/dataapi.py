"""HTTP API данных для моделей машинного обучения: с этого и с других устройств.

Все запросы — с токеном из API_TOKENS (заголовок «Authorization: Bearer <токен>»
или параметр ?token=). Основной формат — Parquet; JSON и CSV — для быстрых проверок.

  GET /api/v1/health
  GET /api/v1/timeframes
  GET /api/v1/instruments[?watchlist=1]
  GET /api/v1/candles?symbols=SBER_TQBR,GAZP&tf=1m&start=2024-01-01&end=2024-07-01[&format=parquet|json|csv][&live=1]
  GET /api/v1/coverage
  GET /api/v1/status

Клиент на Python — client/algodata.py: AlgoData(url, token).candles(...) -> pandas.DataFrame.
"""

from __future__ import annotations

import hmac
import io
import json
import logging
import tempfile
from datetime import datetime, timezone

import pyarrow as pa
import pyarrow.parquet as pq
from aiohttp import web

from .. import config, timeframes
from ..db.store import Store
from ..status import coverage_report, full_status

log = logging.getLogger(__name__)
STORE = web.AppKey("store", Store)
BATCH_ROWS = 100_000

SCHEMA = pa.schema([
    ("ts", pa.timestamp("us", tz="UTC")),
    ("ticker", pa.string()),
    ("class_code", pa.string()),
    ("instrument_uid", pa.string()),
    ("broker", pa.string()),
    ("exchange", pa.string()),
    ("tf", pa.string()),
    ("open", pa.float64()),
    ("high", pa.float64()),
    ("low", pa.float64()),
    ("close", pa.float64()),
    ("volume", pa.int64()),
    ("volume_shares", pa.int64()),
    ("currency", pa.string()),
    ("closed", pa.bool_()),
])

_SQL = """
    SELECT c.ts, c.open, c.high, c.low, c.close, c.volume FROM candles c
    WHERE c.instrument_id = $1 AND c.tf = $2 AND ($3::timestamptz IS NULL OR c.ts >= $3) AND ($4::timestamptz IS NULL OR c.ts < $4)
    ORDER BY c.ts
"""


def parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


@web.middleware
async def token_auth(request: web.Request, handler):
    if not config.API_TOKENS:
        return web.json_response({"error": "API выключено: задайте API_TOKENS в .env"}, status=503)
    auth = request.headers.get("Authorization", "")
    token = auth[7:] if auth.startswith("Bearer ") else request.query.get("token", "")
    if not any(hmac.compare_digest(token, t) for t in config.API_TOKENS):
        return web.json_response({"error": "нужен токен: Authorization: Bearer <токен из API_TOKENS>"}, status=401)
    try:
        return await handler(request)
    except web.HTTPException:
        raise
    except (ValueError, LookupError) as exc:
        return web.json_response({"error": str(exc)}, status=400)


def _instrument_json(r) -> dict:
    return {
        "id": r["id"], "uid": r["uid"], "figi": r["figi"], "ticker": r["ticker"], "class_code": r["class_code"],
        "isin": r["isin"], "name": r["name"], "type": r["instrument_type"], "currency": r["currency"], "lot": r["lot"],
        "min_price_increment": r["min_price_increment"], "broker": r["broker"], "exchange": r["exchange"],
        "exchange_name": r["exchange_name"], "watched": bool(r["watched"]) if "watched" in r.keys() else None,
    }


async def resolve_symbols(store: Store, symbols: str) -> list:
    rows = []
    for s in [x.strip() for x in symbols.split(",") if x.strip()]:
        row = await store.instrument(uid=s) if len(s) == 36 and s.count("-") == 4 else await store.instrument(symbol=s)
        if row is None:
            raise LookupError(f"инструмент {s!r} не найден (формат: SBER, SBER_TQBR или instrument_uid)")
        rows.append(row)
    if not rows:
        raise ValueError("укажите symbols=SBER_TQBR,GAZP_TQBR")
    return rows


async def iter_batches(store: Store, instruments: list, tf: str, start, end, live: bool):
    """Пачки строк (pyarrow.RecordBatch) по всем инструментам, по возрастанию времени внутри инструмента."""
    async with store.pool.acquire() as conn:
        for inst in instruments:
            meta = (inst["ticker"], inst["class_code"], inst["uid"], inst["broker"], inst["exchange"], tf)
            lot = int(inst["lot"] or 1)

            def batch(rows, closed=True):
                n = len(rows)
                cols = {
                    "ts": [r["ts"] for r in rows], "ticker": [meta[0]] * n, "class_code": [meta[1]] * n,
                    "instrument_uid": [meta[2]] * n, "broker": [meta[3]] * n, "exchange": [meta[4]] * n, "tf": [tf] * n,
                    "open": [r["open"] for r in rows], "high": [r["high"] for r in rows], "low": [r["low"] for r in rows],
                    "close": [r["close"] for r in rows], "volume": [r["volume"] for r in rows],
                    "volume_shares": [r["volume"] * lot for r in rows], "currency": [inst["currency"]] * n, "closed": [closed] * n,
                }
                return pa.RecordBatch.from_pydict(cols, schema=SCHEMA)

            async with conn.transaction():
                buf = []
                async for rec in conn.cursor(_SQL, inst["id"], tf, start, end, prefetch=10_000):
                    buf.append(rec)
                    if len(buf) >= BATCH_ROWS:
                        yield batch(buf)
                        buf = []
                if buf:
                    yield batch(buf)
            if live:
                row = await conn.fetchrow("SELECT ts, open, high, low, close, volume FROM candles_live WHERE instrument_id = $1 AND tf = $2",
                                          inst["id"], tf)
                if row and (start is None or row["ts"] >= start) and (end is None or row["ts"] < end):
                    yield batch([row], closed=False)


def create_api(store: Store) -> web.Application:
    app = web.Application(middlewares=[token_auth])
    app[STORE] = store

    async def health(_):
        return web.json_response({"ok": True, "time": datetime.now(timezone.utc).isoformat(), "source": config.DATA_SOURCE})

    async def tfs(_):
        return web.json_response({"collected": config.TIMEFRAMES,
                                  "all": {t.code: t.seconds for t in timeframes.ALL.values()}})

    async def instruments(request: web.Request):
        rows = await store.instruments(watchlist_only=request.query.get("watchlist") in ("1", "true"))
        return web.json_response({"items": [_instrument_json(r) for r in rows]})

    async def candles(request: web.Request):
        q = request.query
        tf = q.get("tf", config.TIMEFRAMES[0])
        timeframes.get(tf)
        if tf not in config.TIMEFRAMES:
            raise ValueError(f"таймфрейм {tf} не собирается; доступны: {', '.join(config.TIMEFRAMES)}")
        insts = await resolve_symbols(store, q.get("symbols") or q.get("symbol") or "")
        start, end = parse_time(q.get("start")), parse_time(q.get("end"))
        live = q.get("live") in ("1", "true")
        fmt = q.get("format", "parquet")
        name = f"{'_'.join(i['ticker'] for i in insts)[:60]}_{tf}"

        if fmt == "parquet":
            with tempfile.SpooledTemporaryFile(max_size=64 * 1024 * 1024) as tmp:
                writer = pq.ParquetWriter(tmp, SCHEMA, compression="zstd")
                rows = 0
                async for b in iter_batches(store, insts, tf, start, end, live):
                    writer.write_batch(b)
                    rows += b.num_rows
                writer.close()
                tmp.seek(0)
                resp = web.StreamResponse(headers={
                    "Content-Type": "application/vnd.apache.parquet",
                    "Content-Disposition": f'attachment; filename="{name}.parquet"',
                    "X-Rows": str(rows),
                })
                await resp.prepare(request)
                while chunk := tmp.read(1024 * 1024):
                    await resp.write(chunk)
                await resp.write_eof()
                return resp

        batches, rows = [], 0
        async for b in iter_batches(store, insts, tf, start, end, live):
            batches.append(b)
            rows += b.num_rows
            if rows > config.API_JSON_MAX_ROWS:
                raise ValueError(f"больше {config.API_JSON_MAX_ROWS} строк — используйте format=parquet или сузьте период")
        table = pa.Table.from_batches(batches, schema=SCHEMA)
        if fmt == "csv":
            import pyarrow.csv as pacsv

            out = io.BytesIO()
            pacsv.write_csv(table, out)
            return web.Response(body=out.getvalue(), content_type="text/csv", charset="utf-8",
                                headers={"Content-Disposition": f'attachment; filename="{name}.csv"'})
        data = table.to_pylist()
        return web.Response(text=json.dumps({"rows": len(data), "items": data}, default=str, ensure_ascii=False),
                            content_type="application/json")

    async def coverage(_):
        return web.Response(text=json.dumps({"items": await coverage_report(store)}, ensure_ascii=False), content_type="application/json")

    async def status(_):
        return web.Response(text=json.dumps(await full_status(store), default=str, ensure_ascii=False), content_type="application/json")

    r = app.router
    r.add_get("/api/v1/health", health)
    r.add_get("/api/v1/timeframes", tfs)
    r.add_get("/api/v1/instruments", instruments)
    r.add_get("/api/v1/candles", candles)
    r.add_get("/api/v1/coverage", coverage)
    r.add_get("/api/v1/status", status)
    return app


async def start_api(store: Store, *, host: str, port: int) -> web.AppRunner:
    runner = web.AppRunner(create_api(store), access_log=log)
    await runner.setup()
    await web.TCPSite(runner, host, port).start()
    log.info("API данных: http://%s:%d/api/v1/ (токены: %d)", host, port, len(config.API_TOKENS))
    if not config.API_TOKENS:
        log.warning("API_TOKENS не задан — API данных отвечает 503. Сгенерируйте токен: python -m algotrade token")
    return runner
