"""Private Git state branch. Only temporary clones are mutated, never the source checkout."""
import base64
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import tempfile

from tradingbot.trial_store import CheckpointError

BRANCH = 'paper-state'
DATABASES = ('trial.sqlite', 'verification.sqlite')


class StateError(RuntimeError):
    pass


def sqlite_backup(source, target):
    """Use SQLite backup, not a copy of a potentially live database/WAL."""
    source, target = Path(source), Path(target)
    if not source.is_file() or source.is_symlink():
        raise StateError('State database missing or invalid')
    with sqlite3.connect(f'file:{source}?mode=ro', uri=True) as src, sqlite3.connect(target) as dst:
        if src.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
            raise StateError('State database integrity check failed')
        src.backup(dst)


class GitState:
    def __init__(self, repository, workdir, *, privacy_guard, token=None):
        self.repository = str(repository)
        self.path = Path(workdir)
        self.privacy_guard = privacy_guard
        self.expected = None
        self.env = dict(os.environ, GIT_TERMINAL_PROMPT='0', GIT_CONFIG_NOSYSTEM='1',
                        GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_COUNT='1',
                        GIT_CONFIG_KEY_0='core.hooksPath', GIT_CONFIG_VALUE_0=os.devnull)
        if token:
            header = 'AUTHORIZATION: basic ' + base64.b64encode(('x-access-token:' + token).encode()).decode()
            self.env.update(GIT_CONFIG_COUNT='2', GIT_CONFIG_KEY_1='http.https://github.com/.extraheader',
                            GIT_CONFIG_VALUE_1=header)

    def git(self, *args, cwd=None, check=True):
        try:
            result = subprocess.run(['git', *args], cwd=cwd or self.path, env=self.env,
                                    capture_output=True, text=True, timeout=35)
        except Exception:
            raise StateError('Git state operation unavailable') from None
        if check and result.returncode:
            # Never propagate remote URLs, headers, database contents or raw Git stderr.
            raise StateError('Git state operation rejected')
        return result

    def remote_tip(self):
        result = self.git('ls-remote', '--exit-code', self.repository, 'refs/heads/' + BRANCH,
                          cwd=self.path.parent, check=False)
        if result.returncode == 2 and not result.stdout:
            return None
        if result.returncode:
            raise StateError('State branch lookup unavailable')
        fields = result.stdout.split()
        if len(fields) != 2 or not re.fullmatch(r'[0-9a-f]{40,64}', fields[0]):
            raise StateError('Invalid state branch reference')
        return fields[0]

    def configure(self):
        self.git('config', 'user.name', 'paper-trial-bot')
        self.git('config', 'user.email', 'paper-trial-bot@users.noreply.github.com')

    def initialize(self, start):
        self.privacy_guard()
        if self.remote_tip() is not None:
            raise StateError('State branch already exists; initialization refused')
        self.path.mkdir(parents=True)
        self.git('init', '--initial-branch=' + BRANCH)
        self.configure()
        for name in DATABASES:
            with sqlite3.connect(self.path / name) as db:
                db.execute('CREATE TABLE state_origin(version INTEGER NOT NULL)')
                db.execute('INSERT INTO state_origin VALUES(1)')
        (self.path / 'manifest.json').write_text(json.dumps({'version': 1, 'start': start,
                                                            'databases': list(DATABASES)}, sort_keys=True))
        self.git('add', '--', 'manifest.json', *DATABASES)
        self.git('commit', '-m', 'Initialize private paper state')
        self.push()

    def restore(self, destination, start):
        self.privacy_guard()
        self.expected = self.remote_tip()
        if self.expected is None:
            raise StateError('Private state branch missing; automatic initialization is forbidden')
        self.git('clone', '--quiet', '--single-branch', '--branch', BRANCH, '--', self.repository, str(self.path),
                 cwd=self.path.parent)
        if self.git('rev-parse', 'HEAD').stdout.strip() != self.expected:
            raise StateError('State changed during restoration')
        self.configure()
        manifest_path = self.path / 'manifest.json'
        if manifest_path.is_symlink():
            raise StateError('Invalid state manifest')
        manifest = json.loads(manifest_path.read_text())
        if manifest != {'version': 1, 'start': start, 'databases': list(DATABASES)}:
            raise StateError('Persisted trial start or state format changed')
        destination = Path(destination)
        destination.mkdir(parents=True, exist_ok=True)
        for name in DATABASES:
            sqlite_backup(self.path / name, destination / name)
        artifacts = self.path / 'paper-trial-artifacts'
        if artifacts.is_symlink():
            raise StateError('Invalid artifact directory')
        if artifacts.exists():
            for name in ('heartbeat.json', 'final-report.md', 'alert.json'):
                source = artifacts / name
                if source.is_symlink():
                    raise StateError('Invalid state artifact')
                if source.is_file():
                    target = destination / 'paper-trial-artifacts' / name
                    target.parent.mkdir(exist_ok=True)
                    shutil.copyfile(source, target)

    def push(self):
        self.privacy_guard()
        if self.remote_tip() != self.expected:
            raise StateError('Private state advanced; refusing to overwrite it')
        head = self.git('rev-parse', 'HEAD').stdout.strip()
        # A normal fast-forward push is atomic and rejects other concurrent writers.
        self.git('push', '--quiet', self.repository, 'HEAD:refs/heads/' + BRANCH)
        if self.remote_tip() != head:
            raise StateError('Private checkpoint acknowledgement unavailable')
        self.expected = head

    def checkpoint(self, live_directory):
        self.privacy_guard()
        if self.expected is None:
            raise StateError('State must be restored before checkpointing')
        live_directory = Path(live_directory)
        for name in DATABASES:
            target = self.path / name
            with tempfile.TemporaryDirectory(dir=self.path.parent) as temp:
                snapshot = Path(temp) / name
                sqlite_backup(live_directory / name, snapshot)
                os.replace(snapshot, target)
        artifacts = live_directory / 'paper-trial-artifacts'
        for name in ('heartbeat.json', 'final-report.md', 'alert.json'):
            source = artifacts / name
            if source.is_file() and not source.is_symlink():
                target = self.path / 'paper-trial-artifacts' / name
                target.parent.mkdir(exist_ok=True)
                shutil.copyfile(source, target)
        self.git('add', '--', *DATABASES, 'paper-trial-artifacts' if (self.path / 'paper-trial-artifacts').exists() else 'manifest.json')
        changed = self.git('diff', '--cached', '--quiet', check=False)
        if changed.returncode not in (0, 1):
            raise StateError('Checkpoint staging failed')
        if changed.returncode:
            self.git('commit', '-m', 'Checkpoint private paper state')
        # Verify even a byte-identical checkpoint: a stale writer must not POST.
        self.push()

    def gate(self, live_directory):
        def checkpoint(store):
            try:
                self.checkpoint(live_directory)
            except Exception:
                raise CheckpointError('Remote state checkpoint failed') from None
        return checkpoint
