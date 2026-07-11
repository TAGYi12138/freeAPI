from __future__ import annotations

import asyncio
import base64
import json
import mimetypes
import re
import tempfile
import time
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any

from playwright.async_api import Page

from ..openai_compat import (
    KNOWN_MODELS,
    build_model_param,
    resolve_model_id,
)
from ..state import JobState
from .base import (
    CHANNEL_ANSWER,
    CHANNEL_REASONING,
    AdapterError,
    AdapterOutcome,
    DeltaCallback,
    ProviderAdapter,
)

DEFAULT_MODEL_ID = "qwen3.7-max"

EXPERIENCE_URL_TEMPLATE = (
    "https://bailian.console.aliyun.com/cn-beijing?tab=model"
    "#/efm/model_experience_center/text?modelId={model_id}"
)

EXPERIENCE_URL = EXPERIENCE_URL_TEMPLATE.format(model_id=DEFAULT_MODEL_ID)


def experience_url(model_id: str) -> str:
    return EXPERIENCE_URL_TEMPLATE.format(model_id=model_id or DEFAULT_MODEL_ID)


INPUT_PLACEHOLDER_FRAGMENT = "在这里输入内容"
INPUT_SELECTOR = f'textarea[placeholder*="{INPUT_PLACEHOLDER_FRAGMENT}"]'

# The send button sits inside the sender actions area next to the textarea.
SEND_BUTTON_SELECTOR = "button.efm_ant-sender-actions-btn"

# Attachments (images for vision models) go through the sender's file input.
FILE_INPUT_SELECTOR = 'input[type="file"]'

MAX_IMAGE_BYTES = 15 * 1024 * 1024

# Login popup that may appear on load or when sending; closing it via its
# close control is enough to keep chatting. Selectors are scoped to login
# containers so they can never match close buttons in the main page.
LOGIN_POPUP_CLOSE_SELECTORS = [
    ".aliyun-login-component-wrapper a.fl-dialog-close",
    ".aliyun-login-component-wrapper .fl-dialog-close",
    '[class*="aliyun-login"] [class*="dialog-close"]',
    '[class*="login"][class*="wrapper"] [class*="close"]',
]

STOP_SELECTORS = [
    'button:has-text("停止")',
    '[class*="stop" i]',
]

# Note: bare "验证码" is excluded — the console's product drawer contains a
# permanent "验证码" product link that would cause false positives.
HUMAN_ACTION_KEYWORDS = ["安全验证", "异常访问", "访问受限", "滑动验证"]
RATE_LIMIT_KEYWORDS = ["额度不足", "次数已用完", "请求过于频繁", "限流"]

# The bubble list renders newest-first (order-desc). The latest assistant
# reply is the first assistant bubble; its final answer lives in the
# .x-markdown node (the deep-thinking accordion is excluded), and the
# footer (copy/actions) appears once generation is finished.
_LATEST_ASSISTANT_JS = """
() => {
  const list = document.querySelector('.efm_ant-bubble-list');
  if (!list) return null;
  const bubbles = list.querySelectorAll('.efm_ant-bubble[data-role="assistant"]');
  if (!bubbles.length) return null;
  const desc = list.className.includes('order-desc');
  const bubble = desc ? bubbles[0] : bubbles[bubbles.length - 1];
  const markdown = bubble.querySelector('.efm_ant-bubble-content .x-markdown');
  return {
    id: bubble.id || '',
    text: markdown ? markdown.innerText : '',
    footer: !!bubble.querySelector('[class*="modelBubbleFooter"]'),
  };
}
"""

