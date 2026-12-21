"""Real local Git remotes, fake brokers/HTTP, disposable runners. No GitHub or Alpaca access."""
from datetime import datetime, timedelta
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess

import pytest
import yaml

from tradingbot.github_monitor import MonitorError, ping, publish
from tradingbot.github_runner import execute_tick, github_private_guard, runtime_config
from tradingbot.github_state import GitState, StateError
from tradingbot.sessions import NY, trial_bounds
from tradingbot.trial import run_trial
from tradingbot.broker import OrderState
from tests.test_pipeline import make_cfg, uptrend
from tests.test_trial import KEYS, NOW, Paper


@pytest.fixture
def remote(tmp_path):
    bare = tmp_path / 'remote.git'
    subprocess.run(['git', 'init', '--bare', str(bare)], capture_output=True, check=True)
    seed = GitState(bare, tmp_path / 'seed', privacy_guard=lambda: None)
    seed.initialize(NOW.date().isoformat())
    return bare


def runner(remote, root):
    root.mkdir()
    state = GitState(remote, root / 'state', privacy_guard=lambda: None)
    live = root / 'live'
    state.restore(live, NOW.date().isoformat())
    cfg = runtime_config(make_cfg(), live, NOW.date().isoformat())
    return state, live, cfg


def remote_rows(remote, table):
    binary = subprocess.run(['git', '--git-dir', str(remote), 'show', 'paper-state:trial.sqlite'],
                            check=True, capture_output=True).stdout
    db = sqlite3.connect(':memory:')
    try:
        db.deserialize(binary)
        db.row_factory = sqlite3.Row
        return [dict(row) for row in db.execute('SELECT * FROM ' + table)]
    finally:
        db.close()


def test_runner_loss_after_acceptance_restores_remote_marker_without_replay(remote, tmp_path):
    class RunnerLost(BaseException):
        pass
    paper = Paper()
    first_root = tmp_path / 'runner-1'
    state, live, cfg = runner(remote, first_root)
    def accepted_then_lost(order, cid):
        persisted = remote_rows(remote, 'trial_intents')
        assert len(persisted) == 8  # complete plan and all stable IDs published before POST
        assert persisted[0]['state'] == 'submitting'
        assert remote_rows(remote, 'trials')[0]['initial_equity'] == 100000
        paper.orders[cid] = (order, OrderState('accepted'))
        raise RunnerLost()
    paper.behavior = accepted_then_lost
    with pytest.raises(RunnerLost):
        execute_tick(state, live, cfg, KEYS, broker=paper, now=NOW, downloader=uptrend)
    shutil.rmtree(first_root)  # no runner filesystem survives, including its local Git commits
    paper.behavior = None
    state, live, cfg = runner(remote, tmp_path / 'runner-2')
    result = execute_tick(state, live, cfg, KEYS, broker=paper, now=NOW + timedelta(minutes=5), downloader=uptrend)
    assert result.status == 'filled'
    assert len(paper.posts) == len(set(paper.posts)) == 8
    assert all(row['state'] == 'filled' for row in remote_rows(remote, 'trial_intents'))


def test_failed_checkpoint_prevents_every_broker_post(remote, tmp_path, monkeypatch):
    state, live, cfg = runner(remote, tmp_path / 'runner')
    def denied():
        raise StateError('synthetic push failure')
    monkeypatch.setattr(state, 'push', denied)
    paper = Paper()
    result = run_trial(cfg, KEYS, now=NOW, broker=paper, downloader=uptrend, checkpoint=state.gate(live))
    assert result.status == 'failed'
    assert not paper.posts


