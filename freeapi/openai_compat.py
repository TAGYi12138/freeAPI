"""Helpers for the OpenAI-compatible /v1/chat/completions endpoint.

The OpenAI protocol is stateless (clients resend the whole message history on
every call), while the Bailian page keeps its own conversation context. Each
API request is therefore mapped to a brand-new page conversation and the whole
history is flattened into a single prompt.
"""

from __future__ import annotations

import json
import secrets
import time
import uuid
from dataclasses import dataclass
from typing import Any

try:
    from jsonschema import Draft202012Validator
    from jsonschema.exceptions import SchemaError
except ImportError:  # Existing editable installs keep a safe built-in fallback.
    Draft202012Validator = None  # type: ignore[assignment,misc]
    SchemaError = ValueError  # type: ignore[assignment,misc]

MODEL_ID = "bailian"

# The Bailian experience center hosts several models, selected via the
# ``modelId`` URL parameter. "bailian" stays as a backward-compatible alias
# for the default model; any other value is passed through as a modelId, so
# every model listed on the page is usable even if not enumerated here.
DEFAULT_BAILIAN_MODEL_ID = "qwen3.7-max"
MODEL_ALIASES = {MODEL_ID: DEFAULT_BAILIAN_MODEL_ID}
KNOWN_MODELS = [MODEL_ID, "qwen3.7-max", "qwen3.7-Plus"]


def resolve_model_id(model: str) -> str:
    """Map an OpenAI ``model`` value to a Bailian ``modelId``."""
    model = (model or "").strip()
    return MODEL_ALIASES.get(model, model) or DEFAULT_BAILIAN_MODEL_ID


def build_model_param(
    *,
    temperature: float | None = None,
    top_p: float | None = None,
    stop: Any = None,
    max_tokens: int | None = None,
    enable_thinking: bool | None = None,
    thinking_budget: int | None = None,
    enable_search: bool | None = None,
) -> dict[str, Any]:
    """Collect the provided sampling/feature parameters into the page's
    ``predictConfig.modelParam`` shape, omitting anything unset so the page
    defaults stay in effect."""
    param: dict[str, Any] = {
        "temperature": temperature,
        "top_p": top_p,
        "stop": stop,
        "max_tokens": max_tokens,
        "enable_thinking": enable_thinking,
        "thinking_budget": thinking_budget,
        "enable_search": enable_search,
    }
    return {key: value for key, value in param.items() if value is not None}


_ROLE_LABELS = {"system": "系统", "user": "用户", "assistant": "助手", "tool": "工具结果"}

_HISTORY_PREAMBLE = (
    "以下是一段对话记录。请作为「助手」继续这段对话，"
    "直接给出下一条助手消息，不要复述对话记录本身。"
)


def content_text(content: Any) -> str:
    """Flatten an OpenAI ``content`` value (string or content-part list)."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            str(part.get("text", ""))
            for part in content
            if isinstance(part, dict) and part.get("type") == "text"
        )
    return ""


MAX_IMAGES_PER_REQUEST = 10


def extract_images(messages: list[dict[str, Any]]) -> list[str]:
    """Collect ``image_url`` sources (http(s) or data: URLs) from the last
    user message's content parts, in order."""
    for m in reversed(messages):
        if m.get("role") != "user":
            continue
        content = m.get("content")
        if not isinstance(content, list):
            return []
        images: list[str] = []
        for part in content:
            if not isinstance(part, dict) or part.get("type") != "image_url":
                continue
            image_url = part.get("image_url")
            url = (
                image_url.get("url")
                if isinstance(image_url, dict)
                else image_url
            )
            if isinstance(url, str) and url:
                images.append(url)
        return images
    return []


def build_prompt(messages: list[dict[str, Any]]) -> str:
    """Flatten an OpenAI messages array into one prompt for a new conversation.

    A single user message passes through untouched; anything longer becomes a
    labelled transcript with an instruction to answer the last user turn.
    """
    turns: list[tuple[str, str]] = []
    for m in messages:
        role = str(m.get("role", "user"))
        text = content_text(m.get("content"))
        if role == "assistant" and m.get("tool_calls"):
            rendered = json.dumps(m["tool_calls"], ensure_ascii=False)
            text = (f"{text}\n" if text else "") + f"(发起工具调用) {rendered}"
        elif role == "tool":
            call_id = m.get("tool_call_id")
            if call_id:
                text = f"({call_id}) {text}" if text else ""
        if text:
            turns.append((role, text))
    if not turns:
        return ""
    if len(turns) == 1 and turns[0][0] == "user":
        return turns[0][1]
    lines = [_HISTORY_PREAMBLE, ""]
    for role, text in turns:
        label = _ROLE_LABELS.get(role, role)
        lines.append(f"【{label}】{text}")
    return "\n".join(lines)


