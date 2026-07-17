from freeapi.openai_compat import (
    DEFAULT_BAILIAN_MODEL_ID,
    build_model_param,
    build_tool_protocol,
    build_prompt,
    chunk,
    completion,
    extract_images,
    extract_json,
    format_instruction,
    parse_tool_calls,
    resolve_model_id,
    tools_instruction,
)


def test_resolve_model_id_alias_and_passthrough() -> None:
    assert resolve_model_id("bailian") == DEFAULT_BAILIAN_MODEL_ID
    assert resolve_model_id("") == DEFAULT_BAILIAN_MODEL_ID
    assert resolve_model_id(" qwen3.7-Plus ") == "qwen3.7-Plus"


def test_build_model_param_omits_unset() -> None:
    assert build_model_param() == {}
    param = build_model_param(
        temperature=0.1,
        stop=["END"],
        enable_thinking=False,
        enable_search=True,
    )
    assert param == {
        "temperature": 0.1,
        "stop": ["END"],
        "enable_thinking": False,
        "enable_search": True,
    }


def test_extract_images_from_last_user_message() -> None:
    messages = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "这是什么？"},
                {"type": "image_url", "image_url": {"url": "https://x/a.png"}},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}},
            ],
        },
    ]
    assert extract_images(messages) == [
        "https://x/a.png",
        "data:image/png;base64,AA==",
    ]
    assert extract_images([{"role": "user", "content": "纯文本"}]) == []
    # only the last user message counts
    assert (
        extract_images(
            messages + [{"role": "user", "content": "后续纯文本"}]
        )
        == []
    )


def test_single_user_message_passthrough() -> None:
    assert build_prompt([{"role": "user", "content": "你好"}]) == "你好"


def test_history_is_flattened_with_labels() -> None:
    prompt = build_prompt(
        [
            {"role": "system", "content": "你是诗人"},
            {"role": "user", "content": "写一句诗"},
            {"role": "assistant", "content": "好的：床前明月光"},
            {"role": "user", "content": "再来一句"},
        ]
    )
    assert "【系统】你是诗人" in prompt
    assert "【助手】好的：床前明月光" in prompt
    assert prompt.rstrip().endswith("【用户】再来一句")


def test_content_part_lists_are_flattened() -> None:
    prompt = build_prompt(
        [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "你"},
                    {"type": "image_url", "image_url": {"url": "x"}},
                    {"type": "text", "text": "好"},
                ],
            }
        ]
    )
    assert prompt == "你好"


def test_empty_messages_give_empty_prompt() -> None:
    assert build_prompt([{"role": "user", "content": ""}]) == ""


def test_format_instruction_variants() -> None:
    assert format_instruction(None) == ""
    assert format_instruction({"type": "text"}) == ""
    assert "JSON" in format_instruction({"type": "json_object"})
    schema_instruction = format_instruction(
        {
            "type": "json_schema",
            "json_schema": {
                "name": "person",
                "schema": {"type": "object", "properties": {"name": {}}},
            },
        }
    )
    assert "JSON Schema" in schema_instruction
    assert '"properties"' in schema_instruction


def test_extract_json_plain_and_fenced() -> None:
    assert extract_json('{"a": 1}') == '{"a": 1}'
    assert extract_json('好的，结果是：\n```json\n{"a": 1}\n```') == '{"a": 1}'
    assert extract_json("前缀 [1, 2, 3] 后缀") == "[1, 2, 3]"


def test_extract_json_rejects_non_json() -> None:
    assert extract_json("这里没有任何结构化内容") is None
    assert extract_json("{broken json") is None


def test_tool_turns_are_flattened() -> None:
    prompt = build_prompt(
        [
            {"role": "user", "content": "北京天气？"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "get_weather", "arguments": "{}"},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "call_1", "content": "晴，25度"},
        ]
    )
    assert "(发起工具调用)" in prompt
    assert "get_weather" in prompt
    assert "【工具结果】(call_1) 晴，25度" in prompt


def test_tools_instruction_renders_functions() -> None:
    assert tools_instruction(None) == ""
    assert tools_instruction([]) == ""
    instruction = tools_instruction(
        [
            {
                "type": "function",
                "function": {
                    "name": "get_weather",
                    "description": "查天气",
                    "parameters": {"type": "object"},
                },
            }
        ]
    )
    assert "get_weather" in instruction
    assert "tool_calls" in instruction

    forced = tools_instruction(
        [
            {
                "type": "function",
                "function": {"name": "get_weather", "parameters": {}},
            }
        ],
        {"type": "function", "function": {"name": "get_weather"}},
    )
    assert "必须调用工具 get_weather" in forced


