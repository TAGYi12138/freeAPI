from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
import urllib.request
from pathlib import Path

from .config import (
    DEFAULT_HOST,
    DEFAULT_PORT,
    DEFAULT_PROFILE_DIR,
    Settings,
    load_or_create_token,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="freeapi")
    sub = parser.add_subparsers(dest="command", required=True)

    serve = sub.add_parser("serve", help="start the local gateway")
    serve.add_argument("--port", type=int, default=DEFAULT_PORT)
    serve.add_argument("--profile", type=Path, default=DEFAULT_PROFILE_DIR)

    open_cmd = sub.add_parser(
        "open", help="open the Bailian page in the dedicated browser for manual login"
    )
    open_cmd.add_argument("--profile", type=Path, default=DEFAULT_PROFILE_DIR)

    send = sub.add_parser("send", help="send one message through a running gateway")
    send.add_argument("text")
    send.add_argument("--port", type=int, default=DEFAULT_PORT)

    sub.add_parser("token", help="print the local access token")

    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(name)s %(message)s")

    if args.command == "serve":
        return _serve(args.port, args.profile)
    if args.command == "open":
        return asyncio.run(_open(args.profile))
    if args.command == "send":
        return _send(args.text, args.port)
    if args.command == "token":
        print(load_or_create_token())
        return 0
    return 1


def _serve(port: int, profile: Path) -> int:
    import uvicorn

    from .gateway import create_app

    load_or_create_token()
    print(f"访问令牌可通过 `freeapi token` 查看；服务只监听 {DEFAULT_HOST}。")
    settings = Settings(port=port, profile_dir=profile)
    uvicorn.run(create_app(settings), host=DEFAULT_HOST, port=port, log_level="info")
    return 0


async def _open(profile: Path) -> int:
    from .adapters.bailian import EXPERIENCE_URL
    from .browser import BrowserController

    controller = BrowserController(profile)
    await controller.start()
    page = await controller.page()
    await page.goto(EXPERIENCE_URL, wait_until="domcontentloaded")
    print(f"已打开：{page.url}")
    print("请在浏览器中手工登录；关闭浏览器窗口或按 Ctrl+C 退出。")
    try:
        while controller.running:
            await asyncio.sleep(1)
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    finally:
        await controller.stop()
    return 0


def _send(text: str, port: int) -> int:
    token = load_or_create_token()
    base = f"http://{DEFAULT_HOST}:{port}"
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}

    def post(path: str, payload: dict) -> dict:
        request = urllib.request.Request(
            base + path, data=json.dumps(payload).encode("utf-8"), headers=headers
        )
        with urllib.request.urlopen(request) as response:
            return json.loads(response.read().decode("utf-8"))

    session = post("/v1/sessions", {"adapter": "bailian"})
    job = post(f"/v1/sessions/{session['id']}/messages", {"text": text})
    print(f"job: {job['job_id']}", file=sys.stderr)

    events = urllib.request.Request(
        f"{base}/v1/jobs/{job['job_id']}/events", headers=headers
    )
    with urllib.request.urlopen(events) as stream:
        event_name = ""
        for raw in stream:
            line = raw.decode("utf-8").rstrip("\n")
            if line.startswith("event: "):
                event_name = line[len("event: "):]
            elif line.startswith("data: "):
                data = json.loads(line[len("data: "):])
                if event_name == "response.delta":
                    print(data["text"], end="", flush=True)
                elif event_name == "response.completed":
                    print()
                elif event_name in {"job.failed", "human_action.required"}:
                    print(f"\n[{event_name}] {data}", file=sys.stderr)
                    return 1
                elif event_name == "stream.end":
                    return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