_JSON_OBJECT_INSTRUCTION = (
    "请只输出一个合法的 JSON，不要输出任何其他文字、解释或 Markdown 代码块标记。"
)

_JSON_SCHEMA_INSTRUCTION = (
    "请只输出一个严格符合以下 JSON Schema 的 JSON，"
    "不要输出任何其他文字、解释或 Markdown 代码块标记。\nJSON Schema:\n"
)

RETRY_INSTRUCTION = "注意：你上一次的输出不是合法的 JSON。这次必须只输出 JSON 本身。"

@dataclass(frozen=True)
class ToolProtocol:
    """Per-request envelope used to safely emulate function calling."""

    start_marker: str
    end_marker: str
    instruction: str
    schemas: dict[str, dict[str, Any]]
    call_required: bool = False
    required_name: str | None = None


def build_tool_protocol(
    tools: Any, tool_choice: Any = None, nonce: str | None = None
) -> ToolProtocol | None:
    """Create a nonce-bound tool protocol for one completion request."""
    if not isinstance(tools, list) or not tools:
        return None
    functions = []
    schemas: dict[str, dict[str, Any]] = {}
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        function = tool.get("function") if tool.get("type") == "function" else tool
        if isinstance(function, dict) and function.get("name"):
            name = str(function["name"])
            schema = function.get("parameters", {})
            if not isinstance(schema, dict):
                schema = {}
            functions.append(
                {
                    "name": name,
                    "description": function.get("description", ""),
                    "parameters": schema,
                }
            )
            schemas[name] = schema
    if not functions:
        return None

    required_name: str | None = None
    call_required = tool_choice == "required"
    if isinstance(tool_choice, dict):
        selected = tool_choice.get("function")
        if isinstance(selected, dict) and selected.get("name"):
            required_name = str(selected["name"])
            call_required = True
    if required_name and required_name not in schemas:
        raise ValueError(f"tool_choice references unknown tool: {required_name}")

    token = nonce or secrets.token_hex(12)
    start_marker = f"<FREEAPI_TOOL_CALL_{token}>"
    end_marker = f"</FREEAPI_TOOL_CALL_{token}>"
    rendered = json.dumps(functions, ensure_ascii=False)
    instruction = (
        "【freeAPI 工具协议】你可以调用以下工具。工具定义（JSON）：\n"
        f"{rendered}\n"
        "如果决定调用工具，整条回复必须严格使用下面的随机边界；"
        "边界字符串必须逐字一致，边界外不得有任何文字、解释或代码围栏：\n"
        f"{start_marker}\n"
        '{"tool_calls":[{"name":"<工具名>","arguments":{}}]}\n'
        f"{end_marker}\n"
        "arguments 必须是 JSON 对象，并严格符合对应工具的 parameters Schema。"
    )
    if required_name:
        instruction += (
            f"\n本次请求必须调用工具 {required_name}，且只能调用该工具；"
            "禁止直接回答，禁止调用其他工具。"
        )
    elif call_required:
        instruction += "\n本次请求必须调用至少一个工具，禁止直接回答。"
    else:
        instruction += (
            "\n若不需要工具，直接输出自然语言答案，并且绝对不要输出上述任一边界。"
        )
    return ToolProtocol(
        start_marker=start_marker,
        end_marker=end_marker,
        instruction=instruction,
        schemas=schemas,
        call_required=call_required,
        required_name=required_name,
    )


def tools_instruction(tools: Any, tool_choice: Any = None) -> str:
    """Backward-compatible helper returning a generated protocol prompt."""
    protocol = build_tool_protocol(tools, tool_choice)
    return protocol.instruction if protocol else ""


def tool_protocol_attempted(text: str, protocol: ToolProtocol) -> bool:
    return protocol.start_marker in text or protocol.end_marker in text


def tool_protocol_retry_instruction(protocol: ToolProtocol) -> str:
    required = (
        f"工具名必须是 {protocol.required_name}。"
        if protocol.required_name
        else "只能使用工具定义中列出的工具名。"
    )
    return (
        "你上一次没有遵守 freeAPI 工具协议。重新作答；不要解释错误。"
        f"{required}只输出从 {protocol.start_marker} 开始、到 "
        f"{protocol.end_marker} 结束的合法工具 JSON。"
    )


