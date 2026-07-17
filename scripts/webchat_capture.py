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
    python scripts/webchat_capture.py --url https://chat.example.com/ --name example

    # one-shot, comprehensive capture of everything a new adapter needs
    # (new conversation, send parameters/modes, model switch, image upload,
    #  regenerate/stop, rename, delete) -- broadens the URL filters and prints
    # a full checklist so a single session yields the whole adapter surface
    python scripts/webchat_capture.py --url https://chat.example.com/ \
        --name example --adapter-discovery

    # discover Devin image uploads and current-account quota/usage endpoints
    python scripts/webchat_capture.py --devin-discovery

Then, in the browser window that opens, follow the checklist printed to the
terminal. In short:

1. Log in once. If the site uses "Sign in with GitHub", click it and complete
   the GitHub OAuth flow (username/password + 2FA + "Authorize") by hand. The
   login state is saved under the profile dir and reused next time, so you only
   do this once. GitHub's own pages are not recorded (see ``--url-filter``);
   only the target site's API traffic is.
2. Start a NEW conversation and send a short message (e.g. "hello"); wait for
   the full reply to finish streaming.
3. Send one more message in the same conversation (to see the follow-up
   request shape and how conversation context is passed).
4. Toggle every mode the site offers (deep thinking / web search / model
   switch / sampling options) and send after each change.
5. Attach an image and send it, delete/archive the conversation, then come
   back to this terminal and press Enter to stop and save.

Use ``--adapter-discovery`` to have the script print the full, ordered
checklist (image upload, regenerate, stop, rename, delete, model list, ...)
and widen the URL filters so all of those operations land in one capture.

Everything is written to ``<name>_capture.jsonl`` next to this script (override
with ``--out``). Each line is one JSON record. Page fetch/XHR, browser-context
requests (including worker/service-worker traffic), and WebSocket frames are
captured. JSON/SSE/NDJSON bodies are structurally preserved but credentials,
IDs, usernames, prompts, and reply text are redacted before writing.

Nothing is uploaded anywhere — the file stays on your machine. Redaction is
best-effort rather than a security boundary, so still review the file before
sharing and treat the persistent browser profile as sensitive.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import re
import time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

try:
    from playwright.async_api import async_playwright
except ModuleNotFoundError:  # Allow --help and offline sanitization checks.
    async_playwright = None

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
    "delete",
    "regenerate",
    "upload",
    "attachment",
    "model",
    "title",
    "archive",
]

# Extra discovery terms for Devin features that are not necessarily routed
# through a URL containing ``/api/``.  Keep these opt-in: terms such as
# ``usage`` and ``account`` are useful for Devin but noisy on generic sites.
DEVIN_DISCOVERY_FILTERS = [
    "upload-attachment",
    "attachment",
    "usage",
    "quota",
    "credit",
    "consumption",
    "billing",
    "subscription",
    "entitlement",
    "allowance",
    "balance",
    "acu",
    "plan",
    "graphql",
    "account",
    "organization",
    "settings",
]

# Intentionally broad/noisy; opt in via --adapter-discovery for one-shot completeness.
ADAPTER_DISCOVERY_FILTERS = [
    "new",
    "create",
    "session",
    "conversation",
    "thread",
    "delete",
    "remove",
    "archive",
    "trash",
    "clear",
    "bulk",
    "rename",
    "title",
    "update",
    "regenerate",
    "retry",
    "resend",
    "stop",
    "abort",
    "cancel",
    "interrupt",
    "pause",
    "upload",
    "attachment",
    "file",
    "image",
    "media",
    "blob",
    "vision",
    "model",
    "models",
    "param",
    "option",
    "config",
    "setting",
    "capabilit",
    "feature",
    "preference",
    "mode",
    "history",
    "detail",
    "feedback",
]

CAPTURE_BODY_LIMIT = 2_000_000

_TEXT_RESPONSE_TYPES = (
    "application/json",
    "application/graphql-response+json",
    "application/javascript",
    "application/x-ndjson",
    "application/xml",
    "text/",
)

