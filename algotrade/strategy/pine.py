"""Интерпретатор подмножества Pine Script v5 для бэктеста.

Поддерживается:
  * strategy(...)/indicator(...), input.int/float/bool/string/source, plot(...)
  * переменные, var, :=, +=, -=, *=, /=, кортежи [a, b, c] = ta.macd(...)
  * история рядов: close[1], myVar[2], ta.sma(close, 10)[1]
  * if / else if / else (блоки отступами), switch (с выражением и без), тернарный ?:, and / or / not
  * однострочные и блочные функции:  f(x) => x * 2
  * ta.*: sma ema rma wma rsi stdev highest lowest atr tr macd bb stoch vwap change
          mom roc crossover crossunder cross barssince cum
    (и v4-имена без префикса: sma(), ema(), crossover()...)
  * math.* (включая скользящую math.sum), nz, na, color.new/rgb, barstate.*, timeframe.*,
    strategy.entry/order/close/close_all/exit/cancel_all,
    strategy.position_size, strategy.equity, strategy.position_avg_price

  * plot(): цвет по барам, толщина, стиль (линия с разрывами, точки), display
Не поддерживаются циклы for/while, массивы, request.security, label/line/box
(рисующие функции fill/bgcolor/barcolor/label... молча игнорируются).
"""

from __future__ import annotations

import math
import re
from collections import deque
from dataclasses import dataclass, field

from . import ta
from .engine import LONG, SHORT, Bars, Broker, Settings
from .ta import NA, is_na

# ── лексер ──────────────────────────────────────────────────────────────────
TOKEN_RE = re.compile(
    r"""
    (?P<num>\d+\.\d*(?:[eE][-+]?\d+)?|\.\d+(?:[eE][-+]?\d+)?|\d+(?:[eE][-+]?\d+)?)
    |(?P<str>"(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*')
    |(?P<color>\#[0-9a-fA-F]{6,8})
    |(?P<name>[A-Za-z_][A-Za-z_0-9]*(?:\.[A-Za-z_][A-Za-z_0-9]*)*)
    |(?P<op>:=|==|!=|<=|>=|=>|\+=|-=|\*=|/=|[-+*/%<>=?:(),\[\]])
    |(?P<ws>[ \t]+)
    """,
    re.VERBOSE,
)
TYPE_WORDS = {"int", "float", "bool", "string", "color", "series", "simple", "const", "line", "label"}


class PineError(Exception):
    def __init__(self, msg: str, line: int | None = None) -> None:
        super().__init__(f"строка {line}: {msg}" if line else msg)
        self.line = line


@dataclass
class Tok:
    kind: str
    value: object
    line: int


def _strip_comment(line: str) -> str:
    out, quote = [], None
    i = 0
    while i < len(line):
        ch = line[i]
        if quote:
            out.append(ch)
            if ch == "\\" and i + 1 < len(line):
                out.append(line[i + 1])
                i += 1
            elif ch == quote:
                quote = None
        elif ch in "\"'":
            quote = ch
            out.append(ch)
        elif line.startswith("//", i):
            break
        else:
            out.append(ch)
        i += 1
    return "".join(out).rstrip()


def tokenize_line(text: str, line_no: int) -> list[Tok]:
    toks, pos = [], 0
    while pos < len(text):
        m = TOKEN_RE.match(text, pos)
        if not m:
            raise PineError(f"непонятный символ {text[pos]!r}", line_no)
        pos = m.end()
        kind = m.lastgroup
        if kind == "ws":
            continue
        value = m.group()
        if kind == "num":
            value = float(value) if any(c in value for c in ".eE") else int(value)
        elif kind == "str":
            value = bytes(value[1:-1], "utf-8").decode("unicode_escape") if "\\" in value else value[1:-1]
        toks.append(Tok(kind, value, line_no))
    return toks


