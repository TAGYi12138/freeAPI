from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from urllib.parse import urlsplit

from playwright.async_api import Locator, Page

from .credentials import DevinCredentials, generate_totp
from .otp_provider import fetch_otp_code

StatusCallback = Callable[[str, str, bool], None]

DEVIN_LOGIN_URL = "https://app.devin.ai/login"

DEVIN_EMAIL_SELECTORS = (
    'input[type="email"]',
    'input[autocomplete="email"]',
    'input[placeholder="Email address" i]',
)
DEVIN_PASSWORD_SELECTORS = (
    'input[type="password"]',
    'input[autocomplete="current-password"]',
    'input[placeholder="Password" i]',
)
DEVIN_SUBMIT_SELECTORS = (
    'button[type="submit"]',
    'input[type="submit"]',
)
DEVIN_EMAIL_CODE_SELECTORS = (
    'input[autocomplete="one-time-code"]',
    'input[placeholder*="code" i]',
)
DEVIN_LOGIN_SELECTORS = (
    'button:has-text("Continue with GitHub")',
    'a:has-text("Continue with GitHub")',
    'button:has-text("Sign in with GitHub")',
    'a:has-text("Sign in with GitHub")',
    'button:has-text("Log in with GitHub")',
    'a:has-text("Log in with GitHub")',
)
GITHUB_USERNAME_SELECTORS = (
    'input[name="login"]',
    'input#login_field',
    'input[autocomplete="username"]',
)
GITHUB_PASSWORD_SELECTORS = (
    'input[name="password"]',
    'input#password',
    'input[autocomplete="current-password"]',
)
GITHUB_TOTP_SELECTORS = (
    'input[name="app_otp"]',
    'input#app_totp',
    'input[autocomplete="one-time-code"]',
    'input[name="otp"]',
)
GITHUB_SUBMIT_SELECTORS = (
    'input[type="submit"][value="Sign in"]',
    'button[type="submit"]:has-text("Sign in")',
    'button[type="submit"]:has-text("Continue")',
    'input[type="submit"]',
    'button[type="submit"]',
)
GITHUB_AUTHORIZE_SELECTORS = (
    'button[name="authorize"]',
    'input[name="authorize"]',
    'button:has-text("Authorize")',
    'input[type="submit"][value*="Authorize" i]',
    'form[action*="/login/oauth/authorize"] button:has-text("Continue")',
    'form[action*="/login/oauth/authorize"] input[type="submit"]',
)


async def _first_visible(page: Page, selectors: tuple[str, ...]) -> Locator | None:
    for selector in selectors:
        try:
            locator = page.locator(selector).first
            if await locator.count() and await locator.is_visible(timeout=300):
                return locator
        except Exception:  # noqa: BLE001
            continue
    return None


async def _body_text(page: Page) -> str:
    try:
        return (await page.locator("body").inner_text(timeout=1000)).lower()
    except Exception:  # noqa: BLE001
        return ""


def _active_page(pages: list[Page], host: str) -> Page | None:
    matches = [page for page in pages if not page.is_closed() and host in page.url.lower()]
    return matches[-1] if matches else None


def _human_reason(
    body: str,
    *,
    has_credentials_form: bool = False,
    has_totp_form: bool = False,
) -> str:
    body = body.lower()
    # These are actual blocking challenges even if a stale form remains in
    # the DOM. They must always be handed back to the account owner.
    blocking_reasons = (
        ("captcha", "GitHub 要求完成 CAPTCHA，请在浏览器中操作"),
        ("verify your device", "GitHub 要求验证新设备，请在浏览器中操作"),
        ("check your email", "GitHub 已发送邮件验证码，请在浏览器中操作"),
        ("github mobile", "GitHub 要求在 GitHub Mobile 中确认"),
        ("single sign-on", "组织要求 SSO，请在浏览器中完成"),
        ("saml", "组织要求 SAML SSO，请在浏览器中完成"),
    )
    for marker, message in blocking_reasons:
        if marker in body:
            return message

    # GitHub's normal password page advertises an optional "Sign in with a
    # passkey" button, and the normal TOTP page advertises recovery methods.
    # Those words are not challenges while the standard forms are visible.
    if not has_credentials_form and not has_totp_form:
        for marker, message in (
            ("security key", "GitHub 要求安全密钥或 Passkey，请在浏览器中操作"),
            ("passkey", "GitHub 要求 Passkey，请在浏览器中操作"),
            ("recovery code", "GitHub 要求恢复码，请在浏览器中完成"),
        ):
            if marker in body:
                return message
    return ""