def test_lost_checkpoint_acknowledgement_stops_before_post_and_never_replays(remote, tmp_path, monkeypatch):
    state, live, cfg = runner(remote, tmp_path / 'runner-1')
    original = state.push
    def lost_ack():
        original()
        raise StateError('synthetic acknowledgement loss')
    monkeypatch.setattr(state, 'push', lost_ack)
    paper = Paper()
    assert run_trial(cfg, KEYS, now=NOW, broker=paper, downloader=uptrend,
                     checkpoint=state.gate(live)).status == 'failed'
    assert not paper.posts
    assert remote_rows(remote, 'trial_intents')[0]['state'] == 'submitting'
    state, live, cfg = runner(remote, tmp_path / 'runner-2')
    assert execute_tick(state, live, cfg, KEYS, broker=paper, now=NOW, downloader=uptrend).status == 'failed'
    assert not paper.posts  # a 404 cannot disambiguate an attempted intent after runner loss


def test_concurrent_state_writer_cannot_overwrite_or_submit(remote, tmp_path):
    first, live1, _ = runner(remote, tmp_path / 'one')
    stale, live2, cfg = runner(remote, tmp_path / 'two')
    with sqlite3.connect(live1 / 'trial.sqlite') as db:
        db.execute('CREATE TABLE writer_test(value TEXT)')
        db.execute("INSERT INTO writer_test VALUES('new state')")
    first.checkpoint(live1)
    paper = Paper()
    result = run_trial(cfg, KEYS, now=NOW, broker=paper, downloader=uptrend, checkpoint=stale.gate(live2))
    assert result.status == 'failed'
    assert not paper.posts
    assert remote_rows(remote, 'writer_test')[0]['value'] == 'new state'


def test_missing_branch_is_never_automatically_initialized(tmp_path):
    bare = tmp_path / 'empty.git'
    subprocess.run(['git', 'init', '--bare', str(bare)], capture_output=True, check=True)
    state = GitState(bare, tmp_path / 'state', privacy_guard=lambda: None)
    with pytest.raises(StateError, match='missing'):
        state.restore(tmp_path / 'live', NOW.date().isoformat())


def test_initialization_refuses_existing_state(remote, tmp_path):
    state = GitState(remote, tmp_path / 'again', privacy_guard=lambda: None)
    with pytest.raises(StateError, match='already exists'):
        state.initialize(NOW.date().isoformat())


def test_changed_start_date_refuses_restore(remote, tmp_path):
    state = GitState(remote, tmp_path / 'state', privacy_guard=lambda: None)
    with pytest.raises(StateError, match='start'):
        state.restore(tmp_path / 'live', '2025-03-13')


def test_private_guard_failure_before_checkpoint_cannot_submit(remote, tmp_path):
    state, live, cfg = runner(remote, tmp_path / 'runner')
    def public_now():
        raise StateError('private check failed')
    state.privacy_guard = public_now
    paper = Paper()
    assert run_trial(cfg, KEYS, now=NOW, broker=paper, downloader=uptrend,
                     checkpoint=state.gate(live)).status == 'failed'
    assert not paper.posts


def test_delayed_workflow_outside_window_never_submits(remote, tmp_path):
    state, live, cfg = runner(remote, tmp_path / 'runner')
    paper = Paper()
    result = execute_tick(state, live, cfg, KEYS, broker=paper, now=NOW.replace(hour=11), downloader=uptrend)
    assert result.status == 'failed'
    assert not paper.posts
    assert remote_rows(remote, 'trial_sessions')[0]['status'] == 'missed'


def test_final_report_is_checkpointed_privately(remote, tmp_path):
    state, live, cfg = runner(remote, tmp_path / 'runner')
    paper = Paper()
    execute_tick(state, live, cfg, KEYS, broker=paper, now=NOW, downloader=uptrend)
    cutoff = trial_bounds(cfg.trial.start)[1]
    assert execute_tick(state, live, cfg, KEYS, broker=paper, now=cutoff, downloader=uptrend).status == 'finished'
    report = subprocess.run(['git', '--git-dir', str(remote), 'show',
                             'paper-state:paper-trial-artifacts/final-report.md'], check=True, capture_output=True).stdout
    assert b'Paper P&L: 10000.00' in report
    assert b'synthetic' not in report
    heartbeat = json.loads((state.path / 'paper-trial-artifacts/heartbeat.json').read_text())
    assert heartbeat['report'] == 'paper-state:paper-trial-artifacts/final-report.md'


