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


def test_find_traded_run_counts_only_successful_paper_runs(log):
    def finish(mode, status, date="2025-03-12"):
        rid = log.start_run(mode, {})
        log.finish_run(rid, status, data_date=date)
        return rid

    assert log.find_traded_run("2025-03-12") is None
    finish("dry_run", "success")
    finish("paper", "failed")
    finish("paper", "skipped")
    finish("paper", "success", date="2025-03-11")
    assert log.find_traded_run("2025-03-12") is None
    paper = finish("paper", "success")
    assert log.find_traded_run("2025-03-12") == paper
    assert log.find_traded_run("2025-03-11") is not None


def test_old_database_without_new_columns_is_migrated(tmp_path):
    db = tmp_path / "old.db"
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE runs (run_id INTEGER PRIMARY KEY AUTOINCREMENT, timestamp TEXT NOT NULL, mode TEXT NOT NULL, "
        "status TEXT NOT NULL, failure_reason TEXT, config_json TEXT NOT NULL, git_commit TEXT NOT NULL, "
        "data_summary TEXT, portfolio_value REAL)"
    )
    conn.execute("INSERT INTO runs (timestamp, mode, status, config_json, git_commit) VALUES ('t','dry_run','success','{}','x')")
    conn.commit()
    conn.close()
    with RunLog(db) as rl:
        cols = {r[1] for r in rl.conn.execute("PRAGMA table_info(runs)")}
        assert {"data_date", "note", "account_source"} <= cols
        assert rl.conn.execute("SELECT COUNT(*) FROM runs").fetchone() == (1,)  # old rows kept
        rid = rl.start_run("paper", {})
        rl.finish_run(rid, "success", data_date="2025-03-12", account_source="simulated")
        assert rl.find_traded_run("2025-03-12") == rid
