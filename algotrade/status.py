"""Отчёт о сборе данных: сколько истории сверено, последняя свеча, состояние сервисов."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from . import config, timeframes
from .collector.backfill import Inst
from .db.store import Store


async def coverage_report(store: Store) -> list[dict]:
    rows = await store.watchlist()
    if not rows:
        return []
    tfs = timeframes.configured(config.TIMEFRAMES)
    cov = {(r["instrument_id"], r["tf"]): r for r in await store.coverage([r["id"] for r in rows], [t.code for t in tfs])}
    now = datetime.now(timezone.utc)
    out = []
    for r in rows:
        inst = Inst(r["id"], r["uid"], f"{r['ticker']}_{r['class_code']}", r["first_1min_candle_date"], r["first_1day_candle_date"])
        for tf in tfs:
            c = cov.get((r["id"], tf.code))
            first = tf.chunk_start(inst.history_start(tf, now))
            last = tf.chunk_start(now) - timedelta(seconds=tf.window)
            expected = max(0, int((last - first).total_seconds()) // tf.window + 1) if last >= first else 0
            done = min(int(c["chunks"] or 0), expected) if c else 0
            out.append({
                "instrument_id": r["id"],
                "symbol": inst.symbol,
                "name": r["name"],
                "broker": r["broker"],
                "exchange": r["exchange"],
                "tf": tf.code,
                "history_from": first.isoformat(),
                "chunks_expected": expected,
                "chunks_done": done,
                "pct": round(100.0 * done / expected, 1) if expected else 100.0,
                "candles": int(c["candles"] or 0) if c else 0,
                "last_candle": c["last_ts"].isoformat() if c and c["last_ts"] else None,
                "last_check": c["checked_at"].isoformat() if c and c["checked_at"] else None,
            })
    return out


async def full_status(store: Store) -> dict:
    services = await store.statuses()
    now = datetime.now(timezone.utc)
    for s in services.values():
        updated = datetime.fromisoformat(s["updated_at"])
        s["alive"] = (now - updated).total_seconds() < 30
    return {"services": services, "coverage": await coverage_report(store), "timeframes": config.TIMEFRAMES,
            "history_years": config.HISTORY_YEARS}
