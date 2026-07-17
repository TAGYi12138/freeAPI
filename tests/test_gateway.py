import logging
import time

import pytest

pytest.importorskip("httpx")

from fastapi.testclient import TestClient

from freeapi.config import Settings, load_or_create_token
from freeapi.gateway import create_app
from freeapi.state import JobState
from freeapi.worker import Job, Worker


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
    assert client.get("/health/ready").status_code == 200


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
    assert "freeAPI 控制台" in response.text
    assert client.get("/assets/app.css").status_code == 200
    assert client.get("/assets/app.js").status_code == 200


def test_dashboard_overview_requests_and_capabilities(client):
    overview = client.get("/v1/dashboard/overview", headers=AUTH)
    assert overview.status_code == 200
    assert overview.json()["provider_count"] == 1
    assert overview.json()["stats"]["total_requests"] == 0

    requests = client.get("/v1/requests", headers=AUTH)
    assert requests.status_code == 200
    assert requests.json()["data"] == []

    stats = client.get("/v1/stats?hours=24", headers=AUTH)
    assert stats.status_code == 200
    assert stats.json()["hours"] == 24

    capabilities = client.get("/v1/model-capabilities", headers=AUTH).json()["data"]
    assert capabilities
    assert capabilities[0]["streaming"] is True
    assert capabilities[0]["tools"] == "prompt_emulated"


def test_open_provider_page_for_non_devin_adapter(client, monkeypatch):
    async def fake_open():
        return "login_required"

    monkeypatch.setattr(
        client.app.state.workers["bailian"], "open_provider_page", fake_open
    )
    response = client.post("/v1/providers/bailian/open", headers=AUTH)
    assert response.status_code == 200
    assert response.json() == {
        "adapter": "bailian",
        "browser": "running",
        "page": "login_required",
    }


def test_open_provider_page_rejects_devin(client):
    client.app.state.workers["devin"] = object()
    response = client.post("/v1/providers/devin/open", headers=AUTH)
    assert response.status_code == 400
    assert "Devin account login flow" in response.json()["detail"]


def test_open_provider_page_rejects_unknown_adapter(client):
    response = client.post("/v1/providers/missing/open", headers=AUTH)
    assert response.status_code == 404


def test_dashboard_logs_and_request_detail(client):
    logging.getLogger("freeapi.test").warning("dashboard-log-test")
    logs = client.get("/v1/logs", headers=AUTH)
    assert logs.status_code == 200
    assert any(row["message"] == "dashboard-log-test" for row in logs.json()["data"])

    created = client.post("/v1/sessions", json={"adapter": "bailian"}, headers=AUTH)
    session_id = created.json()["id"]
    client.app.state.store.create_job("detail-job", session_id, None)
    detail = client.get("/v1/requests/detail-job", headers=AUTH)
    assert detail.status_code == 200
    assert detail.json()["adapter"] == "bailian"


def test_in_memory_request_can_be_retried_without_persisting_prompt(
    client, monkeypatch
):
    worker = client.app.state.worker
    client.app.state.store.create_session("retry-session", "bailian")
    client.app.state.store.create_job("retry-source", "retry-session", None)
    client.app.state.store.update_job("retry-source", JobState.COMPLETED)
    worker.jobs["retry-source"] = Job(
        id="retry-source",
        session_id="retry-session",
        text="memory-only secret",
        state=JobState.COMPLETED,
    )

    def fake_submit(*args, **kwargs):
        return Job(id="retry-new", session_id="retry-session", text="memory-only secret")

    monkeypatch.setattr(worker, "submit", fake_submit)
    response = client.post("/v1/requests/retry-source/retry", headers=AUTH)
    assert response.status_code == 200
    assert response.json()["id"] == "retry-new"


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


