from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
import urllib.request
from pathlib import Path

from . import __version__
from .config import (
    DEFAULT_HOST,
    DEFAULT_PORT,
    DEFAULT_PROFILE_DIR,
    Settings,
    devin_profile_dir,
    load_or_create_token,
    profile_dir_for,
    validate_account_alias,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="freeapi")
    parser.add_argument("--version", action="version", version=f"freeapi {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    serve = sub.add_parser("serve", help="start the local gateway")
    serve.add_argument("--port", type=int, default=DEFAULT_PORT)
    serve.add_argument("--host", default=DEFAULT_HOST, help="host to bind to (default: 127.0.0.1)")
    serve.add_argument(
        "--adapter",
        default="all",
        help="adapter(s) to serve: all (default), a single one "
        "(deepseek / bailian / glm / devin / minimax) or a comma-separated "
        "list; requests are routed by model name",
    )
    serve.add_argument(
        "--model",
        default=None,
        help="default model when a request omits model; for Devin: devin-lite, "
        "devin-normal, devin-ultra, devin-swe-1.7, "
        "devin-swe-1.7-lightning, devin-gpt-5.6, or devin-fusion",
    )
    serve.add_argument(
        "--profile",
        type=Path,
        default=None,
        help="browser profile dir (default: ~/.freeapi/profiles/<adapter>)",
    )
    serve.add_argument(
        "--headless",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="run the browser headless (default; use --no-headless to show "
        "the window, e.g. to complete a login prompt)",
    )
    serve.add_argument(
        "--devin-accounts",
        default="",
        help="comma-separated Devin account aliases; each uses an isolated profile",
    )
    serve.add_argument(
        "--devin-pool-strategy",
        choices=("manual", "round-robin", "highest-balance", "smart"),
        default="round-robin",
        help="selection strategy when X-FreeAPI-Account is omitted",
    )

    open_cmd = sub.add_parser(
        "open", help="open the provider page in the dedicated browser for manual login"
    )
    open_cmd.add_argument(
        "--adapter",
        default="deepseek",
        help="provider adapter whose page to open "
        "(deepseek / bailian / glm / devin / minimax)",
    )
    open_cmd.add_argument(
        "--profile",
        type=Path,
        default=None,
        help="browser profile dir (default: ~/.freeapi/profiles/<adapter>)",
    )
    open_cmd.add_argument(
        "--account",
        default=None,
        help="Devin account alias (uses an isolated browser profile)",
    )

    send = sub.add_parser("send", help="send one message through a running gateway")
    send.add_argument("text")
    send.add_argument("--port", type=int, default=DEFAULT_PORT)
    send.add_argument("--account", default=None, help="Devin account alias")
    send.add_argument(
        "--think", action="store_true", help="also print the model's thinking trace"
    )

    chat = sub.add_parser(
        "chat",
        help="interactive multi-turn chat through a running gateway "
        "(streams thinking + answer)",
    )
    chat.add_argument("--port", type=int, default=DEFAULT_PORT)
    chat.add_argument("--account", default=None, help="Devin account alias")
    chat.add_argument(
        "--no-think", action="store_true", help="hide the model's thinking trace"
    )

    sub.add_parser("token", help="print the local access token")

    sniff = sub.add_parser(
        "sniff",
        help="open the page and record the model-inference network calls made "
        "while you send one message manually, for API analysis",
    )
    sniff.add_argument("--profile", type=Path, default=DEFAULT_PROFILE_DIR)
    sniff.add_argument(
        "--out",
        type=Path,
        default=Path("freeapi_sniff.json"),
        help="file to write the captured (redacted) requests to",
    )
    sniff.add_argument(
        "--seconds",
        type=int,
        default=90,
        help="how long to keep capturing after the page is ready",
    )
    sniff.add_argument(
        "--url",
        default=None,
        help="page to open (default: Bailian experience center)",
    )
    sniff.add_argument(
        "--host",
        action="append",
        default=None,
        help="hostname substring to capture; repeatable "
        "(default: Bailian hosts, or the --url host)",
    )

    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(name)s %(message)s")

    if args.command == "serve":
        return _serve(
            args.port,
            args.profile,
            headless=args.headless,
            adapter=args.adapter,
            host=args.host,
            model=args.model,
            devin_accounts=args.devin_accounts,
            devin_pool_strategy=args.devin_pool_strategy,
        )
    if args.command == "open":
        return asyncio.run(_open(args.profile, args.adapter, args.account))
    if args.command == "send":
        return _send(
            args.text, args.port, show_think=args.think, account=args.account
        )
    if args.command == "chat":
        return _chat(
            args.port, show_think=not args.no_think, account=args.account
        )
    if args.command == "token":
        print(load_or_create_token())
        return 0
    if args.command == "sniff":
        return asyncio.run(
            _sniff(args.profile, args.out, args.seconds, args.url, args.host)
        )
    return 1


def _serve(
    port: int,
    profile: Path | None,
    headless: bool = False,
    adapter: str = "all",
    host: str = DEFAULT_HOST,
    model: str | None = None,
    devin_accounts: str = "",
    devin_pool_strategy: str = "round-robin",
) -> int:
    import uvicorn

    from .adapters import ADAPTERS
    from .config import ALL_ADAPTERS
    from .gateway import create_app

    if adapter == "all":
        adapter_ids = list(ALL_ADAPTERS)
    else:
        adapter_ids = [a.strip() for a in adapter.split(",") if a.strip()]
    unknown = [a for a in adapter_ids if a not in ADAPTERS]
    if unknown or not adapter_ids:
        print(
            f"未知适配器：{', '.join(unknown) or adapter}"
            f"（可用：all, {', '.join(sorted(ADAPTERS))}）"
        )
        return 1
    if profile is not None and len(adapter_ids) > 1:
        print("--profile 只能配合单个适配器使用")
        return 1
    try:
        account_ids = list(
            dict.fromkeys(
                validate_account_alias(value)
                for value in devin_accounts.split(",")
                if value.strip()
            )
        )
    except ValueError as error:
        print(f"Invalid Devin account alias: {error}")
        return 1
    if account_ids and "devin" not in adapter_ids:
        print("--devin-accounts requires the devin adapter")
        return 1
    if account_ids and profile is not None:
        print("--profile cannot be combined with --devin-accounts")
        return 1
    if model:
        model_errors: list[str] = []
        matched = False
        for adapter_id in adapter_ids:
            try:
                ADAPTERS[adapter_id].build_options(model, {})
                matched = True
                break
            except ValueError as error:
                model_errors.append(str(error))
        if not matched:
            print(f"不支持默认模型 {model}：{'；'.join(model_errors)}")
            return 1
    load_or_create_token()
    print(f"访问令牌可通过 `freeapi token` 查看；服务监听 {host}。")
    print(f"服务适配器：{', '.join(adapter_ids)}（按模型名自动路由）")
    for adapter_id in adapter_ids:
        known = ", ".join(ADAPTERS[adapter_id].known_models)
        print(f"{adapter_id} 模型：{known}")
    if model:
        print(f"请求未填写 model 时默认使用：{model}")
    if "devin" in adapter_ids:
        shown_accounts = account_ids or ["default"]
        print(
            "Devin accounts: "
            + ", ".join(shown_accounts)
            + f" (strategy: {devin_pool_strategy})"
        )
    settings = Settings(
        host=host,
        port=port,
        profile_dir=profile or profile_dir_for(adapter_ids[0]),
        headless=headless,
        adapter=adapter_ids[0],
        adapters=adapter_ids,
        default_model=model or "",
        devin_accounts=account_ids,
        devin_pool_strategy=devin_pool_strategy,
    )
    uvicorn.run(create_app(settings), host=host, port=port, log_level="info")
    return 0


async def _open(
    profile: Path | None,
    adapter: str = "deepseek",
    account: str | None = None,
) -> int:
    from .adapters import ADAPTERS
    from .browser import BrowserController

    if adapter not in ADAPTERS:
        print(f"未知适配器：{adapter}（可用：{', '.join(sorted(ADAPTERS))}）")
        return 1
    if account is not None and adapter != "devin":
        print("--account is currently supported only with --adapter devin")
        return 1
    try:
        account_id = validate_account_alias(account) if account else None
    except ValueError as error:
        print(f"Invalid Devin account alias: {error}")
        return 1
    adapter_cls = ADAPTERS[adapter]
    controller = BrowserController(
        profile
        or (devin_profile_dir(account_id) if account_id else profile_dir_for(adapter)),
        target_url_fragment=adapter_cls.url_fragment,
    )
    await controller.start()
    page = await controller.page()
    await page.goto(adapter_cls.target_url, wait_until="domcontentloaded")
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


_DIM = "\033[2m"
_RESET = "\033[0m"


class _GatewayClient:
    def __init__(self, port: int, account: str | None = None) -> None:
        token = load_or_create_token()
        self.base = f"http://{DEFAULT_HOST}:{port}"
        self.headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        }
        if account:
            self.headers["X-FreeAPI-Account"] = validate_account_alias(account)

    def post(self, path: str, payload: dict) -> dict:
        request = urllib.request.Request(
            self.base + path,
            data=json.dumps(payload).encode("utf-8"),
            headers=self.headers,
        )
        with urllib.request.urlopen(request) as response:
            return json.loads(response.read().decode("utf-8"))

    def create_session(self) -> str:
        return self.post("/v1/sessions", {})["id"]

    def stream_job(self, session_id: str, text: str, show_think: bool) -> int:
        """Send one message and stream its reply to stdout. Thinking-trace
        deltas are printed dimmed; the answer is printed normally."""
        job = self.post(f"/v1/sessions/{session_id}/messages", {"text": text})
        print(f"job: {job['job_id']}", file=sys.stderr)

        events = urllib.request.Request(
            f"{self.base}/v1/jobs/{job['job_id']}/events", headers=self.headers
        )
        color = sys.stdout.isatty()
        in_think = False
        with urllib.request.urlopen(events) as stream:
            event_name = ""
            for raw in stream:
                line = raw.decode("utf-8").rstrip("\n")
                if line.startswith("event: "):
                    event_name = line[len("event: "):]
                    continue
                if not line.startswith("data: "):
                    continue
                data = json.loads(line[len("data: "):])
                if event_name == "response.delta":
                    reasoning = data.get("channel") == "reasoning"
                    if reasoning and not show_think:
                        continue
                    if reasoning and not in_think:
                        in_think = True
                        print(f"{_DIM if color else ''}[思考]", flush=True)
                    elif not reasoning and in_think:
                        in_think = False
                        print(f"\n{_RESET if color else ''}[回复]", flush=True)
                    print(data["text"], end="", flush=True)
                elif event_name == "response.completed":
                    if color and in_think:
                        print(_RESET, end="")
                    print()
                elif event_name in {"job.failed", "human_action.required"}:
                    if color and in_think:
                        print(_RESET, end="")
                    print(f"\n[{event_name}] {data}", file=sys.stderr)
                    return 1
                elif event_name == "stream.end":
                    return 0
        return 0


