"""Interactive network-capture helper for adding a chatglm.cn (GLM) adapter.

This mirrors how the DeepSeek adapter was built: it opens a dedicated, visible
Chromium with a persistent profile (so a manual login sticks), installs a page
hook that tees every XHR/fetch request+response (including streamed SSE bodies)
into an in-page buffer, and periodically drains that buffer to a JSONL file.

Usage
-----
    python scripts/glm_capture.py

Then, in the browser window that opens:

1. Log in to https://chatglm.cn/ once (the login state is saved under the
   profile dir and reused next time).
2. Start a NEW conversation and send a short message (e.g. "你好"), wait for
   the full reply.
3. Send one more message in the same conversation (to see the follow-up
   request shape).
4. Optionally toggle deep-thinking / web-search and send again.
5. Come back to this terminal and press Enter to stop.

Everything is written to ``glm_capture.jsonl`` next to this script (override
with ``--out``). Each line is one JSON record; SSE bodies are captured raw so
we can reverse-engineer the streaming format. Send that file back.

Nothing is uploaded anywhere — the file stays on your machine. Review it before
sharing; request URLs and bodies may include a session/auth token, so treat it
as sensitive (redact ``Authorization`` / cookie-like values if unsure).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import time
from pathlib import Path

from playwright.async_api import async_playwright

CHAT_URL = "https://chatglm.cn/main?lang=zh"

# Only record requests whose URL contains one of these fragments, to keep the
# capture focused on the chat/generation API and avoid dumping every static
# asset. Broadened intentionally: we don't yet know GLM's exact endpoints, so
# match anything under its API namespaces plus obvious chat/stream keywords.
URL_FILTERS = [
    "/api/",
    "chat",
    "conversation",
    "stream",
    "sse",
    "completion",
    "generate",
    "message",
]

# The in-page hook. It records request method/url/headers/body and tees the
# response stream so SSE deltas are captured incrementally. Buffered records
# are drained from Python via __glmCaptureDrain().
HOOK_JS = r"""
(filters) => {
  if (window.__glmCapture) return;
  const CAP = 2000000;
  const store = { records: [], seq: 0 };
  window.__glmCapture = store;
  const match = (url) => {
    url = url || '';
    for (const f of filters) if (url.indexOf(f) !== -1) return true;
    return false;
  };
  const headerObj = (h) => {
    const o = {};
    try { h.forEach((v, k) => { o[k] = v; }); } catch (e) {}
    return o;
  };
  const newRec = (kind, method, url, reqHeaders, reqBody) => {
    const rec = {
      id: ++store.seq,
      kind,
      method,
      url,
      reqHeaders: reqHeaders || null,
      reqBody: typeof reqBody === 'string' ? reqBody.slice(0, CAP) : null,
      status: null,
      respHeaders: null,
      respBody: '',
      done: false,
      startedAt: Date.now(),
    };
    store.records.push(rec);
    return rec;
  };
  const origFetch = window.fetch;
  if (origFetch) {
    window.fetch = async function (input, init) {
      const url = typeof input === 'string' ? input : (input && input.url) || '';
      if (!match(url)) return origFetch.apply(this, arguments);
      const method =
        (init && init.method) || (input && input.method) || 'GET';
      let reqHeaders = null;
      try {
        const h = (init && init.headers) || (input && input.headers);
        if (h) reqHeaders = headerObj(new Headers(h));
      } catch (e) {}
      const reqBody = init && typeof init.body === 'string' ? init.body : null;
      const rec = newRec('fetch', method, url, reqHeaders, reqBody);
      let res;
      try {
        res = await origFetch.apply(this, arguments);
      } catch (e) {
        rec.done = true;
        rec.respBody = 'ERROR: ' + e;
        throw e;
      }
      rec.status = res.status;
      rec.respHeaders = headerObj(res.headers);
      try {
        const pair = res.body.tee();
        const dec = new TextDecoder();
        (async () => {
          const reader = pair[1].getReader();
          try {
            while (true) {
              const r = await reader.read();
              if (r.done) break;
              rec.respBody += dec.decode(r.value, { stream: true });
              if (rec.respBody.length > CAP)
                rec.respBody = rec.respBody.slice(rec.respBody.length - CAP);
            }
          } catch (e) {}
          rec.done = true;
        })();
        return new Response(pair[0], {
          status: res.status,
          statusText: res.statusText,
          headers: res.headers,
        });
      } catch (e) {
        rec.done = true;
        return res;
      }
    };
  }
  const XHR = window.XMLHttpRequest;
  if (XHR) {
    const openOrig = XHR.prototype.open;
    const sendOrig = XHR.prototype.send;
    const setHdrOrig = XHR.prototype.setRequestHeader;
    XHR.prototype.open = function (method, url) {
      this.__glmMethod = method;
      this.__glmUrl = url;
      this.__glmHeaders = {};
      return openOrig.apply(this, arguments);
    };
    XHR.prototype.setRequestHeader = function (k, v) {
      try { this.__glmHeaders[k] = v; } catch (e) {}
      return setHdrOrig.apply(this, arguments);
    };
    XHR.prototype.send = function (body) {
      const url = this.__glmUrl || '';
      if (!match(url)) return sendOrig.apply(this, arguments);
      const rec = newRec(
        'xhr',
        this.__glmMethod || 'GET',
        url,
        this.__glmHeaders || null,
        typeof body === 'string' ? body : null
      );
      const grab = () => {
        try {
          const t = this.responseText || '';
          rec.respBody = t.length > CAP ? t.slice(t.length - CAP) : t;
          rec.status = this.status;
        } catch (e) {}
      };
      this.addEventListener('progress', grab);
      const finish = () => {
        grab();
        rec.done = true;
      };
      this.addEventListener('load', finish);
      this.addEventListener('error', finish);
      this.addEventListener('abort', finish);
      return sendOrig.apply(this, arguments);
    };
  }
}
"""

DRAIN_JS = r"""
() => {
  const store = window.__glmCapture;
  if (!store) return [];
  const out = [];
  for (const rec of store.records) {
    // Emit finished records once, and refresh in-flight ones so long SSE
    // streams still get their partial body captured periodically.
    if (rec.__emitted && rec.done) continue;
    out.push(rec);
    if (rec.done) rec.__emitted = true;
  }
  return out;
}
"""


async def run(out_path: Path, profile_dir: Path) -> None:
    profile_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    print(f"[glm-capture] profile: {profile_dir}")
    print(f"[glm-capture] output:  {out_path}")

    async with async_playwright() as pw:
        context = await pw.chromium.launch_persistent_context(
            str(profile_dir),
            headless=False,
            viewport=None,
        )
        await context.add_init_script(
            f"({HOOK_JS})({json.dumps(URL_FILTERS)})"
        )
        page = context.pages[0] if context.pages else await context.new_page()
        await page.goto(CHAT_URL, wait_until="domcontentloaded")

        print(
            "\n[glm-capture] Browser is open. Log in if needed, then send a few\n"
            "              messages (new conversation, a follow-up, optionally\n"
            "              toggle 深度思考 / 联网搜索). Capturing in the\n"
            "              background...\n"
        )

        stop = asyncio.Event()

        async def wait_for_enter() -> None:
            await asyncio.get_event_loop().run_in_executor(
                None, input, "[glm-capture] Press Enter here to stop and save.\n"
            )
            stop.set()

        drain_task = asyncio.create_task(_drain_loop(page, out_path, stop))
        enter_task = asyncio.create_task(wait_for_enter())
        await stop.wait()
        drain_task.cancel()
        enter_task.cancel()
        # Final drain so the last SSE bytes land in the file.
        await _drain_once(page, out_path)
        await context.close()

    print(f"\n[glm-capture] Done. Records written to {out_path}")
    print("[glm-capture] Review it for tokens/cookies before sharing.")


async def _drain_loop(page, out_path: Path, stop: asyncio.Event) -> None:
    while not stop.is_set():
        try:
            await _drain_once(page, out_path)
        except Exception as exc:  # page navigations etc. — keep going
            print(f"[glm-capture] drain warning: {exc}")
        await asyncio.sleep(1.0)


async def _drain_once(page, out_path: Path) -> None:
    records = await page.evaluate(DRAIN_JS)
    if not records:
        return
    with out_path.open("a", encoding="utf-8") as fh:
        for rec in records:
            rec["capturedAt"] = time.time()
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    finished = sum(1 for r in records if r.get("done"))
    print(
        f"[glm-capture] flushed {len(records)} record(s) "
        f"({finished} finished)"
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--out",
        type=Path,
        default=Path(__file__).with_name("glm_capture.jsonl"),
        help="Output JSONL path (default: scripts/glm_capture.jsonl).",
    )
    parser.add_argument(
        "--profile-dir",
        type=Path,
        default=Path.home() / ".freeapi" / "profiles" / "glm",
        help="Persistent Chromium profile dir (default: ~/.freeapi/profiles/glm).",
    )
    args = parser.parse_args()
    asyncio.run(run(args.out, args.profile_dir))


if __name__ == "__main__":
    main()