def test_api_key_model_permissions_lifecycle_and_admin_isolation(client):
    created = client.post(
        "/v1/admin/api-keys",
        headers=AUTH,
        json={
            "name": "sdk client",
            "allowed_models": ["qwen3.7-max"],
            "concurrency_limit": 2,
            "rate_limit_per_minute": 10,
            "daily_limit": 100,
        },
    )
    assert created.status_code == 200
    plaintext = created.json()["key"]
    assert created.json()["rate_limit_per_minute"] == 10
    assert created.json()["daily_limit"] == 100
    key_headers = {"Authorization": f"Bearer {plaintext}"}

    models = client.get("/v1/models", headers=key_headers)
    assert [row["id"] for row in models.json()["data"]] == ["qwen3.7-max"]
    assert client.get("/v1/admin/api-keys", headers=key_headers).status_code == 401

    edited = client.patch(
        f"/v1/admin/api-keys/{created.json()['id']}",
        headers=AUTH,
        json={"name": "renamed", "rate_limit_per_minute": 20},
    )
    assert edited.json()["name"] == "renamed"
    rotated = client.post(
        f"/v1/admin/api-keys/{created.json()['id']}/rotate", headers=AUTH
    )
    assert rotated.status_code == 200
    assert client.get("/v1/models", headers=key_headers).status_code == 401
    plaintext = rotated.json()["key"]
    key_headers = {"Authorization": f"Bearer {plaintext}"}
    assert client.get("/v1/models", headers=key_headers).status_code == 200

    key_id = created.json()["id"]
    disabled = client.patch(
        f"/v1/admin/api-keys/{key_id}",
        headers=AUTH,
        json={"enabled": False},
    )
    assert disabled.status_code == 200
    assert client.get("/v1/models", headers=key_headers).status_code == 401


def test_model_routing_system_information_and_request_export(client):
    routing = client.put(
        "/v1/admin/model-routing",
        headers=AUTH,
        json={
            "default_model": "qwen3.7-max",
            "aliases": {"my-fast": "qwen3.7-max"},
            "fallbacks": {"old-model": "qwen3.7-Plus"},
        },
    )
    assert routing.status_code == 200
    assert routing.json()["aliases"]["my-fast"] == "qwen3.7-max"
    assert "my-fast" in [
        row["id"] for row in client.get("/v1/models", headers=AUTH).json()["data"]
    ]

    exported = client.get("/v1/requests/export?format=csv", headers=AUTH)
    assert exported.status_code == 200
    assert "attachment;" in exported.headers["content-disposition"]
    system = client.get("/v1/admin/system", headers=AUTH)
    assert system.status_code == 200
    assert system.json()["adapters"] == ["bailian"]
    backup = client.get("/v1/admin/backup", headers=AUTH)
    assert backup.status_code == 200
    assert backup.content.startswith(b"SQLite format 3")


def test_database_restore_requires_confirmation_and_restores_snapshot(client):
    backup = client.get("/v1/admin/backup", headers=AUTH).content
    client.app.state.store.set_setting("restore.marker", "changed")
    missing_confirmation = client.post(
        "/v1/admin/restore", headers=AUTH, content=backup
    )
    restored = client.post(
        "/v1/admin/restore",
        headers={**AUTH, "X-FreeAPI-Confirm": "restore"},
        content=backup,
    )
    assert missing_confirmation.status_code == 400
    assert restored.status_code == 200
    assert restored.json()["restart_required"] is True
    assert client.app.state.store.get_setting("restore.marker") is None


def test_log_persistence_configuration(client):
    changed = client.put(
        "/v1/admin/log-config",
        headers=AUTH,
        json={"enabled": True, "retention_days": 14},
    )
    assert changed.status_code == 200
    history = client.get("/v1/logs/history", headers=AUTH)
    assert history.status_code == 200
    assert history.json()["retention_days"] == 14


def test_alert_lifecycle(client):
    alert_id = client.app.state.store.add_alert(
        "warning", "test.alert", "gateway-test", "test alert"
    )
    listed = client.get("/v1/alerts?status=open", headers=AUTH)
    assert any(row["id"] == alert_id for row in listed.json()["data"])
    acknowledged = client.post(
        f"/v1/alerts/{alert_id}/acknowledge", headers=AUTH
    )
    assert acknowledged.status_code == 200


def test_devin_usage_requires_enabled_adapter(client):
    response = client.get("/v1/providers/devin/usage", headers=AUTH)
    assert response.status_code == 404


def test_devin_usage_endpoint(tmp_path, monkeypatch):
    monkeypatch.setenv("FREEAPI_TOKEN", "test-token")
    settings = Settings(
        adapter="devin",
        profile_dir=tmp_path / "profile",
        db_path=tmp_path / "db.sqlite",
    )
    app = create_app(settings)

    async def fake_usage():
        return {
            "object": "provider.account_usage",
            "provider": "devin",
            "currency": "USD",
            "remaining_balance": 65.69,
        }

    app.state.workers["devin"].account_usage = fake_usage
    with TestClient(app) as test_client:
        assert test_client.get("/v1/providers/devin/usage").status_code == 401
        response = test_client.get("/v1/providers/devin/usage", headers=AUTH)
    assert response.status_code == 200
    assert response.json()["remaining_balance"] == 65.69


