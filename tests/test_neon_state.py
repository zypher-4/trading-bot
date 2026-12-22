"""Offline state protocol tests: synthetic SQLite, memory CAS, and fake paper broker."""
from dataclasses import replace
from datetime import date, timedelta
import copy
import json
from pathlib import Path
import shutil
import sqlite3

import pytest

from tradingbot.broker import OrderState
from tradingbot.github_runner import execute_tick, runtime_config
from tradingbot.neon_state import (MissingState, NeonState, Snapshot, StateConflict, StateError,
                                  pack, storage_test, unpack)
from tradingbot.trial import run_trial
from tests.test_pipeline import make_cfg, uptrend
from tests.test_trial import KEYS, NOW, Paper


class MemoryBackend:
    def __init__(self):
        self.rows = {}
        self.fail_write = False
        self.fail_read = False
    def load(self, kind):
        if self.fail_read: raise StateError('synthetic read failure')
        return copy.deepcopy(self.rows.get(kind))
    def save(self, kind, expected, snapshot):
        if self.fail_write: raise StateError('synthetic write failure')
        old = self.rows.get(kind)
        if (old.version if old else 0) != expected:
            raise StateConflict('synthetic stale writer')
        if old and old.start != snapshot.start:
            raise StateError('synthetic changed start')
        self.rows[kind] = replace(copy.deepcopy(snapshot), version=expected + 1)
        return expected + 1


@pytest.fixture
def backend(tmp_path):
    backend = MemoryBackend()
    NeonState('trial', backend).initialize(tmp_path / 'seed', NOW.date())
    return backend


def runner(backend, root):
    root.mkdir()
    state = NeonState('trial', backend)
    state.restore(root, NOW.date())
    return state, root, runtime_config(make_cfg(), root, NOW.date().isoformat())


def rows(backend, table, kind='trial'):
    with sqlite3.connect(':memory:') as db:
        db.deserialize(unpack(backend.load(kind)))
        db.row_factory = sqlite3.Row
        return [dict(r) for r in db.execute('SELECT * FROM ' + table)]


def test_runner_loss_after_broker_acceptance_reconciles_from_neon(backend, tmp_path):
    class LostRunner(BaseException): pass
    paper = Paper()
    state, live, cfg = runner(backend, tmp_path / 'runner-one')
    def accept_then_die(order, cid):
        persisted = rows(backend, 'trial_intents')
        assert len(persisted) == 8
        assert persisted[0]['state'] == 'submitting'
        assert rows(backend, 'trials')[0]['initial_equity'] == 100000
        paper.orders[cid] = (order, OrderState('accepted'))
        raise LostRunner()
    paper.behavior = accept_then_die
    with pytest.raises(LostRunner):
        execute_tick(state, live, cfg, KEYS, broker=paper, now=NOW, downloader=uptrend)
    shutil.rmtree(live)
    paper.behavior = None
    state, live, cfg = runner(backend, tmp_path / 'runner-two')
    assert execute_tick(state, live, cfg, KEYS, broker=paper,
                        now=NOW + timedelta(minutes=5), downloader=uptrend).status == 'filled'
    assert len(paper.posts) == len(set(paper.posts)) == 8
    assert all(r['state'] == 'filled' for r in rows(backend, 'trial_intents'))


def test_checkpoint_failure_prevents_post(backend, tmp_path):
    state, live, cfg = runner(backend, tmp_path / 'runner')
    backend.fail_write = True
    paper = Paper()
    assert run_trial(cfg, KEYS, now=NOW, broker=paper, downloader=uptrend,
                     checkpoint=state.gate(live)).status == 'failed'
    assert not paper.posts


def test_commit_acknowledgement_failure_prevents_post(backend, tmp_path):
    state, live, cfg = runner(backend, tmp_path / 'runner')
    save = backend.save
    def commit_then_lose_read(*args):
        version = save(*args)
        backend.fail_read = True
        return version
    backend.save = commit_then_lose_read
    paper = Paper()
    assert run_trial(cfg, KEYS, now=NOW, broker=paper, downloader=uptrend,
                     checkpoint=state.gate(live)).status == 'failed'
    assert not paper.posts
    backend.fail_read = False
    assert rows(backend, 'trial_intents')[0]['state'] == 'submitting'


