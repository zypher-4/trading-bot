"""Order construction."""

from __future__ import annotations

import math

import pytest

from tradingbot.config import OrdersConfig
from tradingbot.portfolio import Account, build_orders

CFG = OrdersConfig(min_trade_notional=50.0, min_drift=0.01)


def acct(positions=None, equity=100_000.0) -> Account:
    return Account(equity=equity, cash=0.0, positions=positions or {})


def test_buys_from_cash():
    orders = build_orders({"SPY": 0.2}, acct(), CFG)
    assert [(o.ticker, o.side, o.notional) for o in orders] == [("SPY", "buy", 20_000.0)]


def test_sells_come_before_buys():
    orders = build_orders({"AAA": 0.0, "BBB": 0.2, "CCC": 0.0}, acct({"AAA": 10_000.0, "CCC": 5_000.0}), CFG)
    assert [o.side for o in orders] == ["sell", "sell", "buy"]
    assert [o.ticker for o in orders] == ["AAA", "CCC", "BBB"]


def test_drift_below_threshold_skipped():
    # current 20.0%, target 20.5%: drift 0.5% < 1%
    assert build_orders({"SPY": 0.205}, acct({"SPY": 20_000.0}), CFG) == []


def test_small_notional_skipped():
    cfg = OrdersConfig(min_trade_notional=500.0, min_drift=0.0)
    assert build_orders({"SPY": 0.004}, acct(), cfg) == []  # $400


def test_rebalance_down_sells_the_difference():
    (o,) = build_orders({"SPY": 0.1}, acct({"SPY": 25_000.0}), CFG)
    assert (o.side, o.notional) == ("sell", 15_000.0)
    assert o.current_weight == 0.25 and o.target_weight == 0.1


def test_holdings_outside_targets_are_left_alone():
    assert build_orders({"SPY": 0.0}, acct({"XYZ": 30_000.0}), CFG) == []


def test_notional_rounded_to_cents():
    (o,) = build_orders({"SPY": 0.123456}, acct(equity=99_999.0), CFG)
    assert o.notional == round(0.123456 * 99_999.0, 2)


def test_deterministic():
    t = {"B": 0.1, "A": 0.1}
    assert build_orders(t, acct(), CFG) == build_orders(dict(reversed(t.items())), acct(), CFG)


@pytest.mark.parametrize("bad", [-0.1, math.nan, math.inf])
def test_rejects_bad_targets(bad):
    with pytest.raises(ValueError):
        build_orders({"SPY": bad}, acct(), CFG)


@pytest.mark.parametrize("equity", [0.0, -5.0, math.nan])
def test_rejects_bad_equity(equity):
    with pytest.raises(ValueError):
        build_orders({"SPY": 0.1}, acct(equity=equity), CFG)
