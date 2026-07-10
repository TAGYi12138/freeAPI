from __future__ import annotations

import asyncio
import time

from playwright.async_api import Page

from ..state import JobState
from .base import AdapterError, AdapterOutcome, DeltaCallback, ProviderAdapter

EXPERIENCE_URL = (
    "https://bailian.console.aliyun.com/cn-beijing?tab=model"
    "#/efm/model_experience_center/text?modelId=qwen3.7-max"
)

INPUT_PLACEHOLDER_FRAGMENT = "在这里输入内容"
INPUT_SELECTORS = [
    f'textarea[placeholder*="{INPUT_PLACEHOLDER_FRAGMENT}"]',
    "#root textarea",
]

# Candidate containers for assistant reply bubbles. Ordered from most to
# least specific; the first selector with matches is used for the whole job.
RESPONSE_SELECTORS = [
    '[class*="answer"]',
    '[class*="assistant"]',
    '[class*="markdown"]',
    '[class*="message"]',
]

STOP_SELECTORS = [
    'button:has-text("停止")',
    '[class*="stop" i]',
]

HUMAN_ACTION_KEYWORDS = ["验证码", "安全验证", "异常访问", "访问受限"]
RATE_LIMIT_KEYWORDS = ["额度不足", "次数已用完", "请求过于频繁", "限流"]

_COLLECT_TEXTS_JS = """
(selector) => Array.from(document.querySelectorAll(selector))
    .filter((el) => el.offsetParent !== null)
    .map((el) => el.innerText || "")
"""


class BailianAdapter(ProviderAdapter):
    adapter_id = "bailian"
    target_url = EXPERIENCE_URL

    def __init__(self) -> None:
        self._response_selector: str | None = None
        self._baseline_count: int = 0
        self._baseline_last_text: str = ""

    async def detect_page(self, page: Page) -> bool:
        url = page.url
        return (
            "bailian.console.aliyun.com" in url
            and "model_experience_center" in url
        )

    async def inspect_readiness(self, page: Page) -> str:
        if not await self.detect_page(page):
            return "site_changed"
        if await self._find_input(page) is not None:
            body_text = await self._body_text(page)
            if any(k in body_text for k in HUMAN_ACTION_KEYWORDS):
                return "human_action_required"
            return "ready"
        body_text = await self._body_text(page)
        if any(k in body_text for k in HUMAN_ACTION_KEYWORDS):
            return "human_action_required"
        if "登录" in body_text:
            return "login_required"
        return "site_changed"

    async def send_message(self, page: Page, text: str) -> None:
        selector = await self._find_input(page)
        if selector is None:
            raise AdapterError(JobState.SITE_CHANGED, "chat input not found")
        await self._record_baseline(page)
        locator = page.locator(selector).first
        await locator.click()
        await locator.fill(text)
        await locator.press("Enter")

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

        reply_text: str | None = None
        while reply_text is None:
            if cancel_event.is_set():
                raise AdapterError(JobState.CANCELLED, "cancelled before reply started")
            if time.monotonic() > start_deadline:
                raise AdapterError(
                    JobState.TIMEOUT, "no new assistant reply node appeared"
                )
            reply_text = await self._new_reply_text(page)
            if reply_text is None:
                await asyncio.sleep(poll_interval_s)

        sent = ""
        last_change = time.monotonic()
        current = reply_text
        while True:
            if current != sent:
                await on_delta(current[len(sent):] if current.startswith(sent) else current)
                sent = current
                last_change = time.monotonic()

            generating = await self._stop_visible(page)
            stable_for = time.monotonic() - last_change
            if not generating and stable_for >= stable_window_s and sent:
                return AdapterOutcome(text=sent, completion_signal="stable_no_stop")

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
            body_text = await self._body_text(page)
            if any(k in body_text for k in RATE_LIMIT_KEYWORDS):
                raise AdapterError(JobState.RATE_LIMITED, "rate limit text detected")
            next_text = await self._new_reply_text(page)
            if next_text is not None:
                current = next_text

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

    async def _find_input(self, page: Page) -> str | None:
        for selector in INPUT_SELECTORS:
            locator = page.locator(selector)
            try:
                count = await locator.count()
            except Exception:
                continue
            if count == 0:
                continue
            visible = 0
            for i in range(count):
                if await locator.nth(i).is_visible():
                    visible += 1
            if visible == 1:
                return selector
            if visible > 1:
                return None
        return None

    async def _record_baseline(self, page: Page) -> None:
        self._response_selector = None
        self._baseline_count = 0
        self._baseline_last_text = ""
        for selector in RESPONSE_SELECTORS:
            texts = await self._collect_texts(page, selector)
            if texts:
                self._response_selector = selector
                self._baseline_count = len(texts)
                self._baseline_last_text = texts[-1]
                return

    async def _new_reply_text(self, page: Page) -> str | None:
        selectors = (
            [self._response_selector] if self._response_selector else RESPONSE_SELECTORS
        )
        for selector in selectors:
            texts = await self._collect_texts(page, selector)
            if not texts:
                continue
            if self._response_selector is None:
                self._response_selector = selector
            if len(texts) > self._baseline_count:
                candidate = texts[-1].strip()
                return candidate or None
            if (
                len(texts) == self._baseline_count
                and self._baseline_count > 0
                and texts[-1] != self._baseline_last_text
            ):
                # Same node count but the tail changed: treat as unsafe. We
                # cannot attribute the change to this job's reply.
                raise AdapterError(
                    JobState.SITE_CHANGED,
                    "reply container changed without a new node",
                )
            return None
        return None

    async def _collect_texts(self, page: Page, selector: str) -> list[str]:
        try:
            result = await page.evaluate(_COLLECT_TEXTS_JS, selector)
        except Exception:
            return []
        return [str(item) for item in result]

    async def _stop_visible(self, page: Page) -> bool:
        for selector in STOP_SELECTORS:
            try:
                if await page.locator(selector).first.is_visible():
                    return True
            except Exception:
                continue
        return False

    async def _body_text(self, page: Page) -> str:
        try:
            return await page.evaluate("() => document.body.innerText || ''")
        except Exception:
            return ""
