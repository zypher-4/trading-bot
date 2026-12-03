"""Broker access: Alpaca paper wrapper with layered paper-only guards, plus a simulated account.

The guard runs before any client exists and every check raises ``BrokerSafetyError``. Never weaken
or bypass these checks. Error messages never contain key material.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

from alpaca.trading.client import TradingClient
from alpaca.trading.enums import OrderSide, TimeInForce
from alpaca.trading.requests import MarketOrderRequest

from tradingbot.config import PAPER_BASE_URL, BrokerConfig, Secrets
from tradingbot.portfolio import Account, Order

logger = logging.getLogger(__name__)

PAPER_KEY_PREFIX = "PK"


class BrokerSafetyError(RuntimeError):
    """Raised when anything suggests the bot could touch a live account."""


@dataclass(frozen=True)
class Fill:
    ticker: str
    side: str
    notional: float
    status: str  # broker status, or "simulated" / "rejected"
    broker_order_id: str | None = None
    detail: str = ""


class Broker(Protocol):
    name: str

    def get_account(self) -> Account: ...

    def submit_orders(self, orders: list[Order]) -> list[Fill]: ...


def assert_paper_only(cfg: BrokerConfig, secrets: Secrets) -> None:
    """Raise ``BrokerSafetyError`` unless config and environment are all paper."""
    if cfg.paper is not True:
        raise BrokerSafetyError("broker.paper must be true. This bot only trades on Alpaca paper.")
    if cfg.base_url.rstrip("/") != PAPER_BASE_URL:
        raise BrokerSafetyError(f"broker.base_url must be {PAPER_BASE_URL}.")
    if secrets.base_url and secrets.base_url.rstrip("/") != PAPER_BASE_URL:
        raise BrokerSafetyError(f"ALPACA_BASE_URL must be {PAPER_BASE_URL} (or unset).")
    if bool(secrets.api_key) != bool(secrets.secret_key):
        raise BrokerSafetyError("Set both ALPACA_API_KEY and ALPACA_SECRET_KEY, or neither.")
    if secrets.api_key and not secrets.api_key.get_secret_value().startswith(PAPER_KEY_PREFIX):
        raise BrokerSafetyError(
            f"ALPACA_API_KEY does not look like a paper key (paper keys start with {PAPER_KEY_PREFIX!r}). "
            "Refusing to continue."
        )


class SimulatedBroker:
    """In-memory account for runs without Alpaca keys. Positions are tracked as dollar values."""

    name = "simulated"

    def __init__(self, starting_cash: float) -> None:
        self._cash = float(starting_cash)
        self._starting = float(starting_cash)
        self._positions: dict[str, float] = {}

    def get_account(self) -> Account:
        equity = self._cash + sum(self._positions.values())
        return Account(
            equity=equity, cash=self._cash, positions=dict(self._positions),
            prior_close_equity=self._starting,
        )

    def submit_orders(self, orders: list[Order]) -> list[Fill]:
        fills: list[Fill] = []
        for o in orders:
            held = self._positions.get(o.ticker, 0.0)
            if o.side == "buy" and o.notional > self._cash + 0.005:
                fills.append(Fill(o.ticker, o.side, o.notional, "rejected", detail="insufficient cash"))
                continue
            if o.side == "sell" and o.notional > held + 0.005:
                fills.append(Fill(o.ticker, o.side, o.notional, "rejected", detail="exceeds position"))
                continue
            sign = 1 if o.side == "buy" else -1
            self._cash -= sign * o.notional
            self._positions[o.ticker] = max(held + sign * o.notional, 0.0)
            fills.append(Fill(o.ticker, o.side, o.notional, "simulated"))
        return fills


ClientFactory = Callable[..., Any]


class AlpacaBroker:
    """alpaca-py wrapper. Always builds the client with ``paper=True``."""

    name = "alpaca-paper"

    def __init__(
        self, cfg: BrokerConfig, secrets: Secrets, client_factory: ClientFactory = TradingClient
    ) -> None:
        assert_paper_only(cfg, secrets)
        if not secrets.has_alpaca_keys:
            raise BrokerSafetyError("AlpacaBroker needs ALPACA_API_KEY and ALPACA_SECRET_KEY.")
        self._client = client_factory(
            secrets.api_key.get_secret_value(),  # type: ignore[union-attr]
            secrets.secret_key.get_secret_value(),  # type: ignore[union-attr]
            paper=True,
        )

    def get_account(self) -> Account:
        acc = self._client.get_account()
        positions = {p.symbol: float(p.market_value) for p in self._client.get_all_positions()}
        last_equity = getattr(acc, "last_equity", None)
        return Account(
            equity=float(acc.equity),
            cash=float(acc.cash),
            positions=positions,
            prior_close_equity=float(last_equity) if last_equity is not None else None,
        )

    def submit_orders(self, orders: list[Order]) -> list[Fill]:
        fills: list[Fill] = []
        for o in orders:
            request = MarketOrderRequest(
                symbol=o.ticker,
                notional=o.notional,
                side=OrderSide.BUY if o.side == "buy" else OrderSide.SELL,
                time_in_force=TimeInForce.DAY,
            )
            try:
                result = self._client.submit_order(request)
            except Exception as exc:  # one failed order must not hide the others
                logger.error("Order failed for %s: %s", o.ticker, type(exc).__name__)
                fills.append(Fill(o.ticker, o.side, o.notional, "rejected", detail=str(exc)[:200]))
                continue
            status = getattr(result.status, "value", str(result.status))
            fills.append(Fill(o.ticker, o.side, o.notional, status, str(result.id)))
        return fills


def create_broker(cfg: BrokerConfig, secrets: Secrets) -> Broker:
    """Alpaca paper when keys are set, otherwise a simulated account. Guard runs either way."""
    assert_paper_only(cfg, secrets)
    if secrets.has_alpaca_keys:
        return AlpacaBroker(cfg, secrets)
    logger.info("No Alpaca keys set: using the simulated account.")
    return SimulatedBroker(cfg.simulated_starting_cash)
