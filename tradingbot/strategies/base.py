"""Abstract strategy. A strategy expresses intent only: it never reads the account, places orders,
or writes the log, and it does not depend on risk rules."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any

from tradingbot.data import MarketData


class StrategyError(RuntimeError):
    """Raised when a strategy cannot be loaded or cannot produce signals."""


class Strategy(ABC):
    def __init__(self, **params: Any) -> None:
        self.params = params

    @abstractmethod
    def generate_signals(self, market_data: MarketData) -> dict[str, float]:
        """Return ``{ticker: target_weight}`` as a fraction of equity. Missing ticker means 0.

        Weights should sum to at most 1; the remainder is cash. Must be deterministic.
        """
