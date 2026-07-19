"""Measure how long a captured Devin web authorization remains usable.

The visible browser is used only to observe one signed-in authorization and
cookie snapshot. It is then closed. Subsequent probes use Playwright's HTTP
request client, which does not launch Chromium.

The JSONL output never contains the authorization, cookies, response bodies,
headers, organization ID, user ID, email, or account password.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import json
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from playwright.async_api import Playwright, async_playwright

from freeapi.adapters.devin import DEVIN_HOOK_JS, DEVIN_URL


CHECK_URL = "https://app.devin.ai/api/users/current-membership"


def _decode_segment(value: str) -> dict[str, Any] | None:
    try:
        padded = value + "=" * ((4 - len(value) % 4) % 4)
        decoded = base64.urlsafe_b64decode(padded.encode("ascii"))
        payload = json.loads(decoded.decode("utf-8"))
        return payload if isinstance(payload, dict) else None
    except Exception:
        return None


def token_metadata(authorization: str, captured_at: float) -> dict[str, Any]:
    """Return expiry-related metadata without returning any token material."""

    raw = authorization.strip()
    token = raw.split(None, 1)[1] if " " in raw else raw
    result: dict[str, Any] = {
        "scheme": raw.split(None, 1)[0] if " " in raw else "unspecified",
        "format": "opaque",
        "sha256": hashlib.sha256(token.encode("utf-8")).hexdigest(),
    }
    parts = token.split(".")
    if len(parts) != 3:
        return result
    header = _decode_segment(parts[0]) or {}
    payload = _decode_segment(parts[1])
    if payload is None:
        return result
    result["format"] = "jwt"
    if isinstance(header.get("alg"), str):
        result["algorithm"] = header["alg"]
    for name in ("iat", "nbf", "exp"):
        value = payload.get(name)
        if isinstance(value, (int, float)):
            result[name] = float(value)
    issued = result.get("iat")
    expires = result.get("exp")
    if isinstance(issued, float) and isinstance(expires, float):
        result["declared_lifetime_s"] = max(0.0, expires - issued)
    if isinstance(expires, float):
        result["remaining_at_capture_s"] = expires - captured_at
        result["expires_at_utc"] = datetime.fromtimestamp(
            expires, tz=timezone.utc
        ).isoformat()
    return result


class Recorder:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self._handle = path.open("x", encoding="utf-8", buffering=1)

    def write(self, event: str, **values: Any) -> None:
        record = {"event": event, "recorded_at": time.time(), **values}
        self._handle.write(json.dumps(record, ensure_ascii=False) + "\n")

    def close(self) -> None:
        self._handle.close()


async def capture_snapshot(
    playwright: Playwright,
    profile_dir: Path,
    *,
    login_timeout_s: float,
) -> tuple[str, str, list[dict[str, Any]]]:
    context = await playwright.chromium.launch_persistent_context(
        str(profile_dir), headless=False, viewport=None
    )
    try:
        pages = [page for page in context.pages if not page.is_closed()]
        page = pages[0] if pages else await context.new_page()
        await page.add_init_script(f"({DEVIN_HOOK_JS})()")
        await page.goto(DEVIN_URL, wait_until="domcontentloaded")
        await page.evaluate(DEVIN_HOOK_JS)
        await page.reload(wait_until="domcontentloaded")
        print(
            "请确认窗口中的 Devin 已登录；脚本捕获认证元数据后会自动关闭浏览器。",
            flush=True,
        )
        deadline = time.monotonic() + login_timeout_s
        while time.monotonic() < deadline:
            try:
                state = await page.evaluate(
                    """() => {
                      const s = window.__freeapiDevin || {};
                      return {auth: String(s.auth || ''), org: String(s.orgId || '')};
                    }"""
                )
            except Exception:
                await asyncio.sleep(0.5)
                continue
            if state.get("auth") and state.get("org"):
                cookies = await context.cookies("https://app.devin.ai")
                return str(state["auth"]), str(state["org"]), cookies
            await asyncio.sleep(0.5)
        raise RuntimeError(
            "timed out before Devin authorization was observed; complete login and retry"
        )
    finally:
        await context.close()


async def http_status(
    playwright: Playwright,
    authorization: str,
    org_id: str,
    cookies: list[dict[str, Any]],
) -> tuple[int, int]:
    headers = {
        "Authorization": authorization,
        "x-cog-org-id": org_id,
    }

    async def request_status(with_cookies: bool) -> int:
        options: dict[str, Any] = {"extra_http_headers": headers}
        if with_cookies:
            options["storage_state"] = {"cookies": cookies, "origins": []}
        request = await playwright.request.new_context(**options)
        try:
            response = await request.get(CHECK_URL, timeout=30_000)
            try:
                return int(response.status)
            finally:
                await response.dispose()
        finally:
            await request.dispose()

    return await request_status(False), await request_status(True)


async def run(args: argparse.Namespace) -> None:
    recorder = Recorder(args.out)
    captured_at = time.time()
    try:
        async with async_playwright() as playwright:
            authorization, org_id, cookies = await capture_snapshot(
                playwright,
                args.profile_dir,
                login_timeout_s=args.login_timeout,
            )
            captured_at = time.time()
            metadata = token_metadata(authorization, captured_at)
            recorder.write(
                "captured",
                token=metadata,
                cookie_count=len(cookies),
                guarantees={
                    "authorization_recorded": False,
                    "cookies_recorded": False,
                    "response_bodies_recorded": False,
                    "response_headers_recorded": False,
                    "organization_id_recorded": False,
                },
            )
            print(json.dumps(metadata, ensure_ascii=False, indent=2), flush=True)
            print("浏览器已关闭；开始无浏览器探测。", flush=True)

            deadline = time.monotonic() + args.max_hours * 3600
            sequence = 0
            last_pair: tuple[int, int] | None = None
            while time.monotonic() < deadline:
                sequence += 1
                try:
                    bearer_status, session_status = await http_status(
                        playwright, authorization, org_id, cookies
                    )
                    last_pair = (bearer_status, session_status)
                    recorder.write(
                        "probe",
                        sequence=sequence,
                        elapsed_s=time.time() - captured_at,
                        bearer_only_status=bearer_status,
                        bearer_and_initial_cookies_status=session_status,
                    )
                    print(
                        f"probe={sequence} elapsed={int(time.time() - captured_at)}s "
                        f"bearer={bearer_status} bearer+cookies={session_status}",
                        flush=True,
                    )
                    if sequence > 1 and bearer_status == 401 and session_status == 401:
                        recorder.write(
                            "expired",
                            elapsed_s=time.time() - captured_at,
                            last_statuses=list(last_pair),
                        )
                        return
                except Exception as error:  # Network errors are metadata only.
                    recorder.write(
                        "probe_error",
                        sequence=sequence,
                        elapsed_s=time.time() - captured_at,
                        error_type=type(error).__name__,
                    )
                    print(f"probe={sequence} network_error={type(error).__name__}")
                await asyncio.sleep(args.interval)
            recorder.write(
                "timeout",
                elapsed_s=time.time() - captured_at,
                last_statuses=list(last_pair) if last_pair else None,
            )
    finally:
        recorder.close()


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Safely measure a captured Devin web token's lifetime."
    )
    parser.add_argument("--profile-dir", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--interval", type=float, default=300.0)
    parser.add_argument("--max-hours", type=float, default=48.0)
    parser.add_argument("--login-timeout", type=float, default=300.0)
    args = parser.parse_args()
    if args.out.exists():
        parser.error(f"output already exists: {args.out}")
    if args.interval < 10:
        parser.error("--interval must be at least 10 seconds")
    if args.max_hours <= 0 or args.login_timeout <= 0:
        parser.error("--max-hours and --login-timeout must be positive")
    asyncio.run(run(args))


if __name__ == "__main__":
    main()
