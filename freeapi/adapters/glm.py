"""Adapter for chatglm.cn (Zhipu GLM), built like the DeepSeek adapter.

The reply is delivered as an SSE stream from
``POST /chatglm/backend-api/assistant/stream``. Each ``data:`` line is a full
snapshot of the currently-updating message *part* (not a cumulative list of
all parts): a ``think`` part streams the reasoning trace, then one or more
``text`` parts stream the visible answer, with ``tool_calls`` / ``tool_result``
parts appearing in between when web search runs. Each part's ``content`` text
is cumulative (the whole text so far), and the top-level ``status`` becoming
``finish`` ends the reply.

Per-request switches (深度思考 / 联网搜索) live in the request body under
``meta_data`` (``chat_mode`` and ``is_networking``), so — as with DeepSeek —
we merge them into the outgoing body from the page hook rather than clicking
the UI toggles.
"""

from __future__ import annotations

import asyncio
import json
import tempfile
import time
from pathlib import Path
from typing import Any

from playwright.async_api import Page

from ..state import JobState
from .bailian import materialize_image
from .base import (
    CHANNEL_ANSWER,
    CHANNEL_REASONING,
    AdapterError,
    AdapterOutcome,
    DeltaCallback,
    ProviderAdapter,
)

CHAT_URL = "https://chatglm.cn/main?lang=zh"

DEFAULT_MODEL = "glm-5.2"
KNOWN_MODELS = [DEFAULT_MODEL]
MODEL_ALIASES = {
    "glm": DEFAULT_MODEL,
    "": DEFAULT_MODEL,
    "chatglm": DEFAULT_MODEL,
    "glm-4.6": DEFAULT_MODEL,
}

# meta_data.chat_mode values observed on the page: "" = 快速 (no thinking),
# "deep_thinking" = 深度思考·深度 (full reasoning). "thinking" (深度思考·标准)
# also works but we expose only the fast/deep split via enable_thinking.
CHAT_MODE_FAST = ""
CHAT_MODE_DEEP = "deep_thinking"

INPUT_SELECTORS = [
    'textarea[placeholder*="聊"]',
    'div[contenteditable="true"]',
    "textarea",
]

FILE_INPUT_SELECTOR = 'input[type="file"]'

STOP_SELECTORS = [
    '[class*="stop" i]',
    'button:has-text("停止")',
]

# The sidebar's 新对话 button; on some views the chat input only appears
# after starting a new conversation.
NEW_CHAT_SELECTORS = [
    "div.new-session",
    'div.text:text-is("新对话")',
]

# Shown on the login wall when there is no signed-in account. GLM's web chat
# requires login (WeChat QR by default), so these mean the user must sign in.
LOGIN_KEYWORDS = ["扫码登录", "微信扫码", "登录后", "手机号登录", "验证码登录"]
# In-page API used by the sidebar's own delete action. The site normally
# adds signed headers (X-Sign / X-Nonce / ...) via its own request layer, so
# this bare Bearer-token call is best-effort: a truthy return means the
# server acknowledged the delete, anything else means it was rejected.
_DELETE_CONVERSATION_JS = """
async (payload) => {
  let token = '';
  try {
    const m = document.cookie.match(/(?:^|;\\s*)chatglm_token=([^;]+)/);
    if (m) token = decodeURIComponent(m[1]);
  } catch (e) {}
  if (!token) {
    try {
      for (let i = 0; i < localStorage.length; i++) {
        const key = localStorage.key(i) || '';
        if (!/token/i.test(key)) continue;
        const value = (localStorage.getItem(key) || '').replace(/^"|"$/g, '');
        if (value.split('.').length === 3) { token = value; break; }
      }
    } catch (e) {}
  }
  const headers = { 'Content-Type': 'application/json' };
  if (token) headers['Authorization'] = 'Bearer ' + token;
  try {
    const res = await fetch('/chatglm/mainchat-api/conversation/bulk_delete', {
      method: 'POST',
      headers,
      body: JSON.stringify(payload),
      credentials: 'include',
    });
    if (!res.ok) return false;
    const data = await res.json();
    return !!data && data.status === 0;
  } catch (e) {
    return false;
  }
}
"""

