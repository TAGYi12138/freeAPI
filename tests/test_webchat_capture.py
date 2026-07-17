from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType


def load_capture_module() -> ModuleType:
    path = Path(__file__).parents[1] / "scripts" / "webchat_capture.py"
    spec = importlib.util.spec_from_file_location("webchat_capture", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


capture = load_capture_module()


def test_adapter_checklist_covers_core_surface() -> None:
    checklist = capture.build_checklist("adapter").lower()

    assert "image" in checklist and "upload" in checklist
    assert "delete" in checklist
    assert "regenerate" in checklist
    assert "model" in checklist and "switch" in checklist


def test_adapter_filters_cover_core_surface() -> None:
    for fragment in ("delete", "upload", "image", "model", "stop", "rename"):
        assert fragment in capture.ADAPTER_DISCOVERY_FILTERS


def test_default_filters_include_lifecycle_operations() -> None:
    assert "delete" in capture.DEFAULT_URL_FILTERS
    assert "upload" in capture.DEFAULT_URL_FILTERS


def test_sanitize_record_redacts_message_content() -> None:
    result = capture._sanitize_record(
        {"url": "https://example.test/api/chat", "reqBody": '{"user_message":"secret"}'}
    )

    assert "secret" not in result["reqBody"]
