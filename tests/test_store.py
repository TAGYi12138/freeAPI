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