def test_devin_account_pool_manual_and_round_robin(tmp_path, monkeypatch):
    monkeypatch.setenv("FREEAPI_TOKEN", "test-token")
    settings = Settings(
        adapter="devin",
        profile_dir=tmp_path / "devin-profiles",
        db_path=tmp_path / "db.sqlite",
        devin_accounts=["main", "backup"],
        devin_pool_strategy="round-robin",
    )
    app = create_app(settings)
    with TestClient(app) as test_client:
        accounts = test_client.get("/v1/providers/devin/accounts", headers=AUTH)
        assert [item["id"] for item in accounts.json()["data"]] == [
            "main",
            "backup",
        ]
        first = test_client.post(
            "/v1/sessions", json={"adapter": "devin"}, headers=AUTH
        )
        second = test_client.post(
            "/v1/sessions", json={"adapter": "devin"}, headers=AUTH
        )
        selected = test_client.post(
            "/v1/sessions",
            json={"adapter": "devin"},
            headers={**AUTH, "X-FreeAPI-Account": "backup"},
        )
        unknown = test_client.post(
            "/v1/sessions",
            json={"adapter": "devin"},
            headers={**AUTH, "X-FreeAPI-Account": "missing"},
        )
    assert first.json()["account"] == "main"
    assert second.json()["account"] == "backup"
    assert selected.json()["account"] == "backup"
    assert unknown.status_code == 400
    assert app.state.keyed_browsers["devin@main"].profile_dir == (
        tmp_path / "devin-profiles" / "main"
    )


def test_devin_pool_strategy_can_change_at_runtime(tmp_path, monkeypatch):
    monkeypatch.setenv("FREEAPI_TOKEN", "test-token")
    app = create_app(
        Settings(
            adapter="devin",
            profile_dir=tmp_path / "profiles",
            db_path=tmp_path / "db.sqlite",
            devin_accounts=["main", "backup"],
        )
    )
    with TestClient(app) as test_client:
        fetched = test_client.get(
            "/v1/providers/devin/pool/config", headers=AUTH
        )
        changed = test_client.put(
            "/v1/providers/devin/pool/config",
            json={"strategy": "manual"},
            headers=AUTH,
        )
        invalid = test_client.put(
            "/v1/providers/devin/pool/config",
            json={"strategy": "random"},
            headers=AUTH,
        )
        missing_account = test_client.post(
            "/v1/sessions", json={"adapter": "devin"}, headers=AUTH
        )
    assert fetched.json()["strategy"] == "round-robin"
    assert changed.json()["strategy"] == "manual"
    assert invalid.status_code == 400
    assert missing_account.status_code == 400


def test_devin_pool_configuration_and_health_persist(tmp_path, monkeypatch):
    monkeypatch.setenv("FREEAPI_TOKEN", "test-token")
    db_path = tmp_path / "db.sqlite"
    first = create_app(
        Settings(
            adapter="devin",
            profile_dir=tmp_path / "profiles",
            db_path=db_path,
            devin_accounts=["main", "backup"],
        )
    )
    with TestClient(first) as test_client:
        saved = test_client.put(
            "/v1/providers/devin/pool/config",
            json={
                "strategy": "manual",
                "low_balance_threshold": 2.5,
                "usage_poll_interval_s": 900,
            },
            headers=AUTH,
        )
        test_client.patch(
            "/v1/providers/devin/accounts/main",
            json={"enabled": False},
            headers=AUTH,
        )
    assert saved.json()["persistent"] is True

    second = create_app(
        Settings(
            adapter="devin",
            profile_dir=tmp_path / "profiles",
            db_path=db_path,
            devin_accounts=["main", "backup"],
        )
    )
    with TestClient(second) as test_client:
        config = test_client.get("/v1/providers/devin/pool/config", headers=AUTH)
        accounts = test_client.get("/v1/providers/devin/accounts", headers=AUTH)
    main = next(row for row in accounts.json()["data"] if row["id"] == "main")
    assert config.json()["strategy"] == "manual"
    assert config.json()["low_balance_threshold"] == 2.5
    assert config.json()["usage_poll_interval_s"] == 900
    assert main["health"]["enabled"] is False