def _send(
    text: str,
    port: int,
    show_think: bool = False,
    account: str | None = None,
) -> int:
    try:
        client = _GatewayClient(port, account)
    except ValueError as error:
        print(f"Invalid Devin account alias: {error}", file=sys.stderr)
        return 1
    session_id = client.create_session()
    return client.stream_job(session_id, text, show_think)


def _chat(
    port: int, show_think: bool = True, account: str | None = None
) -> int:
    try:
        client = _GatewayClient(port, account)
    except ValueError as error:
        print(f"Invalid Devin account alias: {error}", file=sys.stderr)
        return 1
    session_id = client.create_session()
    print(
        "多轮对话模式：直接输入内容发送（上下文由页面会话自动保持）；"
        "/exit 或 Ctrl+C 退出。",
        file=sys.stderr,
    )
    while True:
        try:
            text = input("你> ").strip()
        except (EOFError, KeyboardInterrupt):
            print(file=sys.stderr)
            return 0
        if not text:
            continue
        if text in {"/exit", "/quit"}:
            return 0
        try:
            client.stream_job(session_id, text, show_think)
        except KeyboardInterrupt:
            print("\n（已中断本轮输出）", file=sys.stderr)
        except OSError as error:
            print(f"请求失败：{error}", file=sys.stderr)