class HTTP:
    def __init__(self, data=None):
        self.requests = []
        self.data = data
    def open(self, request, timeout):
        self.requests.append((request, timeout))
        return self
    def __enter__(self):
        return self
    def __exit__(self, *args):
        pass
    status = 200
    def read(self):
        return json.dumps(self.data).encode()


URL = 'https://hc-ping.com/00000000-0000-0000-0000-000000000000'


def test_heartbeat_success_requires_durable_complete_session(tmp_path):
    cfg = runtime_config(make_cfg(), tmp_path, NOW.date().isoformat())
    heartbeat = {'version': 1, 'trial': 'paper-trial', 'observed_at': NOW.isoformat(), 'status': 'filled',
                 'sessions': [{'day': NOW.date().isoformat(), 'status': 'filled'}]}
    http = HTTP()
    assert publish(heartbeat, cfg, NOW, URL, durable=True, opener=http)
    assert http.requests[-1][0].full_url == URL
    publish(heartbeat, cfg, NOW, URL, durable=False, opener=http)
    assert http.requests[-1][0].full_url.endswith('/fail')
    assert 'account' not in http.requests[-1][0].data.decode()


def test_pending_heartbeat_never_masks_missed_completion(tmp_path):
    cfg = runtime_config(make_cfg(), tmp_path, NOW.date().isoformat())
    heartbeat = {'version': 1, 'trial': 'paper-trial', 'observed_at': NOW.isoformat(), 'status': 'pending', 'sessions': []}
    http = HTTP()
    assert publish(heartbeat, cfg, NOW, URL, durable=True, opener=http) is False
    assert not http.requests


def test_private_repository_guard_checks_actual_api_response():
    github_private_guard('example/project', 'fake-token', HTTP({'private': True, 'full_name': 'example/project'}))
    with pytest.raises(StateError, match='Private'):
        github_private_guard('example/project', 'fake-token', HTTP({'private': False, 'full_name': 'example/project'}))


def test_monitor_errors_do_not_leak_secret_url():
    class Broken:
        def open(self, request, **kw):
            raise RuntimeError(request.full_url)
    with pytest.raises(MonitorError) as exc:
        ping(URL, healthy=True, payload={}, opener=Broken())
    assert URL not in str(exc.value)


def test_workflow_scheduling_limits_and_unarmed_defaults():
    workflow = yaml.safe_load(Path('.github/workflows/paper-trial.yml').read_text())
    triggers = workflow.get('on', workflow.get(True))
    schedules = triggers['schedule']
    assert all(item['timezone'] == 'America/New_York' for item in schedules)
    assert schedules[0]['cron'] == '45 9 * * 1-5'
    assert schedules[1]['cron'] == '5,25,40 10 * * 1-5'
    assert workflow['concurrency'] == {'group': 'alpaca-paper-state-v1', 'cancel-in-progress': False}
    job = workflow['jobs']['trial']
    assert job['runs-on'] == 'ubuntu-24.04'
    assert job['timeout-minutes'] == 6
    assert "vars.PAPER_TRIAL_ARMED == 'true'" in job['if']
    assert 'private == true' in job['if']
    for step in job['steps']:
        if 'uses' in step:
            assert len(step['uses'].split('@')[1]) == 40
    assert make_cfg().execution.dry_run and not make_cfg().trial.armed


def test_new_york_schedule_tracks_dst():
    winter = datetime(2027, 1, 4, 9, 45, tzinfo=NY)
    summer = datetime(2027, 6, 7, 9, 45, tzinfo=NY)
    assert winter.utcoffset() != summer.utcoffset()
    assert winter.astimezone(__import__('datetime').timezone.utc).hour == 14
    assert summer.astimezone(__import__('datetime').timezone.utc).hour == 13


def test_unarmed_adapter_performs_no_state_or_broker_access(monkeypatch):
    import sys
    import tradingbot.github_runner as driver
    monkeypatch.setattr(sys, 'argv', ['github-runner', 'tick'])
    monkeypatch.delenv('PAPER_TRIAL_ARMED', raising=False)
    def forbidden(*a, **kw):
        pytest.fail('Unarmed adapter attempted external state access')
    monkeypatch.setattr(driver, 'GitState', forbidden)
    assert driver.main() == 0


