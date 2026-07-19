from __future__ import annotations

import asyncio
import json
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from playwright.async_api import Page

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

CHAT_URL = "https://chat.deepseek.com/"

DEFAULT_MODEL = "deepseek-v4-flash"
PRO_MODEL = "deepseek-v4-pro"
KNOWN_MODELS = [DEFAULT_MODEL, PRO_MODEL]
MODEL_ALIASES = {
    "deepseek": DEFAULT_MODEL,
    "": DEFAULT_MODEL,
    "deepseek-chat": DEFAULT_MODEL,
    "deepseek-reasoner": DEFAULT_MODEL,
}

# New-conversation mode tabs; 快速模式 serves deepseek-v4-flash and 专家模式
# deepseek-v4-pro (both support deep thinking).
MODE_LABELS = {DEFAULT_MODEL: "快速模式", PRO_MODEL: "专家模式"}

# The chat/completion request body carries the selected mode as model_type
# ("default" = 快速模式, "expert" = 专家模式), so we inject it directly rather
# than relying only on clicking the radio tab.
MODEL_TYPES = {DEFAULT_MODEL: "default", PRO_MODEL: "expert"}

INPUT_SELECTORS = ["textarea#chat-input", "textarea"]

FILE_INPUT_SELECTOR = 'input[type="file"]'

STOP_SELECTORS = [
    '[class*="stop" i]',
    'button:has-text("停止")',
]

# The "..." trigger that appears when hovering a sidebar conversation item.
SIDEBAR_MENU_TRIGGER_SELECTORS = [
    '[class*="ellipsis" i]',
    '[class*="more" i]',
    '[class*="icon"]',
]

# In-page API used by the sidebar's own delete action.
_DELETE_SESSION_JS = """
async (sessionId) => {
  let token = '';
  try {
    const raw = localStorage.getItem('userToken');
    if (raw) token = (JSON.parse(raw) || {}).value || '';
  } catch (e) {}
  const headers = { 'Content-Type': 'application/json' };
  if (token) headers['Authorization'] = 'Bearer ' + token;
  try {
    const res = await fetch('/api/v0/chat_session/delete', {
      method: 'POST',
      headers,
      body: JSON.stringify({ chat_session_id: sessionId }),
      credentials: 'include',
    });
    return res.status;
  } catch (e) {
    return 0;
  }
}
"""

# Shown on the login wall when there is no signed-in account. DeepSeek's web
# chat requires login, so these mean the user must sign in manually once.
LOGIN_KEYWORDS = ["密码登录", "验证码登录", "微信扫码", "登录后免费使用"]
RATE_LIMIT_KEYWORDS = ["请求过于频繁", "操作太频繁"]

