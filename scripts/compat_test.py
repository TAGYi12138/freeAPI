"""Comprehensive OpenAI/LangChain compatibility tests for freeAPI's Devin adapter.

Start the visible gateway and sign in before running this script::

    freeapi serve --adapter devin --no-headless

Examples::

    python scripts/compat_test.py
    python scripts/compat_test.py --models devin-lite devin-swe-1.7-lightning
    python scripts/compat_test.py --all-models --allow-expensive
    python scripts/compat_test.py --skip-langchain --report compat-report.json

The default suite runs streaming and non-streaming requests for Lite and Normal.
Structured output, tool calling, and LangChain checks run only on --feature-model
(Lite by default), keeping the number of paid Devin sessions bounded.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import sys
import time
import traceback
from pathlib import Path
from typing import Any, Callable

BASE_URL = os.environ.get("FREEAPI_BASE_URL", "http://127.0.0.1:8765/v1")
DEFAULT_MODELS = ["devin-lite", "devin-normal"]
ALL_DEVIN_MODELS = [
    "devin-lite",
    "devin-normal",
    "devin-ultra",
    "devin-swe-1.7",
    "devin-swe-1.7-lightning",
    "devin-gpt-5.6",
    "devin-fusion",
]
EXPENSIVE_MODELS = {"devin-ultra", "devin-fusion"}

RESULTS: list[dict[str, Any]] = []
DELAY_RANGE: tuple[float, float] = (0.0, 0.0)
FAIL_FAST = False
RETRIES = 0
RETRY_BACKOFF = 60.0


def is_retryable(error: Exception) -> bool:
    text = f"{type(error).__name__}: {error}".lower()
    return any(
        marker in text
        for marker in (
            "ratelimit",
            "rate limit",
            "rate_limited",
            "status code: 429",
            "waiting for capacity",
            "server capacity",
            "high server load",
            "response stream did not start",
            "timeout",
            "timed out",
        )
    )


def access_token() -> str:
    env = os.environ.get("FREEAPI_TOKEN")
    if env:
        return env
    token_file = Path.home() / ".freeapi" / "token"
    if token_file.exists():
        value = token_file.read_text(encoding="utf-8").strip()
        if value:
            return value
    sys.exit("找不到访问令牌：请设置 FREEAPI_TOKEN 或先运行 freeapi serve。")


def run_case(name: str, fn: Callable[[], str | None]) -> None:
    if RESULTS and DELAY_RANGE[1] > 0:
        pause = random.uniform(*DELAY_RANGE)
        print(f"\n等待 {pause:.1f}s，避免连续创建 Devin 会话……")
        time.sleep(pause)
    print(f"\n=== {name} ===")
    started = time.time()
    result: dict[str, Any]
    for attempt in range(RETRIES + 1):
        try:
            detail = fn() or ""
            if attempt:
                detail = f"attempts={attempt + 1}; {detail}"
            result = {
                "name": name,
                "status": "PASS",
                "seconds": round(time.time() - started, 3),
                "detail": detail,
            }
            print(f"[PASS] {detail}")
            break
        except Exception as error:  # noqa: BLE001
            if attempt < RETRIES and is_retryable(error):
                pause = RETRY_BACKOFF * (2**attempt) + random.uniform(0, 5)
                print(
                    f"[RETRY {attempt + 1}/{RETRIES}] Devin 容量不足或超时："
                    f"{short(error, 180)}"
                )
                print(f"等待 {pause:.1f}s 后重试；SDK 隐式重试已关闭。")
                time.sleep(pause)
                continue
            traceback.print_exc()
            result = {
                "name": name,
                "status": "FAIL",
                "seconds": round(time.time() - started, 3),
                "detail": f"attempts={attempt + 1}; {str(error)[:460]}",
            }
            if FAIL_FAST:
                RESULTS.append(result)
                raise
            break
    RESULTS.append(result)


def short(value: Any, limit: int = 100) -> str:
    rendered = str(value).replace("\n", " ")
    return rendered if len(rendered) <= limit else rendered[: limit - 1] + "…"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Test freeAPI Devin models through OpenAI SDK and LangChain"
    )
    parser.add_argument("--models", nargs="+", default=None)
    parser.add_argument(
        "--all-models",
        action="store_true",
        help="test every known Devin model (requires --allow-expensive)",
    )
    parser.add_argument(
        "--allow-expensive",
        action="store_true",
        help="allow Ultra/Fusion requests, which can consume substantially more quota",
    )
    parser.add_argument(
        "--feature-model",
        default="devin-lite",
        help="model used for structured output, tools, and LangChain checks",
    )
    parser.add_argument("--skip-stream", action="store_true")
    parser.add_argument(
        "--skip-basic",
        action="store_true",
        help="skip per-model basic chat checks (useful when rerunning feature failures)",
    )
    parser.add_argument("--skip-structured", action="store_true")
    parser.add_argument("--skip-tools", action="store_true")
    parser.add_argument("--skip-langchain", action="store_true")
    parser.add_argument(
        "--plan-only",
        action="store_true",
        help="print the selected suite and estimated paid requests without calling Devin",
    )
    parser.add_argument("--fail-fast", action="store_true")
    parser.add_argument(
        "--timeout",
        type=float,
        default=600.0,
        help="timeout in seconds for each SDK request (default: 600)",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=10.0,
        help="minimum pause between paid test cases (default: 10)",
    )
    parser.add_argument(
        "--jitter",
        type=float,
        default=1.0,
        help="additional random pause (default: 1)",
    )
    parser.add_argument(
        "--retries",
        type=int,
        default=1,
        help="visible retries for capacity/rate-limit/timeouts (default: 1)",
    )
    parser.add_argument(
        "--retry-backoff",
        type=float,
        default=60.0,
        help="initial exponential retry delay in seconds (default: 60)",
    )
    parser.add_argument(
        "--report",
        type=Path,
        help="optionally write a JSON test report to this path",
    )
    args = parser.parse_args()
    if args.all_models and args.models:
        parser.error("--all-models and --models cannot be used together")
    args.models = ALL_DEVIN_MODELS if args.all_models else (args.models or DEFAULT_MODELS)
    requested = set(args.models) | {args.feature_model}
    expensive = sorted(requested & EXPENSIVE_MODELS)
    if expensive and not args.allow_expensive:
        parser.error(
            "expensive model(s) requested: "
            + ", ".join(expensive)
            + "; rerun with --allow-expensive"
        )
    if (
        args.timeout <= 0
        or args.delay < 0
        or args.jitter < 0
        or args.retries < 0
        or args.retry_backoff < 0
    ):
        parser.error("--timeout must be positive; delays cannot be negative")
    return args


def estimated_paid_requests(args: argparse.Namespace) -> int:
    per_model = 0 if args.skip_basic else 1 + (0 if args.skip_stream else 1)
    total = len(args.models) * per_model
    if not args.skip_structured:
        total += 2
    if not args.skip_tools:
        total += 2  # tool request + tool-result follow-up
    if not args.skip_langchain:
        total += 2 + (0 if args.skip_stream else 1)  # invoke + LCEL + optional stream
    return total


def main() -> int:
    args = parse_args()
    global DELAY_RANGE, FAIL_FAST, RETRIES, RETRY_BACKOFF
    DELAY_RANGE = (args.delay, args.delay + args.jitter)
    FAIL_FAST = args.fail_fast
    RETRIES = args.retries
    RETRY_BACKOFF = args.retry_backoff

    estimated = estimated_paid_requests(args)
    print(f"预计创建 {estimated} 个真实 Devin 测试会话。")
    if args.retries:
        print(
            f"容量不足时最多重试 {args.retries} 次；"
            f"最坏可能创建 {estimated * (args.retries + 1)} 个会话。"
        )
    if args.plan_only:
        print(f"模型：{', '.join(args.models)}")
        print(f"功能测试模型：{args.feature_model}")
        print("plan-only：未连接 freeAPI，也没有消耗 Devin 额度。")
        return 0

    try:
        import openai
        from openai import OpenAI
    except ImportError:
        sys.exit("缺少 OpenAI SDK，请运行：pip install openai")

    print(f"freeAPI: {BASE_URL}")
    print(f"OpenAI SDK: {openai.__version__}")
    print(f"模型: {', '.join(args.models)}")
    print(f"功能测试模型: {args.feature_model}")
    client = OpenAI(
        base_url=BASE_URL,
        api_key=access_token(),
        timeout=args.timeout,
        max_retries=0,
    )

    def test_models() -> str:
        ids = [item.id for item in client.models.list().data]
        missing = sorted(set(args.models) - set(ids))
        assert not missing, f"/v1/models 缺少：{missing}"
        return f"共 {len(ids)} 个模型；目标模型均已注册"

    run_case("GET /v1/models", test_models)

    for model in args.models:

        if args.skip_basic:
            continue

        def test_non_stream(model: str = model) -> str:
            response = client.chat.completions.create(
                model=model,
                messages=[
                    {
                        "role": "user",
                        "content": "只用一句简短中文说明你当前正在响应 API 兼容性测试。",
                    }
                ],
            )
            choice = response.choices[0]
            content = choice.message.content or ""
            assert content.strip(), "非流式回复内容为空"
            assert choice.finish_reason == "stop", choice.finish_reason
            reasoning = getattr(choice.message, "reasoning_content", None) or ""
            assert response.model == model, f"响应 model 不一致：{response.model}"
            return (
                f"content={short(content)!r}; reasoning_chars={len(reasoning)}; "
                f"finish={choice.finish_reason}"
            )

        run_case(f"非流式 [{model}]", test_non_stream)

        if not args.skip_stream:

            def test_stream(model: str = model) -> str:
                content_parts: list[str] = []
                reasoning_parts: list[str] = []
                finish_reasons: list[str] = []
                usage = None
                chunk_count = 0
                stream = client.chat.completions.create(
                    model=model,
                    messages=[
                        {
                            "role": "user",
                            "content": "依次输出三个词：红、绿、蓝。不要添加解释。",
                        }
                    ],
                    stream=True,
                    stream_options={"include_usage": True},
                )
                for chunk in stream:
                    chunk_count += 1
                    if chunk.usage is not None:
                        usage = chunk.usage
                    if not chunk.choices:
                        continue
                    choice = chunk.choices[0]
                    delta = choice.delta
                    if delta.content:
                        content_parts.append(delta.content)
                        print(delta.content, end="", flush=True)
                    reasoning = getattr(delta, "reasoning_content", None)
                    if reasoning:
                        reasoning_parts.append(reasoning)
                    if choice.finish_reason:
                        finish_reasons.append(choice.finish_reason)
                print()
                content = "".join(content_parts)
                assert content.strip(), "没有收到流式 answer delta"
                assert "stop" in finish_reasons, finish_reasons
                assert usage is not None, "stream_options.include_usage 未返回 usage"
                return (
                    f"chunks={chunk_count}; answer_chunks={len(content_parts)}; "
                    f"reasoning_chunks={len(reasoning_parts)}; content={short(content)!r}"
                )

            run_case(f"流式 SSE [{model}]", test_stream)

    feature_model = args.feature_model

    if not args.skip_structured:

        def test_json_object() -> str:
            response = client.chat.completions.create(
                model=feature_model,
                messages=[
                    {
                        "role": "user",
                        "content": "返回北京信息：city 为城市名，country 为国家名。",
                    }
                ],
                response_format={"type": "json_object"},
            )
            content = response.choices[0].message.content or ""
            value = json.loads(content)
            assert isinstance(value, dict), type(value)
            assert value.get("city"), value
            return json.dumps(value, ensure_ascii=False)

        run_case(f"结构化 json_object [{feature_model}]", test_json_object)

        def test_json_schema() -> str:
            schema = {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "sum": {"type": "integer"},
                },
                "required": ["name", "sum"],
                "additionalProperties": False,
            }
            response = client.chat.completions.create(
                model=feature_model,
                messages=[
                    {
                        "role": "user",
                        "content": "name 填 arithmetic，计算 17+25 并填入 sum。",
                    }
                ],
                response_format={
                    "type": "json_schema",
                    "json_schema": {
                        "name": "arithmetic_result",
                        "strict": True,
                        "schema": schema,
                    },
                },
            )
            value = json.loads(response.choices[0].message.content or "")
            assert value.get("name") == "arithmetic", value
            assert value.get("sum") == 42, value
            assert set(value) == {"name", "sum"}, value
            return json.dumps(value, ensure_ascii=False)

        run_case(f"结构化 json_schema [{feature_model}]", test_json_schema)

    if not args.skip_tools:
        weather_tool = {
            "type": "function",
            "function": {
                "name": "get_weather",
                "description": "查询指定城市的当前天气",
                "parameters": {
                    "type": "object",
                    "properties": {"city": {"type": "string"}},
                    "required": ["city"],
                    "additionalProperties": False,
                },
            },
        }

        def test_tools() -> str:
            first = client.chat.completions.create(
                model=feature_model,
                messages=[
                    {
                        "role": "user",
                        "content": (
                            "不要回答天气内容。必须调用 get_weather 查询上海天气；"
                            "工具参数 city 必须是上海。"
                        ),
                    }
                ],
                tools=[weather_tool],
                tool_choice={
                    "type": "function",
                    "function": {"name": "get_weather"},
                },
            )
            choice = first.choices[0]
            calls = choice.message.tool_calls or []
            assert calls, f"未产生 tool_calls，finish_reason={choice.finish_reason}"
            assert choice.finish_reason == "tool_calls", choice.finish_reason
            call = calls[0]
            assert call.function.name == "get_weather", call.function.name
            arguments = json.loads(call.function.arguments)
            assert arguments.get("city"), arguments

            second = client.chat.completions.create(
                model=feature_model,
                messages=[
                    {
                        "role": "user",
                        "content": "必须调用 get_weather 查询上海天气，不要直接回答。",
                    },
                    {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [call.model_dump(exclude_none=True)],
                    },
                    {
                        "role": "tool",
                        "tool_call_id": call.id,
                        "content": json.dumps(
                            {"city": "上海", "weather": "晴", "temp_c": 25},
                            ensure_ascii=False,
                        ),
                    },
                ],
                tools=[weather_tool],
                tool_choice="none",
            )
            final = second.choices[0].message.content or ""
            assert final.strip(), "回传工具结果后的最终回答为空"
            return f"{call.function.name}({arguments}) -> {short(final)!r}"

        run_case(f"工具调用两轮 [{feature_model}]", test_tools)

    if not args.skip_langchain:
        try:
            import langchain_openai
            from langchain_core.output_parsers import StrOutputParser
            from langchain_core.prompts import ChatPromptTemplate
            from langchain_openai import ChatOpenAI
        except ImportError:
            sys.exit("缺少 LangChain，请运行：pip install langchain-openai")

        print(f"LangChain OpenAI: {getattr(langchain_openai, '__version__', 'unknown')}")
        llm = ChatOpenAI(
            model=feature_model,
            base_url=BASE_URL,
            api_key=access_token(),
            timeout=args.timeout,
            max_retries=0,
        )

        def test_langchain_invoke() -> str:
            message = llm.invoke("只回复：LangChain invoke OK")
            assert str(message.content).strip(), repr(message)
            return f"content={short(message.content)!r}"

        run_case(f"LangChain invoke [{feature_model}]", test_langchain_invoke)

        if not args.skip_stream:

            def test_langchain_stream() -> str:
                chunks = list(llm.stream("只回复：LangChain stream OK"))
                content = "".join(str(chunk.content or "") for chunk in chunks)
                assert content.strip(), f"共 {len(chunks)} 个 chunk，但内容为空"
                return f"chunks={len(chunks)}; content={short(content)!r}"

            run_case(f"LangChain stream [{feature_model}]", test_langchain_stream)

        def test_langchain_lcel() -> str:
            chain = (
                ChatPromptTemplate.from_messages(
                    [
                        ("system", "回答不超过二十个汉字。"),
                        ("user", "{question}"),
                    ]
                )
                | llm
                | StrOutputParser()
            )
            output = chain.invoke({"question": "天空为什么是蓝色？"})
            assert output.strip(), repr(output)
            return short(output)

        run_case(f"LangChain LCEL [{feature_model}]", test_langchain_lcel)

    print("\n" + "=" * 76)
    failed = 0
    for result in RESULTS:
        passed = result["status"] == "PASS"
        failed += not passed
        mark = "✓" if passed else "✗"
        print(
            f"{mark} {result['status']:4} {result['seconds']:7.1f}s  "
            f"{result['name']}  {short(result['detail'], 70)}"
        )
    print(f"\n{len(RESULTS) - failed}/{len(RESULTS)} 通过，{failed} 失败")

    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        report = {
            "base_url": BASE_URL,
            "models": args.models,
            "feature_model": feature_model,
            "created_at": int(time.time()),
            "passed": len(RESULTS) - failed,
            "failed": failed,
            "results": RESULTS,
        }
        args.report.write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print(f"报告：{args.report.resolve()}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
