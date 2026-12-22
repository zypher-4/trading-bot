"""Private, bounded, versioned SQLite checkpoints in Neon. Never writes state into Git."""
from dataclasses import dataclass
from datetime import date
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import zlib

import certifi
import psycopg
from psycopg.conninfo import conninfo_to_dict
from psycopg.types.json import Jsonb

from tradingbot.trial_store import CheckpointError, atomic_write

MAX_RAW = 8 * 1024 * 1024
MAX_PAYLOAD = 1024 * 1024
KINDS = {'trial': 'trial.sqlite', 'verification': 'verification.sqlite', 'storage-test': 'synthetic.sqlite'}


class StateError(RuntimeError):
    pass


class MissingState(StateError):
    pass


class StateConflict(StateError):
    pass


@dataclass(frozen=True)
class Snapshot:
    version: int
    start: date
    payload: bytes
    digest: str
    raw_digest: str
    report: str | None
    heartbeat: dict | None


def sqlite_bytes(path):
    path = Path(path)
    if not path.is_file() or path.is_symlink():
        raise StateError('State database missing or invalid')
    with sqlite3.connect(f'file:{path}?mode=ro', uri=True) as source, sqlite3.connect(':memory:') as backup:
        source.backup(backup)
        if backup.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
            raise StateError('SQLite integrity check failed')
        raw = backup.serialize()
    if len(raw) > MAX_RAW:
        raise StateError('Snapshot exceeds the free-plan size bound')
    return raw


def pack(raw, start, report=None, heartbeat=None):
    if len(raw) > MAX_RAW or not raw.startswith(b'SQLite format 3\0'):
        raise StateError('Invalid SQLite snapshot')
    payload = zlib.compress(raw, 9)
    if len(payload) > MAX_PAYLOAD:
        raise StateError('Compressed snapshot exceeds the free-plan size bound')
    if report is not None and len(report.encode()) > 262144:
        raise StateError('Report exceeds size bound')
    if heartbeat is not None and len(json.dumps(heartbeat).encode()) > 65536:
        raise StateError('Heartbeat exceeds size bound')
    return Snapshot(0, start, payload, hashlib.sha256(payload).hexdigest(),
                    hashlib.sha256(raw).hexdigest(), report, heartbeat)


def unpack(snapshot):
    if len(snapshot.payload) > MAX_PAYLOAD or hashlib.sha256(snapshot.payload).hexdigest() != snapshot.digest:
        raise StateError('Snapshot checksum mismatch')
    decoder = zlib.decompressobj()
    try:
        raw = decoder.decompress(snapshot.payload, MAX_RAW + 1)
    except zlib.error:
        raise StateError('Invalid compressed snapshot') from None
    if (len(raw) > MAX_RAW or not decoder.eof or decoder.unused_data or decoder.unconsumed_tail
            or not raw.startswith(b'SQLite format 3\0') or hashlib.sha256(raw).hexdigest() != snapshot.raw_digest):
        raise StateError('Invalid restored snapshot')
    return raw


class PostgresSnapshots:
    def __init__(self, dsn, connector=None):
        try:
            params = conninfo_to_dict(dsn)
            if (not params.get('host', '').endswith('.neon.tech') or params.get('user') != 'paper_runner'
                    or not params.get('password') or any(k in params for k in ('hostaddr', 'service'))):
                raise ValueError()
        except Exception:
            raise StateError('A limited-role Neon connection secret is required') from None
        self._dsn = dsn
        self._connector = connector or psycopg.connect

    def connect(self):
        connection = None
        try:
            connection = self._connector(self._dsn, sslmode='verify-full', sslrootcert=certifi.where(),
                                         connect_timeout=15, prepare_threshold=None,
                                         options='-c statement_timeout=15000 -c lock_timeout=5000 -c idle_in_transaction_session_timeout=15000')
            row = connection.execute("""SELECT current_user,
              r.rolsuper OR r.rolcreatedb OR r.rolcreaterole OR r.rolreplication OR r.rolbypassrls
                OR EXISTS (SELECT FROM pg_catalog.pg_roles p WHERE p.rolname='neon_superuser'
                           AND pg_catalog.pg_has_role(current_user,p.oid,'MEMBER'))
                OR pg_catalog.has_schema_privilege(current_user,'paper_runtime','CREATE')
              FROM pg_catalog.pg_roles r WHERE r.rolname=current_user""").fetchone()
            if row != ('paper_runner', False):
                connection.close()
                raise StateError('Database role is not limited')
            return connection
        except Exception:
            if connection is not None:
                connection.close()
            raise StateError('Verified limited-role database connection unavailable') from None

    def load(self, kind):
        try:
            with self.connect() as connection:
                row = connection.execute('SELECT * FROM paper_runtime.read_snapshot(%s)', (kind,)).fetchone()
            return Snapshot(row[0], row[1], bytes(row[2]), row[3], row[4], row[5], row[6]) if row else None
        except Exception:
            raise StateError('Private checkpoint read unavailable') from None

    def save(self, kind, expected, snapshot):
        try:
            with self.connect() as connection:
                row = connection.execute('SELECT paper_runtime.put_snapshot(%s,%s,%s,%s,%s,%s,%s,%s)',
                                         (kind, snapshot.start, expected, snapshot.payload, snapshot.digest,
                                          snapshot.raw_digest, snapshot.report,
                                          Jsonb(snapshot.heartbeat) if snapshot.heartbeat is not None else None)).fetchone()
            return row[0]
        except psycopg.errors.SerializationFailure:
            raise StateConflict('Stale snapshot writer') from None
        except Exception:
            raise StateError('Private checkpoint write unavailable') from None


