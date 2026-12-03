"""Настройки проекта: значения по умолчанию.

Таймфреймы, глубина истории, интервалы проверок, лимиты догрузки, параметры потока и
робота меняются в интерфейсе (окно «Настройки», список — algotrade/settings.py): изменённые
значения хранятся в таблице settings и при запуске и сохранении записываются поверх этих.

Секреты (токены, пароль БД) сюда не пишутся — они в файле .env
(образец — .env.example). Переменные окружения важнее .env.
"""

from __future__ import annotations

import os
from datetime import timedelta
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent.parent

# ── Что собираем ────────────────────────────────────────────────────────────
# Таймфреймы свечей, которые выгружаются в БД (и в реальном времени, и история).
# Доступны: 1m 2m 3m 5m 10m 15m 30m 1h 2h 4h 1d 1w 1mo  (см. algotrade/timeframes.py)
TIMEFRAMES: list[str] = ["1m", "5m", "15m", "1h", "1d"]

# Глубина истории. Если у инструмента история короче (поле first_1min_candle_date /
# first_1day_candle_date в T-Invest), грузится столько, сколько есть у источника.
HISTORY_YEARS = 10

# Стартовый watch-лист: заливается командой `python -m algotrade initdb`, дальше
# список меняется в интерфейсе или командой `python -m algotrade watch add/remove`.
# Формат: TICKER_CLASSCODE (TQBR — акции Мосбиржи в режиме Т+).
INITIAL_WATCHLIST: list[str] = [
    "SBER_TQBR", "GAZP_TQBR", "LKOH_TQBR", "ROSN_TQBR", "NVTK_TQBR",
    "GMKN_TQBR", "YDEX_TQBR", "T_TQBR", "TATN_TQBR", "SNGSP_TQBR",
    "PLZL_TQBR", "CHMF_TQBR", "NLMK_TQBR", "MAGN_TQBR", "ALRS_TQBR",
    "MTSS_TQBR", "MOEX_TQBR", "VTBR_TQBR", "AFLT_TQBR", "IRAO_TQBR",
    "PHOR_TQBR", "RUAL_TQBR", "OZON_TQBR", "X5_TQBR", "MGNT_TQBR",
]

# Официальный SDK T-Invest отправляет сведения о сетевых ошибках (UNAVAILABLE, без токена)
# в сервис ошибок Т-Банка (Sentry). False — не отправлять.
TINVEST_SDK_ERROR_REPORTS = True

# Источник свечей в T-Invest: None — по умолчанию API (биржевые свечи);
# "CANDLE_SOURCE_INCLUDE_WEEKEND" — вместе со свечами дилерских торгов выходного дня.
CANDLE_SOURCE: str | None = None

# ── Проверка наличия данных и догрузка ──────────────────────────────────────
# Как часто искать в БД отсутствующие куски истории (за все HISTORY_YEARS лет).
GAP_SCAN_EVERY = timedelta(minutes=5)
# Как часто сверять с T-Invest последние свечи и окно, за которое их сверять.
RECENT_CHECK_EVERY = timedelta(minutes=15)
RECENT_CHECK_WINDOW = timedelta(days=1)
# Регулярная перепроверка старой истории: раз в DEEP_RECHECK_EVERY берём до
# DEEP_RECHECK_BATCH кусков, которые последний раз сверялись раньше, чем
# DEEP_RECHECK_MAX_AGE назад, и заново сверяем их с источником.
DEEP_RECHECK_EVERY = timedelta(hours=6)
DEEP_RECHECK_MAX_AGE = timedelta(days=30)
DEEP_RECHECK_BATCH = 3000

# Параллельная догрузка: сколько запросов истории идёт одновременно и общий лимит
# запросов GetCandles в минуту (лимит T-Invest зависит от тарифа; с запасом).
BACKFILL_WORKERS = 8
CANDLES_REQUESTS_PER_MINUTE = 300
# Сколько отсутствующих кусков ставить в очередь за один проход поиска пропусков.
GAP_SCAN_MAX_JOBS = 5000

# ── Поток реального времени ─────────────────────────────────────────────────
# Свеча записывается в таблицу candles после закрытия: когда пришла свеча
# следующего периода или когда период закончился и прошло CLOSE_GRACE.
CLOSE_GRACE = timedelta(seconds=5)
# Как часто сбрасывать текущие (незакрытые) свечи в candles_live и рассылать графику.
LIVE_FLUSH_SECONDS = 0.5
# Лимит подписок в одном стриме T-Invest; если подписок больше — открывается ещё стрим.
STREAM_MAX_SUBSCRIPTIONS = 300
# Если от стрима нет ни данных, ни ping дольше этого — переподключаемся.
STREAM_IDLE_TIMEOUT = timedelta(minutes=3)

# ── Веб-интерфейс и API для моделей ─────────────────────────────────────────
WEB_HOST = os.environ.get("WEB_HOST", "127.0.0.1")  # интерфейс — только с этого компьютера
WEB_PORT = int(os.environ.get("WEB_PORT", "8765"))
API_HOST = os.environ.get("API_HOST", "0.0.0.0")    # API данных — доступно с других устройств
API_PORT = int(os.environ.get("API_PORT", "8800"))
# Предел строк в одном ответе API в формате JSON (Parquet отдаётся без предела).
API_JSON_MAX_ROWS = 200_000
# Куда команда `export` по умолчанию складывает Parquet.
EXPORT_DIR = PROJECT_DIR / "data" / "parquet"

# ── Торговый робот ──────────────────────────────────────────────────────────
# Сколько последних закрытых баров отдавать стратегии на каждом новом баре.
ROBOT_LOOKBACK_BARS = 1000
# Стратегии (Pine Script и Python) — файлы в этой папке, общие для бэктеста и робота.
STRATEGIES_DIR = PROJECT_DIR / "strategies"
BACKTEST_TIMEOUT = 120  # секунд на один расчёт стратегии


# ── Секреты и подключения (.env) ────────────────────────────────────────────
def load_dotenv(path: Path = PROJECT_DIR / ".env") -> None:
    """KEY=VALUE из .env в окружение; уже заданные переменные не перезаписываются."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


load_dotenv()


def env(name: str, default: str | None = None) -> str | None:
    value = os.environ.get(name)
    return value if value not in (None, "") else default


PG_DSN = env("PG_DSN", "postgresql://algotrade:algotrade@127.0.0.1:5432/algotrade")
TINVEST_TOKEN = env("TINVEST_TOKEN")
TINVEST_ACCOUNT_ID = env("TINVEST_ACCOUNT_ID")          # счёт для робота (боевой или песочница)
TINVEST_SANDBOX_TOKEN = env("TINVEST_SANDBOX_TOKEN")    # если не задан — используется TINVEST_TOKEN
# Боевые заявки робот ставит, только если явно разрешено.
ALLOW_REAL_TRADING = env("ALLOW_REAL_TRADING", "0") == "1"
# Токены доступа к API данных (через запятую). Без токена API отвечает 401.
API_TOKENS = [t.strip() for t in (env("API_TOKENS", "") or "").split(",") if t.strip()]
# tinvest — настоящий T-Invest; fake — синтетические котировки (проверить всё без токена).
DATA_SOURCE = env("DATA_SOURCE", "tinvest")
APP_NAME = "algotrade"