def _url_parts(value: str) -> tuple[str, str]:
    try:
        parsed = urlsplit(value)
    except ValueError:
        return "", ""
    return (parsed.hostname or "").lower(), parsed.path.rstrip("/") or "/"


def _is_devin_authenticated_url(value: str) -> bool:
    host, path = _url_parts(value)
    if host != "app.devin.ai":
        return False
    return not (
        path == "/login"
        or path.startswith("/auth/")
        or path.startswith("/signup")
    )


def _is_github_totp_url(value: str) -> bool:
    host, path = _url_parts(value)
    return host == "github.com" and path.startswith("/sessions/two-factor")


async def _submit_totp_code(page: Page, totp_input: Locator, code: str) -> None:
    """Submit a TOTP without turning a successful navigation into a failure.

    GitHub may submit while the code is filled, the user may click Verify at
    the same time, or Playwright may still be waiting on the old locator while
    the page has already reached Devin's callback. Locator errors are only real
    failures while the browser is still on the GitHub TOTP route.
    """

    try:
        await totp_input.fill(code, timeout=5000)
        if not _is_github_totp_url(page.url):
            return
        submit = await _first_visible(page, GITHUB_SUBMIT_SELECTORS)
        if not _is_github_totp_url(page.url):
            return
        if submit is not None:
            await submit.click(timeout=5000)
        else:
            await totp_input.press("Enter", timeout=5000)
    except Exception:
        if _is_github_totp_url(page.url):
            raise


