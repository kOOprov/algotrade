"""Трендовая стратегия: лонг выше SMA-200, шорт ниже; сигнал — пересечение SMA-50.

Пример работы с шортами и нижней панелью (RSI для наглядности).
"""

PARAMS = {"fast": 50, "slow": 200}


def init(bt):
    bt.fast = ta.sma(bt.close, bt.params["fast"])
    bt.slow = ta.sma(bt.close, bt.params["slow"])
    bt.plot("SMA быстрая", bt.fast, color="#26a69a")
    bt.plot("SMA медленная", bt.slow, color="#ef5350")
    bt.plot("RSI 14", ta.rsi(bt.close, 14), color="#4c8dff", pane="lower")


def on_bar(bt, i):
    if ta.crossed_above(bt.fast, bt.slow, i):
        bt.buy()
    elif ta.crossed_below(bt.fast, bt.slow, i):
        bt.sell()
