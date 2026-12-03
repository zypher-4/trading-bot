"""Data layer. All synthetic: no network."""

from __future__ import annotations

import os
import time
from datetime import date, datetime, timezone

import numpy as np
import pandas as pd
import pytest

from tradingbot.config import DataConfig
from tradingbot.data import (
    DataError,
    MarketData,
    drop_incomplete_bars,
    fetch_market_data,
    _nyse,
    validate_prices,
)

UNIVERSE = ["SPY", "QQQ"]
# Wed 2025-03-12, 11:00 New York (EDT): inside the session (13:30-20:00 UTC).
DURING_SESSION = datetime(2025, 3, 12, 15, 0, tzinfo=timezone.utc)
AFTER_CLOSE = datetime(2025, 3, 12, 21, 0, tzinfo=timezone.utc)


def make_prices(start: str, end: str, tickers=UNIVERSE) -> pd.DataFrame:
    sessions = _nyse().valid_days(start, end)
    idx = pd.DatetimeIndex(sessions).tz_localize(None).normalize()
    rng = np.random.default_rng(0)
    data = 100 + rng.normal(0, 1, (len(idx), len(tickers))).cumsum(axis=0)
    return pd.DataFrame(np.abs(data) + 10, index=idx, columns=tickers)


@pytest.fixture
def prices() -> pd.DataFrame:
    return make_prices("2025-01-02", "2025-03-12")


def cfg(**kw) -> DataConfig:
    return DataConfig(retry_backoff_seconds=0.5, **kw)


# ---- drop_incomplete_bars ----

def test_drops_todays_bar_during_session(prices):
    out = drop_incomplete_bars(prices, DURING_SESSION)
    assert out.index[-1] == pd.Timestamp("2025-03-11")


def test_keeps_todays_bar_after_close(prices):
    out = drop_incomplete_bars(prices, AFTER_CLOSE)
    assert out.index[-1] == pd.Timestamp("2025-03-12")


def test_early_close_day_bar_kept_after_1pm(prices):
    p = make_prices("2025-11-20", "2025-11-28")
    # 2025-11-28 closes 13:00 ET = 18:00 UTC. 19:00 UTC is after close.
    out = drop_incomplete_bars(p, datetime(2025, 11, 28, 19, 0, tzinfo=timezone.utc))
    assert out.index[-1] == pd.Timestamp("2025-11-28")
    # 17:00 UTC is still in session.
    out = drop_incomplete_bars(p, datetime(2025, 11, 28, 17, 0, tzinfo=timezone.utc))
    assert out.index[-1] == pd.Timestamp("2025-11-26")


def test_holiday_drops_nothing():
    p = make_prices("2025-06-25", "2025-07-03")
    out = drop_incomplete_bars(p, datetime(2025, 7, 4, 15, 0, tzinfo=timezone.utc))
    assert len(out) == len(p)


def test_naive_now_rejected(prices):
    with pytest.raises(ValueError):
        drop_incomplete_bars(prices, datetime(2025, 3, 12, 15, 0))


# ---- validate_prices ----

def test_valid_prices_pass_and_follow_universe_order(prices):
    out = validate_prices(prices[["QQQ", "SPY"]], UNIVERSE, date(2025, 3, 13), 5)
    assert list(out.columns) == UNIVERSE


def test_missing_ticker(prices):
    with pytest.raises(DataError, match="QQQ"):
        validate_prices(prices[["SPY"]], UNIVERSE, date(2025, 3, 13), 5)


def test_all_nan_ticker(prices):
    prices["QQQ"] = np.nan
    with pytest.raises(DataError, match="QQQ"):
        validate_prices(prices, UNIVERSE, date(2025, 3, 13), 5)


def test_stale_ticker(prices):
    prices.loc[prices.index[-10]:, "QQQ"] = np.nan
    with pytest.raises(DataError, match="QQQ is stale"):
        validate_prices(prices, UNIVERSE, date(2025, 3, 13), 5)


def test_stale_overall(prices):
    with pytest.raises(DataError, match="stale"):
        validate_prices(prices, UNIVERSE, date(2025, 4, 30), 5)


def test_interior_nan_is_incomplete(prices):
    prices.iloc[20, 0] = np.nan
    with pytest.raises(DataError, match="Incomplete"):
        validate_prices(prices, UNIVERSE, date(2025, 3, 13), 5)


def test_non_positive_price(prices):
    prices.iloc[5, 1] = 0.0
    with pytest.raises(DataError, match="Non-positive"):
        validate_prices(prices, UNIVERSE, date(2025, 3, 13), 5)


def test_missing_session_is_a_gap(prices):
    gapped = prices.drop(prices.index[15])
    with pytest.raises(DataError, match="Gap"):
        validate_prices(gapped, UNIVERSE, date(2025, 3, 13), 5)


def test_empty_frame(prices):
    with pytest.raises(DataError):
        validate_prices(prices.iloc[0:0], UNIVERSE, date(2025, 3, 13), 5)


# ---- fetch_market_data ----

def test_fetch_happy_path_drops_in_progress_bar(prices):
    md = fetch_market_data(
        UNIVERSE, cfg(), now=DURING_SESSION, downloader=lambda *_: prices, sleep=lambda s: None
    )
    assert isinstance(md, MarketData)
    assert md.as_of == date(2025, 3, 11)
    assert not md.prices.isna().any().any()
    assert md.summary()["last_bar"] == "2025-03-11"