async def run_assisted_login(
    browser: object,
    adapter: object,
    credentials: DevinCredentials | None,
    update: StatusCallback,
    cancel_event: asyncio.Event,
    *,
    timeout_s: float = 300.0,
) -> str:
    """Assist Devin's email/password flow, with GitHub OAuth as a fallback.

    Direct Devin login is a two-step form on ``/auth/login``: email first,
    password second. This intentionally submits each secret at most once. It
    stops at email-code, anti-bot, passkey, device-verification and SSO
    challenges, leaving the visible browser open for the account owner.
    """

    update("opening_devin", "正在打开 Devin 登录页", False)
    await browser.start()
    page = await browser.page()
    host, _path = _url_parts(page.url)
    if host == "app.devin.ai":
        readiness = await adapter.inspect_readiness(page)
        if readiness == "ready" and _is_devin_authenticated_url(page.url):
            browser.adopt(page)
            update("authenticated", "Devin 已处于登录状态", False)
            return "authenticated"
    if host != "github.com":
        # The captured production flow is /login -> /auth/login. Starting at
        # the app root can redirect logged-out users to the public devin.ai
        # marketing site, where there is no stable OAuth selector.
        await page.goto(DEVIN_LOGIN_URL, wait_until="domcontentloaded")
    browser.adopt(page)
    deadline = time.monotonic() + max(30.0, timeout_s)
    devin_email_submitted_at = 0.0
    devin_password_submitted_at = 0.0
    github_username_submitted = False
    github_password_submitted = False
    totp_submitted = False
    authorize_submitted = False
    waiting_message = ""

    while time.monotonic() < deadline:
        if cancel_event.is_set():
            update("cancelled", "登录任务已取消，浏览器保持打开", False)
            return "cancelled"

        pages = list(browser.pages)
        devin_page = _active_page(pages, "app.devin.ai")
        github_page = _active_page(pages, "github.com")

        if devin_page is not None:
            body = await _body_text(devin_page)
            login_marker = any(
                marker in body
                for marker in (
                    "sign in",
                    "log in",
                    "登录",
                    "continue with github",
                    "sign in with github",
                    "email address",
                )
            )
            if (
                not login_marker
                and len(body.strip()) > 20
                and _is_devin_authenticated_url(devin_page.url)
            ):
                readiness = await adapter.inspect_readiness(devin_page)
                if readiness == "ready":
                    browser.adopt(devin_page)
                    update("authenticated", "Devin 登录成功，登录态已保存在独立 Profile", False)
                    return "authenticated"

            email_input = await _first_visible(devin_page, DEVIN_EMAIL_SELECTORS)
            password_input = await _first_visible(
                devin_page, DEVIN_PASSWORD_SELECTORS
            )
            email_code_input = await _first_visible(
                devin_page, DEVIN_EMAIL_CODE_SELECTORS
            )

            if email_code_input is not None:
                waiting_message = "Devin 要求邮箱验证码，请在浏览器中输入"
                update("waiting_human", waiting_message, True)
            elif email_input is not None and not devin_email_submitted_at:
                if credentials is None or not credentials.username:
                    waiting_message = "请在浏览器中输入 Devin 登录邮箱"
                    update("waiting_human", waiting_message, True)
                else:
                    update("submitting_email", "正在填写 Devin 登录邮箱", False)
                    await email_input.fill(credentials.username)
                    submit = await _first_visible(devin_page, DEVIN_SUBMIT_SELECTORS)
                    if submit is not None:
                        await submit.click(timeout=3000)
                        devin_email_submitted_at = time.monotonic()
                        update(
                            "waiting_password",
                            "登录邮箱已提交，正在等待 Devin 密码页",
                            False,
                        )
                        await asyncio.sleep(1.0)
            elif password_input is not None and not devin_password_submitted_at:
                if credentials is None or not credentials.password:
                    waiting_message = "请在浏览器中输入 Devin 密码"
                    update("waiting_human", waiting_message, True)
                else:
                    update(
                        "submitting_credentials",
                        "正在提交 Devin 登录信息",
                        False,
                    )
                    await password_input.fill(credentials.password)
                    submit = await _first_visible(devin_page, DEVIN_SUBMIT_SELECTORS)
                    if submit is not None:
                        await submit.click(timeout=3000)
                        devin_password_submitted_at = time.monotonic()
                        update(
                            "waiting_callback",
                            "登录信息已提交，正在等待 Devin 完成登录",
                            False,
                        )
                        await asyncio.sleep(1.5)
            elif (
                email_input is not None
                and devin_email_submitted_at
                and time.monotonic() - devin_email_submitted_at > 3.0
            ):
                waiting_message = "Devin 未接受登录邮箱，请在浏览器中检查或人工继续"
                update("waiting_human", waiting_message, True)
            elif (
                password_input is not None
                and devin_password_submitted_at
                and time.monotonic() - devin_password_submitted_at > 3.0
            ):
                # Never retry a password automatically: repeated failures can
                # trigger account lockout or an anti-bot challenge.
                waiting_message = "Devin 未接受登录信息，请在浏览器中检查或人工继续"
                update("waiting_human", waiting_message, True)

            # Older accounts may still expose GitHub OAuth. Keep it as a
            # compatibility fallback, but never choose it while the direct
            # Devin credential form is visible.
            if email_input is None and password_input is None:
                login_button = await _first_visible(
                    devin_page, DEVIN_LOGIN_SELECTORS
                )
                if login_button is not None and github_page is None:
                    update("opening_github", "正在跳转 GitHub OAuth", False)
                    try:
                        await login_button.click(timeout=3000)
                    except Exception:  # noqa: BLE001
                        pass

        if github_page is not None:
            body = await _body_text(github_page)
            username_input = await _first_visible(
                github_page, GITHUB_USERNAME_SELECTORS
            )
            password_input = await _first_visible(
                github_page, GITHUB_PASSWORD_SELECTORS
            )
            totp_input = await _first_visible(github_page, GITHUB_TOTP_SELECTORS)
            human_reason = _human_reason(
                body,
                has_credentials_form=(
                    username_input is not None or password_input is not None
                ),
                has_totp_form=totp_input is not None,
            )
            if human_reason:
                waiting_message = human_reason
                update("waiting_human", human_reason, True)
                # Do not interact with security challenges. The visible page is
                # intentionally handed to the account owner until it changes.
                await asyncio.sleep(0.75)
                continue

            if username_input is not None and not github_username_submitted:
                if credentials is None or not credentials.username:
                    waiting_message = "请在浏览器中输入 GitHub 账号"
                    update("waiting_human", waiting_message, True)
                else:
                    update("submitting_credentials", "正在填写 GitHub 账号", False)
                    await username_input.fill(credentials.username)
                    github_username_submitted = True

            if password_input is not None and not github_password_submitted:
                if credentials is None or not credentials.password:
                    waiting_message = "请在浏览器中输入 GitHub 密码"
                    update("waiting_human", waiting_message, True)
                else:
                    update("submitting_credentials", "正在提交 GitHub 登录信息", False)
                    await password_input.fill(credentials.password)
                    submit = await _first_visible(github_page, GITHUB_SUBMIT_SELECTORS)
                    if submit is not None:
                        await submit.click(timeout=3000)
                        github_password_submitted = True
                        await asyncio.sleep(1.5)

            # GitHub may ask for the username and password on separate screens.
            if (
                username_input is not None
                and github_username_submitted
                and password_input is None
                and not github_password_submitted
            ):
                submit = await _first_visible(github_page, GITHUB_SUBMIT_SELECTORS)
                if submit is not None:
                    await submit.click(timeout=3000)
                    await asyncio.sleep(1.0)

            if totp_input is not None and not totp_submitted:
                if credentials is None or not (
                    credentials.totp_secret or credentials.otp_url
                ):
                    waiting_message = "请在浏览器中输入 GitHub 动态验证码"
                    update("waiting_human", waiting_message, True)
                else:
                    if credentials.otp_url:
                        update(
                            "fetching_totp",
                            "正在从已配置的第三方服务获取动态验证码",
                            False,
                        )
                        code = await fetch_otp_code(credentials.otp_url)
                    else:
                        update(
                            "submitting_totp",
                            "正在本地生成并提交 TOTP 动态验证码",
                            False,
                        )
                        code = generate_totp(credentials.totp_secret)
                    await _submit_totp_code(github_page, totp_input, code)
                    totp_submitted = True
                    update(
                        "waiting_callback",
                        "动态验证码已提交，正在等待 Devin 完成 OAuth 登录",
                        False,
                    )
                    await asyncio.sleep(1.5)

            elif totp_input is not None and totp_submitted and _is_github_totp_url(
                github_page.url
            ):
                waiting_message = "GitHub 未接受动态验证码，请在浏览器中人工继续"
                update("waiting_human", waiting_message, True)

            github_host, github_path = _url_parts(github_page.url)
            authorize = (
                await _first_visible(github_page, GITHUB_AUTHORIZE_SELECTORS)
                if github_host == "github.com"
                and github_path == "/login/oauth/authorize"
                else None
            )
            if (
                authorize is not None
                and not authorize_submitted
            ):
                update("authorizing", "正在确认 GitHub 对 Devin 的 OAuth 授权", False)
                await authorize.click(timeout=3000)
                authorize_submitted = True
                await asyncio.sleep(1.5)

            remaining_password = (
                await _first_visible(github_page, GITHUB_PASSWORD_SELECTORS)
                if github_password_submitted
                else None
            )
            if remaining_password is not None:
                # Never retry a password automatically: repeated failures can
                # trigger GitHub account lockout and obscure a CAPTCHA.
                waiting_message = "GitHub 未接受登录信息，请在浏览器中检查或人工继续"
                update("waiting_human", waiting_message, True)

        if github_page is None and devin_page is None:
            waiting_message = "登录页已关闭，请重新开始登录"
            update("waiting_human", waiting_message, True)

        await asyncio.sleep(0.75)

    message = waiting_message or "登录等待超时，请在浏览器中完成验证后重新检测"
    update("human_action_required", message, True)
    return "human_action_required"