def test_stale_snapshot_writer_cannot_post(backend, tmp_path):
    first, live1, _ = runner(backend, tmp_path / 'first')
    stale, live2, cfg = runner(backend, tmp_path / 'stale')
    with sqlite3.connect(live1 / 'trial.sqlite') as db:
        db.execute('CREATE TABLE new_work(value INTEGER)')
    first.checkpoint(live1)
    paper = Paper()
    assert run_trial(cfg, KEYS, now=NOW, broker=paper, downloader=uptrend,
                     checkpoint=stale.gate(live2)).status == 'failed'
    assert not paper.posts
    assert rows(backend, 'new_work') == []


def test_trial_and_verification_are_isolated(backend, tmp_path):
    NeonState('verification', backend).initialize(tmp_path / 'verification', NOW.date())
    trial = backend.load('trial')
    verify = NeonState('verification', backend)
    verify.restore(tmp_path / 'fresh-verification', NOW.date())
    with sqlite3.connect(tmp_path / 'fresh-verification/verification.sqlite') as db:
        db.execute('CREATE TABLE verification_only(value INTEGER)')
    verify.checkpoint(tmp_path / 'fresh-verification')
    assert backend.load('trial') == trial
    assert backend.load('verification').version == 2


def test_missing_checkpoint_never_initializes_implicitly(tmp_path):
    backend = MemoryBackend()
    with pytest.raises(MissingState):
        NeonState('trial', backend).restore(tmp_path, NOW.date())
    assert not backend.rows


def test_initialize_cannot_reset_existing_state(backend, tmp_path):
    with pytest.raises(StateError, match='already exists'):
        NeonState('trial', backend).initialize(tmp_path / 'reset', NOW.date())


def test_changed_start_is_rejected(backend, tmp_path):
    with pytest.raises(StateError, match='start'):
        NeonState('trial', backend).restore(tmp_path / 'later', NOW.date() + timedelta(days=1))


def test_corrupted_payload_is_rejected(backend, tmp_path):
    backend.rows['trial'] = replace(backend.rows['trial'], payload=b'not a snapshot')
    with pytest.raises(StateError, match='checksum'):
        NeonState('trial', backend).restore(tmp_path, NOW.date())


def test_window_checked_after_neon_round_trip(backend, tmp_path):
    state, live, cfg = runner(backend, tmp_path / 'runner')
    current = [NOW.replace(hour=10, minute=44, second=59)]
    gate = state.gate(live)
    def slow(store):
        gate(store)
        current[0] += timedelta(seconds=2)
    paper = Paper()
    assert run_trial(cfg, KEYS, clock=lambda: current[0], broker=paper, downloader=uptrend,
                     checkpoint=slow).status == 'failed'
    assert not paper.posts


def test_final_report_and_heartbeat_are_private_neon_fields(backend, tmp_path):
    state, live, cfg = runner(backend, tmp_path / 'runner')
    paper = Paper()
    execute_tick(state, live, cfg, KEYS, broker=paper, now=NOW, downloader=uptrend)
    from tradingbot.sessions import trial_bounds
    assert execute_tick(state, live, cfg, KEYS, broker=paper,
                        now=trial_bounds(cfg.trial.start)[1], downloader=uptrend).status == 'finished'
    saved = backend.load('trial')
    assert 'Paper P&L: 10000.00' in saved.report
    assert 'synthetic' not in saved.report
    assert saved.heartbeat['report'].startswith('Neon:')
    assert not Path('final-report.md').exists()


def test_storage_test_uses_only_synthetic_namespace(tmp_path):
    backend = MemoryBackend()
    storage_test(backend, tmp_path)
    assert set(backend.rows) == {'storage-test'}
    assert rows(backend, 'synthetic_probe', 'storage-test') == [{'value': 2}]


def test_storage_test_is_repeatable_without_resetting_versions(tmp_path):
    backend = MemoryBackend()
    storage_test(backend, tmp_path / 'first')
    version = backend.load('storage-test').version
    storage_test(backend, tmp_path / 'second')
    assert backend.load('storage-test').version > version