def logical_lines(source: str) -> list[tuple[int, list[Tok], int]]:
    """(уровень отступа, токены, номер строки); склеивает переносы внутри скобок
    и строки-продолжения с отступом, не кратным 4."""
    result: list[list] = []
    depth = 0
    for no, raw in enumerate(source.replace("\t", "    ").splitlines(), 1):
        text = _strip_comment(raw)
        if not text.strip():
            continue
        indent = len(text) - len(text.lstrip(" "))
        toks = tokenize_line(text.strip(), no)
        continuation = depth > 0 or (result and indent % 4 != 0)
        if continuation and result:
            result[-1][1].extend(toks)
        else:
            result.append([indent // 4, toks, no])
        for t in toks:
            if t.kind == "op" and t.value in "([":
                depth += 1
            elif t.kind == "op" and t.value in ")]":
                depth = max(0, depth - 1)
    return [tuple(r) for r in result]


# ── AST ─────────────────────────────────────────────────────────────────────
_ids = iter(range(1, 10**9))


@dataclass
class Node:
    line: int
    id: int = field(default_factory=lambda: next(_ids), init=False)


@dataclass
class Const(Node):
    value: object


@dataclass
class Name(Node):
    name: str


@dataclass
class Call(Node):
    func: str
    args: list
    kwargs: dict


@dataclass
class Index(Node):
    expr: Node
    offset: Node


@dataclass
class BinOp(Node):
    op: str
    a: Node
    b: Node


@dataclass
class Unary(Node):
    op: str
    a: Node


@dataclass
class Ternary(Node):
    cond: Node
    a: Node
    b: Node


@dataclass
class TupleLit(Node):
    items: list


@dataclass
class Switch(Node):
    subject: Node | None
    cases: list  # [(значение/условие или None для default, результат)]


_SWITCHES: dict[str, Switch] = {}  # switch встраивается в выражение через имя-заглушку


@dataclass
class Assign(Node):
    name: str
    expr: Node
    is_var: bool = False


@dataclass
class Reassign(Node):
    name: str
    op: str
    expr: Node


@dataclass
class TupleAssign(Node):
    names: list
    expr: Node


@dataclass
class If(Node):
    branches: list  # [(cond, body)], cond=None — else


@dataclass
class ExprStmt(Node):
    expr: Node


@dataclass
class FuncDef(Node):
    name: str
    params: list
    body: list  # список операторов; значение последнего — результат


class Parser:
    def __init__(self, toks: list[Tok], line: int) -> None:
        self.toks, self.pos, self.line = toks, 0, line

    def peek(self, offset: int = 0):
        i = self.pos + offset
        return self.toks[i] if i < len(self.toks) else None

    def at(self, value) -> bool:
        t = self.peek()
        return t is not None and t.kind in ("op", "name") and t.value == value

    def take(self, value=None) -> Tok:
        t = self.peek()
        if t is None:
            raise PineError("неожиданный конец строки", self.line)
        if value is not None and t.value != value:
            raise PineError(f"ожидалось {value!r}, а встретилось {t.value!r}", self.line)
        self.pos += 1
        return t

    def done(self) -> bool:
        return self.pos >= len(self.toks)

    # выражения: ternary > or > and > not > сравнение > +- > */% > унарный > постфикс
    def expr(self) -> Node:
        cond = self.or_()
        if self.at("?"):
            self.take("?")
            a = self.expr()
            self.take(":")
            b = self.expr()
            return Ternary(self.line, cond, a, b)
        return cond

    def or_(self):
        node = self.and_()
        while self.at("or"):
            self.take()
            node = BinOp(self.line, "or", node, self.and_())
        return node

    def and_(self):
        node = self.not_()
        while self.at("and"):
            self.take()
            node = BinOp(self.line, "and", node, self.not_())
        return node

    def not_(self):
        if self.at("not"):
            self.take()
            return Unary(self.line, "not", self.not_())
        return self.compare()

    def compare(self):
        node = self.additive()
        while self.peek() and self.peek().kind == "op" and self.peek().value in ("==", "!=", "<", ">", "<=", ">="):
            op = self.take().value
            node = BinOp(self.line, op, node, self.additive())
        return node

    def additive(self):
        node = self.term()
        while self.peek() and self.peek().kind == "op" and self.peek().value in ("+", "-"):
            op = self.take().value
            node = BinOp(self.line, op, node, self.term())
        return node

    def term(self):
        node = self.unary()
        while self.peek() and self.peek().kind == "op" and self.peek().value in ("*", "/", "%"):
            op = self.take().value
            node = BinOp(self.line, op, node, self.unary())
        return node

    def unary(self):
        if self.peek() and self.peek().kind == "op" and self.peek().value in ("-", "+"):
            op = self.take().value
            return Unary(self.line, op, self.unary())
        return self.postfix()

    def postfix(self):
        node = self.primary()
        while self.at("["):
            self.take("[")
            offset = self.expr()
            self.take("]")
            node = Index(self.line, node, offset)
        return node

    def primary(self):
        t = self.take()
        if t.kind == "num" or t.kind == "str" or t.kind == "color":
            return Const(self.line, t.value)
        if t.kind == "op" and t.value == "(":
            node = self.expr()
            self.take(")")
            return node
        if t.kind == "op" and t.value == "[":
            items = []
            while not self.at("]"):
                items.append(self.expr())
                if self.at(","):
                    self.take(",")
            self.take("]")
            return TupleLit(self.line, items)
        if t.kind == "name":
            if t.value in ("true", "false"):
                return Const(self.line, t.value == "true")
            if self.at("("):
                return self.call(t.value)
            return Name(self.line, t.value)
        raise PineError(f"неожиданный символ {t.value!r}", self.line)

    def call(self, func: str) -> Call:
        self.take("(")
        args, kwargs = [], {}
        while not self.at(")"):
            t, nxt = self.peek(), self.peek(1)
            if t and t.kind == "name" and nxt and nxt.kind == "op" and nxt.value == "=":
                self.pos += 2
                kwargs[t.value] = self.expr()
            else:
                args.append(self.expr())
            if self.at(","):
                self.take(",")
            elif not self.at(")"):
                raise PineError("ожидалась ',' или ')'", self.line)
        self.take(")")
        return Call(self.line, func, args, kwargs)


def _statement(toks: list[Tok], line: int) -> Node:
    p = Parser(toks, line)
    # функция:  name(a, b) => ...
    if toks and toks[0].kind == "name" and len(toks) > 1 and toks[1].value == "(":
        depth, j = 0, 1
        while j < len(toks):
            if toks[j].value == "(":
                depth += 1
            elif toks[j].value == ")":
                depth -= 1
                if depth == 0:
                    break
            j += 1
        if j + 1 < len(toks) and toks[j + 1].value == "=>":
            params = [t.value for t in toks[2:j] if t.kind == "name"]
            body_toks = toks[j + 2 :]
            body = [_statement(body_toks, line)] if body_toks else []
            return FuncDef(line, toks[0].value, params, body)
    # [a, b] = expr
    if toks and toks[0].value == "[" and any(t.value == "=" for t in toks):
        eq = next(i for i, t in enumerate(toks) if t.value == "=")
        names = [t.value for t in toks[1 : eq - 1] if t.kind == "name"]
        p.pos = eq + 1
        return TupleAssign(line, names, p.expr())
    # var / типы перед именем
    is_var = False
    while p.peek() and p.peek().kind == "name" and p.peek().value in {"var", "varip"} | TYPE_WORDS:
        nxt = p.peek(1)
        if nxt is None or nxt.kind != "name":
            break
        is_var = is_var or p.peek().value in ("var", "varip")
        p.take()
    t, nxt = p.peek(), p.peek(1)
    if t and t.kind == "name" and nxt and nxt.kind == "op" and nxt.value in ("=", ":=", "+=", "-=", "*=", "/="):
        p.pos += 2
        expr = p.expr()
        if not p.done():
            raise PineError(f"лишнее в конце строки: {p.peek().value!r}", line)
        if nxt.value == "=":
            return Assign(line, t.value, expr, is_var)
        return Reassign(line, t.value, nxt.value, expr)
    expr = p.expr()
    if not p.done():
        raise PineError(f"лишнее в конце строки: {p.peek().value!r}", line)
    return ExprStmt(line, expr)


def parse(source: str) -> list[Node]:
    lines = logical_lines(source)
    pos = 0

    def block(level: int) -> list[Node]:
        nonlocal pos
        stmts: list[Node] = []
        while pos < len(lines):
            indent, toks, no = lines[pos]
            if indent < level:
                break
            if indent > level:
                raise PineError("лишний отступ", no)
            head = toks[0].value if toks else None
            if head in ("for", "while"):
                raise PineError(f"«{head}» пока не поддерживается", no)
            sw = next((j for j, t in enumerate(toks) if t.kind == "name" and t.value == "switch"), None)
            if sw is not None:
                pos += 1
                node = switch_block(level, toks[sw + 1 :], no)
                placeholder = f"__switch_{node.id}"
                _SWITCHES[placeholder] = node
                stmts.append(_statement(toks[:sw] + [Tok("name", placeholder, no)], no))
                continue
            if head == "if":
                stmts.append(if_chain(level))
                continue
            pos += 1
            stmt = _statement(toks, no)
            if isinstance(stmt, FuncDef) and not stmt.body:
                stmt.body = block(level + 1)
                if not stmt.body:
                    raise PineError("пустое тело функции", no)
            stmts.append(stmt)
        return stmts

    def switch_block(level: int, subject_toks: list[Tok], no: int) -> Switch:
        nonlocal pos
        subject = Parser(subject_toks, no).expr() if subject_toks else None
        cases = []
        while pos < len(lines) and lines[pos][0] > level:
            indent, toks, cno = lines[pos]
            if indent != level + 1:
                raise PineError("неверный отступ в switch", cno)
            arrow = next((j for j, t in enumerate(toks) if t.kind == "op" and t.value == "=>"), None)
            if arrow is None:
                raise PineError("в switch ожидается «значение => результат»", cno)
            if arrow == len(toks) - 1:
                raise PineError("многострочный результат в switch пока не поддерживается", cno)
            cond = Parser(toks[:arrow], cno).expr() if arrow else None
            p = Parser(toks[arrow + 1 :], cno)
            result = p.expr()
            if not p.done():
                raise PineError("лишнее после результата в switch", cno)
            cases.append((cond, result))
            pos += 1
        if not cases:
            raise PineError("пустой switch", no)
        return Switch(no, subject, cases)

    def if_chain(level: int) -> If:
        nonlocal pos
        branches = []
        indent, toks, no = lines[pos]
        node = If(no, branches)
        while True:
            pos += 1
            if toks[0].value == "else" and (len(toks) == 1):
                cond = None
            else:
                start = 2 if toks[0].value == "else" else 1  # else if ...
                p = Parser(toks[start:], no)
                cond = p.expr()
                if not p.done():
                    raise PineError("лишнее после условия if", no)
            branches.append((cond, block(level + 1)))
            if cond is None or pos >= len(lines):
                break
            indent, toks, no = lines[pos]
            if indent != level or not toks or toks[0].value != "else":
                break
        return node

    stmts = block(0)
    if pos < len(lines):
        raise PineError("неверный отступ", lines[pos][2])
    return stmts


# ── выполнение ──────────────────────────────────────────────────────────────
class Series:
    """Значения переменной по барам."""

    def __init__(self, persistent: bool = False) -> None:
        self.values: list = []
        self.persistent = persistent

    def ensure(self, i: int) -> None:
        while len(self.values) <= i:
            self.values.append(self.values[-1] if self.persistent and self.values else NA)

    def set(self, i: int, v) -> None:
        self.ensure(i)
        self.values[i] = v

    def get(self, i: int):
        if i < 0:
            return NA
        self.ensure(i)
        return self.values[i]


def _truthy(v) -> bool:
    return not is_na(v) and bool(v)


def _num(v):
    return NA if v is None else v


TA_CLASSES = {
    "sma": ta.SMA, "ema": ta.EMA, "rma": ta.RMA, "wma": ta.WMA, "rsi": ta.RSI, "stdev": ta.Stdev,
    "highest": ta.Highest, "lowest": ta.Lowest,
}
STRATEGY_CONSTS = {
    "strategy.long": LONG, "strategy.short": SHORT,
    "strategy.percent_of_equity": "percent_of_equity", "strategy.cash": "cash", "strategy.fixed": "fixed",
    "strategy.commission.percent": "percent",
}


PINE_COLORS = {
    "red": "#F23645", "green": "#089981", "blue": "#2962FF", "orange": "#FF9800", "teal": "#00897B",
    "purple": "#9C27B0", "yellow": "#FFEB3B", "aqua": "#00BCD4", "fuchsia": "#E040FB", "gray": "#787B86",
    "silver": "#B2B5BE", "white": "#FFFFFF", "black": "#363A45", "lime": "#00E676", "maroon": "#880E4F",
    "navy": "#311B92", "olive": "#808000",
}
DISPLAY = {
    "display.none": 0, "display.pane": 1, "display.data_window": 2, "display.status_line": 4,
    "display.price_scale": 8, "display.all": 15,
}


def _color_new(color, transp):
    """color.new(#RRGGBB или rgba(...), прозрачность 0..100) -> rgba(...)."""
    if color is None or is_na(color) or not isinstance(color, str):
        return NA
    alpha = 1 - (0 if is_na(transp) else float(transp)) / 100
    c = color.strip()
    if c.startswith("#") and len(c) in (7, 9):
        r, g, b = int(c[1:3], 16), int(c[3:5], 16), int(c[5:7], 16)
        return f"rgba({r},{g},{b},{alpha:.3f})"
    m = re.match(r"rgba?\((\d+),\s*(\d+),\s*(\d+)", c)
    if m:
        return f"rgba({m.group(1)},{m.group(2)},{m.group(3)},{alpha:.3f})"
    return c


def _tf_string(tf: int) -> str:
    """Секунды -> обозначение Pine: 1, 60, 240, D, 2D, W, 30S."""
    if tf % 604800 == 0:
        return "W" if tf == 604800 else f"{tf // 604800}W"
    if tf % 86400 == 0:
        return "D" if tf == 86400 else f"{tf // 86400}D"
    if tf % 60 == 0:
        return str(tf // 60)
    return f"{tf}S"


def _tf_seconds(tf: str) -> int:
    m = re.fullmatch(r"(\d*)([SDWM]?)", tf.strip().upper())
    if not m:
        return 0
    return int(m.group(1) or 1) * {"S": 1, "": 60, "D": 86400, "W": 604800, "M": 2592000}[m.group(2)]


class _Return(Exception):
    pass


class PineScript:
    def __init__(self, source: str, bars: Bars, overrides: dict | None = None, params: dict | None = None, tf: int = 3600) -> None:
        self.program = parse(source)
        self.bars = bars
        self.overrides = overrides or {}  # явно заданные на странице настройки — главнее strategy(...)
        self.settings = Settings.from_dict(self.overrides)
        self.params = params or {}
        self.tf = int(tf or 3600)
        self.broker = Broker(bars, self.settings)
        self.vars: dict[str, Series] = {}
        self.funcs: dict[str, FuncDef] = {}
        self.states: dict[tuple, object] = {}
        self.node_series: dict[tuple, Series] = {}
        self.plots: dict[str, dict] = {}
        self.inputs: dict[str, dict] = {}
        self.is_strategy = False
        self.overlay = False  # как в Pine: без overlay=true линии рисуются под графиком
        self.title = "Strategy"
        self.scopes: list[dict] = []
        self.path: tuple = ()
        self.i = 0
        self._strategy_seen = False

    # ── запуск ──
    def run(self, finish: bool = True) -> None:
        for i in range(len(self.bars)):
            self.i = i
            self.broker.on_bar_open(i)
            self.broker.check_exits(i)
            for stmt in self.program:
                self.exec(stmt)
            self.broker.mark(i)
        if finish:  # в режиме робота позиция не закрывается в конце данных
            self.broker.finish()

    # ── операторы ──
    def exec(self, s: Node) -> object:
        try:
            if isinstance(s, ExprStmt):
                return self.eval(s.expr)
            if isinstance(s, Assign):
                if s.is_var:
                    series = self._lookup_series(s.name)
                    if series is None:
                        series = self._declare(s.name, persistent=True)
                        series.set(self.i, self.eval(s.expr))
                    return series.get(self.i)
                value = self.eval(s.expr)
                self._store(s.name, value)
                return value
            if isinstance(s, Reassign):
                if self._lookup_series(s.name) is None:
                    raise PineError(f"переменная {s.name} не объявлена (первое присваивание делается через =)", s.line)
                current = self._read(s.name, s.line)
                value = self.eval(s.expr)
                if s.op != ":=":
                    value = self._binop(s.op[0], current, value)
                self._store(s.name, value, must_exist=True, line=s.line)
                return value
            if isinstance(s, TupleAssign):
                value = self.eval(s.expr)
                if not isinstance(value, tuple):
                    raise PineError("справа должен быть кортеж (например ta.macd)", s.line)
                for name, v in zip(s.names, value):
                    if name != "_":
                        self._store(name, v)
                return value
            if isinstance(s, If):
                for cond, body in s.branches:
                    if cond is None or _truthy(self.eval(cond)):
                        result = NA
                        for st in body:
                            result = self.exec(st)
                        return result
                return NA
            if isinstance(s, FuncDef):
                self.funcs[s.name] = s
                return NA
        except PineError:
            raise
        except (ZeroDivisionError, OverflowError, ValueError, TypeError) as exc:
            raise PineError(f"{type(exc).__name__}: {exc}", s.line) from exc
        raise PineError(f"неизвестный оператор {type(s).__name__}", s.line)

    # переменные: локальные (внутри функций) — обычные значения, глобальные — ряды
    def _lookup_series(self, name: str) -> Series | None:
        if self.scopes and name in self.scopes[-1]:
            return self.scopes[-1][name]
        return self.vars.get(name)

    def _declare(self, name: str, persistent: bool = False) -> Series:
        series = Series(persistent)
        (self.scopes[-1] if self.scopes else self.vars)[name] = series
        return series

    def _store(self, name: str, value, must_exist: bool = False, line: int | None = None) -> None:
        series = self._lookup_series(name)
        if series is None:
            if must_exist:
                raise PineError(f"переменная {name} не объявлена (используйте = вместо :=)", line)
            series = self._declare(name)
        series.set(self.i, value)

    def _read(self, name: str, line: int):
        series = self._lookup_series(name)
        if series is not None:
            return series.get(self.i)
        return self.builtin(name, line)

    def builtin(self, name: str, line: int, offset: int = 0):
        b, i = self.bars, self.i - offset
        if name in ("open", "high", "low", "close", "volume", "time"):
            return getattr(b, name)[i] if i >= 0 else NA
        if name in ("hl2", "hlc3", "ohlc4"):
            if i < 0:
                return NA
            o, h, l, c = b.open[i], b.high[i], b.low[i], b.close[i]
            return {"hl2": (h + l) / 2, "hlc3": (h + l + c) / 3, "ohlc4": (o + h + l + c) / 4}[name]
        if name == "bar_index":
            return i
        if name == "na":
            return NA
        if name in STRATEGY_CONSTS:
            return STRATEGY_CONSTS[name]
        if name == "strategy.position_size":
            return self.broker.qty
        if name == "strategy.position_avg_price":
            return self.broker.avg_price if self.broker.qty else NA
        if name == "strategy.equity":
            return self.broker.equity_at(b.close[self.i])
        if name == "strategy.opentrades":
            return 1 if self.broker.qty else 0
        if name == "strategy.closedtrades":
            return len(self.broker.trades)
        if name == "strategy.initial_capital":
            return self.settings.initial_capital
        if name.startswith("color."):
            return PINE_COLORS.get(name[6:], "#787B86")
        if name in ("chart.fg_color", "chart.bg_color"):
            return "#9AA4B2" if name == "chart.fg_color" else "#0B0E13"
        if name in ("math.pi",):
            return math.pi
        if name == "barstate.isfirst":
            return self.i == 0
        if name == "barstate.islast":
            return self.i == len(b) - 1
        if name in ("barstate.isconfirmed", "barstate.ishistory", "barstate.isnew"):
            return True  # в бэктесте все бары закрыты
        if name in ("barstate.isrealtime", "barstate.islastconfirmedhistory"):
            return False
        if name in DISPLAY:
            return DISPLAY[name]
        if name.startswith("timeframe."):
            return self._timeframe(name[10:], line)
        if name.startswith(("shape.", "location.", "size.", "plot.style", "hline.style", "format.", "position.", "text.", "xloc.", "yloc.", "extend.", "scale.", "font.", "order.", "alert.", "currency.", "session.", "adjustment.", "barmerge.")):
            return name
        raise PineError(f"неизвестное имя {name}", line)

    def _timeframe(self, attr: str, line: int):
        tf = self.tf
        if attr == "period":
            return _tf_string(tf)
        if attr == "multiplier":
            for unit in (604800, 86400, 60):
                if tf % unit == 0:
                    return tf // unit
            return tf
        if attr == "isintraday":
            return tf < 86400
        if attr == "isdaily":
            return tf % 86400 == 0 and tf % 604800 != 0
        if attr == "isweekly":
            return tf % 604800 == 0
        if attr == "ismonthly":
            return False
        if attr in ("isminutes", "isseconds"):
            return tf < 86400 and (tf % 60 == 0) == (attr == "isminutes")
        raise PineError(f"timeframe.{attr} не поддерживается", line)

    # ── выражения ──
    def eval(self, n: Node):
        if isinstance(n, Const):
            return n.value
        if isinstance(n, Name):
            if n.name.startswith("__switch_"):
                return self._switch(_SWITCHES[n.name])
            return self._read(n.name, n.line)
        if isinstance(n, BinOp):
            if n.op == "and":
                return _truthy(self.eval(n.a)) and _truthy(self.eval(n.b))
            if n.op == "or":
                return _truthy(self.eval(n.a)) or _truthy(self.eval(n.b))
            return self._binop(n.op, self.eval(n.a), self.eval(n.b))
        if isinstance(n, Unary):
            v = self.eval(n.a)
            if n.op == "not":
                return not _truthy(v)
            if is_na(v):
                return NA
            return -v if n.op == "-" else v
        if isinstance(n, Ternary):
            return self.eval(n.a) if _truthy(self.eval(n.cond)) else self.eval(n.b)
        if isinstance(n, TupleLit):
            return tuple(self.eval(x) for x in n.items)
        if isinstance(n, Index):
            return self._index(n)
        if isinstance(n, Call):
            return self.call(n)
        raise PineError(f"неизвестное выражение {type(n).__name__}", n.line)

    def _switch(self, sw: Switch):
        if sw.subject is not None:
            value = self.eval(sw.subject)
            for cond, result in sw.cases:
                if cond is None or self._binop("==", self.eval(cond), value):
                    return self.eval(result)
        else:
            for cond, result in sw.cases:
                if cond is None or _truthy(self.eval(cond)):
                    return self.eval(result)
        return NA

    def _binop(self, op: str, a, b):
        if op in ("==", "!="):
            if is_na(a) or is_na(b):
                return False if op == "==" else not (is_na(a) and is_na(b))
            return (a == b) if op == "==" else (a != b)
        if is_na(a) or is_na(b):
            return False if op in ("<", ">", "<=", ">=") else NA
        if op == "+":
            return a + b
        if op == "-":
            return a - b
        if op == "*":
            return a * b
        if op == "/":
            return NA if b == 0 else a / b
        if op == "%":
            return NA if b == 0 else math.fmod(a, b)
        return {"<": a < b, ">": a > b, "<=": a <= b, ">=": a >= b}[op]

    def _index(self, n: Index):
        offset = self.eval(n.offset)
        if is_na(offset):
            return NA
        offset = int(offset)
        if isinstance(n.expr, Name):
            series = self._lookup_series(n.expr.name)
            if series is not None:
                return series.get(self.i - offset)
            return self.builtin(n.expr.name, n.line, offset)
        key = self.path + (n.id,)
        series = self.node_series.setdefault(key, Series())
        series.set(self.i, self.eval(n.expr))
        return series.get(self.i - offset)

    def _state(self, n: Call, factory):
        key = self.path + (n.id,)
        if key not in self.states:
            self.states[key] = factory()
        return self.states[key]

    def arg(self, n: Call, idx: int, name: str, default=None):
        if name in n.kwargs:
            return self.eval(n.kwargs[name])
        if idx < len(n.args):
            return self.eval(n.args[idx])
        return default

    def call(self, n: Call):  # noqa: C901 — большой диспетчер встроенных функций
        f = n.func
        if f in self.funcs:
            return self._call_user(n)
        name = f[3:] if f.startswith("ta.") else f
        if f.startswith("ta.") or name in TA_CLASSES or name in ("atr", "tr", "macd", "bb", "stoch", "vwap", "change", "mom", "roc", "crossover", "crossunder", "cross", "barssince", "cum"):
            return self._ta(name, n)
        if f in ("strategy",):
            return self._strategy(n)
        if f == "indicator" or f == "study":
            if not self._strategy_seen:
                self._strategy_seen = True
                self.title = str(self.arg(n, 0, "title", "Indicator"))
                self.overlay = _truthy(self.arg(n, 99, "overlay", False))
            return NA
        if f.startswith("input"):
            return self._input(n)
        if f == "plot":
            return self._plot(n)
        if f.startswith("strategy."):
            return self._order(f, n)
        if f == "nz":
            v = self.arg(n, 0, "source")
            return self.arg(n, 1, "replacement", 0) if is_na(v) else v
        if f == "na":
            return is_na(self.arg(n, 0, "x"))
        if f == "math.sum":
            src, length = self.arg(n, 0, "source"), int(self.arg(n, 1, "length"))
            window = self._state(n, lambda: deque(maxlen=length))
            window.append(src)
            if len(window) < length or any(is_na(v) for v in window):
                return NA
            return sum(window)
        if f.startswith("math."):
            return self._math(f[5:], n)
        if f == "timeframe.in_seconds":
            arg = self.arg(n, 0, "timeframe")
            return self.tf if arg is None or is_na(arg) or arg == "" else _tf_seconds(str(arg))
        if f in ("int", "float", "bool", "string"):
            v = self.arg(n, 0, "x")
            return NA if is_na(v) else {"int": int, "float": float, "bool": bool, "string": str}[f](v)
        if f in ("max", "min", "abs", "round"):
            return self._math(f, n)
        if f == "color.new":
            return _color_new(self.arg(n, 0, "color"), self.arg(n, 1, "transp", 0))
        if f == "color.rgb":
            r, g, b_, t = (self.arg(n, i, k, 0) for i, k in enumerate(("red", "green", "blue", "transp")))
            return NA if any(is_na(v) for v in (r, g, b_)) else f"rgba({int(r)},{int(g)},{int(b_)},{1 - (t or 0) / 100:.3f})"
        if f.split(".")[0] in ("plotshape", "plotchar", "plotarrow", "plotcandle", "plotbar", "bgcolor", "barcolor", "fill", "hline", "alert", "alertcondition", "label", "line", "box", "table", "runtime", "log", "str", "timeframe"):
            if f == "str.tostring":
                return str(self.arg(n, 0, "value"))
            return NA
        raise PineError(f"функция {f}() не поддерживается", n.line)

    def _call_user(self, n: Call):
        fd = self.funcs[n.func]
        values = [self.eval(a) for a in n.args]
        scope = {}
        for pname, v in zip(fd.params, values):
            s = Series()
            s.set(self.i, v)
            scope[pname] = s
        self.scopes.append(scope)
        saved_path, self.path = self.path, self.path + (n.id,)
        try:
            result = NA
            for st in fd.body:
                result = self.exec(st)
            return result
        finally:
            self.scopes.pop()
            self.path = saved_path

    def _ta(self, name: str, n: Call):
        b, i = self.bars, self.i
        if name in TA_CLASSES:
            src, length = self.arg(n, 0, "source"), self.arg(n, 1, "length", 14)
            return self._state(n, lambda: TA_CLASSES[name](int(length))).update(src)
        if name == "tr":
            return self._state(n, ta.TR).update(b.high[i], b.low[i], b.close[i])
        if name == "atr":
            length = self.arg(n, 0, "length", 14)
            return self._state(n, lambda: ta.ATR(int(length))).update(b.high[i], b.low[i], b.close[i])
        if name == "macd":
            src = self.arg(n, 0, "source")
            fast, slow, sig = self.arg(n, 1, "fastlen", 12), self.arg(n, 2, "slowlen", 26), self.arg(n, 3, "siglen", 9)
            return self._state(n, lambda: ta.MACD(int(fast), int(slow), int(sig))).update(src)
        if name == "bb":
            src, length, mult = self.arg(n, 0, "series"), self.arg(n, 1, "length", 20), self.arg(n, 2, "mult", 2.0)
            return self._state(n, lambda: ta.BB(int(length), float(mult))).update(src)
        if name == "stoch":
            src, high, low, length = self.arg(n, 0, "source"), self.arg(n, 1, "high"), self.arg(n, 2, "low"), self.arg(n, 3, "length", 14)
            return self._state(n, lambda: ta.Stoch(int(length))).update(src, high, low)
        if name == "vwap":
            src = self.arg(n, 0, "source", (b.high[i] + b.low[i] + b.close[i]) / 3)
            return self._state(n, ta.VWAP).update(src, b.volume[i])
        if name in ("change", "mom"):
            src, length = self.arg(n, 0, "source"), self.arg(n, 1, "length", 1 if name == "change" else 10)
            return self._state(n, lambda: ta.Change(int(length))).update(src)
        if name == "roc":
            src, length = self.arg(n, 0, "source"), int(self.arg(n, 1, "length", 10))
            hist = self._state(n, lambda: Series())
            hist.set(i, src)
            prev = hist.get(i - length)
            return NA if is_na(prev) or prev == 0 or is_na(src) else 100 * (src - prev) / prev
        if name in ("crossover", "crossunder", "cross"):
            a, c = self.arg(n, 0, "source1"), self.arg(n, 1, "source2")
            direction = {"crossover": 1, "crossunder": -1, "cross": 0}[name]
            return self._state(n, lambda: ta.Cross(direction)).update(a, c)
        if name == "barssince":
            cond = _truthy(self.arg(n, 0, "condition"))
            st = self._state(n, lambda: {"last": None})
            if cond:
                st["last"] = i
            return NA if st["last"] is None else i - st["last"]
        if name == "cum":
            st = self._state(n, lambda: {"sum": 0.0})
            v = self.arg(n, 0, "source")
            if not is_na(v):
                st["sum"] += v
            return st["sum"]
        raise PineError(f"ta.{name}() не поддерживается", n.line)

    def _math(self, name: str, n: Call):
        vals = [self.eval(a) for a in n.args]
        if any(is_na(v) for v in vals):
            return NA
        fns = {
            "abs": abs, "max": max, "min": min, "sqrt": math.sqrt, "log": math.log, "log10": math.log10,
            "exp": math.exp, "pow": math.pow, "floor": math.floor, "ceil": math.ceil,
            "sign": lambda x: (x > 0) - (x < 0), "avg": lambda *xs: sum(xs) / len(xs),
            "round": lambda x, p=0: round(x, int(p)) if p else round(x),
        }
        if name not in fns:
            raise PineError(f"math.{name}() не поддерживается", n.line)
        return fns[name](*vals)

    def _strategy(self, n: Call):
        if self._strategy_seen:
            return NA
        self._strategy_seen = True
        self.is_strategy = True
        self.title = str(self.arg(n, 0, "title", "Strategy"))
        self.overlay = _truthy(self.arg(n, 99, "overlay", False))
        s = self.settings
        mapping = {
            "initial_capital": ("initial_capital", float),
            "default_qty_type": ("qty_type", str),
            "default_qty_value": ("qty_value", float),
            "commission_value": ("commission_pct", float),
            "pyramiding": ("pyramiding", int),
            "slippage": ("slippage_pct", float),
        }
        for kw, (attr, conv) in mapping.items():
            if kw in n.kwargs and attr not in self.overrides:
                setattr(s, attr, conv(self.eval(n.kwargs[kw])))
        self.broker.cash = s.initial_capital  # strategy() выполняется до первых сделок
        return NA

    def _input(self, n: Call):
        default = self.arg(n, 0, "defval")
        title = self.arg(n, 1, "title")
        key = str(title) if title else f"input_{n.line}"
        if key not in self.inputs:
            kind = n.func.split(".")[1] if "." in n.func else ("source" if isinstance(n.args[0] if n.args else None, Name) else "auto")
            if kind == "source":
                default_repr = n.args[0].name if n.args and isinstance(n.args[0], Name) else "close"
            else:
                default_repr = default
            self.inputs[key] = {"title": key, "type": kind, "default": default_repr}
            if "options" in n.kwargs:
                options = self.eval(n.kwargs["options"])
                self.inputs[key]["options"] = list(options) if isinstance(options, tuple) else None
            if "group" in n.kwargs:
                group = self.eval(n.kwargs["group"])
                self.inputs[key]["group"] = group.strip("═ ") if isinstance(group, str) else None
        if key in self.params:
            override = self.params[key]
            if self.inputs[key]["type"] == "source":
                return self.builtin(str(override), n.line)
            return type(default)(override) if isinstance(default, (int, float, bool)) and not isinstance(default, bool) else override
        return default

    def _plot(self, n: Call):
        value = self.arg(n, 0, "series")
        display = self.arg(n, 99, "display", 15)
        if isinstance(display, (int, float)) and not is_na(display) and not int(display) & DISPLAY["display.pane"]:
            return value  # только в окне данных / статусной строке — на график не выводим
        title = self.arg(n, 1, "title") or f"plot {len(self.plots) + 1}"
        key = str(title)
        color = self.arg(n, 2, "color")
        if key not in self.plots:
            width = self.arg(n, 3, "linewidth", 1)
            style = self.arg(n, 4, "style", "plot.style_line")
            self.plots[key] = {
                "values": [NA] * len(self.bars),
                "colors": [None] * len(self.bars),
                "color": None,
                "pane": "price" if self.overlay else "lower",
                "width": 1 if is_na(width) else int(width),
                "style": "points" if style in ("plot.style_circles", "plot.style_cross") else "line",
            }
        p = self.plots[key]
        v = NA if isinstance(value, bool) else _num(value)
        if color is not None and is_na(color):
            v = NA  # цвет na — точка не рисуется (так прячут линию на отдельных барах)
        p["values"][self.i] = v
        if isinstance(color, str):
            p["colors"][self.i] = color
            p["color"] = p["color"] or color
        return value

    def _order(self, f: str, n: Call):
        br = self.broker
        if "when" in n.kwargs and not _truthy(self.eval(n.kwargs["when"])):
            return NA
        if f in ("strategy.entry", "strategy.order"):
            oid = self.arg(n, 0, "id")
            direction = self.arg(n, 1, "direction")
            qty = self.arg(n, 2, "qty")
            br.entry(str(oid), LONG if direction in (LONG, "long") else SHORT, None if is_na(qty) else qty)
        elif f == "strategy.close":
            br.close(str(self.arg(n, 0, "id")))
        elif f == "strategy.close_all":
            br.close_all()
        elif f == "strategy.exit":
            br.exit(
                str(self.arg(n, 0, "id")),
                self.arg(n, 1, "from_entry"),
                stop=self.arg(n, 99, "stop"),
                limit=self.arg(n, 99, "limit"),
            )
        elif f in ("strategy.cancel", "strategy.cancel_all"):
            br.cancel_exits()
        elif f.startswith("strategy.risk"):
            pass
        else:
            raise PineError(f"{f}() не поддерживается", n.line)
        return NA


def run_pine(source: str, bars: Bars, overrides: dict | None = None, params: dict | None = None, tf: int = 3600,
             finish: bool = True) -> PineScript:
    script = PineScript(source, bars, overrides, params, tf)
    script.run(finish)
    return script
