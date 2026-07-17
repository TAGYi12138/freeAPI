from __future__ import annotations

import pytest

from freeapi.adapters.minimax import MinimaxAdapter, parse_minimax_sse


def sse(*lines: str) -> str:
    return "\n\n".join(f"data: {line}" for line in lines) + "\n\n"


def test_parse_plain_incremental_response() -> None:
    raw = sse(
        '{"type":6,"agent_message_chunk":{"msg_content":"你好"}}',
        '{"type":6,"agent_message_chunk":{"msg_content":"，世界"}}',
    )
    reasoning, answer, finished = parse_minimax_sse(raw)
    assert reasoning == ""
    assert answer == "你好，世界"
    assert not finished

    reasoning, answer, finished = parse_minimax_sse(
        raw
        + sse(
            '{"type":6,"agent_message_chunk":{"finish":true,'
            '"finish_reason":"stop"}}'
        )
    )
    assert (reasoning, answer, finished) == ("", "你好，世界", True)


def test_parse_thinking_then_answer() -> None:
    raw = sse(
        '{"type":6,"agent_message_chunk":{"thinking_content":"先想"}}',
        '{"type":6,"agent_message_chunk":{"thinking_content":"一下"}}',
        '{"type":6,"agent_message_chunk":{"msg_content":"答案"}}',
    )
    assert parse_minimax_sse(raw) == ("先想一下", "答案", False)


def test_parse_final_assistant_message_is_authoritative() -> None:
    raw = sse(
        '{"type":2,"agent_message":{"role":"user","msg_content":"问题"}}',
        '{"type":6,"agent_message_chunk":{"msg_content":"答"}}',
        '{"type":2,"agent_message":{"role":"assistant","msg_content":"完整答案",'
        '"thinking_content":"完整思路","usage":{"total_tokens":3}}}',
    )
    assert parse_minimax_sse(raw) == ("完整思路", "完整答案", True)


def test_parse_ignores_ack_garbage_and_user_message() -> None:
    raw = (
        "data: not-json\n\n"
        'data: {"type":10,"ack":true}\n\n'
        'data: {"type":2,"agent_message":{"role":"user",'
        '"msg_content":"不要返回"}}\n\n'
    )
    assert parse_minimax_sse(raw) == ("", "", False)


def test_build_options() -> None:
    assert MinimaxAdapter.build_options("MiniMax-M3", {}) == {
        "model_param": {"model_id": "MiniMax-M3", "variant": ""}
    }
    assert MinimaxAdapter.build_options(
        "MiniMax-M3", {"enable_thinking": True}
    ) == {
        "model_param": {"model_id": "MiniMax-M3", "variant": "thinking"}
    }
    assert MinimaxAdapter.build_options("", {}) == {
        "model_param": {"model_id": "MiniMax-M3", "variant": ""}
    }
    assert MinimaxAdapter.build_options("MINIMAX", {}) == {
        "model_param": {"model_id": "MiniMax-M3", "variant": ""}
    }
    assert MinimaxAdapter.build_options(
        "MiniMax-M2.7", {"enable_thinking": True}
    ) == {
        "model_param": {"model_id": "MiniMax-M2.7", "variant": ""}
    }
    with pytest.raises(ValueError, match="unknown model for the minimax adapter"):
        MinimaxAdapter.build_options("gpt-4", {})