def test_final_checkpoint_failure_can_only_publish_failure(monkeypatch):
    import sys
    import tradingbot.github_runner as driver
    monkeypatch.setattr(sys, 'argv', ['github-runner', 'tick'])
    for key, value in {'PAPER_TRIAL_ARMED': 'true', 'PAPER_TRIAL_START': '2025-03-12',
                       'GITHUB_TOKEN': 'fake', 'GITHUB_REPOSITORY': 'example/project',
                       'HEALTHCHECKS_PING_URL': URL}.items():
        monkeypatch.setenv(key, value)
    class State:
        def __init__(self, *a, **kw):
            pass
        def restore(self, directory, start):
            directory.mkdir()
    def unavailable(*a, **kw):
        raise StateError('synthetic final checkpoint failure')
    monkeypatch.setattr(driver, 'GitState', State)
    monkeypatch.setattr(driver, 'execute_tick', unavailable)
    sent = []
    monkeypatch.setattr(driver, 'ping', lambda url, **kw: sent.append(kw))
    assert driver.main() == 1
    assert len(sent) == 1 and sent[0]['healthy'] is False


def test_monitor_marks_pending_after_deadline_as_failure(tmp_path):
    cfg = runtime_config(make_cfg(), tmp_path, NOW.date().isoformat())
    now = NOW.replace(hour=10, minute=55)
    heartbeat = {'version': 1, 'trial': 'paper-trial', 'observed_at': now.isoformat(), 'status': 'pending',
                 'sessions': [{'day': NOW.date().isoformat(), 'status': 'pending'}]}
    http = HTTP()
    assert publish(heartbeat, cfg, now, URL, durable=True, opener=http)
    assert http.requests[0][0].full_url.endswith('/fail')


def test_smoke_test_uses_the_same_remote_durability_gate(remote, tmp_path, monkeypatch):
    from pydantic import SecretStr
    from tradingbot.paper_verify import verify_paper
    from tradingbot.trial_store import CheckpointError
    state, live, cfg = runner(remote, tmp_path / 'runner')
    keys = KEYS.model_copy(update={'scored_account_id': SecretStr('different-scored-account')})
    def denied():
        raise StateError('synthetic push failure')
    monkeypatch.setattr(state, 'push', denied)
    paper = Paper()
    with pytest.raises(CheckpointError):
        verify_paper(cfg, keys, live / 'verification.sqlite', submit=True, broker=paper,
                     clock=lambda: NOW, checkpoint=state.gate(live))
    assert not paper.posts
    assert remote_rows(remote, 'state_origin') == [{'version': 1}]


def test_window_is_checked_again_after_slow_remote_checkpoint(remote, tmp_path):
    state, live, cfg = runner(remote, tmp_path / 'runner')
    current = [NOW.replace(hour=10, minute=44, second=59)]
    gate = state.gate(live)
    def slow(store):
        gate(store)
        current[0] += timedelta(seconds=2)
    paper = Paper()
    assert run_trial(cfg, KEYS, clock=lambda: current[0], broker=paper, downloader=uptrend,
                     checkpoint=slow).status == 'failed'
    assert not paper.posts


def test_monitor_probe_waits_for_operator_before_recovery(monkeypatch):
    import sys
    import tradingbot.github_runner as driver
    monkeypatch.setenv('HEALTHCHECKS_PING_URL', URL)
    sent = []
    monkeypatch.setattr(driver, 'ping', lambda url, **kw: sent.append(kw))
    monkeypatch.setattr(sys, 'argv', ['github-runner', 'monitor-probe'])
    assert driver.main() == 0
    assert len(sent) == 1 and sent[-1]['healthy'] is False
    monkeypatch.setattr(sys, 'argv', ['github-runner', 'monitor-recover'])
    assert driver.main() == 0
    assert sent[-1]['healthy'] is True
