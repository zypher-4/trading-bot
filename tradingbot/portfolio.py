"""Turn target weights plus current holdings into notional orders."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Literal

from tradingbot.config import OrdersConfig

Side = Literal["buy", "sell"]


@dataclass(frozen=True)
class Account:
    """Account snapshot. ``positions`` maps ticker to market value in dollars."""

    equity: float
    cash: float
    positions: dict[str, float] = field(default_factory=dict)
    prior_close_equity: float | None = None
    buying_power: float | None = None


@dataclass(frozen=True)
class Order:
    """A fractional notional market order (time in force is always day)."""

    ticker: str
    side: Side
    notional: float
    current_weight: float
    target_weight: float


def build_orders(
    targets: dict[str, float], account: Account, cfg: OrdersConfig
) -> list[Order]:
    """Orders that move ``account`` toward ``targets``. Sells come before buys.

    Only tickers present in ``targets`` are traded; the risk layer returns every universe ticker,
    so holdings outside the universe are left alone (they still count toward equity).
    Pure and deterministic: orders are sorted by ticker within each side.
    """
    equity = account.equity
    if not math.isfinite(equity) or equity <= 0:
        raise ValueError(f"Account equity must be positive, got {equity!r}.")

    sells: list[Order] = []
    buys: list[Order] = []
    for ticker in sorted(targets):
        target = targets[ticker]
        if not math.isfinite(target) or target < 0:
            raise ValueError(f"Target weight for {ticker} must be finite and >= 0, got {target!r}.")
        current = account.positions.get(ticker, 0.0) / equity
        drift = target - current
        notional = round(abs(drift) * equity, 2)
        if abs(drift) < cfg.min_drift or notional < cfg.min_trade_notional or notional <= 0:
            continue
        side: Side = "buy" if drift > 0 else "sell"
        order = Order(ticker, side, notional, current, target)
        (buys if side == "buy" else sells).append(order)
    return sells + buys
