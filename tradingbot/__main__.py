"""CLI: ``python -m tradingbot`` runs the pipeline once. Dry run unless config.yaml says otherwise."""

from __future__ import annotations

import argparse
import logging
import sys

from tradingbot.config import DEFAULT_CONFIG_PATH, ConfigError, load_config, load_secrets
from tradingbot.pipeline import run


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="tradingbot", description="Run the daily paper trading pipeline once.")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG_PATH), help="path to config.yaml")
    args = parser.parse_args(argv)

    try:
        cfg = load_config(args.config)
    except ConfigError as exc:
        print(f"Config error: {exc}", file=sys.stderr)
        return 2
    logging.basicConfig(level=cfg.logging.level, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    result = run(cfg, load_secrets())

    print(f"Run {result.run_id} [{result.mode}]: {result.status.upper()}")
    if result.status == "failed":
        print(f"  reason: {result.failure_reason}")
        return 1
    print(f"  data as of {result.as_of}, portfolio value ${result.portfolio_value:,.2f}")
    print(f"  proposed {len(result.proposed)}, approved {len(result.approved)}, blocked {len(result.blocked)}")
    for o in result.approved:
        action = "WOULD " if result.mode == "dry_run" else ""
        print(f"  {action}{o.side.upper()} {o.ticker} ${o.notional:,.2f}")
    for f in result.fills:
        print(f"  fill: {f.side} {f.ticker} ${f.notional:,.2f} -> {f.status}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
