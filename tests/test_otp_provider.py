from __future__ import annotations

import pytest

from freeapi.otp_provider import (
    OTPProviderError,
    parse_otp_provider_response,
    validate_otp_provider_url,
)

TEST_SECRET = "JBSWY3DPEHPK3PXP"


def test_validate_supported_otp_provider_url() -> None:
    url = f"https://kloping.top/api/2fa0?secret={TEST_SECRET}"
    assert validate_otp_provider_url(url) == url


@pytest.mark.parametrize(
    "url",
    [
        f"http://kloping.top/api/2fa0?secret={TEST_SECRET}",
        f"https://example.com/api/2fa0?secret={TEST_SECRET}",
        f"https://kloping.top/other?secret={TEST_SECRET}",
        f"https://kloping.top:444/api/2fa0?secret={TEST_SECRET}",
        f"https://user@kloping.top/api/2fa0?secret={TEST_SECRET}",
        "https://kloping.top/api/2fa0?secret=invalid-01",
    ],
)
def test_rejects_unsafe_or_invalid_otp_provider_urls(url: str) -> None:
    with pytest.raises(OTPProviderError) as captured:
        validate_otp_provider_url(url)
    assert TEST_SECRET not in str(captured.value)


def test_parse_otp_provider_response() -> None:
    assert parse_otp_provider_response(b'{"code":"123456"}') == "123456"
    with pytest.raises(OTPProviderError):
        parse_otp_provider_response(b'{"code":"12345"}')
    with pytest.raises(OTPProviderError):
        parse_otp_provider_response(b"not-json")
