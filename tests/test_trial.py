"""Recovery and scoring regressions. Synthetic broker, prices and temporary SQLite only."""
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
import json
import sqlite3
from threading import Event

from pydantic import SecretStr
import pytest

from tradingbot.broker import OrderState, SimulatedBroker, TransientRejection, UnknownSubmission
from tradingbot.config import Secrets
from tradingbot.pipeline import run
from tradingbot.portfolio import Account
from tradingbot.sessions import NY, trial_bounds
from tradingbot.trial import run_trial
from tradingbot.trial_store import TrialStore
from tests.test_pipeline import make_cfg, uptrend, uptrend_to

NOW = datetime(2025, 3, 12, 9, 45, tzinfo=NY)
KEYS = Secrets(api_key=SecretStr('PKFAKE'), secret_key=SecretStr('fake'), account_id=SecretStr('synthetic'))


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    import socket
    def deny(*args, **kwargs):
        raise AssertionError('Offline test attempted network')
    monkeypatch.setattr(socket.socket, 'connect', deny)
    monkeypatch.setattr(socket, 'create_connection', deny)


@pytest.fixture
def cfg(tmp_path):
    return make_cfg(execution={'dry_run': False}, logging={'db_path': str(tmp_path / 'trial.db')},
                    trial={'armed': True, 'name': 'test', 'start': NOW.date()})


class Paper:
    name = 'alpaca_paper'

    def __init__(self):
        self.cash = 100_000.
        self.positions = {}
        self.orders = {}
        self.posts = []
        self.applied = set()
        self.behavior = None
        self.lookup_missing = False
        self.close_missing = False
        self.prior = 100_000.
        self.is_open = True
        self.flows = []
        self.auth = []

    def authenticate(self, expected):
        self.auth.append(expected)
        assert expected == 'synthetic'
        return 'opaque-scope'

    def regular_session_open(self, now):
        return self.is_open

    def get_account(self):
        return Account(100_000., self.cash, dict(self.positions), self.prior, self.cash)

    def get_open_orders(self):
        return []

    def apply(self, order, cid):
        if cid not in self.applied:
            sign = 1 if order.side == 'buy' else -1
            self.cash -= sign * order.notional
            self.positions[order.ticker] = self.positions.get(order.ticker, 0) + sign * order.notional
            self.applied.add(cid)

    def submit_intent(self, order, cid):
        self.posts.append(cid)
        if self.behavior:
            response = self.behavior(order, cid)
            if response:
                if response.status == 'filled':
                    self.apply(order, cid)
                self.orders[cid] = (order, response)
                return response
        response = OrderState('filled', str(order.notional / 100), '100', 'fake-order')
        self.apply(order, cid)
        self.orders[cid] = (order, response)
        return response

    def lookup_order(self, cid):
        if self.lookup_missing:
            return None
        entry = self.orders.get(cid)
        if entry:
            order, response = entry
            if response.status in {'accepted', 'partially_filled'}:
                self.apply(order, cid)
                response = OrderState('filled', str(order.notional / 100), '100', 'fake-order')
                self.orders[cid] = (order, response)
            return response
        return None

    def closing_equities(self, start, end):
        from tradingbot.sessions import schedule
        days = schedule(start.date(), end.date())
        if self.close_missing:
            days = days.iloc[:-1]
        return {'timeframe': '1D', 'timestamp': [int(r.market_close.timestamp()) for _, r in days.iterrows()],
                'equity': [110_000.] * len(days)}

    def cash_flows(self, start, end):
        return self.flows


def tick(cfg, broker, now=NOW, **kw):
    return run_trial(cfg, KEYS, now=now, broker=broker, downloader=uptrend, **kw)


def rows(cfg, table):
    with sqlite3.connect(cfg.logging.db_path) as db:
        db.row_factory = sqlite3.Row
        return [dict(r) for r in db.execute('SELECT * FROM ' + table)]


def test_overlapping_runs_submit_one_batch(cfg):
    paper = Paper()
    entered, release = Event(), Event()
    def pause(order, cid):
        if len(paper.posts) == 1:
            entered.set()
            assert release.wait(10)
    paper.behavior = pause
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(tick, cfg, paper)
        assert entered.wait(10)
        assert tick(cfg, paper).status == 'busy'
        release.set()
        assert future.result().status == 'filled'
    assert len(paper.posts) == len(set(paper.posts)) == 8
    assert len(rows(cfg, 'trial_sessions')) == 1


