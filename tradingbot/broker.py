"""Broker access: Alpaca paper wrapper with layered paper-only guards, plus a simulated account.

The guard runs before any client exists and every check raises ``BrokerSafetyError``. Never weaken
or bypass these checks. Error messages never contain key material.
"""

from __future__ import annotations

import logging
import hashlib
import hmac
from datetime import datetime
from decimal import Decimal
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

from alpaca.trading.client import TradingClient
from alpaca.trading.enums import OrderSide, QueryOrderStatus, TimeInForce
from alpaca.trading.requests import GetOrdersRequest, MarketOrderRequest
from alpaca.common.exceptions import APIError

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


@dataclass(frozen=True)
class OrderState:
    status: str
    filled_qty: str = "0"
    filled_avg_price: str | None = None
    broker_order_id: str | None = None


class DefinitiveRejection(RuntimeError):
    pass


class TransientRejection(RuntimeError):
    """A confirmed HTTP 429; no acceptance. Safe to retry the SAME intent."""


class UnknownSubmission(RuntimeError):
    pass


@dataclass(frozen=True)
class OpenOrder:
    """An order the broker still has open (not filled, cancelled or rejected)."""

    ticker: str
    side: str
    notional: float | None
    status: str
    broker_order_id: str | None = None

    def describe(self) -> str:
        amount = f"${self.notional:,.2f}" if self.notional is not None else "qty order"
        return f"{self.ticker} {self.side} {amount} ({self.status})"


