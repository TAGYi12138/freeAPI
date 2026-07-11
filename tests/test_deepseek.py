import pytest

from freeapi.adapters.deepseek import DeepSeekAdapter, parse_sse_message


def sse(*lines: str) -> str:
    return "\n\n".join(f"data: {line}" for line in lines) + "\n\n"


def test_parse_plain_response() -> None:
    raw = sse(
        '{"v":{"response":{"status":"WIP","fragments":'
        '[{"id":2,"type":"RESPONSE","content":"你好"}]}}}',
        '{"p":"response/fragments/-1/content","o":"APPEND","v":"！"}',
        '{"v":"有什么"}',
        '{"v":"可以帮你？"}',
        '{"p":"response/status","o":"SET","v":"FINISHED"}',
    )
    reasoning, answer, finished = parse_sse_message(raw)
    assert reasoning == ""
    assert answer == "你好！有什么可以帮你？"
    assert finished


def test_parse_think_then_response() -> None:
    raw = sse(
        '{"v":{"response":{"status":"WIP","fragments":'
        '[{"id":2,"type":"THINK","content":"用户"}]}}}',
        '{"v":"问好"}',
        '{"p":"response/fragments/-1/content","o":"APPEND","v":"，"}',
        '{"p":"response/fragments/-1/elapsed_secs","o":"SET","v":3.5}',
        '{"p":"response/fragments","o":"APPEND","v":'
        '[{"id":3,"type":"RESPONSE","content":"我能"}]}',
        '{"p":"response/fragments/-1/content","v":"做的事情"}',
        '{"v":"很多。"}',
        '{"p":"response","o":"BATCH","v":[{"p":"quasi_status","v":"FINISHED"}]}',
        '{"p":"response/status","o":"SET","v":"FINISHED"}',
    )
    reasoning, answer, finished = parse_sse_message(raw)
    assert reasoning == "用户问好，"
    assert answer == "我能做的事情很多。"
    assert finished


def test_parse_unfinished_stream() -> None:
    raw = sse(
        '{"v":{"response":{"status":"WIP","fragments":'
        '[{"id":2,"type":"RESPONSE","content":"部分"}]}}}',
        '{"v":"回复"}',
    )
    reasoning, answer, finished = parse_sse_message(raw)
    assert answer == "部分回复"
    assert not finished


def test_parse_ignores_events_and_garbage() -> None:
    raw = (
        "event: ready\n"
        'data: {"request_message_id":1,"response_message_id":2}\n\n'
        "event: update_session\n"
        'data: {"updated_at":1}\n\n'
        "data: not-json\n\n"
        'data: {"v":{"response":{"fragments":'
        '[{"id":2,"type":"RESPONSE","content":"好"}]}}}\n\n'
        "event: close\n"
        'data: {"click_behavior":"none"}\n\n'
    )
    reasoning, answer, finished = parse_sse_message(raw)
    assert answer == "好"
    assert not finished


FLASH = {
    "model_param": {
        "model_type": "default",
        "thinking_enabled": False,
        "search_enabled": False,
    },
    "mode": "快速模式",
}


def test_build_options_flash_disables_search() -> None:
    assert DeepSeekAdapter.build_options("deepseek-v4-flash", {}) == FLASH


def test_build_options_pro_mode() -> None:
    options = DeepSeekAdapter.build_options("deepseek-v4-pro", {})
    assert options == {
        "model_param": {"model_type": "expert", "thinking_enabled": False},
        "mode": "专家模式",
    }


def test_build_options_legacy_chat_alias() -> None:
    assert DeepSeekAdapter.build_options("deepseek-chat", {}) == FLASH


def test_build_options_reasoner_enables_thinking() -> None:
    options = DeepSeekAdapter.build_options("deepseek-reasoner", {})
    assert options == {
        "model_param": {
            "model_type": "default",
            "thinking_enabled": True,
            "search_enabled": False,
        },
        "mode": "快速模式",
    }


def test_build_options_explicit_switches_override() -> None:
    options = DeepSeekAdapter.build_options(
        "deepseek-chat", {"enable_thinking": True, "enable_search": True}
    )
    assert options["model_param"] == {
        "model_type": "default",
        "thinking_enabled": True,
        "search_enabled": True,
    }


def test_build_options_alias_and_unknown() -> None:
    assert DeepSeekAdapter.build_options("deepseek", {}) == FLASH
    assert DeepSeekAdapter.build_options("", {}) == FLASH
    with pytest.raises(ValueError):
        DeepSeekAdapter.build_options("gpt-4", {})
