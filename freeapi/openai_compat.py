"""Helpers for the OpenAI-compatible /v1/chat/completions endpoint.

The OpenAI protocol is stateless (clients resend the whole message history on
every call), while the Bailian page keeps its own conversation context. Each
API request is therefore mapped to a brand-new page conversation and the whole
history is flattened into a single prompt.
"""

from __future__ import annotations

import json
import time
import uuid
from typing import Any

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

_TOOLS_INSTRUCTION_HEAD = (
    "你可以调用以下工具。工具定义（JSON）：\n"
)

_TOOLS_INSTRUCTION_TAIL = (
    "\n当你需要调用工具时，整条回复必须是且只能是如下格式的一个 JSON 对象：\n"
    '{"tool_calls": [{"name": "<工具名>", "arguments": {<参数对象>}}]}\n'
    "严格禁止：JSON 前后的任何文字或解释、Markdown 代码块标记、"
    "<tool_calls> 之类的 XML/HTML 标签包裹。\n"
    "不需要调用工具时，直接正常用自然语言回答，不要提及工具格式。"
)


def tools_instruction(tools: Any) -> str:
    """Prompt instruction implementing OpenAI's ``tools`` (function calling)."""
    if not isinstance(tools, list) or not tools:
        return ""
    functions = []
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        function = tool.get("function") if tool.get("type") == "function" else tool
        if isinstance(function, dict) and function.get("name"):
            functions.append(
                {
                    "name": function.get("name"),
                    "description": function.get("description", ""),
                    "parameters": function.get("parameters", {}),
                }
            )
    if not functions:
        return ""
    rendered = json.dumps(functions, ensure_ascii=False)
    return _TOOLS_INSTRUCTION_HEAD + rendered + _TOOLS_INSTRUCTION_TAIL


def parse_tool_calls(text: str) -> list[dict[str, Any]] | None:
    """Parse a reply into OpenAI-format ``tool_calls``, or None.

    Accepts ``{"tool_calls": [...]}``, a bare single call
    ``{"name": ..., "arguments": ...}``, or a bare call array
    ``[{"name": ..., "arguments": ...}]``, with or without surrounding
    prose, code fences, or tag wrappers like ``<tool_calls>``. Scans every
    balanced JSON value in the text and returns the first that matches.
    """
    for value in iter_json_values(text):
        calls = _convert_tool_calls(value)
        if calls:
            return calls
    return None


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