class NeonState:
    def __init__(self, kind, backend):
        if kind not in KINDS:
            raise StateError('Invalid snapshot stream')
        self.kind, self.backend = kind, backend
        self.expected = None
        self.start = None

    def initialize(self, directory, start):
        if self.backend.load(self.kind) is not None:
            raise StateError('Stream already exists; initialization refused')
        directory = Path(directory)
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / KINDS[self.kind]
        if path.exists():
            raise StateError('Initialization requires a new local database')
        with sqlite3.connect(path) as db:
            db.execute('CREATE TABLE state_origin(version INTEGER NOT NULL)')
            db.execute('INSERT INTO state_origin VALUES(1)')
        self.start, self.expected = start, 0
        self.checkpoint(directory)

    def restore(self, directory, start):
        snapshot = self.backend.load(self.kind)
        if snapshot is None:
            raise MissingState('Checkpoint not initialized; automatic reset is forbidden')
        if snapshot.start != start:
            raise StateError('Persisted start date changed')
        raw = unpack(snapshot)
        directory = Path(directory)
        directory.mkdir(parents=True, exist_ok=True)
        fd, temp = tempfile.mkstemp(dir=directory, prefix='.restore-')
        try:
            with os.fdopen(fd, 'wb') as stream:
                stream.write(raw); stream.flush(); os.fsync(stream.fileno())
            with sqlite3.connect(temp) as db:
                if db.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
                    raise StateError('Restored SQLite integrity failed')
            os.replace(temp, directory / KINDS[self.kind])
        finally:
            if os.path.exists(temp): os.unlink(temp)
        if self.kind == 'trial':
            artifacts = directory / 'paper-trial-artifacts'
            if snapshot.report is not None:
                atomic_write(artifacts / 'final-report.md', snapshot.report)
            if snapshot.heartbeat is not None:
                atomic_write(artifacts / 'heartbeat.json', json.dumps(snapshot.heartbeat))
        self.start, self.expected = start, snapshot.version

    def checkpoint(self, directory):
        if self.expected is None or self.start is None:
            raise StateError('State must be initialized or restored')
        directory = Path(directory)
        raw = sqlite_bytes(directory / KINDS[self.kind])
        report = heartbeat = None
        if self.kind == 'trial':
            artifacts = directory / 'paper-trial-artifacts'
            if (artifacts / 'final-report.md').is_file():
                report = (artifacts / 'final-report.md').read_text()
            if (artifacts / 'heartbeat.json').is_file():
                heartbeat = json.loads((artifacts / 'heartbeat.json').read_text())
        elif self.kind == 'storage-test' and (directory / 'synthetic-report.md').is_file():
            report = (directory / 'synthetic-report.md').read_text()
        snapshot = pack(raw, self.start, report, heartbeat)
        version = self.backend.save(self.kind, self.expected, snapshot)
        # Fresh connection/read AFTER commit; never treat an unconfirmed commit as durable.
        confirmed = self.backend.load(self.kind)
        if (confirmed is None or confirmed.version != version or confirmed.start != snapshot.start
                or confirmed.digest != snapshot.digest or confirmed.raw_digest != snapshot.raw_digest
                or confirmed.report != report or confirmed.heartbeat != heartbeat
                or unpack(confirmed) != raw):
            raise StateError('Checkpoint acknowledgement unavailable')
        self.expected = version

    def gate(self, directory):
        def checkpoint(store):
            try:
                path = store.db.execute('PRAGMA database_list').fetchone()[2]
                if Path(path).resolve() != (Path(directory) / KINDS[self.kind]).resolve():
                    raise StateError('Wrong checkpoint stream')
                self.checkpoint(directory)
            except Exception:
                raise CheckpointError('Private checkpoint could not be confirmed') from None
        return checkpoint


def storage_test(backend, directory):
    """Synthetic namespace only: no account secrets, broker objects, or scored trial rows."""
    directory = Path(directory)
    start = date(2000, 1, 1)
    first = NeonState('storage-test', backend)
    try:
        first.restore(directory / 'first', start)
    except MissingState:
        first.initialize(directory / 'first', start)
    stale = NeonState('storage-test', backend)
    stale.restore(directory / 'stale', start)
    with sqlite3.connect(directory / 'first' / 'synthetic.sqlite') as db:
        db.execute('CREATE TABLE IF NOT EXISTS synthetic_probe(value INTEGER)')
        db.execute('DELETE FROM synthetic_probe')
        db.execute('INSERT INTO synthetic_probe VALUES(2)')
    (directory / 'first' / 'synthetic-report.md').write_text('# Synthetic storage test\nNo trading data.\n')
    first.checkpoint(directory / 'first')
    try:
        stale.checkpoint(directory / 'stale')
    except StateConflict:
        pass
    else:
        raise StateError('Stale-write rejection was not verified')
    restored = NeonState('storage-test', backend)
    restored.restore(directory / 'fresh', start)
    with sqlite3.connect(directory / 'fresh' / 'synthetic.sqlite') as db:
        if db.execute('SELECT value FROM synthetic_probe').fetchone() != (2,):
            raise StateError('Synthetic round trip failed')
    saved = backend.load('storage-test')
    if saved.report != '# Synthetic storage test\nNo trading data.\n':
        raise StateError('Private report round trip failed')


def main():
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode', choices=['report'])
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    try:
        backend = PostgresSnapshots(os.environ['NEON_DATABASE_URL'])
        snapshot = backend.load('trial')
        if snapshot is None or snapshot.report is None:
            print('Private report is not available yet.')
            return 1
        atomic_write(args.output, snapshot.report)
        print('Private report saved.')
        return 0
    except Exception:
        print('Private report retrieval failed.')
        return 1


if __name__ == '__main__':
    os.umask(0o077)
    raise SystemExit(main())
