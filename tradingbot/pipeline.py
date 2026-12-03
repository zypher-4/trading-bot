"""Orchestrates one run. Holds no business logic: each stage is another module.

data -> strategy -> risk (weights) -> portfolio -> risk (orders) -> broker / dry-run,
with every stage written to the run log. Any failure is logged and no orders are sent.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date, datetime

from tradingbot.broker import Broker, Fill, create_broker
from tradingbot.config import AppConfig, Secrets
from tradingbot.data import Downloader, MarketData, fetch_market_data
from tradingbot.portfolio import Order, build_orders
from tradingbot.risk import apply_order_risk, apply_weight_risk
from tradingbot.run_log import RunLog
from tradingbot.strategies.loader import load_strategy

logger = logging.getLogger(__name__)


@dataclass
class RunResult:
    run_id: int
    mode: str
    status: str  # "success" or "failed"
    failure_reason: str | None = None
    as_of: date | None = None
    weights: dict[str, float] = field(default_factory=dict)
    proposed: list[Order] = field(default_factory=list)
    approved: list[Order] = field(default_factory=list)
    blocked: list[Order] = field(default_factory=list)
    fills: list[Fill] = field(default_factory=list)
    portfolio_value: float | None = None


def run(
    cfg: AppConfig,
    secrets: Secrets,
    *,
    now: datetime | None = None,
    downloader: Downloader | None = None,
    broker: Broker | None = None,
    log: RunLog | None = None,
) -> RunResult:
    """Execute one run. Never raises for a pipeline failure: it is logged and returned."""
    dry_run = cfg.execution.dry_run
    mode = "dry_run" if dry_run else "paper"
    owns_log = log is None
    log = log or RunLog(cfg.logging.resolved_db_path)
    run_id = log.start_run(mode, cfg.snapshot())
    result = RunResult(run_id=run_id, mode=mode, status="failed")
    market_data: MarketData | None = None
    try:
        # Safety first: the broker guard fails before any data is fetched.
        broker = broker or create_broker(cfg.broker, secrets)

        market_data = fetch_market_data(cfg.universe, cfg.data, now=now, downloader=downloader)
        result.as_of = market_data.as_of

        signals = load_strategy(cfg.strategy).generate_signals(market_data)
        log.log_signals(run_id, signals, "strategy")

        weight_result = apply_weight_risk(signals, cfg.universe, cfg.risk)
        result.weights = weight_result.weights
        log.log_adjustments(run_id, "weights", weight_result.adjustments)
        log.log_signals(run_id, weight_result.weights, "risk")

        account = broker.get_account()
        result.portfolio_value = account.equity

        result.proposed = build_orders(weight_result.weights, account, cfg.orders)
        log.log_orders(run_id, "proposed", result.proposed)

        order_result = apply_order_risk(result.proposed, account, cfg.risk)
        result.approved, result.blocked = order_result.approved, order_result.blocked
        log.log_adjustments(run_id, "orders", order_result.adjustments)
        log.log_orders(run_id, "approved", result.approved)
        log.log_orders(run_id, "blocked", result.blocked)

        if dry_run:
            logger.info("Dry run: %d orders approved, none sent.", len(result.approved))
        else:
            result.fills = broker.submit_orders(result.approved)
            log.log_fills(run_id, result.fills)

        result.status = "success"
    except Exception as exc:
        result.status = "failed"
        result.failure_reason = f"{type(exc).__name__}: {exc}"
        logger.error("Run %d failed: %s", run_id, result.failure_reason)
    finally:
        log.finish_run(
            run_id,
            result.status,
            failure_reason=result.failure_reason,
            data_summary=market_data.summary() if market_data else None,
            portfolio_value=result.portfolio_value,
        )
        if owns_log:
            log.close()
    return result
