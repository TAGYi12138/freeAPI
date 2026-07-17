"""Adapter for the MiniMax web chat at ``agent.minimaxi.com``.

MiniMax streams incremental ``agent_message_chunk`` SSE events, while the
final ``agent_message`` event contains the complete answer. The page's own
request code is retained for session creation, uploads, UI state, and signed
request bytes; this adapter only tees the message stream.

Model selection currently follows the web UI (MiniMax-M3 by default).
UI model/deep-thinking controls will be wired in a later change.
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

MINIMAX_URL = "https://agent.minimaxi.com/"
DEFAULT_MODEL = "MiniMax-M3"
KNOWN_MODELS = [
    "MiniMax-M3",
    "MiniMax-M2.7",
    "MiniMax-M2.7-highspeed",
]
MODEL_ALIASES = {
    "": DEFAULT_MODEL,
    "minimax": DEFAULT_MODEL,
    "minimax-m3": DEFAULT_MODEL,
    "minimax-m2.7": "MiniMax-M2.7",
    "minimax-m2.7-highspeed": "MiniMax-M2.7-highspeed",
}

INPUT_SELECTORS = [
    "textarea",
    'div[contenteditable="true"]',
]
FILE_INPUT_SELECTOR = 'input[type="file"]'
AGENT_TEAM_SELECTOR = 'button[data-testid="agent-team-toggle"]'
SEND_BUTTON_SELECTOR = 'div[data-testid="send-button"]'
ACTIVE_CONVERSATION_SELECTOR = '[class*="bg_grouped_tertiary_elevated"]'
DELETE_TRIGGER_SELECTOR = 'button.ant-dropdown-trigger'
DELETE_MENU_SELECTOR = 'li.ant-dropdown-menu-item:has-text("删除")'
DELETE_CONFIRM_SELECTOR = (
    'button[class*="bg_interaction_danger"]:has-text("删除")'
)
STOP_SELECTORS = [
    '[class*="stop" i]',
    'button:has-text("停止")',
    'button:has-text("Stop")',
]
NEW_CHAT_SELECTORS = [
    'button:has-text("新对话")',
    'button:has-text("New chat")',
    '[class*="new-chat" i]',
    '[class*="new-conversation" i]',
]
# Best-effort selectors/keywords; live site tuning may be needed because this
# experimental adapter was reverse-engineered from packet captures.
LOGIN_KEYWORDS = ["登录", "扫码", "验证码", "sign in", "log in"]
MINIMAX_HOOK_JS = r"""
() => {
  if (window.__freeapiMinimaxHook) return;
  window.__freeapiMinimaxHook = true;
  const state = window.__freeapiMinimax = {
    streams: [], auth: '', sessionId: '',
  };
  const CAP = 2000000;
  const messageUrl = (url) => {
    const path = String(url || '').split('?')[0];
    return path.includes('/session/') && path.endsWith('/message');
  };
  const learnHeaders = (source) => {
    try {
      const headers = new Headers(source || {});
      const auth = headers.get('authorization');
      if (auth) state.auth = auth;
    } catch (e) {}
  };
  const learnUrl = (url) => {
    const value = String(url || '');
    if (!value.includes('/archon/')) return;
    const match = value.match(/\/session\/(\d+)\/message(?:[/?#]|$)/);
    if (match) state.sessionId = match[1];
  };
  const record = () => {
    const rec = { raw: '', done: false, startedAt: Date.now() };
    state.streams.push(rec);
    return rec;
  };
  const tee = (res) => {
    const rec = record();
    try {
      const pair = res.body.tee();
      const dec = new TextDecoder();
      (async () => {
        const reader = pair[1].getReader();
        try {
          while (true) {
            const item = await reader.read();
            if (item.done) break;
            rec.raw += dec.decode(item.value, {stream: true});
            if (rec.raw.length > CAP) rec.raw = rec.raw.slice(-CAP);
          }
        } catch (e) {}
        rec.done = true;
      })();
      return new Response(pair[0], {
        status: res.status, statusText: res.statusText, headers: res.headers,
      });
    } catch (e) {
      rec.done = true;
      return res;
    }
  };
  const nativeFetch = window.fetch;
  if (nativeFetch) {
    window.fetch = async function (input, init) {
      const url = typeof input === 'string' ? input : (input && input.url) || '';
      learnUrl(url);
      try {
        if (input && typeof input !== 'string') learnHeaders(input.headers);
        if (init) learnHeaders(init.headers);
      } catch (e) {}
      const response = await nativeFetch.apply(this, arguments);
      return messageUrl(url) ? tee(response) : response;
    };
  }
  const XHR = window.XMLHttpRequest;
  if (XHR) {
    const openOrig = XHR.prototype.open;
    const sendOrig = XHR.prototype.send;
    const headerOrig = XHR.prototype.setRequestHeader;
    XHR.prototype.open = function (method, url) {
      this.__freeapiMinimaxUrl = url;
      learnUrl(url);
      return openOrig.apply(this, arguments);
    };
    XHR.prototype.setRequestHeader = function (name, value) {
      if (String(name || '').toLowerCase() === 'authorization') {
        state.auth = String(value || '');
      }
      return headerOrig.apply(this, arguments);
    };
    XHR.prototype.send = function (body) {
      const url = this.__freeapiMinimaxUrl || '';
      learnUrl(url);
      if (!messageUrl(url)) return sendOrig.call(this, body);
      const rec = record();
      const grab = () => {
        try {
          const text = this.responseText || '';
          rec.raw = text.length > CAP ? text.slice(-CAP) : text;
        } catch (e) {}
      };
      this.addEventListener('progress', grab);
      const finish = () => { grab(); rec.done = true; };
      this.addEventListener('load', finish);
      this.addEventListener('error', finish);
      this.addEventListener('abort', finish);
      return sendOrig.call(this, body);
    };
  }
}
"""

_SSE_READ_JS = """
(baseline) => {
  const s = (window.__freeapiMinimax && window.__freeapiMinimax.streams) || [];
  if (s.length <= baseline) return null;
  const rec = s[baseline];
  return {raw: rec.raw, done: rec.done};
}
"""

_SSE_COUNT_JS = """
() => ((window.__freeapiMinimax && window.__freeapiMinimax.streams) || []).length
"""

_STATE_JS = """
() => {
  const state = window.__freeapiMinimax || {};
  return {sessionId: state.sessionId || '', auth: state.auth || ''};
}
"""

_ABORT_JS = """
async () => {
  const state = window.__freeapiMinimax || {};
  if (!state.sessionId) return false;
  const headers = {};
  if (state.auth) headers.Authorization = state.auth;
  try {
    const response = await fetch(
      '/archon/api/v1/session/' + state.sessionId + '/abort',
      {method: 'POST', headers, credentials: 'include'}
    );
    const data = await response.json();
    return !!data && !!data.success;
  } catch (e) {
    return false;
  }
}
"""

def parse_minimax_sse(raw: str) -> tuple[str, str, bool]:
    """Return cumulative ``(reasoning, answer, finished)`` from MiniMax SSE."""
    reasoning_parts: list[str] = []
    answer_parts: list[str] = []
    complete_reasoning: str | None = None
    complete_answer: str | None = None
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
        except (TypeError, json.JSONDecodeError):
            continue
        if not isinstance(obj, dict):
            continue
        event_type = obj.get("type")
        if event_type == 6:
            chunk = obj.get("agent_message_chunk")
            if not isinstance(chunk, dict):
                continue
            msg_content = chunk.get("msg_content")
            if isinstance(msg_content, str):
                answer_parts.append(msg_content)
            thinking_content = chunk.get("thinking_content")
            if isinstance(thinking_content, str):
                reasoning_parts.append(thinking_content)
            if chunk.get("finish") is True:
                finished = True
        elif event_type == 2:
            message = obj.get("agent_message")
            if not isinstance(message, dict) or message.get("role") != "assistant":
                continue
            finished = True
            msg_content = message.get("msg_content")
            if isinstance(msg_content, str):
                complete_answer = msg_content
            thinking_content = message.get("thinking_content")
            if isinstance(thinking_content, str):
                complete_reasoning = thinking_content
    reasoning = (
        complete_reasoning
        if complete_reasoning is not None
        else "".join(reasoning_parts)
    )
    answer = (
        complete_answer if complete_answer is not None else "".join(answer_parts)
    )
    return reasoning, answer, finished


class MinimaxAdapter(ProviderAdapter):
    adapter_id = "minimax"
    target_url = MINIMAX_URL
    url_fragment = "minimaxi.com"
    known_models = KNOWN_MODELS

    def __init__(self) -> None:
        self._sse_baseline = 0

    @classmethod
    def build_options(cls, model: str, params: dict[str, Any]) -> dict[str, Any]:
        requested = (model or "").strip().lower()
        resolved = MODEL_ALIASES.get(requested, model.strip() if model else "")
        if resolved not in KNOWN_MODELS:
            raise ValueError("unknown model for the minimax adapter")
        variant = (
            "thinking"
            if resolved == DEFAULT_MODEL and params.get("enable_thinking")
            else ""
        )
        return {"model_param": {"model_id": resolved, "variant": variant}}

    async def detect_page(self, page: Page) -> bool:
        return "minimaxi.com" in page.url

    async def inspect_readiness(self, page: Page) -> str:
        if not await self.detect_page(page):
            return "site_changed"
        if await self._find_input(page) is not None:
            return "ready"
        if await self._find_new_chat(page) is not None:
            return "ready"
        body_text = await self._body_text(page)
        if any(keyword in body_text.lower() for keyword in LOGIN_KEYWORDS):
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

    async def _disable_agent_team(self, page: Page) -> None:
        try:
            toggle = page.locator(AGENT_TEAM_SELECTOR).first
            if await toggle.count() == 0:
                return
            if await toggle.get_attribute("aria-checked") != "true":
                return
            await toggle.click()
        except Exception:
            pass

    async def _click_send_button(self, page: Page) -> bool:
        deadline = time.monotonic() + 5.0
        try:
            send_button = page.locator(SEND_BUTTON_SELECTOR).first
            if await send_button.count() == 0:
                return False
        except Exception:
            return False
        while time.monotonic() < deadline:
            try:
                aria_disabled = await send_button.get_attribute("aria-disabled")
                disabled = await send_button.get_attribute("disabled")
                classes = (await send_button.get_attribute("class") or "").lower()
                if (
                    aria_disabled != "true"
                    and disabled is None
                    and "disabled" not in classes
                ):
                    await send_button.click()
                    return True
            except Exception:
                pass
            await asyncio.sleep(0.2)
        return False

    async def send_message(
        self,
        page: Page,
        text: str,
        model_param: dict[str, Any] | None = None,
        images: list[str] | None = None,
        mode: str | None = None,
    ) -> None:
        await self._click_new_chat(page)
        textarea = await self.wait_for_input(page, timeout_s=30.0)
        await page.evaluate(MINIMAX_HOOK_JS)
        self._sse_baseline = await page.evaluate(_SSE_COUNT_JS)
        await textarea.click()
        await textarea.fill(text)
        if images:
            await self._upload_images(page, images)
        await self._disable_agent_team(page)
        if not await self._click_send_button(page):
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
        await file_input.first.set_input_files([str(path) for path in paths])
        await asyncio.sleep(2.0)

    async def _wait_input_cleared(self, textarea: Any, timeout_s: float) -> bool:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            try:
                try:
                    value = await textarea.input_value()
                except Exception:
                    value = await textarea.evaluate(
                        "(node) => node.value || node.textContent "
                        "|| node.innerText || ''"
                    )
                if not str(value).strip():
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
        del stable_window_s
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
            reason, answer, finished = parse_minimax_sse(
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
            refreshed = await self._read_sse(page)
            if refreshed is not None:
                stream = refreshed

    async def cancel_generation(self, page: Page) -> bool:
        try:
            if await page.evaluate(_ABORT_JS):
                return True
        except Exception:
            pass
        for selector in STOP_SELECTORS:
            try:
                locator = page.locator(selector)
                if await locator.count() > 0 and await locator.first.is_visible():
                    await locator.first.click()
                    return True
            except Exception:
                continue
        return False

    async def cleanup_conversation(self, page: Page) -> None:
        try:
            active = page.locator(ACTIVE_CONVERSATION_SELECTOR).first
            if await active.count() == 0:
                return
            row = active
            trigger = row.locator(DELETE_TRIGGER_SELECTOR).first
            if await trigger.count() == 0:
                row = active.locator("xpath=..")
                trigger = row.locator(DELETE_TRIGGER_SELECTOR).first
            if await trigger.count() == 0:
                return
            await row.hover()
            await asyncio.sleep(0.2)
            await trigger.click()
            await asyncio.sleep(0.3)
            delete_item = page.locator(DELETE_MENU_SELECTOR).first
            if await delete_item.count() == 0:
                return
            await delete_item.click()
            await asyncio.sleep(0.3)
            confirm = page.locator(DELETE_CONFIRM_SELECTOR).first
            if await confirm.count() == 0:
                return
            await confirm.click()
            await asyncio.sleep(0.5)
        except Exception:
            pass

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
            return await page.evaluate(
                "() => document.body ? document.body.innerText || '' : ''"
            )
        except Exception:
            return ""
