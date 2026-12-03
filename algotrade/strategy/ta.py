"""Технические индикаторы.

Каждый индикатор — класс с методом update(x) -> значение на текущем баре (пошагово,
как в Pine Script). Функции с теми же именами считают индикатор по целому ряду:

    from algotrade.strategy import ta
    fast = ta.ema(close, 9)            # список той же длины, в начале — NA
    macd, signal, hist = ta.macd(close)

Значения формулы совпадают с Pine v5 (ta.sma, ta.ema, ta.rma, ta.rsi, ta.stdev...).
"""

from __future__ import annotations

import math
from collections import deque

NA = float("nan")


def is_na(x) -> bool:
    return x is None or (isinstance(x, float) and math.isnan(x))


def nz(x, default=0.0):
    return default if is_na(x) else x


# ── пошаговые индикаторы ────────────────────────────────────────────────────
class SMA:
    def __init__(self, length: int) -> None:
        self.n = max(1, int(length))
        self.window: deque = deque()
        self.total = 0.0

    def update(self, x):
        if is_na(x):
            return NA
        self.window.append(x)
        self.total += x
        if len(self.window) > self.n:
            self.total -= self.window.popleft()
        return self.total / self.n if len(self.window) == self.n else NA


class WMA:
    def __init__(self, length: int) -> None:
        self.n = max(1, int(length))
        self.window: deque = deque(maxlen=self.n)

    def update(self, x):
        if is_na(x):
            return NA
        self.window.append(x)
        if len(self.window) < self.n:
            return NA
        weights = range(1, self.n + 1)
        return sum(w * v for w, v in zip(weights, self.window)) / (self.n * (self.n + 1) / 2)


class _Smoothed:
    """Экспоненциальное сглаживание, первое значение — SMA (как в Pine)."""

    def __init__(self, length: int, alpha: float) -> None:
        self.seed = SMA(length)
        self.alpha = alpha
        self.value = NA

    def update(self, x):
        if is_na(x):
            return self.value if not is_na(self.value) else NA
        if is_na(self.value):
            self.value = self.seed.update(x)
        else:
            self.value = self.alpha * x + (1 - self.alpha) * self.value
        return self.value


class EMA(_Smoothed):
    def __init__(self, length: int) -> None:
        super().__init__(length, 2 / (max(1, int(length)) + 1))


class RMA(_Smoothed):
    def __init__(self, length: int) -> None:
        super().__init__(length, 1 / max(1, int(length)))


class RSI:
    def __init__(self, length: int) -> None:
        self.up, self.down = RMA(length), RMA(length)
        self.prev = NA

    def update(self, x):
        if is_na(x):
            return NA
        prev, self.prev = self.prev, x
        if is_na(prev):
            return NA
        change = x - prev
        up, down = self.up.update(max(change, 0.0)), self.down.update(max(-change, 0.0))
        if is_na(up) or is_na(down):
            return NA
        if down == 0:
            return 100.0 if up != 0 else 50.0
        return 100 - 100 / (1 + up / down)


class Stdev:
    """Стандартное отклонение по генеральной совокупности (ta.stdev, biased=true)."""

    def __init__(self, length: int) -> None:
        self.n = max(1, int(length))
        self.window: deque = deque(maxlen=self.n)

    def update(self, x):
        if is_na(x):
            return NA
        self.window.append(x)
        if len(self.window) < self.n:
            return NA
        mean = sum(self.window) / self.n
        return math.sqrt(sum((v - mean) ** 2 for v in self.window) / self.n)


class Highest:
    def __init__(self, length: int, fn=max) -> None:
        self.window: deque = deque(maxlen=max(1, int(length)))
        self.fn = fn

    def update(self, x):
        if is_na(x):
            return NA
        self.window.append(x)
        return self.fn(self.window) if len(self.window) == self.window.maxlen else NA


class Lowest(Highest):
    def __init__(self, length: int) -> None:
        super().__init__(length, min)


class TR:
    def __init__(self) -> None:
        self.prev_close = NA

    def update(self, high, low, close):
        prev, self.prev_close = self.prev_close, close
        if is_na(prev):
            return high - low
        return max(high - low, abs(high - prev), abs(low - prev))


class ATR:
    def __init__(self, length: int) -> None:
        self.tr, self.rma = TR(), RMA(length)

    def update(self, high, low, close):
        return self.rma.update(self.tr.update(high, low, close))


