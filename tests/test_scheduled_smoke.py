"""One-date verification routing and at-most-once POST with fake brokers and temporary state."""
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
import shutil
import sqlite3

from pydantic import SecretStr
import pytest
import yaml

from tradingbot.broker import OrderState, TransientRejection, UnknownSubmission
from tradingbot.github_runner import SMOKE_DAY, SMOKE_SCHEDULES, smoke_submission_enabled
from tradingbot.neon_state import NeonState
from tradingbot.paper_verify import verify_paper
from tradingbot.sessions import NY
from tests.test_neon_state import MemoryBackend
from tests.test_pipeline import make_cfg
from tests.test_trial import KEYS, Paper

START = date(2026, 12, 28)
FIRST = datetime(2026, 12, 24, 9, 50, tzinfo=NY)
VERIFY_KEYS = KEYS.model_copy(update={'scored_account_id': SecretStr('different-scored-binding')})


def expression(raw, **context):
    # Evaluate this checked-in workflow's boolean/string expressions against synthetic GitHub contexts.
    if raw.startswith('${{'): raw = raw[3:-2]
    return eval('(' + raw.replace('&&', ' and ').replace('||', ' or ').strip() + ')',
                {'__builtins__': {}}, context)


@pytest.mark.parametrize('cron,armed,mode,enabled', [
    ('50 9 24 12 *','false','scheduled-smoke',True),
    ('10,30 10 24 12 *','false','scheduled-smoke',True),
    ('45 9 * * 1-5','false','tick',False),
    ('5,25,40 10 * * 1-5','false','tick',False),
    ('55 10 * * 1-5','false','tick',False),
    ('25 16 * * *','false','tick',False),
    ('45 9 * * 1-5','true','tick',True),
])
def test_actual_workflow_routes_schedule_to_only_intended_step(cron,armed,mode,enabled):
    w=yaml.safe_load(Path('.github/workflows/paper-trial.yml').read_text())
    job=w['jobs']['trial']
    github=SimpleNamespace(repository='zypher-4/trading-bot',ref='refs/heads/main',
                           event_name='schedule',event=SimpleNamespace(schedule=cron))
    context={'github':github,'vars':SimpleNamespace(PAPER_TRIAL_ARMED=armed,PAPER_TRIAL_START=str(START)),
             'inputs':SimpleNamespace(mode='')}
    assert bool(expression(job['if'],**context)) is enabled
    assert expression(job['env']['MODE'],**context)==mode
    context['env']=SimpleNamespace(MODE=mode)
    verification=next(s for s in job['steps'] if s.get('name')=='Separate paper verification')
    tick=next(s for s in job['steps'] if s.get('name')=='Trial tick')
    assert bool(expression(verification['if'],**context))==(mode=='scheduled-smoke')
    assert bool(expression(tick['if'],**context))==(mode=='tick')
    assert 'ALPACA_API_KEY' not in verification['env']
    triggers=w.get('on',w.get(True))['schedule']
    assert {s['cron'] for s in triggers if '24 12' in s['cron']}==SMOKE_SCHEDULES
    assert all(s['timezone']=='America/New_York' for s in triggers)


def context(monkeypatch):
    monkeypatch.setenv('PAPER_TRIAL_ARMED','false')
    monkeypatch.setenv('PAPER_TRIAL_START',str(START))
    monkeypatch.setenv('GITHUB_EVENT_NAME','schedule')
    monkeypatch.setenv('PAPER_TRIGGER_SCHEDULE','50 9 24 12 *')


@pytest.mark.parametrize('stamp,expected', [
    (FIRST,True), (FIRST.astimezone(timezone.utc),True),
    (FIRST-timedelta(days=1),False), (FIRST+timedelta(days=1),False),
    (FIRST.replace(year=2027),False),
    (datetime(2026,12,25,1,0,tzinfo=timezone.utc),True),
])
def test_exact_new_york_date_and_year(monkeypatch,stamp,expected):
    context(monkeypatch)
    assert smoke_submission_enabled('scheduled-smoke',stamp) is expected


