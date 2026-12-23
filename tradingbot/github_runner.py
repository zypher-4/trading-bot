"""Canonical-main GitHub runner. SQLite locally, private Neon checkpoints remotely."""
from datetime import date, datetime, timezone
import json
import logging
import os
from pathlib import Path
import re
import signal
import tempfile

from pydantic import SecretStr

from tradingbot.config import AppConfig, Secrets, load_config
from tradingbot.github_monitor import ping, publish
from tradingbot.neon_state import NeonState, PostgresSnapshots, StateError, storage_test
from tradingbot.paper_verify import verify_paper
from tradingbot.sessions import NY
from tradingbot.trial import run_trial
from tradingbot.trial_store import atomic_write

CANONICAL_REPOSITORY = 'zypher-4/trading-bot'
SMOKE_DAY = date(2026, 12, 24)
SCORED_START = '2026-12-28'
SMOKE_SCHEDULES = {'50 9 24 12 *', '10,30 10 24 12 *'}


def smoke_submission_enabled(mode, now):
    if os.environ.get('PAPER_TRIAL_ARMED', 'false') != 'false':
        raise StateError('Verification submissions require an unarmed trial')
    if os.environ.get('PAPER_TRIAL_START') != SCORED_START:
        raise StateError('Scored start date mismatch')
    if mode == 'scheduled-smoke' and (os.environ.get('GITHUB_EVENT_NAME') != 'schedule'
            or os.environ.get('PAPER_TRIGGER_SCHEDULE') not in SMOKE_SCHEDULES):
        raise StateError('Unexpected smoke schedule')
    # Cron has no year field. This check makes all other dates/years inert, before DB/broker access.
    return now.astimezone(NY).date() == SMOKE_DAY


def canonical_guard():
    if (os.environ.get('GITHUB_REPOSITORY', '').casefold() != CANONICAL_REPOSITORY
            or os.environ.get('GITHUB_REF') != 'refs/heads/main'
            or os.environ.get('GITHUB_EVENT_NAME') not in {'schedule', 'workflow_dispatch'}):
        raise StateError('Credentialed execution requires canonical main')


def runtime_config(base, directory, start):
    raw = base.snapshot()
    raw['execution']['dry_run'] = False
    raw['trial'].update(armed=True, name='paper-trial', start=start)
    raw['logging'].update(db_path=str(Path(directory).resolve() / 'trial.sqlite'), level='WARNING')
    return AppConfig.model_validate(raw)


def env_secrets(smoke=False):
    def secret(name):
        value = os.environ.get(name, '').strip()
        return SecretStr(value) if value else None
    prefix = 'VERIFY_' if smoke else ''
    return Secrets(api_key=secret(prefix + 'ALPACA_API_KEY'), secret_key=secret(prefix + 'ALPACA_SECRET_KEY'),
                   account_id=secret(prefix + 'ALPACA_ACCOUNT_ID'), base_url=os.environ.get('ALPACA_BASE_URL') or None,
                   scored_account_id=secret('ALPACA_ACCOUNT_ID') if smoke else None)


def execute_tick(state, directory, cfg, secrets, *, broker=None, now=None, downloader=None):
    outcome = run_trial(cfg, secrets, broker=broker, now=now, downloader=downloader,
                        checkpoint=state.gate(directory))
    heartbeat_path = Path(directory) / 'paper-trial-artifacts/heartbeat.json'
    heartbeat = json.loads(heartbeat_path.read_text())
    heartbeat['report'] = "Neon: paper_runtime.final_reports WHERE stream='trial'"
    atomic_write(heartbeat_path, json.dumps(heartbeat, sort_keys=True))
    state.checkpoint(directory)  # No healthy external ping before acknowledged persistence.
    return outcome


def failure_ping(url):
    if url:
        ping(url, healthy=False, payload={'status': 'runner_failed', 'durable': False})


def main():
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode', choices=['tick', 'initialize', 'storage-test', 'smoke', 'scheduled-smoke', 'smoke-reconcile',
                                       'monitor-probe', 'monitor-recover', 'notify-failure'])
    args = parser.parse_args()
    mode = args.mode
    monitor_url = os.environ.get('HEALTHCHECKS_PING_URL', '')
    armed = os.environ.get('PAPER_TRIAL_ARMED', 'false') == 'true'
    if mode == 'tick' and not armed:
        print('Trial remains unarmed.')
        return 0
    logging.disable(logging.CRITICAL)  # Public business output is generic, including dependency errors.
    try:
        canonical_guard()
        if mode in {'smoke', 'scheduled-smoke'} and not smoke_submission_enabled(mode, datetime.now(timezone.utc)):
            print('Paper verification: skipped.')
            return 0
        if mode == 'notify-failure':
            failure_ping(monitor_url)
            return 0
        if mode in {'monitor-probe', 'monitor-recover'}:
            ping(monitor_url, healthy=(mode == 'monitor-recover'), payload={'status': mode})
            return 0
        if mode in {'storage-test', 'initialize'} and armed:
            raise StateError('Setup and synthetic tests require an unarmed trial')
        backend = PostgresSnapshots(os.environ['NEON_DATABASE_URL'])
        with tempfile.TemporaryDirectory(prefix='paper-runtime-') as temp:
            root = Path(temp)
            if mode == 'storage-test':
                storage_test(backend, root)
                print('Synthetic storage test passed.')
                return 0
            start = date.fromisoformat(os.environ['PAPER_TRIAL_START'])
            if mode == 'initialize':
                for kind in ('trial', 'verification'):
                    state = NeonState(kind, backend)
                    if backend.load(kind) is None:
                        state.initialize(root / kind, start)
                    else:
                        state.restore(root / kind, start)  # idempotent setup, never overwrite/reset
                print('Private storage initialized; trial remains unarmed.')
                return 0
            live = root / 'live'
            kind = 'verification' if mode in {'smoke', 'scheduled-smoke', 'smoke-reconcile'} else 'trial'
            state = NeonState(kind, backend)
            state.restore(live, start)
            cfg = runtime_config(load_config(), live, start)
            if kind == 'verification':
                status = verify_paper(cfg, env_secrets(smoke=True), live / 'verification.sqlite',
                                      submit=(mode in {'smoke', 'scheduled-smoke'}), checkpoint=state.gate(live),
                                      submission_day=SMOKE_DAY)
                state.checkpoint(live)
                print('Paper verification: ' + status + '.')
                return 0 if status == 'filled' else 1
            if not re.fullmatch(r'https://hc-ping\.com/[0-9a-fA-F-]{36}', monitor_url):
                raise StateError('Independent monitor must be configured before arming')
            outcome = execute_tick(state, live, cfg, env_secrets())
            heartbeat = json.loads((live / 'paper-trial-artifacts/heartbeat.json').read_text())
            publish(heartbeat, cfg, datetime.now(timezone.utc), monitor_url, durable=True)
            print('Trial tick failed.' if outcome.status == 'failed' else 'Trial tick completed.')
            return 1 if outcome.status == 'failed' else 0
    except Exception:
        print('Runner failed closed.')
        if mode == 'tick':
            try:
                failure_ping(monitor_url)
            except Exception:
                pass
        return 1


if __name__ == '__main__':
    os.umask(0o077)
    def terminate(*_):
        raise SystemExit(1)
    signal.signal(signal.SIGTERM, terminate)
    raise SystemExit(main())
