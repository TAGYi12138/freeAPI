"""One-message smoke test for browser-captured, browserless transports.

The browser is opened only to read the existing signed-in profile into memory,
then closed before the harmless test message is submitted. Credentials,
cookies, request headers and provider identifiers are never printed or saved.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import time
from pathlib import Path

from playwright.async_api import async_playwright

from freeapi.adapters.deepseek import DeepSeekAdapter
from freeapi.adapters.devin import DevinAdapter


async def run(provider: str, profile_dir: Path, prompt: str) -> None:
    adapter = DevinAdapter() if provider == "devin" else DeepSeekAdapter()
    async with async_playwright() as playwright:
        context = await playwright.chromium.launch_persistent_context(
            str(profile_dir), headless=False, viewport=None
        )
        try:
            pages = [page for page in context.pages if not page.is_closed()]
            page = next(
                (item for item in pages if adapter.url_fragment in item.url),
                pages[0] if pages else await context.new_page(),
            )
            if adapter.url_fragment not in page.url:
                await page.goto(
                    adapter.target_url,
                    wait_until="domcontentloaded",
                    timeout=60_000,
                )
            deadline = time.monotonic() + 60
            while time.monotonic() < deadline:
                readiness = await adapter.inspect_readiness(page)
                if readiness == "ready":
                    break
                if readiness == "login_required":
                    raise RuntimeError(f"{provider} profile requires login")
                await asyncio.sleep(0.5)
            else:
                raise RuntimeError(f"{provider} page did not become ready")
            await adapter.capture_direct_credentials(page)
        finally:
            await context.close()

        submitted = False

        async def on_submitted() -> None:
            nonlocal submitted
            submitted = True

        async def on_delta(_text: str, _channel: str) -> None:
            return

        options = adapter.build_options("", {})
        print(json.dumps({"provider": provider, "browser_closed": True}), flush=True)
        outcome = await asyncio.wait_for(
            adapter.direct_converse(
                prompt,
                on_submitted,
                on_delta,
                asyncio.Event(),
                model_param=options.get("model_param"),
                images=None,
                start_timeout_s=45,
                total_timeout_s=180,
                poll_interval_s=0.5,
            ),
            timeout=210,
        )
        print(
            json.dumps(
                {
                    "provider": provider,
                    "submitted_without_browser": submitted,
                    "completed": bool(outcome.text),
                    "completion_signal": outcome.completion_signal,
                },
                ensure_ascii=False,
            )
        )


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("provider", choices=("devin", "deepseek"))
    parser.add_argument("--profile-dir", type=Path, required=True)
    parser.add_argument("--prompt", default="只回复 OK")
    args = parser.parse_args()
    asyncio.run(run(args.provider, args.profile_dir, args.prompt))


if __name__ == "__main__":
    main()