# The reply is delivered as an SSE stream from POST /api/v0/chat/completion.
# This hook tees every such stream's raw text into window.__freeapiSSE (the
# page keeps consuming its own copy), and — while window.__freeapiParams is
# set — merges those keys (thinking_enabled / search_enabled) into the
# request's JSON body before it leaves the page, so per-request switches take
# effect natively. Both fetch and XHR transports are covered.
DS_HOOK_JS = r"""
() => {
  if (window.__freeapiDSHook) return;
  window.__freeapiDSHook = true;
  window.__freeapiSSE = { streams: [] };
  const MATCH = '/chat/completion';
  const CAP = 400000;
  const record = () => {
    const rec = { raw: '', done: false, startedAt: Date.now() };
    window.__freeapiSSE.streams.push(rec);
    return rec;
  };
  const mutate = (body) => {
    const params = window.__freeapiParams;
    if (!params || typeof body !== 'string') return body;
    try {
      const o = JSON.parse(body);
      Object.assign(o, params);
      return JSON.stringify(o);
    } catch (e) {
      return body;
    }
  };
  const origFetch = window.fetch;
  if (origFetch) {
    window.fetch = async function (input, init) {
      const url =
        typeof input === 'string' ? input : (input && input.url) || '';
      if (url.indexOf(MATCH) === -1) return origFetch.apply(this, arguments);
      if (init && init.body) init = Object.assign({}, init, { body: mutate(init.body) });
      const res = await origFetch.call(this, input, init);
      const rec = record();
      try {
        const pair = res.body.tee();
        const dec = new TextDecoder();
        (async () => {
          const reader = pair[1].getReader();
          try {
            while (true) {
              const r = await reader.read();
              if (r.done) break;
              rec.raw += dec.decode(r.value, { stream: true });
              if (rec.raw.length > CAP) rec.raw = rec.raw.slice(rec.raw.length - CAP);
            }
          } catch (e) {}
          rec.done = true;
        })();
        return new Response(pair[0], {
          status: res.status,
          statusText: res.statusText,
          headers: res.headers,
        });
      } catch (e) {
        rec.done = true;
        return res;
      }
    };
  }
  const XHR = window.XMLHttpRequest;
  if (XHR) {
    const openOrig = XHR.prototype.open;
    const sendOrig = XHR.prototype.send;
    XHR.prototype.open = function (method, url) {
      this.__freeapiUrl = url;
      return openOrig.apply(this, arguments);
    };
    XHR.prototype.send = function (body) {
      const url = this.__freeapiUrl || '';
      if (url.indexOf(MATCH) === -1) return sendOrig.apply(this, arguments);
      const rec = record();
      const grab = () => {
        try {
          const t = this.responseText || '';
          rec.raw = t.length > CAP ? t.slice(t.length - CAP) : t;
        } catch (e) {}
      };
      this.addEventListener('progress', grab);
      const finish = () => {
        grab();
        rec.done = true;
      };
      this.addEventListener('load', finish);
      this.addEventListener('error', finish);
      this.addEventListener('abort', finish);
      return sendOrig.call(this, mutate(body));
    };
  }
}
"""

_SSE_READ_JS = """
(baseline) => {
  const s = (window.__freeapiSSE && window.__freeapiSSE.streams) || [];
  if (s.length <= baseline) return null;
  const rec = s[baseline];
  return { raw: rec.raw, done: rec.done };
}
"""

_SSE_COUNT_JS = """
() => ((window.__freeapiSSE && window.__freeapiSSE.streams) || []).length
"""


@dataclass(frozen=True)
class _DirectCredentials:
    authorization: str
    cookie_header: str
    user_agent: str


def _find_chat_session_id(value: Any) -> str:
    if isinstance(value, dict):
        for key in ("chat_session_id", "session_id", "id"):
            candidate = value.get(key)
            if isinstance(candidate, str) and candidate:
                return candidate
        for child in value.values():
            found = _find_chat_session_id(child)
            if found:
                return found
    elif isinstance(value, list):
        for child in value:
            found = _find_chat_session_id(child)
            if found:
                return found
    return ""


def parse_sse_message(raw: str) -> tuple[str, str, bool]:
    """Extract ``(reasoning, answer, finished)`` from a raw DeepSeek SSE stream.

    The stream is a JSON-patch dialect: the first ``data:`` line carries a
    full ``response`` snapshot with a ``fragments`` list; subsequent lines
    append text to the last fragment's ``content``
    (``{"p":"response/fragments/-1/content","v":...}`` and the bare
    ``{"v":"..."}`` shorthand that continues the previous path), or append
    new fragments (``{"p":"response/fragments","o":"APPEND","v":[...]}``).
    ``THINK`` fragments form the reasoning trace, ``RESPONSE`` fragments the
    visible answer; ``response/status`` becoming ``FINISHED`` ends the reply.
    """
    fragments: list[dict[str, Any]] = []
    finished = False
    for line in raw.splitlines():
        line = line.strip()
        if not line.startswith("data:"):
            continue
        payload = line[len("data:"):].strip()
        if not payload:
            continue
        try:
            patch = json.loads(payload)
        except ValueError:
            continue
        if not isinstance(patch, dict):
            continue
        path = patch.get("p")
        value = patch.get("v")
        if path is None:
            if isinstance(value, dict) and isinstance(value.get("response"), dict):
                snapshot = value["response"].get("fragments")
                fragments = [
                    dict(f) for f in snapshot if isinstance(f, dict)
                ] if isinstance(snapshot, list) else []
            elif isinstance(value, str) and fragments:
                fragments[-1]["content"] = (
                    str(fragments[-1].get("content", "")) + value
                )
        elif path == "response/fragments":
            new = value if isinstance(value, list) else [value]
            fragments.extend(dict(f) for f in new if isinstance(f, dict))
        elif path == "response/fragments/-1/content" and fragments:
            if patch.get("o") == "SET":
                fragments[-1]["content"] = str(value)
            else:
                fragments[-1]["content"] = (
                    str(fragments[-1].get("content", "")) + str(value)
                )
        elif path == "response/status" and value == "FINISHED":
            finished = True
    reasoning = "".join(
        str(f.get("content", "")) for f in fragments if f.get("type") == "THINK"
    )
    answer = "".join(
        str(f.get("content", ""))
        for f in fragments
        if f.get("type") == "RESPONSE"
    )
    return reasoning, answer, finished


