"""Клиент API данных algotrade для обучения моделей — на сервере и на любом другом устройстве.

Один файл, зависимости: pandas и pyarrow (pip install pandas pyarrow).
Скопируйте его рядом с ноутбуком/скриптом модели.

    from algodata import AlgoData

    db = AlgoData("http://100.64.0.5:8800", token="...")        # адрес сервера (Tailscale, VPN, туннель)
    db.instruments()                                             # что есть в БД: тикер, биржа, брокер, лот
    df = db.candles(["SBER_TQBR", "GAZP"], tf="1m", start="2023-01-01", end="2024-01-01")
    db.download(["SBER"], tf="1h", path="sber_1h.parquet")      # сразу в файл, без загрузки в память
    db.coverage()                                                # сколько истории уже сверено

Адрес и токен можно не передавать, а задать в окружении: ALGODATA_URL, ALGODATA_TOKEN.
В выгрузке только закрытые свечи; live=True добавит текущую незакрытую (closed=False).
Время ts — начало свечи в UTC; volume — в лотах, volume_shares — в бумагах.
"""

from __future__ import annotations

import io
import json
import os
import shutil
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime
from pathlib import Path
from typing import Iterable

import pandas as pd

__all__ = ["AlgoData", "AlgoDataError"]


class AlgoDataError(RuntimeError):
    pass


def _iso(value) -> str | None:
    if value is None:
        return None
    if isinstance(value, (datetime, date, pd.Timestamp)):
        return pd.Timestamp(value).isoformat()
    return str(value)


class AlgoData:
    def __init__(self, url: str | None = None, token: str | None = None, timeout: float = 600) -> None:
        self.url = (url or os.environ.get("ALGODATA_URL") or "http://127.0.0.1:8800").rstrip("/")
        self.token = token or os.environ.get("ALGODATA_TOKEN")
        if not self.token:
            raise AlgoDataError("нужен токен API: AlgoData(url, token=...) или переменная ALGODATA_TOKEN")
        self.timeout = timeout

    # ── низкий уровень ──
    def _open(self, path: str, params: dict | None = None):
        query = urllib.parse.urlencode({k: v for k, v in (params or {}).items() if v not in (None, "")})
        req = urllib.request.Request(f"{self.url}/api/v1/{path}" + (f"?{query}" if query else ""),
                                     headers={"Authorization": f"Bearer {self.token}"})
        try:
            return urllib.request.urlopen(req, timeout=self.timeout)
        except urllib.error.HTTPError as exc:
            try:
                msg = json.loads(exc.read().decode("utf-8")).get("error")
            except Exception:  # noqa: BLE001
                msg = exc.reason
            raise AlgoDataError(f"HTTP {exc.code}: {msg}") from None
        except urllib.error.URLError as exc:
            raise AlgoDataError(f"сервер {self.url} недоступен: {exc.reason}") from None

    def _json(self, path: str, params: dict | None = None) -> dict:
        with self._open(path, params) as resp:
            return json.loads(resp.read().decode("utf-8"))

    @staticmethod
    def _symbols(symbols: str | Iterable[str]) -> str:
        return symbols if isinstance(symbols, str) else ",".join(symbols)

    # ── данные ──
    def health(self) -> dict:
        return self._json("health")

    def timeframes(self) -> list[str]:
        return self._json("timeframes")["collected"]

    def instruments(self, watchlist_only: bool = True) -> pd.DataFrame:
        return pd.DataFrame(self._json("instruments", {"watchlist": "1" if watchlist_only else None})["items"])

    def coverage(self) -> pd.DataFrame:
        return pd.DataFrame(self._json("coverage")["items"])

    def candles(self, symbols: str | Iterable[str], tf: str = "1m", start=None, end=None, live: bool = False,
                index: bool = False) -> pd.DataFrame:
        """Свечи OHLCV. symbols: "SBER", "SBER_TQBR", instrument_uid или список. start/end — дата/время, UTC.

        index=True — индекс (ticker, ts) вместо колонок.
        """
        params = {"symbols": self._symbols(symbols), "tf": tf, "start": _iso(start), "end": _iso(end),
                  "live": "1" if live else None, "format": "parquet"}
        with self._open("candles", params) as resp:
            df = pd.read_parquet(io.BytesIO(resp.read()))
        if index and not df.empty:
            df = df.set_index(["ticker", "ts"]).sort_index()
        return df

    def download(self, symbols: str | Iterable[str], tf: str = "1m", path: str | Path = "candles.parquet",
                 start=None, end=None) -> Path:
        """То же, что candles(), но сразу в файл Parquet (для больших выгрузок)."""
        params = {"symbols": self._symbols(symbols), "tf": tf, "start": _iso(start), "end": _iso(end), "format": "parquet"}
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        with self._open("candles", params) as resp, open(path, "wb") as f:
            shutil.copyfileobj(resp, f, length=1024 * 1024)
        return path


if __name__ == "__main__":  # быстрая проверка: python algodata.py http://сервер:8800 ТОКЕН
    import sys

    db = AlgoData(*sys.argv[1:3])
    print(db.health())
    print(db.instruments().head())