def parse_tool_calls(
    text: str, protocol: ToolProtocol | None = None
) -> list[dict[str, Any]] | None:
    """Parse a reply into OpenAI-format ``tool_calls``, or None.

    Accepts ``{"tool_calls": [...]}``, a bare single call
    ``{"name": ..., "arguments": ...}``, or a bare call array
    ``[{"name": ..., "arguments": ...}]``, with or without surrounding
    prose, code fences, or tag wrappers like ``<tool_calls>``. Scans every
    balanced JSON value in the text and returns the first that matches.
    """
    if protocol is not None:
        if text.count(protocol.start_marker) != 1 or text.count(protocol.end_marker) != 1:
            return None
        start = text.find(protocol.start_marker) + len(protocol.start_marker)
        end = text.find(protocol.end_marker, start)
        if end < start:
            return None
        payload = text[start:end].strip()
        try:
            value = json.loads(payload)
        except json.JSONDecodeError:
            return None
        calls = _convert_tool_calls(value)
        if not calls or not _validate_protocol_calls(calls, protocol):
            return None
        return calls

    for value in iter_json_values(text):
        calls = _convert_tool_calls(value)
        if calls:
            return calls
    return None


def _validate_protocol_calls(calls: list[dict[str, Any]], protocol: ToolProtocol) -> bool:
    for call in calls:
        function = call["function"]
        name = function["name"]
        if name not in protocol.schemas:
            return False
        if protocol.required_name and name != protocol.required_name:
            return False
        try:
            arguments = json.loads(function["arguments"])
        except (TypeError, json.JSONDecodeError):
            return False
        if not isinstance(arguments, dict):
            return False
        if not _schema_valid(arguments, protocol.schemas[name]):
            return False
    return True


def _schema_valid(value: Any, schema: dict[str, Any]) -> bool:
    """Validate the common JSON Schema subset used by OpenAI tools."""
    if not schema:
        return True
    if Draft202012Validator is not None:
        try:
            Draft202012Validator.check_schema(schema)
            return Draft202012Validator(schema).is_valid(value)
        except SchemaError:
            return False
    if "const" in schema and value != schema["const"]:
        return False
    if isinstance(schema.get("enum"), list) and value not in schema["enum"]:
        return False
    expected = schema.get("type")
    type_ok = {
        "object": lambda v: isinstance(v, dict),
        "array": lambda v: isinstance(v, list),
        "string": lambda v: isinstance(v, str),
        "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
        "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
        "boolean": lambda v: isinstance(v, bool),
        "null": lambda v: v is None,
    }
    if isinstance(expected, str) and expected in type_ok and not type_ok[expected](value):
        return False
    if isinstance(expected, list) and not any(
        item in type_ok and type_ok[item](value) for item in expected
    ):
        return False
    if isinstance(value, dict):
        required = schema.get("required", [])
        if isinstance(required, list) and any(key not in value for key in required):
            return False
        properties = schema.get("properties", {})
        if not isinstance(properties, dict):
            properties = {}
        if schema.get("additionalProperties") is False and any(
            key not in properties for key in value
        ):
            return False
        for key, item in value.items():
            child_schema = properties.get(key)
            if isinstance(child_schema, dict) and not _schema_valid(item, child_schema):
                return False
    if isinstance(value, list) and isinstance(schema.get("items"), dict):
        if any(not _schema_valid(item, schema["items"]) for item in value):
            return False
    return True


def _convert_tool_calls(value: Any) -> list[dict[str, Any]] | None:
    raw_calls: Any
    if isinstance(value, dict) and isinstance(value.get("tool_calls"), list):
        raw_calls = value["tool_calls"]
    elif isinstance(value, dict) and "name" in value and "arguments" in value:
        raw_calls = [value]
    elif isinstance(value, list) and value and all(
        isinstance(item, dict)
        and (
            isinstance(item.get("function"), dict)
            or ("name" in item and "arguments" in item)
        )
        for item in value
    ):
        raw_calls = value
    else:
        return None
    calls: list[dict[str, Any]] = []
    for raw in raw_calls:
        if not isinstance(raw, dict):
            return None
        function = raw.get("function") if isinstance(raw.get("function"), dict) else raw
        name = function.get("name")
        if not isinstance(name, str) or not name:
            return None
        arguments = function.get("arguments", {})
        if not isinstance(arguments, str):
            arguments = json.dumps(arguments, ensure_ascii=False)
        calls.append(
            {
                "id": "call_" + uuid.uuid4().hex[:24],
                "type": "function",
                "function": {"name": name, "arguments": arguments},
            }
        )
    return calls or None


