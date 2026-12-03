"""Движок бэктеста: брокер-эмулятор и метрики.

Модель исполнения как в Pine Script по умолчанию: стратегия считается на закрытии
бара, рыночные ордера исполняются по открытию следующего бара; стоп и тейк
(strategy.exit) проверяются внутри следующих баров по high/low — если за бар
задеты оба, считаем, что сначала сработал стоп (осторожная оценка).
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field

from .ta import NA, is_na

LONG, SHORT = 1, -1


@dataclass
class Settings:
    initial_capital: float = 10_000.0
    commission_pct: float = 0.1  # % от оборота каждой сделки
    qty_type: str = "percent_of_equity"  # percent_of_equity | cash | fixed
    qty_value: float = 100.0
    slippage_pct: float = 0.0
    pyramiding: int = 1
    allow_short: bool = True

    @classmethod
    def from_dict(cls, data: dict | None) -> "Settings":
        known = {f for f in cls.__dataclass_fields__}
        return cls(**{k: v for k, v in (data or {}).items() if k in known and v is not None})


@dataclass
class Bars:
    time: list[int]
    open: list[float]
    high: list[float]
    low: list[float]
    close: list[float]
    volume: list[float] = field(default_factory=list)

    def __post_init__(self) -> None:
        if not self.volume:
            self.volume = [0.0] * len(self.time)

    def __len__(self) -> int:
        return len(self.time)

    @classmethod
    def from_candles(cls, candles: list[dict]) -> "Bars":
        return cls(
            time=[int(c["time"]) for c in candles],
            open=[float(c["open"]) for c in candles],
            high=[float(c["high"]) for c in candles],
            low=[float(c["low"]) for c in candles],
            close=[float(c["close"]) for c in candles],
            volume=[float(c.get("volume") or 0) for c in candles],
        )


class Broker:
    def __init__(self, bars: Bars, settings: Settings | None = None) -> None:
        self.bars = bars
        self.settings = settings or Settings()
        self.cash = self.settings.initial_capital
        self.qty = 0.0  # >0 лонг, <0 шорт
        self.avg_price = 0.0
        self.entry_id: str | None = None
        self.entry_bar = 0
        self.entries = 0  # сколько входов в текущей позиции (пирамидинг)
        self.entry_fees = 0.0  # комиссии входа открытой позиции — вычитаем из итога сделки
        self.pending: list[dict] = []
        self.exits: dict[str | None, dict] = {}
        self.trades: list[dict] = []
        self.markers: list[dict] = []
        self.equity: list[float] = []
        self.i = 0

    # ── состояние ──
    @property
    def position(self) -> float:
        return self.qty

    def equity_at(self, price: float) -> float:
        return self.cash + self.qty * price

    # ── приказы стратегии (исполняются на следующем баре) ──
    def entry(self, id: str, direction: int, qty: float | None = None) -> None:
        if direction == SHORT and not self.settings.allow_short:
            self.close(None)
            return
        self.pending.append({"kind": "entry", "id": str(id), "dir": direction, "qty": qty})

    def close(self, id: str | None = None) -> None:
        self.pending.append({"kind": "close", "id": None if id is None else str(id)})

    def close_all(self) -> None:
        self.close(None)

    def exit(self, id: str, from_entry: str | None = None, stop: float | None = None, limit: float | None = None) -> None:
        stop = None if stop is None or is_na(stop) else float(stop)
        limit = None if limit is None or is_na(limit) else float(limit)
        if stop is None and limit is None:
            return
        self.exits[None if from_entry is None else str(from_entry)] = {"id": str(id), "stop": stop, "limit": limit}

    def cancel_exits(self) -> None:
        self.exits.clear()

    # ── цикл по барам ──
    def on_bar_open(self, i: int) -> None:
        """Исполнить приказы, выставленные на прошлом баре, по открытию бара i."""
        self.i = i
        orders, self.pending = self.pending, []
        price = self.bars.open[i]
        for order in orders:
            if order["kind"] == "close":
                if self.qty and (order["id"] is None or order["id"] == self.entry_id):
                    self._close_position(price, i, "close", order["id"] or "close")
            else:
                self._enter(order, price, i)

    def check_exits(self, i: int) -> None:
        """Стоп/тейк внутри бара i."""
        if not self.qty or not self.exits:
            return
        order = self.exits.get(self.entry_id) or self.exits.get(None)
        if order is None:
            return
        o, h, l = self.bars.open[i], self.bars.high[i], self.bars.low[i]
        stop, limit = order["stop"], order["limit"]
        if self.qty > 0:
            if stop is not None and l <= stop:
                return self._close_position(min(o, stop), i, "stop", order["id"])
            if limit is not None and h >= limit:
                return self._close_position(max(o, limit), i, "limit", order["id"])
        else:
            if stop is not None and h >= stop:
                return self._close_position(max(o, stop), i, "stop", order["id"])
            if limit is not None and l <= limit:
                return self._close_position(min(o, limit), i, "limit", order["id"])

    def mark(self, i: int) -> None:
        self.equity.append(self.equity_at(self.bars.close[i]))

    def finish(self) -> None:
        """Закрыть позицию по последней цене — чтобы открытая сделка попала в отчёт."""
        if self.qty and len(self.bars):
            last = len(self.bars) - 1
            self._close_position(self.bars.close[last], last, "end", "конец данных", slippage=False)
            self.equity[-1] = self.cash

    # ── внутреннее ──
    def _fill_price(self, price: float, direction: int) -> float:
        return price * (1 + direction * self.settings.slippage_pct / 100)

    def _fee(self, value: float) -> float:
        return abs(value) * self.settings.commission_pct / 100

    def _size(self, price: float) -> float:
        s = self.settings
        if s.qty_type == "fixed":
            return s.qty_value
        if s.qty_type == "cash":
            return s.qty_value / price
        equity = self.equity_at(price)
        # с поправкой на комиссию, чтобы 100% капитала не ушли в минус по кэшу
        return max(0.0, equity * s.qty_value / 100 / (price * (1 + s.commission_pct / 100)))

    def _enter(self, order: dict, price: float, i: int) -> None:
        direction = order["dir"]
        if self.qty and math.copysign(1, self.qty) != direction:
            self._close_position(price, i, "reverse", order["id"])
        if self.qty and self.entries >= self.settings.pyramiding:
            return
        fill = self._fill_price(price, direction)
        qty = order["qty"] if order["qty"] is not None else self._size(fill)
        if not qty or qty <= 0 or is_na(qty):
            return
        signed = qty * direction
        self.cash -= signed * fill + self._fee(signed * fill)
        total = self.qty + signed
        self.avg_price = (self.avg_price * self.qty + fill * signed) / total if self.qty else fill
        if not self.qty:
            self.entry_bar, self.entry_id, self.entries, self.entry_fees = i, order["id"], 0, 0.0
        self.entry_fees += self._fee(signed * fill)
        self.qty = total
        self.entries += 1
        self.markers.append(
            {
                "time": self.bars.time[i],
                "position": "belowBar" if direction == LONG else "aboveBar",
                "shape": "arrowUp" if direction == LONG else "arrowDown",
                "color": "#26a69a" if direction == LONG else "#ef5350",
                "text": "L" if direction == LONG else "S",
            }
        )

    def _close_position(self, price: float, i: int, reason: str, label: str, *, slippage: bool = True) -> None:
        direction = 1 if self.qty > 0 else -1
        fill = self._fill_price(price, -direction) if slippage else price
        exit_fee = self._fee(self.qty * fill)
        self.cash += self.qty * fill - exit_fee
        gross = (fill - self.avg_price) * self.qty
        pnl = gross - exit_fee - self.entry_fees
        cost = abs(self.avg_price * self.qty)
        self.trades.append(
            {
                "id": self.entry_id,
                "direction": "long" if direction > 0 else "short",
                "entry_time": self.bars.time[self.entry_bar],
                "exit_time": self.bars.time[i],
                "entry_price": self.avg_price,
                "exit_price": fill,
                "qty": abs(self.qty),
                "pnl": pnl,
                "pnl_pct": pnl / cost * 100 if cost else 0.0,
                "bars": i - self.entry_bar,
                "exit_reason": reason,
            }
        )
        self.markers.append(
            {
                "time": self.bars.time[i],
                "position": "aboveBar" if direction > 0 else "belowBar",
                "shape": "circle",
                "color": "#22c55e" if pnl > 0 else "#f43f5e",
                "text": "",
            }
        )
        self.qty, self.avg_price, self.entry_id, self.entries, self.entry_fees = 0.0, 0.0, None, 0, 0.0
        self.exits.clear()


def metrics(broker: Broker, tf_seconds: int) -> dict:
    s, bars, eq, trades = broker.settings, broker.bars, broker.equity, broker.trades
    start, final = s.initial_capital, eq[-1] if eq else s.initial_capital
    peak, max_dd = start, 0.0
    for v in eq:
        peak = max(peak, v)
        max_dd = max(max_dd, (peak - v) / peak * 100 if peak else 0.0)
    wins = [t["pnl"] for t in trades if t["pnl"] > 0]
    losses = [t["pnl"] for t in trades if t["pnl"] <= 0]
    returns = [(b - a) / a for a, b in zip(eq, eq[1:]) if a]
    sharpe = NA
    if len(returns) > 2:
        mean = sum(returns) / len(returns)
        sd = math.sqrt(sum((r - mean) ** 2 for r in returns) / (len(returns) - 1))
        if sd:
            sharpe = mean / sd * math.sqrt(365 * 86400 / max(tf_seconds, 1))
    buy_hold = (bars.close[-1] / bars.close[0] - 1) * 100 if len(bars) > 1 and bars.close[0] else NA
    gross_loss = -sum(losses)
    return {
        "net_profit": final - start,
        "net_profit_pct": (final / start - 1) * 100 if start else NA,
        "final_equity": final,
        "max_drawdown_pct": max_dd,
        "trades": len(trades),
        "win_rate": len(wins) / len(trades) * 100 if trades else NA,
        "profit_factor": sum(wins) / gross_loss if gross_loss else (NA if not wins else float("inf")),
        "avg_trade": sum(t["pnl"] for t in trades) / len(trades) if trades else NA,
        "avg_win": sum(wins) / len(wins) if wins else NA,
        "avg_loss": sum(losses) / len(losses) if losses else NA,
        "sharpe": sharpe,
        "buy_hold_pct": buy_hold,
        "exposure_pct": sum(t["bars"] for t in trades) / len(bars) * 100 if len(bars) else NA,
    }


def result(broker: Broker, tf_seconds: int, plots: dict[str, dict], inputs: list[dict]) -> dict:
    bars = broker.bars
    return {
        "settings": asdict(broker.settings),
        "metrics": _clean(metrics(broker, tf_seconds)),
        "equity": [{"time": t, "value": v} for t, v in zip(bars.time, broker.equity)],
        "trades": _clean(broker.trades),
        "markers": broker.markers,
        "plots": [_plot_out(name, p, bars.time) for name, p in plots.items()],
        "inputs": inputs,
        "bars": len(bars),
        "from": bars.time[0] if len(bars) else None,
        "to": bars.time[-1] if len(bars) else None,
    }


def _plot_out(name: str, p: dict, times: list[int]) -> dict:
    """Линия для графика: NA -> разрыв (value=None), цвет по барам — только если он меняется."""
    colors = p.get("colors") or []
    varying = len({c for c in colors if c}) > 1
    data = []
    for i, (t, v) in enumerate(zip(times, p["values"])):
        point = {"time": t, "value": None if is_na(v) else v}
        if varying and colors[i] and point["value"] is not None:
            point["color"] = colors[i]
        data.append(point)
    while data and data[0]["value"] is None:  # пустое начало не нужно
        data.pop(0)
    return {
        "name": name,
        "color": p.get("color"),
        "pane": p.get("pane", "price"),
        "width": p.get("width", 2),
        "style": p.get("style", "line"),
        "data": data,
    }


def _clean(value):
    """NaN/inf -> None, чтобы JSON был валидным."""
    if isinstance(value, dict):
        return {k: _clean(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_clean(v) for v in value]
    if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
        return None
    return value
