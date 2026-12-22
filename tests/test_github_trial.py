"""Public workflow guard and sanitized independent-monitor tests; no external HTTP."""
from datetime import datetime
import json
from pathlib import Path

import pytest
import yaml

from tradingbot.github_monitor import MonitorError, ping, publish
from tradingbot.github_runner import canonical_guard, runtime_config
from tradingbot.sessions import NY
from tests.test_pipeline import make_cfg
from tests.test_trial import NOW

URL = 'https://hc-ping.com/00000000-0000-0000-0000-000000000000'


class HTTP:
    def __init__(self): self.requests = []
    def open(self, request, timeout): self.requests.append(request); return self
    def __enter__(self): return self
    def __exit__(self, *args): pass
    status = 200


def context(monkeypatch):
    monkeypatch.setenv('GITHUB_REPOSITORY', 'zypher-4/trading-bot')
    monkeypatch.setenv('GITHUB_REF', 'refs/heads/main')
    monkeypatch.setenv('GITHUB_EVENT_NAME', 'workflow_dispatch')


def test_canonical_main_guard_rejects_forks_and_prs(monkeypatch):
    from tradingbot.neon_state import StateError
    context(monkeypatch)
    canonical_guard()
    for key, bad in [('GITHUB_REPOSITORY','someone/fork'), ('GITHUB_REF','refs/heads/feature'),
                     ('GITHUB_EVENT_NAME','pull_request'), ('GITHUB_EVENT_NAME','pull_request_target')]:
        with monkeypatch.context() as m:
            m.setenv(key,bad)
            with pytest.raises(StateError): canonical_guard()


def test_unarmed_adapter_never_opens_database_or_broker(monkeypatch):
    import sys
    import tradingbot.github_runner as driver
    monkeypatch.setattr(sys,'argv',['runner','tick'])
    monkeypatch.delenv('PAPER_TRIAL_ARMED',raising=False)
    monkeypatch.setattr(driver,'PostgresSnapshots',lambda *_: pytest.fail('unarmed database access'))
    assert driver.main()==0


def test_storage_mode_never_loads_account_secrets_or_broker(monkeypatch,tmp_path):
    import sys
    import tradingbot.github_runner as driver
    from tests.test_neon_state import MemoryBackend
    context(monkeypatch)
    monkeypatch.setattr(sys,'argv',['runner','storage-test'])
    monkeypatch.setenv('NEON_DATABASE_URL','synthetic')
    monkeypatch.setattr(driver,'PostgresSnapshots',lambda *_: MemoryBackend())
    monkeypatch.setattr(driver,'env_secrets',lambda *_: pytest.fail('account secret access'))
    monkeypatch.setattr(driver,'run_trial',lambda *_: pytest.fail('broker execution'))
    assert driver.main()==0


def test_monitor_success_requires_durable_complete_heartbeat(tmp_path):
    cfg=runtime_config(make_cfg(),tmp_path,NOW.date().isoformat())
    hb={'version':1,'trial':'paper-trial','observed_at':NOW.isoformat(),'status':'filled',
        'sessions':[{'day':NOW.date().isoformat(),'status':'filled'}]}
    http=HTTP()
    assert publish(hb,cfg,NOW,URL,durable=True,opener=http)
    assert http.requests[-1].full_url==URL
    publish(hb,cfg,NOW,URL,durable=False,opener=http)
    assert http.requests[-1].full_url.endswith('/fail')
    assert 'account' not in http.requests[-1].data.decode()


def test_monitor_pending_before_deadline_is_not_success(tmp_path):
    cfg=runtime_config(make_cfg(),tmp_path,NOW.date().isoformat())
    http=HTTP()
    hb={'status':'pending'}
    assert publish(hb,cfg,NOW,URL,durable=True,opener=http) is False
    assert not http.requests


def test_monitor_errors_never_disclose_url():
    class Broken:
        def open(self,request,**kw): raise RuntimeError(request.full_url)
    with pytest.raises(MonitorError) as e:
        ping(URL,healthy=True,payload={},opener=Broken())
    assert URL not in str(e.value)


def test_workflow_is_canonical_main_read_only_and_has_no_runtime_uploads():
    raw=Path('.github/workflows/paper-trial.yml').read_text()
    workflow=yaml.safe_load(raw)
    assert workflow['permissions']=={'contents':'read'}
    job=workflow['jobs']['trial']
    assert "github.repository == 'zypher-4/trading-bot'" in job['if']
    assert "github.ref == 'refs/heads/main'" in job['if']
    assert 'private == true' not in job['if']
    assert job['runs-on']=='ubuntu-24.04' and job['timeout-minutes']==6
    assert workflow['concurrency']=={'group':'alpaca-paper-state-v1','cancel-in-progress':False}
    assert not any('upload-artifact' in str(s) or 'cache' in s.get('with',{}) for s in job['steps'])
    storage=next(s for s in job['steps'] if s.get('name')=='Synthetic storage or initialization')
    assert set(storage['env'])=={'NEON_DATABASE_URL'}
    assert 'GITHUB_TOKEN:' not in raw
    for step in job['steps']:
        if 'uses' in step: assert len(step['uses'].split('@')[1])==40
    triggers=workflow.get('on',workflow.get(True))
    assert all(s['timezone']=='America/New_York' for s in triggers['schedule'])
    assert triggers['workflow_dispatch']['inputs']['mode']['default']=='storage-test'
    assert make_cfg().execution.dry_run and not make_cfg().trial.armed
