"""Таймфреймы: коды проекта ↔ интервалы T-Invest, длительности и куски истории.

Кусок (chunk) — окно истории, которое T-Invest отдаёт одним запросом GetCandles
(для минутных свечей — сутки, для часовых — неделя, для дневных — год). Окна
выровнены от начала эпохи Unix, поэтому у каждого куска фиксированные границы;
по таблице sync_chunks видно, какие куски уже сверены с источником, а каких нет.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from dateutil.relativedelta import relativedelta

EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
DAY = 86400


@dataclass(frozen=True)
class TF:
    code: str  # код в БД и API: 1m, 5m, 1h, 1d...
    seconds: int  # длительность периода (для месяца — условные 30 дней)
    candle_interval: str  # CandleInterval в T-Invest (история)
    subscription_interval: str  # SubscriptionInterval в T-Invest (поток)
    window: int  # максимальное окно одного запроса истории, секунд
    label: str  # подпись на графике

    @property
    def delta(self) -> timedelta:
        return timedelta(seconds=self.seconds)

    def period_end(self, start: datetime) -> datetime:
        """Конец периода свечи, начавшейся в start."""
        if self.code == "1mo":
            return start + relativedelta(months=1)
        return start + timedelta(seconds=self.seconds)

    def chunk_start(self, ts: datetime) -> datetime:
        n = int((ts - EPOCH).total_seconds()) // self.window
        return EPOCH + timedelta(seconds=n * self.window)

    def chunk_end(self, chunk_start: datetime) -> datetime:
        return chunk_start + timedelta(seconds=self.window)

    @property
    def intraday(self) -> bool:
        return self.seconds < DAY


_ALL = [
    TF("1m", 60, "CANDLE_INTERVAL_1_MIN", "SUBSCRIPTION_INTERVAL_ONE_MINUTE", DAY, "1м"),
    TF("2m", 120, "CANDLE_INTERVAL_2_MIN", "SUBSCRIPTION_INTERVAL_2_MIN", DAY, "2м"),
    TF("3m", 180, "CANDLE_INTERVAL_3_MIN", "SUBSCRIPTION_INTERVAL_3_MIN", DAY, "3м"),
    TF("5m", 300, "CANDLE_INTERVAL_5_MIN", "SUBSCRIPTION_INTERVAL_FIVE_MINUTES", DAY, "5м"),
    TF("10m", 600, "CANDLE_INTERVAL_10_MIN", "SUBSCRIPTION_INTERVAL_10_MIN", DAY, "10м"),
    TF("15m", 900, "CANDLE_INTERVAL_15_MIN", "SUBSCRIPTION_INTERVAL_FIFTEEN_MINUTES", DAY, "15м"),
    TF("30m", 1800, "CANDLE_INTERVAL_30_MIN", "SUBSCRIPTION_INTERVAL_30_MIN", DAY, "30м"),
    TF("1h", 3600, "CANDLE_INTERVAL_HOUR", "SUBSCRIPTION_INTERVAL_ONE_HOUR", 7 * DAY, "1ч"),
    TF("2h", 7200, "CANDLE_INTERVAL_2_HOUR", "SUBSCRIPTION_INTERVAL_2_HOUR", 7 * DAY, "2ч"),
    TF("4h", 14400, "CANDLE_INTERVAL_4_HOUR", "SUBSCRIPTION_INTERVAL_4_HOUR", 7 * DAY, "4ч"),
    TF("1d", DAY, "CANDLE_INTERVAL_DAY", "SUBSCRIPTION_INTERVAL_ONE_DAY", 365 * DAY, "1д"),
    TF("1w", 7 * DAY, "CANDLE_INTERVAL_WEEK", "SUBSCRIPTION_INTERVAL_WEEK", 365 * DAY, "1н"),
    TF("1mo", 30 * DAY, "CANDLE_INTERVAL_MONTH", "SUBSCRIPTION_INTERVAL_MONTH", 3 * 365 * DAY, "1мес"),
]
ALL: dict[str, TF] = {tf.code: tf for tf in _ALL}
BY_SECONDS: dict[int, TF] = {tf.seconds: tf for tf in _ALL if tf.code != "1mo"}


def get(code: str) -> TF:
    try:
        return ALL[code]
    except KeyError:
        raise ValueError(f"неизвестный таймфрейм {code!r}; доступны: {', '.join(ALL)}") from None


def configured(codes: list[str]) -> list[TF]:
    """Таймфреймы из настроек, от мелкого к крупному, без повторов."""
    return sorted({get(c) for c in codes}, key=lambda t: t.seconds)


def chart_timeframes(codes: list[str]) -> list[TF]:
    """Таймфреймы графика: собранные + те, что из них складываются (4ч из 1ч, 1н из 1д...)."""
    base = configured(codes)
    out = []
    for tf in _ALL:
        if tf.code == "1mo":
            continue
        if any(b.seconds <= tf.seconds and tf.seconds % b.seconds == 0 for b in base if b.code != "1mo"):
            out.append(tf)
    return out


def pick_base(seconds: int, codes: list[str]) -> TF | None:
    """Самый крупный собранный таймфрейм, из которого складывается таймфрейм графика."""
    best = None
    for b in configured(codes):
        if b.code != "1mo" and b.seconds <= seconds and seconds % b.seconds == 0:
            best = b
    return best


def iter_chunks(tf: TF, start: datetime, end: datetime):
    """Куски [chunk_start, chunk_end), пересекающие [start, end)."""
    cur = tf.chunk_start(start)
    while cur < end:
        nxt = tf.chunk_end(cur)
        yield cur, nxt
        cur = nxt
