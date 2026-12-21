"""Durable trial ledger, additive to the original run log. No broker I/O in transactions."""
from contextlib import contextmanager
from dataclasses import asdict
from datetime import datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile

from tradingbot.run_log import RunLog

SCHEMA = """
CREATE TABLE IF NOT EXISTS trials (
 name TEXT NOT NULL, scope TEXT NOT NULL, start TEXT NOT NULL, cutoff TEXT NOT NULL,
 config_hash TEXT NOT NULL, initial_equity REAL, initial_at TEXT,
 PRIMARY KEY(name, scope));
CREATE TABLE IF NOT EXISTS trial_sessions (
 name TEXT NOT NULL, scope TEXT NOT NULL, day TEXT NOT NULL, signal_day TEXT NOT NULL,
 status TEXT NOT NULL DEFAULT 'claimed', decision TEXT NOT NULL DEFAULT 'trade',
 planned INTEGER NOT NULL DEFAULT 0, halted INTEGER NOT NULL DEFAULT 0,
 failures INTEGER NOT NULL DEFAULT 0, reason TEXT, updated TEXT NOT NULL,
 PRIMARY KEY(name, scope, day), FOREIGN KEY(name, scope) REFERENCES trials(name, scope));
CREATE TABLE IF NOT EXISTS trial_intents (
 name TEXT NOT NULL, scope TEXT NOT NULL, day TEXT NOT NULL, leg INTEGER NOT NULL,
 client_id TEXT NOT NULL UNIQUE, order_json TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'planned',
 attempts INTEGER NOT NULL DEFAULT 0, broker_id TEXT, filled_qty TEXT NOT NULL DEFAULT '0',
 avg_price TEXT, updated TEXT NOT NULL,
 PRIMARY KEY(name, scope, day, leg),
 FOREIGN KEY(name, scope, day) REFERENCES trial_sessions(name, scope, day));
CREATE TABLE IF NOT EXISTS trial_order_events (
 client_id TEXT NOT NULL REFERENCES trial_intents(client_id), timestamp TEXT NOT NULL,
 state TEXT NOT NULL, filled_qty TEXT NOT NULL, avg_price TEXT);
CREATE TABLE IF NOT EXISTS trial_marks (
 name TEXT NOT NULL, scope TEXT NOT NULL, day TEXT NOT NULL, equity REAL NOT NULL,
 close_at TEXT NOT NULL, source TEXT NOT NULL, PRIMARY KEY(name, scope, day),
 FOREIGN KEY(name, scope) REFERENCES trials(name, scope));
CREATE TABLE IF NOT EXISTS trial_reports (
 name TEXT NOT NULL, scope TEXT NOT NULL, body TEXT NOT NULL, complete INTEGER NOT NULL,
 updated TEXT NOT NULL, PRIMARY KEY(name, scope),
 FOREIGN KEY(name, scope) REFERENCES trials(name, scope));
"""


class AlreadyRunning(RuntimeError):
    pass


class CheckpointError(RuntimeError):
    """Remote durability could not be confirmed. No broker POST may follow."""


@contextmanager
def execution_lock(db_path):
    path = Path(str(Path(db_path).resolve()) + '.lock')
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a') as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise AlreadyRunning('Execution already active') from None
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def atomic_write(path: Path, content: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix='.' + path.name, dir=path.parent)
    try:
        with os.fdopen(fd, 'w') as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


