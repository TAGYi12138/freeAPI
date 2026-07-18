from __future__ import annotations

import asyncio

from freeapi.devin_login import (
    DEVIN_EMAIL_SELECTORS,
    DEVIN_LOGIN_URL,
    DEVIN_PASSWORD_SELECTORS,
    DEVIN_SUBMIT_SELECTORS,
    GITHUB_AUTHORIZE_SELECTORS,
    GITHUB_TOTP_SELECTORS,
    GITHUB_USERNAME_SELECTORS,
    _human_reason,
    _is_devin_authenticated_url,
    _is_github_totp_url,
    _submit_totp_code,
    run_assisted_login,
)
from freeapi.credentials import DevinCredentials


def test_normal_github_password_page_passkey_offer_is_not_a_challenge() -> None:
    body = "Sign in to GitHub Sign in with a passkey Forgot password?"
    assert _human_reason(body, has_credentials_form=True) == ""


def test_normal_github_totp_page_recovery_offer_is_not_a_challenge() -> None:
    body = "Two-factor authentication Verify More options Use a recovery code"
    assert _human_reason(body, has_totp_form=True) == ""


def test_actual_passkey_or_captcha_challenge_still_requires_human() -> None:
    assert "Passkey" in _human_reason("Sign in with a passkey")
    assert "CAPTCHA" in _human_reason("Please complete this CAPTCHA")


def test_captured_github_form_selectors_are_supported() -> None:
    assert 'input#login_field' in GITHUB_USERNAME_SELECTORS
    assert 'input#app_totp' in GITHUB_TOTP_SELECTORS


def test_captured_direct_devin_form_selectors_are_supported() -> None:
    assert 'input[type="email"]' in DEVIN_EMAIL_SELECTORS
    assert 'input[type="password"]' in DEVIN_PASSWORD_SELECTORS
    assert 'button[type="submit"]' in DEVIN_SUBMIT_SELECTORS


def test_oauth_authorize_selectors_do_not_match_generic_continue_buttons() -> None:
    assert 'button:has-text("Continue")' not in GITHUB_AUTHORIZE_SELECTORS
    assert any("/login/oauth/authorize" in value for value in GITHUB_AUTHORIZE_SELECTORS)


def test_devin_callback_is_not_reported_authenticated_early() -> None:
    assert DEVIN_LOGIN_URL == "https://app.devin.ai/login"
    assert not _is_devin_authenticated_url("https://app.devin.ai/login")
    assert not _is_devin_authenticated_url(
        "https://app.devin.ai/auth/callback?code=redacted&state=redacted"
    )
    assert _is_devin_authenticated_url("https://app.devin.ai/org/example")


def test_totp_route_detection_excludes_devin_callback() -> None:
    assert _is_github_totp_url("https://github.com/sessions/two-factor/app")
    assert not _is_github_totp_url(
        "https://app.devin.ai/auth/callback?code=redacted&state=redacted"
    )


def test_totp_fill_navigation_does_not_press_stale_locator() -> None:
    class FakePage:
        url = "https://github.com/sessions/two-factor/app"

    class FakeInput:
        pressed = False

        async def fill(self, code: str, *, timeout: int) -> None:
            assert code == "123456"
            assert timeout == 5000
            page.url = "https://app.devin.ai/auth/callback?code=redacted"

        async def press(self, key: str, *, timeout: int) -> None:
            self.pressed = True

    page = FakePage()
    locator = FakeInput()
    asyncio.run(_submit_totp_code(page, locator, "123456"))
    assert locator.pressed is False


def test_direct_devin_email_password_flow_reaches_authenticated(monkeypatch) -> None:
    class FakeLocator:
        def __init__(self, page, selector: str) -> None:
            self.page = page
            self.selector = selector

        @property
        def first(self):
            return self

        async def count(self) -> int:
            return int(self._visible())

        async def is_visible(self, *, timeout: int) -> bool:
            return self._visible()

        def _visible(self) -> bool:
            if self.selector == "body":
                return True
            if self.page.stage == "email":
                return self.selector in {'input[type="email"]', 'button[type="submit"]'}
            if self.page.stage == "password":
                return self.selector in {
                    'input[type="password"]',
                    'button[type="submit"]',
                }
            return False

        async def inner_text(self, *, timeout: int) -> str:
            return {
                "email": "Email address Log in",
                "password": "Password Sign in",
                "authenticated": "New session Automations Settings",
            }[self.page.stage]

        async def fill(self, value: str, **_kwargs) -> None:
            self.page.fills.append((self.page.stage, value))

        async def click(self, **_kwargs) -> None:
            if self.page.stage == "email":
                self.page.stage = "password"
            elif self.page.stage == "password":
                self.page.stage = "authenticated"
                self.page.url = "https://app.devin.ai/org/example"

    class FakePage:
        url = "https://app.devin.ai/auth/login"
        stage = "email"

        def __init__(self) -> None:
            self.fills: list[tuple[str, str]] = []

        def locator(self, selector: str) -> FakeLocator:
            return FakeLocator(self, selector)

        def is_closed(self) -> bool:
            return False

        async def goto(self, _url: str, **_kwargs) -> None:
            self.url = "https://app.devin.ai/auth/login"

    class FakeBrowser:
        def __init__(self) -> None:
            self._page = FakePage()
            self.adopted = None

        async def start(self) -> None:
            pass

        async def page(self) -> FakePage:
            return self._page

        @property
        def pages(self) -> list[FakePage]:
            return [self._page]

        def adopt(self, page: FakePage) -> None:
            self.adopted = page

    class FakeAdapter:
        async def inspect_readiness(self, page: FakePage) -> str:
            return "ready" if page.stage == "authenticated" else "login_required"

    async def no_sleep(_seconds: float) -> None:
        pass

    monkeypatch.setattr("freeapi.devin_login.asyncio.sleep", no_sleep)
    browser = FakeBrowser()
    statuses: list[tuple[str, str, bool]] = []
    credentials = DevinCredentials("person@example.com", "secret-password")
    result = asyncio.run(
        run_assisted_login(
            browser,
            FakeAdapter(),
            credentials,
            lambda *args: statuses.append(args),
            asyncio.Event(),
            timeout_s=30,
        )
    )

    assert result == "authenticated"
    assert browser._page.fills == [
        ("email", "person@example.com"),
        ("password", "secret-password"),
    ]
    assert statuses[-1][0] == "authenticated"
    assert "secret-password" not in repr(statuses)
