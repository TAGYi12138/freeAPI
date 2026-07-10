from freeapi.openai_compat import (
    build_prompt,
    chunk,
    completion,
    extract_json,
    format_instruction,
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
