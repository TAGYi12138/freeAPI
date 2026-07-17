import hashlib
import sqlite3
import time

from freeapi.state import JobState
from freeapi.store import Store


def make_store():
    return Store(":memory:")


def test_session_roundtrip():
    store = make_store()
    store.create_session("s1", "bailian")
    row = store.get_session("s1")
    assert row is not None
    assert row["adapter_id"] == "bailian"
    assert row["state"] == "idle"
    store.set_session_state("s1", "busy")
    assert store.get_session("s1")["state"] == "busy"


def test_job_lifecycle_and_idempotency():
    store = make_store()
    store.create_session("s1", "bailian")
    store.create_job("j1", "s1", "key-1")

    assert store.find_job_by_idempotency("s1", "key-1")["id"] == "j1"
    assert store.find_job_by_idempotency("s1", "other") is None

    store.update_job("j1", JobState.PREPARING_BROWSER)
    row = store.get_job("j1")
    assert row["state"] == "preparing_browser"
    assert row["started_at"] is not None
    assert row["finished_at"] is None

    store.update_job("j1", JobState.COMPLETED)
    row = store.get_job("j1")
    assert row["state"] == "completed"
    assert row["finished_at"] is not None


def test_jobs_without_key_do_not_collide():
    store = make_store()
    store.create_session("s1", "bailian")
    store.create_job("j1", "s1", None)
    store.create_job("j2", "s1", None)
    assert store.get_job("j1") is not None
    assert store.get_job("j2") is not None


def test_dashboard_stats_and_recent_jobs():
    store = make_store()
    store.create_session("s1", "devin@main")
    store.create_job("j1", "s1", None)
    store.update_job("j1", JobState.PREPARING_BROWSER)
    store.update_job("j1", JobState.COMPLETED)

    recent = store.list_recent_jobs()
    assert recent[0]["id"] == "j1"
    assert recent[0]["adapter_id"] == "devin@main"
    stats = store.dashboard_stats()
    assert stats["total_requests"] == 1
    assert stats["completed"] == 1
    assert stats["success_rate"] == 100.0
    assert stats["by_adapter"][0]["adapter_id"] == "devin@main"
    assert store.list_recent_jobs(state="completed")[0]["id"] == "j1"
    assert store.list_recent_jobs(adapter="devin")[0]["id"] == "j1"
    assert store.list_recent_jobs(state="failed") == []


def test_job_event_timeline_is_sanitized_and_stats_are_bucketed():
    store = make_store()
    store.create_session("s1", "devin@main")
    store.create_job("j1", "s1", None)
    store.add_job_event(
        "j1",
        "response.completed",
        {
            "text": "secret response",
            "reasoning": "secret reasoning",
            "completion_signal": "blocked",
        },
    )
    events = store.list_job_events("j1")
    assert events[0]["data"] == {"completion_signal": "blocked"}

    series = store.stats_time_series(24)
    assert series["hours"] == 24
    assert series["series"][0]["requests"] == 1


def test_persistent_settings_account_health_and_usage_history():
    store = make_store()
    store.set_setting("devin.pool.strategy", "smart")
    assert store.get_setting("devin.pool.strategy") == "smart"
    assert store.get_setting("missing", 12) == 12

    store.set_devin_account_state("main", {"enabled": False})
    assert store.get_devin_account_state("main") == {"enabled": False}

    store.add_devin_usage_sample(
        "main", {"remaining_balance": 6.5, "plan": "free"}
    )
    samples = store.list_devin_usage_samples(24, "main")
    assert samples[0]["remaining_balance"] == 6.5
    assert samples[0]["plan"] == "free"


def test_api_keys_are_hashed_limited_and_counted_by_model():
    store = make_store()
    plaintext = "freeapi_secret"
    digest = hashlib.sha256(plaintext.encode()).hexdigest()
    store.create_api_key(
        "key-1", "test", digest, "freeapi_secr", ["devin-lite"], 1, 0, 0, None
    )
    listed = store.list_api_keys()[0]
    assert listed["prefix"] == "freeapi_secr"
    assert "key_hash" not in listed

    acquired = store.acquire_api_key(digest)
    assert acquired is not None
    try:
        store.acquire_api_key(digest)
    except RuntimeError as error:
        assert str(error) == "api_key_concurrency_limit"
    else:
        raise AssertionError("concurrency limit was not enforced")
    store.record_api_key_model("key-1", "devin-lite")
    store.release_api_key("key-1")
    listed = store.list_api_keys()[0]
    assert listed["active_requests"] == 0
    assert listed["usage_by_model"] == {"devin-lite": 1}


def test_api_key_minute_limit_usage_series_and_persisted_logs():
    store = make_store()
    digest = hashlib.sha256(b"limited-key").hexdigest()
    store.create_api_key("limited", "limited", digest, "limited", [], 2, 1, 5, None)
    assert store.acquire_api_key(digest) is not None
    store.record_api_key_model("limited", "devin-lite")
    store.release_api_key("limited")
    try:
        store.acquire_api_key(digest)
    except RuntimeError as error:
        assert str(error) == "api_key_rate_limit"
    else:
        raise AssertionError("per-minute API key limit was not enforced")
    assert store.api_key_usage_series("limited", 30)[0]["requests"] == 1

    store.persist_log_entries(
        [
            {
                "timestamp": 100.0,
                "level": "warning",
                "logger": "third.party",
                "message": "ignored",
            },
            {
                "timestamp": time.time(),
                "level": "info",
                "logger": "freeapi.test",
                "message": "safe",
            },
        ],
        retention_days=90,
    )
    logs = store.list_persisted_logs()
    assert len(logs) == 1
    assert logs[0]["logger"] == "freeapi.test"


def test_schema_migration_upgrades_legacy_api_key_table(tmp_path):
    path = tmp_path / "legacy.sqlite"
    connection = sqlite3.connect(path)
    connection.executescript(
        """
        CREATE TABLE api_keys (
            id TEXT PRIMARY KEY, name TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE,
            prefix TEXT NOT NULL, allowed_models_json TEXT NOT NULL,
            concurrency_limit INTEGER NOT NULL, enabled INTEGER NOT NULL DEFAULT 1,
            expires_at REAL, request_count INTEGER NOT NULL DEFAULT 0,
            active_requests INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL,
            last_used_at REAL
        );
        """
    )
    connection.close()
    store = Store(path)
    columns = {
        row["name"] for row in store._conn.execute("PRAGMA table_info(api_keys)")
    }
    assert store.schema_version() == 6
    assert {"rate_limit_per_minute", "daily_limit"}.issubset(columns)


def test_api_key_edit_rotate_and_alert_lifecycle():
    store = make_store()
    first_hash = hashlib.sha256(b"first").hexdigest()
    second_hash = hashlib.sha256(b"second").hexdigest()
    store.create_api_key("key", "before", first_hash, "first", [], 1, 0, 0, None)
    assert store.update_api_key(
        "key", {"name": "after", "rate_limit_per_minute": 5}
    )
    assert store.rotate_api_key("key", second_hash, "second")
    assert store.get_api_key(first_hash) is None
    assert store.get_api_key(second_hash)["name"] == "after"

    alert_id = store.add_alert("warning", "test.kind", "unit", "test alert")
    assert store.add_alert("warning", "test.kind", "unit", "duplicate") == alert_id
    assert store.list_alerts()[0]["id"] == alert_id
    assert store.acknowledge_alert(alert_id)
    assert store.list_alerts() == []
