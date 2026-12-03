"""Risk layer: every rule, in order, with records."""

from __future__ import annotations

import math

import pytest

from tradingbot.config import RiskConfig
from tradingbot.portfolio import Account, Order
from tradingbot.risk import apply_order_risk, apply_weight_risk

UNI = ["SPY", "QQQ", "TLT", "GLD"]


def rc(**kw) -> RiskConfig:
    base = dict(
        kill_switch=False, long_only=True, max_position_weight=0.25,
        max_total_exposure=0.95, cash_buffer=0.05, daily_loss_limit=0.03,
    )
    base.update(kw)
    return RiskConfig(**base)


def rules(res) -> list[str]:
    return [a.rule for a in res.adjustments]


# ---- weight stage ----

def test_clean_signals_pass_unchanged_and_fill_universe():
    r = apply_weight_risk({"SPY": 0.2, "QQQ": 0.1}, UNI, rc())
    assert r.weights == {"SPY": 0.2, "QQQ": 0.1, "TLT": 0.0, "GLD": 0.0}
    assert r.adjustments == []


def test_kill_switch_zeroes_everything_and_records():
    r = apply_weight_risk({"SPY": 0.2}, UNI, rc(kill_switch=True))
    assert all(w == 0 for w in r.weights.values()) and set(r.weights) == set(UNI)
    assert set(rules(r)) == {"kill_switch"}
    assert any(a.action == "blocked" for a in r.adjustments)


def test_sanitize_drops_unknown_and_zeroes_nan_inf():
    r = apply_weight_risk({"FOO": 0.1, "SPY": math.nan, "QQQ": math.inf, "TLT": "bad"}, UNI, rc())
    assert "FOO" not in r.weights
    assert r.weights["SPY"] == r.weights["QQQ"] == r.weights["TLT"] == 0.0
    assert rules(r).count("sanitize") == 4


def test_long_only_clips_negative():
    r = apply_weight_risk({"SPY": -0.1}, UNI, rc())
    assert r.weights["SPY"] == 0.0 and rules(r) == ["long_only"]


def test_position_cap_trims_to_cash():
    r = apply_weight_risk({"SPY": 0.6}, UNI, rc())
    assert r.weights["SPY"] == 0.25 and rules(r) == ["position_cap"]
    assert sum(r.weights.values()) == 0.25  # the rest stays in cash


def test_exposure_cap_scales_proportionally():
    r = apply_weight_risk({t: 0.25 for t in UNI}, UNI, rc(max_total_exposure=0.8, cash_buffer=0.0))
    assert sum(r.weights.values()) == pytest.approx(0.8)
    assert len(set(round(w, 9) for w in r.weights.values())) == 1  # proportional
    assert set(rules(r)) == {"exposure_cap"}


def test_cash_buffer_is_the_tighter_cap():
    r = apply_weight_risk({t: 0.25 for t in UNI}, UNI, rc(max_total_exposure=0.99, cash_buffer=0.2))
    assert sum(r.weights.values()) == pytest.approx(0.8)


def test_rules_apply_in_order():
    r = apply_weight_risk({"SPY": -0.5, "QQQ": 0.9, "FOO": 1.0}, UNI, rc())
    assert rules(r) == ["sanitize", "long_only", "position_cap"]


def test_weights_never_exceed_caps_for_wild_inputs():
    sig = {"SPY": 5.0, "QQQ": 3.0, "TLT": 2.0, "GLD": 9.0}
    r = apply_weight_risk(sig, UNI, rc())
    assert max(r.weights.values()) <= 0.25 + 1e-9
    assert sum(r.weights.values()) <= 0.95 + 1e-9


# ---- order stage ----

def o(t, side, n) -> Order:
    return Order(t, side, n, 0.0, 0.0)


ORDERS = [o("SPY", "sell", 1000.0), o("QQQ", "buy", 2000.0)]


def acct(equity=100_000.0, prior=100_000.0, positions=None) -> Account:
    return Account(equity=equity, cash=0.0, positions=positions or {"SPY": 5000.0}, prior_close_equity=prior)


def test_kill_switch_blocks_all_orders_sells_included():
    r = apply_order_risk(ORDERS, acct(), rc(kill_switch=True))
    assert r.approved == [] and len(r.blocked) == 2
    assert {a.rule for a in r.adjustments} == {"kill_switch"}


def test_no_breach_passes_everything_without_records():
    r = apply_order_risk(ORDERS, acct(equity=99_000.0), rc())
    assert r.approved == ORDERS and r.adjustments == []


def test_breach_blocks_buys_allows_sells_and_logs():
    r = apply_order_risk(ORDERS, acct(equity=96_000.0), rc())
    assert [x.ticker for x in r.approved] == ["SPY"]
    assert [x.ticker for x in r.blocked] == ["QQQ"]
    actions = [(a.rule, a.action) for a in r.adjustments]
    assert ("daily_loss_limit", "breach") in actions and ("daily_loss_limit", "blocked") in actions


def test_exactly_at_limit_is_a_breach():
    r = apply_order_risk(ORDERS, acct(equity=97_000.0), rc())
    assert any(a.action == "breach" for a in r.adjustments)


def test_reduce_only_clips_oversized_sell_and_blocks_sell_without_position():
    orders = [o("SPY", "sell", 9000.0), o("GLD", "sell", 500.0)]
    r = apply_order_risk(orders, acct(equity=90_000.0), rc())
    assert [(x.ticker, x.notional) for x in r.approved] == [("SPY", 5000.0)]
    assert [x.ticker for x in r.blocked] == ["GLD"]


def test_missing_account_is_recorded_as_skipped_not_passed_silently():
    r = apply_order_risk(ORDERS, None, rc())
    assert r.approved == ORDERS
    assert [(a.rule, a.action) for a in r.adjustments] == [("daily_loss_limit", "skipped")]


def test_missing_prior_close_is_skipped():
    r = apply_order_risk(ORDERS, Account(equity=1.0, cash=1.0, prior_close_equity=None), rc())
    assert r.adjustments[0].action == "skipped"


def test_order_stage_does_not_mutate_inputs():
    orders = list(ORDERS)
    apply_order_risk(orders, acct(equity=90_000.0), rc())
    assert orders == ORDERS