def format_instruction(response_format: Any) -> str:
    """Prompt instruction implementing OpenAI's ``response_format``.

    Returns an empty string when no JSON output is requested. There is no
    constrained decoding here — compliance is enforced by prompt +
    post-extraction (:func:`extract_json`) + retry.
    """
    if not isinstance(response_format, dict):
        return ""
    ftype = response_format.get("type")
    if ftype == "json_object":
        return _JSON_OBJECT_INSTRUCTION
    if ftype == "json_schema":
        schema = response_format.get("json_schema")
        schema_body = schema.get("schema") if isinstance(schema, dict) else None
        rendered = (
            json.dumps(schema_body, ensure_ascii=False) if schema_body else "{}"
        )
        return _JSON_SCHEMA_INSTRUCTION + rendered
    return ""


def extract_json(text: str) -> str | None:
    """Best-effort extraction of the first JSON object/array in ``text``.

    Tolerates surrounding prose and Markdown code fences by scanning for the
    first position where a balanced JSON value can be decoded. Returns the
    canonical (re-serialized) JSON string, or None when nothing parses.
    """
    for value in iter_json_values(text):
        return json.dumps(value, ensure_ascii=False)
    return None


def iter_json_values(text: str):
    """Yield every balanced JSON object/array decodable from ``text``,
    in order of appearance, skipping positions inside a prior match."""
    decoder = json.JSONDecoder()
    index = 0
    while index < len(text):
        char = text[index]
        if char not in "{[":
            index += 1
            continue
        try:
            value, end = decoder.raw_decode(text[index:])
        except ValueError:
            index += 1
            continue
        yield value
        index += end


def completion_id() -> str:
    return "chatcmpl-" + uuid.uuid4().hex


# Stable per-process fingerprint, mirroring OpenAI's backend-config marker.
SYSTEM_FINGERPRINT = "fp_" + uuid.uuid4().hex[:10]


def estimate_tokens(text: str) -> int:
    """Rough token estimate: CJK/full-width chars count as one token each,
    remaining text as one token per four characters."""
    if not text:
        return 0
    cjk = sum(
        1
        for ch in text
        if "\u3000" <= ch <= "\u9fff" or "\uff00" <= ch <= "\uffef"
    )
    rest = len(text) - cjk
    return cjk + (rest + 3) // 4


def usage_block(prompt: str, content: str, reasoning: str = "") -> dict[str, Any]:
    prompt_tokens = estimate_tokens(prompt)
    reasoning_tokens = estimate_tokens(reasoning)
    completion_tokens = estimate_tokens(content) + reasoning_tokens
    return {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": prompt_tokens + completion_tokens,
        "prompt_tokens_details": {"cached_tokens": 0, "audio_tokens": 0},
        "completion_tokens_details": {
            "reasoning_tokens": reasoning_tokens,
            "audio_tokens": 0,
            "accepted_prediction_tokens": 0,
            "rejected_prediction_tokens": 0,
        },
    }


def chunk(
    cid: str,
    model: str,
    delta: dict[str, Any],
    finish_reason: str | None = None,
) -> dict[str, Any]:
    return {
        "id": cid,
        "object": "chat.completion.chunk",
        "created": int(time.time()),
        "model": model,
        "system_fingerprint": SYSTEM_FINGERPRINT,
        "choices": [
            {
                "index": 0,
                "delta": delta,
                "logprobs": None,
                "finish_reason": finish_reason,
            }
        ],
    }


def usage_chunk(
    cid: str,
    model: str,
    prompt: str,
    content: str,
    reasoning: str = "",
) -> dict[str, Any]:
    """Final chunk carrying usage, sent when stream_options.include_usage
    is set (its choices list is empty, matching the OpenAI API)."""
    return {
        "id": cid,
        "object": "chat.completion.chunk",
        "created": int(time.time()),
        "model": model,
        "system_fingerprint": SYSTEM_FINGERPRINT,
        "choices": [],
        "usage": usage_block(prompt, content, reasoning),
    }


def completion(
    cid: str,
    model: str,
    content: str,
    reasoning: str = "",
    tool_calls: list[dict[str, Any]] | None = None,
    prompt: str = "",
) -> dict[str, Any]:
    message: dict[str, Any] = {
        "role": "assistant",
        "content": None if tool_calls else content,
        "refusal": None,
    }
    if reasoning:
        message["reasoning_content"] = reasoning
    if tool_calls:
        message["tool_calls"] = tool_calls
    finish_reason = "tool_calls" if tool_calls else "stop"
    return {
        "id": cid,
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "system_fingerprint": SYSTEM_FINGERPRINT,
        "choices": [
            {
                "index": 0,
                "message": message,
                "logprobs": None,
                "finish_reason": finish_reason,
            }
        ],
        "usage": usage_block(prompt, content, reasoning),
    }
