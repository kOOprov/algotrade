"""Пробой полос Боллинджера со стопом по ATR.

Вход в лонг, когда закрытие выше верхней полосы; выход — при возврате к средней
линии или по стопу (цена входа минус k × ATR).
"""

PARAMS = {"length": 20, "mult": 2.0, "atr_length": 14, "atr_stop": 2.0}
SETTINGS = {"initial_capital": 10000, "commission_pct": 0.1}


def init(bt):
    p = bt.params
    bt.mid, bt.upper, bt.lower = ta.bbands(bt.close, p["length"], p["mult"])
    bt.atr = ta.atr(bt.high, bt.low, bt.close, p["atr_length"])
    bt.plot("BB верх", bt.upper, color="#7e57c2")
    bt.plot("BB середина", bt.mid, color="#9aa4b2")
    bt.plot("BB низ", bt.lower, color="#7e57c2")


def on_bar(bt, i):
    if math.isnan(bt.upper[i]) or math.isnan(bt.atr[i]):
        return
    if bt.position == 0 and bt.close[i] > bt.upper[i]:
        bt.buy()
    elif bt.position > 0:
        bt.exit(stop=bt.position_price - bt.params["atr_stop"] * bt.atr[i])
        if bt.close[i] < bt.mid[i]:
            bt.close_position()
