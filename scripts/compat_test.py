"""兼容性测试：OpenAI SDK / 多模型 / LangChain，针对本地 freeAPI 网关。

用法（先启动 `freeapi serve --adapter deepseek` 并已登录）：

    pip install openai langchain-openai
    python scripts/compat_test.py                 # 全部测试
    python scripts/compat_test.py --skip-langchain
    python scripts/compat_test.py --models deepseek-v4-flash

每个用例独立计时、独立捕获异常，最后打印汇总表。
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

BASE_URL = os.environ.get("FREEAPI_BASE_URL", "http://127.0.0.1:8765/v1")
DEFAULT_MODELS = [
    "deepseek-v4-flash",
    "deepseek-v4-pro",
    "deepseek-chat",      # 旧别名 -> flash
    "deepseek-reasoner",  # 旧别名 -> flash + 深度思考
]

RESULTS: list[tuple[str, str, float, str]] = []
DELAY_RANGE: tuple[float, float] = (0.0, 0.0)


def token() -> str:
    env = os.environ.get("FREEAPI_TOKEN")
    if env:
        return env
    token_file = Path.home() / ".freeapi" / "token"
    if token_file.exists():
        return token_file.read_text(encoding="utf-8").strip()
    sys.exit("找不到访问令牌：请设置 FREEAPI_TOKEN 或先运行 freeapi serve。")


def run(name: str, fn) -> None:
    if RESULTS and DELAY_RANGE[1] > 0:
        pause = random.uniform(*DELAY_RANGE)
        print(f"\n(等待 {pause:.0f}s 避免触发限速...)")
        time.sleep(pause)
    print(f"\n=== {name} ===")
    start = time.time()
    try:
        detail = fn() or ""
        RESULTS.append((name, "PASS", time.time() - start, detail))
        print(f"[PASS] {detail}")
    except Exception as error:  # noqa: BLE001
        traceback.print_exc()
        RESULTS.append((name, "FAIL", time.time() - start, str(error)[:120]))


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--models", nargs="*", default=DEFAULT_MODELS)
    parser.add_argument("--skip-langchain", action="store_true")
    parser.add_argument("--skip-tools", action="store_true")
    parser.add_argument(
        "--delay", type=float, default=15.0,
        help="用例之间的最小间隔秒数（默认15，会另加随机抖动）",
    )
    parser.add_argument(
        "--jitter", type=float, default=10.0,
        help="在 --delay 基础上额外叠加的随机秒数上限（默认10）",
    )
    args = parser.parse_args()

    global DELAY_RANGE
    DELAY_RANGE = (args.delay, args.delay + max(args.jitter, 0.0))

    from openai import OpenAI

    client = OpenAI(base_url=BASE_URL, api_key=token())

    def t_models():
        ids = [m.id for m in client.models.list().data]
        assert ids, "models 列表为空"
        return f"models: {ids}"

    run("GET /v1/models", t_models)

    for model in args.models:
        def t_basic(model=model):
            resp = client.chat.completions.create(
                model=model,
                messages=[{"role": "user", "content": "用一句话介绍你自己。"}],
            )
            msg = resp.choices[0].message
            assert msg.content and msg.content.strip(), "回复为空"
            reasoning = getattr(msg, "reasoning_content", None)
            return (
                f"content={msg.content[:60]!r}"
                + (f" reasoning={len(reasoning)}字" if reasoning else "")
            )

        run(f"非流式对话 [{model}]", t_basic)

    def t_stream():
        pieces, reason_pieces = [], []
        stream = client.chat.completions.create(
            model=args.models[0],
            messages=[{"role": "user", "content": "从1数到5"}],
            stream=True,
        )
        for chunk in stream:
            delta = chunk.choices[0].delta
            if delta.content:
                pieces.append(delta.content)
            rc = getattr(delta, "reasoning_content", None)
            if rc:
                reason_pieces.append(rc)
        assert pieces, "没有收到流式内容"
        return f"{len(pieces)} 个内容块, {len(reason_pieces)} 个思考块"

    run("流式对话 (stream=True)", t_stream)

    def t_multiturn():
        resp = client.chat.completions.create(
            model=args.models[0],
            messages=[
                {"role": "system", "content": "你叫小助手，回答尽量简短。"},
                {"role": "user", "content": "我叫小明"},
                {"role": "assistant", "content": "你好小明！"},
                {"role": "user", "content": "我叫什么名字？"},
            ],
        )
        content = resp.choices[0].message.content or ""
        assert "小明" in content, f"上下文丢失: {content[:80]!r}"
        return content[:60]

    run("多轮消息拼接（system + 历史）", t_multiturn)

    def t_json():
        resp = client.chat.completions.create(
            model=args.models[0],
            messages=[{"role": "user", "content": "给我北京的城市名和人口（万），JSON"}],
            response_format={"type": "json_object"},
        )
        data = json.loads(resp.choices[0].message.content)
        assert isinstance(data, dict)
        return json.dumps(data, ensure_ascii=False)[:80]

    run("response_format=json_object", t_json)

    def t_extra_body():
        resp = client.chat.completions.create(
            model="deepseek-v4-flash",
            messages=[{"role": "user", "content": "1+1=?"}],
            extra_body={"enable_thinking": True},
        )
        msg = resp.choices[0].message
        assert msg.content
        reasoning = getattr(msg, "reasoning_content", None)
        return f"reasoning={'有' if reasoning else '无'}"

    run("extra_body enable_thinking=True", t_extra_body)

    if not args.skip_tools:
        def t_tools():
            tools = [{
                "type": "function",
                "function": {
                    "name": "get_weather",
                    "description": "查询某城市当前天气",
                    "parameters": {
                        "type": "object",
                        "properties": {"city": {"type": "string"}},
                        "required": ["city"],
                    },
                },
            }]
            resp = client.chat.completions.create(
                model=args.models[0],
                messages=[{"role": "user", "content": "上海现在天气怎么样？"}],
                tools=tools,
            )
            choice = resp.choices[0]
            calls = choice.message.tool_calls or []
            assert calls and choice.finish_reason == "tool_calls", (
                f"未触发工具调用: finish_reason={choice.finish_reason}"
            )
            call = calls[0]
            args_ = json.loads(call.function.arguments)
            # 第二轮：回传工具结果
            resp2 = client.chat.completions.create(
                model=args.models[0],
                messages=[
                    {"role": "user", "content": "上海现在天气怎么样？"},
                    {"role": "assistant", "tool_calls": [call.model_dump()]},
                    {
                        "role": "tool",
                        "tool_call_id": call.id,
                        "content": '{"weather":"晴","temp_c":25}',
                    },
                ],
                tools=tools,
            )
            final = resp2.choices[0].message.content or ""
            assert final
            return f"call={call.function.name}({args_}) -> {final[:50]!r}"

        run("工具调用（两轮）", t_tools)

    if not args.skip_langchain:
        def t_langchain():
            import langchain_openai
            from langchain_openai import ChatOpenAI

            print(f"langchain-openai 版本: {langchain_openai.__version__}")
            llm = ChatOpenAI(
                model=args.models[0], base_url=BASE_URL, api_key=token()
            )
            msg = llm.invoke("用一个词形容大海")
            print(f"invoke 原始返回: content={msg.content!r}")
            print(f"response_metadata: {msg.response_metadata}")
            assert msg.content, f"invoke 内容为空: {msg!r}"
            raw_chunks = list(llm.stream("从1数到3"))
            for i, c in enumerate(raw_chunks[:8]):
                print(f"stream chunk[{i}]: content={c.content!r} "
                      f"extras={c.additional_kwargs}")
            chunks = [c.content for c in raw_chunks if c.content]
            assert chunks, f"LangChain 流式无内容（共{len(raw_chunks)}个原始块）"
            return f"invoke={msg.content[:30]!r}, stream={len(chunks)}块"

        run("LangChain ChatOpenAI（invoke + stream）", t_langchain)

        def t_langchain_chain():
            from langchain_core.output_parsers import StrOutputParser
            from langchain_core.prompts import ChatPromptTemplate
            from langchain_openai import ChatOpenAI

            llm = ChatOpenAI(
                model=args.models[0], base_url=BASE_URL, api_key=token()
            )
            chain = (
                ChatPromptTemplate.from_messages(
                    [("system", "回答不超过10个字"), ("user", "{q}")]
                )
                | llm
                | StrOutputParser()
            )
            out = chain.invoke({"q": "天空为什么是蓝的？"})
            print(f"LCEL 原始返回: {out!r}")
            assert out.strip(), f"LCEL 输出为空: {out!r}"
            return out[:50]

        run("LangChain LCEL 链", t_langchain_chain)

    print("\n" + "=" * 62)
    failed = 0
    for name, status, secs, detail in RESULTS:
        mark = "✓" if status == "PASS" else "✗"
        failed += status == "FAIL"
        print(f"{mark} {status:4} {secs:6.1f}s  {name}  {detail[:60]}")
    print(f"\n{len(RESULTS) - failed}/{len(RESULTS)} 通过")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