def test_atomic_claim_independent_connections(cfg):
    def claim(_):
        store = TrialStore(cfg.logging.db_path, 'test', 'scope')
        try:
            store.claim('2025-03-12', '2025-03-11', NOW)
        finally:
            store.close()
    store = TrialStore(cfg.logging.db_path, 'test', 'scope')
    begin, cutoff, _ = trial_bounds(NOW.date())
    store.ensure_trial(begin, cutoff, 'config')
    store.close()
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(claim, range(2)))
    assert len(rows(cfg, 'trial_sessions')) == 1


def test_restart_after_broker_acceptance_does_not_replay(cfg):
    class Crash(BaseException):
        pass
    paper = Paper()
    def crash(order, cid):
        paper.orders[cid] = (order, OrderState('accepted'))
        raise Crash()
    paper.behavior = crash
    with pytest.raises(Crash):
        tick(cfg, paper)
    assert rows(cfg, 'trial_intents')[0]['state'] == 'submitting'
    assert rows(cfg, 'trials')[0]['initial_equity'] == 100_000
    paper.behavior = None
    assert tick(cfg, paper).status == 'filled'
    assert len(paper.posts) == len(set(paper.posts)) == 8


def test_logging_failure_after_acceptance_is_reconciled(cfg, monkeypatch):
    paper = Paper()
    original = TrialStore.state
    failed = False
    def fail(self, cid, state, now, observation=None, attempt=False):
        nonlocal failed
        if observation and not failed:
            failed = True
            raise sqlite3.OperationalError('synthetic full disk')
        return original(self, cid, state, now, observation, attempt)
    monkeypatch.setattr(TrialStore, 'state', fail)
    tick(cfg, paper)
    assert rows(cfg, 'trial_intents')[0]['state'] == 'submitting'
    assert tick(cfg, paper).status == 'filled'
    assert len(paper.posts) == 8


def test_ambiguous_timeout_and_404_halts_session(cfg):
    paper = Paper()
    def timeout(order, cid):
        raise UnknownSubmission('synthetic timeout')
    paper.behavior = timeout
    assert tick(cfg, paper).status == 'failed'
    assert rows(cfg, 'trial_intents')[0]['state'] == 'unknown'
    assert tick(cfg, paper).status == 'failed'
    assert len(paper.posts) == 1
    assert rows(cfg, 'trial_sessions')[0]['halted'] == 1


def test_timeout_found_by_client_id_is_not_reposted(cfg):
    paper = Paper()
    def timeout(order, cid):
        paper.orders[cid] = (order, OrderState('accepted'))
        raise UnknownSubmission('synthetic timeout')
    paper.behavior = timeout
    assert tick(cfg, paper).status == 'filled'
    assert len(paper.posts) == 8
    assert len(set(paper.posts)) == 8


def test_all_rejected_is_failure_and_never_replayed(cfg):
    paper = Paper()
    paper.behavior = lambda *_: OrderState('rejected')
    assert tick(cfg, paper).status == 'failed'
    assert rows(cfg, 'trial_sessions')[0]['status'] == 'rejected'
    tick(cfg, paper)
    assert len(paper.posts) == 8


def test_mixed_batch_does_not_replay_any_accepted_or_rejected_leg(cfg):
    paper = Paper()
    paper.behavior = lambda *_: OrderState('accepted' if len(paper.posts) % 2 else 'rejected')
    assert tick(cfg, paper).status == 'pending'
    assert tick(cfg, paper).status == 'failed'
    assert rows(cfg, 'trial_sessions')[0]['status'] == 'mixed'
    assert len(paper.posts) == 8
    assert sum(r['state'] == 'filled' for r in rows(cfg, 'trial_intents')) == 4


def test_only_confirmed_transient_is_retried_with_same_id(cfg):
    paper = Paper()
    def once(order, cid):
        if len(paper.posts) == 1:
            raise TransientRejection('synthetic rate limit')
    paper.behavior = once
    assert tick(cfg, paper).status == 'retrying'
    assert tick(cfg, paper).status == 'filled'
    assert paper.posts[0] == paper.posts[1]
    assert len(paper.posts) == 9


def test_simulated_and_dry_runs_do_not_claim_trial_sessions(cfg):
    legacy = make_cfg(execution={'dry_run': False}, logging={'db_path': cfg.logging.db_path})
    assert run(legacy, Secrets(), now=NOW, downloader=uptrend).status == 'success'
    dry = cfg.model_copy(update={'execution': cfg.execution.model_copy(update={'dry_run': True})})
    assert run(dry, Secrets(), now=NOW, downloader=uptrend).status == 'success'
    paper = Paper()
    assert tick(cfg, paper).status == 'filled'
    assert len(paper.posts) == 8