class Broker(Protocol):
    name: str  # account source recorded in the run log: "alpaca_paper" or "simulated"

    def get_account(self) -> Account: ...

    def get_open_orders(self) -> list[OpenOrder]: ...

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

    def get_open_orders(self) -> list[OpenOrder]:
        return []  # simulated orders fill instantly, so none are ever open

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

    name = "alpaca_paper"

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
        # alpaca-py 0.44.0 retries POSTs on 429/504. Never let the SDK replay a POST.
        # Constructor retry_attempts=0 does NOT disable retries in this pinned version.
        self._client._retry = 0
        if hasattr(self._client, "_session"):
            request = self._client._session.request

            def bounded_request(method, url, **kwargs):
                kwargs["timeout"] = (min(5.0, cfg.request_timeout_seconds), cfg.request_timeout_seconds)
                return request(method, url, **kwargs)

            self._client._session.request = bounded_request

    def authenticate(self, expected: str) -> str:
        acc = self._client.get_account()
        if (not expected or not hmac.compare_digest(str(acc.id), expected)
                or _enum_value(acc.status) != "ACTIVE"
                or getattr(acc, "trading_blocked", True) or getattr(acc, "account_blocked", True)):
            raise BrokerSafetyError("Paper account binding or readiness check failed.")
        # Only an opaque scope enters private SQLite, never the actual account identifier.
        return hashlib.sha256(expected.encode()).hexdigest()

    def regular_session_open(self, now: datetime) -> bool:
        clock = self._client.get_clock()
        return bool(clock.is_open and clock.timestamp.tzinfo
                    and abs((now - clock.timestamp).total_seconds()) <= 120)

    def lookup_order(self, client_order_id: str) -> OrderState | None:
        try:
            order = self._client.get_order_by_client_id(client_order_id)
        except APIError as exc:
            if exc.status_code == 404:
                return None
            raise RuntimeError("Order lookup unavailable") from None
        if str(order.client_order_id) != client_order_id:
            raise BrokerSafetyError("Order lookup identity mismatch")
        return self._order_state(order)

    @staticmethod
    def _order_state(order) -> OrderState:
        qty = Decimal(str(order.filled_qty))
        price = Decimal(str(order.filled_avg_price)) if order.filled_avg_price is not None else None
        if (not qty.is_finite() or qty < 0 or (_enum_value(order.status) == 'filled' and qty <= 0)
                or (qty > 0 and (price is None or not price.is_finite() or price <= 0))):
            raise RuntimeError("Invalid execution quantities")
        return OrderState(_enum_value(order.status), str(qty), str(price) if price else None, str(order.id))

    def submit_intent(self, order: Order, client_order_id: str) -> OrderState:
        request = MarketOrderRequest(symbol=order.ticker, notional=order.notional,
                                     side=OrderSide(order.side), time_in_force=TimeInForce.DAY,
                                     client_order_id=client_order_id)
        try:
            result = self._client.submit_order(request)
            if str(result.client_order_id) != client_order_id:
                raise UnknownSubmission("Submission identity mismatch")
            return self._order_state(result)
        except APIError as exc:
            if exc.status_code == 429:
                raise TransientRejection("Rate limited") from None
            if exc.status_code in (400, 401, 403, 422):
                raise DefinitiveRejection("Order definitively rejected") from None
            raise UnknownSubmission("Submission outcome unknown") from None
        except (DefinitiveRejection, TransientRejection, UnknownSubmission):
            raise
        except Exception:
            raise UnknownSubmission("Submission outcome unknown") from None

    def closing_equities(self, start: datetime, end: datetime) -> dict:
        # Raw GET preserves cashflow metadata omitted by some SDK model versions.
        return self._client.get('/account/portfolio/history', {
            'start': start.isoformat(), 'end': end.isoformat(), 'timeframe': '1D',
            'cashflow_types': 'ALL',
        })

    def cash_flows(self, start: datetime, end: datetime) -> list[dict]:
        result, token = [], None
        for _ in range(100):  # bounded pagination; never silently truncate
            params = {'after': start.isoformat(), 'until': end.isoformat(),
                      'direction': 'asc', 'page_size': 100}
            if token:
                params['page_token'] = token
            page = self._client.get('/account/activities', params)
            for activity in page:
                kind = activity['activity_type']
                if kind in {'CSD', 'CSW', 'JNLC', 'ACATC'}:
                    amount = Decimal(str(activity['net_amount']))
                    if not amount.is_finite():
                        raise RuntimeError('Invalid cash flow')
                    stamp = activity.get('transaction_time') or activity.get('date')
                    if not stamp:
                        raise RuntimeError('Cash flow timestamp unavailable')
                    if len(stamp) <= 10:
                        from tradingbot.sessions import NY, midnight
                        from datetime import date
                        day = date.fromisoformat(stamp)
                        # Whole interior dates are unambiguous. Boundary dates need an exact time.
                        if day in {start.astimezone(NY).date(), end.astimezone(NY).date()}:
                            raise RuntimeError('Boundary cash flow timestamp unavailable')
                        when = midnight(day)
                    else:
                        when = datetime.fromisoformat(stamp.replace('Z', '+00:00'))
                    if start <= when <= end:
                        result.append({'type': kind, 'amount': str(amount), 'time': when.isoformat()})
                elif kind not in {'FILL', 'DIV', 'DIVNRA', 'DIVCGL', 'DIVCGS', 'INT', 'FEE', 'CFEE',
                                  'PTC', 'PTR', 'SPLIT'}:
                    raise RuntimeError('Unclassified account activity; cash flow review required')
            if len(page) < 100:
                return result
            next_token = page[-1]['id']
            if next_token == token:
                raise RuntimeError('Cash flow pagination did not advance')
            token = next_token
        raise RuntimeError('Cash flow pagination limit')

    def get_account(self) -> Account:
        try:
            acc = self._client.get_account()
            positions = {p.symbol: float(p.market_value) for p in self._client.get_all_positions()}
            last_equity = getattr(acc, "last_equity", None)
            return Account(
                equity=float(acc.equity),
                cash=float(acc.cash),
                positions=positions,
                prior_close_equity=float(last_equity) if last_equity is not None else None,
                buying_power=float(acc.buying_power) if getattr(acc, 'buying_power', None) is not None else None,
            )
        except Exception:
            raise RuntimeError('Paper account request unavailable') from None

    def get_open_orders(self) -> list[OpenOrder]:
        try:
            orders = self._client.get_orders(GetOrdersRequest(status=QueryOrderStatus.OPEN, limit=500))
            return [
                OpenOrder(
                    ticker=o.symbol,
                    side=_enum_value(o.side),
                    notional=float(o.notional) if getattr(o, "notional", None) is not None else None,
                    status=_enum_value(o.status),
                    broker_order_id=str(o.id),
                )
                for o in orders
            ]
        except Exception:
            raise RuntimeError('Paper open-order request unavailable') from None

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
                fills.append(Fill(o.ticker, o.side, o.notional, "rejected", detail="broker_request_failed"))
                continue
            status = _enum_value(result.status)
            fills.append(Fill(o.ticker, o.side, o.notional, status, str(result.id)))
        return fills


def _enum_value(x: Any) -> str:
    return str(getattr(x, "value", x))


def create_broker(cfg: BrokerConfig, secrets: Secrets) -> Broker:
    """Alpaca paper when keys are set, otherwise a simulated account. Guard runs either way."""
    assert_paper_only(cfg, secrets)
    if secrets.has_alpaca_keys:
        return AlpacaBroker(cfg, secrets)
    logger.info("No Alpaca keys set: using the simulated account.")
    return SimulatedBroker(cfg.simulated_starting_cash)
