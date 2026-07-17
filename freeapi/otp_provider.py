from __future__ import annotations

import asyncio
import json
import re
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from . import __version__
from .credentials import CredentialError, normalize_totp_secret

ALLOWED_OTP_HOST = "kloping.top"
ALLOWED_OTP_PATH = "/api/2fa0"


class OTPProviderError(CredentialError):
    """A safe diagnostic for an external OTP provider failure."""


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        return None


def validate_otp_provider_url(value: str) -> str:
    url = value.strip()
    try:
        parsed = urlsplit(url)
    except ValueError as error:
        raise OTPProviderError("OTP provider URL is invalid") from error
    if parsed.scheme.lower() != "https":
        raise OTPProviderError("OTP provider URL must use HTTPS")
    if parsed.username or parsed.password:
        raise OTPProviderError("OTP provider URL must not contain user information")
    if (parsed.hostname or "").lower() != ALLOWED_OTP_HOST:
        raise OTPProviderError(f"OTP provider host must be {ALLOWED_OTP_HOST}")
    try:
        port = parsed.port
    except ValueError as error:
        raise OTPProviderError("OTP provider URL port is invalid") from error
    if port not in (None, 443):
        raise OTPProviderError("OTP provider URL may only use HTTPS port 443")
    if parsed.path.rstrip("/") != ALLOWED_OTP_PATH:
        raise OTPProviderError(f"OTP provider path must be {ALLOWED_OTP_PATH}")
    if parsed.fragment:
        raise OTPProviderError("OTP provider URL must not contain a fragment")
    query = parse_qs(parsed.query, keep_blank_values=True)
    if set(query) != {"secret"} or len(query["secret"]) != 1:
        raise OTPProviderError("OTP provider URL must contain exactly one secret parameter")
    try:
        normalize_totp_secret(query["secret"][0])
    except CredentialError as error:
        raise OTPProviderError("OTP provider secret is not valid Base32") from error
    return url


def parse_otp_provider_response(value: bytes) -> str:
    if len(value) > 1024:
        raise OTPProviderError("OTP provider response is too large")
    try:
        payload = json.loads(value.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise OTPProviderError("OTP provider did not return valid JSON") from error
    code = str(payload.get("code") or "") if isinstance(payload, dict) else ""
    if not re.fullmatch(r"\d{6}", code):
        raise OTPProviderError("OTP provider response does not contain a six-digit code")
    return code


def _fetch_otp_code(url: str, timeout_s: float) -> str:
    safe_url = validate_otp_provider_url(url)
    request = Request(
        safe_url,
        headers={"Accept": "application/json", "User-Agent": f"freeAPI/{__version__}"},
        method="GET",
    )
    opener = build_opener(_NoRedirect())
    try:
        with opener.open(request, timeout=timeout_s) as response:
            if response.getcode() != 200:
                raise OTPProviderError(
                    f"OTP provider returned HTTP {response.getcode()}"
                )
            content_type = str(response.headers.get("Content-Type") or "").lower()
            if "application/json" not in content_type:
                raise OTPProviderError("OTP provider did not return application/json")
            data = response.read(1025)
    except HTTPError as error:
        raise OTPProviderError(f"OTP provider returned HTTP {error.code}") from error
    except URLError as error:
        raise OTPProviderError("OTP provider request failed") from error
    except TimeoutError as error:
        raise OTPProviderError("OTP provider request timed out") from error
    return parse_otp_provider_response(data)


async def fetch_otp_code(url: str, *, timeout_s: float = 8.0) -> str:
    return await asyncio.to_thread(_fetch_otp_code, url, timeout_s)
