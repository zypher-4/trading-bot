"""Independent risk layer. Pure functions: inputs in, results plus adjustment records out.

The layer has the final word. Every change is recorded with a rule name and a human-readable
reason. It knows nothing about strategies.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Literal

from tradingbot.config import RiskConfig
from tradingbot.portfolio import Account, Order

_EPS = 1e-12

Action = Literal["adjusted", "blocked", "skipped", "breach"]


@dataclass(frozen=True)
class Adjustment:
    rule: str
    action: Action
    reason: str
    ticker: str | None = None
    before: float | None = None
    after: float | None = None


@dataclass(frozen=True)
class WeightResult:
    weights: dict[str, float]  # every universe ticker, zeros included
    adjustments: list[Adjustment] = field(default_factory=list)


@dataclass(frozen=True)
class OrderResult:
    approved: list[Order]
    blocked: list[Order]
    adjustments: list[Adjustment] = field(default_factory=list)


def apply_weight_risk(
    signals: dict[str, float], universe: list[str], cfg: RiskConfig
) -> WeightResult:
    """Weight stage: kill switch, sanitize, long only, position cap, exposure cap (in that order)."""
    adj: list[Adjustment] = []

    # 1. Kill switch
    if cfg.kill_switch:
        for t, w in signals.items():
            if t in universe and _num(w) != 0:
                adj.append(Adjustment("kill_switch", "adjusted", "Kill switch is on: target set to 0.", t, _num(w), 0.0))
        adj.append(Adjustment("kill_switch", "blocked", "Kill switch is on: all targets zeroed, no orders will be sent."))
        return WeightResult({t: 0.0 for t in universe}, adj)

    # 2. Sanitize
    weights = {t: 0.0 for t in universe}
    for t, raw in signals.items():
        if t not in weights:
            adj.append(Adjustment("sanitize", "adjusted", f"{t} is not in the universe: dropped.", t, _num(raw), None))
            continue
        w = _num(raw)
        if not math.isfinite(w):
            adj.append(Adjustment("sanitize", "adjusted", f"Non-finite weight ({raw!r}) turned into 0.", t, None, 0.0))
            w = 0.0
        weights[t] = w

    # 3. Long only
    if cfg.long_only:
        for t, w in weights.items():
            if w < 0:
                adj.append(Adjustment("long_only", "adjusted", "Negative weight clipped to 0 (long only).", t, w, 0.0))
                weights[t] = 0.0

    # 4. Position cap (on absolute weight; trimmed weight stays in cash)
    cap = cfg.max_position_weight
    for t, w in weights.items():
        if abs(w) > cap + _EPS:
            new = math.copysign(cap, w)
            adj.append(Adjustment("position_cap", "adjusted", f"Weight clipped to max_position_weight {cap:.2%}.", t, w, new))
            weights[t] = new

    # 5. Exposure cap (proportional scale-down of everything)
    limit = cfg.effective_exposure_cap
    total = sum(abs(w) for w in weights.values())
    if total > limit + _EPS:
        scale = limit / total
        for t, w in weights.items():
            if w != 0:
                adj.append(Adjustment(
                    "exposure_cap", "adjusted",
                    f"Total exposure {total:.2%} exceeds cap {limit:.2%}: scaled by {scale:.4f}.",
                    t, w, w * scale,
                ))
                weights[t] = w * scale

    return WeightResult(weights, adj)


def apply_order_risk(
    orders: list[Order], account: Account | None, cfg: RiskConfig
) -> OrderResult:
    """Order stage: kill switch, then the daily loss limit (reduce-only mode on breach)."""
    adj: list[Adjustment] = []

    # 1. Kill switch
    if cfg.kill_switch:
        for o in orders:
            adj.append(Adjustment("kill_switch", "blocked", "Kill switch is on: order blocked.", o.ticker, o.notional, 0.0))
        return OrderResult([], list(orders), adj)

    # 2. Daily loss limit
    prior = account.prior_close_equity if account else None
    if account is None or prior is None or prior <= 0 or not math.isfinite(account.equity):
        adj.append(Adjustment(
            "daily_loss_limit", "skipped",
            "Check skipped: no account equity or prior-close equity available.",
        ))
        return OrderResult(list(orders), [], adj)

    pnl = account.equity / prior - 1.0
    if pnl > -cfg.daily_loss_limit:
        return OrderResult(list(orders), [], adj)

    adj.append(Adjustment(
        "daily_loss_limit", "breach",
        f"Daily P&L {pnl:.2%} breached the limit of -{cfg.daily_loss_limit:.2%}: reduce-only mode.",
        before=pnl, after=-cfg.daily_loss_limit,
    ))
    approved: list[Order] = []
    blocked: list[Order] = []
    for o in orders:
        if o.side == "buy":
            blocked.append(o)
            adj.append(Adjustment("daily_loss_limit", "blocked", "Reduce-only mode: buys are blocked.", o.ticker, o.notional, 0.0))
            continue
        held = account.positions.get(o.ticker, 0.0)
        if held <= 0:
            blocked.append(o)
            adj.append(Adjustment("daily_loss_limit", "blocked", "Reduce-only mode: sell would not reduce exposure (no position).", o.ticker, o.notional, 0.0))
        elif o.notional > held + 0.005:
            clipped = Order(o.ticker, o.side, round(held, 2), o.current_weight, o.target_weight)
            approved.append(clipped)
            adj.append(Adjustment("daily_loss_limit", "adjusted", "Reduce-only mode: sell clipped to the position size.", o.ticker, o.notional, clipped.notional))
        else:
            approved.append(o)
    return OrderResult(approved, blocked, adj)


def _num(x: object) -> float:
    try:
        return float(x)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return math.nan
