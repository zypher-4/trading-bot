from datetime import date, datetime, timedelta
import json
import sqlite3

from pydantic import SecretStr
import pytest

from tradingbot.broker import OrderState
from tradingbot.config import Secrets
from tradingbot.monitor import check
from tradingbot.paper_verify import verify_paper
from tradingbot.sessions import NY, submission_window, trial_bounds
from tradingbot.trial import run_trial
from tests.test_pipeline import make_cfg, uptrend
from tests.test_trial import Paper, KEYS, NOW, rows, cfg


@pytest.mark.parametrize('stamp, expected', [
    ('2025-03-12T09:44:59', False), ('2025-03-12T09:45:00', True),
    ('2025-03-12T10:44:59', True), ('2025-03-12T10:45:00', False),
    ('2025-03-15T09:45:00', False),
])
def test_window_boundaries(stamp, expected):
    assert submission_window(datetime.fromisoformat(stamp).replace(tzinfo=NY), date(2025, 3, 12),
                             datetime.strptime('10:45', '%H:%M').time()) is expected


def test_five_calendar_weeks_cross_dst_and_holiday_cutoff():
    start, cutoff, days = trial_bounds(date(2025, 10, 20))
    assert start.utcoffset() != cutoff.utcoffset()
    assert cutoff.date() == date(2025, 11, 24)
    assert days.index[-1].date() == date(2025, 11, 21)
    _, cutoff, days = trial_bounds(date(2025, 11, 21))
    assert cutoff.date() == date(2025, 12, 26)
    assert days.index[-1].date() == date(2025, 12, 24)
    assert days.iloc[-1].market_close.astimezone(NY).hour == 13


def test_cutoff_checked_immediately_before_post(cfg):
    paper = Paper()
    # Move the clock past cutoff while verifying broker clock, immediately before POST.
    cutoff = trial_bounds(cfg.trial.start)[1]
    current = [NOW]
    calls = 0
    def clock_check(now):
        nonlocal calls
        calls += 1
        if calls == 2:
            current[0] = cutoff
        return True
    paper.regular_session_open = clock_check
    run_trial(cfg, KEYS, clock=lambda: current[0], broker=paper, downloader=uptrend)
    assert paper.posts == []


def test_sells_must_fill_then_account_is_refreshed_before_buys(cfg):
    paper = Paper()
    paper.positions = {'XLE': 40000}
    paper.cash = 60000
    calls = []
    original_account = paper.get_account
    def account():
        calls.append(len(paper.posts))
        return original_account()
    paper.get_account = account
    def trend(*_):
        import numpy as np
        prices = uptrend()
        prices['XLE'] = np.linspace(150, 100, len(prices))
        return prices
    paper.behavior = lambda order, cid: OrderState('accepted') if order.side == 'sell' else None
    assert run_trial(cfg, KEYS, now=NOW, broker=paper, downloader=trend).status == 'pending'
    assert len(paper.posts) == 1
    assert run_trial(cfg, KEYS, now=NOW, broker=paper, downloader=trend).status == 'filled'
    assert len(paper.posts) == 8
    assert 1 in calls


def test_rejected_sell_prevents_dependent_buys(cfg):
    paper = Paper()
    paper.positions = {'XLE': 40000}
    paper.cash = 60000
    def trend(*_):
        import numpy as np
        prices = uptrend()
        prices['XLE'] = np.linspace(150, 100, len(prices))
        return prices
    paper.behavior = lambda *_: OrderState('rejected')
    assert run_trial(cfg, KEYS, now=NOW, broker=paper, downloader=trend).status == 'failed'
    assert len(paper.posts) == 1
    assert all(r['state'] == 'blocked' for r in rows(cfg, 'trial_intents')[1:])


def test_monitor_detects_host_outage_and_fresh_but_missed_session():
    now = NOW.replace(hour=10, minute=51)
    heartbeat = {'version': 1, 'trial': 'test', 'observed_at': now.isoformat(), 'status': 'no_trade',
                 'sessions': [{'day': NOW.date().isoformat(), 'status': 'no_trade'}]}
    assert check(heartbeat, NOW.date(), 'test', now)
    assert not check(heartbeat, NOW.date(), 'test', now + timedelta(minutes=11))
    heartbeat['sessions'] = []
    assert not check(heartbeat, NOW.date(), 'test', now)