@pytest.mark.parametrize('end', ['2025-03-10', '2025-02-28'])
def test_missing_or_stale_previous_bar_blocks_submissions(cfg, end):
    paper = Paper()
    res = run_trial(cfg, KEYS, now=NOW, broker=paper, downloader=uptrend_to(end))
    assert res.status == 'retrying'
    assert paper.posts == []


def test_holiday_is_normal_and_never_submits(cfg):
    cfg = cfg.model_copy(update={'trial': cfg.trial.model_copy(update={'start': date(2025, 7, 1)})})
    paper = Paper()
    assert tick(cfg, paper, datetime(2025, 7, 4, 9, 45, tzinfo=NY)).status == 'holiday'
    assert paper.posts == []
    assert rows(cfg, 'trial_sessions') == []


def test_no_trade_and_kill_switch_are_distinct(cfg):
    paper = Paper()
    def flat(*args):
        prices = uptrend()
        prices.loc[:, :] = 100
        return prices
    result = run_trial(cfg, KEYS, now=NOW, broker=paper, downloader=flat)
    assert result.status == 'no_trade'
    assert rows(cfg, 'trial_sessions')[0]['decision'] == 'no_trade'
    assert not paper.posts


def test_missing_daily_loss_data_fails_closed(cfg):
    paper = Paper()
    paper.prior = None
    for _ in range(cfg.trial.max_attempts):
        result = tick(cfg, paper)
    assert result.status == 'failed'
    assert not paper.posts


def test_paper_authentication_and_source_required(cfg):
    assert run_trial(cfg, Secrets(), now=NOW, broker=Paper(), downloader=uptrend).status == 'failed'
    assert run_trial(cfg, KEYS, now=NOW, broker=SimulatedBroker(100000), downloader=uptrend).status == 'failed'


def test_clock_must_confirm_open_regular_market(cfg):
    paper = Paper()
    paper.is_open = False
    assert tick(cfg, paper).status == 'retrying'
    assert not paper.posts


def test_deadline_checked_between_submissions(cfg):
    paper = Paper()
    current = [NOW.replace(hour=10, minute=44, second=59)]
    def advance(*_):
        current[0] += timedelta(seconds=2)
    paper.behavior = advance
    run_trial(cfg, KEYS, clock=lambda: current[0], broker=paper, downloader=uptrend)
    assert len(paper.posts) == 1
    tick(cfg, paper, current[0])
    assert len(paper.posts) == 1


def test_trial_cutoff_never_posts_but_reconciles(cfg):
    paper = Paper()
    paper.behavior = lambda *_: OrderState('accepted')
    assert tick(cfg, paper).status == 'pending'
    cutoff = trial_bounds(cfg.trial.start)[1]
    tick(cfg, paper, cutoff + timedelta(hours=12))
    assert len(paper.posts) == 8
    assert all(r['state'] == 'filled' for r in rows(cfg, 'trial_intents'))


def test_last_eligible_session_and_final_pnl(cfg):
    paper = Paper()
    assert tick(cfg, paper).status == 'filled'
    paper.flows = [{'type': 'CSD', 'amount': '2000', 'time': (NOW + timedelta(days=1)).isoformat()}]
    _, cutoff, days = trial_bounds(cfg.trial.start)
    assert cutoff == datetime(2025, 4, 16, tzinfo=NY)
    assert days.index[-1].date() == date(2025, 4, 15)
    assert tick(cfg, paper, cutoff + timedelta(hours=12)).status == 'finished'
    report = json.loads(rows(cfg, 'trial_reports')[0]['body'])
    assert report['paper_pnl_dollars'] == '8000.00'
    assert report['paper_pnl_percent'] == '8.0000'
    assert report['ending_equity'] == 110000
    assert report['starting_equity'] == 100000
    assert 'MISSED_OR_UNRESOLVED_SESSIONS' in report['flags']
    assert len(report['fills']) == 8
    assert all(r['filled_qty'] != '0' and r['average_fill_price'] == '100' for r in report['fills'])
    artifact = cfg.logging.resolved_db_path.parent / 'test-artifacts/final-report.md'
    assert artifact.exists()
    assert 'synthetic' not in artifact.read_text()


