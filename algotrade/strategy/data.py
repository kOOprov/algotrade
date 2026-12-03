"""Подготовка свечей для бэктеста: сборка крупного таймфрейма из мелких."""

from __future__ import annotations

WEEK, MONDAY = 604800, 345600  # 1970-01-05 — понедельник


def align(t: int, tf: int, tz_shift: int = 0) -> int:
    """Начало бара tf для времени t (UTC). Границы — в местном времени (как на графике)."""
    local = t + tz_shift
    start = (local - MONDAY) // WEEK * WEEK + MONDAY if tf == WEEK else local // tf * tf
    return start - tz_shift


def aggregate(candles: list[dict], tf: int, tz_shift: int = 0) -> list[dict]:
    out: list[dict] = []
    for c in sorted(candles, key=lambda c: c["time"]):
        t = align(int(c["time"]), tf, tz_shift)
        if out and out[-1]["time"] == t:
            last = out[-1]
            last["high"] = max(last["high"], c["high"])
            last["low"] = min(last["low"], c["low"])
            last["close"] = c["close"]
            last["volume"] = last.get("volume", 0) + (c.get("volume") or 0)
        else:
            out.append({"time": t, "open": c["open"], "high": c["high"], "low": c["low"], "close": c["close"], "volume": c.get("volume") or 0})
    return out