class DeepSeekAdapter(ProviderAdapter):
    adapter_id = "deepseek"
    target_url = CHAT_URL
    url_fragment = "chat.deepseek.com"
    known_models = KNOWN_MODELS
    supports_direct = True

    def __init__(self) -> None:
        self._sse_baseline: int = 0
        self._direct_credentials: _DirectCredentials | None = None
        self._direct_protocol_blocked = False

    async def capture_direct_credentials(self, page: Page) -> None:
        captured = await page.evaluate(
            """() => {
              let token = '';
              try {
                const raw = localStorage.getItem('userToken');
                token = raw ? String((JSON.parse(raw) || {}).value || '') : '';
              } catch (e) {}
              return {token, userAgent: navigator.userAgent || ''};
            }"""
        )
        token = str((captured or {}).get("token") or "")
        if not token:
            return
        cookies = await page.context.cookies(CHAT_URL)
        cookie_header = "; ".join(
            f"{item['name']}={item['value']}"
            for item in cookies
            if item.get("name") and item.get("value") is not None
        )
        self._direct_credentials = _DirectCredentials(
            authorization="Bearer " + token,
            cookie_header=cookie_header,
            user_agent=str((captured or {}).get("userAgent") or ""),
        )
        self._direct_protocol_blocked = False

    def invalidate_direct_credentials(self) -> None:
        self._direct_credentials = None
        self._direct_protocol_blocked = False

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
        del poll_interval_s
        credentials = self._direct_credentials
        if credentials is None or images or self._direct_protocol_blocked:
            raise DirectUnavailable
        headers = {
            "Authorization": credentials.authorization,
            "Content-Type": "application/json",
            "Origin": CHAT_URL.rstrip("/"),
            "Referer": CHAT_URL,
        }
        if credentials.cookie_header:
            headers["Cookie"] = credentials.cookie_header
        if credentials.user_agent:
            headers["User-Agent"] = credentials.user_agent

        timeout = httpx.Timeout(30.0, read=total_timeout_s)
        async with httpx.AsyncClient(
            base_url=CHAT_URL, headers=headers, timeout=timeout, follow_redirects=True
        ) as client:
            try:
                created = await client.post(
                    "/api/v0/chat_session/create", json={"character_id": None}
                )
            except httpx.HTTPError as error:
                raise AdapterError(JobState.FAILED, f"DeepSeek direct create failed: {type(error).__name__}") from error
            if created.status_code == 401:
                raise DirectAuthExpired
            if created.status_code in {400, 403}:
                self._direct_protocol_blocked = True
                raise DirectProtocolRequired
            if created.status_code in {402, 429}:
                raise AdapterError(JobState.RATE_LIMITED, "DeepSeek rate limit or quota reached")
            if not created.is_success:
                raise AdapterError(JobState.FAILED, f"DeepSeek direct create returned HTTP {created.status_code}")
            try:
                session_id = _find_chat_session_id(created.json())
            except ValueError:
                session_id = ""
            if not session_id:
                self._direct_protocol_blocked = True
                raise DirectProtocolRequired

            params = model_param or {}
            payload = {
                "chat_session_id": session_id,
                "parent_message_id": None,
                "prompt": text,
                "ref_file_ids": [],
                "thinking_enabled": bool(params.get("thinking_enabled")),
                "search_enabled": bool(params.get("search_enabled")),
            }
            raw = ""
            sent_answer = ""
            sent_reason = ""
            started_at = time.monotonic()
            try:
                async with client.stream(
                    "POST", "/api/v0/chat/completion", json=payload
                ) as response:
                    if response.status_code == 401:
                        raise DirectAuthExpired
                    if response.status_code in {400, 403}:
                        self._direct_protocol_blocked = True
                        raise DirectProtocolRequired
                    if response.status_code in {402, 429}:
                        raise AdapterError(JobState.RATE_LIMITED, "DeepSeek rate limit or quota reached")
                    if not response.is_success:
                        raise AdapterError(JobState.FAILED, f"DeepSeek direct completion returned HTTP {response.status_code}")
                    await on_submitted()
                    lines = response.aiter_lines().__aiter__()
                    saw_data = False
                    while True:
                        if cancel_event.is_set():
                            raise AdapterError(JobState.CANCELLED, "DeepSeek direct generation cancelled")
                        elapsed = time.monotonic() - started_at
                        remaining = total_timeout_s - elapsed
                        if remaining <= 0:
                            raise AdapterError(JobState.TIMEOUT, "DeepSeek direct response exceeded total timeout")
                        wait_s = remaining
                        if not saw_data:
                            wait_s = min(wait_s, max(0.1, start_timeout_s - elapsed))
                            if wait_s <= 0:
                                raise AdapterError(JobState.TIMEOUT, "DeepSeek direct response did not start")
                        try:
                            line = await asyncio.wait_for(anext(lines), timeout=wait_s)
                        except StopAsyncIteration:
                            break
                        except asyncio.TimeoutError as error:
                            diagnostic = (
                                "DeepSeek direct response did not start"
                                if not saw_data
                                else "DeepSeek direct response exceeded total timeout"
                            )
                            raise AdapterError(JobState.TIMEOUT, diagnostic) from error
                        raw += line + "\n"
                        if line.startswith("data:"):
                            saw_data = True
                        reason, answer, finished = parse_sse_message(raw)
                        if reason != sent_reason:
                            delta = reason[len(sent_reason):] if reason.startswith(sent_reason) else reason
                            if delta:
                                await on_delta(delta, CHANNEL_REASONING)
                            sent_reason = reason
                        if answer != sent_answer:
                            delta = answer[len(sent_answer):] if answer.startswith(sent_answer) else answer
                            if delta:
                                await on_delta(delta, CHANNEL_ANSWER)
                            sent_answer = answer
                        if finished:
                            break
            finally:
                try:
                    await client.post(
                        "/api/v0/chat_session/delete",
                        json={"chat_session_id": session_id},
                    )
                except httpx.HTTPError:
                    pass
            return AdapterOutcome(
                text=sent_answer,
                reasoning=sent_reason,
                completion_signal="direct_sse_closed",
            )

    @classmethod
    def build_options(cls, model: str, params: dict[str, Any]) -> dict[str, Any]:
        requested = (model or "").strip()
        model = MODEL_ALIASES.get(requested, requested)
        if model not in KNOWN_MODELS:
            raise ValueError("unknown model for the deepseek adapter")
        thinking = params.get("enable_thinking")
        if thinking is None:
            thinking = requested == "deepseek-reasoner"
        model_param: dict[str, Any] = {
            "model_type": MODEL_TYPES[model],
            "thinking_enabled": bool(thinking),
        }
        search = params.get("enable_search")
        if search is None and model == DEFAULT_MODEL:
            # 快速模式 is used with smart search switched off by default.
            search = False
        if search is not None:
            model_param["search_enabled"] = bool(search)
        return {"model_param": model_param, "mode": MODE_LABELS[model]}

    async def detect_page(self, page: Page) -> bool:
        return "chat.deepseek.com" in page.url

    async def inspect_readiness(self, page: Page) -> str:
        if not await self.detect_page(page):
            return "site_changed"
        if await self._find_input(page) is not None:
            return "ready"
        body_text = await self._body_text(page)
        if any(k in body_text for k in LOGIN_KEYWORDS):
            return "login_required"
        return "site_changed"

    async def wait_for_input(self, page: Page, timeout_s: float) -> Any:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            locator = await self._find_input(page)
            if locator is not None:
                return locator
            await asyncio.sleep(0.3)
        raise AdapterError(JobState.SITE_CHANGED, "chat input did not appear")

    async def send_message(
        self,
        page: Page,
        text: str,
        model_param: dict[str, Any] | None = None,
        images: list[str] | None = None,
        mode: str | None = None,
    ) -> None:
        textarea = await self.wait_for_input(page, timeout_s=30.0)
        if mode:
            await self._select_mode(page, mode)
        await page.evaluate(DS_HOOK_JS)
        self._sse_baseline = await page.evaluate(_SSE_COUNT_JS)
        await page.evaluate(
            "(p) => { window.__freeapiParams = p; }", model_param or None
        )

        await textarea.click()
        await textarea.fill(text)

        if images:
            await self._upload_images(page, images)

        await textarea.press("Enter")
        if await self._wait_input_cleared(textarea, timeout_s=4.0):
            return
        raise AdapterError(
            JobState.SITE_CHANGED, "message was not submitted (input not cleared)"
        )

    async def _select_mode(self, page: Page, mode: str) -> None:
        """Select the mode radio (快速模式 / 专家模式) shown on a new
        conversation: div[role="radio"] with an aria-checked state. Silently
        a no-op mid-conversation, where the switcher is gone."""
        try:
            radio = page.locator(f'div[role="radio"]:has-text("{mode}")').first
            if await radio.count() == 0:
                radio = page.get_by_text(mode, exact=True).first
                if await radio.count() == 0:
                    return
            if not await radio.is_visible():
                return
            if (await radio.get_attribute("aria-checked")) == "true":
                return
            await radio.click()
            await asyncio.sleep(0.3)
        except Exception:  # noqa: BLE001
            pass

    async def cleanup_conversation(self, page: Page) -> None:
        """Best-effort deletion of the throwaway conversation a stateless
        (fresh-tab) request created, so the sidebar does not fill up.
        Tries the sidebar's own delete API first, then falls back to the UI
        flow (hover the item, open its "..." menu, click 删除)."""
        session_id = page.url.split("?")[0].rstrip("/").rsplit("/", 1)[-1]
        if (
            "chat.deepseek.com" not in page.url
            or not session_id
            or "deepseek.com" in session_id
        ):
            return
        try:
            status = await page.evaluate(_DELETE_SESSION_JS, session_id)
            if status == 200:
                return
        except Exception:  # noqa: BLE001
            pass
        await self._delete_via_sidebar(page, session_id)

    async def _delete_via_sidebar(self, page: Page, session_id: str) -> None:
        try:
            item = page.locator(f'[href*="{session_id}"]').first
            if await item.count() == 0:
                return
            await item.hover()
            await asyncio.sleep(0.3)
            for selector in SIDEBAR_MENU_TRIGGER_SELECTORS:
                trigger = item.locator(selector).last
                if await trigger.count() > 0 and await trigger.is_visible():
                    await trigger.click()
                    break
            else:
                return
            await asyncio.sleep(0.3)
            delete = page.get_by_text("删除", exact=True).first
            if await delete.count() == 0 or not await delete.is_visible():
                return
            await delete.click()
            await asyncio.sleep(0.3)
            confirm = page.get_by_text("删除", exact=True).last
            if await confirm.count() > 0 and await confirm.is_visible():
                await confirm.click()
        except Exception:  # noqa: BLE001
            pass

    async def _upload_images(self, page: Page, images: list[str]) -> None:
        directory = Path(tempfile.mkdtemp(prefix="freeapi-img-"))
        try:
            paths = await asyncio.to_thread(
                lambda: [materialize_image(source, directory) for source in images]
            )
        except (ValueError, OSError) as error:
            raise AdapterError(JobState.FAILED, f"image fetch failed: {error}")
        file_input = page.locator(FILE_INPUT_SELECTOR)
        try:
            count = await file_input.count()
        except Exception:
            count = 0
        if count == 0:
            raise AdapterError(
                JobState.SITE_CHANGED, "no file input on page for image upload"
            )
        await file_input.first.set_input_files([str(p) for p in paths])
        await asyncio.sleep(2.0)

    async def _wait_input_cleared(self, textarea: Any, timeout_s: float) -> bool:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            try:
                if not (await textarea.input_value()).strip():
                    return True
            except Exception:
                return False
            await asyncio.sleep(0.2)
        return False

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
        deadline = time.monotonic() + total_timeout_s
        start_deadline = time.monotonic() + start_timeout_s

        stream: dict[str, Any] | None = None
        while stream is None:
            if cancel_event.is_set():
                raise AdapterError(JobState.CANCELLED, "cancelled before reply started")
            if time.monotonic() > start_deadline:
                raise AdapterError(JobState.TIMEOUT, "reply stream did not start")
            stream = await self._read_sse(page)
            if stream is None:
                await asyncio.sleep(poll_interval_s)

        sent_answer = ""
        sent_reason = ""

        async def emit(current: dict[str, Any]) -> tuple[str, str, bool]:
            nonlocal sent_answer, sent_reason
            reason, answer, finished = parse_sse_message(
                str(current.get("raw", ""))
            )
            if reason != sent_reason:
                delta = (
                    reason[len(sent_reason):]
                    if reason.startswith(sent_reason)
                    else reason
                )
                if delta:
                    await on_delta(delta, CHANNEL_REASONING)
                sent_reason = reason
            if answer != sent_answer:
                delta = (
                    answer[len(sent_answer):]
                    if answer.startswith(sent_answer)
                    else answer
                )
                if delta:
                    await on_delta(delta, CHANNEL_ANSWER)
                sent_answer = answer
            return reason, answer, finished

        while True:
            reason, answer, finished = await emit(stream)

            if finished or stream["done"]:
                await asyncio.sleep(poll_interval_s)
                refreshed = await self._read_sse(page)
                if refreshed is not None:
                    reason, answer, finished = await emit(refreshed)
                return AdapterOutcome(
                    text=answer or sent_answer,
                    completion_signal="sse_closed",
                    reasoning=reason or sent_reason,
                )

            if cancel_event.is_set():
                issued = await self.cancel_generation(page)
                raise AdapterError(
                    JobState.CANCELLED,
                    "cancelled during generation"
                    + (" (stop issued)" if issued else ""),
                )
            if time.monotonic() > deadline:
                raise AdapterError(
                    JobState.TIMEOUT, "response stream did not close in time"
                )

            await asyncio.sleep(poll_interval_s)
            body_text = await self._body_text(page)
            if any(k in body_text for k in RATE_LIMIT_KEYWORDS):
                raise AdapterError(JobState.RATE_LIMITED, "rate limit text detected")
            refreshed = await self._read_sse(page)
            if refreshed is not None:
                stream = refreshed

    async def cancel_generation(self, page: Page) -> bool:
        for selector in STOP_SELECTORS:
            locator = page.locator(selector)
            try:
                if await locator.count() > 0 and await locator.first.is_visible():
                    await locator.first.click()
                    return True
            except Exception:
                continue
        return False

    async def _read_sse(self, page: Page) -> dict[str, Any] | None:
        try:
            return await page.evaluate(_SSE_READ_JS, self._sse_baseline)
        except Exception:
            return None

    async def _find_input(self, page: Page) -> Any:
        for selector in INPUT_SELECTORS:
            locator = page.locator(selector)
            try:
                if await locator.count() > 0 and await locator.first.is_visible():
                    return locator.first
            except Exception:
                continue
        return None

    async def _body_text(self, page: Page) -> str:
        try:
            return await page.evaluate("() => document.body.innerText || ''")
        except Exception:
            return ""
