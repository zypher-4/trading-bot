"""GitHub-hosted adapter. Default unarmed; no state branch is ever initialized implicitly."""
from datetime import date, datetime, timezone
import json
import os
from pathlib import Path
import re
import signal
import tempfile
import urllib.request

from pydantic import SecretStr

from tradingbot.config import AppConfig, Secrets, load_config
from tradingbot.github_monitor import NoRedirect, ping, publish
from tradingbot.github_state import GitState, StateError
from tradingbot.paper_verify import verify_paper
from tradingbot.trial import run_trial
from tradingbot.trial_store import atomic_write


def github_private_guard(repository, token, opener=None):
    if not re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', repository):
        raise StateError('Invalid repository reference')
    request = urllib.request.Request('https://api.github.com/repos/' + repository,
                                    headers={'Authorization': 'Bearer ' + token,
                                             'Accept': 'application/vnd.github+json',
                                             'X-GitHub-Api-Version': '2022-11-28'})
    try:
        opener = opener or urllib.request.build_opener(NoRedirect())
        with opener.open(request, timeout=10) as response:
            data = json.load(response)
        if data.get('private') is not True or data.get('full_name', '').casefold() != repository.casefold():
            raise ValueError('Repository is not private')
    except Exception:
        raise StateError('Private repository verification failed') from None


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
    """The caller restored state before this function. Each POST passes the remote gate."""
    outcome = run_trial(cfg, secrets, broker=broker, now=now, downloader=downloader,
                        checkpoint=state.gate(directory))
    heartbeat_path = Path(directory) / 'paper-trial-artifacts/heartbeat.json'
    heartbeat = json.loads(heartbeat_path.read_text())
    # A temporary runner pathname is not a usable report link after the runner disappears.
    heartbeat['report'] = 'paper-state:paper-trial-artifacts/final-report.md'
    atomic_write(heartbeat_path, json.dumps(heartbeat, sort_keys=True))
    # A successful heartbeat/report is published only after this final snapshot is acknowledged.
    state.checkpoint(directory)
    return outcome


def failure_ping(url):
    if url:
        ping(url, healthy=False, payload={'status': 'runner_failed', 'durable': False})


def main():
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode', choices=['tick', 'initialize', 'smoke', 'smoke-reconcile',
                                       'monitor-probe', 'monitor-recover', 'notify-failure'])
    args = parser.parse_args()
    mode = args.mode
    monitor_url = os.environ.get('HEALTHCHECKS_PING_URL', '')
    if mode == 'tick' and os.environ.get('PAPER_TRIAL_ARMED', 'false') != 'true':
        print('Trial remains unarmed.')
        return 0
    try:
        if mode == 'notify-failure':
            failure_ping(monitor_url)
            return 0
        if mode in {'monitor-probe', 'monitor-recover'}:
            # Explicit manual delivery test. No account or state is accessed.
            ping(monitor_url, healthy=(mode == 'monitor-recover'), payload={'status': mode})
            return 0
        start = date.fromisoformat(os.environ['PAPER_TRIAL_START']).isoformat()
        token, repository = os.environ['GITHUB_TOKEN'], os.environ['GITHUB_REPOSITORY']
        guard = lambda: github_private_guard(repository, token)
        with tempfile.TemporaryDirectory(prefix='paper-github-') as temp:
            root = Path(temp)
            state = GitState('https://github.com/' + repository + '.git', root / 'state',
                             privacy_guard=guard, token=token)
            if mode == 'initialize':
                state.initialize(start)
                print('Private state initialized. Trial remains unarmed.')
                return 0
            live = root / 'live'
            state.restore(live, start)
            cfg = runtime_config(load_config(), live, start)
            if mode in {'smoke', 'smoke-reconcile'}:
                status = verify_paper(cfg, env_secrets(smoke=True), live / 'verification.sqlite',
                                      submit=(mode == 'smoke'), checkpoint=state.gate(live))
                state.checkpoint(live)
                print('Isolated paper verification: ' + status)
                return 0 if status == 'filled' else 1
            if not monitor_url:
                raise StateError('Independent monitor must be configured before arming')
            # Verify monitor URL before any broker access, without delivering a ping.
            if not re.fullmatch(r'https://hc-ping\.com/[0-9a-fA-F-]{36}', monitor_url):
                raise StateError('Independent monitor URL invalid')
            outcome = execute_tick(state, live, cfg, env_secrets())
            heartbeat = json.loads((live / 'paper-trial-artifacts/heartbeat.json').read_text())
            publish(heartbeat, cfg, datetime.now(timezone.utc), monitor_url, durable=True)
            print('Private trial tick: ' + outcome.status)
            return 1 if outcome.status == 'failed' else 0
    except Exception:
        print('Runner failed closed; inspect private state and workflow configuration.')
        if mode == 'tick':
            try:
                failure_ping(monitor_url)
            except Exception:
                pass  # The external service still detects the missing scheduled completion.
        return 1


if __name__ == '__main__':
    os.umask(0o077)
    # Leave time for workflow-level failure notification before the six-minute job limit.
    def terminate(*_):
        raise SystemExit(1)
    signal.signal(signal.SIGTERM, terminate)
    raise SystemExit(main())
