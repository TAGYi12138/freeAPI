from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Callable

from playwright.async_api import Locator, Page

from .credentials import DevinCredentials, generate_totp

StatusCallback = Callable[[str, str, bool], None]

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
    'button:has-text("Continue")',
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


def _human_reason(body: str) -> str:
    reasons = (
        ("captcha", "GitHub 要求完成 CAPTCHA，请在浏览器中操作"),
        ("verify your device", "GitHub 要求验证新设备，请在浏览器中操作"),
        ("check your email", "GitHub 已发送邮件验证码，请在浏览器中操作"),
        ("security key", "GitHub 要求安全密钥或 Passkey，请在浏览器中操作"),
        ("passkey", "GitHub 要求 Passkey，请在浏览器中操作"),
        ("github mobile", "GitHub 要求在 GitHub Mobile 中确认"),
        ("single sign-on", "组织要求 SSO，请在浏览器中完成"),
        ("saml", "组织要求 SAML SSO，请在浏览器中完成"),
        ("recovery code", "GitHub 要求恢复码，请在浏览器中完成"),
    )
    for marker, message in reasons:
        if marker in body:
            return message
    return ""


async def run_assisted_login(
    browser: object,
    adapter: object,
    credentials: DevinCredentials | None,
    update: StatusCallback,
    cancel_event: asyncio.Event,
    *,
    timeout_s: float = 300.0,
) -> str:
    """Assist the normal Devin -> GitHub OAuth browser flow.

    This intentionally stops at anti-bot, passkey, device-verification and SSO
    challenges. It never attempts to bypass them and leaves the visible browser
    open for the account owner.
    """

    update("opening_devin", "正在打开 Devin 登录页", False)
    await browser.start()
    page = await browser.page()
    if "app.devin.ai" not in page.url.lower():
        await page.goto(adapter.target_url_for({}), wait_until="domcontentloaded")
    browser.adopt(page)
    deadline = time.monotonic() + max(30.0, timeout_s)
    username_submitted = False
    password_submitted = False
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
                )
            )
            if not login_marker and len(body.strip()) > 20:
                readiness = await adapter.inspect_readiness(devin_page)
                if readiness == "ready":
                    browser.adopt(devin_page)
                    update("authenticated", "Devin 登录成功，登录态已保存在独立 Profile", False)
                    return "authenticated"
            login_button = await _first_visible(devin_page, DEVIN_LOGIN_SELECTORS)
            if login_button is not None and github_page is None:
                update("opening_github", "正在跳转 GitHub OAuth", False)
                try:
                    await login_button.click(timeout=3000)
                except Exception:  # noqa: BLE001
                    pass

        if github_page is not None:
            body = await _body_text(github_page)
            human_reason = _human_reason(body)
            if human_reason:
                waiting_message = human_reason
                update("waiting_human", human_reason, True)
                # Do not interact with security challenges. The visible page is
                # intentionally handed to the account owner until it changes.
                await asyncio.sleep(0.75)
                continue

            username_input = await _first_visible(
                github_page, GITHUB_USERNAME_SELECTORS
            )
            password_input = await _first_visible(
                github_page, GITHUB_PASSWORD_SELECTORS
            )
            if username_input is not None and not username_submitted:
                if credentials is None or not credentials.username:
                    waiting_message = "请在浏览器中输入 GitHub 账号"
                    update("waiting_human", waiting_message, True)
                else:
                    update("submitting_credentials", "正在填写 GitHub 账号", False)
                    await username_input.fill(credentials.username)
                    username_submitted = True

            if password_input is not None and not password_submitted:
                if credentials is None or not credentials.password:
                    waiting_message = "请在浏览器中输入 GitHub 密码"
                    update("waiting_human", waiting_message, True)
                else:
                    update("submitting_credentials", "正在提交 GitHub 登录信息", False)
                    await password_input.fill(credentials.password)
                    submit = await _first_visible(github_page, GITHUB_SUBMIT_SELECTORS)
                    if submit is not None:
                        await submit.click(timeout=3000)
                        password_submitted = True
                        await asyncio.sleep(1.5)

            # GitHub may ask for the username and password on separate screens.
            if (
                username_input is not None
                and username_submitted
                and password_input is None
                and not password_submitted
            ):
                submit = await _first_visible(github_page, GITHUB_SUBMIT_SELECTORS)
                if submit is not None:
                    await submit.click(timeout=3000)
                    await asyncio.sleep(1.0)

            totp_input = await _first_visible(github_page, GITHUB_TOTP_SELECTORS)
            if totp_input is not None and not totp_submitted:
                if credentials is None or not credentials.totp_secret:
                    waiting_message = "请在浏览器中输入 GitHub 动态验证码"
                    update("waiting_human", waiting_message, True)
                else:
                    update("submitting_totp", "正在生成并提交 TOTP 动态验证码", False)
                    await totp_input.fill(generate_totp(credentials.totp_secret))
                    submit = await _first_visible(github_page, GITHUB_SUBMIT_SELECTORS)
                    if submit is not None:
                        await submit.click(timeout=3000)
                    else:
                        await totp_input.press("Enter")
                    totp_submitted = True
                    await asyncio.sleep(1.5)

            authorize = await _first_visible(github_page, GITHUB_AUTHORIZE_SELECTORS)
            if (
                authorize is not None
                and not authorize_submitted
                and re.search(r"authoriz|oauth|cognition|devin", body, re.I)
            ):
                update("authorizing", "正在确认 GitHub 对 Devin 的 OAuth 授权", False)
                await authorize.click(timeout=3000)
                authorize_submitted = True
                await asyncio.sleep(1.5)

            if password_submitted and password_input is not None:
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
