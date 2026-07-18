from __future__ import annotations

import asyncio
import csv
import hashlib
import io
import json
import logging
import secrets
import tempfile
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, SecretStr
from starlette.background import BackgroundTask, BackgroundTasks

from . import __version__
from .adapters import ADAPTERS
from .adapters.base import AdapterError
from .browser import BrowserController
from .config import (
    DEFAULT_DEVIN_ACCOUNT,
    MAX_MESSAGE_CHARS,
    Settings,
    account_alias_from_username,
    load_or_create_token,
    profile_dir_for,
    validate_account_alias,
)
from .dashboard_logs import install_dashboard_logging
from .credentials import (
    CredentialError,
    CredentialVault,
    DevinCredentials,
    mask_username,
    normalize_totp_secret,
)
from .dashboard_logs import redact_log_message
from .openai_compat import (
    MAX_IMAGES_PER_REQUEST,
    RETRY_INSTRUCTION,
    build_tool_protocol,
    build_prompt,
    chunk,
    completion,
    completion_id,
    extract_images,
    extract_json,
    format_instruction,
    parse_tool_calls,
    tool_protocol_attempted,
    tool_protocol_retry_instruction,
    usage_chunk,
)
from .otp_provider import validate_otp_provider_url
from .state import JobState, is_terminal
from .store import Store
from .worker import EVENT_STREAM_END, Worker


class CreateSessionRequest(BaseModel):
    adapter: str | None = None


class SendMessageRequest(BaseModel):
    text: str = Field(min_length=1, max_length=MAX_MESSAGE_CHARS)
    idempotency_key: str | None = Field(default=None, max_length=128)


class ChatMessage(BaseModel):
    role: str = "user"
    content: Any = None
    tool_calls: list[dict[str, Any]] | None = None
    tool_call_id: str | None = None


class ChatCompletionRequest(BaseModel):
    model: str = ""
    messages: list[ChatMessage] = Field(min_length=1)
    stream: bool = False
    stream_options: dict[str, Any] | None = None
    response_format: dict[str, Any] | None = None
    tools: list[dict[str, Any]] | None = None
    tool_choice: Any = None
    temperature: float | None = Field(default=None, ge=0, le=2)
    top_p: float | None = Field(default=None, gt=0, le=1)
    stop: str | list[str] | None = None
    max_tokens: int | None = Field(default=None, ge=1)
    # Provider switches; OpenAI SDK clients pass them via extra_body.
    enable_thinking: bool | None = None
    thinking_budget: int | None = Field(default=None, ge=1, le=32768)
    enable_search: bool | None = None


class DevinPoolConfigRequest(BaseModel):
    strategy: str | None = None
    low_balance_threshold: float | None = Field(default=None, ge=0)
    usage_poll_interval_s: float | None = Field(default=None, ge=0, le=86400)


class DevinAccountStateRequest(BaseModel):
    enabled: bool | None = None
    clear_cooldown: bool = False


class APIKeyCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    allowed_models: list[str] = Field(default_factory=list, max_length=100)
    concurrency_limit: int = Field(default=1, ge=1, le=32)
    rate_limit_per_minute: int = Field(default=0, ge=0, le=10000)
    daily_limit: int = Field(default=0, ge=0, le=1000000)
    expires_at: float | None = None


class APIKeyStateRequest(BaseModel):
    enabled: bool | None = None
    name: str | None = Field(default=None, min_length=1, max_length=80)
    allowed_models: list[str] | None = Field(default=None, max_length=100)
    concurrency_limit: int | None = Field(default=None, ge=1, le=32)
    rate_limit_per_minute: int | None = Field(default=None, ge=0, le=10000)
    daily_limit: int | None = Field(default=None, ge=0, le=1000000)
    expires_at: float | None = None


class ModelRoutingRequest(BaseModel):
    aliases: dict[str, str] = Field(default_factory=dict)
    fallbacks: dict[str, str] = Field(default_factory=dict)
    default_model: str = ""


class DevinAccountCreateRequest(BaseModel):
    # ``id`` remains for existing API clients. The console uses ``username``
    # so alias generation and duplicate handling are authoritative server-side.
    id: str | None = Field(default=None, min_length=1, max_length=64)
    username: str | None = Field(default=None, min_length=1, max_length=254)


class DevinLoginRequest(BaseModel):
    username: str | None = Field(default=None, max_length=254)
    password: SecretStr | None = Field(default=None, max_length=1024)
    totp_secret: SecretStr | None = Field(default=None, max_length=512)
    otp_url: SecretStr | None = Field(default=None, max_length=2048)
    remember: bool = False
    timeout_s: float = Field(default=300.0, ge=30.0, le=900.0)


class DevinAccountOnboardRequest(DevinLoginRequest):
    username: str = Field(min_length=1, max_length=254)


class LogPersistenceRequest(BaseModel):
    enabled: bool = True
    retention_days: int = Field(default=7, ge=1, le=90)


class UTF8JSONResponse(JSONResponse):
    """JSON with an explicit charset so clients that default to a non-UTF-8
    encoding when none is declared (e.g. Windows PowerShell 5.1's
    Invoke-RestMethod) decode Chinese text correctly."""

    media_type = "application/json; charset=utf-8"


_WEB_DIR = Path(__file__).parent / "web"
_WEB_UI_HTML = (_WEB_DIR / "index.html").read_text(encoding="utf-8")


