from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

from .state import TERMINAL_STATES, JobState

_TERMINAL_VALUES = {s.value for s in TERMINAL_STATES}
LATEST_SCHEMA_VERSION = 6

_SCHEMA = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    applied_at REAL NOT NULL
);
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
CREATE TABLE IF NOT EXISTS job_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL,
    event TEXT NOT NULL,
    data_json TEXT NOT NULL,
    created_at REAL NOT NULL,
    FOREIGN KEY (job_id) REFERENCES jobs (id)
);
CREATE INDEX IF NOT EXISTS job_events_job_time
    ON job_events (job_id, created_at);
CREATE TABLE IF NOT EXISTS app_settings (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS devin_account_state (
    account TEXT PRIMARY KEY,
    state_json TEXT NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS devin_usage_samples (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account TEXT NOT NULL,
    remaining_balance REAL,
    plan TEXT,
    error_kind TEXT,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS devin_usage_account_time
    ON devin_usage_samples (account, created_at);
CREATE TABLE IF NOT EXISTS devin_credentials (
    account TEXT PRIMARY KEY,
    username_hint TEXT NOT NULL,
    secret_blob TEXT NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS api_keys (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    key_hash TEXT NOT NULL UNIQUE,
    prefix TEXT NOT NULL,
    allowed_models_json TEXT NOT NULL,
    concurrency_limit INTEGER NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    expires_at REAL,
    request_count INTEGER NOT NULL DEFAULT 0,
    active_requests INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    last_used_at REAL
);
CREATE TABLE IF NOT EXISTS api_key_usage (
    key_id TEXT NOT NULL,
    model TEXT NOT NULL,
    request_count INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (key_id, model),
    FOREIGN KEY (key_id) REFERENCES api_keys (id)
);
CREATE TABLE IF NOT EXISTS api_key_request_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    key_id TEXT NOT NULL,
    model TEXT NOT NULL,
    created_at REAL NOT NULL,
    FOREIGN KEY (key_id) REFERENCES api_keys (id)
);
CREATE INDEX IF NOT EXISTS api_key_request_time
    ON api_key_request_events (key_id, created_at);
CREATE TABLE IF NOT EXISTS system_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp REAL NOT NULL,
    level TEXT NOT NULL,
    logger TEXT NOT NULL,
    message TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS system_logs_time ON system_logs (timestamp);
CREATE TABLE IF NOT EXISTS alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    severity TEXT NOT NULL,
    kind TEXT NOT NULL,
    source TEXT NOT NULL,
    message TEXT NOT NULL,
    details_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open',
    created_at REAL NOT NULL,
    acknowledged_at REAL
);
CREATE INDEX IF NOT EXISTS alerts_status_time ON alerts (status, created_at);
"""


class Store:
    """SQLite persistence for gateway metadata and encrypted credentials.

    Prompts, replies, cookies, plaintext passwords and plaintext tokens are
    never written here. Devin credentials, when enabled, are DPAPI ciphertext.
    """

    def __init__(self, path: Path | str) -> None:
        if isinstance(path, Path):
            path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(_SCHEMA)
        self._run_migrations()
        self._conn.commit()

    def _ensure_column(self, table: str, column: str, declaration: str) -> None:
        columns = {
            row["name"]
            for row in self._conn.execute(f"PRAGMA table_info({table})").fetchall()
        }
        if column not in columns:
            self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {declaration}")

    def _run_migrations(self) -> None:
        applied = {
            int(row["version"])
            for row in self._conn.execute(
                "SELECT version FROM schema_migrations"
            ).fetchall()
        }
        for version in range(1, LATEST_SCHEMA_VERSION + 1):
            if version in applied:
                continue
            if version >= 4:
                self._ensure_column(
                    "api_keys", "rate_limit_per_minute", "INTEGER NOT NULL DEFAULT 0"
                )
                self._ensure_column(
                    "api_keys", "daily_limit", "INTEGER NOT NULL DEFAULT 0"
                )
            self._conn.execute(
                "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
                (version, time.time()),
            )
        # Keep the latest invariants self-healing even if an externally edited
        # database claims a migration version without the corresponding column.
        self._ensure_column(
            "api_keys", "rate_limit_per_minute", "INTEGER NOT NULL DEFAULT 0"
        )
        self._ensure_column("api_keys", "daily_limit", "INTEGER NOT NULL DEFAULT 0")
        self._conn.execute(f"PRAGMA user_version = {LATEST_SCHEMA_VERSION}")

    def schema_version(self) -> int:
        row = self._conn.execute("PRAGMA user_version").fetchone()
        return int(row[0])

    def close(self) -> None:
        self._conn.close()

    def healthy(self) -> bool:
        return self._conn.execute("SELECT 1").fetchone()[0] == 1

    def get_setting(self, key: str, default: object = None) -> object:
        row = self._conn.execute(
            "SELECT value_json FROM app_settings WHERE key = ?", (key,)
        ).fetchone()
        return json.loads(row["value_json"]) if row is not None else default

    def set_setting(self, key: str, value: object) -> None:
        self._conn.execute(
            "INSERT INTO app_settings (key, value_json, updated_at) VALUES (?, ?, ?)"
            " ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json,"
            " updated_at = excluded.updated_at",
            (key, json.dumps(value, ensure_ascii=False), time.time()),
        )
        self._conn.commit()

    def get_devin_account_state(self, account: str) -> dict[str, object] | None:
        row = self._conn.execute(
            "SELECT state_json FROM devin_account_state WHERE account = ?", (account,)
        ).fetchone()
        return json.loads(row["state_json"]) if row is not None else None

    def set_devin_account_state(self, account: str, state: dict[str, object]) -> None:
        self._conn.execute(
            "INSERT INTO devin_account_state (account, state_json, updated_at)"
            " VALUES (?, ?, ?) ON CONFLICT(account) DO UPDATE SET"
            " state_json = excluded.state_json, updated_at = excluded.updated_at",
            (account, json.dumps(state, ensure_ascii=False), time.time()),
        )
        self._conn.commit()

    def add_devin_usage_sample(self, account: str, usage: dict[str, object]) -> None:
        balance = usage.get("remaining_balance")
        self._conn.execute(
            "INSERT INTO devin_usage_samples"
            " (account, remaining_balance, plan, error_kind, created_at)"
            " VALUES (?, ?, ?, ?, ?)",
            (
                account,
                float(balance) if isinstance(balance, (int, float)) else None,
                usage.get("plan"),
                usage.get("error_kind"),
                time.time(),
            ),
        )
        self._conn.execute(
            "DELETE FROM devin_usage_samples WHERE created_at < ?",
            (time.time() - 90 * 24 * 3600,),
        )
        self._conn.commit()

    def list_devin_usage_samples(
        self, hours: int = 24, account: str = ""
    ) -> list[dict[str, object]]:
        safe_hours = max(1, min(int(hours), 24 * 90))
        params: list[object] = [time.time() - safe_hours * 3600]
        where = "created_at >= ?"
        if account:
            where += " AND account = ?"
            params.append(account)
        rows = self._conn.execute(
            "SELECT account, remaining_balance, plan, error_kind, created_at"
            f" FROM devin_usage_samples WHERE {where} ORDER BY created_at",
            params,
        ).fetchall()
        return [dict(row) for row in rows]

    def set_devin_credentials(
        self, account: str, username_hint: str, secret_blob: str
    ) -> None:
        self._conn.execute(
            "INSERT INTO devin_credentials"
            " (account, username_hint, secret_blob, updated_at) VALUES (?, ?, ?, ?)"
            " ON CONFLICT(account) DO UPDATE SET"
            " username_hint = excluded.username_hint,"
            " secret_blob = excluded.secret_blob, updated_at = excluded.updated_at",
            (account, username_hint, secret_blob, time.time()),
        )
        self._conn.commit()

    def get_devin_credentials(self, account: str) -> dict[str, object] | None:
        row = self._conn.execute(
            "SELECT account, username_hint, secret_blob, updated_at"
            " FROM devin_credentials WHERE account = ?",
            (account,),
        ).fetchone()
        return dict(row) if row is not None else None

    def delete_devin_credentials(self, account: str) -> bool:
        cursor = self._conn.execute(
            "DELETE FROM devin_credentials WHERE account = ?", (account,)
        )
        self._conn.commit()
        return cursor.rowcount > 0

    def create_api_key(
        self,
        key_id: str,
        name: str,
        key_hash: str,
        prefix: str,
        allowed_models: list[str],
        concurrency_limit: int,
        rate_limit_per_minute: int,
        daily_limit: int,
        expires_at: float | None,
    ) -> None:
        self._conn.execute(
            "INSERT INTO api_keys (id, name, key_hash, prefix,"
            " allowed_models_json, concurrency_limit, rate_limit_per_minute,"
            " daily_limit, expires_at, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                key_id,
                name,
                key_hash,
                prefix,
                json.dumps(allowed_models, ensure_ascii=False),
                concurrency_limit,
                rate_limit_per_minute,
                daily_limit,
                expires_at,
                time.time(),
            ),
        )
        self._conn.commit()

    def list_api_keys(self) -> list[dict[str, object]]:
        rows = self._conn.execute(
            "SELECT id, name, prefix, allowed_models_json, concurrency_limit,"
            " rate_limit_per_minute, daily_limit, enabled, expires_at,"
            " request_count, active_requests, created_at,"
            " last_used_at FROM api_keys ORDER BY created_at DESC"
        ).fetchall()
        result: list[dict[str, object]] = []
        for row in rows:
            item = dict(row)
            item["allowed_models"] = json.loads(item.pop("allowed_models_json"))
            item["enabled"] = bool(item["enabled"])
            item["usage_by_model"] = {
                usage["model"]: usage["request_count"]
                for usage in self._conn.execute(
                    "SELECT model, request_count FROM api_key_usage WHERE key_id = ?",
                    (row["id"],),
                ).fetchall()
            }
            result.append(item)
        return result

    def acquire_api_key(self, key_hash: str) -> dict[str, object] | None:
        row = self._conn.execute(
            "SELECT * FROM api_keys WHERE key_hash = ?", (key_hash,)
        ).fetchone()
        if row is None or not row["enabled"]:
            return None
        if row["expires_at"] is not None and float(row["expires_at"]) <= time.time():
            return None
        now = time.time()
        minute_count = self._conn.execute(
            "SELECT COUNT(*) AS count FROM api_key_request_events"
            " WHERE key_id = ? AND created_at >= ?",
            (row["id"], now - 60),
        ).fetchone()["count"]
        day_start = now - (now % 86400)
        daily_count = self._conn.execute(
            "SELECT COUNT(*) AS count FROM api_key_request_events"
            " WHERE key_id = ? AND created_at >= ?",
            (row["id"], day_start),
        ).fetchone()["count"]
        if row["rate_limit_per_minute"] and minute_count >= row["rate_limit_per_minute"]:
            raise RuntimeError("api_key_rate_limit")
        if row["daily_limit"] and daily_count >= row["daily_limit"]:
            raise RuntimeError("api_key_daily_limit")
        updated = self._conn.execute(
            "UPDATE api_keys SET active_requests = active_requests + 1,"
            " request_count = request_count + 1, last_used_at = ?"
            " WHERE id = ? AND active_requests < concurrency_limit",
            (time.time(), row["id"]),
        )
        self._conn.commit()
        if updated.rowcount != 1:
            raise RuntimeError("api_key_concurrency_limit")
        item = dict(row)
        item["allowed_models"] = json.loads(item.pop("allowed_models_json"))
        return item

    def get_api_key(self, key_hash: str) -> dict[str, object] | None:
        row = self._conn.execute(
            "SELECT * FROM api_keys WHERE key_hash = ?", (key_hash,)
        ).fetchone()
        if row is None or not row["enabled"]:
            return None
        if row["expires_at"] is not None and float(row["expires_at"]) <= time.time():
            return None
        item = dict(row)
        item["allowed_models"] = json.loads(item.pop("allowed_models_json"))
        return item

    def release_api_key(self, key_id: str) -> None:
        self._conn.execute(
            "UPDATE api_keys SET active_requests = MAX(0, active_requests - 1)"
            " WHERE id = ?",
            (key_id,),
        )
        self._conn.commit()

    def record_api_key_model(self, key_id: str, model: str) -> None:
        self._conn.execute(
            "INSERT INTO api_key_usage (key_id, model, request_count) VALUES (?, ?, 1)"
            " ON CONFLICT(key_id, model) DO UPDATE SET"
            " request_count = request_count + 1",
            (key_id, model),
        )
        self._conn.execute(
            "INSERT INTO api_key_request_events (key_id, model, created_at)"
            " VALUES (?, ?, ?)",
            (key_id, model, time.time()),
        )
        self._conn.execute(
            "DELETE FROM api_key_request_events WHERE created_at < ?",
            (time.time() - 90 * 24 * 3600,),
        )
        self._conn.commit()

    def api_key_usage_series(self, key_id: str = "", days: int = 30) -> list[dict[str, object]]:
        safe_days = max(1, min(int(days), 90))
        params: list[object] = [time.time() - safe_days * 86400]
        where = "created_at >= ?"
        if key_id:
            where += " AND key_id = ?"
            params.append(key_id)
        rows = self._conn.execute(
            "SELECT key_id, model, CAST(created_at / 86400 AS INTEGER) * 86400 AS bucket,"
            " COUNT(*) AS requests FROM api_key_request_events"
            f" WHERE {where} GROUP BY key_id, model, bucket ORDER BY bucket",
            params,
        ).fetchall()
        return [dict(row) for row in rows]

    def persist_log_entries(self, entries: list[dict[str, object]], retention_days: int) -> None:
        rows = [
            (
                float(entry["timestamp"]),
                str(entry["level"]),
                str(entry["logger"])[:200],
                str(entry["message"])[:2000],
            )
            for entry in entries
            if str(entry.get("logger", "")).startswith("freeapi")
        ]
        if rows:
            self._conn.executemany(
                "INSERT INTO system_logs (timestamp, level, logger, message)"
                " VALUES (?, ?, ?, ?)",
                rows,
            )
        self._conn.execute(
            "DELETE FROM system_logs WHERE timestamp < ?",
            (time.time() - max(1, retention_days) * 86400,),
        )
        self._conn.commit()

    def list_persisted_logs(self, level: str = "", limit: int = 500) -> list[dict[str, object]]:
        safe_limit = max(1, min(int(limit), 2000))
        if level:
            rows = self._conn.execute(
                "SELECT * FROM system_logs WHERE level = ? ORDER BY id DESC LIMIT ?",
                (level.lower(), safe_limit),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM system_logs ORDER BY id DESC LIMIT ?", (safe_limit,)
            ).fetchall()
        return [dict(row) for row in reversed(rows)]

    def add_alert(
        self,
        severity: str,
        kind: str,
        source: str,
        message: str,
        details: dict[str, object] | None = None,
        dedupe_s: float = 300.0,
    ) -> int:
        existing = self._conn.execute(
            "SELECT id FROM alerts WHERE status = 'open' AND kind = ? AND source = ?"
            " AND created_at >= ? ORDER BY id DESC LIMIT 1",
            (kind, source, time.time() - dedupe_s),
        ).fetchone()
        if existing is not None:
            return int(existing["id"])
        cursor = self._conn.execute(
            "INSERT INTO alerts (severity, kind, source, message, details_json, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (
                severity,
                kind,
                source[:200],
                message[:500],
                json.dumps(details or {}, ensure_ascii=False),
                time.time(),
            ),
        )
        self._conn.commit()
        return int(cursor.lastrowid)

    def list_alerts(self, status: str = "open", limit: int = 200) -> list[dict[str, object]]:
        safe_limit = max(1, min(int(limit), 1000))
        if status:
            rows = self._conn.execute(
                "SELECT * FROM alerts WHERE status = ? ORDER BY id DESC LIMIT ?",
                (status, safe_limit),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM alerts ORDER BY id DESC LIMIT ?", (safe_limit,)
            ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item["details"] = json.loads(item.pop("details_json"))
            result.append(item)
        return result

    def acknowledge_alert(self, alert_id: int) -> bool:
        updated = self._conn.execute(
            "UPDATE alerts SET status = 'acknowledged', acknowledged_at = ?"
            " WHERE id = ? AND status = 'open'",
            (time.time(), alert_id),
        )
        self._conn.commit()
        return updated.rowcount == 1

    def update_api_key(self, key_id: str, changes: dict[str, object]) -> bool:
        allowed = {
            "name",
            "allowed_models",
            "concurrency_limit",
            "rate_limit_per_minute",
            "daily_limit",
            "enabled",
            "expires_at",
        }
        values: list[object] = []
        assignments: list[str] = []
        for key, value in changes.items():
            if key not in allowed:
                continue
            column = "allowed_models_json" if key == "allowed_models" else key
            if key == "allowed_models":
                value = json.dumps(value, ensure_ascii=False)
            elif key == "enabled":
                value = int(bool(value))
            assignments.append(f"{column} = ?")
            values.append(value)
        if not assignments:
            return self._conn.execute(
                "SELECT 1 FROM api_keys WHERE id = ?", (key_id,)
            ).fetchone() is not None
        values.append(key_id)
        updated = self._conn.execute(
            f"UPDATE api_keys SET {', '.join(assignments)} WHERE id = ?", values
        )
        self._conn.commit()
        return updated.rowcount == 1

    def rotate_api_key(self, key_id: str, key_hash: str, prefix: str) -> bool:
        updated = self._conn.execute(
            "UPDATE api_keys SET key_hash = ?, prefix = ? WHERE id = ?",
            (key_hash, prefix, key_id),
        )
        self._conn.commit()
        return updated.rowcount == 1

    def delete_api_key(self, key_id: str) -> bool:
        self._conn.execute("DELETE FROM api_key_usage WHERE key_id = ?", (key_id,))
        deleted = self._conn.execute("DELETE FROM api_keys WHERE id = ?", (key_id,))
        self._conn.commit()
        return deleted.rowcount == 1

    def reset_active_api_keys(self) -> None:
        self._conn.execute("UPDATE api_keys SET active_requests = 0")
        self._conn.commit()

    def backup_to(self, path: Path | str) -> None:
        destination = sqlite3.connect(str(path))
        try:
            self._conn.backup(destination)
        finally:
            destination.close()

    def restore_from(self, path: Path | str) -> None:
        source = sqlite3.connect(str(path))
        try:
            integrity = source.execute("PRAGMA integrity_check").fetchone()
            if integrity is None or integrity[0] != "ok":
                raise ValueError("backup database failed integrity_check")
            tables = {
                row[0]
                for row in source.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                ).fetchall()
            }
            if not {"sessions", "jobs", "app_settings"}.issubset(tables):
                raise ValueError("backup is not a compatible freeAPI database")
            source.backup(self._conn)
            self._conn.executescript(_SCHEMA)
            self._run_migrations()
            self._conn.commit()
        finally:
            source.close()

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

    def list_recent_jobs(
        self,
        limit: int = 50,
        state: str = "",
        adapter: str = "",
        since: float | None = None,
    ) -> list[sqlite3.Row]:
        """Return recent non-sensitive job metadata for the local console."""
        safe_limit = max(1, min(int(limit), 200))
        where: list[str] = []
        params: list[object] = []
        if state:
            where.append("jobs.state = ?")
            params.append(state)
        if adapter:
            where.append("sessions.adapter_id LIKE ?")
            params.append(f"{adapter}%")
        if since is not None:
            where.append("jobs.created_at >= ?")
            params.append(float(since))
        clause = f" WHERE {' AND '.join(where)}" if where else ""
        params.append(safe_limit)
        cur = self._conn.execute(
            "SELECT jobs.*, sessions.adapter_id"
            " FROM jobs JOIN sessions ON sessions.id = jobs.session_id"
            f"{clause} ORDER BY jobs.created_at DESC LIMIT ?",
            params,
        )
        return list(cur.fetchall())

    def dashboard_stats(self) -> dict[str, object]:
        """Aggregate request metadata without persisting prompts or replies."""
        totals = self._conn.execute(
            "SELECT COUNT(*) AS total,"
            " SUM(CASE WHEN state = 'completed' THEN 1 ELSE 0 END) AS completed,"
            " SUM(CASE WHEN state IN ('queued', 'preparing_browser',"
            " 'checking_page', 'typing', 'submitted', 'waiting_for_response',"
            " 'streaming') THEN 1 ELSE 0 END) AS active,"
            " SUM(CASE WHEN state NOT IN ('completed', 'queued',"
            " 'preparing_browser', 'checking_page', 'typing', 'submitted',"
            " 'waiting_for_response', 'streaming') THEN 1 ELSE 0 END) AS failed,"
            " AVG(CASE WHEN finished_at IS NOT NULL AND started_at IS NOT NULL"
            " THEN finished_at - started_at END) AS average_duration_s"
            " FROM jobs"
        ).fetchone()
        by_adapter = self._conn.execute(
            "SELECT sessions.adapter_id, COUNT(*) AS requests,"
            " SUM(CASE WHEN jobs.state = 'completed' THEN 1 ELSE 0 END) AS completed"
            " FROM jobs JOIN sessions ON sessions.id = jobs.session_id"
            " GROUP BY sessions.adapter_id ORDER BY requests DESC"
        ).fetchall()
        total = int(totals["total"] or 0)
        completed = int(totals["completed"] or 0)
        return {
            "total_requests": total,
            "completed": completed,
            "active": int(totals["active"] or 0),
            "failed": int(totals["failed"] or 0),
            "success_rate": round(completed * 100 / total, 1) if total else 0.0,
            "average_duration_s": round(float(totals["average_duration_s"] or 0), 2),
            "by_adapter": [dict(row) for row in by_adapter],
        }

    def add_job_event(
        self, job_id: str, event: str, data: dict[str, object]
    ) -> None:
        """Persist a sanitized event timeline without response or prompt text."""
        allowed = {
            "state",
            "error_kind",
            "diagnostic",
            "channel",
            "completion_signal",
        }
        sanitized = {key: value for key, value in data.items() if key in allowed}
        self._conn.execute(
            "INSERT INTO job_events (job_id, event, data_json, created_at)"
            " VALUES (?, ?, ?, ?)",
            (job_id, event, json.dumps(sanitized, ensure_ascii=False), time.time()),
        )
        self._conn.commit()

    def list_job_events(self, job_id: str) -> list[dict[str, object]]:
        rows = self._conn.execute(
            "SELECT id, event, data_json, created_at FROM job_events"
            " WHERE job_id = ? ORDER BY id",
            (job_id,),
        ).fetchall()
        return [
            {
                "id": row["id"],
                "event": row["event"],
                "data": json.loads(row["data_json"]),
                "created_at": row["created_at"],
            }
            for row in rows
        ]

    def stats_time_series(self, hours: int = 24) -> dict[str, object]:
        safe_hours = max(1, min(int(hours), 24 * 30))
        since = time.time() - safe_hours * 3600
        rows = self._conn.execute(
            "SELECT CAST(created_at / 3600 AS INTEGER) * 3600 AS bucket,"
            " COUNT(*) AS requests,"
            " SUM(CASE WHEN state = 'completed' THEN 1 ELSE 0 END) AS completed,"
            " SUM(CASE WHEN state NOT IN ('completed', 'queued',"
            " 'preparing_browser', 'checking_page', 'typing', 'submitted',"
            " 'waiting_for_response', 'streaming') THEN 1 ELSE 0 END) AS failed,"
            " AVG(CASE WHEN finished_at IS NOT NULL AND started_at IS NOT NULL"
            " THEN finished_at - started_at END) AS average_duration_s"
            " FROM jobs WHERE created_at >= ? GROUP BY bucket ORDER BY bucket",
            (since,),
        ).fetchall()
        durations = [
            float(row["duration"])
            for row in self._conn.execute(
                "SELECT finished_at - started_at AS duration FROM jobs"
                " WHERE created_at >= ? AND finished_at IS NOT NULL"
                " AND started_at IS NOT NULL ORDER BY duration",
                (since,),
            ).fetchall()
        ]

        def percentile(fraction: float) -> float:
            if not durations:
                return 0.0
            index = min(len(durations) - 1, round((len(durations) - 1) * fraction))
            return round(durations[index], 2)

        return {
            "hours": safe_hours,
            "p50_duration_s": percentile(0.5),
            "p95_duration_s": percentile(0.95),
            "series": [
                {
                    "bucket": row["bucket"],
                    "requests": row["requests"],
                    "completed": row["completed"] or 0,
                    "failed": row["failed"] or 0,
                    "average_duration_s": round(
                        float(row["average_duration_s"] or 0), 2
                    ),
                }
                for row in rows
            ],
        }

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

