from __future__ import annotations

import base64
import importlib.util
import json
from pathlib import Path
from types import ModuleType


def load_probe_module() -> ModuleType:
    path = Path(__file__).parents[1] / "scripts" / "devin_token_lifetime_probe.py"
    spec = importlib.util.spec_from_file_location("devin_token_lifetime_probe", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


probe = load_probe_module()


def segment(value: dict[str, object]) -> str:
    raw = json.dumps(value, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def test_jwt_metadata_reports_lifetime_without_token() -> None:
    token = f"{segment({'alg': 'RS256'})}.{segment({'iat': 100, 'exp': 3700})}.secret"
    metadata = probe.token_metadata(f"Bearer {token}", captured_at=200)

    assert metadata["format"] == "jwt"
    assert metadata["declared_lifetime_s"] == 3600
    assert metadata["remaining_at_capture_s"] == 3500
    assert token not in repr(metadata)
    assert "secret" not in repr(metadata)


def test_opaque_token_metadata_is_non_reversible() -> None:
    token = "opaque-sensitive-value"
    metadata = probe.token_metadata(f"Bearer {token}", captured_at=200)

    assert metadata["format"] == "opaque"
    assert len(metadata["sha256"]) == 64
    assert token not in repr(metadata)
