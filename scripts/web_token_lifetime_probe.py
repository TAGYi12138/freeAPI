"""Run browserless authentication-lifetime probes for web chat providers.

Each provider browser is opened only long enough to observe one successful,
read-only authenticated GET request and capture its in-memory authorization
snapshot. The browser is then closed. Probe output contains status codes and
hashes only; tokens, cookies, request headers, URLs, query values, response
bodies, and account identifiers are never written or printed.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from playwright.async_api import Playwright, Request, Response, async_playwright

from freeapi.adapters.minimax import MINIMAX_HOOK_JS


SAFE_HINTS = (
    "user",
    "account",
    "profile",
    "member",
    "quota",
    "usage",
    "subscription",
    "setting",
    "config",
    "plan",
    "balance",
    "auth/status",
)
UNSAFE_HINTS = (
    "/completion",
    "/assistant/stream",
    "/message",
    "/sessions",
    "/session/",
    "/conversation",
    "/delete",
    "/create",
    "/upload",
    "/abort",
    "/generate",
)
SAFE_HEADER_NAMES = {
    "accept",
    "authorization",
    "content-type",
    "language",
    "platform",
}


@dataclass(frozen=True)
class Provider:
    name: str
    url: str
    host: str
    profile_dir: Path
    init_script: str = ""


@dataclass
class Candidate:
    url: str
    headers: dict[str, str]
    score: int


@dataclass
class Snapshot:
    provider: Provider
    candidate: Candidate
    authorization: str
    cookies: list[dict[str, Any]]
    captured_at: float


def safe_candidate_path(url: str) -> bool:
    try:
        path = urlsplit(url).path.lower()
    except ValueError:
        return False
    return any(hint in path for hint in SAFE_HINTS) and not any(
        hint in path for hint in UNSAFE_HINTS
    )


def safe_headers(headers: dict[str, str]) -> dict[str, str]:
    result = {}
    for raw_name, value in headers.items():
        name = raw_name.lower()
        if (
            name in SAFE_HEADER_NAMES
            or name.startswith("x-")
            or name.startswith("app-")
            or name.startswith("device-")
        ) and name not in {"x-forwarded-for", "x-real-ip"}:
            result[name] = value
    return result


def candidate_score(url: str, headers: dict[str, str]) -> int:
    path = urlsplit(url).path.lower()
    score = 50 if headers.get("authorization") else 0
    score += sum(8 for hint in SAFE_HINTS if hint in path)
    score += 5 if not urlsplit(url).query else 0
    return score


def auth_fingerprint(authorization: str) -> str | None:
    if not authorization:
        return None
    return hashlib.sha256(authorization.encode("utf-8")).hexdigest()


def jwt_timing(authorization: str) -> dict[str, int] | None:
    """Return non-secret JWT timing metadata without exposing any claims."""
    token = authorization.removeprefix("Bearer ").strip()
    parts = token.split(".")
    if len(parts) != 3:
        return None
    try:
        payload = parts[1] + "=" * (-len(parts[1]) % 4)
        claims = json.loads(base64.urlsafe_b64decode(payload).decode("utf-8"))
        issued_at = int(claims["iat"])
        expires_at = int(claims["exp"])
    except (KeyError, TypeError, ValueError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return {
        "declared_lifetime_s": max(0, expires_at - issued_at),
        "remaining_at_capture_s": max(0, expires_at - int(time.time())),
    }


class Recorder:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._handle = path.open("x", encoding="utf-8", buffering=1)

    def write(self, event: str, **values: Any) -> None:
        self._handle.write(
            json.dumps(
                {"event": event, "recorded_at": time.time(), **values},
                ensure_ascii=False,
            )
            + "\n"
        )

    def close(self) -> None:
        self._handle.close()


async def _page_authorization(page: Any, provider: str) -> str:
    if provider == "deepseek":
        return str(
            await page.evaluate(
                """() => {
                  try {
                    const raw = localStorage.getItem('userToken');
                    const value = raw ? (JSON.parse(raw) || {}).value : '';
                    return value ? 'Bearer ' + value : '';
                  } catch (e) { return ''; }
                }"""
            )
            or ""
        )
    if provider == "glm":
        return str(
            await page.evaluate(
                """() => {
                  try {
                    const m = document.cookie.match(/(?:^|;\\s*)chatglm_token=([^;]+)/);
                    if (m) return 'Bearer ' + decodeURIComponent(m[1]);
                    for (let i = 0; i < localStorage.length; i++) {
                      const key = localStorage.key(i) || '';
                      if (!/token/i.test(key)) continue;
                      const value = (localStorage.getItem(key) || '').replace(/^\"|\"$/g, '');
                      if (value.split('.').length === 3) return 'Bearer ' + value;
                    }
                  } catch (e) {}
                  return '';
                }"""
            )
            or ""
        )
    if provider == "minimax":
        hooked = str(
            await page.evaluate(
                "() => String((window.__freeapiMinimax || {}).auth || '')"
            )
            or ""
        )
        if hooked:
            return hooked
        return str(
            await page.evaluate(
                """() => {
                  const stores = [localStorage, sessionStorage];
                  for (const store of stores) {
                    for (let i = 0; i < store.length; i++) {
                      const key = store.key(i) || '';
                      if (!/(?:access.?token|auth.?token|id.?token|token)$/i.test(key)) continue;
                      const raw = store.getItem(key) || '';
                      let value = raw;
                      try {
                        const parsed = JSON.parse(raw);
                        value = typeof parsed === 'string' ? parsed :
                          (parsed && (parsed.access_token || parsed.accessToken || parsed.token)) || '';
                      } catch (e) {}
                      value = String(value || '').replace(/^\"|\"$/g, '');
                      if (value.length >= 20) return /^Bearer /i.test(value) ? value : 'Bearer ' + value;
                    }
                  }
                  return '';
                }"""
            )
            or ""
        )
    return ""


async def capture_provider(
    playwright: Playwright,
    provider: Provider,
    *,
    login_timeout_s: float,
) -> Snapshot:
    context = await playwright.chromium.launch_persistent_context(
        str(provider.profile_dir), headless=False, viewport=None
    )
    candidates: dict[str, Candidate] = {}
    pending: set[asyncio.Task[Any]] = set()

    async def inspect_response(response: Response) -> None:
        request: Request = response.request
        if request.method != "GET" or request.resource_type not in {"xhr", "fetch"}:
            return
        try:
            parsed = urlsplit(request.url)
        except ValueError:
            return
        if parsed.hostname != provider.host or response.status < 200 or response.status >= 300:
            return
        if not safe_candidate_path(request.url):
            return
        headers = safe_headers(await request.all_headers())
        candidate = Candidate(
            request.url,
            headers,
            candidate_score(request.url, headers),
        )
        previous = candidates.get(request.url)
        if previous is None or candidate.score > previous.score:
            candidates[request.url] = candidate

    def on_response(response: Response) -> None:
        task = asyncio.create_task(inspect_response(response))
        pending.add(task)
        task.add_done_callback(pending.discard)

    context.on("response", on_response)
    try:
        pages = [page for page in context.pages if not page.is_closed()]
        page = pages[0] if pages else await context.new_page()
        if provider.init_script:
            await page.add_init_script(f"({provider.init_script})()")
        await page.goto(provider.url, wait_until="domcontentloaded")
        if provider.init_script:
            await page.evaluate(provider.init_script)
            await page.reload(wait_until="domcontentloaded")
        print(
            f"[{provider.name}] 请在浏览器中确认登录；捕获成功后窗口会自动关闭。",
            flush=True,
        )
        deadline = time.monotonic() + login_timeout_s
        authorization = ""
        while time.monotonic() < deadline:
            await asyncio.sleep(0.5)
            live_pages = [item for item in context.pages if not item.is_closed()]
            for current_page in reversed(live_pages):
                try:
                    authorization = await _page_authorization(current_page, provider.name)
                except Exception:
                    continue
                if authorization:
                    page = current_page
                    break
            if pending:
                await asyncio.gather(*list(pending), return_exceptions=True)
            if candidates and (
                authorization
                or any(item.headers.get("authorization") for item in candidates.values())
                or provider.name == "minimax"
            ):
                break
        else:
            raise RuntimeError(
                f"{provider.name}: no safe authenticated read-only request was observed"
            )
        ordered = sorted(candidates.values(), key=lambda item: item.score, reverse=True)
        candidate = ordered[0]
        authorization = authorization or candidate.headers.get("authorization", "")
        if not authorization and provider.name != "minimax":
            raise RuntimeError(f"{provider.name}: authorization was not observed")
        cookies = await context.cookies(provider.url)
        return Snapshot(provider, candidate, authorization, cookies, time.time())
    finally:
        await context.close()


async def probe_modes(playwright: Playwright, snapshot: Snapshot) -> dict[str, int]:
    bearer = {"authorization": snapshot.authorization}
    fixed = dict(snapshot.candidate.headers)
    fixed["authorization"] = snapshot.authorization

    async def status(headers: dict[str, str], with_cookies: bool) -> int:
        options: dict[str, Any] = {"extra_http_headers": headers}
        if with_cookies:
            options["storage_state"] = {
                "cookies": snapshot.cookies,
                "origins": [],
            }
        request = await playwright.request.new_context(**options)
        try:
            response = await request.get(snapshot.candidate.url, timeout=30_000)
            try:
                return int(response.status)
            finally:
                await response.dispose()
        finally:
            await request.dispose()

    return {
        "bearer": await status(bearer, False),
        "cookies": await status({}, True),
        "bearer_cookies": await status(bearer, True),
        "captured_headers_cookies": await status(fixed, True),
    }


async def monitor_provider(
    playwright: Playwright,
    recorder: Recorder,
    snapshot: Snapshot,
    *,
    interval_s: float,
    max_hours: float,
) -> None:
    sequence = 0
    baseline_modes: set[str] = set()
    consecutive_expired = 0
    deadline = time.monotonic() + max_hours * 3600
    while time.monotonic() < deadline:
        sequence += 1
        try:
            statuses = await probe_modes(playwright, snapshot)
            if sequence == 1:
                baseline_modes = {
                    name for name, status in statuses.items() if 200 <= status < 300
                }
            accepted = {
                name
                for name in baseline_modes
                if 200 <= statuses.get(name, 0) < 300
            }
            expired = {
                name
                for name in baseline_modes
                if statuses.get(name) in {401, 403}
            }
            consecutive_expired = (
                consecutive_expired + 1
                if baseline_modes and expired == baseline_modes
                else 0
            )
            recorder.write(
                "probe",
                provider=snapshot.provider.name,
                sequence=sequence,
                elapsed_s=time.time() - snapshot.captured_at,
                statuses=statuses,
                accepted_modes=sorted(accepted),
            )
            if sequence == 1 and not baseline_modes:
                recorder.write(
                    "not_directly_probeable",
                    provider=snapshot.provider.name,
                    statuses=statuses,
                    jwt_timing=jwt_timing(snapshot.authorization),
                )
                return
            print(
                f"[{snapshot.provider.name}] probe={sequence} "
                f"elapsed={int(time.time() - snapshot.captured_at)}s {statuses}",
                flush=True,
            )
            if consecutive_expired >= 2:
                recorder.write(
                    "expired",
                    provider=snapshot.provider.name,
                    elapsed_s=time.time() - snapshot.captured_at,
                    baseline_modes=sorted(baseline_modes),
                )
                return
        except Exception as error:
            recorder.write(
                "probe_error",
                provider=snapshot.provider.name,
                sequence=sequence,
                elapsed_s=time.time() - snapshot.captured_at,
                error_type=type(error).__name__,
            )
        await asyncio.sleep(interval_s)
    recorder.write(
        "timeout",
        provider=snapshot.provider.name,
        elapsed_s=time.time() - snapshot.captured_at,
    )


async def run(args: argparse.Namespace) -> None:
    recorder = Recorder(args.out)
    try:
        providers = [
            Provider(
                "deepseek",
                "https://chat.deepseek.com/",
                "chat.deepseek.com",
                args.profile_root / "deepseek",
            ),
            Provider(
                "glm",
                "https://chatglm.cn/main?lang=zh",
                "chatglm.cn",
                args.profile_root / "glm",
            ),
            Provider(
                "minimax",
                "https://agent.minimaxi.com/",
                "agent.minimaxi.com",
                args.profile_root / "minimax",
                MINIMAX_HOOK_JS,
            ),
        ]
        selected = set(args.providers)
        providers = [provider for provider in providers if provider.name in selected]
        async with async_playwright() as playwright:
            snapshots = []
            for provider in providers:
                try:
                    snapshot = await capture_provider(
                        playwright,
                        provider,
                        login_timeout_s=args.login_timeout,
                    )
                    snapshots.append(snapshot)
                    recorder.write(
                        "captured",
                        provider=provider.name,
                        authorization_sha256=auth_fingerprint(snapshot.authorization),
                        cookie_count=len(snapshot.cookies),
                        endpoint_sha256=hashlib.sha256(
                            snapshot.candidate.url.encode("utf-8")
                        ).hexdigest(),
                        captured_header_names=sorted(snapshot.candidate.headers),
                        jwt_timing=jwt_timing(snapshot.authorization),
                        guarantees={
                            "authorization_recorded": False,
                            "cookies_recorded": False,
                            "header_values_recorded": False,
                            "url_recorded": False,
                            "query_values_recorded": False,
                            "response_body_recorded": False,
                        },
                    )
                    print(f"[{provider.name}] 浏览器已关闭，认证快照已捕获。")
                except Exception as error:
                    recorder.write(
                        "capture_failed",
                        provider=provider.name,
                        error_type=type(error).__name__,
                    )
                    print(f"[{provider.name}] 捕获失败：{type(error).__name__}")
            if not snapshots:
                raise RuntimeError("no provider authentication snapshot was captured")
            await asyncio.gather(
                *(
                    monitor_provider(
                        playwright,
                        recorder,
                        snapshot,
                        interval_s=args.interval,
                        max_hours=args.max_hours,
                    )
                    for snapshot in snapshots
                )
            )
    finally:
        recorder.close()


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Safely monitor DeepSeek, GLM and MiniMax web auth lifetime."
    )
    parser.add_argument("--profile-root", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument(
        "--providers",
        nargs="+",
        choices=("deepseek", "glm", "minimax"),
        default=["deepseek", "glm", "minimax"],
    )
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