class MACD:
    def __init__(self, fast: int = 12, slow: int = 26, signal: int = 9) -> None:
        self.fast, self.slow, self.signal = EMA(fast), EMA(slow), EMA(signal)

    def update(self, x):
        f, s = self.fast.update(x), self.slow.update(x)
        if is_na(f) or is_na(s):
            return NA, NA, NA
        m = f - s
        sig = self.signal.update(m)
        return m, sig, (m - sig) if not is_na(sig) else NA


class BB:
    def __init__(self, length: int = 20, mult: float = 2.0) -> None:
        self.sma, self.sd, self.mult = SMA(length), Stdev(length), mult

    def update(self, x):
        mid, sd = self.sma.update(x), self.sd.update(x)
        if is_na(mid) or is_na(sd):
            return NA, NA, NA
        return mid, mid + self.mult * sd, mid - self.mult * sd


class Stoch:
    def __init__(self, length: int) -> None:
        self.hi, self.lo = Highest(length), Lowest(length)

    def update(self, src, high, low):
        hh, ll = self.hi.update(high), self.lo.update(low)
        if is_na(hh) or is_na(ll) or is_na(src):
            return NA
        return 100 * (src - ll) / (hh - ll) if hh != ll else 50.0


class VWAP:
    """Накопительная VWAP с начала данных (без сброса по сессиям)."""

    def __init__(self) -> None:
        self.pv = self.v = 0.0

    def update(self, price, volume):
        if is_na(price):
            return NA
        volume = nz(volume)
        self.pv += price * volume
        self.v += volume
        return self.pv / self.v if self.v else price


class Change:
    def __init__(self, length: int = 1) -> None:
        self.window: deque = deque(maxlen=max(1, int(length)) + 1)

    def update(self, x):
        self.window.append(x)
        if len(self.window) < self.window.maxlen or is_na(x) or is_na(self.window[0]):
            return NA
        return x - self.window[0]


class Cross:
    """Пересечение рядов a и b: direction=+1 снизу вверх, -1 сверху вниз, 0 — любое."""

    def __init__(self, direction: int) -> None:
        self.direction = direction
        self.prev = (NA, NA)

    def update(self, a, b) -> bool:
        pa, pb = self.prev
        self.prev = (a, b)
        if any(is_na(v) for v in (a, b, pa, pb)):
            return False
        up, down = pa <= pb and a > b, pa >= pb and a < b
        return up if self.direction > 0 else down if self.direction < 0 else up or down


# ── функции по целому ряду ──────────────────────────────────────────────────
def _run(indicator, *series):
    return [indicator.update(*values) for values in zip(*series)]


def sma(src, length=14):
    return _run(SMA(length), src)


def ema(src, length=14):
    return _run(EMA(length), src)


def rma(src, length=14):
    return _run(RMA(length), src)


def wma(src, length=14):
    return _run(WMA(length), src)


def rsi(src, length=14):
    return _run(RSI(length), src)


def stdev(src, length=20):
    return _run(Stdev(length), src)


def highest(src, length=20):
    return _run(Highest(length), src)


def lowest(src, length=20):
    return _run(Lowest(length), src)


def atr(high, low, close, length=14):
    return _run(ATR(length), high, low, close)


def stoch(close, high, low, length=14):
    return _run(Stoch(length), close, high, low)


def vwap(price, volume):
    return _run(VWAP(), price, volume)


def change(src, length=1):
    return _run(Change(length), src)


def macd(src, fast=12, slow=26, signal=9):
    rows = _run(MACD(fast, slow, signal), src)
    return [r[0] for r in rows], [r[1] for r in rows], [r[2] for r in rows]


def bbands(src, length=20, mult=2.0):
    rows = _run(BB(length, mult), src)
    return [r[0] for r in rows], [r[1] for r in rows], [r[2] for r in rows]


def crossover(a, b):
    return _run(Cross(+1), a, b)


def crossunder(a, b):
    return _run(Cross(-1), a, b)


def crossed_above(a, b, i: int) -> bool:
    """Ряд a пересёк b снизу вверх на баре i."""
    return i > 0 and not any(is_na(v) for v in (a[i], b[i], a[i - 1], b[i - 1])) and a[i - 1] <= b[i - 1] and a[i] > b[i]


def crossed_below(a, b, i: int) -> bool:
    return i > 0 and not any(is_na(v) for v in (a[i], b[i], a[i - 1], b[i - 1])) and a[i - 1] >= b[i - 1] and a[i] < b[i]