def test_verify_uses_distinct_account_and_separate_ledger(cfg, tmp_path):
    keys = KEYS.model_copy(update={'scored_account_id': SecretStr('different-scored-binding')})
    paper = Paper()
    state = tmp_path / 'verification.sqlite'
    assert verify_paper(cfg, keys, state, submit=True, broker=paper, clock=lambda: NOW) == 'filled'
    assert verify_paper(cfg, keys, state, submit=True, broker=paper, clock=lambda: NOW) == 'filled'
    assert len(paper.posts) == 1
    assert not cfg.logging.resolved_db_path.exists()
    with pytest.raises(ValueError):
        verify_paper(cfg, keys, cfg.logging.resolved_db_path, submit=True, broker=paper, clock=lambda: NOW)
    with pytest.raises(ValueError):
        verify_paper(cfg, keys.model_copy(update={'scored_account_id': keys.account_id}), state,
                     submit=True, broker=paper, clock=lambda: NOW)


def test_preview_verification_does_not_submit(cfg, tmp_path):
    keys = KEYS.model_copy(update={'scored_account_id': SecretStr('different')})
    paper = Paper()
    verify_paper(cfg, keys, tmp_path / 'verify.sqlite', broker=paper, clock=lambda: NOW)
    assert not paper.posts


def test_kill_switch_is_risk_halt(cfg):
    cfg = cfg.model_copy(update={'risk': cfg.risk.model_copy(update={'kill_switch': True})})
    paper = Paper()
    assert run_trial(cfg, KEYS, now=NOW, broker=paper, downloader=uptrend).status == 'risk_halt'
    assert not paper.posts


def test_active_plan_cannot_change_scored_configuration(cfg):
    paper = Paper()
    run_trial(cfg, KEYS, now=NOW, broker=paper, downloader=uptrend)
    cfg = cfg.model_copy(update={'orders': cfg.orders.model_copy(update={'min_drift': .02})})
    assert run_trial(cfg, KEYS, now=NOW, broker=paper, downloader=uptrend).status == 'failed'
    assert len(paper.posts) == 8


def test_notify_deduplicates_only_successful_fake_delivery(tmp_path, monkeypatch):
    import sys
    from tradingbot import notify
    artifacts = tmp_path / 'events'
    artifacts.mkdir()
    (artifacts / 'alert.json').write_text(json.dumps({'trial': 'fake', 'session': 'fake', 'reason': 'fake'}))
    monkeypatch.setattr(sys, 'argv', ['notify', '--artifacts', str(artifacts)])
    monkeypatch.setattr(notify.os, 'access', lambda *args: True)
    sent = []
    monkeypatch.setattr(notify.subprocess, 'run', lambda *args, **kw: sent.append(kw['input']))
    assert notify.main() == 0
    assert notify.main() == 0
    assert len(sent) == 1


def test_supervisor_failure_is_not_hidden_by_an_old_outbox(tmp_path, monkeypatch):
    import os
    import sys
    from tradingbot import notify
    artifacts = tmp_path / 'events'
    artifacts.mkdir()
    outbox = artifacts / 'alert.json'
    outbox.write_text(json.dumps({'trial': 'old', 'reason': 'old'}))
    os.utime(outbox, (1, 1))
    monkeypatch.setattr(sys, 'argv', ['notify', '--artifacts', str(artifacts)])
    monkeypatch.setattr(notify.os, 'access', lambda *args: True)
    sent = []
    monkeypatch.setattr(notify.subprocess, 'run', lambda *args, **kw: sent.append(json.loads(kw['input'])))
    assert notify.main() == 0
    assert sent[0]['reason'] == 'supervised_process_failed'


def test_trial_config_requires_explicit_start_and_absolute_database():
    from pydantic import ValidationError
    with pytest.raises(ValidationError):
        make_cfg(trial={'armed': True})
    with pytest.raises(ValidationError):
        make_cfg(execution={'dry_run': False}, trial={'armed': True, 'start': '2025-03-12'})


def test_host_lock_resolves_database_symlinks(tmp_path):
    from tradingbot.trial_store import AlreadyRunning, execution_lock
    path = tmp_path / 'real.sqlite'
    path.touch()
    alias = tmp_path / 'alias.sqlite'
    alias.symlink_to(path)
    with execution_lock(path):
        with pytest.raises(AlreadyRunning):
            with execution_lock(alias):
                pytest.fail('Database alias bypassed the host lock')
