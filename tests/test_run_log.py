"""Run log: schema, one-to-many writes, failed runs, no secrets."""

from __future__ import annotations

import json
import math
import sqlite3

import pytest

from tradingbot.broker import Fill
from tradingbot.config import load_config
from tradingbot.portfolio import Order
from tradingbot.risk import Adjustment
from tradingbot.run_log import RunLog, git_commit_hash


@pytest.fixture
def log():
    with RunLog(":memory:") as rl:
        yield rl


def one(log, sql, *args):
    return log.conn.execute(sql, args).fetchall()


def test_full_run_roundtrip(log):
    cfg = load_config().snapshot()
    rid = log.start_run("dry_run", cfg, git_commit="abc123")
    log.log_signals(rid, {"SPY": 0.2, "QQQ": math.nan}, "strategy")
    log.log_adjustments(rid, "weights", [Adjustment("position_cap", "adjusted", "trimmed", "SPY", 0.6, 0.25)])
    o = Order("SPY", "buy", 1000.0, 0.0, 0.1)
    log.log_orders(rid, "proposed", [o])
    log.log_orders(rid, "approved", [o])
    log.log_fills(rid, [Fill("SPY", "buy", 1000.0, "simulated")])
    log.finish_run(rid, "success", data_summary={"as_of": "2025-03-11"}, portfolio_value=100_000.0)

    run = one(log, "SELECT mode, status, failure_reason, git_commit, portfolio_value FROM runs")[0]
    assert run == ("dry_run", "success", None, "abc123", 100_000.0)
    assert one(log, "SELECT ticker, weight FROM signals ORDER BY ticker") == [("QQQ", None), ("SPY", 0.2)]
    assert one(log, "SELECT rule, action, ticker, before, after FROM adjustments") == [
        ("position_cap", "adjusted", "SPY", 0.6, 0.25)
    ]
    assert len(one(log, "SELECT * FROM orders")) == 2
    assert one(log, "SELECT status FROM fills") == [("simulated",)]
    assert json.loads(one(log, "SELECT data_summary FROM runs")[0][0]) == {"as_of": "2025-03-11"}


def test_failed_run_is_logged_with_reason(log):
    rid = log.start_run("dry_run", {}, git_commit="x")
    log.finish_run(rid, "failed", failure_reason="Data download failed")
    assert one(log, "SELECT status, failure_reason FROM runs") == [("failed", "Data download failed")]


def test_runs_get_distinct_ids(log):
    a, b = log.start_run("dry_run", {}), log.start_run("dry_run", {})
    assert a != b


def test_foreign_keys_enforced(log):
    with pytest.raises(sqlite3.IntegrityError):
        log.log_signals(999, {"SPY": 0.1}, "strategy")


def test_config_snapshot_has_no_secrets(log, monkeypatch):
    monkeypatch.setenv("ALPACA_API_KEY", "PKSECRETVALUE")
    rid = log.start_run("dry_run", load_config().snapshot())
    stored = one(log, "SELECT config_json FROM runs WHERE run_id=?", rid)[0][0]
    assert "PKSECRETVALUE" not in stored and "api_key" not in stored


def test_creates_parent_directory(tmp_path):
    db = tmp_path / "nested" / "runs.db"
    with RunLog(db) as rl:
        rl.start_run("dry_run", {})
    assert db.exists()


def test_git_commit_hash_falls_back(tmp_path):
    assert git_commit_hash(tmp_path) == "uncommitted"  # not a git repo
