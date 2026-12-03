"""Strategy base, loader, and sma_trend."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from tradingbot.config import StrategyConfig
from tradingbot.data import MarketData
from tradingbot.strategies.base import Strategy, StrategyError
from tradingbot.strategies.loader import load_strategy
from tradingbot.strategies.sma_trend import SmaTrend


def md(columns: dict[str, list[float]]) -> MarketData:
    n = len(next(iter(columns.values())))
    idx = pd.bdate_range("2025-01-02", periods=n)
    return MarketData(as_of=idx[-1].date(), prices=pd.DataFrame(columns, index=idx))


def test_strategy_is_abstract():
    with pytest.raises(TypeError):
        Strategy()  # type: ignore[abstract]


def test_sma_trend_picks_uptrend_only():
    up = list(np.linspace(100, 120, 20))
    down = list(np.linspace(120, 100, 20))
    sig = SmaTrend(lookback_days=10).generate_signals(md({"UP": up, "DOWN": down}))
    assert sig == {"UP": 0.5, "DOWN": 0.0}


def test_sma_trend_weights_sum_at_most_one_and_non_negative():
    up = list(np.linspace(100, 120, 20))
    sig = SmaTrend(lookback_days=5).generate_signals(md({"A": up, "B": up, "C": up}))
    assert sum(sig.values()) <= 1.0 + 1e-12
    assert all(w >= 0 for w in sig.values())


def test_sma_trend_deterministic():
    data = md({"A": list(np.linspace(100, 90, 20)), "B": list(np.linspace(90, 100, 20))})
    s = SmaTrend(lookback_days=7)
    assert s.generate_signals(data) == s.generate_signals(data)


def test_sma_trend_insufficient_history():
    with pytest.raises(StrategyError, match="needs 50 bars"):
        SmaTrend(lookback_days=50).generate_signals(md({"A": [1.0] * 10}))


@pytest.mark.parametrize("bad", [1, 0, -5, 2.5, "50", True])
def test_sma_trend_rejects_bad_lookback(bad):
    with pytest.raises(StrategyError):
        SmaTrend(lookback_days=bad)


def test_loader_loads_sma_trend_with_params():
    s = load_strategy(StrategyConfig(name="sma_trend", params={"lookback_days": 20}))
    assert isinstance(s, SmaTrend) and s.lookback_days == 20


@pytest.mark.parametrize("name", ["nope", "../etc", "Base", "base", "loader", "sma-trend"])
def test_loader_rejects_unknown_or_invalid_names(name):
    with pytest.raises(StrategyError):
        load_strategy(StrategyConfig(name=name))


def test_loader_rejects_bad_or_unknown_params():
    with pytest.raises(StrategyError):
        load_strategy(StrategyConfig(name="sma_trend", params={"lookback_days": "x"}))
    with pytest.raises(StrategyError, match="Bad params"):
        load_strategy(StrategyConfig(name="sma_trend", params={"lookback_dayz": 20}))