def test_fetch_after_close_includes_today(prices):
    md = fetch_market_data(
        UNIVERSE, cfg(), now=AFTER_CLOSE, downloader=lambda *_: prices, sleep=lambda s: None
    )
    assert md.as_of == date(2025, 3, 12)


def test_fetch_retries_with_linear_backoff_then_succeeds(prices):
    calls = {"n": 0}
    sleeps: list[float] = []

    def flaky(*_):
        calls["n"] += 1
        if calls["n"] < 3:
            raise ConnectionError("boom")
        return prices

    md = fetch_market_data(UNIVERSE, cfg(), now=AFTER_CLOSE, downloader=flaky, sleep=sleeps.append)
    assert calls["n"] == 3
    assert sleeps == [0.5, 1.0]
    assert md.as_of == date(2025, 3, 12)


def test_fetch_retries_on_bad_data_then_fails_clean(prices):
    calls = {"n": 0}
    sleeps: list[float] = []

    def partial(*_):
        calls["n"] += 1
        return prices[["SPY"]]

    with pytest.raises(DataError, match="after 3 attempts"):
        fetch_market_data(UNIVERSE, cfg(), now=AFTER_CLOSE, downloader=partial, sleep=sleeps.append)
    assert calls["n"] == 3
    assert sleeps == [0.5, 1.0]  # no sleep after the last attempt


def test_fetch_normalizes_tz_aware_index(prices):
    aware = prices.copy()
    aware.index = aware.index.tz_localize("America/New_York")
    md = fetch_market_data(
        UNIVERSE, cfg(), now=AFTER_CLOSE, downloader=lambda *_: aware, sleep=lambda s: None
    )
    assert md.prices.index.tz is None


# ---- machine timezone must never matter (user runs from Asia/Kolkata) ----

@pytest.fixture
def kolkata_system_tz():
    old = os.environ.get("TZ")
    os.environ["TZ"] = "Asia/Kolkata"
    time.tzset()
    assert time.localtime().tm_zone == "IST", "could not switch the process timezone"
    yield
    if old is None:
        os.environ.pop("TZ", None)
    else:
        os.environ["TZ"] = old
    time.tzset()


def _fake_datetime(fixed_utc: datetime):
    class FakeDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed_utc.astimezone(tz) if tz else fixed_utc.astimezone().replace(tzinfo=None)

    return FakeDatetime


# 15:00 UTC = 20:30 IST (your evening, same calendar date); 19:00 UTC = 00:30 IST the NEXT day.
# Both are inside the NYSE session (13:30-20:00 UTC) on Wed 2025-03-12.
@pytest.mark.parametrize("hour_utc", [15, 19])
def test_in_progress_bar_dropped_when_system_tz_is_kolkata(kolkata_system_tz, prices, hour_utc):
    now = datetime(2025, 3, 12, hour_utc, 0, tzinfo=timezone.utc)
    local_date = datetime.fromtimestamp(now.timestamp()).date()
    assert local_date >= date(2025, 3, 12)  # sanity: machine clock is IST, not New York

    md = fetch_market_data(UNIVERSE, cfg(), now=now, downloader=lambda *_: prices, sleep=lambda s: None)
    assert md.as_of == date(2025, 3, 11)
    assert pd.Timestamp("2025-03-12") not in md.prices.index


@pytest.mark.parametrize("hour_utc", [15, 19])
def test_default_clock_path_also_ignores_system_tz(kolkata_system_tz, monkeypatch, prices, hour_utc):
    """No ``now`` passed: the code reads the clock itself, as a real run does."""
    import tradingbot.data as data_mod

    now = datetime(2025, 3, 12, hour_utc, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(data_mod, "datetime", _fake_datetime(now))
    md = fetch_market_data(UNIVERSE, cfg(), downloader=lambda *_: prices, sleep=lambda s: None)
    assert md.as_of == date(2025, 3, 11)


def test_after_close_bar_kept_when_kolkata_date_is_next_day(kolkata_system_tz, prices):
    now = datetime(2025, 3, 12, 21, 0, tzinfo=timezone.utc)  # 02:30 IST on Mar 13, after NYSE close
    md = fetch_market_data(UNIVERSE, cfg(), now=now, downloader=lambda *_: prices, sleep=lambda s: None)
    assert md.as_of == date(2025, 3, 12)


def test_dst_boundary_uses_new_york_offset(kolkata_system_tz):
    # 2025-03-07 is before US DST (EST, close 21:00 UTC); 2025-03-10 is after (EDT, close 20:00 UTC).
    p = make_prices("2025-02-20", "2025-03-10")
    inside = datetime(2025, 3, 10, 19, 30, tzinfo=timezone.utc)  # 15:30 EDT: in session
    assert drop_incomplete_bars(p, inside).index[-1] == pd.Timestamp("2025-03-07")
    p2 = make_prices("2025-02-20", "2025-03-07")
    still_open = datetime(2025, 3, 7, 20, 30, tzinfo=timezone.utc)  # 15:30 EST: in session
    assert drop_incomplete_bars(p2, still_open).index[-1] == pd.Timestamp("2025-03-06")