# Only these hosts carry the console's business/model API traffic; everything
# else (analytics, logging, monitoring pixels) is noise for API analysis.
_SNIFF_HOST_ALLOW = (
    "bailian-cs.console.aliyun.com",
    "bailian.console.aliyun.com",
    "dashscope",
)
# Drop obvious telemetry/logging endpoints even on allowed hosts.
_SNIFF_URL_DENY = ("/track", "log.aliyuncs.com", "arms-retcode", "aplus", "/aes.")
# Request/response headers that may carry credentials are never written out.
_SNIFF_HEADER_REDACT = {"cookie", "authorization", "set-cookie", "x-csrf-token"}


def _sniff_wanted(url: str, hosts: tuple[str, ...] = _SNIFF_HOST_ALLOW) -> bool:
    if any(bad in url for bad in _SNIFF_URL_DENY):
        return False
    return any(host in url for host in hosts)


def _sniff_headers(headers: dict) -> dict:
    return {
        k: ("<redacted>" if k.lower() in _SNIFF_HEADER_REDACT else v)
        for k, v in headers.items()
    }


# Injected before any page script runs. It wraps fetch / EventSource / XHR so
# that streaming (SSE) response bodies — which Playwright's response.text()
# cannot read while the connection stays open — are teed into a global buffer
# we read back at the end. Credential headers are never recorded here.
_SNIFF_INIT_JS = r"""
(() => {
  if (window.__freeapiSniff) return;
  const store = [];
  window.__freeapiSniff = store;
  const REDACT = new Set([
    'cookie', 'authorization', 'set-cookie', 'x-csrf-token',
  ]);
  const cleanHeaders = (h) => {
    const out = {};
    try {
      if (h && typeof h.forEach === 'function') {
        h.forEach((v, k) => {
          out[k] = REDACT.has(String(k).toLowerCase()) ? '<redacted>' : v;
        });
      } else if (h && typeof h === 'object') {
        for (const k of Object.keys(h)) {
          out[k] = REDACT.has(k.toLowerCase()) ? '<redacted>' : h[k];
        }
      }
    } catch (e) {}
    return out;
  };

  const origFetch = window.fetch;
  window.fetch = function (input, init) {
    const url = typeof input === 'string' ? input : (input && input.url) || '';
    const method =
      (init && init.method) || (input && input.method) || 'GET';
    const body = (init && init.body) || null;
    const rec = {
      via: 'fetch',
      url,
      method,
      body: typeof body === 'string' ? body.slice(0, 20000) : null,
      headers: cleanHeaders(init && init.headers),
      chunks: [],
      done: false,
    };
    store.push(rec);
    return origFetch.apply(this, arguments).then((resp) => {
      try {
        rec.status = resp.status;
        const ct = resp.headers.get('content-type') || '';
        rec.contentType = ct;
        if (
          resp.body &&
          (ct.includes('event-stream') ||
            ct.includes('json') ||
            ct.includes('text'))
        ) {
          const cloned = resp.clone();
          const reader = cloned.body.getReader();
          const dec = new TextDecoder();
          const pump = () =>
            reader.read().then(({ done, value }) => {
              if (done) {
                rec.done = true;
                return;
              }
              if (rec.chunks.join('').length < 40000) {
                rec.chunks.push(dec.decode(value, { stream: true }));
              }
              return pump();
            });
          pump().catch(() => {});
        }
      } catch (e) {}
      return resp;
    });
  };

  const OrigES = window.EventSource;
  if (OrigES) {
    window.EventSource = function (url, config) {
      const rec = { via: 'eventsource', url, method: 'GET', chunks: [] };
      store.push(rec);
      const es = new OrigES(url, config);
      es.addEventListener('message', (ev) => {
        if (rec.chunks.join('').length < 40000) rec.chunks.push(ev.data);
      });
      return es;
    };
    window.EventSource.prototype = OrigES.prototype;
  }

  const XHR = window.XMLHttpRequest;
  if (XHR) {
    const openOrig = XHR.prototype.open;
    const sendOrig = XHR.prototype.send;
    const setHdrOrig = XHR.prototype.setRequestHeader;
    XHR.prototype.open = function (method, url) {
      this.__rec = { via: 'xhr', method, url, headers: {}, chunks: [] };
      store.push(this.__rec);
      return openOrig.apply(this, arguments);
    };
    XHR.prototype.setRequestHeader = function (k, v) {
      if (this.__rec) {
        this.__rec.headers[k] = REDACT.has(String(k).toLowerCase())
          ? '<redacted>'
          : v;
      }
      return setHdrOrig.apply(this, arguments);
    };
    XHR.prototype.send = function (body) {
      const rec = this.__rec;
      if (rec) {
        rec.body = typeof body === 'string' ? body.slice(0, 20000) : null;
        let lastLen = 0;
        // responseText grows as the stream arrives; sample the tail on each
        // progress event so we capture streaming XHR bodies too.
        this.addEventListener('progress', () => {
          try {
            const t = this.responseText || '';
            if (t.length > lastLen && rec.chunks.join('').length < 40000) {
              rec.chunks.push(t.slice(lastLen));
              lastLen = t.length;
            }
          } catch (e) {}
        });
        this.addEventListener('load', () => {
          try {
            rec.status = this.status;
            rec.contentType = this.getResponseHeader('content-type') || '';
            const t = this.responseText || '';
            if (t.length > lastLen && rec.chunks.join('').length < 40000) {
              rec.chunks.push(t.slice(lastLen));
            }
          } catch (e) {}
        });
      }
      return sendOrig.apply(this, arguments);
    };
  }

  const OrigWS = window.WebSocket;
  if (OrigWS) {
    window.WebSocket = function (url, protocols) {
      const rec = { via: 'websocket', url, method: 'WS', chunks: [] };
      store.push(rec);
      const ws = protocols ? new OrigWS(url, protocols) : new OrigWS(url);
      ws.addEventListener('message', (ev) => {
        try {
          if (typeof ev.data === 'string' && rec.chunks.join('').length < 40000) {
            rec.chunks.push(ev.data);
          }
        } catch (e) {}
      });
      const sendOrig = ws.send;
      ws.send = function (data) {
        try {
          if (typeof data === 'string') {
            (rec.sent = rec.sent || []).push(data.slice(0, 4000));
          }
        } catch (e) {}
        return sendOrig.apply(this, arguments);
      };
      return ws;
    };
    window.WebSocket.prototype = OrigWS.prototype;
  }
})();
"""


