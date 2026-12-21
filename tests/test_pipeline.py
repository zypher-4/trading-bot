"""End-to-end pipeline with synthetic data, an in-memory log, and no network."""

from __future__ import annotations

from datetime import datetime, timezone

import numpy as np
import pandas as pd
import pytest
import yaml
from pydantic import SecretStr

from tradingbot.broker import AlpacaBroker, OpenOrder, SimulatedBroker
from tradingbot.config import DEFAULT_CONFIG_PATH, AppConfig, Secrets
from tradingbot.pipeline import run
from tradingbot.portfolio import Account
from tradingbot.run_log import RunLog

from tests.test_broker import FakeClient
from tests.test_data import _nyse

NOW = datetime(2025, 3, 12, 21, 0, tzinfo=timezone.utc)  # after the close
RAW = yaml.safe_load(DEFAULT_CONFIG_PATH.read_text())
NO_KEYS = Secrets()


def make_cfg(**overrides) -> AppConfig:
    raw = yaml.safe_load(DEFAULT_CONFIG_PATH.read_text())
    for section, values in overrides.items():
        raw[section] = {**raw.get(section, {}), **values}
    return AppConfig.model_validate(raw)


def uptrend_to(end: str = "2025-03-12"):
    def make(*_) -> pd.DataFrame:
        idx = pd.DatetimeIndex(_nyse().valid_days("2024-11-01", end)).tz_localize(None).normalize()
        base = np.linspace(100, 130, len(idx))
        return pd.DataFrame({t: base for t in RAW["universe"]}, index=idx)

    return make


uptrend = uptrend_to()
NEXT_DAY = datetime(2025, 3, 13, 21, 0, tzinfo=timezone.utc)  # after the close, one session later


class StubBroker:
    name = "stub"

    def __init__(self, account: Account, open_orders=None, submit_error: Exception | None = None):
        self.account = account
        self.open_orders = open_orders or []
        self.submit_error = submit_error
        self.submitted: list = []
        self.open_order_calls = 0

    def get_account(self):
        return self.account

    def get_open_orders(self):
        self.open_order_calls += 1
        if isinstance(self.open_orders, Exception):
            raise self.open_orders
        return list(self.open_orders)

    def submit_orders(self, orders):
        if self.submit_error:
            raise self.submit_error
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


def test_rebalance_is_a_no_op_after_first_fills(log):
    """Weight-level idempotency, separate from the per-date guard (fresh log so the guard is not hit)."""
    cfg = make_cfg(execution={"dry_run": False})
    broker = SimulatedBroker(100_000.0)
    run(cfg, NO_KEYS, now=NOW, downloader=uptrend, broker=broker, log=log)
    with RunLog(":memory:") as fresh:
        again = run(cfg, NO_KEYS, now=NOW, downloader=uptrend, broker=broker, log=fresh)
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


# ---- idempotency: one paper trade per completed data date ----

PAPER = {"execution": {"dry_run": False}}
FLAT = Account(100_000.0, 100_000.0, {}, 100_000.0)


def test_second_paper_run_for_same_data_date_is_skipped(log):
    cfg = make_cfg(**PAPER)
    broker = StubBroker(FLAT)
    first = run(cfg, NO_KEYS, now=NOW, downloader=uptrend, broker=broker, log=log)
    assert first.status == "success" and len(broker.submitted) == 8

    second = run(cfg, NO_KEYS, now=NOW, downloader=uptrend, broker=broker, log=log)
    assert second.status == "skipped"
    assert second.note == f"already traded for 2025-03-12 (run {first.run_id})"
    assert len(broker.submitted) == 8  # nothing more was sent
    assert second.proposed == [] and second.fills == []
    assert q(log, "SELECT status, note, data_date FROM runs WHERE run_id=?", second.run_id) == [
        ("skipped", second.note, "2025-03-12")
    ]
    assert q(log, "SELECT COUNT(*) FROM orders WHERE run_id=?", second.run_id) == [(0,)]


def test_new_data_date_trades_again(log):
    cfg = make_cfg(**PAPER)
    broker = StubBroker(FLAT)
    run(cfg, NO_KEYS, now=NOW, downloader=uptrend, broker=broker, log=log)
    nxt = run(cfg, NO_KEYS, now=NEXT_DAY, downloader=uptrend_to("2025-03-13"), broker=broker, log=log)
    assert nxt.status == "success" and nxt.as_of.isoformat() == "2025-03-13"


def test_dry_run_never_blocked_by_a_prior_paper_trade(log):
    broker = StubBroker(FLAT)
    run(make_cfg(**PAPER), NO_KEYS, now=NOW, downloader=uptrend, broker=broker, log=log)
    calls_before = broker.open_order_calls
    dry = run(make_cfg(), NO_KEYS, now=NOW, downloader=uptrend, broker=broker, log=log)
    assert dry.status == "success" and dry.mode == "dry_run"
    assert broker.open_order_calls == calls_before  # dry runs do not even query open orders


