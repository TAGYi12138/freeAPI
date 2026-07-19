from __future__ import annotations

import asyncio
import base64
import json
import mimetypes
import re
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Page, async_playwright

from ..direct import DirectAuthExpired, DirectProtocolRequired, DirectUnavailable
from ..state import JobState
from .bailian import materialize_image
from .base import (
    CHANNEL_ANSWER,
    CHANNEL_REASONING,
    AdapterError,
    AdapterOutcome,
    DeltaCallback,
    ProviderAdapter,
    SubmittedCallback,
)

DEVIN_URL = "https://app.devin.ai/"
DEFAULT_MODEL = "devin"
KNOWN_MODELS = [
    DEFAULT_MODEL,
    "devin-lite",
    "devin-normal",
    "devin-ultra",
    "devin-swe-1.7",
    "devin-swe-1.7-lightning",
    "devin-gpt-5.6",
    "devin-fusion",
]
MODEL_ALIASES = {
    "": DEFAULT_MODEL,
    "devin-latest": DEFAULT_MODEL,
    "devin_lite": "devin-lite",
    "devin-2-5": "devin-normal",
    "devin-swe-1-7": "devin-swe-1.7",
    "devin-swe-1-7-lightning": "devin-swe-1.7-lightning",
    "devin-gpt-5-6": "devin-gpt-5.6",
    "devin-auto": "devin-fusion",
}
MODEL_VERSION_OVERRIDES = {
    DEFAULT_MODEL: "devin-2-5",
    "devin-lite": "devin_lite",
    "devin-normal": "devin-2-5",
    "devin-ultra": "devin-ultra",
    "devin-swe-1.7": "devin-swe-1-7",
    "devin-swe-1.7-lightning": "devin-swe-1-7-lightning",
    "devin-gpt-5.6": "devin-gpt-5-6",
    "devin-fusion": "devin-auto",
}
SESSION_RE = re.compile(r"/sessions/(?:devin-)?([0-9a-f]{32})(?:[/?#]|$)", re.I)

# This runs before Devin's application code. It observes the credentials that
# the signed-in frontend already uses and tees its live WebSocket events. The
# values remain in page memory and are never written to disk or logs by us.
DEVIN_HOOK_JS = r"""
() => {
  if (window.__freeapiDevinHook) return;
  window.__freeapiDevinHook = true;
  const state = window.__freeapiDevin = {
    auth: '', orgId: '', frames: [], socket: null
  };
  const learnHeaders = (source) => {
    try {
      const h = new Headers(source || {});
      const auth = h.get('authorization');
      const org = h.get('x-cog-org-id');
      if (auth) state.auth = auth;
      if (org) state.orgId = org;
    } catch (e) {}
  };
  const nativeFetch = window.fetch;
  if (nativeFetch) {
    window.fetch = function(input, init) {
      try {
        if (input && typeof input !== 'string') learnHeaders(input.headers);
        if (init) learnHeaders(init.headers);
      } catch (e) {}
      return nativeFetch.apply(this, arguments);
    };
  }
  const NativeWebSocket = window.WebSocket;
  if (NativeWebSocket) {
    const WrappedWebSocket = function(url, protocols) {
      const ws = protocols === undefined
        ? new NativeWebSocket(url)
        : new NativeWebSocket(url, protocols);
      const u = String(url || '');
      if (u.includes('/api/events/') && u.includes('/live')) {
        state.socket = ws;
        ws.addEventListener('message', (ev) => {
          if (typeof ev.data === 'string') state.frames.push(ev.data);
        });
        ws.addEventListener('close', () => {
          if (state.socket === ws) state.socket = null;
        });
      }
      return ws;
    };
    WrappedWebSocket.prototype = NativeWebSocket.prototype;
    Object.defineProperties(WrappedWebSocket, {
      CONNECTING: { value: NativeWebSocket.CONNECTING },
      OPEN: { value: NativeWebSocket.OPEN },
      CLOSING: { value: NativeWebSocket.CLOSING },
      CLOSED: { value: NativeWebSocket.CLOSED },
    });
    window.WebSocket = WrappedWebSocket;
  }
}
"""

