from __future__ import annotations

import base64
import importlib.util
import json
from pathlib import Path
import sys
from types import ModuleType


def load_probe_module() -> ModuleType:
    path = Path(__file__).parents[1] / "scripts" / "web_token_lifetime_probe.py"
    spec = importlib.util.spec_from_file_location("web_token_lifetime_probe", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


probe = load_probe_module()


def test_candidate_filter_accepts_only_read_only_account_paths() -> None:
    assert probe.safe_candidate_path("https://example.com/api/users/current")
    assert probe.safe_candidate_path("https://example.com/api/account/profile")
    assert not probe.safe_candidate_path("https://example.com/api/sessions")
    assert not probe.safe_candidate_path("https://example.com/api/user/message")
    assert not probe.safe_candidate_path("https://example.com/api/upload/user")


def test_safe_headers_excludes_cookie_and_browser_fingerprint_headers() -> None:
    result = probe.safe_headers(
        {
            "Authorization": "Bearer secret",
            "X-Sign": "signature",
            "Cookie": "session=secret",
            "User-Agent": "browser",
            "Sec-CH-UA": "browser",
        }
    )
    assert set(result) == {"authorization", "x-sign"}


def test_jwt_timing_exposes_only_duration_metadata() -> None:
    encode = lambda value: base64.urlsafe_b64encode(  # noqa: E731
        json.dumps(value).encode()
    ).decode().rstrip("=")
    token = f"{encode({'alg': 'none'})}.{encode({'iat': 100, 'exp': 3700})}.sig"
    timing = probe.jwt_timing(f"Bearer {token}")
    assert timing is not None
    assert timing["declared_lifetime_s"] == 3600
    assert set(timing) == {"declared_lifetime_s", "remaining_at_capture_s"}


def test_empty_authorization_has_no_fingerprint() -> None:
    assert probe.auth_fingerprint("") is None
