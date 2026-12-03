"""Baseline trend strategy: hold each ticker trading above its simple moving average.

Every ticker gets an equal slice of 1/N of equity (N = universe size), so the sum never exceeds 1
and the slots of tickers below their average stay in cash.
"""

from __future__ import annotations

from tradingbot.data import MarketData
from tradingbot.strategies.base import Strategy, StrategyError


class SmaTrend(Strategy):
    def __init__(self, lookback_days: int = 50) -> None:
        super().__init__(lookback_days=lookback_days)
        if isinstance(lookback_days, bool) or not isinstance(lookback_days, int) or lookback_days < 2:
            raise StrategyError(f"lookback_days must be an integer >= 2, got {lookback_days!r}.")
        self.lookback_days = lookback_days

    def generate_signals(self, market_data: MarketData) -> dict[str, float]:
        prices = market_data.prices
        if len(prices) < self.lookback_days:
            raise StrategyError(
                f"sma_trend needs {self.lookback_days} bars, got {len(prices)}."
            )
        sma = prices.iloc[-self.lookback_days:].mean()
        last = prices.iloc[-1]
        slot = 1.0 / len(prices.columns)
        return {t: (slot if last[t] > sma[t] else 0.0) for t in prices.columns}