def test_devin_low_balance_threshold_blocks_scheduling(tmp_path, monkeypatch):
    monkeypatch.setenv("FREEAPI_TOKEN", "test-token")
    app = create_app(
        Settings(
            adapter="devin",
            profile_dir=tmp_path / "profiles",
            db_path=tmp_path / "db.sqlite",
            devin_accounts=["main"],
        )
    )

    async def low_usage():
        return {"remaining_balance": 1.0, "plan": "free"}

    app.state.keyed_workers["devin@main"].account_usage = low_usage
    with TestClient(app) as test_client:
        test_client.put(
            "/v1/providers/devin/pool/config",
            json={"low_balance_threshold": 2.0},
            headers=AUTH,
        )
        usage = test_client.get("/v1/providers/devin/usage", headers=AUTH)
        blocked = test_client.post(
            "/v1/sessions", json={"adapter": "devin"}, headers=AUTH
        )
        history = test_client.get(
            "/v1/providers/devin/usage/history?account=main", headers=AUTH
        )
    assert usage.status_code == 200
    assert blocked.status_code == 429
    assert history.json()["data"][0]["remaining_balance"] == 1.0


def test_devin_account_health_controls_scheduling(tmp_path, monkeypatch):
    monkeypatch.setenv("FREEAPI_TOKEN", "test-token")
    app = create_app(
        Settings(
            adapter="devin",
            profile_dir=tmp_path / "profiles",
            db_path=tmp_path / "db.sqlite",
            devin_accounts=["main", "backup"],
        )
    )
    with TestClient(app) as test_client:
        disabled = test_client.patch(
            "/v1/providers/devin/accounts/main",
            json={"enabled": False},
            headers=AUTH,
        )
        automatic = test_client.post(
            "/v1/sessions", json={"adapter": "devin"}, headers=AUTH
        )
        explicit = test_client.post(
            "/v1/sessions",
            json={"adapter": "devin"},
            headers={**AUTH, "X-FreeAPI-Account": "main"},
        )
        accounts = test_client.get("/v1/providers/devin/accounts", headers=AUTH)
    assert disabled.json()["health"]["enabled"] is False
    assert automatic.json()["account"] == "backup"
    assert explicit.status_code == 409
    main = next(row for row in accounts.json()["data"] if row["id"] == "main")
    assert main["health"]["enabled"] is False