# The model reply is delivered over a server-sent-events XHR to the Bailian
# stream gateway. Reading that stream is far more reliable than watching the
# DOM: the stream closing is an exact completion signal (no footer/stable-window
# heuristics). This hook is installed live before we send, wrapping XHR so every
# SSE stream's raw text is teed into window.__freeapiSSE. It is idempotent and
# records nothing but the model traffic we initiate.
SSE_HOOK_JS = r"""
() => {
  if (window.__freeapiSSEHook) return;
  window.__freeapiSSEHook = true;
  window.__freeapiSSE = { streams: [] };
  const XHR = window.XMLHttpRequest;
  if (!XHR) return;
  const openOrig = XHR.prototype.open;
  const sendOrig = XHR.prototype.send;
  XHR.prototype.open = function (method, url) {
    this.__freeapiUrl = url;
    return openOrig.apply(this, arguments);
  };
  XHR.prototype.send = function (body) {
    const url = this.__freeapiUrl || '';
    if (
      url.indexOf('/sse/console4Json/') !== -1 ||
      url.indexOf('bailian-stream-api') !== -1
    ) {
      const rec = { url, startedAt: Date.now(), raw: '', done: false };
      window.__freeapiSSE.streams.push(rec);
      const cap = 400000;
      const grab = () => {
        try {
          const t = this.responseText || '';
          rec.raw = t.length > cap ? t.slice(t.length - cap) : t;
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
    }
    return sendOrig.apply(this, arguments);
  };
}
"""

# The final predict request is a plain JSON POST to the stream gateway whose
# body embeds the model call as a doubly-nested JSON envelope
# (data[0].value -> Data.predictRequest). Model parameters live in
# predictRequest.predictConfig.modelParam, so merging user-supplied values
# there (temperature, top_p, stop, enable_thinking, thinking_budget,
# enable_search, ...) before the XHR leaves the page makes them take effect
# natively. The hook only rewrites this one request shape and only while
# window.__freeapiParams is set.
PARAM_HOOK_JS = r"""
() => {
  if (window.__freeapiParamHook) return;
  window.__freeapiParamHook = true;
  const XHR = window.XMLHttpRequest;
  if (!XHR) return;
  const openOrig = XHR.prototype.open;
  const sendOrig = XHR.prototype.send;
  XHR.prototype.open = function (method, url) {
    this.__freeapiParamUrl = url;
    return openOrig.apply(this, arguments);
  };
  XHR.prototype.send = function (body) {
    const url = this.__freeapiParamUrl || '';
    const params = window.__freeapiParams;
    if (
      params &&
      typeof body === 'string' &&
      (url.indexOf('/sse/console4Json/') !== -1 ||
        url.indexOf('bailian-stream-api') !== -1)
    ) {
      try {
        const outer = JSON.parse(body);
        let changed = false;
        for (const item of outer.data || []) {
          if (!item || item.type !== 'JSON_TEXT' || typeof item.value !== 'string') {
            continue;
          }
          const inner = JSON.parse(item.value);
          const req = inner && inner.Data && inner.Data.predictRequest;
          if (!req) continue;
          const config = req.predictConfig || (req.predictConfig = {});
          const modelParam = config.modelParam || (config.modelParam = {});
          Object.assign(modelParam, params);
          item.value = JSON.stringify(inner);
          changed = true;
        }
        if (changed) return sendOrig.call(this, JSON.stringify(outer));
      } catch (e) {}
    }
    return sendOrig.apply(this, arguments);
  };
}
"""

_SSE_READ_JS = """
(baseline) => {
  const s = (window.__freeapiSSE && window.__freeapiSSE.streams) || [];
  if (s.length <= baseline) return null;
  const rec = s[baseline];
  return { url: rec.url, raw: rec.raw, done: rec.done };
}
"""


def materialize_image(source: str, directory: Path) -> Path:
    """Write an OpenAI ``image_url`` source (data: or http(s) URL) to a local
    file so it can be fed to the page's file input."""
    if source.startswith("data:"):
        header, _, payload = source.partition(",")
        mime = header[5:].split(";")[0] or "image/png"
        if ";base64" in header:
            data = base64.b64decode(payload)
        else:
            data = urllib.parse.unquote_to_bytes(payload)
    elif source.startswith(("http://", "https://")):
        with urllib.request.urlopen(source, timeout=30) as response:
            data = response.read(MAX_IMAGE_BYTES + 1)
            mime = response.headers.get_content_type()
    else:
        raise ValueError(f"unsupported image url scheme: {source[:32]}")
    if len(data) > MAX_IMAGE_BYTES:
        raise ValueError("image exceeds size limit")
    extension = mimetypes.guess_extension(mime) or ".png"
    path = directory / f"{uuid.uuid4().hex}{extension}"
    path.write_bytes(data)
    return path


