import pytest

pytest.importorskip("httpx")

from fastapi.testclient import TestClient

from freeapi.config import Settings, load_or_create_token
from freeapi.gateway import create_app


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("FREEAPI_TOKEN", "test-token")
    settings = Settings(
        adapter="bailian",
        profile_dir=tmp_path / "profile",
        db_path=tmp_path / "db.sqlite",
    )
    app = create_app(settings)
    with TestClient(app) as test_client:
        yield test_client


AUTH = {"Authorization": "Bearer test-token"}


def test_health_is_public(client):
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"


def test_json_responses_declare_utf8(client):
    response = client.get("/health")
    assert response.headers["content-type"] == "application/json; charset=utf-8"


def test_requires_token(client):
    assert client.post("/v1/sessions", json={}).status_code == 401
    bad = {"Authorization": "Bearer wrong"}
    assert client.post("/v1/sessions", json={}, headers=bad).status_code == 401


def test_rejects_cross_origin(client):
    headers = {**AUTH, "Origin": "https://example.com"}
    response = client.post("/v1/sessions", json={}, headers=headers)
    assert response.status_code == 403


def test_allows_same_origin(client):
    headers = {**AUTH, "Origin": "http://testserver", "Host": "testserver"}
    response = client.post("/v1/sessions", json={"adapter": "bailian"}, headers=headers)
    assert response.status_code == 200


def test_web_ui_served_with_token(client):
    response = client.get("/")
    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]
    assert "test-token" in response.text


def test_session_create_and_get(client):
    created = client.post("/v1/sessions", json={"adapter": "bailian"}, headers=AUTH)
    assert created.status_code == 200
    session_id = created.json()["id"]

    fetched = client.get(f"/v1/sessions/{session_id}", headers=AUTH)
    assert fetched.status_code == 200
    assert fetched.json()["adapter"] == "bailian"

    assert client.get("/v1/sessions/missing", headers=AUTH).status_code == 404


def test_unknown_adapter_rejected(client):
    response = client.post("/v1/sessions", json={"adapter": "nope"}, headers=AUTH)
    assert response.status_code == 400


def test_message_validation(client):
    created = client.post("/v1/sessions", json={}, headers=AUTH)
    session_id = created.json()["id"]
    response = client.post(
        f"/v1/sessions/{session_id}/messages", json={"text": ""}, headers=AUTH
    )
    assert response.status_code == 422


def test_message_to_missing_session(client):
    response = client.post(
        "/v1/sessions/missing/messages", json={"text": "hi"}, headers=AUTH
    )
    assert response.status_code == 404


def test_models_endpoint(client):
    assert client.get("/v1/models").status_code == 401
    response = client.get("/v1/models", headers=AUTH)
    assert response.status_code == 200
    ids = [m["id"] for m in response.json()["data"]]
    assert ids[0] == "bailian"
    assert "qwen3.7-max" in ids


def test_chat_completions_validation(client):
    empty = client.post(
        "/v1/chat/completions",
        json={"messages": [{"role": "user", "content": ""}]},
        headers=AUTH,
    )
    assert empty.status_code == 400

    too_long = client.post(
        "/v1/chat/completions",
        json={"messages": [{"role": "user", "content": "x" * 31000}]},
        headers=AUTH,
    )
    assert too_long.status_code == 400

    no_messages = client.post(
        "/v1/chat/completions", json={"messages": []}, headers=AUTH
    )
    assert no_messages.status_code == 422

    bad_model = client.post(
        "/v1/chat/completions",
        json={"model": "bad model!", "messages": [{"role": "user", "content": "hi"}]},
        headers=AUTH,
    )
    assert bad_model.status_code == 400

    bad_temperature = client.post(
        "/v1/chat/completions",
        json={
            "temperature": 3,
            "messages": [{"role": "user", "content": "hi"}],
        },
        headers=AUTH,
    )
    assert bad_temperature.status_code == 422


def test_token_env_override(monkeypatch):
    monkeypatch.setenv("FREEAPI_TOKEN", "abc")
    assert load_or_create_token() == "abc"

@pytest.fixture()
def multi_client(tmp_path, monkeypatch):
    monkeypatch.setenv("FREEAPI_TOKEN", "test-token")
    monkeypatch.setenv("FREEAPI_HOME", str(tmp_path))
    settings = Settings(
        adapter="deepseek",
        adapters=["deepseek", "glm", "bailian"],
        db_path=tmp_path / "db.sqlite",
    )
    app = create_app(settings)
    with TestClient(app) as test_client:
        yield test_client


def test_multi_models_endpoint(multi_client):
    response = multi_client.get("/v1/models", headers=AUTH)
    assert response.status_code == 200
    data = response.json()["data"]
    ids = [m["id"] for m in data]
    owners = {m["id"]: m["owned_by"] for m in data}
    assert "deepseek-v4-flash" in ids
    assert "glm-5.2" in ids
    assert "qwen3.7-max" in ids
    assert owners["glm-5.2"] == "freeapi/glm"


def test_multi_session_any_served_adapter(multi_client):
    for adapter in ["deepseek", "glm", "bailian"]:
        created = multi_client.post(
            "/v1/sessions", json={"adapter": adapter}, headers=AUTH
        )
        assert created.status_code == 200
        assert created.json()["adapter"] == adapter
    rejected = multi_client.post(
        "/v1/sessions", json={"adapter": "nope"}, headers=AUTH
    )
    assert rejected.status_code == 400


def test_multi_unknown_model_rejected(tmp_path, monkeypatch):
    # Without the bailian catch-all, an unrecognized model must 400.
    monkeypatch.setenv("FREEAPI_TOKEN", "test-token")
    monkeypatch.setenv("FREEAPI_HOME", str(tmp_path))
    settings = Settings(
        adapter="deepseek",
        adapters=["deepseek", "glm"],
        db_path=tmp_path / "db.sqlite",
    )
    app = create_app(settings)
    with TestClient(app) as client:
        response = client.post(
            "/v1/chat/completions",
            json={
                "model": "gpt-99",
                "messages": [{"role": "user", "content": "hi"}],
            },
            headers=AUTH,
        )
        assert response.status_code == 400
        assert "unknown model" in response.json()["detail"]
