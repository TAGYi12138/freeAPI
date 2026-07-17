"""Safely discover the real Devin -> GitHub login flow.

This visible-browser capture intentionally records *metadata only*:

- page/frame navigation with query values removed;
- document/XHR/fetch method, host, path, query-key names and response status;
- visible form controls and buttons without any input values;
- sanitized page titles, labels and placeholders.

It never reads or writes cookies, browser storage, request/response bodies,
headers, input values, passwords, OTPs, OAuth codes or authorization tokens.

Run from the repository root, complete one login in the opened browser, then
return to the terminal and press Enter::

    python scripts/devin_login_capture.py

The default output is ``scripts/devin_login_capture.jsonl`` and is ignored by
Git. Review it before sharing even though the capture is designed to be safe.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlsplit, urlunsplit

try:
    from playwright.async_api import BrowserContext, Page, async_playwright
except ModuleNotFoundError:  # Keep --help usable without Playwright installed.
    BrowserContext = Any  # type: ignore[assignment,misc]
    Page = Any  # type: ignore[assignment,misc]
    async_playwright = None


START_URL = "https://app.devin.ai/"
NETWORK_TYPES = {"document", "xhr", "fetch"}
EMAIL_RE = re.compile(r"[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}", re.I)
SIX_DIGIT_RE = re.compile(r"(?<!\d)\d{6}(?!\d)")
UUID_RE = re.compile(
    r"\b[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}\b",
    re.I,
)
LONG_SECRET_RE = re.compile(r"\b[A-Za-z0-9_+/=-]{32,}\b")
OAUTH_WORD_RE = re.compile(r"(?i)\b(code|token|secret|password|otp)=([^\s&]+)")
ACCOUNT_LABEL_RE = re.compile(
    r"(?i)\b(signed\s+in\s+as|continue\s+as|logged\s+in\s+as)\s+[^\s,;]+"
)

DOM_DISCOVERY_JS = r"""
() => {
  const visible = (element) => {
    const style = getComputedStyle(element);
    const rect = element.getBoundingClientRect();
    return style.display !== 'none' && style.visibility !== 'hidden' &&
      rect.width > 0 && rect.height > 0;
  };
  const controls = Array.from(document.querySelectorAll(
    'form,input,button,a,select,textarea,[role="button"],[role="link"]'
  )).filter(visible).slice(0, 160);
  return {
    title: document.title || '',
    controls: controls.map((element) => {
      const tag = element.tagName.toLowerCase();
      const item = {
        tag,
        type: element.getAttribute('type') || '',
        id: element.id || '',
        name: element.getAttribute('name') || '',
        role: element.getAttribute('role') || '',
        autocomplete: element.getAttribute('autocomplete') || '',
        placeholder: element.getAttribute('placeholder') || '',
        aria_label: element.getAttribute('aria-label') || '',
        method: tag === 'form' ? (element.getAttribute('method') || '') : '',
        action: tag === 'form' ? (element.getAttribute('action') || '') : '',
        href: tag === 'a' ? (element.getAttribute('href') || '') : '',
        text: ['button', 'a'].includes(tag) || element.getAttribute('role')
          ? (element.innerText || element.textContent || '').trim().slice(0, 160)
          : ''
      };
      // Deliberately do not access element.value, checked state, selected
      // options, dataset, outerHTML or form serialization.
      return item;
    })
  };
}
"""


def sanitize_text(value: Any, limit: int = 200) -> str:
    text = str(value or "").replace("\r", " ").replace("\n", " ").strip()
    text = EMAIL_RE.sub("[EMAIL]", text)
    text = SIX_DIGIT_RE.sub("[SIX_DIGIT]", text)
    text = UUID_RE.sub("[UUID]", text)
    text = OAUTH_WORD_RE.sub(lambda match: f"{match.group(1)}=[REDACTED]", text)
    text = ACCOUNT_LABEL_RE.sub(lambda match: f"{match.group(1)} [ACCOUNT]", text)
    text = LONG_SECRET_RE.sub("[LONG_VALUE]", text)
    return text[:limit]


def _safe_path(path: str) -> str:
    parts = []
    for part in path.split("/"):
        decoded = part.strip()
        if UUID_RE.fullmatch(decoded):
            parts.append("[UUID]")
        elif len(decoded) > 48 or LONG_SECRET_RE.fullmatch(decoded):
            parts.append("[LONG_VALUE]")
        else:
            parts.append(sanitize_text(decoded, 64))
    return "/".join(parts)


def sanitize_url(value: Any) -> dict[str, Any]:
    raw = str(value or "")
    try:
        parsed = urlsplit(raw)
    except ValueError:
        return {"url": "[INVALID_URL]", "query_keys": []}
    host = (parsed.hostname or "").lower()
    try:
        port = parsed.port
    except ValueError:
        return {"url": "[INVALID_URL]", "query_keys": []}
    netloc = host + (f":{port}" if port else "")
    safe = urlunsplit((parsed.scheme.lower(), netloc, _safe_path(parsed.path), "", ""))
    query_keys = sorted(
        {
            sanitize_text(key, 48)
            for key, _value in parse_qsl(parsed.query, keep_blank_values=True)
        }
    )
    return {"url": safe, "query_keys": query_keys}


def sanitize_control(control: dict[str, Any]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key in (
        "tag",
        "type",
        "id",
        "name",
        "role",
        "autocomplete",
        "placeholder",
        "aria_label",
        "method",
        "text",
    ):
        result[key] = sanitize_text(control.get(key), 160)
    for key in ("action", "href"):
        value = control.get(key)
        result[key] = sanitize_url(value) if value else None
    return result


class Recorder:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self.handle = path.open("x", encoding="utf-8", buffering=1)
        self.sequence = 0
        self.closed = False

    def write(self, event: str, **data: Any) -> None:
        if self.closed:
            return
        self.sequence += 1
        record = {
            "seq": self.sequence,
            "captured_at": time.time(),
            "event": event,
            **data,
        }
        self.handle.write(json.dumps(record, ensure_ascii=False) + "\n")

    def close(self) -> None:
        if not self.closed:
            self.closed = True
            self.handle.close()


async def run_capture(
    output: Path,
    profile_dir: Path,
    *,
    timeout_s: float,
) -> None:
    if async_playwright is None:
        raise RuntimeError(
            "Python Playwright is not installed; run `pip install -e .` and "
            "`playwright install chromium` first"
        )
    recorder = Recorder(output)
    context: BrowserContext | None = None
    page_ids: dict[int, str] = {}
    last_dom_hash: dict[str, str] = {}
    stop_event = asyncio.Event()

    def page_id(page: Page) -> str:
        key = id(page)
        if key not in page_ids:
            page_ids[key] = f"page-{len(page_ids) + 1}"
        return page_ids[key]

    def record_navigation(frame: Any) -> None:
        page = frame.page
        recorder.write(
            "navigation",
            page=page_id(page),
            main_frame=frame == page.main_frame,
            **sanitize_url(frame.url),
        )

    def attach_page(page: Page) -> None:
        identifier = page_id(page)
        recorder.write("page_opened", page=identifier, **sanitize_url(page.url))
        page.on("framenavigated", record_navigation)
        page.on(
            "close",
            lambda _page=None: recorder.write("page_closed", page=identifier),
        )

    def record_request(request: Any) -> None:
        if request.resource_type not in NETWORK_TYPES:
            return
        recorder.write(
            "request",
            method=sanitize_text(request.method, 16),
            resource_type=request.resource_type,
            **sanitize_url(request.url),
        )

    def record_response(response: Any) -> None:
        request = response.request
        if request.resource_type not in NETWORK_TYPES:
            return
        recorder.write(
            "response",
            method=sanitize_text(request.method, 16),
            resource_type=request.resource_type,
            status=int(response.status),
            **sanitize_url(response.url),
        )

    async def poll_dom() -> None:
        while not stop_event.is_set():
            if context is None:
                await asyncio.sleep(0.25)
                continue
            for page in list(context.pages):
                if page.is_closed():
                    continue
                identifier = page_id(page)
                try:
                    snapshot = await page.evaluate(DOM_DISCOVERY_JS)
                except Exception:  # Cross-navigation races are expected.
                    continue
                safe_snapshot = {
                    "title": sanitize_text(snapshot.get("title"), 160),
                    "controls": [
                        sanitize_control(item)
                        for item in snapshot.get("controls", [])
                        if isinstance(item, dict)
                    ],
                }
                digest = hashlib.sha256(
                    json.dumps(safe_snapshot, sort_keys=True).encode("utf-8")
                ).hexdigest()
                if last_dom_hash.get(identifier) != digest:
                    last_dom_hash[identifier] = digest
                    recorder.write(
                        "dom_controls",
                        page=identifier,
                        location=sanitize_url(page.url),
                        **safe_snapshot,
                    )
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=0.5)
            except asyncio.TimeoutError:
                pass

    async def wait_for_user() -> None:
        prompt = (
            "\n请在浏览器中完成一次 Devin -> GitHub 登录。成功回到 Devin 后，"
            "回到这里按 Enter 停止抓包。\n"
        )
        print(prompt, flush=True)
        if os.name == "nt":
            # A blocking input() worker can keep Python alive after a timeout.
            # Console polling lets timeout/cancellation terminate cleanly.
            import msvcrt

            while not stop_event.is_set():
                if msvcrt.kbhit():
                    if msvcrt.getwch() in {"\r", "\n"}:
                        stop_event.set()
                        return
                await asyncio.sleep(0.1)
            return

        loop = asyncio.get_running_loop()
        try:
            loop.add_reader(sys.stdin.fileno(), stop_event.set)
        except (AttributeError, NotImplementedError, OSError):
            await stop_event.wait()
            return
        try:
            await stop_event.wait()
        finally:
            loop.remove_reader(sys.stdin.fileno())

    recorder.write(
        "capture_started",
        format="devin-login-discovery-v1",
        start_url=sanitize_url(START_URL),
        guarantees={
            "headers": False,
            "bodies": False,
            "input_values": False,
            "cookies_or_storage": False,
            "query_values": False,
        },
    )
    try:
        async with async_playwright() as playwright:
            profile_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            context = await playwright.chromium.launch_persistent_context(
                str(profile_dir), headless=False, viewport=None
            )
            context.on("page", attach_page)
            context.on("request", record_request)
            context.on("response", record_response)
            for existing in list(context.pages):
                attach_page(existing)
            page = context.pages[0] if context.pages else await context.new_page()
            poll_task = asyncio.create_task(poll_dom())
            user_task = asyncio.create_task(wait_for_user())
            try:
                await page.goto(START_URL, wait_until="domcontentloaded")
                if timeout_s > 0:
                    try:
                        await asyncio.wait_for(stop_event.wait(), timeout=timeout_s)
                    except asyncio.TimeoutError:
                        recorder.write("capture_timeout", timeout_s=timeout_s)
                        stop_event.set()
                else:
                    await stop_event.wait()
            finally:
                stop_event.set()
                user_task.cancel()
                await asyncio.gather(user_task, return_exceptions=True)
                await asyncio.gather(poll_task, return_exceptions=True)
                recorder.write(
                    "capture_finished",
                    pages=len(page_ids),
                    records=recorder.sequence + 1,
                )
                await context.close()
    finally:
        recorder.close()

    print(f"\n安全登录抓包已保存：{output.resolve()}")
    print("该文件不含输入值、请求正文、请求头、Cookie 或查询参数值。")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Capture sanitized Devin/GitHub login metadata in visible Chromium."
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=Path(__file__).with_name("devin_login_capture.jsonl"),
        help="Output JSONL path (must not already exist).",
    )
    parser.add_argument(
        "--profile-dir",
        type=Path,
        default=Path.home()
        / ".freeapi"
        / "profiles"
        / "devin-login-capture",
        help="Dedicated persistent Chromium profile for this discovery run.",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=900.0,
        help="Maximum capture seconds; 0 waits indefinitely (default: 900).",
    )
    args = parser.parse_args()
    if args.out.exists():
        parser.error(
            f"output already exists: {args.out}; move/delete it or choose --out"
        )
    if args.timeout < 0:
        parser.error("--timeout must be >= 0")
    asyncio.run(
        run_capture(args.out, args.profile_dir, timeout_s=args.timeout)
    )


if __name__ == "__main__":
    main()