def test_parse_tool_calls_wrapped_and_bare() -> None:
    wrapped = parse_tool_calls(
        '{"tool_calls": [{"name": "get_weather", "arguments": {"city": "北京"}}]}'
    )
    assert wrapped is not None and len(wrapped) == 1
    assert wrapped[0]["type"] == "function"
    assert wrapped[0]["function"]["name"] == "get_weather"
    assert wrapped[0]["function"]["arguments"] == '{"city": "北京"}'
    assert wrapped[0]["id"].startswith("call_")

    bare = parse_tool_calls('{"name": "f", "arguments": {}}')
    assert bare is not None and bare[0]["function"]["name"] == "f"

    fenced = parse_tool_calls(
        '好的：\n```json\n{"tool_calls": [{"name": "f", "arguments": {}}]}\n```'
    )
    assert fenced is not None


def test_parse_tool_calls_tag_wrapped_bare_array() -> None:
    tagged = parse_tool_calls(
        "查询重庆天气，用 web_tool 搜索一下。\n"
        '<tool_calls> [{"name": "web_tool", "arguments": '
        '{"task": "查询重庆天气", "mode": "search"}}] </tool_calls>'
    )
    assert tagged is not None and len(tagged) == 1
    assert tagged[0]["function"]["name"] == "web_tool"
    assert '"mode": "search"' in tagged[0]["function"]["arguments"]


def test_parse_tool_calls_skips_non_call_json() -> None:
    mixed = parse_tool_calls(
        '参考数据 {"answer": 42}：\n'
        '{"tool_calls": [{"name": "f", "arguments": {}}]}'
    )
    assert mixed is not None and mixed[0]["function"]["name"] == "f"


def test_parse_tool_calls_rejects_plain_replies() -> None:
    assert parse_tool_calls("你好！有什么可以帮你的？") is None
    assert parse_tool_calls('{"answer": 42}') is None
    assert parse_tool_calls('[{"name": "张三", "age": 3}]') is None
    assert parse_tool_calls("[1, 2, 3]") is None


def test_nonce_tool_protocol_requires_envelope_and_valid_schema() -> None:
    tools = [
        {
            "type": "function",
            "function": {
                "name": "get_weather",
                "parameters": {
                    "type": "object",
                    "properties": {"city": {"type": "string"}},
                    "required": ["city"],
                    "additionalProperties": False,
                },
            },
        }
    ]
    protocol = build_tool_protocol(
        tools,
        {"type": "function", "function": {"name": "get_weather"}},
        nonce="abc123",
    )
    assert protocol is not None
    payload = (
        f"ignored outside text{protocol.start_marker}"
        '{"tool_calls":[{"name":"get_weather","arguments":{"city":"上海"}}]}'
        f"{protocol.end_marker}also ignored"
    )
    calls = parse_tool_calls(payload, protocol)
    assert calls is not None
    assert calls[0]["function"]["name"] == "get_weather"

    # The same JSON without the request-specific marker is never executable.
    assert parse_tool_calls(
        '{"tool_calls":[{"name":"get_weather","arguments":{"city":"上海"}}]}',
        protocol,
    ) is None

    bad_arguments = (
        f"{protocol.start_marker}"
        '{"tool_calls":[{"name":"get_weather","arguments":{"city":7}}]}'
        f"{protocol.end_marker}"
    )
    assert parse_tool_calls(bad_arguments, protocol) is None

    unknown_tool = (
        f"{protocol.start_marker}"
        '{"tool_calls":[{"name":"delete_all","arguments":{}}]}'
        f"{protocol.end_marker}"
    )
    assert parse_tool_calls(unknown_tool, protocol) is None


def test_completion_with_tool_calls() -> None:
    calls = [
        {
            "id": "call_1",
            "type": "function",
            "function": {"name": "f", "arguments": "{}"},
        }
    ]
    done = completion("chatcmpl-1", "bailian", "ignored", tool_calls=calls)
    message = done["choices"][0]["message"]
    assert message["content"] is None
    assert message["tool_calls"] == calls
    assert done["choices"][0]["finish_reason"] == "tool_calls"


def test_chunk_and_completion_shapes() -> None:
    c = chunk("chatcmpl-1", "bailian", {"content": "hi"})
    assert c["object"] == "chat.completion.chunk"
    assert c["choices"][0]["delta"] == {"content": "hi"}
    assert c["choices"][0]["finish_reason"] is None

    done = completion("chatcmpl-1", "bailian", "答案", reasoning="思考")
    message = done["choices"][0]["message"]
    assert message["content"] == "答案"
    assert message["reasoning_content"] == "思考"
    assert done["choices"][0]["finish_reason"] == "stop"
