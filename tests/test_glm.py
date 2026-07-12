import pytest

from freeapi.adapters.glm import (
    GLMAdapter,
    extract_conversation_ids,
    parse_sse_message,
)


def sse(*lines: str) -> str:
    return "\n\n".join(f"data: {line}" for line in lines) + "\n\n"


def test_parse_plain_response() -> None:
    raw = sse(
        '{"parts":[{"logic_id":"a","role":"assistant","content":'
        '[{"type":"text","text":"你好"}]}],"status":"init"}',
        '{"parts":[{"logic_id":"a","role":"assistant","content":'
        '[{"type":"text","text":"你好！有什么"}]}],"status":"init"}',
        '{"parts":[{"logic_id":"a","role":"assistant","content":'
        '[{"type":"text","text":"你好！有什么可以帮你？"}]}],"status":"finish"}',
    )
    reasoning, answer, finished = parse_sse_message(raw)
    assert reasoning == ""
    assert answer == "你好！有什么可以帮你？"
    assert finished


def test_parse_think_then_text() -> None:
    raw = sse(
        '{"parts":[{"logic_id":"t","role":"assistant","content":'
        '[{"type":"think","think":"用户"}]}],"status":"init"}',
        '{"parts":[{"logic_id":"t","role":"assistant","content":'
        '[{"type":"think","think":"用户问好"}]}],"status":"init"}',
        '{"parts":[{"logic_id":"r","role":"assistant","content":'
        '[{"type":"text","text":"我能帮"}]}],"status":"init"}',
        '{"parts":[{"logic_id":"r","role":"assistant","content":'
        '[{"type":"text","text":"我能帮你很多。"}]}],"status":"finish"}',
    )
    reasoning, answer, finished = parse_sse_message(raw)
    assert reasoning == "用户问好"
    assert answer == "我能帮你很多。"
    assert finished


def test_parse_unfinished_stream() -> None:
    raw = sse(
        '{"parts":[{"logic_id":"a","content":'
        '[{"type":"text","text":"部分回复"}]}],"status":"init"}',
    )
    reasoning, answer, finished = parse_sse_message(raw)
    assert answer == "部分回复"
    assert not finished


def test_parse_ignores_tool_parts_and_garbage() -> None:
    raw = (
        "data: not-json\n\n"
        'data: {"parts":[{"logic_id":"c","role":"assistant","content":'
        '[{"type":"tool_calls","tool_calls":{"name":"retrieve"}}]}],'
        '"status":"init"}\n\n'
        'data: {"parts":[{"logic_id":"d","role":"tool","content":'
        '[{"type":"tool_result","tool_calls":{}}]}],"status":"init"}\n\n'
        'data: {"parts":[{"logic_id":"e","role":"assistant","content":'
        '[{"type":"text","text":"结果"}]}],"status":"finish"}\n\n'
    )
    reasoning, answer, finished = parse_sse_message(raw)
    assert reasoning == ""
    assert answer == "结果"
    assert finished


def test_extract_conversation_ids() -> None:
    raw = sse(
        "not-json",
        '{"conversation_id":"6a53","assistant_id":"6594","parts":[],'
        '"status":"init"}',
    )
    assert extract_conversation_ids(raw) == ("6a53", "6594")
    assert extract_conversation_ids(sse('{"parts":[]}')) == ("", "")


def test_build_options_default_fast() -> None:
    assert GLMAdapter.build_options("glm-5.2", {}) == {
        "model_param": {"chat_mode": ""}
    }


def test_build_options_thinking_and_search() -> None:
    options = GLMAdapter.build_options(
        "glm", {"enable_thinking": True, "enable_search": True}
    )
    assert options == {
        "model_param": {"chat_mode": "deep_thinking", "is_networking": True}
    }


def test_build_options_search_off() -> None:
    options = GLMAdapter.build_options("", {"enable_search": False})
    assert options == {"model_param": {"chat_mode": "", "is_networking": False}}


def test_build_options_unknown_model() -> None:
    with pytest.raises(ValueError):
        GLMAdapter.build_options("gpt-4", {})
