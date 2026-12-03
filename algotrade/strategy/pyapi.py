"""Стратегии на Python.

Файл стратегии определяет функции (обе необязательны, но без on_bar сделок не будет):

    SETTINGS = {"initial_capital": 10000, "commission_pct": 0.1}   # необязательно
    PARAMS = {"fast": 9, "slow": 21}                                # видны на странице

    def init(bt):                      # один раз: посчитать индикаторы по всему ряду
        bt.fast = ta.ema(bt.close, bt.params["fast"])
        bt.slow = ta.sma(bt.close, bt.params["slow"])
        bt.plot("EMA", bt.fast)
        bt.plot("SMA", bt.slow)

    def on_bar(bt, i):                 # на закрытии каждого бара i
        if ta.crossed_above(bt.fast, bt.slow, i):
            bt.buy()
        elif ta.crossed_below(bt.fast, bt.slow, i):
            bt.close_position()

Доступно без импорта: ta (индикаторы), math. Ордера исполняются по открытию
следующего бара, стоп/тейк — внутри бара (как в Pine Script).
"""

from __future__ import annotations

import math

from . import ta
from .engine import LONG, SHORT, Bars, Broker, Settings
from .ta import NA


class Backtest:
    """Объект bt, который получает стратегия."""

    def __init__(self, bars: Bars, broker: Broker, params: dict) -> None:
        self._broker = broker
        self._plots: dict[str, dict] = {}
        self.params = params
        self.time, self.open, self.high, self.low = bars.time, bars.open, bars.high, bars.low
        self.close, self.volume = bars.close, bars.volume
        self.n = len(bars)
        self.i = 0

    # ── приказы ──
    def buy(self, qty: float | None = None, id: str = "Long") -> None:
        """Открыть лонг (или перевернуть шорт) по открытию следующего бара."""
        self._broker.entry(id, LONG, qty)

    def sell(self, qty: float | None = None, id: str = "Short") -> None:
        """Открыть шорт (или перевернуть лонг)."""
        self._broker.entry(id, SHORT, qty)

    def close_position(self, id: str | None = None) -> None:
        """Закрыть позицию (bt.close — это ряд цен закрытия)."""
        self._broker.close(id)

    def exit(self, stop: float | None = None, limit: float | None = None, from_entry: str | None = None) -> None:
        """Стоп-лосс и/или тейк-профит для открытой позиции."""
        self._broker.exit("exit", from_entry, stop=stop, limit=limit)

    # ── состояние ──
    @property
    def position(self) -> float:
        """Размер позиции: > 0 лонг, < 0 шорт, 0 — нет позиции."""
        return self._broker.qty

    @property
    def position_price(self) -> float:
        return self._broker.avg_price if self._broker.qty else NA

    @property
    def equity(self) -> float:
        return self._broker.equity_at(self.close[self.i])

    # ── графика ──
    def plot(self, name: str, series, color: str | None = None, pane: str = "price") -> None:
        """Нарисовать ряд на графике (pane="price") или на панели под ним (pane="lower")."""
        values = list(series) if not isinstance(series, (int, float)) else [series] * self.n
        if len(values) != self.n:
            raise ValueError(f"plot({name!r}): длина ряда {len(values)} ≠ числу баров {self.n}")
        self._plots[name] = {"values": [NA if v is None else v for v in values], "color": color, "pane": pane}


def run_python(code: str, bars: Bars, overrides: dict | None, params: dict | None, finish: bool = True) -> tuple[Broker, dict, list[dict]]:
    namespace: dict = {"ta": ta, "math": math, "NA": NA, "__name__": "strategy"}
    exec(compile(code, "strategy.py", "exec"), namespace)
    file_settings = namespace.get("SETTINGS") or {}
    merged = Settings.from_dict({**file_settings, **(overrides or {})})
    defaults = dict(namespace.get("PARAMS") or {})
    used = {**defaults, **{k: type(defaults[k])(v) if k in defaults and isinstance(defaults[k], (int, float)) and not isinstance(defaults[k], bool) else v for k, v in (params or {}).items()}}
    broker = Broker(bars, merged)
    bt = Backtest(bars, broker, used)
    init, on_bar = namespace.get("init"), namespace.get("on_bar") or namespace.get("next")
    if init:
        init(bt)
    for i in range(len(bars)):
        bt.i = i
        broker.on_bar_open(i)
        broker.check_exits(i)
        if on_bar:
            on_bar(bt, i)
        broker.mark(i)
    if finish:  # в режиме робота позиция не закрывается в конце данных
        broker.finish()
    inputs = [{"title": k, "type": type(v).__name__, "default": v} for k, v in defaults.items()]
    return broker, bt._plots, inputs

