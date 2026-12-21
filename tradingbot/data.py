"""Daily bar download and validation.

Rules (see CLAUDE.md, "Data rules"):

* Only completed daily bars. If the run happens during a NYSE session, that session's bar is dropped.
* Download with retries and linear backoff.
* If any ticker is missing, incomplete, or stale after retries, the run fails with ``DataError``.
  The pipeline never trades on partial data.
"""

from __future__ import annotations

import logging
import time
from functools import lru_cache
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any

import pandas as pd
import numpy as np
import pandas_market_calendars as mcal

from tradingbot.config import DataConfig

logger = logging.getLogger(__name__)

NYSE_TZ = "America/New_York"

# (tickers, start, end_exclusive) -> close prices, rows are dates, columns are tickers.
Downloader = Callable[[list[str], date, date], pd.DataFrame]


class DataError(RuntimeError):
    """Raised when market data is missing, incomplete, stale, or cannot be downloaded."""


@dataclass(frozen=True)
class MarketData:
    """What a strategy sees: the as-of date and completed daily closes. No NaNs."""

    as_of: date
    prices: pd.DataFrame  # index: dates (tz-naive), columns: tickers

    def summary(self) -> dict[str, Any]:
        """JSON-safe snapshot for the run log."""
        return {
            "as_of": self.as_of.isoformat(),
            "tickers": list(self.prices.columns),
            "n_bars": int(len(self.prices)),
            "first_bar": self.prices.index[0].date().isoformat(),
            "last_bar": self.prices.index[-1].date().isoformat(),
            "last_close": {t: float(p) for t, p in self.prices.iloc[-1].items()},
        }


@lru_cache(maxsize=1)
def _nyse() -> Any:
    return mcal.get_calendar("NYSE")


def drop_incomplete_bars(prices: pd.DataFrame, now: datetime) -> pd.DataFrame:
    """Drop today's bar if ``now`` falls inside a NYSE session. Pure; ``now`` must be tz-aware."""
    ts = pd.Timestamp(now)
    if ts.tzinfo is None:
        raise ValueError("now must be timezone-aware.")
    today = ts.tz_convert(NYSE_TZ).date()
    schedule = _nyse().schedule(start_date=today, end_date=today)
    if schedule.empty:  # weekend or holiday: no session in progress
        return prices
    row = schedule.iloc[0]
    if row["market_open"] <= ts < row["market_close"]:
        logger.info("Market is open; dropping the in-progress bar for %s.", today)
        return prices.loc[prices.index != pd.Timestamp(today)]
    return prices


def validate_prices(
    prices: pd.DataFrame,
    universe: list[str],
    today: date,
    max_staleness_days: int,
) -> pd.DataFrame:
    """Return clean prices (columns in universe order) or raise ``DataError``. Pure."""
    missing = [t for t in universe if t not in prices.columns]
    if missing:
        raise DataError(f"No data returned for tickers: {missing}.")
    prices = prices[universe].dropna(how="all")
    if prices.empty:
        raise DataError("Download returned no completed bars.")

    empty = [t for t in universe if prices[t].isna().all()]
    if empty:
        raise DataError(f"No usable prices for tickers: {empty}.")

    # Stale: a ticker whose last valid bar is old, judged per ticker so one dead feed is named.
    for ticker in universe:
        last = prices[ticker].last_valid_index()
        age = (today - last.date()).days
        if age > max_staleness_days:
            raise DataError(
                f"{ticker} is stale: last bar {last.date()} is {age} days old "
                f"(limit {max_staleness_days})."
            )

    # Incomplete: any remaining NaN means a ticker is missing bars the others have.
    nan_counts = prices.isna().sum()
    incomplete = {t: int(n) for t, n in nan_counts.items() if n > 0}
    if incomplete:
        raise DataError(f"Incomplete data, missing bars per ticker: {incomplete}.")

    if not np.isfinite(prices.to_numpy()).all():
        raise DataError('Non-finite prices.')
    if (prices <= 0).any().any():
        bad = [t for t in universe if (prices[t] <= 0).any()]
        raise DataError(f"Non-positive prices for tickers: {bad}.")

    # Gaps: every NYSE session between the first and last bar must be present.
    sessions = _nyse().valid_days(prices.index[0], prices.index[-1])
    expected = pd.DatetimeIndex(sessions).tz_localize(None).normalize()
    absent = expected.difference(prices.index)
    if len(absent) > 0:
        shown = [d.date().isoformat() for d in absent[:5]]
        raise DataError(f"Gap in data: {len(absent)} NYSE sessions missing, e.g. {shown}.")

    return prices


def _download_yfinance(tickers: list[str], start: date, end: date) -> pd.DataFrame:
    import yfinance as yf

    raw = yf.download(
        tickers,
        start=start.isoformat(),
        end=end.isoformat(),
        auto_adjust=True,
        progress=False,
        threads=False,
    )
    if raw is None or raw.empty:
        raise DataError("yfinance returned no data.")
    close = raw["Close"]
    if isinstance(close, pd.Series):  # single ticker
        close = close.to_frame(tickers[0])
    return close


def _normalize_index(prices: pd.DataFrame) -> pd.DataFrame:
    idx = pd.DatetimeIndex(prices.index)
    if idx.tz is not None:
        idx = idx.tz_localize(None)
    out = prices.copy()
    out.index = idx.normalize()
    return out.sort_index()


def fetch_market_data(
    universe: list[str],
    data_cfg: DataConfig,
    *,
    now: datetime | None = None,
    downloader: Downloader | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> MarketData:
    """Download, clean, and validate daily closes. Raises ``DataError`` after all retries fail."""
    now = now or datetime.now(timezone.utc)
    downloader = downloader or _download_yfinance
    today = pd.Timestamp(now).tz_convert(NYSE_TZ).date()
    start = today - timedelta(days=data_cfg.history_calendar_days)
    end = today + timedelta(days=1)  # exclusive upper bound

    last_error: Exception | None = None
    for attempt in range(1, data_cfg.max_retries + 1):
        try:
            raw = _normalize_index(downloader(list(universe), start, end))
            completed = drop_incomplete_bars(raw, now)
            prices = validate_prices(completed, list(universe), today, data_cfg.max_staleness_days)
            as_of = prices.index[-1].date()
            logger.info("Data OK on attempt %d: %d bars, as of %s.", attempt, len(prices), as_of)
            return MarketData(as_of=as_of, prices=prices)
        except Exception as exc:  # network errors, yfinance quirks, DataError
            last_error = exc
            logger.warning("Data attempt %d/%d failed: %s", attempt, data_cfg.max_retries, exc)
            if attempt < data_cfg.max_retries:
                sleep(data_cfg.retry_backoff_seconds * attempt)

    raise DataError(
        f"Data download failed after {data_cfg.max_retries} attempts: {last_error}"
    ) from last_error