class TrialStore:
    def __init__(self, path, name, scope, checkpoint=None):
        self.log = RunLog(path)  # preserves and migrates existing runs/signals/orders/fills
        self.db = self.log.conn
        self.db.row_factory = sqlite3.Row
        self.db.execute('PRAGMA busy_timeout=5000')
        self.db.execute('PRAGMA synchronous=FULL')
        self.db.executescript(SCHEMA)
        self.key = (name, scope)
        self.remote_checkpoint = checkpoint

    def checkpoint(self):
        if self.remote_checkpoint is not None:
            try:
                self.remote_checkpoint(self)
            except Exception:
                raise CheckpointError('Durable checkpoint unavailable') from None

    def close(self):
        self.log.close()

    def ensure_trial(self, start, cutoff, config_hash):
        with self.db:
            self.db.execute('INSERT OR IGNORE INTO trials(name,scope,start,cutoff,config_hash) VALUES(?,?,?,?,?)',
                            (*self.key, start.isoformat(), cutoff.isoformat(), config_hash))
            row = self.trial()
            if (row['start'], row['cutoff'], row['config_hash']) != (start.isoformat(), cutoff.isoformat(), config_hash):
                raise ValueError('Persisted trial configuration changed; restore configuration')

    def trial(self):
        return self.db.execute('SELECT * FROM trials WHERE name=? AND scope=?', self.key).fetchone()

    def claim(self, day, signal_day, now):
        # Unique composite primary key plus immediate transaction = atomic claim across connections.
        try:
            self.db.execute('BEGIN IMMEDIATE')
            self.db.execute('INSERT OR IGNORE INTO trial_sessions(name,scope,day,signal_day,updated) VALUES(?,?,?,?,?)',
                            (*self.key, day, signal_day, now.isoformat()))
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise
        return self.session(day)

    def session(self, day):
        return self.db.execute('SELECT * FROM trial_sessions WHERE name=? AND scope=? AND day=?',
                               (*self.key, day)).fetchone()

    def sessions(self):
        return self.db.execute('SELECT * FROM trial_sessions WHERE name=? AND scope=? ORDER BY day', self.key).fetchall()

    def update_session(self, day, now, **fields):
        allowed = {'status', 'decision', 'planned', 'halted', 'failures', 'reason'}
        if not fields.keys() <= allowed:
            raise ValueError('Invalid session field')
        fields['updated'] = now.isoformat()
        with self.db:
            self.db.execute('UPDATE trial_sessions SET ' + ','.join(f'{key}=?' for key in fields)
                            + ' WHERE name=? AND scope=? AND day=?', (*fields.values(), *self.key, day))

    def plan(self, day, orders, equity, now, decision):
        with self.db:
            self.db.execute('UPDATE trials SET initial_equity=?, initial_at=? WHERE name=? AND scope=? AND initial_at IS NULL',
                            (equity, now.isoformat(), *self.key))
            for leg, order in enumerate(orders):
                seed = json.dumps([*self.key, day, leg])
                client_id = 'tb-' + hashlib.sha256(seed.encode()).hexdigest()[:40]
                self.db.execute('INSERT INTO trial_intents(name,scope,day,leg,client_id,order_json,updated) VALUES(?,?,?,?,?,?,?)',
                                (*self.key, day, leg, client_id, json.dumps(asdict(order)), now.isoformat()))
            self.db.execute('UPDATE trial_sessions SET planned=1,decision=?,updated=? WHERE name=? AND scope=? AND day=?',
                            (decision, now.isoformat(), *self.key, day))

    def intents(self, day=None):
        clause = ' AND day=?' if day is not None else ''
        args = (*self.key, day) if day is not None else self.key
        return self.db.execute('SELECT * FROM trial_intents WHERE name=? AND scope=?' + clause + ' ORDER BY day,leg', args).fetchall()

    def state(self, client_id, state, now, observation=None, attempt=False):
        with self.db:
            self.db.execute('UPDATE trial_intents SET state=?,updated=?,attempts=attempts+? WHERE client_id=?',
                            (state, now.isoformat(), int(attempt), client_id))
            if observation:
                self.db.execute('UPDATE trial_intents SET broker_id=?,filled_qty=?,avg_price=? WHERE client_id=?',
                                (observation.broker_order_id, observation.filled_qty, observation.filled_avg_price, client_id))
            row = self.db.execute('SELECT * FROM trial_intents WHERE client_id=?', (client_id,)).fetchone()
            self.db.execute('INSERT INTO trial_order_events VALUES(?,?,?,?,?)',
                            (client_id, now.isoformat(), state, row['filled_qty'], row['avg_price']))

    def mark(self, day, equity, close_at):
        with self.db:
            self.db.execute('INSERT OR REPLACE INTO trial_marks VALUES(?,?,?,?,?,?)',
                            (*self.key, day, equity, close_at.isoformat(), 'alpaca_daily_equity'))

    def marks(self):
        return self.db.execute('SELECT * FROM trial_marks WHERE name=? AND scope=? ORDER BY day', self.key).fetchall()

    def report(self):
        return self.db.execute('SELECT * FROM trial_reports WHERE name=? AND scope=?', self.key).fetchone()

    def save_report(self, body, complete, now):
        with self.db:
            self.db.execute('INSERT OR REPLACE INTO trial_reports VALUES(?,?,?,?,?)',
                            (*self.key, body, int(complete), now.isoformat()))
