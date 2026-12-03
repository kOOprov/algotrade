"""Стратегии на данных из БД: файлы стратегий, свечи нужного таймфрейма, запуск в отдельном процессе."""

from __future__ import annotations

import asyncio
import json
import os
import re
import sys
from datetime import datetime

from .. import config, timeframes
from ..db.store import Store
from .data import aggregate

LANG_EXT = {"pine": ".pine", "python": ".py"}


def safe_name(name: str) -> str:
    """Имя файла стратегии: буквы, цифры, пробел, - и _ (без путей)."""
    return re.sub(r"[^\w\- ]+", "", name, flags=re.UNICODE).strip()[:80]


def list_strategies() -> list[dict]:
    config.STRATEGIES_DIR.mkdir(exist_ok=True)
    return [
        {"name": f.stem, "lang": "pine" if f.suffix == ".pine" else "python", "code": f.read_text("utf-8")}
        for f in sorted(config.STRATEGIES_DIR.iterdir())
        if f.suffix in (".pine", ".py") and not f.name.startswith("_")
    ]


def load_strategy(name: str) -> dict:
    name = safe_name(name)
    for lang, ext in LANG_EXT.items():
        path = config.STRATEGIES_DIR / f"{name}{ext}"
        if path.exists():
            return {"name": name, "lang": lang, "code": path.read_text("utf-8")}
    raise FileNotFoundError(f"стратегия {name!r} не найдена в {config.STRATEGIES_DIR}")


def save_strategy(name: str, lang: str, code: str) -> str:
    name = safe_name(name)
    if not name or lang not in LANG_EXT:
        raise ValueError("нужны имя и язык (pine или python)")
    config.STRATEGIES_DIR.mkdir(exist_ok=True)
    for ext in LANG_EXT.values():  # сменили язык — старый файл с тем же именем убираем
        (config.STRATEGIES_DIR / f"{name}{ext}").unlink(missing_ok=True)
    (config.STRATEGIES_DIR / f"{name}{LANG_EXT[lang]}").write_text(code, encoding="utf-8")
    return name


def delete_strategy(name: str) -> None:
    name = safe_name(name)
    for ext in LANG_EXT.values():
        (config.STRATEGIES_DIR / f"{name}{ext}").unlink(missing_ok=True)


async def bars_for(store: Store, instrument_id: int, tf_seconds: int, count: int, *, tz_shift: int = 0,
                   end: datetime | None = None) -> list[dict]:
    """Последние count закрытых баров таймфрейма tf_seconds из БД (собираются из базового таймфрейма)."""
    base = timeframes.pick_base(tf_seconds, config.TIMEFRAMES)
    if base is None:
        raise ValueError(f"таймфрейм {tf_seconds} с не складывается из собираемых {config.TIMEFRAMES}")
    ratio = max(1, tf_seconds // base.seconds)
    rows = await store.candles(instrument_id, base.code, end=end, limit=min(count * ratio + ratio, 2_000_000), newest=True)
    candles = [{"time": int(r["ts"].timestamp()), "open": r["open"], "high": r["high"], "low": r["low"],
                "close": r["close"], "volume": r["volume"]} for r in rows]
    if base.seconds != tf_seconds:
        candles = aggregate(candles, tf_seconds, tz_shift)
        if candles:
            candles = candles[1:] if len(candles) > count else candles  # первый бар может быть неполным
    return candles[-count:]


async def run_strategy_process(payload: dict, timeout: float | None = None) -> dict:
    """Стратегия в отдельном процессе: зависшая или упавшая стратегия не роняет сервер."""
    timeout = timeout or config.BACKTEST_TIMEOUT
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(filter(None, [str(config.PROJECT_DIR), os.environ.get("PYTHONPATH")])),
           "PYTHONIOENCODING": "utf-8"}
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "algotrade.strategy.runner",
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        cwd=str(config.PROJECT_DIR), env=env,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(json.dumps(payload).encode("utf-8")), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return {"error": f"стратегия считалась дольше {timeout:.0f} с и была остановлена"}
    if proc.returncode != 0:
        return {"error": f"процесс стратегии упал: {err.decode('utf-8', errors='replace')[-800:]}"}
    return json.loads(out.decode("utf-8"))
