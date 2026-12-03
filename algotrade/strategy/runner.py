"""Запуск стратегии в отдельном процессе (сервер вызывает его с таймаутом).

    python -m algotrade.strategy.runner < job.json

job: {"lang": "pine"|"python", "code": "...", "candles": [...], "tf": 3600,
      "settings": {...явно заданные...}, "params": {...}, "mode": "backtest"|"live"}

mode=backtest — отчёт бэктеста (как в TradingBot).
mode=live     — сигнал для робота: стратегия прогоняется по последним барам
                (последний — только что закрытый), позиция в конце не закрывается,
                а приказы, выставленные на последнем баре, применяются к позиции:
                {"target": 1 | 0 | -1, ...} — желаемая позиция на следующем баре.

Движок бэктеста (engine, ta, pine, pyapi) взят из TradingBot без изменений логики.
"""

from __future__ import annotations

import json
import sys
import traceback

from .engine import LONG, Bars, Broker, _clean, result
from .pine import PineError, run_pine
from .pyapi import run_python


def live_target(broker: Broker) -> int:
    """Позиция после исполнения приказов, выставленных на последнем баре."""
    pos = 1 if broker.qty > 0 else -1 if broker.qty < 0 else 0
    entry_id = broker.entry_id
    for order in broker.pending:
        if order["kind"] == "close":
            if order["id"] is None or order["id"] == entry_id:
                pos = 0
        else:
            direction = order["dir"]
            pos = direction if (direction == LONG or broker.settings.allow_short) else 0
            entry_id = order["id"]
    return pos


def run_job(job: dict) -> dict:
    bars = Bars.from_candles(job.get("candles") or [])
    if len(bars) < 2:
        return {"error": "слишком мало свечей для расчёта стратегии"}
    lang, code = job.get("lang", "pine"), job.get("code") or ""
    overrides, params = job.get("settings") or {}, job.get("params") or {}
    live = job.get("mode") == "live"
    title, note = None, None
    try:
        if lang == "pine":
            script = run_pine(code, bars, overrides, params, int(job.get("tf") or 3600), finish=not live)
            broker, plots, inputs, title = script.broker, script.plots, list(script.inputs.values()), script.title
            if not script.is_strategy:
                note = "это indicator(), а не strategy(): нарисованы только графики, сделок нет"
        elif lang == "python":
            broker, plots, inputs = run_python(code, bars, overrides, params, finish=not live)
        else:
            return {"error": f"неизвестный язык {lang!r}"}
    except PineError as exc:
        return {"error": str(exc), "line": exc.line}
    except SyntaxError as exc:
        return {"error": f"синтаксическая ошибка: {exc.msg}", "line": exc.lineno}
    except Exception as exc:  # noqa: BLE001 — ошибка в коде пользователя
        line = next((f.lineno for f in reversed(traceback.extract_tb(exc.__traceback__)) if f.filename == "strategy.py"), None)
        return {"error": f"{type(exc).__name__}: {exc}", "line": line, "traceback": traceback.format_exc(limit=6)}
    if live:
        return _clean({
            "target": live_target(broker),
            "position": broker.qty,
            "pending": broker.pending,
            "bars": len(bars),
            "last_time": bars.time[-1],
            "last_close": bars.close[-1],
            "trades": len(broker.trades),
            "note": note,
        })
    res = result(broker, int(job.get("tf") or 60), plots, inputs)
    res.update({"title": title, "note": note})
    return _clean(res)


def main() -> None:
    sys.stdin.reconfigure(encoding="utf-8")
    sys.stdout.reconfigure(encoding="utf-8")
    job = json.load(sys.stdin)
    json.dump(run_job(job), sys.stdout, ensure_ascii=False)


if __name__ == "__main__":
    main()
