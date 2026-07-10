from __future__ import annotations

import sqlite3
import time
from pathlib import Path

from .state import TERMINAL_STATES, JobState

_TERMINAL_VALUES = {s.value for s in TERMINAL_STATES}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    adapter_id TEXT NOT NULL,
    state TEXT NOT NULL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    idempotency_key TEXT,
    state TEXT NOT NULL,
    error_kind TEXT,
    diagnostic TEXT,
    created_at REAL NOT NULL,
    started_at REAL,
    finished_at REAL,
    FOREIGN KEY (session_id) REFERENCES sessions (id)
);
CREATE UNIQUE INDEX IF NOT EXISTS jobs_idempotency
    ON jobs (session_id, idempotency_key)
    WHERE idempotency_key IS NOT NULL;
"""


class Store:
    """Minimal SQLite persistence for non-sensitive session/job metadata.

    Prompts, replies, cookies and tokens are never written here.
    """

    def __init__(self, path: Path | str) -> None:
        if isinstance(path, Path):
            path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(_SCHEMA)
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()

    def create_session(self, session_id: str, adapter_id: str) -> None:
        now = time.time()
        self._conn.execute(
            "INSERT INTO sessions (id, adapter_id, state, created_at, updated_at)"
            " VALUES (?, ?, 'idle', ?, ?)",
            (session_id, adapter_id, now, now),
        )
        self._conn.commit()

    def get_session(self, session_id: str) -> sqlite3.Row | None:
        cur = self._conn.execute("SELECT * FROM sessions WHERE id = ?", (session_id,))
        return cur.fetchone()

    def set_session_state(self, session_id: str, state: str) -> None:
        self._conn.execute(
            "UPDATE sessions SET state = ?, updated_at = ? WHERE id = ?",
            (state, time.time(), session_id),
        )
        self._conn.commit()

    def create_job(
        self, job_id: str, session_id: str, idempotency_key: str | None
    ) -> None:
        self._conn.execute(
            "INSERT INTO jobs (id, session_id, idempotency_key, state, created_at)"
            " VALUES (?, ?, ?, ?, ?)",
            (job_id, session_id, idempotency_key, JobState.QUEUED.value, time.time()),
        )
        self._conn.commit()

    def find_job_by_idempotency(
        self, session_id: str, idempotency_key: str
    ) -> sqlite3.Row | None:
        cur = self._conn.execute(
            "SELECT * FROM jobs WHERE session_id = ? AND idempotency_key = ?",
            (session_id, idempotency_key),
        )
        return cur.fetchone()

    def get_job(self, job_id: str) -> sqlite3.Row | None:
        cur = self._conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,))
        return cur.fetchone()

    def update_job(
        self,
        job_id: str,
        state: JobState,
        error_kind: str | None = None,
        diagnostic: str | None = None,
    ) -> None:
        now = time.time()
        started = now if state == JobState.PREPARING_BROWSER else None
        finished = now if state.value in _TERMINAL_VALUES else None
        self._conn.execute(
            "UPDATE jobs SET state = ?,"
            " error_kind = COALESCE(?, error_kind),"
            " diagnostic = COALESCE(?, diagnostic),"
            " started_at = COALESCE(started_at, ?),"
            " finished_at = COALESCE(?, finished_at)"
            " WHERE id = ?",
            (state.value, error_kind, diagnostic, started, finished, job_id),
        )
        self._conn.commit()