API_FETCH_JS = r"""
async ({path, method, body}) => {
  const s = window.__freeapiDevin || {};
  const headers = {'Content-Type': 'application/json'};
  if (s.auth) headers.Authorization = s.auth;
  if (s.orgId) headers['x-cog-org-id'] = s.orgId;
  try {
    const init = {method, headers, credentials: 'include'};
    if (body !== null && body !== undefined) init.body = JSON.stringify(body);
    const response = await fetch(path, init);
    const text = await response.text();
    let data = null;
    try { data = text ? JSON.parse(text) : null; } catch (e) { data = text; }
    return {status: response.status, data};
  } catch (e) {
    return {status: 0, data: String(e)};
  }
}
"""

UPLOAD_ATTACHMENT_JS = r"""
async ({filename, mimeType, base64Data}) => {
  const s = window.__freeapiDevin || {};
  const headers = {};
  if (s.auth) headers.Authorization = s.auth;
  if (s.orgId) headers['x-cog-org-id'] = s.orgId;
  try {
    const raw = atob(base64Data);
    const bytes = new Uint8Array(raw.length);
    for (let i = 0; i < raw.length; i += 1) bytes[i] = raw.charCodeAt(i);
    const form = new FormData();
    form.append('file', new Blob([bytes], {type: mimeType}), filename);
    const response = await fetch('/api/upload-attachment', {
      method: 'POST', headers, credentials: 'include', body: form,
    });
    const text = await response.text();
    let data = null;
    try { data = text ? JSON.parse(text) : null; } catch (e) { data = text; }
    return {status: response.status, data};
  } catch (e) {
    return {status: 0, data: String(e)};
  }
}
"""

WS_SEND_JS = r"""
({messages}) => {
  const s = window.__freeapiDevin || {};
  if (!s.socket || s.socket.readyState !== 1) return false;
  for (const message of messages) s.socket.send(JSON.stringify(message));
  return true;
}
"""

CAPACITY_WAIT_JS = r"""
() => {
  const text = String(document.body?.innerText || '').toLowerCase();
  return text.includes('waiting for capacity') ||
    text.includes('high server load') ||
    text.includes('waiting for server capacity') ||
    text.includes('等待容量') ||
    text.includes('服务器负载较高');
}
"""


@dataclass
class DevinEventAccumulator:
    answer: str = ""
    reasoning: str = ""
    streams: dict[tuple[str, str], str] = field(default_factory=dict)
    blocked: bool = False
    saw_activity: bool = False
    human_action: str = ""

    def consume(self, raw: str) -> list[tuple[str, str]]:
        try:
            envelope = json.loads(raw)
        except (TypeError, json.JSONDecodeError):
            return []
        if envelope.get("type") != "devin_event":
            return []
        event = envelope.get("event")
        if not isinstance(event, dict):
            return []
        event_type = str(event.get("type") or "")
        if event_type == "status_update":
            status = str(event.get("enum") or "")
            if status in {
                "resume_requested",
                "running",
                "working",
                "queued",
                "waiting",
                "waiting_for_capacity",
                "capacity_wait",
            }:
                self.saw_activity = True
                self.blocked = False
            elif status == "blocked":
                self.blocked = True
                message = str(event.get("message") or "")
                if event.get("block_on_user") and message:
                    self.human_action = message
            return []
        if event_type not in {"devin_message", "devin_thoughts"}:
            return []

        self.saw_activity = True
        channel = CHANNEL_ANSWER if event_type == "devin_message" else CHANNEL_REASONING
        event_id = str(event.get("event_id") or "")
        key = (event_type, event_id)
        current = self.streams.get(key, "")
        deltas: list[tuple[str, str]] = []
        ops = event.get("ops")
        if isinstance(ops, list):
            for op in ops:
                if not isinstance(op, dict) or op.get("path") != "/message":
                    continue
                value = op.get("value")
                if not isinstance(value, str):
                    continue
                if op.get("op") == "set":
                    # A repeated set is a snapshot; only emit its unseen suffix.
                    delta = value[len(current) :] if value.startswith(current) else value
                    current = value
                elif op.get("op") == "append":
                    delta = value
                    current += value
                else:
                    continue
                if delta:
                    deltas.append((channel, delta))
        else:
            full = event.get("message")
            if isinstance(full, str):
                delta = full[len(current) :] if full.startswith(current) else (full if not current else "")
                current = full
                if delta:
                    deltas.append((channel, delta))
        self.streams[key] = current
        for out_channel, delta in deltas:
            if out_channel == CHANNEL_ANSWER:
                self.answer += delta
            else:
                self.reasoning += delta
        return deltas