def test_devin_accounts_can_be_added_stopped_and_removed_online(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("FREEAPI_TOKEN", "test-token")
    app = create_app(
        Settings(
            adapter="devin",
            profile_dir=tmp_path / "profiles",
            db_path=tmp_path / "db.sqlite",
            devin_accounts=["main"],
        )
    )
    with TestClient(app) as test_client:
        added = test_client.post(
            "/v1/providers/devin/accounts",
            json={"id": "backup"},
            headers=AUTH,
        )
        stopped = test_client.post(
            "/v1/providers/devin/accounts/backup/stop", headers=AUTH
        )
        removed = test_client.delete(
            "/v1/providers/devin/accounts/backup", headers=AUTH
        )
        last = test_client.delete(
            "/v1/providers/devin/accounts/main", headers=AUTH
        )
    assert added.status_code == 200
    assert stopped.status_code == 200
    assert removed.json()["profile_preserved"] is True
    assert last.status_code == 409


def test_default_account_is_not_persisted_alongside_real_accounts(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("FREEAPI_TOKEN", "test-token")
    db_path = tmp_path / "db.sqlite"
    first = create_app(
        Settings(
            adapter="devin",
            profile_dir=tmp_path / "profiles",
            db_path=db_path,
        )
    )
    with TestClient(first) as test_client:
        accounts = test_client.get(
            "/v1/providers/devin/accounts", headers=AUTH
        ).json()["data"]
        assert [row["id"] for row in accounts] == ["default"]
        added = test_client.post(
            "/v1/providers/devin/accounts",
            json={"username": "alice"},
            headers=AUTH,
        )
        assert added.status_code == 200

    # The single-profile "default" placeholder must not linger next to the
    # real account after a restart, where it would only ever error.
    second = create_app(
        Settings(
            adapter="devin",
            profile_dir=tmp_path / "profiles",
            db_path=db_path,
        )
    )
    with TestClient(second) as test_client:
        accounts = test_client.get(
            "/v1/providers/devin/accounts", headers=AUTH
        ).json()["data"]
    assert [row["id"] for row in accounts] == ["alice"]


def test_devin_account_username_is_immutable_alias_with_timed_duplicates(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("FREEAPI_TOKEN", "test-token")
    app = create_app(
        Settings(
            adapter="devin",
            profile_dir=tmp_path / "profiles",
            db_path=tmp_path / "db.sqlite",
            devin_accounts=["main"],
        )
    )
    with TestClient(app) as test_client:
        first = test_client.post(
            "/v1/providers/devin/accounts",
            json={"username": "octocat@example.com"},
            headers=AUTH,
        )
        duplicate = test_client.post(
            "/v1/providers/devin/accounts",
            json={"username": "octocat@example.com"},
            headers=AUTH,
        )

    assert first.status_code == 200
    assert first.json()["id"] == "octocat"
    assert duplicate.status_code == 200
    assert duplicate.json()["id"].startswith("octocat-20")
    assert duplicate.json()["id"] != first.json()["id"]


def test_devin_onboarding_creates_account_and_starts_login_in_one_request(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("FREEAPI_TOKEN", "test-token")

    async def fake_login(self, credentials, update, cancel_event, *, timeout_s):
        assert credentials.username == "octocat@example.com"
        assert credentials.password == "not-echoed"
        update("authenticated", "Devin 登录成功", False)
        return "authenticated"

    monkeypatch.setattr(Worker, "assisted_login", fake_login)
    app = create_app(
        Settings(
            adapter="devin",
            profile_dir=tmp_path / "profiles",
            db_path=tmp_path / "db.sqlite",
            devin_accounts=["main"],
        )
    )
    with TestClient(app) as test_client:
        response = test_client.post(
            "/v1/providers/devin/accounts/onboard",
            headers=AUTH,
            json={
                "username": "octocat@example.com",
                "password": "not-echoed",
                "remember": False,
            },
        )
        deadline = time.time() + 2
        status = test_client.get(
            "/v1/providers/devin/accounts/octocat/login", headers=AUTH
        )
        while status.json()["running"] and time.time() < deadline:
            time.sleep(0.01)
            status = test_client.get(
                "/v1/providers/devin/accounts/octocat/login", headers=AUTH
            )

    assert response.status_code == 202
    assert response.json()["account"] == "octocat"
    assert status.json()["phase"] == "authenticated"
    assert "not-echoed" not in response.text + status.text


def test_devin_onboarding_rolls_back_placeholder_on_validation_failure(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("FREEAPI_TOKEN", "test-token")
    app = create_app(
        Settings(
            adapter="devin",
            profile_dir=tmp_path / "profiles",
            db_path=tmp_path / "db.sqlite",
            devin_accounts=["main"],
        )
    )
    with TestClient(app) as test_client:
        response = test_client.post(
            "/v1/providers/devin/accounts/onboard",
            headers=AUTH,
            json={
                "username": "octocat",
                "password": "not-echoed",
                "totp_secret": "JBSWY3DPEHPK3PXP",
                "otp_url": (
                    "https://kloping.top/api/2fa0?secret="
                    "JBSWY3DPEHPK3PXP"
                ),
            },
        )
        accounts = test_client.get(
            "/v1/providers/devin/accounts", headers=AUTH
        ).json()["data"]

    assert response.status_code == 409
    assert [row["id"] for row in accounts] == ["main"]
    assert "not-echoed" not in response.text


def test_devin_assisted_login_state_machine_never_echoes_secrets(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("FREEAPI_TOKEN", "test-token")
    app = create_app(
        Settings(
            adapter="devin",
            profile_dir=tmp_path / "profiles",
            db_path=tmp_path / "db.sqlite",
            devin_accounts=["main"],
        )
    )

    async def fake_login(credentials, update, cancel_event, *, timeout_s):
        assert credentials.username == "octocat"
        assert credentials.password == "super-secret-password"
        assert timeout_s == 30
        update("submitting_credentials", "正在提交 GitHub 登录信息", False)
        update("authenticated", "Devin 登录成功", False)
        return "authenticated"

    app.state.keyed_workers["devin@main"].assisted_login = fake_login
    with TestClient(app) as test_client:
        started = test_client.post(
            "/v1/providers/devin/accounts/main/login",
            headers=AUTH,
            json={
                "username": "octocat",
                "password": "super-secret-password",
                "remember": False,
                "timeout_s": 30,
            },
        )
        assert started.status_code == 202
        deadline = time.time() + 2
        status = test_client.get(
            "/v1/providers/devin/accounts/main/login", headers=AUTH
        )
        while status.json()["running"] and time.time() < deadline:
            time.sleep(0.01)
            status = test_client.get(
                "/v1/providers/devin/accounts/main/login", headers=AUTH
            )
        accounts = test_client.get(
            "/v1/providers/devin/accounts", headers=AUTH
        ).json()["data"]

    assert status.json()["phase"] == "authenticated"
    assert status.json()["credentials"]["saved"] is False
    assert status.json()["username_hint"] == "oc***t"
    serialized = started.text + status.text
    assert "super-secret-password" not in serialized
    assert accounts[0]["login"]["phase"] == "authenticated"


def test_devin_assisted_login_requires_username_password_pair(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("FREEAPI_TOKEN", "test-token")
    app = create_app(
        Settings(
            adapter="devin",
            profile_dir=tmp_path / "profiles",
            db_path=tmp_path / "db.sqlite",
            devin_accounts=["main"],
        )
    )
    with TestClient(app) as test_client:
        response = test_client.post(
            "/v1/providers/devin/accounts/main/login",
            headers=AUTH,
            json={"username": "octocat", "remember": False},
        )
    assert response.status_code == 409
    assert response.json()["detail"]["error_kind"] == "credential_error"


def test_devin_assisted_login_rejects_untrusted_otp_provider(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("FREEAPI_TOKEN", "test-token")
    app = create_app(
        Settings(
            adapter="devin",
            profile_dir=tmp_path / "profiles",
            db_path=tmp_path / "db.sqlite",
            devin_accounts=["main"],
        )
    )
    with TestClient(app) as test_client:
        response = test_client.post(
            "/v1/providers/devin/accounts/main/login",
            headers=AUTH,
            json={
                "username": "octocat",
                "password": "not-echoed",
                "otp_url": (
                    "https://example.com/api/2fa0?secret="
                    "JBSWY3DPEHPK3PXP"
                ),
            },
        )
    assert response.status_code == 409
    assert response.json()["detail"]["error_kind"] == "credential_error"
    assert "JBSWY3DPEHPK3PXP" not in response.text


def test_devin_smart_strategy_prefers_usable_balance(tmp_path, monkeypatch):
    monkeypatch.setenv("FREEAPI_TOKEN", "test-token")
    app = create_app(
        Settings(
            adapter="devin",
            profile_dir=tmp_path / "profiles",
            db_path=tmp_path / "db.sqlite",
            devin_accounts=["main", "backup"],
            devin_pool_strategy="smart",
        )
    )

    async def main_usage():
        return {"remaining_balance": 5.0}

    async def backup_usage():
        return {"remaining_balance": 20.0}

    app.state.keyed_workers["devin@main"].account_usage = main_usage
    app.state.keyed_workers["devin@backup"].account_usage = backup_usage
    with TestClient(app) as test_client:
        created = test_client.post(
            "/v1/sessions", json={"adapter": "devin"}, headers=AUTH
        )
    assert created.status_code == 200
    assert created.json()["account"] == "backup"


def test_devin_pool_session_is_sticky(tmp_path, monkeypatch):
    monkeypatch.setenv("FREEAPI_TOKEN", "test-token")
    settings = Settings(
        adapter="devin",
        profile_dir=tmp_path / "profiles",
        db_path=tmp_path / "db.sqlite",
        devin_accounts=["main", "backup"],
    )
    app = create_app(settings)
    with TestClient(app) as test_client:
        created = test_client.post(
            "/v1/sessions",
            json={"adapter": "devin"},
            headers={**AUTH, "X-FreeAPI-Account": "backup"},
        ).json()
        fetched = test_client.get(f"/v1/sessions/{created['id']}", headers=AUTH)
    assert fetched.json()["adapter"] == "devin"
    assert fetched.json()["account"] == "backup"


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
