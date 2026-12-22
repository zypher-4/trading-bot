"""Real Postgres offline tests. Temporary cluster listens on a private Unix socket only."""
from dataclasses import replace
from datetime import date
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile

import psycopg
import pytest

from tradingbot.neon_state import NeonState, PostgresSnapshots, StateConflict, StateError, storage_test


@pytest.fixture(scope='module')
def cluster():
    candidates=[Path('/opt/homebrew/opt/postgresql@14/bin'),Path('/usr/lib/postgresql/16/bin'),
                Path('/usr/lib/postgresql/17/bin'),Path('/usr/lib/postgresql/18/bin')]
    binaries=next((p for p in candidates if (p/'initdb').is_file()),None)
    if binaries is None and shutil.which('initdb'): binaries=Path(shutil.which('initdb')).parent
    if binaries is None: pytest.skip('Native Postgres binaries required for Unix-only integration tests')
    with tempfile.TemporaryDirectory(prefix='paper-pg-',dir='/private/tmp' if Path('/private/tmp').exists() else '/tmp') as temp:
        root=Path(temp); socket=root/'sock'; socket.mkdir(mode=0o700); data=root/'data'
        initialized=subprocess.run([str(binaries/'initdb'),'-D',str(data),'--no-locale','--encoding=UTF8',
                                    '--auth=trust','--username=paper_test_admin'],capture_output=True,text=True)
        if initialized.returncode: pytest.fail('Temporary offline Postgres initialization failed')
        started=subprocess.run([str(binaries/'pg_ctl'),'-D',str(data),'-l',str(root/'postgres.log'),
                                '-o',f"-k {socket} -h '' -p 65431",'-w','start'],capture_output=True,text=True)
        if started.returncode: pytest.fail('Temporary Unix-only Postgres startup failed')
        def admin():
            return psycopg.connect(host=str(socket),port=65431,dbname='postgres',user='paper_test_admin')
        try:
            with admin() as db:
                db.execute(Path('deploy/neon/schema.sql').read_text(),prepare=False)
            yield socket,admin
        finally:
            subprocess.run([str(binaries/'pg_ctl'),'-D',str(data),'-m','immediate','-w','stop'],capture_output=True)


@pytest.fixture
def backend(cluster):
    socket,admin=cluster
    with admin() as db: db.execute('TRUNCATE paper_runtime.snapshot_versions,paper_runtime.streams')
    def connector(dsn,**kwargs):
        assert kwargs['sslmode']=='verify-full'
        assert Path(kwargs['sslrootcert']).is_file()
        # Test-only injection: local Unix IPC, no external server or insecure production switch.
        return psycopg.connect(host=str(socket),port=65431,dbname='postgres',user='paper_runner',
                               options=kwargs['options'],prepare_threshold=None)
    return PostgresSnapshots('postgresql://paper_runner:synthetic@ep-offline.neon.tech/postgres?sslmode=require',
                             connector=connector)


def test_real_postgres_storage_round_trip_and_stale_rejection(backend,tmp_path):
    storage_test(backend,tmp_path)
    assert backend.load('storage-test').version==2
    assert backend.load('trial') is None and backend.load('verification') is None


def test_sql_cas_rejects_stale_writer(backend,tmp_path):
    first=NeonState('trial',backend); first.initialize(tmp_path/'seed',date(2025,3,12))
    stale=NeonState('trial',backend); stale.restore(tmp_path/'stale',date(2025,3,12))
    first.checkpoint(tmp_path/'seed')
    with pytest.raises(StateConflict): stale.checkpoint(tmp_path/'stale')
    assert backend.load('trial').version==2


def test_runtime_role_cannot_read_write_tables_or_create_objects(backend):
    for sql in ['SELECT * FROM paper_runtime.snapshot_versions',
                "UPDATE paper_runtime.streams SET head_version=0",
                'CREATE TABLE paper_runtime.bypass(value INTEGER)']:
        with backend.connect() as db:
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                db.execute(sql)
    with backend.connect() as db:
        assert db.execute('SELECT * FROM paper_runtime.final_reports').fetchall()==[]


def test_server_rejects_wrong_digest_and_null_expected(backend,tmp_path):
    state=NeonState('trial',backend); state.initialize(tmp_path,date(2025,3,12))
    saved=backend.load('trial')
    with pytest.raises(StateError): backend.save('trial',1,replace(saved,digest='0'*64))
    with pytest.raises(StateError): backend.save('trial',None,saved)
    assert backend.load('trial').version==1


def test_snapshot_retention_is_bounded(backend,tmp_path,cluster):
    state=NeonState('trial',backend); state.initialize(tmp_path,date(2025,3,12))
    saved=backend.load('trial')
    version=1
    for _ in range(70): version=backend.save('trial',version,saved)
    with cluster[1]() as db:
        assert db.execute('SELECT count(*) FROM paper_runtime.snapshot_versions').fetchone()[0]==64
    assert backend.load('trial').version==71


def test_report_view_is_private_and_readable(backend,tmp_path):
    storage_test(backend,tmp_path)
    with backend.connect() as db:
        row=db.execute("SELECT report_markdown FROM paper_runtime.final_reports WHERE stream='storage-test'").fetchone()
    assert row[0]=='# Synthetic storage test\nNo trading data.\n'


def test_tls_configuration_and_owner_dsn_rejected():
    for dsn in ['postgresql://paper_runner:fake@untrusted.example/db',
                'postgresql://neondb_owner:fake@ep-offline.neon.tech/db']:
        with pytest.raises(StateError): PostgresSnapshots(dsn)


def test_real_postgres_recovers_after_runner_loss_without_replay(backend,tmp_path):
    import shutil
    from tradingbot.broker import OrderState
    from tradingbot.github_runner import execute_tick,runtime_config
    from tests.test_pipeline import make_cfg,uptrend
    from tests.test_trial import NOW,KEYS,Paper
    class LostRunner(BaseException): pass
    state=NeonState('trial',backend); state.initialize(tmp_path/'seed',NOW.date())
    first=tmp_path/'first'; state.restore(first,NOW.date())
    cfg=runtime_config(make_cfg(),first,NOW.date().isoformat()); paper=Paper()
    def lose(order,cid):
        paper.orders[cid]=(order,OrderState('accepted'))
        raise LostRunner()
    paper.behavior=lose
    with pytest.raises(LostRunner): execute_tick(state,first,cfg,KEYS,broker=paper,now=NOW,downloader=uptrend)
    shutil.rmtree(first)
    fresh=tmp_path/'fresh'; state=NeonState('trial',backend); state.restore(fresh,NOW.date())
    cfg=runtime_config(make_cfg(),fresh,NOW.date().isoformat()); paper.behavior=None
    assert execute_tick(state,fresh,cfg,KEYS,broker=paper,now=NOW,downloader=uptrend).status=='filled'
    assert len(paper.posts)==len(set(paper.posts))==8