@dataclass
class _PageState:
    hook_installed: bool = False
    bootstrapped: bool = False
    session_id: str = ""
    user_id: str = ""
    username: str = ""
    created_by_adapter: bool = False
    frame_cursor: int = 0
    baseline_message_event_id: str = ""
    baseline_status_event_id: str = ""


@dataclass(frozen=True)
class _DirectCredentials:
    authorization: str
    org_id: str
    cookies: list[dict[str, Any]]
    username: str
    user_id: str
    user_agent: str


def build_rich_content(
    text: str, attachments: list[dict[str, Any]]
) -> tuple[str, list[dict[str, Any]]]:
    rich_content: list[dict[str, Any]] = [{"text": text}]
    message = text
    for attachment in attachments:
        url = str(attachment["url"])
        marker = "\nATTACHMENT:" + json.dumps(url, ensure_ascii=False)
        message += marker
        rich_content.append(
            {
                "type": "attachment",
                "text": marker,
                "url": url,
                "filename": attachment["filename"],
                "fileSize": attachment["fileSize"],
            }
        )
    return message, rich_content


class DevinAdapter(ProviderAdapter):
    adapter_id = "devin"
    target_url = DEVIN_URL
    url_fragment = "app.devin.ai"
    known_models = KNOWN_MODELS
    supports_direct = True

    def __init__(self) -> None:
        self._states: dict[int, _PageState] = {}
        self._direct_credentials: _DirectCredentials | None = None
        self._direct_protocol_blocked = False

    async def capture_direct_credentials(self, page: Page) -> None:
        state = await self._bootstrap(page)
        captured = await page.evaluate(
            """() => {
              const s = window.__freeapiDevin || {};
              return {
                authorization: String(s.auth || ''),
                orgId: String(s.orgId || ''),
                userAgent: navigator.userAgent || '',
              };
            }"""
        )
        authorization = str((captured or {}).get("authorization") or "")
        org_id = str((captured or {}).get("orgId") or "")
        if not authorization or not org_id:
            return
        cookies = await page.context.cookies(DEVIN_URL)
        self._direct_credentials = _DirectCredentials(
            authorization=authorization,
            org_id=org_id,
            cookies=cookies,
            username=state.username,
            user_id=state.user_id,
            user_agent=str((captured or {}).get("userAgent") or ""),
        )

    def invalidate_direct_credentials(self) -> None:
        self._direct_credentials = None

    async def direct_converse(
        self,
        text: str,
        on_submitted: SubmittedCallback,
        on_delta: DeltaCallback,
        cancel_event: asyncio.Event,
        model_param: dict[str, Any] | None,
        images: list[str] | None,
        start_timeout_s: float,
        total_timeout_s: float,
        poll_interval_s: float,
    ) -> AdapterOutcome:
        credentials = self._direct_credentials
        if credentials is None or images or self._direct_protocol_blocked:
            raise DirectUnavailable
        params = model_param or {}
        devin_id = "devin-" + uuid.uuid4().hex
        session_id = devin_id.removeprefix("devin-")
        message, rich_content = build_rich_content(text, [])
        body = {
            "devin_id": devin_id,
            "user_message": message,
            "username": credentials.username,
            "snapshot_id": None,
            "additional_args": {
                "planning_mode": params.get("planning_mode", "automatic"),
                "planner_type": params.get("planner_type", "fast"),
                "devin_version_override": params.get(
                    "devin_version_override", "devin_lite"
                ),
            },
            "repos": [],
            "tags": [],
            "rich_content": rich_content,
        }
        headers = {
            "Authorization": credentials.authorization,
            "x-cog-org-id": credentials.org_id,
            "Content-Type": "application/json",
            "Origin": DEVIN_URL.rstrip("/"),
            "Referer": DEVIN_URL,
        }
        async with async_playwright() as playwright:
            client = await playwright.request.new_context(
                base_url=DEVIN_URL,
                extra_http_headers=headers,
                storage_state={"cookies": credentials.cookies, "origins": []},
                user_agent=credentials.user_agent or None,
            )
            try:
                try:
                    response = await client.post(
                        "/api/sessions", data=body, timeout=30_000
                    )
                except PlaywrightError as error:
                    raise AdapterError(
                        JobState.FAILED,
                        f"Devin direct session create failed: {type(error).__name__}",
                    ) from error
                if response.status == 401:
                    raise DirectAuthExpired
                if response.status == 403:
                    self._direct_protocol_blocked = True
                    raise DirectProtocolRequired
                if response.status in {402, 429}:
                    raise AdapterError(
                        JobState.RATE_LIMITED, "Devin rate limit or quota reached"
                    )
                if not response.ok:
                    raise AdapterError(
                        JobState.FAILED,
                        f"Devin direct session create returned HTTP {response.status}",
                    )
                await on_submitted()

                started = time.monotonic()
                first_activity_at: float | None = None
                answer = ""
                reasoning = ""
                while True:
                    if cancel_event.is_set():
                        raise AdapterError(
                            JobState.CANCELLED, "Devin direct generation cancelled"
                        )
                    elapsed = time.monotonic() - started
                    if elapsed > total_timeout_s:
                        raise AdapterError(
                            JobState.TIMEOUT,
                            "Devin direct response exceeded total timeout",
                        )
                    try:
                        detail = await client.get(
                            f"/api/sessions/devin-{session_id}", timeout=30_000
                        )
                    except PlaywrightError as error:
                        raise AdapterError(
                            JobState.FAILED,
                            f"Devin direct status poll failed: {type(error).__name__}",
                        ) from error
                    if detail.status == 401:
                        raise AdapterError(
                            JobState.LOGIN_REQUIRED,
                            "Devin credentials expired after session submission",
                        )
                    if detail.status == 403:
                        raise AdapterError(
                            JobState.HUMAN_ACTION_REQUIRED,
                            "Devin rejected status access after session submission",
                        )
                    if detail.status in {402, 429}:
                        raise AdapterError(
                            JobState.RATE_LIMITED,
                            "Devin rate limit or quota reached",
                        )
                    if not detail.ok:
                        raise AdapterError(
                            JobState.FAILED,
                            f"Devin direct status returned HTTP {detail.status}",
                        )
                    try:
                        envelope = await detail.json()
                    except ValueError:
                        envelope = None
                    data = envelope.get("data") if isinstance(envelope, dict) else None
                    if isinstance(data, dict):
                        latest_status = data.get("latest_status_contents")
                        status = (
                            str(latest_status.get("enum") or "")
                            if isinstance(latest_status, dict)
                            else ""
                        )
                        if status:
                            first_activity_at = first_activity_at or time.monotonic()
                        contents = data.get("latest_message_contents")
                        full = ""
                        if (
                            isinstance(contents, dict)
                            and contents.get("type") == "devin_message"
                            and isinstance(contents.get("message"), str)
                        ):
                            full = contents["message"]
                        if full and full != answer:
                            delta = full[len(answer):] if full.startswith(answer) else full
                            if delta:
                                await on_delta(delta, CHANNEL_ANSWER)
                            answer = full
                            first_activity_at = first_activity_at or time.monotonic()
                        if status in {"blocked", "finished"} and answer:
                            return AdapterOutcome(
                                text=answer,
                                reasoning=reasoning,
                                completion_signal="direct_session_detail_terminal",
                            )
                    if first_activity_at is None and elapsed > start_timeout_s:
                        raise AdapterError(
                            JobState.TIMEOUT,
                            "Devin direct response did not start",
                        )
                    await asyncio.sleep(max(0.2, poll_interval_s))
            finally:
                try:
                    await client.post(
                        "/api/sessions/bulk-archive",
                        data={"archive": True, "session_ids": [devin_id]},
                        timeout=30_000,
                    )
                except PlaywrightError:
                    pass
                await client.dispose()

    def _state(self, page: Page) -> _PageState:
        key = id(page)
        state = self._states.get(key)
        if state is None:
            state = self._states[key] = _PageState()
            try:
                page.once("close", lambda *_: self._states.pop(key, None))
            except Exception:
                pass
        return state

    @classmethod
    def build_options(cls, model: str, params: dict[str, Any]) -> dict[str, Any]:
        resolved = MODEL_ALIASES.get(model, model)
        if resolved not in KNOWN_MODELS:
            raise ValueError(f"unsupported Devin model: {model}")
        return {
            "model_param": {
                "planning_mode": "automatic",
                "planner_type": "fast",
                "devin_version_override": MODEL_VERSION_OVERRIDES[resolved],
            }
        }

    async def detect_page(self, page: Page) -> bool:
        return self.url_fragment in page.url

    async def inspect_readiness(self, page: Page) -> str:
        if not await self.detect_page(page):
            return "site_changed"
        try:
            body = (await page.locator("body").inner_text(timeout=3000)).lower()
        except Exception:
            return "site_changed"
        if any(
            word in body
            for word in (
                "sign in",
                "log in",
                "登录",
                "continue with google",
                "continue with github",
                "sign in with github",
            )
        ):
            return "login_required"
        return "ready"

    async def _install_hook(self, page: Page) -> None:
        state = self._state(page)
        if state.hook_installed:
            return
        await page.add_init_script(f"({DEVIN_HOOK_JS})()")
        await page.evaluate(DEVIN_HOOK_JS)
        state.hook_installed = True

    async def _bootstrap(self, page: Page) -> _PageState:
        state = self._state(page)
        await self._install_hook(page)
        if not state.bootstrapped:
            # The hook must precede app startup so it can observe auth headers
            # and the WebSocket constructor.
            await page.reload(wait_until="domcontentloaded")
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                ready = await page.evaluate(
                    "() => { const s=window.__freeapiDevin||{}; return !!(s.auth && s.orgId); }"
                )
                if ready:
                    break
                await asyncio.sleep(0.25)
            else:
                raise AdapterError(
                    JobState.LOGIN_REQUIRED,
                    "Devin login credentials were not observed; run `freeapi open --adapter devin` and sign in",
                )
            membership = await self._api(page, "/api/users/current-membership", "GET")
            data = membership.get("data") if isinstance(membership, dict) else None
            if isinstance(data, dict):
                user = data.get("user") or {}
                state.username = str(user.get("name") or user.get("email") or "")
                state.user_id = str(user.get("user_id") or user.get("id") or "")
            state.bootstrapped = True
        match = SESSION_RE.search(page.url)
        if match and not state.session_id:
            state.session_id = match.group(1)
        if state.session_id and not state.user_id:
            detail = await self._api(
                page, f"/api/sessions/devin-{state.session_id}", "GET"
            )
            data = detail.get("data") if isinstance(detail, dict) else None
            if isinstance(data, dict):
                state.user_id = str(data.get("user_id") or data.get("created_by") or "")
        return state

    async def _api(self, page: Page, path: str, method: str, body: Any = None) -> dict[str, Any]:
        result = await page.evaluate(API_FETCH_JS, {"path": path, "method": method, "body": body})
        status = int(result.get("status") or 0)
        if status == 401:
            raise AdapterError(JobState.LOGIN_REQUIRED, f"Devin API returned 401 for {path}")
        if status == 403:
            raise AdapterError(JobState.HUMAN_ACTION_REQUIRED, f"Devin API returned 403 for {path}")
        if status in {402, 429}:
            raise AdapterError(JobState.RATE_LIMITED, "Devin rate limit or quota reached")
        if status < 200 or status >= 300:
            raise AdapterError(JobState.FAILED, f"Devin API {method} {path} returned HTTP {status}")
        return result

    async def _upload_image(self, page: Page, path: Path, index: int) -> dict[str, Any]:
        data = await asyncio.to_thread(path.read_bytes)
        mime_type = mimetypes.guess_type(path.name)[0] or "image/png"
        filename = f"image-{index}{path.suffix or '.png'}"
        result = await page.evaluate(
            UPLOAD_ATTACHMENT_JS,
            {
                "filename": filename,
                "mimeType": mime_type,
                "base64Data": base64.b64encode(data).decode("ascii"),
            },
        )
        status = int(result.get("status") or 0)
        if status == 401:
            raise AdapterError(JobState.LOGIN_REQUIRED, "Devin attachment upload returned 401")
        if status == 403:
            raise AdapterError(
                JobState.HUMAN_ACTION_REQUIRED,
                "Devin attachment upload returned 403",
            )
        if status in {402, 429}:
            raise AdapterError(JobState.RATE_LIMITED, "Devin attachment upload was rate limited")
        value = result.get("data")
        if isinstance(value, dict):
            value = value.get("url") or value.get("attachment_url")
        if status < 200 or status >= 300 or not isinstance(value, str) or not value:
            raise AdapterError(
                JobState.FAILED,
                f"Devin attachment upload failed with HTTP {status}",
            )
        return {"url": value, "filename": filename, "fileSize": len(data)}

    async def _upload_images(
        self, page: Page, images: list[str]
    ) -> list[dict[str, Any]]:
        try:
            with tempfile.TemporaryDirectory(prefix="freeapi-devin-") as temp:
                directory = Path(temp)
                paths = await asyncio.to_thread(
                    lambda: [materialize_image(source, directory) for source in images]
                )
                attachments = []
                for index, path in enumerate(paths, 1):
                    attachments.append(await self._upload_image(page, path, index))
                return attachments
        except AdapterError:
            raise
        except Exception as error:
            raise AdapterError(
                JobState.FAILED, f"failed to prepare Devin image attachment: {error}"
            ) from error

    async def get_account_usage(self, page: Page) -> dict[str, Any]:
        """Return the same account balance and limits shown by Devin's UI."""
        await self._bootstrap(page)
        org_id = await page.evaluate(
            "() => String((window.__freeapiDevin||{}).orgId || '')"
        )
        if not org_id:
            raise AdapterError(JobState.LOGIN_REQUIRED, "Devin organization was not observed")
        status = (
            await self._api(page, f"/api/{org_id}/billing/status", "GET")
        ).get("data")
        quota = (
            await self._api(page, f"/api/{org_id}/billing/quota/usage", "GET")
        ).get("data")
        limits = (
            await self._api(page, f"/api/{org_id}/billing/usage/limits", "GET")
        ).get("data")
        status = status if isinstance(status, dict) else {}
        quota = quota if isinstance(quota, dict) else {}
        limits = limits if isinstance(limits, dict) else {}
        remaining = status.get("overage_credits")
        if remaining is None:
            remaining = quota.get("overage_balance")
        if remaining is None:
            remaining = status.get("available_credits")
        return {
            "object": "provider.account_usage",
            "provider": "devin",
            "plan": status.get("plan_slug"),
            "currency": "USD",
            "remaining_balance": remaining,
            "available_credits": status.get("available_credits"),
            "overage_credits": status.get("overage_credits"),
            "uses_quota": status.get("uses_quota"),
            "daily_percentage": quota.get("daily_percentage"),
            "weekly_percentage": quota.get("weekly_percentage"),
            "daily_reset_at": quota.get("daily_reset_at"),
            "weekly_reset_at": quota.get("weekly_reset_at"),
            "max_acu_limit": limits.get("max_acu_limit"),
            "max_total_session_acu_limit": limits.get(
                "max_total_session_acu_limit"
            ),
        }

    async def _wait_socket(self, page: Page, timeout_s: float = 20) -> None:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            opened = await page.evaluate(
                "() => { const s=window.__freeapiDevin||{}; return !!(s.socket && s.socket.readyState===1); }"
            )
            if opened:
                return
            await asyncio.sleep(0.2)
        raise AdapterError(JobState.SITE_CHANGED, "Devin live event WebSocket did not open")

    async def send_message(
        self,
        page: Page,
        text: str,
        model_param: dict[str, Any] | None = None,
        images: list[str] | None = None,
        mode: str | None = None,
    ) -> None:
        state = await self._bootstrap(page)
        params = model_param or {}
        attachments = await self._upload_images(page, images or []) if images else []
        message, rich_content = build_rich_content(text, attachments)
        if not state.session_id:
            devin_id = "devin-" + uuid.uuid4().hex
            body = {
                "devin_id": devin_id,
                "user_message": message,
                "username": state.username,
                "snapshot_id": None,
                "additional_args": {
                    "planning_mode": params.get("planning_mode", "automatic"),
                    "planner_type": params.get("planner_type", "fast"),
                    "devin_version_override": params.get("devin_version_override", "devin_lite"),
                },
                "repos": [],
                "tags": [],
                "rich_content": rich_content,
            }
            await self._api(page, "/api/sessions", "POST", body)
            state.session_id = devin_id.removeprefix("devin-")
            state.created_by_adapter = True
            await page.goto(f"{DEVIN_URL}sessions/{state.session_id}", wait_until="domcontentloaded")
            state.frame_cursor = 0
            await self._wait_socket(page)
            detail = await self._api(
                page, f"/api/sessions/devin-{state.session_id}", "GET"
            )
            data = detail.get("data") if isinstance(detail, dict) else None
            if isinstance(data, dict):
                state.user_id = str(data.get("user_id") or data.get("created_by") or "")
            return

        detail = await self._api(
            page, f"/api/sessions/devin-{state.session_id}", "GET"
        )
        detail_data = detail.get("data") if isinstance(detail, dict) else None
        if isinstance(detail_data, dict):
            state.baseline_message_event_id = str(
                detail_data.get("latest_message_event_id") or ""
            )
            state.baseline_status_event_id = str(
                detail_data.get("latest_status_event_id") or ""
            )
            if not state.user_id:
                state.user_id = str(
                    detail_data.get("user_id") or detail_data.get("created_by") or ""
                )
        await self._wait_socket(page)
        # Establish the frame boundary before submitting the follow-up.
        state.frame_cursor = await page.evaluate(
            "() => ((window.__freeapiDevin||{}).frames||[]).length"
        )
        event_id = "event-" + uuid.uuid4().hex
        messages: list[dict[str, Any]] = []
        if state.user_id:
            messages.append({"type": "play", "user_id": state.user_id})
        messages.append(
            {
                "type": "user_message",
                "event_id": event_id,
                "message": message,
                "rich_content": rich_content,
                "origin": "web",
                "ensure_awake": True,
            }
        )
        if not await page.evaluate(WS_SEND_JS, {"messages": messages}):
            raise AdapterError(JobState.SITE_CHANGED, "Devin WebSocket closed before submission")

    async def _drain_frames(self, page: Page, state: _PageState) -> list[str]:
        result = await page.evaluate(
            """(cursor) => {
              const s=window.__freeapiDevin||{};
              const frames=s.frames||[];
              return {frames: frames.slice(cursor), cursor: frames.length};
            }""",
            state.frame_cursor,
        )
        state.frame_cursor = int(result.get("cursor") or 0)
        return [x for x in result.get("frames", []) if isinstance(x, str)]

    async def _poll_latest_message(
        self, page: Page, state: _PageState, accumulator: DevinEventAccumulator
    ) -> tuple[str, bool, bool]:
        """Return an unseen answer suffix and whether the turn is terminal.

        Devin's UI sometimes receives live events through a transport outside
        the page-level WebSocket constructor. The session detail endpoint is a
        reliable, same-origin fallback and exposes the latest message plus its
        status without requiring any additional credentials.
        """
        result = await self._api(
            page, f"/api/sessions/devin-{state.session_id}", "GET"
        )
        data = result.get("data") if isinstance(result, dict) else None
        if not isinstance(data, dict):
            return "", False, False
        event_id = str(data.get("latest_message_event_id") or "")
        contents = data.get("latest_message_contents")
        full = ""
        if (
            event_id
            and event_id != state.baseline_message_event_id
            and isinstance(contents, dict)
            and contents.get("type") == "devin_message"
            and isinstance(contents.get("message"), str)
        ):
            full = contents["message"]
        delta = ""
        if full:
            if full.startswith(accumulator.answer):
                delta = full[len(accumulator.answer) :]
            elif not accumulator.answer:
                delta = full
            if delta:
                accumulator.answer += delta
        latest_status = data.get("latest_status_contents")
        status_event_id = str(data.get("latest_status_event_id") or "")
        status_enum = (
            str(latest_status.get("enum") or "")
            if isinstance(latest_status, dict)
            else ""
        )
        terminal = status_enum in {"blocked", "finished"}
        active = bool(
            status_event_id
            and status_event_id != state.baseline_status_event_id
            and status_enum
        )
        return delta, terminal, active

    async def observe_response(
        self,
        page: Page,
        on_delta: DeltaCallback,
        cancel_event: asyncio.Event,
        start_timeout_s: float,
        total_timeout_s: float,
        stable_window_s: float,
        poll_interval_s: float,
    ) -> AdapterOutcome:
        state = self._state(page)
        accumulator = DevinEventAccumulator()
        started = time.monotonic()
        first_delta_at: float | None = None
        last_detail_poll = 0.0
        last_capacity_check = 0.0
        capacity_wait_seen = False
        polled_terminal = False
        while True:
            if cancel_event.is_set():
                await self.cancel_generation(page)
                raise AdapterError(JobState.CANCELLED, "Devin generation cancelled")
            now = time.monotonic()
            if now - started > total_timeout_s:
                await self.cancel_generation(page)
                if capacity_wait_seen:
                    raise AdapterError(
                        JobState.RATE_LIMITED,
                        "Devin remained queued for server capacity until timeout",
                    )
                raise AdapterError(JobState.TIMEOUT, "Devin response exceeded total timeout")
            for raw in await self._drain_frames(page, state):
                for channel, delta in accumulator.consume(raw):
                    if first_delta_at is None:
                        first_delta_at = time.monotonic()
                    await on_delta(delta, channel)
            now = time.monotonic()
            if now - last_detail_poll >= 1.0:
                polled_delta, polled_terminal, polled_active = (
                    await self._poll_latest_message(page, state, accumulator)
                )
                last_detail_poll = now
                if polled_active:
                    accumulator.saw_activity = True
                if polled_delta:
                    if first_delta_at is None:
                        first_delta_at = time.monotonic()
                    await on_delta(polled_delta, CHANNEL_ANSWER)
            if now - last_capacity_check >= 1.0:
                last_capacity_check = now
                try:
                    waiting_for_capacity = bool(await page.evaluate(CAPACITY_WAIT_JS))
                except Exception:
                    waiting_for_capacity = False
                if waiting_for_capacity:
                    capacity_wait_seen = True
                    accumulator.saw_activity = True
            if accumulator.blocked or polled_terminal:
                if accumulator.human_action and not accumulator.answer:
                    raise AdapterError(JobState.HUMAN_ACTION_REQUIRED, accumulator.human_action)
                if accumulator.answer:
                    return AdapterOutcome(
                        text=accumulator.answer,
                        reasoning=accumulator.reasoning,
                        completion_signal=(
                            "devin_status_blocked"
                            if accumulator.blocked
                            else "devin_session_detail_terminal"
                        ),
                    )
            if (
                first_delta_at is None
                and not accumulator.saw_activity
                and now - started > start_timeout_s
            ):
                raise AdapterError(JobState.TIMEOUT, "Devin response stream did not start")
            await asyncio.sleep(poll_interval_s)

    async def cancel_generation(self, page: Page) -> bool:
        state = self._state(page)
        messages: list[dict[str, Any]] = [{"type": "pause"}]
        if state.user_id:
            messages[0]["user_id"] = state.user_id
        try:
            return bool(await page.evaluate(WS_SEND_JS, {"messages": messages}))
        except Exception:
            return False

    async def cleanup_conversation(self, page: Page) -> None:
        state = self._state(page)
        if not state.created_by_adapter or not state.session_id:
            self._states.pop(id(page), None)
            return
        try:
            await self._api(
                page,
                "/api/sessions/bulk-archive",
                "POST",
                {"archive": True, "session_ids": ["devin-" + state.session_id]},
            )
        except AdapterError:
            pass
        finally:
            self._states.pop(id(page), None)
