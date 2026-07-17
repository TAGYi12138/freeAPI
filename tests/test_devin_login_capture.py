from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType


def load_capture_module() -> ModuleType:
    path = Path(__file__).parents[1] / "scripts" / "devin_login_capture.py"
    spec = importlib.util.spec_from_file_location("devin_login_capture", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


capture = load_capture_module()


def test_url_capture_keeps_query_names_but_not_values() -> None:
    sensitive = "oauth-code-must-not-leak"
    result = capture.sanitize_url(
        f"https://github.com/login/oauth/authorize?client_id=public&code={sensitive}"
    )

    assert result == {
        "url": "https://github.com/login/oauth/authorize",
        "query_keys": ["client_id", "code"],
    }
    assert sensitive not in repr(result)


def test_text_capture_redacts_account_and_secret_shapes() -> None:
    raw = (
        "Signed in as private-user user@example.com code=oauth-value "
        "123456 550e8400-e29b-41d4-a716-446655440000 "
        "abcdefghijklmnopqrstuvwxyz0123456789"
    )
    result = capture.sanitize_text(raw)

    assert "private-user" not in result
    assert "user@example.com" not in result
    assert "oauth-value" not in result
    assert "123456" not in result
    assert "550e8400" not in result
    assert "abcdefghijklmnopqrstuvwxyz0123456789" not in result


def test_control_capture_does_not_copy_input_value() -> None:
    result = capture.sanitize_control(
        {
            "tag": "input",
            "type": "password",
            "name": "password",
            "placeholder": "Password",
            "value": "password-must-not-leak",
        }
    )

    assert "value" not in result
    assert "password-must-not-leak" not in repr(result)


def test_invalid_port_is_safely_rejected() -> None:
    assert capture.sanitize_url("https://example.com:not-a-port/login") == {
        "url": "[INVALID_URL]",
        "query_keys": [],
    }
