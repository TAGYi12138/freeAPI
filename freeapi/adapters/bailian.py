from __future__ import annotations

import asyncio
import time
from typing import Any

from playwright.async_api import Page

from ..state import JobState
from .base import AdapterError, AdapterOutcome, DeltaCallback, ProviderAdapter

EXPERIENCE_URL = (
    "https://bailian.console.aliyun.com/cn-beijing?tab=model"
    "#/efm/model_experience_center/text?modelId=qwen3.7-max"
)

INPUT_PLACEHOLDER_FRAGMENT = "在这里输入内容"
INPUT_SELECTOR = f'textarea[placeholder*="{INPUT_PLACEHOLDER_FRAGMENT}"]'

# The send button sits inside the sender actions area next to the textarea.
SEND_BUTTON_SELECTOR = "button.efm_ant-sender-actions-btn"

# Login popup that may appear when sending; closing it via its close anchor
# is enough to keep chatting. The selector is scoped to the login wrapper so
# it can never match anchors in the main page.
LOGIN_POPUP_CLOSE_SELECTORS = [
    ".aliyun-login-component-wrapper a.fl-dialog-close",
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


class BailianAdapter(ProviderAdapter):
    adapter_id = "bailian"
    target_url = EXPERIENCE_URL

    def __init__(self) -> None:
        self._baseline_id: str = ""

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

    async def send_message(self, page: Page, text: str) -> None:
        textarea = await self.wait_for_input(page, timeout_s=30.0)
        baseline = await self._latest_assistant(page)
        self._baseline_id = baseline["id"] if baseline else ""

        await textarea.click()
        await textarea.fill(text)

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

        current: dict[str, Any] | None = None
        while current is None:
            if cancel_event.is_set():
                raise AdapterError(JobState.CANCELLED, "cancelled before reply started")
            if time.monotonic() > start_deadline:
                raise AdapterError(
                    JobState.TIMEOUT, "no new assistant reply node appeared"
                )
            await self.dismiss_login_popup(page)
            latest = await self._latest_assistant(page)
            if latest and latest["id"] and latest["id"] != self._baseline_id:
                current = latest
            else:
                await asyncio.sleep(poll_interval_s)

        reply_id: str = current["id"]
        sent = ""
        last_change = time.monotonic()
        text: str = current["text"]
        footer: bool = current["footer"]
        while True:
            if text != sent:
                delta = text[len(sent):] if text.startswith(sent) else text
                if delta:
                    await on_delta(delta)
                sent = text
                last_change = time.monotonic()

            generating = await self._stop_visible(page)
            stable_for = time.monotonic() - last_change
            if sent and stable_for >= stable_window_s and (footer or not generating):
                signal = "footer_present" if footer else "stable_no_stop"
                return AdapterOutcome(text=sent, completion_signal=signal)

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
                    "response did not reach a stable completed state in time",
                )

            await asyncio.sleep(poll_interval_s)
            await self.dismiss_login_popup(page)
            alert_text = await self._chat_alert_text(page)
            if any(k in alert_text for k in RATE_LIMIT_KEYWORDS):
                raise AdapterError(JobState.RATE_LIMITED, "rate limit text detected")
            latest = await self._latest_assistant(page)
            if latest is None or not latest["id"]:
                continue
            if latest["id"] != reply_id:
                raise AdapterError(
                    JobState.SITE_CHANGED,
                    "latest assistant bubble changed identity mid-generation",
                )
            text = latest["text"]
            footer = latest["footer"]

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

    async def _stop_visible(self, page: Page) -> bool:
        for selector in STOP_SELECTORS:
            try:
                if await page.locator(selector).first.is_visible():
                    return True
            except Exception:
                continue
        return False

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