def test_dry_run_does_not_count_as_a_trade(log):
    broker = StubBroker(FLAT)
    run(make_cfg(), NO_KEYS, now=NOW, downloader=uptrend, broker=broker, log=log)
    paper = run(make_cfg(**PAPER), NO_KEYS, now=NOW, downloader=uptrend, broker=broker, log=log)
    assert paper.status == "success" and len(broker.submitted) == 8


def test_failed_paper_run_does_not_block_a_retry(log):
    cfg = make_cfg(**PAPER)
    broker = StubBroker(FLAT, submit_error=ConnectionError("alpaca down"))
    failed = run(cfg, NO_KEYS, now=NOW, downloader=uptrend, broker=broker, log=log)
    assert failed.status == "failed"
    assert q(log, "SELECT data_date FROM runs WHERE run_id=?", failed.run_id) == [("2025-03-12",)]
    broker.submit_error = None
    retry = run(cfg, NO_KEYS, now=NOW, downloader=uptrend, broker=broker, log=log)
    assert retry.status == "success" and len(broker.submitted) == 8


def test_open_orders_pending_skips_and_lists_them(log):
    pending = [OpenOrder("SPY", "buy", 1000.0, "accepted", "id1"), OpenOrder("TLT", "sell", None, "new", "id2")]
    broker = StubBroker(FLAT, open_orders=pending)
    res = run(make_cfg(**PAPER), NO_KEYS, now=NOW, downloader=uptrend, broker=broker, log=log)
    assert res.status == "skipped" and res.open_orders == pending
    assert res.note == "open orders pending: SPY buy $1,000.00 (accepted); TLT sell qty order (new)"
    assert broker.submitted == []
    assert q(log, "SELECT status, note FROM runs") == [("skipped", res.note)]


def test_skipped_run_does_not_block_once_open_orders_clear(log):
    cfg = make_cfg(**PAPER)
    broker = StubBroker(FLAT, open_orders=[OpenOrder("SPY", "buy", 5.0, "new")])
    assert run(cfg, NO_KEYS, now=NOW, downloader=uptrend, broker=broker, log=log).status == "skipped"
    broker.open_orders = []
    assert run(cfg, NO_KEYS, now=NOW, downloader=uptrend, broker=broker, log=log).status == "success"


def test_dry_run_ignores_open_orders(log):
    broker = StubBroker(FLAT, open_orders=[OpenOrder("SPY", "buy", 5.0, "new")])
    res = run(make_cfg(), NO_KEYS, now=NOW, downloader=uptrend, broker=broker, log=log)
    assert res.status == "success" and broker.open_order_calls == 0


def test_open_order_lookup_failure_fails_closed(log):
    broker = StubBroker(FLAT, open_orders=ConnectionError("timeout"))
    res = run(make_cfg(**PAPER), NO_KEYS, now=NOW, downloader=uptrend, broker=broker, log=log)
    assert res.status == "failed" and "timeout" in res.failure_reason
    assert broker.submitted == []


# ---- account source ----

def test_account_source_simulated_is_reported_and_logged(log):
    res = run(make_cfg(), NO_KEYS, now=NOW, downloader=uptrend, broker=SimulatedBroker(100_000.0), log=log)
    assert res.account_source == "simulated"
    assert q(log, "SELECT account_source FROM runs") == [("simulated",)]


def test_account_source_alpaca_paper_is_reported_and_logged(log):
    keys = Secrets(api_key=SecretStr("PKTEST"), secret_key=SecretStr("s"))
    broker = AlpacaBroker(make_cfg().broker, keys, client_factory=FakeClient)
    res = run(make_cfg(), keys, now=NOW, downloader=uptrend, broker=broker, log=log)
    assert res.status == "success" and res.account_source == "alpaca_paper"
    assert q(log, "SELECT account_source FROM runs") == [("alpaca_paper",)]


def test_account_source_recorded_on_failed_and_skipped_runs(log):
    failed = run(make_cfg(data={"max_retries": 1}), NO_KEYS, now=NOW,
                 downloader=lambda *_: (_ for _ in ()).throw(ConnectionError("x")),
                 broker=SimulatedBroker(1.0), log=log)
    assert failed.status == "failed" and failed.account_source == "simulated"
    assert q(log, "SELECT account_source FROM runs WHERE run_id=?", failed.run_id) == [("simulated",)]


def test_cli_summary_shows_account_source_and_skip_reason(monkeypatch, capsys):
    import tradingbot.__main__ as cli
    from tradingbot.pipeline import RunResult

    monkeypatch.setattr(cli, "load_secrets", lambda: NO_KEYS)
    for result, expected in [
        (RunResult(1, "dry_run", "success", account_source="simulated", portfolio_value=1.0), "account: simulated"),
        (RunResult(2, "paper", "skipped", note="already traded for 2025-03-12 (run 1)",
                   account_source="alpaca_paper"), "account: alpaca_paper"),
    ]:
        monkeypatch.setattr(cli, "run", lambda *a, _r=result, **k: _r)
        assert cli.main([]) == 0
        out = capsys.readouterr().out
        assert expected in out
    assert "already traded for 2025-03-12" in out
