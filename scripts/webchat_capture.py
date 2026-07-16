"""Generic network-capture helper for reverse-engineering a web-chat API.

This is a site-agnostic version of ``scripts/glm_capture.py``: point it at any
AI chat website, log in by hand (including GitHub / other OAuth logins), send a
few messages, and it tees every XHR/fetch request+response (including streamed
SSE bodies) into a JSONL file so the chat/generation protocol can be studied
before writing an adapter.

It opens a dedicated, visible Chromium with a persistent profile (so a manual
login sticks and is reused next time). The capture hook is installed on every
page/frame in the context, so it keeps working across in-tab redirects and
OAuth pop-up windows. Records are drained periodically from every open page.

Usage
-----
    # capture a new site that you log into with GitHub
    python scripts/webchat_capture.py \
        --url https://chat.example.com/ \
        --name example

Then, in the browser window that opens:

1. Log in once. If the site uses "Sign in with GitHub", click it and complete
   the GitHub OAuth flow (username/password + 2FA + "Authorize") by hand. The
   login state is saved under the profile dir and reused next time, so you only
   do this once. GitHub's own pages are not recorded (see ``--url-filter``);
   only the target site's API traffic is.
2. Start a NEW conversation and send a short message (e.g. "hello"); wait for
   the full reply to finish streaming.
3. Send one more message in the same conversation (to see the follow-up
   request shape).
4. Optionally toggle any modes the site offers (deep thinking / web search /
   model switch) and send again.
5. Come back to this terminal and press Enter to stop and save.

Everything is written to ``<name>_capture.jsonl`` next to this script (override
with ``--out``). Each line is one JSON record; SSE bodies are captured raw so
the streaming format can be reverse-engineered.

Nothing is uploaded anywhere — the file stays on your machine. Review it before
sharing: request URLs, headers and bodies may include session/auth tokens or
cookie-like values, so treat it as sensitive and redact ``Authorization`` /
``Cookie`` / token fields if unsure.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import time
from pathlib import Path

from playwright.async_api import async_playwright

# Default URL fragments to record, chosen to catch the chat/generation API of
# an unknown site while skipping static assets. Extend with --url-filter, or
# use --all to record every request regardless of URL.
DEFAULT_URL_FILTERS = [
    "/api/",
    "/v1/",
    "/v2/",
    "chat",
    "conversation",
    "stream",
    "sse",
    "completion",
    "generate",
    "message",
    "prompt",
    "assistant",
    "inference",
]

# The in-page hook. It records request method/url/headers/body and tees the
# response stream so SSE deltas are captured incrementally. Buffered records
# are drained from Python via the drain script. Namespaced under
# window.__freeapiCapture so it is site-independent.
HOOK_JS = r"""
(cfg) => {
  if (window.__freeapiCapture) return;
  const filters = cfg.filters || [];
  const captureAll = !!cfg.all;
  const CAP = 2000000;
  const store = { records: [], seq: 0 };
  window.__freeapiCapture = store;
  const match = (url) => {
    if (captureAll) return true;
    url = url || '';
    for (const f of filters) if (url.indexOf(f) !== -1) return true;
    return false;
  };
  const headerObj = (h) => {
    const o = {};
    try { h.forEach((v, k) => { o[k] = v; }); } catch (e) {}
    return o;
  };
  const BODYLESS = { GET: 1, HEAD: 1 };
  // Summarise a multipart/binary body without recording attachment bytes or
  // sensitive values: keep only field names, types and sizes.
  const describeFormData = (fd) => {
    const fields = [];
    try {
      fd.forEach((v, k) => {
        if (typeof v === 'string') {
          fields.push({ name: k, type: 'text', size: v.length });
        } else {
          fields.push({
            name: k,
            type: (v && v.type) || 'file',
            size: (v && v.size) || 0,
            filename: (v && v.name) || null,
          });
        }
      });
    } catch (e) {}
    return { __capBody: 'FormData', fields };
  };
  // Fill rec.reqBody following the priority order documented in the adapter
  // guide. String / URLSearchParams are read synchronously; a Request body is
  // read from a clone() so the real request is never consumed. Capture must
  // never throw into the page's own request path.
  const captureBody = (rec, init, input, method) => {
    try {
      const body = init && init.body;
      if (typeof body === 'string') {
        rec.reqBody = body.slice(0, CAP);
        return;
      }
      if (body && typeof URLSearchParams !== 'undefined'
          && body instanceof URLSearchParams) {
        rec.reqBody = body.toString().slice(0, CAP);
        return;
      }
      if (body && typeof FormData !== 'undefined' && body instanceof FormData) {
        rec.reqBody = JSON.stringify(describeFormData(body)).slice(0, CAP);
        return;
      }
      if (body && typeof Blob !== 'undefined' && body instanceof Blob) {
        rec.reqBody = JSON.stringify({
          __capBody: 'Blob',
          type: body.type || null,
          size: body.size || 0,
        }).slice(0, CAP);
        return;
      }
      if (typeof Request !== 'undefined' && input instanceof Request
          && !BODYLESS[(method || 'GET').toUpperCase()]) {
        input.clone().text().then((text) => {
          if (typeof text === 'string' && text.length) {
            rec.reqBody = text.slice(0, CAP);
          }
        }).catch(() => {});
      }
    } catch (e) {}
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
      const rec = newRec('fetch', method, url, reqHeaders, null);
      captureBody(rec, init, input, method);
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
      this.__capMethod = method;
      this.__capUrl = url;
      this.__capHeaders = {};
      return openOrig.apply(this, arguments);
    };
    XHR.prototype.setRequestHeader = function (k, v) {
      try { this.__capHeaders[k] = v; } catch (e) {}
      return setHdrOrig.apply(this, arguments);
    };
    XHR.prototype.send = function (body) {
      const url = this.__capUrl || '';
      if (!match(url)) return sendOrig.apply(this, arguments);
      const rec = newRec(
        'xhr',
        this.__capMethod || 'GET',
        url,
        this.__capHeaders || null,
        null
      );
      captureBody(rec, { body }, null, this.__capMethod);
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
  const store = window.__freeapiCapture;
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


async def run(
    url: str,
    out_path: Path,
    profile_dir: Path,
    filters: list[str],
    capture_all: bool,
) -> None:
    profile_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    print(f"[capture] target:  {url}")
    print(f"[capture] profile: {profile_dir}")
    print(f"[capture] output:  {out_path}")
    print(f"[capture] filters: {'ALL' if capture_all else filters}")

    hook_cfg = {"filters": filters, "all": capture_all}

    async with async_playwright() as pw:
        context = await pw.chromium.launch_persistent_context(
            str(profile_dir),
            headless=False,
            viewport=None,
        )
        # Applies to the main page plus any OAuth pop-up / redirect tab.
        await context.add_init_script(f"({HOOK_JS})({json.dumps(hook_cfg)})")
        page = context.pages[0] if context.pages else await context.new_page()
        await page.goto(url, wait_until="domcontentloaded")

        print(
            "\n[capture] Browser is open. Log in if needed (GitHub OAuth pop-ups\n"
            "          and redirects are fine — finish the login by hand), then\n"
            "          send a few messages: a new conversation, a follow-up, and\n"
            "          optionally toggle any modes the site offers. Capturing in\n"
            "          the background across all tabs...\n"
        )

        stop = asyncio.Event()

        async def wait_for_enter() -> None:
            await asyncio.get_event_loop().run_in_executor(
                None, input, "[capture] Press Enter here to stop and save.\n"
            )
            stop.set()

        drain_task = asyncio.create_task(_drain_loop(context, out_path, stop))
        enter_task = asyncio.create_task(wait_for_enter())
        await stop.wait()
        drain_task.cancel()
        enter_task.cancel()
        # Final drain so the last SSE bytes land in the file.
        await _drain_once(context, out_path)
        await context.close()

    print(f"\n[capture] Done. Records written to {out_path}")
    print("[capture] Review it for tokens/cookies before sharing.")


async def _drain_loop(context, out_path: Path, stop: asyncio.Event) -> None:
    while not stop.is_set():
        try:
            await _drain_once(context, out_path)
        except Exception as exc:  # page navigations etc. — keep going
            print(f"[capture] drain warning: {exc}")
        await asyncio.sleep(1.0)


async def _drain_once(context, out_path: Path) -> None:
    total = 0
    finished = 0
    with out_path.open("a", encoding="utf-8") as fh:
        for page in list(context.pages):
            if page.is_closed():
                continue
            try:
                records = await page.evaluate(DRAIN_JS)
            except Exception:
                continue  # page still loading / navigated away
            for rec in records:
                rec["capturedAt"] = time.time()
                rec["pageUrl"] = page.url
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
                total += 1
                if rec.get("done"):
                    finished += 1
    if total:
        print(f"[capture] flushed {total} record(s) ({finished} finished)")


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--url",
        required=True,
        help="Target chat page URL to open (e.g. https://chat.example.com/).",
    )
    parser.add_argument(
        "--name",
        default="webchat",
        help="Short label used for default output/profile paths (default: webchat).",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=None,
        help="Output JSONL path (default: scripts/<name>_capture.jsonl).",
    )
    parser.add_argument(
        "--profile-dir",
        type=Path,
        default=None,
        help="Persistent Chromium profile dir "
        "(default: ~/.freeapi/profiles/<name>).",
    )
    parser.add_argument(
        "--url-filter",
        action="append",
        default=None,
        dest="url_filters",
        help="Extra URL substring to record (repeatable). Added to the "
        "built-in defaults.",
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help="Record every request regardless of URL (noisy; use to discover "
        "an unusual endpoint, then narrow with --url-filter).",
    )
    args = parser.parse_args()

    out_path = args.out or Path(__file__).with_name(f"{args.name}_capture.jsonl")
    profile_dir = (
        args.profile_dir or Path.home() / ".freeapi" / "profiles" / args.name
    )
    filters = list(DEFAULT_URL_FILTERS)
    if args.url_filters:
        filters.extend(args.url_filters)

    asyncio.run(run(args.url, out_path, profile_dir, filters, args.all))


if __name__ == "__main__":
    main()
