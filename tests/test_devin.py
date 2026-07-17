import asyncio
import json

import pytest

from freeapi.adapters.base import CHANNEL_ANSWER, CHANNEL_REASONING
from freeapi.adapters.devin import (
    DevinAdapter,
    DevinEventAccumulator,
    _PageState,
    build_rich_content,
)


def frame(event: dict) -> str:
    return json.dumps(
        {"type": "devin_event", "devin_id": "devin-test", "event": event}
    )


def test_streaming_ops_and_final_snapshot_do_not_duplicate() -> None:
    acc = DevinEventAccumulator()
    first = acc.consume(
        frame(
            {
                "type": "devin_message",
                "event_id": "event-1",
                "streaming": True,
                "ops": [{"op": "set", "path": "/message", "value": "Hello"}],
            }
        )
    )
    second = acc.consume(
        frame(
            {
                "type": "devin_message",
                "event_id": "event-1",
                "streaming": True,
                "ops": [{"op": "append", "path": "/message", "value": " world"}],
            }
        )
    )
    final = acc.consume(
        frame(
            {
                "type": "devin_message",
                "event_id": "event-1",
                "message": "Hello world",
            }
        )
    )
    assert first == [(CHANNEL_ANSWER, "Hello")]
    assert second == [(CHANNEL_ANSWER, " world")]
    assert final == []
    assert acc.answer == "Hello world"


def test_thoughts_are_a_separate_reasoning_channel() -> None:
    acc = DevinEventAccumulator()
    deltas = acc.consume(
        frame(
            {
                "type": "devin_thoughts",
                "event_id": "thought-1",
                "ops": [
                    {"op": "set", "path": "/message", "value": "Plan"},
                    {"op": "append", "path": "/message", "value": " it"},
                ],
            }
        )
    )
    assert deltas == [(CHANNEL_REASONING, "Plan"), (CHANNEL_REASONING, " it")]
    assert acc.reasoning == "Plan it"
    assert acc.answer == ""


def test_blocked_status_is_completion_boundary() -> None:
    acc = DevinEventAccumulator()
    acc.consume(
        frame(
            {
                "type": "status_update",
                "event_id": "status-1",
                "enum": "resume_requested",
            }
        )
    )
    assert not acc.blocked
    acc.consume(
        frame(
            {"type": "status_update", "event_id": "status-2", "enum": "blocked"}
        )
    )
    assert acc.blocked


def test_capacity_wait_status_counts_as_activity() -> None:
    acc = DevinEventAccumulator()
    acc.consume(
        frame(
            {
                "type": "status_update",
                "event_id": "status-capacity",
                "enum": "waiting_for_capacity",
            }
        )
    )
    assert acc.saw_activity
    assert not acc.blocked


def test_parser_ignores_malformed_and_unrelated_frames() -> None:
    acc = DevinEventAccumulator()
    assert acc.consume("not-json") == []
    assert acc.consume(json.dumps({"type": "ping"})) == []
    assert acc.answer == ""


def test_build_options_and_aliases() -> None:
    expected_base = {
        "planning_mode": "automatic",
        "planner_type": "fast",
    }
    expected_versions = {
        "devin": "devin-2-5",
        "devin-latest": "devin-2-5",
        "devin-lite": "devin_lite",
        "devin-normal": "devin-2-5",
        "devin-ultra": "devin-ultra",
        "devin-swe-1.7": "devin-swe-1-7",
        "devin-swe-1.7-lightning": "devin-swe-1-7-lightning",
        "devin-gpt-5.6": "devin-gpt-5-6",
        "devin-fusion": "devin-auto",
    }
    for model, version in expected_versions.items():
        assert DevinAdapter.build_options(model, {}) == {
            "model_param": {
                **expected_base,
                "devin_version_override": version,
            }
        }
    with pytest.raises(ValueError):
        DevinAdapter.build_options("gpt-4o", {})


def test_build_rich_content_matches_devin_attachment_protocol() -> None:
    message, rich = build_rich_content(
        "describe",
        [
            {
                "url": "https://app.devin.ai/attachments/abc/image.png",
                "filename": "image-1.png",
                "fileSize": 123,
            }
        ],
    )
    marker = '\nATTACHMENT:"https://app.devin.ai/attachments/abc/image.png"'
    assert message == "describe" + marker
    assert rich == [
        {"text": "describe"},
        {
            "type": "attachment",
            "text": marker,
            "url": "https://app.devin.ai/attachments/abc/image.png",
            "filename": "image-1.png",
            "fileSize": 123,
        },
    ]


def test_account_usage_maps_ui_balance_and_limits() -> None:
    async def run() -> None:
        adapter = DevinAdapter()

        async def fake_bootstrap(page):
            return _PageState(bootstrapped=True)

        async def fake_api(page, path, method, body=None):
            if path.endswith("/billing/status"):
                return {
                    "status": 200,
                    "data": {
                        "plan_slug": "free",
                        "available_credits": 0,
                        "overage_credits": 65.69,
                        "uses_quota": True,
                    },
                }
            if path.endswith("/billing/quota/usage"):
                return {
                    "status": 200,
                    "data": {
                        "daily_percentage": 2,
                        "weekly_percentage": 3,
                        "daily_reset_at": "daily",
                        "weekly_reset_at": "weekly",
                    },
                }
            return {"status": 200, "data": {"max_acu_limit": 20}}

        class Page:
            async def evaluate(self, script):
                return "org-test"

        adapter._bootstrap = fake_bootstrap  # type: ignore[method-assign]
        adapter._api = fake_api  # type: ignore[method-assign]
        usage = await adapter.get_account_usage(Page())  # type: ignore[arg-type]
        assert usage["remaining_balance"] == 65.69
        assert usage["currency"] == "USD"
        assert usage["plan"] == "free"
        assert usage["max_acu_limit"] == 20
        assert usage["daily_percentage"] == 2

    asyncio.run(run())


def test_session_detail_fallback_appends_only_unseen_suffix() -> None:
    async def run() -> None:
        adapter = DevinAdapter()

        async def fake_api(page, path, method, body=None):
            return {
                "status": 200,
                "data": {
                    "latest_message_event_id": "event-new",
                    "latest_message_contents": {
                        "type": "devin_message",
                        "message": "Hello world",
                    },
                    "latest_status_event_id": "status-new",
                    "latest_status_contents": {
                        "type": "status_update",
                        "enum": "blocked",
                    },
                },
            }

        adapter._api = fake_api  # type: ignore[method-assign]
        accumulator = DevinEventAccumulator(answer="Hello")
        delta, terminal, active = await adapter._poll_latest_message(
            object(), _PageState(session_id="abc"), accumulator  # type: ignore[arg-type]
        )
        assert (delta, terminal, active) == (" world", True, True)
        assert accumulator.answer == "Hello world"

    asyncio.run(run())