# Matched against page text *outside the sidebar* — conversation titles there
# (e.g. 《免费用户网页速率限制》) must not trigger a false rate-limit error.
RATE_LIMIT_KEYWORDS = ["请求过于频繁", "操作太频繁"]

# The chat request goes to /chatglm/backend-api/assistant/stream as SSE. This
# hook tees every such stream's raw text into window.__freeapiSSE (the page
# keeps consuming its own copy), and — while window.__freeapiParams is set —
# deep-merges those keys into the request body's meta_data before it leaves
# the page, so per-request switches (chat_mode / is_networking) take effect
# natively. Both fetch and XHR transports are covered.
GLM_HOOK_JS = r"""
() => {
  if (window.__freeapiGLMHook) return;
  window.__freeapiGLMHook = true;
  window.__freeapiSSE = { streams: [] };
  const MATCH = '/assistant/stream';
  const CAP = 2000000;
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
      o.meta_data = Object.assign({}, o.meta_data || {}, params);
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
      if (init && typeof init.body === 'string')
        init = Object.assign({}, init, { body: mutate(init.body) });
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


def parse_sse_message(raw: str) -> tuple[str, str, bool]:
    """Extract ``(reasoning, answer, finished)`` from a raw GLM SSE stream.

    Each ``data:`` line is a full snapshot of one message part. ``think``
    parts (``content[].type == "think"``) form the reasoning trace and
    ``text`` parts the visible answer; each part's text is cumulative, so we
    key the latest value per ``logic_id`` and concatenate in first-seen order.
    The reply is finished once a snapshot's top-level ``status`` is
    ``"finish"``.
    """
    think: dict[str, str] = {}
    text: dict[str, str] = {}
    think_order: list[str] = []
    text_order: list[str] = []
    finished = False
    for line in raw.splitlines():
        line = line.strip()
        if not line.startswith("data:"):
            continue
        payload = line[len("data:"):].strip()
        if not payload:
            continue
        try:
            obj = json.loads(payload)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        if obj.get("status") == "finish":
            finished = True
        parts = obj.get("parts")
        if not isinstance(parts, list):
            continue
        for part in parts:
            if not isinstance(part, dict):
                continue
            key = str(part.get("logic_id") or part.get("id") or "")
            content = part.get("content")
            if not isinstance(content, list):
                continue
            for item in content:
                if not isinstance(item, dict):
                    continue
                kind = item.get("type")
                if kind == "think":
                    if key not in think:
                        think_order.append(key)
                    think[key] = str(item.get("think", ""))
                elif kind == "text":
                    if key not in text:
                        text_order.append(key)
                    text[key] = str(item.get("text", ""))
    reasoning = "".join(think[k] for k in think_order)
    answer = "".join(text[k] for k in text_order)
    return reasoning, answer, finished


def extract_conversation_ids(raw: str) -> tuple[str, str]:
    """Return ``(conversation_id, assistant_id)`` from a raw GLM SSE stream
    (both appear on every ``data:`` snapshot), or empty strings."""
    for line in raw.splitlines():
        line = line.strip()
        if not line.startswith("data:"):
            continue
        payload = line[len("data:"):].strip()
        if not payload:
            continue
        try:
            obj = json.loads(payload)
        except ValueError:
            continue
        if isinstance(obj, dict) and obj.get("conversation_id"):
            return str(obj.get("conversation_id")), str(obj.get("assistant_id") or "")
    return "", ""


class GLMAdapter(ProviderAdapter):
    adapter_id = "glm"
    target_url = CHAT_URL
    url_fragment = "chatglm.cn"
    known_models = KNOWN_MODELS

    def __init__(self) -> None:
        self._sse_baseline: int = 0

    @classmethod
    def build_options(cls, model: str, params: dict[str, Any]) -> dict[str, Any]:
        requested = (model or "").strip()
        resolved = MODEL_ALIASES.get(requested, requested)
        if resolved not in KNOWN_MODELS:
            raise ValueError("unknown model for the glm adapter")
        thinking = params.get("enable_thinking")
        model_param: dict[str, Any] = {
            "chat_mode": CHAT_MODE_DEEP if thinking else CHAT_MODE_FAST,
        }
        search = params.get("enable_search")
        if search is not None:
            model_param["is_networking"] = bool(search)
        return {"model_param": model_param}

    async def detect_page(self, page: Page) -> bool:
        return "chatglm.cn" in page.url

    async def inspect_readiness(self, page: Page) -> str:
        if not await self.detect_page(page):
            return "site_changed"
        # The home view has no chat input until 新对话 is clicked, so the
        # button itself also counts as ready.
        if await self._find_input(page) is not None:
            return "ready"
        if await self._find_new_chat(page) is not None:
            return "ready"
        body_text = await self._body_text(page)
        if any(k in body_text for k in LOGIN_KEYWORDS):
            return "login_required"
        return "site_changed"

    async def wait_for_input(self, page: Page, timeout_s: float) -> Any:
        deadline = time.monotonic() + timeout_s
        clicked_new_chat = False
        while time.monotonic() < deadline:
            locator = await self._find_input(page)
            if locator is not None:
                return locator
            if not clicked_new_chat:
                clicked_new_chat = await self._click_new_chat(page)
            await asyncio.sleep(0.3)
        raise AdapterError(JobState.SITE_CHANGED, "chat input did not appear")

    async def _find_new_chat(self, page: Page) -> Any:
        for selector in NEW_CHAT_SELECTORS:
            try:
                locator = page.locator(selector).first
                if await locator.count() > 0 and await locator.is_visible():
                    return locator
            except Exception:
                continue
        return None

    async def _click_new_chat(self, page: Page) -> bool:
        locator = await self._find_new_chat(page)
        if locator is None:
            return False
        try:
            await locator.click()
        except Exception:
            return False
        await asyncio.sleep(0.5)
        return True

    async def send_message(
        self,
        page: Page,
        text: str,
        model_param: dict[str, Any] | None = None,
        images: list[str] | None = None,
        mode: str | None = None,
    ) -> None:
        # The home view shows no chat input (and may show a lookalike search
        # box) until 新对话 is clicked, so always start a fresh conversation
        # before locating the input.
        await self._click_new_chat(page)
        textarea = await self.wait_for_input(page, timeout_s=30.0)
        await page.evaluate(GLM_HOOK_JS)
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

    async def cleanup_conversation(self, page: Page) -> None:
        """Best-effort deletion of the throwaway conversation a stateless
        (fresh-tab) request created, so the sidebar does not fill up. The ids
        are taken from the observed SSE stream and the delete goes through
        the sidebar's own bulk_delete API from inside the page."""
        stream = await self._read_sse(page)
        if not stream:
            return
        conversation_id, assistant_id = extract_conversation_ids(
            str(stream.get("raw", ""))
        )
        if not conversation_id:
            return
        payload: dict[str, Any] = {"conversation_ids": [conversation_id]}
        if assistant_id:
            payload["assistant_id"] = assistant_id
        try:
            await page.evaluate(_DELETE_CONVERSATION_JS, payload)
        except Exception:  # noqa: BLE001
            pass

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
        """Page text excluding the sidebar, whose conversation titles could
        otherwise trip keyword checks."""
        try:
            return await page.evaluate(
                """() => {
                  const text = document.body ? document.body.innerText || '' : '';
                  const aside = document.querySelector('aside');
                  const asideText = aside ? aside.innerText || '' : '';
                  return asideText ? text.replace(asideText, '') : text;
                }"""
            )
        except Exception:
            return ""
