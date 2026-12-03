"""End-to-end pipeline with synthetic data, an in-memory log, and no network."""

from __future__ import annotations

from datetime import datetime, timezone

import numpy as np
import pandas as pd
import pytest
import yaml
from pydantic import SecretStr

from tradingbot.broker import SimulatedBroker
from tradingbot.config import DEFAULT_CONFIG_PATH, AppConfig, Secrets
from tradingbot.pipeline import run
from tradingbot.portfolio import Account
from tradingbot.run_log import RunLog

from tests.test_data import _nyse

NOW = datetime(2025, 3, 12, 21, 0, tzinfo=timezone.utc)  # after the close
RAW = yaml.safe_load(DEFAULT_CONFIG_PATH.read_text())
NO_KEYS = Secrets()


def make_cfg(**overrides) -> AppConfig:
    raw = yaml.safe_load(DEFAULT_CONFIG_PATH.read_text())
    for section, values in overrides.items():
        raw[section] = {**raw.get(section, {}), **values}
    return AppConfig.model_validate(raw)


def uptrend(*_) -> pd.DataFrame:
    idx = pd.DatetimeIndex(_nyse().valid_days("2024-11-01", "2025-03-12")).tz_localize(None).normalize()
    base = np.linspace(100, 130, len(idx))
    return pd.DataFrame({t: base for t in RAW["universe"]}, index=idx)


class StubBroker:
    name = "stub"

    def __init__(self, account: Account):
        self.account = account
        self.submitted: list = []

    def get_account(self):
        return self.account

    def submit_orders(self, orders):
        self.submitted.extend(orders)
        return []


@pytest.fixture
def log():
    with RunLog(":memory:") as rl:
        yield rl


def q(log, sql, *a):
    return log.conn.execute(sql, a).fetchall()


def test_dry_run_logs_everything_and_sends_nothing(log):
    broker = SimulatedBroker(100_000.0)
    res = run(make_cfg(), NO_KEYS, now=NOW, downloader=uptrend, broker=broker, log=log)
    assert res.status == "success" and res.mode == "dry_run"
    assert len(res.approved) == 8 and all(o.side == "buy" for o in res.approved)
    assert broker.get_account().cash == 100_000.0  # untouched
    assert res.fills == [] and q(log, "SELECT COUNT(*) FROM fills") == [(0,)]
    assert q(log, "SELECT COUNT(*) FROM orders WHERE stage='proposed'") == [(8,)]
    assert q(log, "SELECT stage FROM signals GROUP BY stage ORDER BY stage") == [("risk",), ("strategy",)]
    assert q(log, "SELECT status, portfolio_value FROM runs") == [("success", 100_000.0)]
    # 8 x 12.5% = 100% exceeds the 95% exposure cap, so each slot is scaled to 11.875%
    assert {o.notional for o in res.approved} == {11_875.0}
    assert q(log, "SELECT COUNT(*) FROM adjustments WHERE rule='exposure_cap'") == [(8,)]


def test_paper_mode_submits_approved_orders_and_logs_fills(log):
    broker = SimulatedBroker(100_000.0)
    res = run(make_cfg(execution={"dry_run": False}), NO_KEYS, now=NOW, downloader=uptrend, broker=broker, log=log)
    assert res.mode == "paper" and len(res.fills) == 8
    assert q(log, "SELECT COUNT(*) FROM fills WHERE status='simulated'") == [(8,)]
    assert broker.get_account().cash == pytest.approx(5_000.0)  # the 5% cash buffer


def test_second_run_is_idempotent_after_first_fills(log):
    cfg = make_cfg(execution={"dry_run": False})
    broker = SimulatedBroker(100_000.0)
    run(cfg, NO_KEYS, now=NOW, downloader=uptrend, broker=broker, log=log)
    again = run(cfg, NO_KEYS, now=NOW, downloader=uptrend, broker=broker, log=log)
    assert again.status == "success" and again.approved == []


def test_data_failure_is_logged_and_no_orders_are_produced(log):
    def broken(*_):
        raise ConnectionError("network down")

    broker = StubBroker(Account(100_000.0, 100_000.0))
    cfg = make_cfg(data={"max_retries": 1})
    res = run(cfg, NO_KEYS, now=NOW, downloader=broken, broker=broker, log=log)
    assert res.status == "failed" and "DataError" in res.failure_reason
    assert res.proposed == [] and broker.submitted == []
    assert q(log, "SELECT status FROM runs") == [("failed",)]
    assert q(log, "SELECT COUNT(*) FROM orders") == [(0,)]


def test_partial_data_fails_clean(log):
    partial = lambda *_: uptrend().drop(columns=["GLD"])  # noqa: E731
    res = run(make_cfg(data={"max_retries": 1}), NO_KEYS, now=NOW, downloader=partial,
              broker=StubBroker(Account(1e5, 1e5)), log=log)
    assert res.status == "failed" and "GLD" in res.failure_reason


def test_kill_switch_sends_nothing_even_when_not_dry_run(log):
    broker = StubBroker(Account(100_000.0, 100_000.0, {"SPY": 20_000.0}, 100_000.0))
    res = run(make_cfg(execution={"dry_run": False}, risk={"kill_switch": True}), NO_KEYS,
              now=NOW, downloader=uptrend, broker=broker, log=log)
    assert res.status == "success" and res.approved == [] and broker.submitted == []
    assert all(w == 0 for w in res.weights.values())
    assert q(log, "SELECT COUNT(*) FROM adjustments WHERE rule='kill_switch'")[0][0] > 0


def test_daily_loss_breach_blocks_buys_and_allows_sells(log):
    acct = Account(equity=95_000.0, cash=50_000.0, positions={"XLE": 45_000.0}, prior_close_equity=100_000.0)
    broker = StubBroker(acct)

    def energy_down(*_):
        df = uptrend()
        df["XLE"] = np.linspace(130, 100, len(df))  # below its average: target 0 -> sell
        return df

    res = run(make_cfg(execution={"dry_run": False}), NO_KEYS, now=NOW, downloader=energy_down, broker=broker, log=log)
    assert [o.side for o in broker.submitted] == ["sell"] and broker.submitted[0].ticker == "XLE"
    assert len(res.blocked) == 7 and all(o.side == "buy" for o in res.blocked)
    assert q(log, "SELECT COUNT(*) FROM adjustments WHERE rule='daily_loss_limit' AND action='breach'") == [(1,)]


def test_live_looking_key_fails_before_anything_happens(log):
    bad = Secrets(api_key=SecretStr("AKLIVE"), secret_key=SecretStr("x"))
    fetched = []
    res = run(make_cfg(), bad, now=NOW, downloader=lambda *a: fetched.append(1), log=log)
    assert res.status == "failed" and "BrokerSafetyError" in res.failure_reason
    assert fetched == []  # no data was even requested
    assert "AKLIVE" not in res.failure_reason


def test_cli_returns_nonzero_on_bad_config(tmp_path, capsys):
    from tradingbot.__main__ import main

    bad = tmp_path / "c.yaml"
    bad.write_text("nonsense: 1\n")
    assert main(["--config", str(bad)]) == 2
