import json

from freeapi.adapters.bailian import parse_sse_answer, parse_sse_message


def _snapshot(deepthink: str, answer: str) -> str:
    content_list = [
        {"jsonPath": "/contentList/0/type", "content": "DeepThink"},
        {"jsonPath": "/contentList/0/content", "content": deepthink},
        {"jsonPath": "/contentList/0/status", "content": "RUNNING"},
        {"jsonPath": "/contentList/1/type", "content": "text"},
        {"jsonPath": "/contentList/1/content", "content": answer},
    ]
    inner = json.dumps({"data": {"messageList": [{"contentList": content_list}]}})
    outer = json.dumps({"data": [{"type": "JSON_TEXT", "value": inner}]})
    return "data:" + outer


def test_parse_sse_answer_skips_deepthink_and_takes_last_snapshot() -> None:
    raw = "\n\n".join(
        [
            _snapshot("thinking...", "你好"),
            _snapshot("thinking done", "你好！有什么我可以帮你的吗？"),
        ]
    )
    assert parse_sse_answer(raw) == "你好！有什么我可以帮你的吗？"


def test_parse_sse_answer_ignores_malformed_lines() -> None:
    raw = "\n".join(
        [
            "event: ping",
            "data:not-json",
            _snapshot("t", "final answer"),
            "data:",
        ]
    )
    assert parse_sse_answer(raw) == "final answer"


def test_parse_sse_answer_empty_when_only_deepthink() -> None:
    content_list = [
        {"jsonPath": "/contentList/0/type", "content": "DeepThink"},
        {"jsonPath": "/contentList/0/content", "content": "still reasoning"},
    ]
    inner = json.dumps({"data": {"messageList": [{"contentList": content_list}]}})
    outer = json.dumps({"data": [{"type": "JSON_TEXT", "value": inner}]})
    assert parse_sse_answer("data:" + outer) == ""


def test_parse_sse_message_returns_reasoning_and_answer() -> None:
    raw = "\n\n".join(
        [
            _snapshot("先想一想", "你"),
            _snapshot("先想一想，再回答", "你好！"),
        ]
    )
    assert parse_sse_message(raw) == ("先想一想，再回答", "你好！")


def test_materialize_image_data_url(tmp_path) -> None:
    import base64

    from freeapi.adapters.bailian import materialize_image

    payload = base64.b64encode(b"\x89PNG fake").decode()
    path = materialize_image(f"data:image/png;base64,{payload}", tmp_path)
    assert path.suffix == ".png"
    assert path.read_bytes() == b"\x89PNG fake"


def test_materialize_image_rejects_unknown_scheme(tmp_path) -> None:
    import pytest

    from freeapi.adapters.bailian import materialize_image

    with pytest.raises(ValueError):
        materialize_image("file:///etc/passwd", tmp_path)