async def _sniff(
    profile: Path,
    out: Path,
    seconds: int,
    url: str | None = None,
    hosts: list[str] | None = None,
) -> int:
    from urllib.parse import urlparse

    from .adapters.bailian import EXPERIENCE_URL, BailianAdapter
    from .browser import BrowserController

    target_url = url or EXPERIENCE_URL
    page_host = urlparse(target_url).hostname or ""
    if hosts:
        allow: tuple[str, ...] = tuple(hosts)
    elif url:
        # Default for a custom page: capture same-site traffic. Strip a
        # leading "www."/"chat." style label so api.* subdomains match too.
        parts = page_host.split(".")
        allow = (".".join(parts[-2:]) if len(parts) >= 2 else page_host,)
    else:
        allow = _SNIFF_HOST_ALLOW

    controller = BrowserController(profile, target_url_fragment=page_host)
    await controller.start()
    page = await controller.page()

    records: list[dict] = []

    def on_request(request) -> None:  # type: ignore[no-untyped-def]
        if request.resource_type not in ("xhr", "fetch", "eventsource"):
            return
        if not _sniff_wanted(request.url, allow):
            return
        entry: dict = {
            "kind": "request",
            "method": request.method,
            "url": request.url,
            "headers": _sniff_headers(request.headers),
        }
        try:
            if request.post_data:
                entry["post_data"] = request.post_data
        except Exception:
            pass
        records.append(entry)

    async def on_response(response) -> None:  # type: ignore[no-untyped-def]
        if not _sniff_wanted(response.url, allow):
            return
        entry: dict = {
            "kind": "response",
            "status": response.status,
            "url": response.url,
            "headers": _sniff_headers(response.headers),
        }
        try:
            body = await response.text()
            entry["body"] = body[:20000]
        except Exception:
            pass
        records.append(entry)

    page.on("request", on_request)
    page.on("response", lambda r: asyncio.create_task(on_response(r)))

    await page.add_init_script(_SNIFF_INIT_JS)
    await page.goto(target_url, wait_until="domcontentloaded")
    if url is None:
        adapter = BailianAdapter()
        try:
            await adapter.wait_for_input(page, timeout_s=40)
        except Exception:
            print(
                "输入框未出现，可能需要先登录；仍会继续抓包。", file=sys.stderr
            )

    print("=" * 60, file=sys.stderr)
    print("请在弹出的浏览器里手工输入一句话并发送（例如“你好”）。", file=sys.stderr)
    print(f"将持续抓包 {seconds} 秒，然后写入 {out}。", file=sys.stderr)
    print("=" * 60, file=sys.stderr)

    remaining = seconds
    while remaining > 0 and controller.running:
        await asyncio.sleep(1)
        remaining -= 1

    injected: list = []
    if controller.running:
        try:
            injected = await page.evaluate("() => window.__freeapiSniff || []")
        except Exception:
            injected = []
    for rec in injected:
        rec["kind"] = "injected"
        records.append(rec)

    out.write_text(json.dumps(records, ensure_ascii=False, indent=1), encoding="utf-8")
    print(
        f"已写入 {len(records)} 条记录（含 {len(injected)} 条页面内捕获）到 {out}"
        "（cookie/authorization 已脱敏）。",
        file=sys.stderr,
    )
    await controller.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