def test_missing_final_valuation_is_flagged_and_recovers(cfg):
    paper = Paper()
    tick(cfg, paper)
    paper.close_missing = True
    cutoff = trial_bounds(cfg.trial.start)[1]
    assert tick(cfg, paper, cutoff).status == 'failed'
    report = json.loads(rows(cfg, 'trial_reports')[0]['body'])
    assert report['paper_pnl_dollars'] is None
    assert 'MISSING_FINAL_CLOSING_EQUITY' in report['flags']
    paper.close_missing = False
    assert tick(cfg, paper, cutoff).status == 'finished'
    assert rows(cfg, 'trial_reports')[0]['complete'] == 1


def test_legacy_database_is_preserved_when_trial_tables_added(cfg):
    with sqlite3.connect(cfg.logging.db_path) as db:
        db.execute('CREATE TABLE runs(run_id INTEGER PRIMARY KEY, timestamp TEXT, mode TEXT, status TEXT, '
                   'failure_reason TEXT,config_json TEXT,git_commit TEXT,data_summary TEXT,portfolio_value REAL)')
        db.execute("INSERT INTO runs VALUES(1,'t','dry_run','success',NULL,'{}','old',NULL,123)")
    assert tick(cfg, Paper()).status == 'filled'
    assert rows(cfg, 'runs')[0]['git_commit'] == 'old'
    assert rows(cfg, 'runs')[0]['portfolio_value'] == 123


def test_partial_fill_is_recorded_then_reconciled(cfg):
    paper = Paper()
    paper.behavior = lambda *_: OrderState('partially_filled', '1', '100', 'fake-order')
    assert tick(cfg, paper).status == 'pending'
    assert all(r['state'] == 'partially_filled' and r['filled_qty'] == '1' for r in rows(cfg, 'trial_intents'))
    assert tick(cfg, paper).status == 'filled'
    assert len(paper.posts) == 8
    events = rows(cfg, 'trial_order_events')
    assert any(r['state'] == 'partially_filled' and r['filled_qty'] == '1' for r in events)


def test_confirmed_transient_retries_are_bounded(cfg):
    paper = Paper()
    def limited(*_):
        raise TransientRejection('synthetic rate limit')
    paper.behavior = limited
    for _ in range(5):
        tick(cfg, paper)
    assert paper.posts.count(paper.posts[0]) == cfg.trial.max_attempts
    assert rows(cfg, 'trial_intents')[0]['state'] == 'rejected'


def test_nonfinite_signal_prices_are_rejected(cfg):
    import numpy as np
    paper = Paper()
    def invalid(*_):
        prices = uptrend()
        prices.iloc[-2, 0] = np.inf
        return prices
    assert run_trial(cfg, KEYS, now=NOW, broker=paper, downloader=invalid).status == 'retrying'
    assert paper.posts == []


def test_missing_cash_flow_data_never_invents_pnl(cfg):
    paper = Paper()
    tick(cfg, paper)
    def broken(*_):
        raise RuntimeError('synthetic unavailable')
    paper.cash_flows = broken
    cutoff = trial_bounds(cfg.trial.start)[1]
    assert tick(cfg, paper, cutoff).status == 'failed'
    report = json.loads(rows(cfg, 'trial_reports')[0]['body'])
    assert report['paper_pnl_dollars'] is None
    assert 'EXTERNAL_CASH_FLOWS_UNVERIFIED' in report['flags']


def test_baseline_and_complete_plan_exist_before_first_post(cfg):
    paper = Paper()
    def check_plan(order, cid):
        assert len(rows(cfg, 'trial_intents')) == 8
        trial = rows(cfg, 'trials')[0]
        assert trial['initial_equity'] == 100000
        assert trial['initial_at']
        assert any(r['client_id'] == cid and r['state'] == 'submitting' for r in rows(cfg, 'trial_intents'))
    paper.behavior = check_plan
    assert tick(cfg, paper).status == 'filled'


def test_late_baseline_cannot_be_reported_as_full_trial_pnl(cfg):
    paper = Paper()
    assert tick(cfg, paper, NOW + timedelta(days=1)).status == 'filled'
    cutoff = trial_bounds(cfg.trial.start)[1]
    assert tick(cfg, paper, cutoff).status == 'failed'
    report = json.loads(rows(cfg, 'trial_reports')[0]['body'])
    assert 'LATE_STARTING_EQUITY' in report['flags']
    assert report['paper_pnl_dollars'] is None