def parse_sse_message(raw: str) -> tuple[str, str]:
    """Extract ``(reasoning, answer)`` from a raw Bailian SSE stream.

    Each ``data:`` line carries the current full snapshot of the reply as a
    doubly-nested JSON envelope: the outer object's ``data[0].value`` is itself
    a JSON string whose ``data.messageList[0].contentList`` is a list of
    patches (``{content, jsonPath, type}``). Patches are grouped by their
    ``/contentList/<index>/<field>`` path; blocks whose ``type`` is
    ``DeepThink`` form the reasoning trace, the rest form the visible answer.
    Snapshots are cumulative, so the last parseable line wins.
    """
    reasoning = ""
    answer = ""
    for line in raw.splitlines():
        line = line.strip()
        if not line.startswith("data:"):
            continue
        payload = line[len("data:"):].strip()
        if not payload:
            continue
        try:
            outer = json.loads(payload)
            value = outer["data"][0]["value"]
            inner = json.loads(value)
            content_list = inner["data"]["messageList"][0]["contentList"]
        except (KeyError, IndexError, ValueError, TypeError):
            continue

        blocks: dict[int, dict[str, str]] = {}
        for patch in content_list:
            path = str(patch.get("jsonPath", ""))
            parts = path.strip("/").split("/")
            if len(parts) != 3 or parts[0] != "contentList":
                continue
            try:
                idx = int(parts[1])
            except ValueError:
                continue
            blocks.setdefault(idx, {})[parts[2]] = str(patch.get("content", ""))

        think_pieces = []
        answer_pieces = []
        for _, blk in sorted(blocks.items()):
            content = blk.get("content", "")
            if blk.get("type") == "DeepThink":
                think_pieces.append(content)
            else:
                answer_pieces.append(content)
        think = "".join(think_pieces)
        ans = "".join(answer_pieces)
        if think:
            reasoning = think
        if ans:
            answer = ans
    return reasoning, answer


def parse_sse_answer(raw: str) -> str:
    """Answer-only convenience wrapper around :func:`parse_sse_message`."""
    return parse_sse_message(raw)[1]


_MODEL_ID_RE = re.compile(r"[A-Za-z0-9._-]{1,64}")