@pytest.mark.parametrize('name,value',[
    ('PAPER_TRIAL_ARMED','true'),('PAPER_TRIAL_START','2026-12-29'),
    ('GITHUB_EVENT_NAME','workflow_dispatch'),('PAPER_TRIGGER_SCHEDULE','45 9 * * 1-5'),
])
def test_schedule_guard_fails_closed_on_wrong_context(monkeypatch,name,value):
    from tradingbot.neon_state import StateError
    context(monkeypatch);monkeypatch.setenv(name,value)
    with pytest.raises(StateError):smoke_submission_enabled('scheduled-smoke',FIRST)


def restored(backend,root):
    state=NeonState('verification',backend);state.restore(root,START)
    cfg=make_cfg(logging={'db_path':str(root/'trial.sqlite')})
    return state,cfg,root/'verification.sqlite'


def call(state,cfg,path,paper,stamp=FIRST,**kwargs):
    return verify_paper(cfg,VERIFY_KEYS,path,submit=True,broker=paper,clock=lambda:stamp,
                        checkpoint=state.gate(path.parent),submission_day=SMOKE_DAY,**kwargs)


@pytest.mark.parametrize('outcome',['filled','accepted','partial','timeout','transient','rejected','lost-runner'])
def test_three_fresh_runners_submit_at_most_one_ten_dollar_order(tmp_path,outcome):
    class RunnerLost(BaseException):pass
    backend=MemoryBackend();NeonState('verification',backend).initialize(tmp_path/'seed',START)
    paper=Paper();notionals=[]
    def behavior(order,cid):
        notionals.append(order.notional)
        if outcome=='timeout':raise UnknownSubmission('synthetic timeout')
        if outcome=='transient':raise TransientRejection('synthetic rate limit')
        if outcome=='lost-runner':
            paper.orders[cid]=(order,OrderState('accepted'))
            raise RunnerLost()
        if outcome=='filled':return OrderState('filled','0.1','100','fake')
        return OrderState({'partial':'partially_filled','rejected':'rejected'}.get(outcome,outcome))
    paper.behavior=behavior
    for index,stamp in enumerate([FIRST,FIRST.replace(hour=10,minute=10),FIRST.replace(hour=10,minute=30)]):
        root=tmp_path/f'runner-{index}';state,cfg,path=restored(backend,root)
        try:call(state,cfg,path,paper,stamp)
        except RunnerLost:pass
        else:state.checkpoint(root)
        shutil.rmtree(root)
        paper.behavior=None
    assert len(paper.posts)==len(set(paper.posts))==1
    assert notionals==[10.]
    state,cfg,path=restored(backend,tmp_path/'inspection')
    with sqlite3.connect(path) as db:
        assert db.execute('SELECT count(*),sum(attempts) FROM trial_intents').fetchone()==(1,1)
        saved=db.execute('SELECT state,filled_qty,avg_price FROM trial_intents').fetchone()
    if outcome in {'accepted','partial','lost-runner'}:assert saved==('filled','0.1','100')
    if outcome=='timeout':assert saved[0]=='unknown'
    if outcome in {'transient','rejected'}:assert saved[0]=='rejected'
    assert backend.load('trial') is None


def test_ambiguous_order_later_found_filled_is_success_without_repost(tmp_path):
    backend=MemoryBackend();NeonState('verification',backend).initialize(tmp_path/'seed',START)
    paper=Paper()
    def timeout(*_):raise UnknownSubmission('synthetic timeout')
    paper.behavior=timeout
    state,cfg,path=restored(backend,tmp_path/'first')
    assert call(state,cfg,path,paper)=='unresolved';state.checkpoint(path.parent)
    cid=paper.posts[0]
    from tradingbot.portfolio import Order
    paper.orders[cid]=(Order(cfg.universe[0],'buy',10.,0.,.0001),OrderState('filled','0.1','100','fake'))
    state,cfg,path=restored(backend,tmp_path/'later')
    assert call(state,cfg,path,paper,FIRST.replace(hour=10,minute=10))=='filled'
    assert len(paper.posts)==1


@pytest.mark.parametrize('stamp', [FIRST.replace(hour=10,minute=45),FIRST.replace(hour=11),
                                    FIRST.replace(hour=9,minute=44),FIRST+timedelta(days=1)])
