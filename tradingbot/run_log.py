"""SQLite run log. One run has many signals, adjustments, orders and fills, keyed by ``run_id``.

Failed runs are logged too. The config snapshot comes from ``AppConfig.snapshot()``, which holds no
secrets.
"""

from __future__ import annotations

import json
import sqlite3
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from tradingbot.broker import Fill
from tradingbot.config import PROJECT_ROOT
from tradingbot.portfolio import Order
from tradingbot.risk import Adjustment

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    run_id          INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp       TEXT NOT NULL,
    mode            TEXT NOT NULL,
    status          TEXT NOT NULL,
    failure_reason  TEXT,
    config_json     TEXT NOT NULL,
    git_commit      TEXT NOT NULL,
    data_summary    TEXT,
    portfolio_value REAL,
    data_date       TEXT,
    note            TEXT,
    account_source  TEXT
);
CREATE TABLE IF NOT EXISTS signals (
    run_id INTEGER NOT NULL REFERENCES runs(run_id),
    stage  TEXT NOT NULL,
    ticker TEXT NOT NULL,
    weight REAL
);
CREATE TABLE IF NOT EXISTS adjustments (
    run_id INTEGER NOT NULL REFERENCES runs(run_id),
    stage  TEXT NOT NULL,
    rule   TEXT NOT NULL,
    action TEXT NOT NULL,
    ticker TEXT,
    before REAL,
    after  REAL,
    reason TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS orders (
    run_id         INTEGER NOT NULL REFERENCES runs(run_id),
    stage          TEXT NOT NULL,
    ticker         TEXT NOT NULL,
    side           TEXT NOT NULL,
    notional       REAL NOT NULL,
    current_weight REAL,
    target_weight  REAL
);
CREATE TABLE IF NOT EXISTS fills (
    run_id          INTEGER NOT NULL REFERENCES runs(run_id),
    ticker          TEXT NOT NULL,
    side            TEXT NOT NULL,
    notional        REAL NOT NULL,
    status          TEXT NOT NULL,
    broker_order_id TEXT,
    detail          TEXT
);
"""


def git_commit_hash(cwd: Path = PROJECT_ROOT) -> str:
    """Current commit hash, or ``"uncommitted"`` if there is none."""
    try:
        out = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=cwd, capture_output=True, text=True, timeout=5, check=True
        )
        return out.stdout.strip() or "uncommitted"
    except (OSError, subprocess.SubprocessError):
        return "uncommitted"


# Columns added after the first release. Older databases get them via ALTER TABLE on open.
_ADDED_RUN_COLUMNS = {"data_date": "TEXT", "note": "TEXT", "account_source": "TEXT"}


class RunLog:
    def __init__(self, db_path: str | Path) -> None:
        if str(db_path) != ":memory:":
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(db_path))
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.conn.executescript(SCHEMA)
        self._migrate()

    def _migrate(self) -> None:
        existing = {row[1] for row in self.conn.execute("PRAGMA table_info(runs)")}
        for column, sql_type in _ADDED_RUN_COLUMNS.items():
            if column not in existing:
                self.conn.execute(f"ALTER TABLE runs ADD COLUMN {column} {sql_type}")
        self.conn.commit()

    def find_traded_run(self, data_date: str) -> int | None:
        """Run id of a successful paper (non dry run) run for this data date, else None.

        Dry runs, failed runs and skipped runs never count: only a run that completed in paper mode.
        """
        row = self.conn.execute(
            "SELECT run_id FROM runs WHERE mode = 'paper' AND status = 'success' AND data_date = ? "
            "ORDER BY run_id LIMIT 1",
            (data_date,),
        ).fetchone()
        return int(row[0]) if row else None

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> RunLog:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def start_run(self, mode: str, config_snapshot: dict[str, Any], git_commit: str | None = None) -> int:
        cur = self.conn.execute(
            "INSERT INTO runs (timestamp, mode, status, config_json, git_commit) VALUES (?, ?, 'running', ?, ?)",
            (
                datetime.now(timezone.utc).isoformat(timespec="seconds"),
                mode,
                json.dumps(config_snapshot, sort_keys=True),
                git_commit or git_commit_hash(),
            ),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def log_signals(self, run_id: int, weights: dict[str, float], stage: str) -> None:
        self.conn.executemany(
            "INSERT INTO signals VALUES (?, ?, ?, ?)",
            [(run_id, stage, t, _finite(w)) for t, w in weights.items()],
        )
        self.conn.commit()

    def log_adjustments(self, run_id: int, stage: str, adjustments: list[Adjustment]) -> None:
        self.conn.executemany(
            "INSERT INTO adjustments VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (run_id, stage, a.rule, a.action, a.ticker, _finite(a.before), _finite(a.after), a.reason)
                for a in adjustments
            ],
        )
        self.conn.commit()

    def log_orders(self, run_id: int, stage: str, orders: list[Order]) -> None:
        self.conn.executemany(
            "INSERT INTO orders VALUES (?, ?, ?, ?, ?, ?, ?)",
            [(run_id, stage, o.ticker, o.side, o.notional, o.current_weight, o.target_weight) for o in orders],
        )
        self.conn.commit()

    def log_fills(self, run_id: int, fills: list[Fill]) -> None:
        self.conn.executemany(
            "INSERT INTO fills VALUES (?, ?, ?, ?, ?, ?, ?)",
            [(run_id, f.ticker, f.side, f.notional, f.status, f.broker_order_id, f.detail) for f in fills],
        )
        self.conn.commit()

    def finish_run(
        self,
        run_id: int,
        status: str,
        failure_reason: str | None = None,
        data_summary: dict[str, Any] | None = None,
        portfolio_value: float | None = None,
        data_date: str | None = None,
        note: str | None = None,
        account_source: str | None = None,
    ) -> None:
        self.conn.execute(
            "UPDATE runs SET status=?, failure_reason=?, data_summary=?, portfolio_value=?, "
            "data_date=?, note=?, account_source=? WHERE run_id=?",
            (
                status,
                failure_reason,
                json.dumps(data_summary, sort_keys=True) if data_summary is not None else None,
                portfolio_value,
                data_date,
                note,
                account_source,
                run_id,
            ),
        )
        self.conn.commit()


def _finite(x: float | None) -> float | None:
    """SQLite stores NaN as NULL; make that explicit and keep inf out of the log."""
    if x is None or x != x or x in (float("inf"), float("-inf")):
        return None
    return float(x)