class BailianAdapter(ProviderAdapter):
    adapter_id = "bailian"
    target_url = EXPERIENCE_URL
    url_fragment = "bailian.console.aliyun.com"
    known_models = KNOWN_MODELS

    @classmethod
    def build_options(cls, model: str, params: dict[str, Any]) -> dict[str, Any]:
        model_id = resolve_model_id(model)
        if not _MODEL_ID_RE.fullmatch(model_id):
            raise ValueError("invalid model")
        return {
            "model_id": model_id,
            "model_param": build_model_param(
                temperature=params.get("temperature"),
                top_p=params.get("top_p"),
                stop=params.get("stop"),
                max_tokens=params.get("max_tokens"),
                enable_thinking=params.get("enable_thinking"),
                thinking_budget=params.get("thinking_budget"),
                enable_search=params.get("enable_search"),
            ),
        }

    def __init__(self) -> None:
        self._baseline_id: str = ""
        self._sse_baseline: int = 0

    async def detect_page(self, page: Page) -> bool:
        url = page.url
        return (
            "bailian.console.aliyun.com" in url
            and "model_experience_center" in url
        )

    async def inspect_readiness(self, page: Page) -> str:
        if not await self.detect_page(page):
            return "site_changed"
        await self.dismiss_login_popup(page)
        if await self._find_input(page) is not None:
            return "ready"
        body_text = await self._body_text(page)
        if any(k in body_text for k in HUMAN_ACTION_KEYWORDS):
            return "human_action_required"
        return "site_changed"

    async def dismiss_login_popup(self, page: Page) -> bool:
        for selector in LOGIN_POPUP_CLOSE_SELECTORS:
            locator = page.locator(selector)
            try:
                if await locator.count() > 0 and await locator.first.is_visible():
                    await locator.first.click()
                    return True
            except Exception:
                continue
        return False

    async def wait_for_input(self, page: Page, timeout_s: float) -> Any:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            await self.dismiss_login_popup(page)
            locator = await self._find_input(page)
            if locator is not None:
                return locator
            await asyncio.sleep(0.3)
        raise AdapterError(JobState.SITE_CHANGED, "chat input did not appear")

    def target_url_for(self, options: dict[str, Any] | None) -> str:
        model_id = (options or {}).get("model_id")
        return experience_url(model_id) if model_id else self.target_url

    async def send_message(
        self,
        page: Page,
        text: str,
        model_param: dict[str, Any] | None = None,
        images: list[str] | None = None,
        mode: str | None = None,
    ) -> None:
        textarea = await self.wait_for_input(page, timeout_s=30.0)
        baseline = await self._latest_assistant(page)
        self._baseline_id = baseline["id"] if baseline else ""
        self._sse_baseline = await self._install_sse_hook(page)
        await self._set_model_param(page, model_param)

        await textarea.click()
        await textarea.fill(text)

        if images:
            await self._upload_images(page, images)

        button = page.locator(SEND_BUTTON_SELECTOR).first
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            try:
                if await button.is_visible() and await button.is_enabled():
                    break
            except Exception:
                pass
            await asyncio.sleep(0.2)
        else:
            raise AdapterError(
                JobState.SITE_CHANGED, "send button never became enabled"
            )

        for _attempt in range(3):
            await button.click()
            if await self._wait_input_cleared(textarea, timeout_s=4.0):
                return
            if await self.dismiss_login_popup(page):
                await asyncio.sleep(0.5)
                continue
        raise AdapterError(
            JobState.LOGIN_REQUIRED,
            "login popup keeps blocking the send action",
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
                JobState.SITE_CHANGED,
                "no file input on page (selected model may not support images)",
            )
        await file_input.first.set_input_files([str(p) for p in paths])
        await self._wait_upload_settled(page, timeout_s=60.0)

    async def _wait_upload_settled(self, page: Page, timeout_s: float) -> None:
        """Wait until the sender shows no in-progress upload indicators."""
        await asyncio.sleep(1.0)
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            try:
                uploading = await page.evaluate(
                    """() => {
  const text = document.body.innerText || '';
  if (text.includes('上传中')) return true;
  return !!document.querySelector(
    '[class*="sender" i] [class*="progress" i], ' +
      '[class*="sender" i] [class*="uploading" i]'
  );
}"""
                )
            except Exception:
                uploading = False
            if not uploading:
                return
            await asyncio.sleep(0.5)
        raise AdapterError(JobState.TIMEOUT, "image upload did not finish in time")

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

        # Wait for the reply's SSE stream to open. Its presence means the
        # request went through (no login wall) and generation has begun.
        stream: dict[str, Any] | None = None
        while stream is None:
            if cancel_event.is_set():
                raise AdapterError(JobState.CANCELLED, "cancelled before reply started")
            if time.monotonic() > start_deadline:
                raise AdapterError(
                    JobState.TIMEOUT, "reply stream did not start"
                )
            await self.dismiss_login_popup(page)
            stream = await self._read_sse(page)
            if stream is None:
                await asyncio.sleep(poll_interval_s)

        sent_answer = ""
        sent_reason = ""

        async def emit(stream: dict[str, Any]) -> tuple[str, str]:
            nonlocal sent_answer, sent_reason
            reason, answer = self._extract(stream, await self._latest_assistant(page))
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
            return reason, answer

        while True:
            await emit(stream)

            if stream["done"]:
                # Give the DOM a beat to flush the final markdown, then take
                # the richer of the two text sources.
                await asyncio.sleep(poll_interval_s)
                reason, answer = await emit(await self._read_sse(page) or stream)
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
                    JobState.TIMEOUT,
                    "response stream did not close in time",
                )

            await asyncio.sleep(poll_interval_s)
            await self.dismiss_login_popup(page)
            alert_text = await self._chat_alert_text(page)
            if any(k in alert_text for k in RATE_LIMIT_KEYWORDS):
                raise AdapterError(JobState.RATE_LIMITED, "rate limit text detected")
            refreshed = await self._read_sse(page)
            if refreshed is not None:
                stream = refreshed

    def _extract(
        self, stream: dict[str, Any] | None, dom: dict[str, Any] | None
    ) -> tuple[str, str]:
        """Return ``(reasoning, answer)``. Reasoning comes from the SSE stream
        (the DOM keeps it in a collapsed accordion); the answer prefers the
        DOM's clean rendered markdown and falls back to the parsed stream."""
        reason, sse_answer = parse_sse_message(
            str(stream.get("raw", "")) if stream else ""
        )
        dom_text = dom["text"] if dom and dom.get("id") != self._baseline_id else ""
        return reason, (dom_text or sse_answer)

    async def _set_model_param(
        self, page: Page, model_param: dict[str, Any] | None
    ) -> None:
        try:
            await page.evaluate(PARAM_HOOK_JS)
            await page.evaluate(
                "(p) => { window.__freeapiParams = p; }", model_param or None
            )
        except Exception:
            pass

    async def _install_sse_hook(self, page: Page) -> int:
        try:
            await page.evaluate(SSE_HOOK_JS)
            count = await page.evaluate(
                "() => (window.__freeapiSSE && window.__freeapiSSE.streams.length) || 0"
            )
            return int(count)
        except Exception:
            return 0

    async def _read_sse(self, page: Page) -> dict[str, Any] | None:
        try:
            result = await page.evaluate(_SSE_READ_JS, self._sse_baseline)
        except Exception:
            return None
        if result is None:
            return None
        return {
            "url": str(result.get("url", "")),
            "raw": str(result.get("raw", "")),
            "done": bool(result.get("done", False)),
        }

    async def cancel_generation(self, page: Page) -> bool:
        for selector in STOP_SELECTORS:
            locator = page.locator(selector).first
            try:
                if await locator.is_visible():
                    await locator.click()
                    return True
            except Exception:
                continue
        return False

    async def _find_input(self, page: Page) -> Any | None:
        locator = page.locator(INPUT_SELECTOR)
        try:
            count = await locator.count()
        except Exception:
            return None
        for i in range(count):
            candidate = locator.nth(i)
            try:
                if await candidate.is_visible():
                    return candidate
            except Exception:
                continue
        return None

    async def _latest_assistant(self, page: Page) -> dict[str, Any] | None:
        try:
            result = await page.evaluate(_LATEST_ASSISTANT_JS)
        except Exception:
            return None
        if result is None:
            return None
        return {
            "id": str(result.get("id", "")),
            "text": str(result.get("text", "")),
            "footer": bool(result.get("footer", False)),
        }

    async def _chat_alert_text(self, page: Page) -> str:
        """Text from toast/notification popups only. Rate-limit keywords
        must not be scanned against the whole page (the console sidebar has
        a permanent \"限流提额\" menu entry) nor against chat bubbles (the
        model's own reply may legitimately mention these words)."""
        try:
            return await page.evaluate(
                """() => {
  const parts = [];
  document
    .querySelectorAll(
      '[class*="ant-message"], [class*="ant-notification"], ' +
        '[class*="toast" i], [class*="alert" i]'
    )
    .forEach((el) => parts.push(el.innerText || ''));
  return parts.join('\\n');
}"""
            )
        except Exception:
            return ""

    async def _body_text(self, page: Page) -> str:
        """Visible body text, excluding the aliyun login component whose
        markup contains verification wording that must not be mistaken
        for a captcha/blocked-page signal."""
        try:
            return await page.evaluate(
                """() => {
  let text = document.body.innerText || '';
  document
    .querySelectorAll('.aliyun-login-component-wrapper')
    .forEach((el) => {
      const t = el.innerText;
      if (t) text = text.split(t).join('');
    });
  return text;
}"""
            )
        except Exception:
            return ""