def _is_same_origin(origin: str, request: Request) -> bool:
    """Allow the bundled web UI (served from this gateway) to call the API
    from the browser, while still rejecting requests coming from any other
    site's origin. The UI's fetches carry an Origin whose host:port matches
    the gateway's own Host header; nothing else does."""
    try:
        origin_host = urlsplit(origin).netloc.lower()
    except ValueError:
        return False
    host = (request.headers.get("host") or "").lower()
    return bool(origin_host) and origin_host == host


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings()
    token = load_or_create_token()
    dashboard_logs = install_dashboard_logging()
    gateway_logger = logging.getLogger("freeapi.gateway")

    configured_devin_accounts = list(
        dict.fromkeys(validate_account_alias(value) for value in settings.devin_accounts)
    )
    if settings.devin_pool_strategy not in {
        "manual",
        "round-robin",
        "highest-balance",
        "smart",
    }:
        raise ValueError(f"unsupported Devin pool strategy: {settings.devin_pool_strategy}")
    store = Store(settings.db_path)
    credential_vault = CredentialVault(store)
    store.reset_active_api_keys()
    started_at = time.time()
    model_aliases = store.get_setting("models.aliases", {})
    model_fallbacks = store.get_setting("models.fallbacks", {})
    persisted_default_model = store.get_setting("models.default", "")
    if not isinstance(model_aliases, dict):
        model_aliases = {}
    if not isinstance(model_fallbacks, dict):
        model_fallbacks = {}
    if isinstance(persisted_default_model, str) and persisted_default_model:
        settings.default_model = persisted_default_model
    persisted_accounts = store.get_setting("devin.accounts", [])
    if isinstance(persisted_accounts, list):
        for value in persisted_accounts:
            try:
                alias = validate_account_alias(str(value))
            except ValueError:
                continue
            # The "default" placeholder is only a fallback for single-account
            # installs. It must never be restored alongside real named
            # accounts, where it would show up unauthenticated and error.
            if alias == DEFAULT_DEVIN_ACCOUNT:
                continue
            if alias not in configured_devin_accounts:
                configured_devin_accounts.append(alias)
    persisted_strategy = store.get_setting("devin.pool.strategy")
    if isinstance(persisted_strategy, str):
        settings.devin_pool_strategy = persisted_strategy
    low_balance_threshold = float(
        store.get_setting("devin.pool.low_balance_threshold", 0.0) or 0.0
    )
    usage_poll_interval_s = float(
        store.get_setting("devin.pool.usage_poll_interval_s", 300.0) or 0.0
    )
    log_persistence_enabled = bool(store.get_setting("logs.persistence_enabled", True))
    log_retention_days = int(store.get_setting("logs.retention_days", 7) or 7)
    adapter_ids = list(settings.adapters) or [settings.adapter]

    browsers: dict[str, BrowserController] = {}
    workers: dict[str, Worker] = {}
    keyed_browsers: dict[str, BrowserController] = {}
    keyed_workers: dict[str, Worker] = {}
    devin_account_workers: dict[str, Worker] = {}
    devin_account_browsers: dict[str, BrowserController] = {}
    for adapter_id in adapter_ids:
        cls = ADAPTERS[adapter_id]
        base_profile = (
            settings.profile_dir
            if len(adapter_ids) == 1
            else profile_dir_for(adapter_id)
        )
        account_ids = (
            configured_devin_accounts
            if adapter_id == "devin" and configured_devin_accounts
            else [""]
        )
        for account_id in account_ids:
            key = f"devin@{account_id}" if account_id else adapter_id
            profile = (
                base_profile / account_id
                if account_id and account_id != "default"
                else base_profile
            )
            controller = BrowserController(
                profile,
                headless=settings.headless,
                target_url_fragment=cls.url_fragment,
            )
            account_worker = Worker(settings, controller, cls(), store)
            keyed_browsers[key] = controller
            keyed_workers[key] = account_worker
            if adapter_id == "devin":
                alias = account_id or "default"
                devin_account_browsers[alias] = controller
                devin_account_workers[alias] = account_worker
            if adapter_id not in workers:
                browsers[adapter_id] = controller
                workers[adapter_id] = account_worker

    default_adapter = adapter_ids[0]
    worker = workers[default_adapter]
    browser = browsers[default_adapter]

    def _worker_for_job(job_id: str) -> Worker | None:
        for candidate in keyed_workers.values():
            if job_id in candidate.jobs:
                return candidate
        return None

    def _route_model(
        model: str, params: dict[str, Any]
    ) -> tuple[str, dict[str, Any]]:
        """Resolve a model name to (adapter_id, options), trying the served
        adapters in configured order (bailian last: it accepts any id)."""
        requested = model
        targets = [str(model_aliases.get(requested, requested))]
        fallback = model_fallbacks.get(requested) or model_fallbacks.get(targets[0])
        if isinstance(fallback, str) and fallback and fallback not in targets:
            targets.append(fallback)
        errors: list[str] = []
        for target in targets:
            for adapter_id in adapter_ids:
                try:
                    options = ADAPTERS[adapter_id].build_options(target, params)
                    options["requested_model"] = requested
                    options["resolved_model"] = target
                    return adapter_id, options
                except ValueError as error:
                    errors.append(str(error))
        raise HTTPException(status_code=400, detail="; ".join(errors))

    devin_round_robin_index = 0
    devin_usage_cache: dict[str, tuple[float, dict[str, Any]]] = {}
    devin_account_health: dict[str, dict[str, Any]] = {}
    devin_login_states: dict[str, dict[str, Any]] = {}
    devin_login_tasks: dict[str, asyncio.Task[str]] = {}
    devin_login_cancels: dict[str, asyncio.Event] = {}
    for account in devin_account_workers:
        default_health = {
            "enabled": True,
            "consecutive_failures": 0,
            "cooldown_until": 0.0,
            "last_error": None,
            "last_used_at": None,
            "last_failure_at": None,
            "quota_blocked": False,
            "last_usage_check_at": None,
        }
        saved = store.get_devin_account_state(account) or {}
        devin_account_health[account] = {**default_health, **saved}
        if low_balance_threshold <= 0:
            devin_account_health[account]["quota_blocked"] = False
        devin_login_states[account] = {
            "phase": "idle",
            "message": "尚未启动辅助登录",
            "requires_human": False,
            "started_at": None,
            "updated_at": None,
            "finished_at": None,
            "username_hint": credential_vault.metadata(account)["username_hint"],
        }
    def _persist_devin_accounts() -> None:
        # Only real named accounts are persisted. The "default" placeholder is
        # recreated on demand for single-account installs, so persisting it
        # would make it linger in the pool next to real accounts and error.
        store.set_setting(
            "devin.accounts",
            [a for a in devin_account_workers if a != DEFAULT_DEVIN_ACCOUNT],
        )

    if devin_account_workers:
        _persist_devin_accounts()

    def _persist_account_health(account: str) -> None:
        if account in devin_account_health:
            store.set_devin_account_state(account, devin_account_health[account])

    def _login_task_running(account: str) -> bool:
        task = devin_login_tasks.get(account)
        return task is not None and not task.done()

    def _set_login_state(
        account: str, phase: str, message: str, requires_human: bool
    ) -> None:
        now = time.time()
        previous = devin_login_states.get(account, {})
        started_at = previous.get("started_at")
        if phase == "starting" or started_at is None:
            started_at = now
        finished_at = (
            now
            if phase in {
                "authenticated",
                "cancelled",
                "failed",
                "human_action_required",
            }
            else None
        )
        devin_login_states[account] = {
            "phase": phase,
            "message": message[:500],
            "requires_human": requires_human,
            "started_at": started_at,
            "updated_at": now,
            "finished_at": finished_at,
            "username_hint": previous.get("username_hint", ""),
        }

    def _login_snapshot(account: str) -> dict[str, Any]:
        state = devin_login_states.get(
            account,
            {
                "phase": "idle",
                "message": "尚未启动辅助登录",
                "requires_human": False,
                "started_at": None,
                "updated_at": None,
                "finished_at": None,
                "username_hint": "",
            },
        )
        credentials = credential_vault.metadata(account)
        return {
            **state,
            "running": _login_task_running(account),
            "credentials": credentials,
        }

    def _requested_account(request: Request) -> str:
        return request.headers.get("x-freeapi-account", "").strip()

    def _validate_devin_account(account: str) -> Worker:
        selected = devin_account_workers.get(account)
        if selected is None:
            available = ", ".join(devin_account_workers) or "none"
            raise HTTPException(
                status_code=400,
                detail=f"unknown Devin account '{account}'; available: {available}",
            )
        return selected

    def _health_snapshot(account: str) -> dict[str, Any]:
        health = devin_account_health[account]
        remaining = max(0, float(health["cooldown_until"]) - time.time())
        return {
            **health,
            "cooldown_remaining_s": round(remaining, 1),
            "cooling_down": remaining > 0,
        }

    def _available_devin_accounts() -> list[str]:
        now = time.time()
        return [
            account
            for account, health in devin_account_health.items()
            if health["enabled"]
            and not health.get("quota_blocked", False)
            and float(health["cooldown_until"]) <= now
        ]

    def _record_account_selected(account: str) -> None:
        if account:
            devin_account_health[account]["last_used_at"] = time.time()
            _persist_account_health(account)

    def _record_account_success(account: str) -> None:
        if not account:
            return
        health = devin_account_health[account]
        health.update(
            {
                "consecutive_failures": 0,
                "cooldown_until": 0.0,
                "last_error": None,
            }
        )
        _persist_account_health(account)

    def _record_account_failure(account: str, error_kind: str | None) -> None:
        if not account:
            return
        kind = error_kind or "failed"
        cooldowns = {
            JobState.RATE_LIMITED.value: 180.0,
            JobState.HUMAN_ACTION_REQUIRED.value: 120.0,
            JobState.LOGIN_REQUIRED.value: 300.0,
            JobState.TIMEOUT.value: 60.0,
            JobState.SITE_CHANGED.value: 120.0,
            JobState.FAILED.value: 30.0,
        }
        health = devin_account_health[account]
        health["consecutive_failures"] += 1
        health["last_error"] = kind
        health["last_failure_at"] = time.time()
        cooldown = cooldowns.get(kind, 30.0)
        # Repeated failures back off further, capped to avoid hiding an account
        # for an unexpectedly long period.
        multiplier = min(int(health["consecutive_failures"]), 3)
        health["cooldown_until"] = time.time() + cooldown * multiplier
        _persist_account_health(account)
        store.add_alert(
            "critical" if kind in {JobState.LOGIN_REQUIRED.value, JobState.RATE_LIMITED.value} else "warning",
            f"devin.{kind}",
            account,
            f"Devin account {account} entered cooldown: {kind}",
            {"cooldown_s": int(cooldown * multiplier)},
        )
        gateway_logger.warning(
            "Devin account %s entered cooldown: %s (%ss)",
            account,
            kind,
            int(cooldown * multiplier),
        )

    def _smart_account_score(account: str, balance: float | None) -> float:
        health = devin_account_health[account]
        worker_score = -devin_account_workers[account].queue_size * 25.0
        failure_score = -int(health["consecutive_failures"]) * 20.0
        browser_score = 5.0 if devin_account_browsers[account].running else 0.0
        balance_score = min(max(balance or 0.0, 0.0), 100.0) * 2.0
        last_used = health["last_used_at"]
        recency_score = 0.0
        if isinstance(last_used, (int, float)):
            age = max(0.0, time.time() - float(last_used))
            recency_score = -max(0.0, 10.0 - age / 6.0)
        return round(
            worker_score
            + failure_score
            + browser_score
            + balance_score
            + recency_score,
            2,
        )

    async def _cached_account_usage(
        account: str, *, force: bool = False
    ) -> dict[str, Any]:
        cached = devin_usage_cache.get(account)
        if (
            not force
            and cached is not None
            and time.monotonic() - cached[0] < settings.devin_usage_cache_s
        ):
            return cached[1]
        usage = await _validate_devin_account(account).account_usage()
        usage = {**usage, "account": account}
        devin_usage_cache[account] = (time.monotonic(), usage)
        store.add_devin_usage_sample(account, usage)
        health = devin_account_health[account]
        balance = usage.get("remaining_balance")
        health["last_usage_check_at"] = time.time()
        was_blocked = bool(health.get("quota_blocked"))
        health["quota_blocked"] = bool(
            low_balance_threshold > 0
            and isinstance(balance, (int, float))
            and float(balance) <= low_balance_threshold
        )
        if health["quota_blocked"] and not was_blocked:
            store.add_alert(
                "critical",
                "devin.low_balance",
                account,
                f"Devin account {account} is below the configured balance threshold",
                {
                    "remaining_balance": balance,
                    "threshold": low_balance_threshold,
                },
            )
        _persist_account_health(account)
        return usage

    async def _select_devin_account(requested: str = "") -> tuple[str, Worker]:
        nonlocal devin_round_robin_index
        if requested:
            selected = _validate_devin_account(requested)
            if not devin_account_health[requested]["enabled"]:
                raise HTTPException(
                    status_code=409,
                    detail=f"Devin account '{requested}' is disabled",
                )
            if devin_account_health[requested].get("quota_blocked"):
                raise HTTPException(
                    status_code=402,
                    detail=f"Devin account '{requested}' is below the balance threshold",
                )
            _record_account_selected(requested)
            return requested, selected
        accounts = _available_devin_accounts()
        if not accounts:
            if not devin_account_workers:
                raise HTTPException(
                    status_code=404, detail="Devin adapter is not enabled"
                )
            raise HTTPException(
                status_code=429,
                detail=(
                    "no Devin accounts are currently schedulable; accounts may be"
                    " disabled, cooling down, or below the balance threshold"
                ),
            )
        strategy = settings.devin_pool_strategy
        if strategy == "manual":
            raise HTTPException(
                status_code=400,
                detail="X-FreeAPI-Account is required for the manual Devin pool",
            )
        if len(accounts) == 1:
            account = accounts[0]
            _record_account_selected(account)
            return account, devin_account_workers[account]
        if strategy == "highest-balance":
            results = await asyncio.gather(
                *(_cached_account_usage(account) for account in accounts),
                return_exceptions=True,
            )
            candidates: list[tuple[float, str]] = []
            for account, result in zip(accounts, results):
                if isinstance(result, Exception):
                    continue
                balance = result.get("remaining_balance")
                if isinstance(balance, (int, float)) and balance > 0:
                    candidates.append((float(balance), account))
            if not candidates:
                raise HTTPException(
                    status_code=402,
                    detail="no logged-in Devin account has a positive balance",
                )
            account = max(candidates)[1]
            _record_account_selected(account)
            return account, devin_account_workers[account]
        if strategy == "smart":
            results = await asyncio.gather(
                *(_cached_account_usage(account) for account in accounts),
                return_exceptions=True,
            )
            scored: list[tuple[float, str]] = []
            for account, result in zip(accounts, results):
                if isinstance(result, Exception):
                    continue
                balance: float | None = None
                raw_balance = result.get("remaining_balance")
                if isinstance(raw_balance, (int, float)):
                    balance = float(raw_balance)
                    if balance <= 0:
                        continue
                scored.append((_smart_account_score(account, balance), account))
            if not scored:
                raise HTTPException(
                    status_code=402,
                    detail="no healthy Devin account has usable quota",
                )
            score, account = max(scored)
            gateway_logger.info(
                "smart Devin scheduler selected %s score=%.2f", account, score
            )
            _record_account_selected(account)
            return account, devin_account_workers[account]
        account = accounts[devin_round_robin_index % len(accounts)]
        devin_round_robin_index += 1
        _record_account_selected(account)
        return account, devin_account_workers[account]

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        monitor_task: asyncio.Task | None = None
        log_task: asyncio.Task | None = None
        log_cursor = 0
        for w in keyed_workers.values():
            w.start()
        if devin_account_workers:
            async def monitor_usage() -> None:
                while True:
                    if usage_poll_interval_s <= 0:
                        await asyncio.sleep(5.0)
                        continue
                    await asyncio.sleep(max(60.0, usage_poll_interval_s))
                    for account in list(devin_account_workers):
                        if not devin_account_health[account]["enabled"]:
                            continue
                        try:
                            await _cached_account_usage(account, force=True)
                        except Exception as error:  # noqa: BLE001
                            store.add_alert(
                                "warning",
                                "devin.usage_check_failed",
                                account,
                                f"Devin usage check failed for {account}",
                            )
                            gateway_logger.warning(
                                "Devin usage monitor failed for %s: %s", account, error
                            )

            monitor_task = asyncio.create_task(monitor_usage())

        async def persist_logs() -> None:
            nonlocal log_cursor
            while True:
                await asyncio.sleep(1.0)
                if not log_persistence_enabled:
                    continue
                entries = dashboard_logs.entries(since_id=log_cursor, limit=1000)
                if entries:
                    log_cursor = max(int(entry["id"]) for entry in entries)
                    store.persist_log_entries(entries, log_retention_days)

        log_task = asyncio.create_task(persist_logs())
        try:
            yield
        finally:
            for cancel in devin_login_cancels.values():
                cancel.set()
            active_logins = [task for task in devin_login_tasks.values() if not task.done()]
            if active_logins:
                await asyncio.gather(*active_logins, return_exceptions=True)
            if monitor_task is not None:
                monitor_task.cancel()
                try:
                    await monitor_task
                except asyncio.CancelledError:
                    pass
            if log_task is not None:
                log_task.cancel()
                try:
                    await log_task
                except asyncio.CancelledError:
                    pass
            if log_persistence_enabled:
                entries = dashboard_logs.entries(since_id=log_cursor, limit=1000)
                if entries:
                    store.persist_log_entries(entries, log_retention_days)
            for w in list(keyed_workers.values()):
                await w.stop()
            for b in list(keyed_browsers.values()):
                await b.stop()
            store.close()

    app = FastAPI(
        title="freeAPI local gateway",
        version=__version__,
        lifespan=lifespan,
        default_response_class=UTF8JSONResponse,
    )
    app.state.settings = settings
    app.state.worker = worker
    app.state.browser = browser
    app.state.workers = workers
    app.state.browsers = browsers
    app.state.keyed_workers = keyed_workers
    app.state.keyed_browsers = keyed_browsers
    app.state.devin_account_workers = devin_account_workers
    app.state.devin_account_health = devin_account_health
    app.state.devin_login_states = devin_login_states
    app.state.credential_vault = credential_vault
    app.state.dashboard_logs = dashboard_logs
    app.state.store = store
    app.mount("/assets", StaticFiles(directory=_WEB_DIR), name="web-assets")

    async def require_token(request: Request) -> None:
        origin = request.headers.get("origin")
        if origin is not None and not _is_same_origin(origin, request):
            raise HTTPException(status_code=403, detail="cross-origin not allowed")
        header = request.headers.get("authorization", "")
        expected = f"Bearer {token}"
        if not secrets.compare_digest(header, expected):
            raise HTTPException(status_code=401, detail="invalid or missing token")

    def _presented_bearer(request: Request) -> str:
        header = request.headers.get("authorization", "")
        return header[7:].strip() if header.lower().startswith("bearer ") else ""

    async def require_api_access(request: Request) -> dict[str, Any]:
        origin = request.headers.get("origin")
        if origin is not None and not _is_same_origin(origin, request):
            raise HTTPException(status_code=403, detail="cross-origin not allowed")
        presented = _presented_bearer(request)
        if presented and secrets.compare_digest(presented, token):
            return {"kind": "admin", "id": "admin", "allowed_models": []}
        if not presented:
            raise HTTPException(status_code=401, detail="invalid or missing token")
        key = store.get_api_key(hashlib.sha256(presented.encode()).hexdigest())
        if key is None:
            raise HTTPException(status_code=401, detail="invalid, expired, or disabled API key")
        return {"kind": "api_key", **key}

    async def require_api_request(request: Request) -> dict[str, Any]:
        principal = await require_api_access(request)
        if principal["kind"] == "admin":
            return principal
        try:
            acquired = store.acquire_api_key(principal["key_hash"])
        except RuntimeError as error:
            messages = {
                "api_key_concurrency_limit": "API key concurrency limit reached",
                "api_key_rate_limit": "API key per-minute rate limit reached",
                "api_key_daily_limit": "API key daily request limit reached",
            }
            store.add_alert(
                "warning",
                str(error),
                str(principal["id"]),
                messages.get(str(error), "API key limit reached"),
            )
            raise HTTPException(
                status_code=429, detail=messages.get(str(error), "API key limit reached")
            ) from error
        if acquired is None:
            raise HTTPException(status_code=401, detail="API key is no longer active")
        request.state.api_key_id = acquired["id"]
        return {"kind": "api_key", **acquired}

    async def _release_api_key_slot(key_id: str) -> None:
        store.release_api_key(key_id)

    @app.middleware("http")
    async def release_api_key_after_response(request: Request, call_next):
        try:
            result = await call_next(request)
        except Exception:
            key_id = getattr(request.state, "api_key_id", "")
            if key_id:
                store.release_api_key(key_id)
            raise
        key_id = getattr(request.state, "api_key_id", "")
        if key_id:
            release = BackgroundTask(_release_api_key_slot, key_id)
            if result.background is None:
                result.background = release
            else:
                result.background = BackgroundTasks([result.background, release])
        return result

    @app.get("/", response_class=HTMLResponse)
    async def web_ui() -> HTMLResponse:
        # Local single-user UI: serve the page with the access token inlined so
        # its same-origin fetches authenticate. The token stays same-origin
        # (cross-site reads of this HTML are blocked by the browser), and the
        # page is only reachable by whoever can already read the local token.
        html = _WEB_UI_HTML.replace(
            "window.__FREEAPI_TOKEN__ || \"\"",
            json.dumps(token) + " || \"\"",
        )
        return HTMLResponse(html)

    @app.get("/health")
    async def health() -> dict[str, Any]:
        return {"status": "ok", "version": __version__}

    @app.get("/health/ready")
    async def readiness_health() -> Response:
        database_ok = False
        try:
            database_ok = store.healthy()
        except Exception:  # noqa: BLE001
            pass
        workers_ok = all(candidate.healthy for candidate in keyed_workers.values())
        payload = {
            "status": "ready" if database_ok and workers_ok else "unavailable",
            "database": database_ok,
            "workers": workers_ok,
            "worker_count": len(keyed_workers),
        }
        return UTF8JSONResponse(payload, status_code=200 if database_ok and workers_ok else 503)

    @app.get("/v1/admin/api-keys", dependencies=[Depends(require_token)])
    async def list_api_keys() -> dict[str, Any]:
        return {"object": "list", "data": store.list_api_keys()}

    @app.get("/v1/alerts", dependencies=[Depends(require_token)])
    async def list_alerts(status: str = "open", limit: int = 200) -> dict[str, Any]:
        return {"object": "list", "data": store.list_alerts(status, limit)}

    @app.post(
        "/v1/alerts/{alert_id}/acknowledge",
        dependencies=[Depends(require_token)],
    )
    async def acknowledge_alert(alert_id: int) -> dict[str, Any]:
        if not store.acknowledge_alert(alert_id):
            raise HTTPException(status_code=404, detail="open alert not found")
        return {"id": alert_id, "status": "acknowledged"}

    @app.get(
        "/v1/admin/api-key-usage", dependencies=[Depends(require_token)]
    )
    async def api_key_usage(key_id: str = "", days: int = 30) -> dict[str, Any]:
        return {
            "object": "list",
            "days": max(1, min(days, 90)),
            "data": store.api_key_usage_series(key_id, days),
        }

    @app.post("/v1/admin/api-keys", dependencies=[Depends(require_token)])
    async def create_api_key(body: APIKeyCreateRequest) -> dict[str, Any]:
        if body.expires_at is not None and body.expires_at <= time.time():
            raise HTTPException(status_code=400, detail="expires_at must be in the future")
        allowed_models = list(dict.fromkeys(model.strip() for model in body.allowed_models if model.strip()))
        if any(len(model) > 128 for model in allowed_models):
            raise HTTPException(status_code=400, detail="model id is too long")
        plaintext = "freeapi_" + secrets.token_urlsafe(32)
        key_id = uuid.uuid4().hex
        store.create_api_key(
            key_id,
            body.name.strip(),
            hashlib.sha256(plaintext.encode()).hexdigest(),
            plaintext[:14],
            allowed_models,
            body.concurrency_limit,
            body.rate_limit_per_minute,
            body.daily_limit,
            body.expires_at,
        )
        gateway_logger.info("API key created: id=%s name=%s", key_id, body.name)
        return {
            "id": key_id,
            "object": "api_key",
            "key": plaintext,
            "name": body.name.strip(),
            "allowed_models": allowed_models,
            "concurrency_limit": body.concurrency_limit,
            "rate_limit_per_minute": body.rate_limit_per_minute,
            "daily_limit": body.daily_limit,
            "expires_at": body.expires_at,
            "warning": "This key is shown only once.",
        }

    @app.patch(
        "/v1/admin/api-keys/{key_id}", dependencies=[Depends(require_token)]
    )
    async def update_api_key(key_id: str, body: APIKeyStateRequest) -> dict[str, Any]:
        changes = body.model_dump(exclude_unset=True)
        if "allowed_models" in changes and changes["allowed_models"] is not None:
            changes["allowed_models"] = list(
                dict.fromkeys(
                    str(model).strip()
                    for model in changes["allowed_models"]
                    if str(model).strip()
                )
            )
        if changes.get("expires_at") is not None and float(changes["expires_at"]) <= time.time():
            raise HTTPException(status_code=400, detail="expires_at must be in the future or null")
        if not store.update_api_key(key_id, changes):
            raise HTTPException(status_code=404, detail="API key not found")
        return next(key for key in store.list_api_keys() if key["id"] == key_id)

    @app.post(
        "/v1/admin/api-keys/{key_id}/rotate",
        dependencies=[Depends(require_token)],
    )
    async def rotate_api_key(key_id: str) -> dict[str, Any]:
        plaintext = "freeapi_" + secrets.token_urlsafe(32)
        if not store.rotate_api_key(
            key_id,
            hashlib.sha256(plaintext.encode()).hexdigest(),
            plaintext[:14],
        ):
            raise HTTPException(status_code=404, detail="API key not found")
        gateway_logger.warning("API key rotated: id=%s", key_id)
        return {
            "id": key_id,
            "key": plaintext,
            "warning": "The previous key is invalid and this value is shown only once.",
        }

    @app.delete(
        "/v1/admin/api-keys/{key_id}", dependencies=[Depends(require_token)]
    )
    async def delete_api_key(key_id: str) -> dict[str, Any]:
        if not store.delete_api_key(key_id):
            raise HTTPException(status_code=404, detail="API key not found")
        return {"id": key_id, "deleted": True}

    def _validate_real_model(model: str) -> None:
        errors = []
        for adapter_id in adapter_ids:
            try:
                ADAPTERS[adapter_id].build_options(model, {})
                return
            except ValueError as error:
                errors.append(str(error))
        raise HTTPException(status_code=400, detail="; ".join(errors))

    @app.get("/v1/admin/model-routing", dependencies=[Depends(require_token)])
    async def get_model_routing() -> dict[str, Any]:
        return {
            "aliases": model_aliases,
            "fallbacks": model_fallbacks,
            "default_model": settings.default_model,
        }

    @app.put("/v1/admin/model-routing", dependencies=[Depends(require_token)])
    async def set_model_routing(body: ModelRoutingRequest) -> dict[str, Any]:
        nonlocal model_aliases, model_fallbacks
        aliases = {key.strip(): value.strip() for key, value in body.aliases.items() if key.strip() and value.strip()}
        fallbacks = {key.strip(): value.strip() for key, value in body.fallbacks.items() if key.strip() and value.strip()}
        if any(len(key) > 128 or len(value) > 128 for key, value in [*aliases.items(), *fallbacks.items()]):
            raise HTTPException(status_code=400, detail="model id or alias is too long")
        for target in [*aliases.values(), *fallbacks.values()]:
            _validate_real_model(target)
        if body.default_model:
            target = aliases.get(body.default_model, body.default_model)
            _validate_real_model(target)
        model_aliases = aliases
        model_fallbacks = fallbacks
        settings.default_model = body.default_model.strip()
        store.set_setting("models.aliases", model_aliases)
        store.set_setting("models.fallbacks", model_fallbacks)
        store.set_setting("models.default", settings.default_model)
        return await get_model_routing()

    @app.get("/v1/admin/system", dependencies=[Depends(require_token)])
    async def system_information() -> dict[str, Any]:
        db_path = Path(settings.db_path)
        return {
            "version": __version__,
            "uptime_s": round(time.time() - started_at, 1),
            "host": settings.host,
            "port": settings.port,
            "adapters": adapter_ids,
            "default_model": settings.default_model,
            "database": str(db_path),
            "database_size_bytes": db_path.stat().st_size if db_path.exists() else 0,
            "schema_version": store.schema_version(),
            "profile_root": str(settings.profile_dir),
            "api_key_count": len(store.list_api_keys()),
            "log_persistence": log_persistence_enabled,
            "log_retention_days": log_retention_days,
        }

    @app.get("/v1/admin/backup", dependencies=[Depends(require_token)])
    async def backup_database() -> FileResponse:
        handle = tempfile.NamedTemporaryFile(
            prefix="freeapi-backup-", suffix=".sqlite", delete=False
        )
        handle.close()
        backup_path = Path(handle.name)
        try:
            store.backup_to(backup_path)
        except Exception:
            backup_path.unlink(missing_ok=True)
            raise
        return FileResponse(
            backup_path,
            filename=f"freeapi-backup-{time.strftime('%Y%m%d-%H%M%S')}.sqlite",
            media_type="application/vnd.sqlite3",
            background=BackgroundTask(backup_path.unlink, missing_ok=True),
        )

    @app.post("/v1/admin/restore", dependencies=[Depends(require_token)])
    async def restore_database(request: Request) -> dict[str, Any]:
        if request.headers.get("x-freeapi-confirm", "").lower() != "restore":
            raise HTTPException(
                status_code=400,
                detail="X-FreeAPI-Confirm: restore header is required",
            )
        if any(
            not is_terminal(job.state)
            for candidate in keyed_workers.values()
            for job in candidate.jobs.values()
        ) or any(int(key["active_requests"]) > 0 for key in store.list_api_keys()):
            raise HTTPException(status_code=409, detail="active requests must finish first")
        payload = await request.body()
        if not payload or len(payload) > 100 * 1024 * 1024:
            raise HTTPException(status_code=400, detail="backup must be 1 byte to 100 MB")
        handle = tempfile.NamedTemporaryFile(
            prefix="freeapi-restore-", suffix=".sqlite", delete=False
        )
        source_path = Path(handle.name)
        try:
            handle.write(payload)
            handle.close()
            store.restore_from(source_path)
            store.reset_active_api_keys()
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        finally:
            if not handle.closed:
                handle.close()
            source_path.unlink(missing_ok=True)
        gateway_logger.warning("database restored; service restart required")
        return {"restored": True, "restart_required": True}

    async def _adapter_status(
        adapter_id: str,
        controller: BrowserController | None = None,
        status_worker: Worker | None = None,
    ) -> dict[str, Any]:
        controller = controller or browsers[adapter_id]
        status_worker = status_worker or workers[adapter_id]
        if not controller.running:
            return {"browser": "stopped", "page": None}
        page = await controller.page()
        readiness = await status_worker.adapter.inspect_readiness(page)
        return {"browser": "running", "page": readiness}

    @app.get("/v1/browser/status", dependencies=[Depends(require_token)])
    async def browser_status() -> dict[str, Any]:
        status = await _adapter_status(default_adapter)
        if len(adapter_ids) > 1:
            status["adapters"] = {
                adapter_id: await _adapter_status(adapter_id)
                for adapter_id in adapter_ids
            }
        if len(devin_account_workers) > 1:
            status["devin_accounts"] = {
                account: await _adapter_status(
                    "devin",
                    devin_account_browsers[account],
                    account_worker,
                )
                for account, account_worker in devin_account_workers.items()
            }
        return status

    @app.get("/v1/dashboard/overview", dependencies=[Depends(require_token)])
    async def dashboard_overview() -> dict[str, Any]:
        """A compact, non-sensitive status snapshot for the bundled console."""
        provider_status: dict[str, Any] = {}
        for adapter_id in adapter_ids:
            try:
                provider_status[adapter_id] = await _adapter_status(adapter_id)
            except Exception as error:  # noqa: BLE001
                provider_status[adapter_id] = {
                    "browser": "error",
                    "page": None,
                    "message": str(error),
                }
        return {
            "object": "dashboard.overview",
            "version": __version__,
            "providers": provider_status,
            "provider_count": len(adapter_ids),
            "model_count": len(
                {
                    model
                    for adapter_id in adapter_ids
                    for model in ADAPTERS[adapter_id].known_models
                }
            ),
            "queue_size": sum(w.queue_size for w in keyed_workers.values()),
            "open_alerts": len(store.list_alerts("open", 1000)),
            "stats": store.dashboard_stats(),
            "devin": {
                "enabled": bool(devin_account_workers),
                "account_count": len(devin_account_workers),
                "available_count": len(_available_devin_accounts()),
                "cooling_count": sum(
                    1
                    for account in devin_account_workers
                    if _health_snapshot(account)["cooling_down"]
                ),
                "disabled_count": sum(
                    1
                    for health in devin_account_health.values()
                    if not health["enabled"]
                ),
                "strategy": settings.devin_pool_strategy,
            },
        }

    @app.post(
        "/v1/providers/{adapter}/open",
        dependencies=[Depends(require_token)],
    )
    async def open_provider_page(adapter: str) -> dict[str, Any]:
        if adapter not in workers:
            raise HTTPException(
                status_code=404,
                detail=f"gateway is serving adapters: {', '.join(adapter_ids)}",
            )
        if adapter == "devin":
            raise HTTPException(
                status_code=400,
                detail="use the Devin account login flow for Devin browser access",
            )
        try:
            readiness = await workers[adapter].open_provider_page()
        except Exception as error:  # noqa: BLE001
            raise HTTPException(
                status_code=502,
                detail={"error_kind": "browser_open_failed", "message": str(error)},
            ) from error
        return {"adapter": adapter, "browser": "running", "page": readiness}

    def _request_metadata(row: Any) -> dict[str, Any]:
        return {
            "id": row["id"],
            "session_id": row["session_id"],
            "adapter": row["adapter_id"],
            "state": row["state"],
            "error_kind": row["error_kind"],
            "diagnostic": row["diagnostic"],
            "created_at": row["created_at"],
            "started_at": row["started_at"],
            "finished_at": row["finished_at"],
        }

    @app.get("/v1/requests", dependencies=[Depends(require_token)])
    async def recent_requests(
        limit: int = 50,
        state: str = "",
        adapter: str = "",
        since: float | None = None,
    ) -> dict[str, Any]:
        rows = store.list_recent_jobs(limit, state, adapter, since)
        return {
            "object": "list",
            "data": [_request_metadata(row) for row in rows],
        }

    @app.get("/v1/requests/export", dependencies=[Depends(require_token)])
    async def export_requests(
        format: str = "csv",
        limit: int = 200,
        state: str = "",
        adapter: str = "",
        since: float | None = None,
    ) -> Response:
        rows = [
            _request_metadata(row)
            for row in store.list_recent_jobs(limit, state, adapter, since)
        ]
        if format == "json":
            return Response(
                json.dumps(rows, ensure_ascii=False, indent=2),
                media_type="application/json; charset=utf-8",
                headers={"Content-Disposition": "attachment; filename=freeapi-requests.json"},
            )
        if format != "csv":
            raise HTTPException(status_code=400, detail="format must be csv or json")
        output = io.StringIO(newline="")
        fields = list(rows[0]) if rows else [
            "id", "session_id", "adapter", "state", "error_kind", "diagnostic",
            "created_at", "started_at", "finished_at",
        ]
        writer = csv.DictWriter(output, fieldnames=fields)
        writer.writeheader()
        writer.writerows(
            {
                key: ("'" + value if isinstance(value, str) and value.startswith(("=", "+", "-", "@")) else value)
                for key, value in row.items()
            }
            for row in rows
        )
        return Response(
            "\ufeff" + output.getvalue(),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": "attachment; filename=freeapi-requests.csv"},
        )

    @app.get("/v1/requests/{job_id}", dependencies=[Depends(require_token)])
    async def request_detail(job_id: str) -> dict[str, Any]:
        row = store.get_job(job_id)
        if row is None:
            raise HTTPException(status_code=404, detail="request not found")
        session = store.get_session(row["session_id"])
        return {
            "id": row["id"],
            "session_id": row["session_id"],
            "adapter": session["adapter_id"] if session else "unknown",
            "state": row["state"],
            "error_kind": row["error_kind"],
            "diagnostic": row["diagnostic"],
            "created_at": row["created_at"],
            "started_at": row["started_at"],
            "finished_at": row["finished_at"],
            "events": store.list_job_events(job_id),
            "can_cancel": bool(
                (job_worker := _worker_for_job(job_id))
                and job_id in job_worker.jobs
                and not is_terminal(job_worker.jobs[job_id].state)
            ),
            "can_retry": bool(
                job_worker
                and job_id in job_worker.jobs
                and is_terminal(job_worker.jobs[job_id].state)
            ),
        }

    @app.post(
        "/v1/requests/{job_id}/retry", dependencies=[Depends(require_token)]
    )
    async def retry_request(job_id: str) -> dict[str, Any]:
        source_worker = _worker_for_job(job_id)
        source = source_worker.jobs.get(job_id) if source_worker else None
        if source is None:
            raise HTTPException(
                status_code=409,
                detail=(
                    "request content is no longer in memory; prompts are deliberately"
                    " not persisted, so this request cannot be retried"
                ),
            )
        if not is_terminal(source.state):
            raise HTTPException(status_code=409, detail="request is still active")
        retried = source_worker.submit(
            source.session_id,
            source.text,
            None,
            fresh_tab=source.fresh_tab,
            options=dict(source.options),
        )
        gateway_logger.info("request %s retried as %s", job_id, retried.id)
        return {
            "id": retried.id,
            "source_request_id": job_id,
            "state": retried.state.value,
        }

    @app.get("/v1/stats", dependencies=[Depends(require_token)])
    async def dashboard_statistics(hours: int = 24) -> dict[str, Any]:
        return {
            "object": "dashboard.statistics",
            "summary": store.dashboard_stats(),
            **store.stats_time_series(hours),
        }

    @app.get("/v1/logs", dependencies=[Depends(require_token)])
    async def dashboard_log_list(
        since_id: int = 0, level: str = "", limit: int = 200
    ) -> dict[str, Any]:
        return {
            "object": "list",
            "data": dashboard_logs.entries(
                since_id=since_id, level=level, limit=limit
            ),
        }

    @app.get("/v1/logs/history", dependencies=[Depends(require_token)])
    async def persisted_log_history(level: str = "", limit: int = 500) -> dict[str, Any]:
        return {
            "object": "list",
            "persistent": log_persistence_enabled,
            "retention_days": log_retention_days,
            "data": store.list_persisted_logs(level, limit),
        }

    @app.get("/v1/admin/log-config", dependencies=[Depends(require_token)])
    async def get_log_config() -> dict[str, Any]:
        return {
            "enabled": log_persistence_enabled,
            "retention_days": log_retention_days,
        }

    @app.put("/v1/admin/log-config", dependencies=[Depends(require_token)])
    async def set_log_config(body: LogPersistenceRequest) -> dict[str, Any]:
        nonlocal log_persistence_enabled, log_retention_days
        log_persistence_enabled = body.enabled
        log_retention_days = body.retention_days
        store.set_setting("logs.persistence_enabled", body.enabled)
        store.set_setting("logs.retention_days", body.retention_days)
        return await get_log_config()

    @app.get("/v1/logs/stream", dependencies=[Depends(require_token)])
    async def dashboard_log_stream(
        request: Request, since_id: int = 0, level: str = ""
    ) -> StreamingResponse:
        async def stream():
            cursor = since_id
            heartbeat_at = time.monotonic()
            while not await request.is_disconnected():
                rows = dashboard_logs.entries(
                    since_id=cursor, level=level, limit=200
                )
                for entry in rows:
                    cursor = max(cursor, int(entry["id"]))
                    yield f"data: {json.dumps(entry, ensure_ascii=False)}\n\n"
                if time.monotonic() - heartbeat_at >= 15:
                    yield ": heartbeat\n\n"
                    heartbeat_at = time.monotonic()
                await asyncio.sleep(0.5)

        return StreamingResponse(
            stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.get(
        "/v1/providers/devin/usage", dependencies=[Depends(require_token)]
    )
    async def devin_account_usage(request: Request) -> dict[str, Any]:
        if not devin_account_workers:
            raise HTTPException(
                status_code=404,
                detail="Devin adapter is not enabled for this server",
            )
        requested = _requested_account(request)
        accounts = [requested] if requested else list(devin_account_workers)
        if requested:
            _validate_devin_account(requested)
        try:
            if len(accounts) == 1:
                return await _cached_account_usage(accounts[0], force=True)
            results = await asyncio.gather(
                *(_cached_account_usage(account, force=True) for account in accounts),
                return_exceptions=True,
            )
            data = []
            for account, result in zip(accounts, results):
                if isinstance(result, AdapterError):
                    data.append(
                        {
                            "account": account,
                            "error_kind": result.state.value,
                            "message": result.diagnostic,
                        }
                    )
                elif isinstance(result, Exception):
                    data.append(
                        {"account": account, "error_kind": "failed", "message": str(result)}
                    )
                else:
                    data.append(result)
            return {"object": "list", "provider": "devin", "data": data}
        except AdapterError as error:
            status_code = {
                JobState.LOGIN_REQUIRED: 401,
                JobState.HUMAN_ACTION_REQUIRED: 409,
                JobState.RATE_LIMITED: 429,
            }.get(error.state, 502)
            raise HTTPException(
                status_code=status_code,
                detail={
                    "error_kind": error.state.value,
                    "message": error.diagnostic,
                },
            ) from error

    @app.get(
        "/v1/providers/devin/accounts", dependencies=[Depends(require_token)]
    )
    async def list_devin_accounts() -> dict[str, Any]:
        if not devin_account_workers:
            raise HTTPException(status_code=404, detail="Devin adapter is not enabled")
        return {
            "object": "list",
            "strategy": settings.devin_pool_strategy,
            "low_balance_threshold": low_balance_threshold,
            "usage_poll_interval_s": usage_poll_interval_s,
            "data": [
                {
                    "id": account,
                    "browser": (
                        "running"
                        if devin_account_browsers[account].running
                        else "stopped"
                    ),
                    "queue_size": account_worker.queue_size,
                    "health": _health_snapshot(account),
                    "usage": (
                        devin_usage_cache[account][1]
                        if account in devin_usage_cache
                        else None
                    ),
                    "smart_score": _smart_account_score(
                        account,
                        (
                            float(devin_usage_cache[account][1]["remaining_balance"])
                            if account in devin_usage_cache
                            and isinstance(
                                devin_usage_cache[account][1].get(
                                    "remaining_balance"
                                ),
                                (int, float),
                            )
                            else None
                        ),
                    ),
                    "login": _login_snapshot(account),
                }
                for account, account_worker in devin_account_workers.items()
            ],
        }

    @app.post(
        "/v1/providers/devin/accounts", dependencies=[Depends(require_token)]
    )
    async def add_devin_account(body: DevinAccountCreateRequest) -> dict[str, Any]:
        if "devin" not in adapter_ids:
            raise HTTPException(status_code=404, detail="Devin adapter is not enabled")
        try:
            account = (
                account_alias_from_username(body.username, devin_account_workers)
                if body.username is not None
                else validate_account_alias(body.id or "")
            )
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        if account in devin_account_workers:
            raise HTTPException(status_code=409, detail="Devin account already exists")
        base_profile = (
            settings.profile_dir if len(adapter_ids) == 1 else profile_dir_for("devin")
        )
        profile = base_profile if account == "default" else base_profile / account
        cls = ADAPTERS["devin"]
        controller = BrowserController(
            profile,
            headless=settings.headless,
            target_url_fragment=cls.url_fragment,
        )
        account_worker = Worker(settings, controller, cls(), store)
        key = f"devin@{account}"
        keyed_browsers[key] = controller
        keyed_workers[key] = account_worker
        devin_account_browsers[account] = controller
        devin_account_workers[account] = account_worker
        saved = store.get_devin_account_state(account) or {}
        devin_account_health[account] = {
            "enabled": True,
            "consecutive_failures": 0,
            "cooldown_until": 0.0,
            "last_error": None,
            "last_used_at": None,
            "last_failure_at": None,
            "quota_blocked": False,
            "last_usage_check_at": None,
            **saved,
        }
        if low_balance_threshold <= 0:
            devin_account_health[account]["quota_blocked"] = False
        devin_login_states[account] = {
            "phase": "idle",
            "message": "尚未启动辅助登录",
            "requires_human": False,
            "started_at": None,
            "updated_at": None,
            "finished_at": None,
            "username_hint": credential_vault.metadata(account)["username_hint"],
        }
        account_worker.start()
        _persist_devin_accounts()
        gateway_logger.info("Devin account added: %s", account)
        return {
            "id": account,
            "profile": str(profile),
            "health": _health_snapshot(account),
        }

    def _account_has_active_jobs(account: str) -> bool:
        return any(
            not is_terminal(job.state)
            for job in devin_account_workers[account].jobs.values()
        )

    @app.post(
        "/v1/providers/devin/accounts/{account}/stop",
        dependencies=[Depends(require_token)],
    )
    async def stop_devin_account(account: str) -> dict[str, Any]:
        _validate_devin_account(account)
        if _account_has_active_jobs(account):
            raise HTTPException(status_code=409, detail="account has an active request")
        if _login_task_running(account):
            raise HTTPException(status_code=409, detail="account has an active login task")
        await devin_account_browsers[account].stop()
        return {"account": account, "browser": "stopped"}

    @app.delete(
        "/v1/providers/devin/accounts/{account}",
        dependencies=[Depends(require_token)],
    )
    async def remove_devin_account(account: str) -> dict[str, Any]:
        account_worker = _validate_devin_account(account)
        if len(devin_account_workers) <= 1:
            raise HTTPException(status_code=409, detail="cannot remove the last Devin account")
        if _account_has_active_jobs(account):
            raise HTTPException(status_code=409, detail="account has an active request")
        if _login_task_running(account):
            raise HTTPException(status_code=409, detail="account has an active login task")
        controller = devin_account_browsers[account]
        await account_worker.stop()
        await controller.stop()
        runtime_key = next(
            key for key, value in keyed_workers.items() if value is account_worker
        )
        keyed_workers.pop(runtime_key, None)
        keyed_browsers.pop(runtime_key, None)
        devin_account_workers.pop(account, None)
        devin_account_browsers.pop(account, None)
        devin_account_health.pop(account, None)
        devin_login_states.pop(account, None)
        devin_login_tasks.pop(account, None)
        devin_login_cancels.pop(account, None)
        devin_usage_cache.pop(account, None)
        credentials_deleted = credential_vault.delete(account)
        if workers.get("devin") is account_worker:
            replacement_account = next(iter(devin_account_workers))
            workers["devin"] = devin_account_workers[replacement_account]
            browsers["devin"] = devin_account_browsers[replacement_account]
            if default_adapter == "devin":
                app.state.worker = workers["devin"]
                app.state.browser = browsers["devin"]
        _persist_devin_accounts()
        gateway_logger.info("Devin account removed (profile preserved): %s", account)
        return {
            "account": account,
            "removed": True,
            "profile_preserved": True,
            "profile": str(controller.profile_dir),
            "credentials_deleted": credentials_deleted,
        }

    @app.get(
        "/v1/providers/devin/pool/config",
        dependencies=[Depends(require_token)],
    )
    async def get_devin_pool_config() -> dict[str, Any]:
        if not devin_account_workers:
            raise HTTPException(status_code=404, detail="Devin adapter is not enabled")
        return {
            "strategy": settings.devin_pool_strategy,
            "strategies": ["manual", "round-robin", "highest-balance", "smart"],
            "low_balance_threshold": low_balance_threshold,
            "usage_poll_interval_s": usage_poll_interval_s,
            "persistent": True,
        }

    @app.put(
        "/v1/providers/devin/pool/config",
        dependencies=[Depends(require_token)],
    )
    async def set_devin_pool_config(body: DevinPoolConfigRequest) -> dict[str, Any]:
        nonlocal low_balance_threshold, usage_poll_interval_s
        allowed = {"manual", "round-robin", "highest-balance", "smart"}
        if body.strategy is not None and body.strategy not in allowed:
            raise HTTPException(
                status_code=400,
                detail=f"unsupported strategy; choose: {', '.join(sorted(allowed))}",
            )
        if body.strategy is not None:
            settings.devin_pool_strategy = body.strategy
            store.set_setting("devin.pool.strategy", body.strategy)
        if body.low_balance_threshold is not None:
            low_balance_threshold = body.low_balance_threshold
            store.set_setting(
                "devin.pool.low_balance_threshold", low_balance_threshold
            )
            for account in devin_account_health:
                cached = devin_usage_cache.get(account)
                balance = cached[1].get("remaining_balance") if cached else None
                devin_account_health[account]["quota_blocked"] = bool(
                    low_balance_threshold > 0
                    and isinstance(balance, (int, float))
                    and float(balance) <= low_balance_threshold
                )
                _persist_account_health(account)
        if body.usage_poll_interval_s is not None:
            usage_poll_interval_s = body.usage_poll_interval_s
            store.set_setting(
                "devin.pool.usage_poll_interval_s", usage_poll_interval_s
            )
        return {
            "strategy": settings.devin_pool_strategy,
            "low_balance_threshold": low_balance_threshold,
            "usage_poll_interval_s": usage_poll_interval_s,
            "persistent": True,
        }

    @app.get(
        "/v1/providers/devin/usage/history",
        dependencies=[Depends(require_token)],
    )
    async def devin_usage_history(
        hours: int = 24, account: str = ""
    ) -> dict[str, Any]:
        if account:
            _validate_devin_account(account)
        return {
            "object": "list",
            "hours": max(1, min(hours, 24 * 90)),
            "data": store.list_devin_usage_samples(hours, account),
        }

    @app.post(
        "/v1/providers/devin/accounts/{account}/open",
        dependencies=[Depends(require_token)],
    )
    async def open_devin_account(account: str) -> dict[str, Any]:
        try:
            account = validate_account_alias(account)
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        account_worker = _validate_devin_account(account)
        try:
            readiness = await account_worker.open_provider_page()
        except Exception as error:  # noqa: BLE001
            raise HTTPException(
                status_code=502,
                detail={"error_kind": "browser_open_failed", "message": str(error)},
            ) from error
        if readiness == "ready":
            _record_account_success(account)
        return {"account": account, "browser": "running", "page": readiness}

    @app.get(
        "/v1/providers/devin/accounts/{account}/login",
        dependencies=[Depends(require_token)],
    )
    async def get_devin_login(account: str) -> dict[str, Any]:
        try:
            account = validate_account_alias(account)
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        _validate_devin_account(account)
        return {"account": account, **_login_snapshot(account)}

    @app.post(
        "/v1/providers/devin/accounts/{account}/login",
        dependencies=[Depends(require_token)],
        status_code=202,
    )
    async def start_devin_login(
        account: str, body: DevinLoginRequest
    ) -> dict[str, Any]:
        try:
            account = validate_account_alias(account)
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        account_worker = _validate_devin_account(account)
        if _account_has_active_jobs(account):
            raise HTTPException(status_code=409, detail="account has an active request")
        if _login_task_running(account):
            raise HTTPException(status_code=409, detail="login task is already running")

        username = (body.username or "").strip()
        password = body.password.get_secret_value() if body.password is not None else ""
        totp_secret = (
            body.totp_secret.get_secret_value()
            if body.totp_secret is not None
            else ""
        )
        otp_url = (
            body.otp_url.get_secret_value() if body.otp_url is not None else ""
        )
        credentials: DevinCredentials | None = None
        try:
            if totp_secret and otp_url:
                raise CredentialError(
                    "choose either a local TOTP setup key or an OTP provider URL"
                )
            validated_otp_url = validate_otp_provider_url(otp_url) if otp_url else ""
            if username or password:
                if not username or not password:
                    raise CredentialError(
                        "Devin email and password must be provided together"
                    )
                credentials = DevinCredentials(
                    username=username,
                    password=password,
                    totp_secret=normalize_totp_secret(totp_secret),
                    otp_url=validated_otp_url,
                )
            else:
                credentials = credential_vault.load(account)
                if credentials is not None:
                    if totp_secret:
                        credentials.totp_secret = normalize_totp_secret(totp_secret)
                        credentials.otp_url = ""
                    elif validated_otp_url:
                        credentials.otp_url = validated_otp_url
                        credentials.totp_secret = ""
                    elif credentials.otp_url:
                        credentials.otp_url = validate_otp_provider_url(
                            credentials.otp_url
                        )
                elif totp_secret or validated_otp_url:
                    # Legacy GitHub OAuth support: allow the user to type its
                    # credentials manually while automating only the second factor.
                    credentials = DevinCredentials(
                        username="",
                        password="",
                        totp_secret=normalize_totp_secret(totp_secret),
                        otp_url=validated_otp_url,
                    )
            if body.remember:
                if credentials is None:
                    raise CredentialError(
                        "credentials are required when remember is enabled"
                    )
                credential_vault.save(account, credentials)
        except CredentialError as error:
            raise HTTPException(
                status_code=409,
                detail={"error_kind": "credential_error", "message": str(error)},
            ) from error

        hint = mask_username(credentials.username) if credentials else ""
        devin_login_states[account] = {
            "phase": "starting",
            "message": "辅助登录任务正在启动",
            "requires_human": False,
            "started_at": time.time(),
            "updated_at": time.time(),
            "finished_at": None,
            "username_hint": hint,
        }
        cancel_event = asyncio.Event()
        devin_login_cancels[account] = cancel_event

        def update(phase: str, message: str, requires_human: bool) -> None:
            _set_login_state(account, phase, message, requires_human)

        async def run_login() -> str:
            try:
                result = await account_worker.assisted_login(
                    credentials,
                    update,
                    cancel_event,
                    timeout_s=body.timeout_s,
                )
                if result == "authenticated":
                    _record_account_success(account)
                    gateway_logger.info("Devin account %s login succeeded", account)
                return result
            except asyncio.CancelledError:
                update("cancelled", "登录任务已取消，浏览器保持打开", False)
                raise
            except Exception as error:  # noqa: BLE001
                safe_message = redact_log_message(str(error))
                update(
                    "failed",
                    f"辅助登录失败：{safe_message or type(error).__name__}",
                    False,
                )
                gateway_logger.exception("Devin account %s assisted login failed", account)
                return "failed"

        task = asyncio.create_task(run_login(), name=f"devin-login-{account}")
        devin_login_tasks[account] = task
        gateway_logger.info(
            "Devin account %s assisted login started (saved=%s)",
            account,
            body.remember,
        )
        return {"account": account, **_login_snapshot(account)}

    @app.post(
        "/v1/providers/devin/accounts/onboard",
        dependencies=[Depends(require_token)],
        status_code=202,
    )
    async def onboard_devin_account(
        body: DevinAccountOnboardRequest,
    ) -> dict[str, Any]:
        """Atomically create an account profile and start assisted login.

        The username determines the immutable account id. Validation or login
        startup failures roll the new runtime entry back so the console never
        leaves a credential-less placeholder account behind.
        """

        created = await add_devin_account(
            DevinAccountCreateRequest(username=body.username)
        )
        account = created["id"]
        login_username = body.username if body.password is not None else None
        login_body = DevinLoginRequest(
            username=login_username,
            password=body.password,
            totp_secret=body.totp_secret,
            otp_url=body.otp_url,
            remember=body.remember,
            timeout_s=body.timeout_s,
        )
        try:
            return await start_devin_login(account, login_body)
        except Exception:
            # No login task exists when start_devin_login raises. Reuse the
            # normal removal path to stop the worker and clear every registry.
            await remove_devin_account(account)
            raise

    @app.post(
        "/v1/providers/devin/accounts/{account}/login/cancel",
        dependencies=[Depends(require_token)],
    )
    async def cancel_devin_login(account: str) -> dict[str, Any]:
        try:
            account = validate_account_alias(account)
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        _validate_devin_account(account)
        if not _login_task_running(account):
            raise HTTPException(status_code=409, detail="no active login task")
        devin_login_cancels[account].set()
        _set_login_state(account, "cancelling", "正在取消登录任务", False)
        return {"account": account, **_login_snapshot(account)}

    @app.delete(
        "/v1/providers/devin/accounts/{account}/credentials",
        dependencies=[Depends(require_token)],
    )
    async def delete_devin_login_credentials(account: str) -> dict[str, Any]:
        try:
            account = validate_account_alias(account)
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        _validate_devin_account(account)
        deleted = credential_vault.delete(account)
        if account in devin_login_states:
            devin_login_states[account]["username_hint"] = ""
        gateway_logger.info("Devin account %s saved credentials deleted", account)
        return {
            "account": account,
            "deleted": deleted,
            "credentials": credential_vault.metadata(account),
        }

    @app.patch(
        "/v1/providers/devin/accounts/{account}",
        dependencies=[Depends(require_token)],
    )
    async def update_devin_account(
        account: str, body: DevinAccountStateRequest
    ) -> dict[str, Any]:
        try:
            account = validate_account_alias(account)
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        _validate_devin_account(account)
        health = devin_account_health[account]
        if body.enabled is not None:
            health["enabled"] = body.enabled
        if body.clear_cooldown:
            health["cooldown_until"] = 0.0
            health["consecutive_failures"] = 0
            health["last_error"] = None
        _persist_account_health(account)
        gateway_logger.info(
            "Devin account %s state updated: enabled=%s clear_cooldown=%s",
            account,
            health["enabled"],
            body.clear_cooldown,
        )
        return {"account": account, "health": _health_snapshot(account)}

    @app.post("/v1/sessions", dependencies=[Depends(require_token)])
    async def create_session(
        body: CreateSessionRequest, request: Request
    ) -> dict[str, Any]:
        adapter_id = body.adapter or default_adapter
        if adapter_id not in workers:
            raise HTTPException(
                status_code=400,
                detail=f"gateway is serving adapters: {', '.join(adapter_ids)}",
            )
        account = ""
        stored_adapter_id = adapter_id
        if adapter_id == "devin":
            account, _selected_worker = await _select_devin_account(
                _requested_account(request)
            )
            stored_adapter_id = f"devin@{account}"
        elif _requested_account(request):
            raise HTTPException(
                status_code=400,
                detail="X-FreeAPI-Account is only valid for Devin requests",
            )
        session_id = uuid.uuid4().hex
        store.create_session(session_id, stored_adapter_id)
        result = {"id": session_id, "adapter": adapter_id}
        if account:
            result["account"] = account
        return result

    @app.get("/v1/sessions/{session_id}", dependencies=[Depends(require_token)])
    async def get_session(session_id: str) -> dict[str, Any]:
        row = store.get_session(session_id)
        if row is None:
            raise HTTPException(status_code=404, detail="session not found")
        stored_adapter = str(row["adapter_id"])
        adapter_id, _, account = stored_adapter.partition("@")
        result = {
            "id": row["id"],
            "adapter": adapter_id,
            "state": row["state"],
        }
        if account:
            result["account"] = account
        return result

    @app.post(
        "/v1/sessions/{session_id}/messages",
        dependencies=[Depends(require_token)],
    )
    async def send_message(session_id: str, body: SendMessageRequest) -> dict[str, Any]:
        row = store.get_session(session_id)
        if row is None:
            raise HTTPException(status_code=404, detail="session not found")
        session_worker = keyed_workers.get(row["adapter_id"]) or workers.get(
            row["adapter_id"]
        )
        if session_worker is None:
            raise HTTPException(
                status_code=409,
                detail="session account is not enabled by the running gateway",
            )
        try:
            job = session_worker.submit(session_id, body.text, body.idempotency_key)
        except asyncio.QueueFull:
            raise HTTPException(status_code=429, detail="job queue is full")
        return {"job_id": job.id, "state": job.state.value}

    @app.get("/v1/jobs/{job_id}", dependencies=[Depends(require_token)])
    async def get_job(job_id: str) -> dict[str, Any]:
        job_worker = _worker_for_job(job_id)
        job = job_worker.jobs.get(job_id) if job_worker else None
        if job is not None:
            return {
                "id": job.id,
                "session_id": job.session_id,
                "state": job.state.value,
                "error_kind": job.error_kind,
                "diagnostic": job.diagnostic,
                "final_text": job.final_text if is_terminal(job.state) else None,
            }
        row = store.get_job(job_id)
        if row is None:
            raise HTTPException(status_code=404, detail="job not found")
        return {
            "id": row["id"],
            "session_id": row["session_id"],
            "state": row["state"],
            "error_kind": row["error_kind"],
            "diagnostic": row["diagnostic"],
            "final_text": None,
        }

    @app.get("/v1/jobs/{job_id}/events", dependencies=[Depends(require_token)])
    async def job_events(job_id: str) -> StreamingResponse:
        job_worker = _worker_for_job(job_id)
        subscription = job_worker.subscribe(job_id) if job_worker else None
        if subscription is None:
            raise HTTPException(status_code=404, detail="job not found")
        _job, queue = subscription

        async def stream():
            while True:
                message = await queue.get()
                yield (
                    f"event: {message['event']}\n"
                    f"data: {json.dumps(message['data'], ensure_ascii=False)}\n\n"
                )
                if message is EVENT_STREAM_END or message["event"] == "stream.end":
                    return

        return StreamingResponse(stream(), media_type="text/event-stream")

    @app.get("/v1/models")
    async def list_models(
        principal: dict[str, Any] = Depends(require_api_access),
    ) -> dict[str, Any]:
        models: list[tuple[str, str]] = []
        seen: set[str] = set()
        for adapter_id in adapter_ids:
            for model in ADAPTERS[adapter_id].known_models:
                if model not in seen:
                    seen.add(model)
                    models.append((model, adapter_id))
        for alias, target in model_aliases.items():
            if alias in seen or not isinstance(target, str):
                continue
            try:
                owner, _ = _route_model(target, {})
            except HTTPException:
                continue
            seen.add(alias)
            models.append((alias, owner))
        allowed = set(principal.get("allowed_models") or [])
        if principal["kind"] == "api_key" and allowed and "*" not in allowed:
            models = [item for item in models if item[0] in allowed]
        return {
            "object": "list",
            "data": [
                {
                    "id": model,
                    "object": "model",
                    "created": int(time.time()),
                    "owned_by": f"freeapi/{adapter_id}",
                }
                for model, adapter_id in models
            ],
        }

    @app.get("/v1/model-capabilities")
    async def model_capabilities(
        principal: dict[str, Any] = Depends(require_api_access),
    ) -> dict[str, Any]:
        data: list[dict[str, Any]] = []
        seen: set[str] = set()
        for adapter_id in adapter_ids:
            for model in ADAPTERS[adapter_id].known_models:
                if model in seen:
                    continue
                seen.add(model)
                data.append(
                    {
                        "id": model,
                        "provider": adapter_id,
                        "streaming": True,
                        "images": True,
                        "reasoning": True,
                        "structured_output": "prompt_emulated",
                        "tools": "prompt_emulated",
                    }
                )
        allowed = set(principal.get("allowed_models") or [])
        if principal["kind"] == "api_key" and allowed and "*" not in allowed:
            data = [item for item in data if item["id"] in allowed]
        return {"object": "list", "data": data}

    def _submit_fresh(
        prompt: str,
        options: dict[str, Any],
        adapter_id: str,
        target_worker: Worker | None = None,
        account: str = "",
    ) -> asyncio.Queue:
        # Stateless protocol -> every request runs in its own fresh tab,
        # i.e. a brand-new page conversation.
        session_id = uuid.uuid4().hex
        stored_adapter_id = f"{adapter_id}@{account}" if account else adapter_id
        store.create_session(session_id, stored_adapter_id)
        target_worker = target_worker or workers[adapter_id]
        try:
            job = target_worker.submit(
                session_id, prompt, None, fresh_tab=True, options=options
            )
        except asyncio.QueueFull:
            raise HTTPException(status_code=429, detail="job queue is full")
        subscription = target_worker.subscribe(job.id)
        assert subscription is not None
        _job, queue = subscription
        return queue

    async def _collect(
        queue: asyncio.Queue, account: str = ""
    ) -> tuple[str, str]:
        content = ""
        reasoning = ""
        failure: dict[str, Any] | None = None
        while True:
            message = await queue.get()
            event = message["event"]
            if event == "response.completed":
                content = message["data"].get("text", "")
                reasoning = message["data"].get("reasoning", "")
            elif event in {"job.failed", "human_action.required"}:
                failure = message["data"]
            elif message is EVENT_STREAM_END or event == "stream.end":
                break
        if failure is not None:
            if account:
                devin_usage_cache.pop(account, None)
            error_kind = failure.get("error_kind")
            _record_account_failure(account, error_kind)
            status_code = {
                JobState.RATE_LIMITED.value: 429,
                JobState.LOGIN_REQUIRED.value: 401,
                JobState.HUMAN_ACTION_REQUIRED.value: 409,
                JobState.CANCELLED.value: 499,
            }.get(error_kind, 502)
            raise HTTPException(
                status_code=status_code,
                detail={
                    "error_kind": error_kind,
                    "message": failure.get("diagnostic", "generation failed"),
                },
            )
        if account:
            # A completed generation may have changed the displayed balance.
            devin_usage_cache.pop(account, None)
            _record_account_success(account)
        return content, reasoning

    @app.post("/v1/chat/completions")
    async def chat_completions(
        body: ChatCompletionRequest,
        request: Request,
        response: Response,
        principal: dict[str, Any] = Depends(require_api_request),
    ) -> Any:
        messages = [m.model_dump(exclude_none=True) for m in body.messages]
        base_prompt = build_prompt(messages)
        images = extract_images(messages)
        if not base_prompt:
            if not images:
                raise HTTPException(
                    status_code=400, detail="messages contain no text"
                )
            base_prompt = "请根据图片回答。"
        try:
            tool_protocol = (
                build_tool_protocol(body.tools, body.tool_choice)
                if body.tool_choice != "none"
                else None
            )
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        if body.tools and body.tool_choice != "none" and tool_protocol is None:
            raise HTTPException(status_code=400, detail="no valid function tools supplied")
        tool_instr = tool_protocol.instruction if tool_protocol else ""
        instruction = format_instruction(body.response_format)
        prompt = base_prompt
        if tool_instr:
            prompt += f"\n\n{tool_instr}"
        if instruction:
            prompt += f"\n\n{instruction}"
        if len(prompt) > MAX_MESSAGE_CHARS:
            raise HTTPException(
                status_code=400,
                detail=f"flattened prompt exceeds {MAX_MESSAGE_CHARS} characters",
            )

        requested_model = body.model or settings.default_model
        allowed_models = set(principal.get("allowed_models") or [])
        if (
            principal["kind"] == "api_key"
            and allowed_models
            and "*" not in allowed_models
            and requested_model not in allowed_models
        ):
            raise HTTPException(
                status_code=403,
                detail=f"API key is not allowed to use model '{requested_model}'",
            )
        if principal["kind"] == "api_key":
            store.record_api_key_model(principal["id"], requested_model or "default")
        route_adapter, options = _route_model(
            requested_model,
            {
                "temperature": body.temperature,
                "top_p": body.top_p,
                "stop": body.stop,
                "max_tokens": body.max_tokens,
                "enable_thinking": body.enable_thinking,
                "thinking_budget": body.thinking_budget,
                "enable_search": body.enable_search,
            },
        )
        if len(images) > MAX_IMAGES_PER_REQUEST:
            raise HTTPException(status_code=400, detail="too many images")
        for url in images:
            if not url.startswith(("http://", "https://", "data:")):
                raise HTTPException(
                    status_code=400, detail="image_url must be http(s) or data URL"
                )
        if images:
            options["images"] = images

        requested_account = _requested_account(request)
        selected_account = ""
        selected_worker = workers[route_adapter]
        if route_adapter == "devin":
            selected_account, selected_worker = await _select_devin_account(
                requested_account
            )
            response.headers["X-FreeAPI-Account"] = selected_account
        elif requested_account:
            raise HTTPException(
                status_code=400,
                detail="X-FreeAPI-Account is only valid for Devin requests",
            )

        cid = completion_id()
        model = requested_model or ADAPTERS[route_adapter].known_models[0]

        if not body.stream:
            content, reasoning = await _collect(
                _submit_fresh(
                    prompt,
                    options,
                    route_adapter,
                    selected_worker,
                    selected_account,
                ),
                selected_account,
            )
            if tool_protocol:
                calls = parse_tool_calls(content, tool_protocol)
                must_retry = tool_protocol.call_required or tool_protocol_attempted(
                    content, tool_protocol
                )
                if calls is None and must_retry:
                    retry_prompt = (
                        f"{prompt}\n\n"
                        f"{tool_protocol_retry_instruction(tool_protocol)}"
                    )
                    content, reasoning = await _collect(
                        _submit_fresh(
                            retry_prompt,
                            options,
                            route_adapter,
                            selected_worker,
                            selected_account,
                        ),
                        selected_account,
                    )
                    calls = parse_tool_calls(content, tool_protocol)
                    if calls is None:
                        raise HTTPException(
                            status_code=502,
                            detail={
                                "error_kind": "tool_protocol_error",
                                "message": (
                                    "model did not return a valid nonce-bound tool call "
                                    "after one correction retry"
                                ),
                            },
                        )
                if calls is not None:
                    return completion(
                        cid, model, "", reasoning, tool_calls=calls, prompt=prompt
                    )
            if instruction:
                # No constrained decoding: validate the reply and retry once
                # with an explicit correction before returning it raw.
                extracted = extract_json(content)
                if extracted is None:
                    retry_prompt = f"{prompt}\n\n{RETRY_INSTRUCTION}"
                    content, reasoning = await _collect(
                        _submit_fresh(
                            retry_prompt,
                            options,
                            route_adapter,
                            selected_worker,
                            selected_account,
                        ),
                        selected_account,
                    )
                    extracted = extract_json(content)
                if extracted is not None:
                    content = extracted
            return completion(cid, model, content, reasoning, prompt=prompt)

        queue = _submit_fresh(
            prompt,
            options,
            route_adapter,
            selected_worker,
            selected_account,
        )
        include_usage = bool((body.stream_options or {}).get("include_usage"))

        async def stream():
            def sse(payload: dict[str, Any]) -> str:
                return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"

            answer_parts: list[str] = []
            reasoning_parts: list[str] = []
            stream_failed = False
            stream_completed = False
            yield sse(chunk(cid, model, {"role": "assistant"}))
            while True:
                message = await queue.get()
                event = message["event"]
                data = message["data"]
                if event == "response.delta":
                    if data.get("channel") == "reasoning":
                        reasoning_parts.append(data["text"])
                        yield sse(chunk(cid, model, {"reasoning_content": data["text"]}))
                    elif tool_protocol:
                        # The answer may turn out to be a tool call: buffer it
                        # and decide when the reply is complete.
                        pass
                    else:
                        answer_parts.append(data["text"])
                        yield sse(chunk(cid, model, {"content": data["text"]}))
                elif event == "response.completed":
                    stream_completed = True
                    if tool_protocol:
                        text = data.get("text", "")
                        answer_parts = [text]
                        calls = parse_tool_calls(text, tool_protocol)
                        must_retry = (
                            tool_protocol.call_required
                            or tool_protocol_attempted(text, tool_protocol)
                        )
                        if calls is None and must_retry:
                            retry_prompt = (
                                f"{prompt}\n\n"
                                f"{tool_protocol_retry_instruction(tool_protocol)}"
                            )
                            retry_text, retry_reasoning = await _collect(
                                _submit_fresh(
                                    retry_prompt,
                                    options,
                                    route_adapter,
                                    selected_worker,
                                    selected_account,
                                ),
                                selected_account,
                            )
                            if retry_reasoning:
                                reasoning_parts.append(retry_reasoning)
                                yield sse(
                                    chunk(
                                        cid,
                                        model,
                                        {"reasoning_content": retry_reasoning},
                                    )
                                )
                            text = retry_text
                            answer_parts = [text]
                            calls = parse_tool_calls(text, tool_protocol)
                        if calls is not None:
                            for index, call in enumerate(calls):
                                yield sse(
                                    chunk(
                                        cid,
                                        model,
                                        {"tool_calls": [{"index": index, **call}]},
                                    )
                                )
                            yield sse(chunk(cid, model, {}, finish_reason="tool_calls"))
                        elif not must_retry:
                            yield sse(chunk(cid, model, {"content": text}))
                            yield sse(chunk(cid, model, {}, finish_reason="stop"))
                        else:
                            yield sse(
                                {
                                    "error": {
                                        "message": (
                                            "model did not return a valid nonce-bound "
                                            "tool call after one correction retry"
                                        ),
                                        "type": "tool_protocol_error",
                                    }
                                }
                            )
                    else:
                        yield sse(chunk(cid, model, {}, finish_reason="stop"))
                    if selected_account:
                        devin_usage_cache.pop(selected_account, None)
                elif event in {"job.failed", "human_action.required"}:
                    stream_failed = True
                    if selected_account:
                        devin_usage_cache.pop(selected_account, None)
                        _record_account_failure(
                            selected_account, data.get("error_kind")
                        )
                    yield sse(
                        {
                            "error": {
                                "message": data.get("diagnostic", "generation failed"),
                                "type": data.get("error_kind", "generation_failed"),
                            }
                        }
                    )
                elif message is EVENT_STREAM_END or event == "stream.end":
                    break
            if selected_account and stream_completed and not stream_failed:
                _record_account_success(selected_account)
            if include_usage:
                yield sse(
                    usage_chunk(
                        cid,
                        model,
                        prompt,
                        "".join(answer_parts),
                        "".join(reasoning_parts),
                    )
                )
            yield "data: [DONE]\n\n"

        stream_headers = (
            {"X-FreeAPI-Account": selected_account}
            if selected_account
            else None
        )
        return StreamingResponse(
            stream(), media_type="text/event-stream", headers=stream_headers
        )

    @app.post("/v1/jobs/{job_id}/cancel", dependencies=[Depends(require_token)])
    async def cancel_job(job_id: str) -> dict[str, Any]:
        job_worker = _worker_for_job(job_id)
        job = job_worker.jobs.get(job_id) if job_worker else None
        if job is None or job_worker is None:
            raise HTTPException(status_code=404, detail="job not found")
        accepted = job_worker.cancel(job_id)
        return {"job_id": job_id, "accepted": accepted, "state": job.state.value}

    return app
