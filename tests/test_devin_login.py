from __future__ import annotations

import asyncio

from freeapi.devin_login import (
    DEVIN_LOGIN_URL,
    GITHUB_AUTHORIZE_SELECTORS,
    GITHUB_TOTP_SELECTORS,
    GITHUB_USERNAME_SELECTORS,
    _human_reason,
    _is_devin_authenticated_url,
    _is_github_totp_url,
    _submit_totp_code,
)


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
