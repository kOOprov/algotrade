"""Настройки, которые меняются в интерфейсе (окно «Настройки») без правки кода и без перезапуска.

Значения по умолчанию — в config.py. Изменённые в интерфейсе значения хранятся в таблице
settings и после сохранения рассылаются всем запущенным процессам (NOTIFY settings):
каждый процесс записывает их в атрибуты модуля config, а сервисы перечитывают config
на ходу — интервалы, лимиты и число воркеров начинают действовать в течение нескольких
секунд, изменение таймфреймов сразу меняет подписки потока и догрузку.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Awaitable, Callable

import asyncpg

from . import config, timeframes

log = logging.getLogger(__name__)

UNITS = {"s": ("seconds", 1), "min": ("minutes", 60), "h": ("hours", 3600), "d": ("days", 86400)}


@dataclass(frozen=True)
class Spec:
    key: str            # имя атрибута в config.py
    group: str
    label: str
    help: str
    kind: str           # duration | int | float | timeframes
    unit: str = ""      # для duration: s, min, h, d; для чисел — подпись
    min: float | None = None
    max: float | None = None


SPECS: list[Spec] = [
    Spec("TIMEFRAMES", "Что собираем", "Таймфреймы в БД",
         "Свечи каких таймфреймов собираются (поток и история). Новый таймфрейм сразу начинает догружаться; "
         "у убранного свечи в БД остаются, но перестают пополняться. Первый (наименьший) — основа графика.",
         "timeframes"),
    Spec("HISTORY_YEARS", "Что собираем", "Глубина истории", "Если у инструмента история короче — грузится сколько есть.",
         "int", "лет", 1, 30),

    Spec("GAP_SCAN_EVERY", "Проверка и догрузка", "Поиск пропусков истории — раз в",
         "Как часто искать в БД куски истории, которых нет или которые не сверены с T-Invest.", "duration", "min", 1, 1440),
    Spec("GAP_SCAN_MAX_JOBS", "Проверка и догрузка", "Пропусков за один поиск, не больше",
         "Сколько кусков истории ставить в очередь за один проход поиска.", "int", "кусков", 100, 200_000),
    Spec("RECENT_CHECK_EVERY", "Проверка и догрузка", "Сверка последних свечей — раз в",
         "Ловит свечи, которые поток не прислал или прислал неточно.", "duration", "min", 1, 1440),
    Spec("RECENT_CHECK_WINDOW", "Проверка и догрузка", "Сверять последние", "За какой период сверять последние свечи.",
         "duration", "h", 1, 24 * 30),
    Spec("DEEP_RECHECK_EVERY", "Проверка и догрузка", "Перепроверка старой истории — раз в",
         "Как часто заново сверять с T-Invest куски, проверенные давно.", "duration", "h", 1, 24 * 30),
    Spec("DEEP_RECHECK_MAX_AGE", "Проверка и догрузка", "Перепроверять куски, сверенные раньше чем",
         "Кусок истории перепроверяется, если последний раз сверялся раньше этого срока.", "duration", "d", 1, 3650),
    Spec("DEEP_RECHECK_BATCH", "Проверка и догрузка", "Кусков за одну перепроверку", "0 — не перепроверять старую историю.",
         "int", "кусков", 0, 200_000),
    Spec("BACKFILL_WORKERS", "Проверка и догрузка", "Параллельных запросов истории",
         "Сколько запросов истории идёт одновременно.", "int", "", 1, 64),
    Spec("CANDLES_REQUESTS_PER_MINUTE", "Проверка и догрузка", "Лимит запросов истории в минуту",
         "Общий для всех воркеров. Лимит T-Invest зависит от тарифа; при частых RESOURCE_EXHAUSTED в журнале — уменьшить.",
         "int", "в мин", 1, 10_000),

    Spec("CLOSE_GRACE", "Поток реального времени", "Ждать после конца периода",
         "Свеча считается закрытой, когда пришла свеча следующего периода или период кончился и прошло это время.",
         "duration", "s", 0, 300),
    Spec("LIVE_FLUSH_SECONDS", "Поток реального времени", "Обновлять текущую свечу раз в",
         "Как часто незакрытая свеча пишется в candles_live и отправляется на график.", "float", "с", 0.1, 10),
    Spec("STREAM_IDLE_TIMEOUT", "Поток реального времени", "Переподключаться, если поток молчит",
         "Нет ни данных, ни ping дольше этого — поток переподключается, пропуск догружается из истории.",
         "duration", "min", 1, 60),

    Spec("ROBOT_LOOKBACK_BARS", "Робот и бэктест", "Баров истории для стратегии робота",
         "Сколько последних закрытых баров получает стратегия на каждом новом баре.", "int", "баров", 50, 50_000),
    Spec("BACKTEST_TIMEOUT", "Робот и бэктест", "Предел времени расчёта стратегии", "", "int", "с", 10, 3600),
]
BY_KEY = {s.key: s for s in SPECS}
# Значения из config.py — то, к чему возвращает кнопка «По умолчанию».
DEFAULTS: dict[str, Any] = {s.key: getattr(config, s.key) for s in SPECS}


# ── преобразования: config ↔ JSON в БД и в интерфейсе ───────────────────────
def to_plain(spec: Spec, value: Any) -> Any:
    """Значение config → число в единицах настройки (или список таймфреймов)."""
    if spec.kind == "duration":
        n = value.total_seconds() / UNITS[spec.unit][1]
        return int(n) if n == int(n) else round(n, 3)
    if spec.kind == "timeframes":
        return list(value)
    return value


def parse(spec: Spec, raw: Any) -> Any:
    """Число/список из интерфейса или БД → значение для config. Ошибка — ValueError с понятным текстом."""
    if spec.kind == "timeframes":
        if isinstance(raw, str):
            raw = [x.strip() for x in raw.replace(";", ",").split(",")]
        codes = [str(x).strip() for x in (raw or []) if str(x).strip()]
        unknown = [c for c in codes if c not in timeframes.ALL]
        if unknown:
            raise ValueError(f"{spec.label}: нет таймфреймов {', '.join(unknown)}; доступны {', '.join(timeframes.ALL)}")
        if not codes:
            raise ValueError(f"{spec.label}: нужен хотя бы один таймфрейм")
        return [tf.code for tf in timeframes.configured(codes)]
    try:
        num = float(str(raw).replace(",", "."))
    except (TypeError, ValueError):
        raise ValueError(f"{spec.label}: нужно число") from None
    if num != num or (spec.min is not None and num < spec.min) or (spec.max is not None and num > spec.max):
        raise ValueError(f"{spec.label}: допустимо от {spec.min:g} до {spec.max:g}")
    if spec.kind == "int":
        if num != int(num):
            raise ValueError(f"{spec.label}: нужно целое число")
        return int(num)
    if spec.kind == "float":
        return num
    return timedelta(**{UNITS[spec.unit][0]: num})


# ── применение ──────────────────────────────────────────────────────────────
_listeners: list[Callable[[set[str]], Awaitable[None] | None]] = []
_lock = asyncio.Lock()
overridden: set[str] = set()


def subscribe(fn: Callable[[set[str]], Awaitable[None] | None]) -> None:
    """fn(changed_keys) вызывается после того, как изменённые настройки записаны в config."""
    _listeners.append(fn)


def unsubscribe(fn) -> None:
    if fn in _listeners:
        _listeners.remove(fn)


def apply(stored: dict[str, Any]) -> set[str]:
    """Записать в config значения из БД (остальные — по умолчанию). Возвращает изменившиеся ключи."""
    changed = set()
    overridden.clear()
    for spec in SPECS:
        value = DEFAULTS[spec.key]
        if spec.key in stored:
            try:
                value = parse(spec, stored[spec.key])
                overridden.add(spec.key)
            except ValueError as exc:
                log.warning("настройка %s из БД не применена: %s", spec.key, exc)
        if getattr(config, spec.key) != value:
            setattr(config, spec.key, value)
            changed.add(spec.key)
    return changed


async def reload(store) -> set[str]:
    """Перечитать настройки из БД и сообщить подписчикам, что изменилось."""
    async with _lock:
        try:
            stored = await store.settings()
        except asyncpg.UndefinedTableError:
            return set()  # схема ещё не создана (initdb)
        changed = apply(stored)
        if changed:
            log.info("настройки изменены: %s", ", ".join(f"{k}={to_plain(BY_KEY[k], getattr(config, k))}" for k in sorted(changed)))
            for fn in list(_listeners):
                try:
                    res = fn(changed)
                    if inspect.isawaitable(res):
                        await res
                except Exception as exc:  # noqa: BLE001
                    log.exception("применение настроек: %s", exc)
        return changed


def describe() -> dict:
    """Всё для окна «Настройки»: группы, текущие значения и значения по умолчанию."""
    items = []
    for spec in SPECS:
        items.append({
            "key": spec.key, "group": spec.group, "label": spec.label, "help": spec.help, "kind": spec.kind,
            "unit": {"s": "с", "min": "мин", "h": "ч", "d": "дн"}.get(spec.unit, spec.unit) if spec.kind == "duration" else spec.unit,
            "min": spec.min, "max": spec.max,
            "value": to_plain(spec, getattr(config, spec.key)), "default": to_plain(spec, DEFAULTS[spec.key]),
            "changed": spec.key in overridden,
        })
    return {"items": items, "timeframes": list(timeframes.ALL)}


async def save(store, values: dict[str, Any]) -> dict:
    """Проверить и сохранить значения из интерфейса. Значение, равное умолчанию, удаляется из БД."""
    unknown = set(values) - set(BY_KEY)
    if unknown:
        raise ValueError(f"неизвестные настройки: {', '.join(sorted(unknown))}")
    parsed = {k: parse(BY_KEY[k], v) for k, v in values.items()}
    if "TIMEFRAMES" in parsed:
        busy = sorted({(r["id"], r["tf"]) for r in await store.robots() if r["enabled"] and r["tf"] not in parsed["TIMEFRAMES"]})
        if busy:
            tfs = ", ".join(sorted({tf for _, tf in busy}))
            ids = ", ".join(f"#{i}" for i, _ in busy)
            raise ValueError(f"таймфрейм {tfs} нужен включённым роботам {ids} — сначала выключите их")
    write = {k: to_plain(BY_KEY[k], v) for k, v in parsed.items() if v != DEFAULTS[k]}
    reset = [k for k, v in parsed.items() if v == DEFAULTS[k]]
    await store.save_settings(write, reset)
    await reload(store)
    return describe()