def test_no_submission_outside_date_or_window(tmp_path,stamp):
    paper=Paper();cfg=make_cfg(logging={'db_path':str(tmp_path/'trial.sqlite')})
    kwargs=dict(submit=True,broker=paper,clock=lambda:stamp,submission_day=SMOKE_DAY)
    if stamp.date()!=SMOKE_DAY:
        with pytest.raises(ValueError):verify_paper(cfg,VERIFY_KEYS,tmp_path/'verification.sqlite',**kwargs)
    else:verify_paper(cfg,VERIFY_KEYS,tmp_path/'verification.sqlite',**kwargs)
    assert not paper.posts


@pytest.mark.parametrize('later',[FIRST.replace(hour=10,minute=45),FIRST+timedelta(days=4)])
def test_exact_date_and_deadline_rechecked_after_checkpoint(tmp_path,later):
    paper=Paper();cfg=make_cfg(logging={'db_path':str(tmp_path/'trial.sqlite')});clock=[FIRST]
    def slow(_):clock[0]=later
    verify_paper(cfg,VERIFY_KEYS,tmp_path/'verification.sqlite',submit=True,broker=paper,
                 clock=lambda:clock[0],checkpoint=slow,submission_day=SMOKE_DAY)
    assert not paper.posts


def test_checkpoint_failure_prevents_verification_post(tmp_path):
    backend=MemoryBackend();NeonState('verification',backend).initialize(tmp_path/'seed',START)
    state,cfg,path=restored(backend,tmp_path/'runner');paper=Paper();backend.fail_write=True
    with pytest.raises(Exception):call(state,cfg,path,paper)
    assert not paper.posts


def test_scheduled_mode_reuses_verification_stream_and_only_test_status(monkeypatch,tmp_path,capsys):
    import sys
    import tradingbot.github_runner as driver
    context(monkeypatch)
    monkeypatch.setenv('GITHUB_REPOSITORY','zypher-4/trading-bot')
    monkeypatch.setenv('GITHUB_REF','refs/heads/main')
    monkeypatch.setenv('NEON_DATABASE_URL','synthetic')
    monkeypatch.setattr(sys,'argv',['runner','scheduled-smoke'])
    class Clock:
        @staticmethod
        def now(_):return FIRST
    monkeypatch.setattr(driver,'datetime',Clock)
    backend=MemoryBackend();NeonState('verification',backend).initialize(tmp_path/'seed',START)
    monkeypatch.setattr(driver,'PostgresSnapshots',lambda *_:backend)
    monkeypatch.setattr(driver,'env_secrets',lambda **kw:VERIFY_KEYS if kw=={'smoke':True} else pytest.fail('scored secrets'))
    paper=Paper()
    def verify(*args,**kwargs):
        assert kwargs['submit'] and kwargs['submission_day']==SMOKE_DAY
        return verify_paper(*args,**kwargs,broker=paper,clock=lambda:FIRST)
    monkeypatch.setattr(driver,'verify_paper',verify)
    monkeypatch.setattr(driver,'run_trial',lambda *_:pytest.fail('scored trial execution'))
    for _ in range(3):assert driver.main()==0
    assert len(paper.posts)==1 and backend.load('trial') is None
    assert capsys.readouterr().out=='Paper verification: filled.\n'*3


def test_scheduled_mode_on_another_date_skips_before_database(monkeypatch,capsys):
    import sys
    import tradingbot.github_runner as driver
    context(monkeypatch)
    monkeypatch.setenv('GITHUB_REPOSITORY','zypher-4/trading-bot')
    monkeypatch.setenv('GITHUB_REF','refs/heads/main')
    monkeypatch.setattr(sys,'argv',['runner','scheduled-smoke'])
    class Clock:
        @staticmethod
        def now(_):return FIRST.replace(year=2027)
    monkeypatch.setattr(driver,'datetime',Clock)
    monkeypatch.setattr(driver,'PostgresSnapshots',lambda *_:pytest.fail('outside-date database access'))
    assert driver.main()==0
    assert capsys.readouterr().out=='Paper verification: skipped.\n'
