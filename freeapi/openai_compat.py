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

_ROLE_LABELS = {"system": "系统", "user": "用户", "assistant": "助手"}

_HISTORY_PREAMBLE = (
    "以下是一段对话记录。请作为「助手」直接回复最后一条「用户」消息，"
    "不要复述对话记录本身。"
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


def build_prompt(messages: list[dict[str, Any]]) -> str:
    """Flatten an OpenAI messages array into one prompt for a new conversation.

    A single user message passes through untouched; anything longer becomes a
    labelled transcript with an instruction to answer the last user turn.
    """
    turns = [
        (str(m.get("role", "user")), content_text(m.get("content")))
        for m in messages
    ]
    turns = [(role, text) for role, text in turns if text]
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
    decoder = json.JSONDecoder()
    for index, char in enumerate(text):
        if char not in "{[":
            continue
        try:
            value, _ = decoder.raw_decode(text[index:])
        except ValueError:
            continue
        return json.dumps(value, ensure_ascii=False)
    return None


def completion_id() -> str:
    return "chatcmpl-" + uuid.uuid4().hex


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
        "choices": [
            {"index": 0, "delta": delta, "finish_reason": finish_reason}
        ],
    }


def completion(
    cid: str,
    model: str,
    content: str,
    reasoning: str = "",
) -> dict[str, Any]:
    message: dict[str, Any] = {"role": "assistant", "content": content}
    if reasoning:
        message["reasoning_content"] = reasoning
    return {
        "id": cid,
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [
            {"index": 0, "message": message, "finish_reason": "stop"}
        ],
        "usage": {
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
        },
    }