_SENSITIVE_HEADER_NAMES = {
    "authorization",
    "cookie",
    "proxy-authorization",
    "set-cookie",
    "x-api-key",
}
_SENSITIVE_QUERY_KEYS = {
    "access_token",
    "auth",
    "code",
    "id_token",
    "key",
    "password",
    "refresh_token",
    "secret",
    "state",
    "token",
}
_CREDENTIAL_VALUE_KEYS = {
    "access_token",
    "authorization",
    "cookie",
    "id_token",
    "otp",
    "passcode",
    "password",
    "refresh_token",
    "secret",
    "token",
}
_PRIVATE_CONTENT_KEYS = {
    "email",
    "filename",
    "github_username",
    "message",
    "name",
    "prompt",
    "text",
    "thoughts",
    "user_message",
    "username",
}
_ID_KEY_RE = re.compile(r"(?:^|_)(?:id|ids)$", re.IGNORECASE)
_KNOWN_ID_RE = re.compile(
    r"\b(?P<prefix>devin|org|user|account|event|session)-(?P<value>[0-9a-zA-Z_-]{8,})\b"
)
_UUID_RE = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[1-5][0-9a-fA-F]{3}-"
    r"[89abAB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}\b"
)


def _fingerprint(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8", errors="replace")).hexdigest()[:10]


def _redacted_value(value: Any) -> str:
    if isinstance(value, str):
        return f"<redacted:str:len={len(value)}:sha256={_fingerprint(value)}>"
    return f"<redacted:{type(value).__name__}>"


def _pseudonymize_string(value: str) -> str:
    def known(match: re.Match[str]) -> str:
        whole = match.group(0)
        return f"{match.group('prefix')}-<{_fingerprint(whole)}>"

    value = _KNOWN_ID_RE.sub(known, value)
    return _UUID_RE.sub(lambda m: f"uuid-<{_fingerprint(m.group(0))}>", value)


def _sanitize_url(value: str | None) -> str | None:
    if not value:
        return value
    try:
        parts = urlsplit(value)
        query = []
        for key, item in parse_qsl(parts.query, keep_blank_values=True):
            lowered = key.lower()
            if lowered in _SENSITIVE_QUERY_KEYS or any(
                marker in lowered
                for marker in ("token", "secret", "password", "authorization")
            ):
                item = "<redacted>"
            else:
                item = _pseudonymize_string(item)
            query.append((key, item))
        path = _pseudonymize_string(parts.path)
        fragment = "<redacted>" if parts.fragment else ""
        return urlunsplit(
            (parts.scheme, parts.netloc, path, urlencode(query), fragment)
        )
    except Exception:
        return _pseudonymize_string(value)


def _sanitize_headers(headers: Any) -> Any:
    if not isinstance(headers, dict):
        return headers
    clean: dict[str, Any] = {}
    for key, value in headers.items():
        lowered = str(key).lower()
        if lowered in _SENSITIVE_HEADER_NAMES or any(
            marker in lowered
            for marker in ("token", "secret", "password", "authorization")
        ):
            clean[str(key)] = "<redacted>"
        elif lowered == "x-cog-org-id":
            clean[str(key)] = _pseudonymize_string(str(value))
        else:
            clean[str(key)] = _pseudonymize_string(str(value))
    return clean


def _sanitize_json(
    value: Any,
    parent_key: str = "",
    extra_sensitive: frozenset[str] = frozenset(),
) -> Any:
    lowered = parent_key.lower()
    if isinstance(value, dict):
        # Devin streaming patches put private model output in a generic
        # ``value`` field, whose meaning is supplied by ``path``. Treat
        # /message patch values as message content rather than letting the
        # generic key bypass content redaction.
        message_patch = value.get("path") == "/message"
        return {
            str(k): (
                _redacted_value(v)
                if message_patch and str(k).lower() == "value"
                else _sanitize_json(v, str(k), extra_sensitive)
            )
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_sanitize_json(item, parent_key, extra_sensitive) for item in value]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if _ID_KEY_RE.search(lowered):
        return _pseudonymize_string(str(value))
    if lowered in _CREDENTIAL_VALUE_KEYS or lowered in extra_sensitive or any(
        marker in lowered
        for marker in ("token", "secret", "password", "authorization")
    ):
        return "<redacted>"
    if lowered in _PRIVATE_CONTENT_KEYS:
        return _redacted_value(value)
    if isinstance(value, str):
        # These are public frontend model constants, not Devin/session IDs.
        if lowered in {
            "default_devin_version_override",
            "devin_version_override",
        }:
            return value
        return _pseudonymize_string(value)
    return _redacted_value(value)


def _sanitize_text_body(
    value: str | None,
    *,
    extra_sensitive: frozenset[str] = frozenset(),
) -> str | None:
    if value is None or value == "":
        return value
    try:
        return json.dumps(
            _sanitize_json(json.loads(value), extra_sensitive=extra_sensitive),
            ensure_ascii=False,
        )
    except (json.JSONDecodeError, TypeError):
        pass

    # Preserve NDJSON and SSE framing while sanitizing JSON data lines.
    output: list[str] = []
    structured = False
    for line in value.splitlines():
        stripped = line.strip()
        prefix = ""
        payload = stripped
        if stripped.startswith("data:"):
            prefix = "data: "
            payload = stripped[5:].lstrip()
        if prefix or (payload and payload[:1] in "{["):
            try:
                parsed = _sanitize_json(
                    json.loads(payload), extra_sensitive=extra_sensitive
                )
            except (json.JSONDecodeError, TypeError):
                if prefix:
                    output.append(prefix + _redacted_value(payload))
                    structured = True
                    continue
            else:
                output.append(prefix + json.dumps(parsed, ensure_ascii=False))
                structured = True
                continue
        if stripped.startswith(("event:", "id:", "retry:")) or not stripped:
            output.append(line)
            structured = True
        else:
            output.append(_redacted_value(line))
    if structured:
        return "\n".join(output)
    return _redacted_value(value)


def _sanitize_record(record: dict[str, Any]) -> dict[str, Any]:
    clean = dict(record)
    clean.pop("__emitted", None)
    original_url = str(clean.get("url") or "").lower()
    auth_body = any(
        marker in original_url
        for marker in ("/auth", "oauth", "/exchange", "/callback")
    )
    extra_sensitive = frozenset({"code", "state"}) if auth_body else frozenset()
    clean["url"] = _sanitize_url(clean.get("url"))
    clean["pageUrl"] = _sanitize_url(clean.get("pageUrl"))
    clean["reqHeaders"] = _sanitize_headers(clean.get("reqHeaders"))
    clean["respHeaders"] = _sanitize_headers(clean.get("respHeaders"))
    clean["reqBody"] = _sanitize_text_body(
        clean.get("reqBody"), extra_sensitive=extra_sensitive
    )
    clean["respBody"] = _sanitize_text_body(
        clean.get("respBody"), extra_sensitive=extra_sensitive
    )
    if clean.get("lastEventId"):
        clean["lastEventId"] = _pseudonymize_string(
            str(clean["lastEventId"])
        )
    if "error" in clean and clean["error"]:
        clean["error"] = _redacted_value(str(clean["error"]))
    return clean


def _multipart_summary(request: Any) -> str:
    """Describe a browser-level multipart request without retaining bytes."""
    length: int | None = None
    try:
        payload = request.post_data_buffer
        if payload is not None:
            length = len(payload)
    except Exception:
        pass
    return json.dumps(
        {"__capBody": "multipart", "size": length}, ensure_ascii=False
    )


def _response_is_textual(headers: dict[str, Any]) -> bool:
    content_type = str(headers.get("content-type") or "").lower()
    if not content_type:
        # Private JSON endpoints do not always send a content type.  The
        # response is still bounded and sanitized before it reaches disk.
        return True
    return any(marker in content_type for marker in _TEXT_RESPONSE_TYPES)


class BrowserLevelCapture:
    """Capture requests outside the page monkey-patch plus WebSocket frames."""

    def __init__(self, filters: list[str], capture_all: bool) -> None:
        self.filters = filters
        self.capture_all = capture_all
        self.records: list[dict[str, Any]] = []
        self.pending: dict[int, dict[str, Any]] = {}
        self.seq = 0
        self.tasks: set[asyncio.Task[Any]] = set()
        self.attached_pages: set[int] = set()

    def matches(self, url: str) -> bool:
        return self.capture_all or any(item in url for item in self.filters)

    def _new_record(
        self,
        kind: str,
        method: str,
        url: str,
        *,
        page_url: str | None = None,
    ) -> dict[str, Any]:
        self.seq += 1
        record: dict[str, Any] = {
            "id": f"browser-{self.seq}",
            "kind": kind,
            "method": method,
            "url": url,
            "reqHeaders": None,
            "reqBody": None,
            "status": None,
            "respHeaders": None,
            "respBody": "",
            "done": False,
            "startedAt": int(time.time() * 1000),
            "pageUrl": page_url,
        }
        self.records.append(record)
        return record

    def _schedule(self, coroutine) -> None:
        task = asyncio.create_task(coroutine)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    @staticmethod
    def _request_page_url(request: Any) -> str | None:
        try:
            return request.frame.url
        except Exception:
            pass
        try:
            worker = request.service_worker
            return worker.url if worker is not None else None
        except Exception:
            return None

    def attach(self, context: Any) -> None:
        context.on("request", self._on_request)
        context.on("requestfinished", self._on_request_finished)
        context.on("requestfailed", self._on_request_failed)
        context.on("page", self.attach_page)
        for page in list(context.pages):
            self.attach_page(page)

    def attach_page(self, page: Any) -> None:
        identity = id(page)
        if identity in self.attached_pages:
            return
        self.attached_pages.add(identity)
        page.on("websocket", lambda socket: self._on_websocket(page, socket))

    def _on_request(self, request: Any) -> None:
        if not self.matches(request.url):
            return
        record = self._new_record(
            "browser_request",
            request.method,
            request.url,
            page_url=self._request_page_url(request),
        )
        try:
            record["resourceType"] = request.resource_type
        except Exception:
            record["resourceType"] = None
        raw_headers: dict[str, Any] = {}
        try:
            raw_headers = dict(request.headers)
            record["reqHeaders"] = _sanitize_headers(raw_headers)
        except Exception:
            record["reqHeaders"] = None
        try:
            content_type = str(raw_headers.get("content-type") or "").lower()
            if "multipart/form-data" in content_type:
                record["reqBody"] = _multipart_summary(request)
            elif content_type.startswith(("image/", "audio/", "video/")):
                record["reqBody"] = json.dumps(
                    {"__capBody": "binary", "contentType": content_type}
                )
            else:
                record["reqBody"] = request.post_data
        except Exception:
            record["reqBody"] = None
        self.pending[id(request)] = record

    def _on_request_finished(self, request: Any) -> None:
        record = self.pending.get(id(request))
        if record is not None:
            self._schedule(self._finish_request(request, record))

    async def _finish_request(self, request: Any, record: dict[str, Any]) -> None:
        try:
            try:
                record["reqHeaders"] = _sanitize_headers(
                    dict(await request.all_headers())
                )
            except Exception:
                pass
            response = await request.response()
            if response is not None:
                record["status"] = response.status
                raw_response_headers: dict[str, Any]
                try:
                    raw_response_headers = dict(await response.all_headers())
                except Exception:
                    raw_response_headers = dict(response.headers)
                record["respHeaders"] = _sanitize_headers(raw_response_headers)

                # This browser-level path is essential for worker/service-
                # worker requests, which the in-page hook cannot observe.
                # Never read an attachment/binary response into the capture.
                if _response_is_textual(raw_response_headers):
                    declared_length = str(
                        raw_response_headers.get("content-length") or ""
                    )
                    body_is_bounded = (
                        not declared_length.isdigit()
                        or int(declared_length) <= CAPTURE_BODY_LIMIT
                    )
                    if body_is_bounded:
                        try:
                            body = await response.text()
                            record["respBody"] = body[:CAPTURE_BODY_LIMIT]
                            if len(body) > CAPTURE_BODY_LIMIT:
                                record["respBodyTruncated"] = True
                        except Exception:
                            # Streaming/opaque responses may not expose a
                            # replayable body; page/WebSocket capture remains.
                            pass
        except Exception as exc:
            record["error"] = str(exc)
        finally:
            record["done"] = True
            self.pending.pop(id(request), None)

    def _on_request_failed(self, request: Any) -> None:
        record = self.pending.pop(id(request), None)
        if record is None:
            return
        try:
            record["error"] = request.failure
        except Exception:
            record["error"] = "request failed"
        record["done"] = True

    def _on_websocket(self, page: Any, socket: Any) -> None:
        open_record = self._new_record(
            "websocket_open", "WS-OPEN", socket.url, page_url=page.url
        )
        open_record["done"] = True

        socket.on(
            "framesent",
            lambda payload: self._websocket_frame(
                page, socket.url, "sent", payload
            ),
        )
        socket.on(
            "framereceived",
            lambda payload: self._websocket_frame(
                page, socket.url, "received", payload
            ),
        )
        socket.on("close", lambda *_: self._websocket_close(page, socket.url))
        socket.on(
            "socketerror",
            lambda error: self._websocket_error(page, socket.url, error),
        )

    def _websocket_frame(
        self, page: Any, url: str, direction: str, payload: str | bytes
    ) -> None:
        record = self._new_record(
            "websocket_frame",
            "WS-SEND" if direction == "sent" else "WS-RECV",
            url,
            page_url=page.url,
        )
        record["direction"] = direction
        if isinstance(payload, bytes):
            summary = {
                "binary": True,
                "length": len(payload),
                "sha256": hashlib.sha256(payload).hexdigest()[:10],
            }
            value = json.dumps(summary)
        else:
            value = _sanitize_text_body(payload[:CAPTURE_BODY_LIMIT])
        if direction == "sent":
            record["reqBody"] = value
        else:
            record["respBody"] = value
        record["done"] = True

    def _websocket_close(self, page: Any, url: str) -> None:
        record = self._new_record(
            "websocket_close", "WS-CLOSE", url, page_url=page.url
        )
        record["done"] = True

    def _websocket_error(self, page: Any, url: str, error: Any) -> None:
        record = self._new_record(
            "websocket_error", "WS-ERROR", url, page_url=page.url
        )
        record["error"] = str(error)
        record["done"] = True

    def drain(self) -> list[dict[str, Any]]:
        output: list[dict[str, Any]] = []
        for record in self.records:
            if record.get("__emitted") and record.get("done"):
                continue
            output.append(dict(record))
            if record.get("done"):
                record["__emitted"] = True
        if len(self.records) > 2_000:
            self.records = [r for r in self.records if not r.get("__emitted")]
        return output

    async def wait_tasks(self) -> None:
        if not self.tasks:
            return
        await asyncio.gather(*list(self.tasks), return_exceptions=True)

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
  // Some SPAs send lightweight mutations through sendBeacon, which bypasses
  // both fetch and XHR. There is no response body/status available, but the
  // URL and request body are still valuable for protocol discovery.
  try {
    const beaconOrig = navigator.sendBeacon && navigator.sendBeacon.bind(navigator);
    if (beaconOrig) {
      navigator.sendBeacon = function (url, data) {
        const renderedUrl = String(url || '');
        if (!match(renderedUrl)) return beaconOrig(url, data);
        const rec = newRec('beacon', 'POST', renderedUrl, null, null);
        captureBody(rec, { body: data }, null, 'POST');
        let accepted = false;
        try {
          accepted = beaconOrig(url, data);
          rec.accepted = !!accepted;
          rec.done = true;
          return accepted;
        } catch (e) {
          rec.respBody = 'ERROR: ' + e;
          rec.done = true;
          throw e;
        }
      };
    }
  } catch (e) {}

  // EventSource is not implemented through window.fetch, so capture each
  // received event separately while leaving the native object untouched.
  try {
    const EventSourceOrig = window.EventSource;
    if (EventSourceOrig) {
      const CapturedEventSource = function (url, config) {
        const source = new EventSourceOrig(url, config);
        const renderedUrl = String(url || '');
        if (!match(renderedUrl)) return source;
        const opened = newRec(
          'eventsource_open', 'ES-OPEN', renderedUrl, null, null
        );
        source.addEventListener('open', () => {
          opened.done = true;
        });
        source.addEventListener('message', (event) => {
          const rec = newRec(
            'eventsource_message', 'ES-RECV', renderedUrl, null, null
          );
          rec.eventType = event.type || 'message';
          rec.lastEventId = event.lastEventId || null;
          rec.respBody = String(event.data || '').slice(0, CAP);
          rec.done = true;
        });
        source.addEventListener('error', () => {
          const rec = newRec(
            'eventsource_error', 'ES-ERROR', renderedUrl, null, null
          );
          rec.readyState = source.readyState;
          rec.done = true;
          opened.done = true;
        });
        return source;
      };
      CapturedEventSource.prototype = EventSourceOrig.prototype;
      Object.setPrototypeOf(CapturedEventSource, EventSourceOrig);
      window.EventSource = CapturedEventSource;
    }
  } catch (e) {}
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


def build_checklist(mode: str) -> str:
    if mode == "devin":
        return (
            "\n[devin-capture] Complete this checklist before stopping:\n"
            "  1. Sign in if needed.\n"
            "  2. In a NEW session, attach a small PNG/JPEG and send it with "
            "a short prompt.\n"
            "  3. Attach a second small image in the same session and send a "
            "follow-up.\n"
            "  4. Open account/settings/usage/billing pages and wait for each "
            "one to load.\n"
            "  5. Open any quota/credits popover once.\n"
            "Image bytes and credentials are excluded; multipart metadata, "
            "numeric quota fields, and response shapes are retained.\n"
        )
    if mode == "adapter":
        return (
            "\n[adapter-capture] Complete this checklist before stopping:\n"
            "  1. Log in once. GitHub OAuth pop-ups and redirects are fine; "
            "finish the login by hand.\n"
            "  2. Start a NEW conversation, send a short text message, and "
            "wait for the full reply to finish streaming.\n"
            "  3. Send a SECOND message in the SAME conversation and wait "
            "(this captures the follow-up/multi-turn shape and how the "
            "conversation/parent ID is passed).\n"
            "  4. Before sending, toggle EACH mode/option the site offers "
            "one at a time and send after each: deep-thinking on/off, "
            "web-search on/off, and any sampling/creativity/style switches "
            "(this captures which request field each maps to).\n"
            "  5. Open the model picker and switch to a DIFFERENT model, "
            "then send (this captures the model-list endpoint and "
            "model-select field).\n"
            "  6. Attach ONE small PNG/JPEG with a short prompt and send, "
            "then attach TWO images at once in another message and send "
            "(this captures upload/attachment endpoint(s), multipart shape, "
            "and how the message references the uploaded file ID).\n"
            "  7. Regenerate the last reply if available, and stop/interrupt "
            "a reply mid-generation once (this captures regenerate and "
            "stop/cancel endpoints).\n"
            "  8. Rename the conversation title if available.\n"
            "  9. Delete or archive the conversation (use sidebar hover -> "
            "\"...\" -> delete; if multiple delete paths exist, do each once).\n"
            " 10. Return to the terminal and press Enter.\n"
            "Image bytes and credentials are excluded; multipart metadata, "
            "numeric params, request/response shapes, and streaming bodies "
            "are retained; review the file before sharing.\n"
        )
    if mode == "generic":
        return (
            "\n[capture] Browser is open. Log in if needed (GitHub OAuth pop-ups\n"
            "          and redirects are fine — finish the login by hand), then\n"
            "          send a few messages: a new conversation, a follow-up, and\n"
            "          optionally toggle any modes the site offers. Capturing in\n"
            "          the background across all tabs...\n"
        )
    raise ValueError(f"unknown checklist mode: {mode}")


async def run(
    url: str,
    out_path: Path,
    profile_dir: Path,
    filters: list[str],
    capture_all: bool,
    devin_discovery: bool = False,
    adapter_discovery: bool = False,
) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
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
        browser_capture = BrowserLevelCapture(filters, capture_all)
        browser_capture.attach(context)
        # Applies to the main page plus any OAuth pop-up / redirect tab.
        await context.add_init_script(f"({HOOK_JS})({json.dumps(hook_cfg)})")
        page = context.pages[0] if context.pages else await context.new_page()
        await page.goto(url, wait_until="domcontentloaded")

        if devin_discovery:
            print(build_checklist("devin"))
        elif adapter_discovery:
            print(build_checklist("adapter"))
        else:
            print(build_checklist("generic"))
        if devin_discovery or adapter_discovery:
            print(build_checklist("generic"))

        stop = asyncio.Event()

        async def wait_for_enter() -> None:
            await asyncio.get_event_loop().run_in_executor(
                None, input, "[capture] Press Enter here to stop and save.\n"
            )
            stop.set()

        drain_task = asyncio.create_task(
            _drain_loop(context, browser_capture, out_path, stop)
        )
        enter_task = asyncio.create_task(wait_for_enter())
        await stop.wait()
        drain_task.cancel()
        enter_task.cancel()
        await browser_capture.wait_tasks()
        # Final drain so the last SSE bytes and browser-level records land in
        # the file before the context closes.
        await _drain_once(context, browser_capture, out_path)
        await context.close()
        # Context shutdown emits WebSocket-close/request-failed events.
        await asyncio.sleep(0)
        await browser_capture.wait_tasks()
        await _drain_once(context, browser_capture, out_path)

    print(f"\n[capture] Done. Records written to {out_path}")
    print("[capture] Best-effort redaction was applied; still review before sharing.")


async def _drain_loop(
    context: Any,
    browser_capture: BrowserLevelCapture,
    out_path: Path,
    stop: asyncio.Event,
) -> None:
    while not stop.is_set():
        try:
            await _drain_once(context, browser_capture, out_path)
        except Exception as exc:  # page navigations etc. — keep going
            print(f"[capture] drain warning: {exc}")
        await asyncio.sleep(1.0)


async def _drain_once(
    context: Any,
    browser_capture: BrowserLevelCapture,
    out_path: Path,
) -> None:
    total = 0
    finished = 0
    with out_path.open("a", encoding="utf-8") as fh:
        for rec in browser_capture.drain():
            rec["capturedAt"] = time.time()
            clean = _sanitize_record(rec)
            fh.write(json.dumps(clean, ensure_ascii=False) + "\n")
            total += 1
            if rec.get("done"):
                finished += 1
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
                clean = _sanitize_record(rec)
                fh.write(json.dumps(clean, ensure_ascii=False) + "\n")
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
        default=None,
        help="Target chat page URL. Optional with --devin-discovery, which "
        "defaults to https://app.devin.ai/.",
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
        "--append",
        action="store_true",
        help="Append to an existing output file. By default an existing file "
        "is rejected to avoid mixing runs or sanitized data with an older raw capture.",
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
    parser.add_argument(
        "--devin-discovery",
        action="store_true",
        help="Capture Devin image-upload and account quota/usage traffic. Adds "
        "focused URL filters and prints a browser checklist.",
    )
    parser.add_argument(
        "--adapter-discovery",
        action="store_true",
        dest="adapter_discovery",
        help="Broaden URL filters and print a full checklist so one session "
        "captures the whole adapter surface (new conversation, send params, "
        "model switch, image upload, regenerate/stop, rename, delete).",
    )
    args = parser.parse_args()

    if async_playwright is None:
        parser.error(
            "Python Playwright is not installed in this interpreter. Run "
            "`pip install -e .` and `playwright install chromium` first."
        )

    if not args.url and not args.devin_discovery:
        parser.error("--url is required unless --devin-discovery is used")
    url = args.url or "https://app.devin.ai/"

    if args.adapter_discovery and args.name == "webchat":
        args.name = "adapter_discovery"
    elif args.devin_discovery and args.name == "webchat":
        args.name = "devin_discovery"
    out_path = args.out or Path(__file__).with_name(f"{args.name}_capture.jsonl")
    if out_path.exists() and not args.append:
        parser.error(
            f"output already exists: {out_path}. Choose a new --out/--name, "
            "or pass --append explicitly."
        )
    default_profile_name = (
        "adapter_discovery"
        if args.adapter_discovery
        else "devin"
        if args.devin_discovery
        else args.name
    )
    profile_dir = args.profile_dir or (
        Path.home() / ".freeapi" / "profiles" / default_profile_name
    )
    filters = list(DEFAULT_URL_FILTERS)
    if args.devin_discovery:
        filters.extend(DEVIN_DISCOVERY_FILTERS)
    if args.adapter_discovery:
        filters.extend(ADAPTER_DISCOVERY_FILTERS)
    if args.url_filters:
        filters.extend(args.url_filters)
    filters = list(dict.fromkeys(filters))

    asyncio.run(
        run(
            url,
            out_path,
            profile_dir,
            filters,
            args.all,
            devin_discovery=args.devin_discovery,
            adapter_discovery=args.adapter_discovery,
        )
    )


if __name__ == "__main__":
    main()
