"""Broker guard, simulated account, and Alpaca wrapper (with a fake client). No network."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from alpaca.trading.enums import OrderSide, TimeInForce
from pydantic import SecretStr

from tradingbot.broker import (
    AlpacaBroker,
    BrokerSafetyError,
    SimulatedBroker,
    assert_paper_only,
    create_broker,
)
from tradingbot.config import BrokerConfig, Secrets
from tradingbot.portfolio import Order

CFG = BrokerConfig()


def secrets(key="PKTEST123", secret="s3cr3t", base_url=None) -> Secrets:
    return Secrets(
        api_key=SecretStr(key) if key else None,
        secret_key=SecretStr(secret) if secret else None,
        base_url=base_url,
    )


class FakeClient:
    def __init__(self, api_key, secret_key, paper):
        self.paper = paper
        self.api_key = api_key
        self.requests = []

    def get_account(self):
        return SimpleNamespace(equity="101000.5", cash="50000", last_equity="100000")

    def get_all_positions(self):
        return [SimpleNamespace(symbol="SPY", market_value="51000.5")]

    def get_orders(self, request):
        self.order_query = request
        return [
            SimpleNamespace(id="o1", symbol="SPY", side=SimpleNamespace(value="buy"),
                            notional="1000", status=SimpleNamespace(value="new")),
            SimpleNamespace(id="o2", symbol="TLT", side=SimpleNamespace(value="sell"),
                            notional=None, status=SimpleNamespace(value="partially_filled")),
        ]

    def submit_order(self, request):
        self.requests.append(request)
        if request.symbol == "BAD":
            raise RuntimeError("rejected by exchange")
        return SimpleNamespace(id="abc-123", status=SimpleNamespace(value="accepted"))


# ---- guard ----

def test_guard_passes_for_paper_keys_and_for_no_keys():
    assert_paper_only(CFG, secrets())
    assert_paper_only(CFG, secrets(key=None, secret=None))


def test_guard_rejects_live_looking_key():
    with pytest.raises(BrokerSafetyError, match="paper key") as e:
        assert_paper_only(CFG, secrets(key="AKLIVE999"))
    assert "AKLIVE999" not in str(e.value)


def test_guard_rejects_live_env_url():
    with pytest.raises(BrokerSafetyError, match="ALPACA_BASE_URL"):
        assert_paper_only(CFG, secrets(base_url="https://api.alpaca.markets"))


def test_guard_accepts_paper_env_url_with_trailing_slash():
    assert_paper_only(CFG, secrets(base_url="https://paper-api.alpaca.markets/"))


def test_guard_rejects_half_configured_keys():
    with pytest.raises(BrokerSafetyError, match="both"):
        assert_paper_only(CFG, secrets(secret=None))


def test_guard_rechecks_config_even_if_validation_was_bypassed():
    forged = BrokerConfig.model_construct(paper=False, base_url="https://paper-api.alpaca.markets",
                                          simulated_starting_cash=1.0)
    with pytest.raises(BrokerSafetyError):
        assert_paper_only(forged, secrets())
    forged = BrokerConfig.model_construct(paper=True, base_url="https://api.alpaca.markets",
                                          simulated_starting_cash=1.0)
    with pytest.raises(BrokerSafetyError):
        assert_paper_only(forged, secrets())


def test_no_client_is_built_when_guard_fails():
    built = []
    with pytest.raises(BrokerSafetyError):
        AlpacaBroker(CFG, secrets(key="AKLIVE"), client_factory=lambda *a, **k: built.append(1))
    assert built == []


def test_client_always_built_with_paper_true():
    b = AlpacaBroker(CFG, secrets(), client_factory=FakeClient)
    assert b._client.paper is True


# ---- factory ----

def test_create_broker_simulated_without_keys():
    b = create_broker(CFG, secrets(key=None, secret=None))
    assert isinstance(b, SimulatedBroker)
    assert b.get_account().equity == CFG.simulated_starting_cash


def test_create_broker_guard_runs_even_without_keys():
    with pytest.raises(BrokerSafetyError):
        create_broker(CFG, secrets(key=None, secret=None, base_url="https://api.alpaca.markets"))


# ---- simulated account ----

def test_simulated_buy_then_sell_updates_account():
    b = SimulatedBroker(10_000.0)
    f = b.submit_orders([Order("SPY", "buy", 4000.0, 0, 0.4)])
    assert f[0].status == "simulated"
    acc = b.get_account()
    assert acc.cash == 6000.0 and acc.positions == {"SPY": 4000.0} and acc.equity == 10_000.0
    b.submit_orders([Order("SPY", "sell", 1000.0, 0, 0)])
    assert b.get_account().positions == {"SPY": 3000.0}


def test_simulated_rejects_overspend_and_oversell():
    b = SimulatedBroker(1_000.0)
    assert b.submit_orders([Order("SPY", "buy", 2000.0, 0, 0)])[0].status == "rejected"
    assert b.submit_orders([Order("SPY", "sell", 10.0, 0, 0)])[0].status == "rejected"
    assert b.get_account().cash == 1000.0


# ---- alpaca wrapper ----

def test_alpaca_get_account_maps_fields():
    acc = AlpacaBroker(CFG, secrets(), client_factory=FakeClient).get_account()
    assert acc.equity == 101000.5 and acc.cash == 50000.0
    assert acc.positions == {"SPY": 51000.5} and acc.prior_close_equity == 100000.0


def test_alpaca_submits_day_notional_market_orders_and_survives_one_failure():
    b = AlpacaBroker(CFG, secrets(), client_factory=FakeClient)
    fills = b.submit_orders([Order("SPY", "buy", 1234.56, 0, 0), Order("BAD", "sell", 10.0, 0, 0)])
    r = b._client.requests[0]
    assert (r.symbol, r.notional, r.side, r.time_in_force) == ("SPY", 1234.56, OrderSide.BUY, TimeInForce.DAY)
    assert [f.status for f in fills] == ["accepted", "rejected"]
    assert fills[0].broker_order_id == "abc-123"


# ---- open orders and account source ----

def test_account_source_names():
    assert SimulatedBroker(1.0).name == "simulated"
    assert AlpacaBroker(CFG, secrets(), client_factory=FakeClient).name == "alpaca_paper"


def test_simulated_never_has_open_orders():
    assert SimulatedBroker(1.0).get_open_orders() == []


def test_alpaca_open_orders_queries_open_status_and_maps_fields():
    from alpaca.trading.enums import QueryOrderStatus

    b = AlpacaBroker(CFG, secrets(), client_factory=FakeClient)
    orders = b.get_open_orders()
    assert b._client.order_query.status == QueryOrderStatus.OPEN
    assert [(o.ticker, o.side, o.notional, o.status, o.broker_order_id) for o in orders] == [
        ("SPY", "buy", 1000.0, "new", "o1"),
        ("TLT", "sell", None, "partially_filled", "o2"),
    ]
    assert orders[0].describe() == "SPY buy $1,000.00 (new)"
    assert orders[1].describe() == "TLT sell qty order (partially_filled)"
