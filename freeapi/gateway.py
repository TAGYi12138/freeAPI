from __future__ import annotations

import asyncio
import json
import secrets
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from . import __version__
from .adapters import ADAPTERS
from .browser import BrowserController
from .config import (
    MAX_MESSAGE_CHARS,
    Settings,
    load_or_create_token,
    profile_dir_for,
)
from .openai_compat import (
    MAX_IMAGES_PER_REQUEST,
    RETRY_INSTRUCTION,
    build_prompt,
    chunk,
    completion,
    completion_id,
    extract_images,
    extract_json,
    format_instruction,
    parse_tool_calls,
    tools_instruction,
    usage_chunk,
)
from .state import is_terminal
from .store import Store
from .worker import EVENT_STREAM_END, Worker


class CreateSessionRequest(BaseModel):
    adapter: str | None = None


class SendMessageRequest(BaseModel):
    text: str = Field(min_length=1, max_length=MAX_MESSAGE_CHARS)
    idempotency_key: str | None = Field(default=None, max_length=128)


class ChatMessage(BaseModel):
    role: str = "user"
    content: Any = None
    tool_calls: list[dict[str, Any]] | None = None
    tool_call_id: str | None = None


class ChatCompletionRequest(BaseModel):
    model: str = ""
    messages: list[ChatMessage] = Field(min_length=1)
    stream: bool = False
    stream_options: dict[str, Any] | None = None
    response_format: dict[str, Any] | None = None
    tools: list[dict[str, Any]] | None = None
    tool_choice: Any = None
    temperature: float | None = Field(default=None, ge=0, le=2)
    top_p: float | None = Field(default=None, gt=0, le=1)
    stop: str | list[str] | None = None
    max_tokens: int | None = Field(default=None, ge=1)
    # Provider switches; OpenAI SDK clients pass them via extra_body.
    enable_thinking: bool | None = None
    thinking_budget: int | None = Field(default=None, ge=1, le=32768)
    enable_search: bool | None = None


class UTF8JSONResponse(JSONResponse):
    """JSON with an explicit charset so clients that default to a non-UTF-8
    encoding when none is declared (e.g. Windows PowerShell 5.1's
    Invoke-RestMethod) decode Chinese text correctly."""

    media_type = "application/json; charset=utf-8"


_WEB_UI_HTML = (Path(__file__).parent / "web" / "index.html").read_text(
    encoding="utf-8"
)


def _is_same_origin(origin: str, request: Request) -> bool:
    """Allow the bundled web UI (served from this gateway) to call the API
    from the browser, while still rejecting requests coming from any other
    site's origin. The UI's fetches carry an Origin whose host:port matches
    the gateway's own Host header; nothing else does."""
    try:
        origin_host = urlsplit(origin).netloc.lower()
    except ValueError:
        return False
    host = (request.headers.get("host") or "").lower()
    return bool(origin_host) and origin_host == host


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings()
    token = load_or_create_token()

    store = Store(settings.db_path)
    adapter_ids = list(settings.adapters) or [settings.adapter]

    browsers: dict[str, BrowserController] = {}
    workers: dict[str, Worker] = {}
    for adapter_id in adapter_ids:
        cls = ADAPTERS[adapter_id]
        profile = (
            settings.profile_dir
            if len(adapter_ids) == 1
            else profile_dir_for(adapter_id)
        )
        controller = BrowserController(
            profile,
            headless=settings.headless,
            target_url_fragment=cls.url_fragment,
        )
        browsers[adapter_id] = controller
        workers[adapter_id] = Worker(settings, controller, cls(), store)

    default_adapter = adapter_ids[0]
    worker = workers[default_adapter]
    browser = browsers[default_adapter]

    def _worker_for_job(job_id: str) -> Worker | None:
        for candidate in workers.values():
            if job_id in candidate.jobs:
                return candidate
        return None

    def _route_model(
        model: str, params: dict[str, Any]
    ) -> tuple[str, dict[str, Any]]:
        """Resolve a model name to (adapter_id, options), trying the served
        adapters in configured order (bailian last: it accepts any id)."""
        errors: list[str] = []
        for adapter_id in adapter_ids:
            try:
                return adapter_id, ADAPTERS[adapter_id].build_options(model, params)
            except ValueError as error:
                errors.append(str(error))
        raise HTTPException(status_code=400, detail="; ".join(errors))

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        for w in workers.values():
            w.start()
        try:
            yield
        finally:
            for w in workers.values():
                await w.stop()
            for b in browsers.values():
                await b.stop()
            store.close()

    app = FastAPI(
        title="freeAPI local gateway",
        version=__version__,
        lifespan=lifespan,
        default_response_class=UTF8JSONResponse,
    )
    app.state.settings = settings
    app.state.worker = worker
    app.state.browser = browser
    app.state.workers = workers
    app.state.browsers = browsers
    app.state.store = store

    async def require_token(request: Request) -> None:
        origin = request.headers.get("origin")
        if origin is not None and not _is_same_origin(origin, request):
            raise HTTPException(status_code=403, detail="cross-origin not allowed")
        header = request.headers.get("authorization", "")
        expected = f"Bearer {token}"
        if not secrets.compare_digest(header, expected):
            raise HTTPException(status_code=401, detail="invalid or missing token")

    @app.get("/", response_class=HTMLResponse)
    async def web_ui() -> HTMLResponse:
        # Local single-user UI: serve the page with the access token inlined so
        # its same-origin fetches authenticate. The token stays same-origin
        # (cross-site reads of this HTML are blocked by the browser), and the
        # page is only reachable by whoever can already read the local token.
        html = _WEB_UI_HTML.replace(
            "window.__FREEAPI_TOKEN__ || \"\"",
            json.dumps(token) + " || \"\"",
        )
        return HTMLResponse(html)

    @app.get("/health")
    async def health() -> dict[str, Any]:
        return {"status": "ok", "version": __version__}

    async def _adapter_status(adapter_id: str) -> dict[str, Any]:
        controller = browsers[adapter_id]
        if not controller.running:
            return {"browser": "stopped", "page": None}
        page = await controller.page()
        readiness = await workers[adapter_id].adapter.inspect_readiness(page)
        return {"browser": "running", "page": readiness}

    @app.get("/v1/browser/status", dependencies=[Depends(require_token)])
    async def browser_status() -> dict[str, Any]:
        status = await _adapter_status(default_adapter)
        if len(adapter_ids) > 1:
            status["adapters"] = {
                adapter_id: await _adapter_status(adapter_id)
                for adapter_id in adapter_ids
            }
        return status

    @app.post("/v1/sessions", dependencies=[Depends(require_token)])
    async def create_session(body: CreateSessionRequest) -> dict[str, Any]:
        adapter_id = body.adapter or default_adapter
        if adapter_id not in workers:
            raise HTTPException(
                status_code=400,
                detail=f"gateway is serving adapters: {', '.join(adapter_ids)}",
            )
        session_id = uuid.uuid4().hex
        store.create_session(session_id, adapter_id)
        return {"id": session_id, "adapter": adapter_id}

    @app.get("/v1/sessions/{session_id}", dependencies=[Depends(require_token)])
    async def get_session(session_id: str) -> dict[str, Any]:
        row = store.get_session(session_id)
        if row is None:
            raise HTTPException(status_code=404, detail="session not found")
        return {
            "id": row["id"],
            "adapter": row["adapter_id"],
            "state": row["state"],
        }

    @app.post(
        "/v1/sessions/{session_id}/messages",
        dependencies=[Depends(require_token)],
    )
    async def send_message(session_id: str, body: SendMessageRequest) -> dict[str, Any]:
        row = store.get_session(session_id)
        if row is None:
            raise HTTPException(status_code=404, detail="session not found")
        session_worker = workers.get(row["adapter_id"], worker)
        try:
            job = session_worker.submit(session_id, body.text, body.idempotency_key)
        except asyncio.QueueFull:
            raise HTTPException(status_code=429, detail="job queue is full")
        return {"job_id": job.id, "state": job.state.value}

    @app.get("/v1/jobs/{job_id}", dependencies=[Depends(require_token)])
    async def get_job(job_id: str) -> dict[str, Any]:
        job_worker = _worker_for_job(job_id)
        job = job_worker.jobs.get(job_id) if job_worker else None
        if job is not None:
            return {
                "id": job.id,
                "session_id": job.session_id,
                "state": job.state.value,
                "error_kind": job.error_kind,
                "diagnostic": job.diagnostic,
                "final_text": job.final_text if is_terminal(job.state) else None,
            }
        row = store.get_job(job_id)
        if row is None:
            raise HTTPException(status_code=404, detail="job not found")
        return {
            "id": row["id"],
            "session_id": row["session_id"],
            "state": row["state"],
            "error_kind": row["error_kind"],
            "diagnostic": row["diagnostic"],
            "final_text": None,
        }

    @app.get("/v1/jobs/{job_id}/events", dependencies=[Depends(require_token)])
    async def job_events(job_id: str) -> StreamingResponse:
        job_worker = _worker_for_job(job_id)
        subscription = job_worker.subscribe(job_id) if job_worker else None
        if subscription is None:
            raise HTTPException(status_code=404, detail="job not found")
        _job, queue = subscription

        async def stream():
            while True:
                message = await queue.get()
                yield (
                    f"event: {message['event']}\n"
                    f"data: {json.dumps(message['data'], ensure_ascii=False)}\n\n"
                )
                if message is EVENT_STREAM_END or message["event"] == "stream.end":
                    return

        return StreamingResponse(stream(), media_type="text/event-stream")

    @app.get("/v1/models", dependencies=[Depends(require_token)])
    async def list_models() -> dict[str, Any]:
        models: list[tuple[str, str]] = []
        seen: set[str] = set()
        for adapter_id in adapter_ids:
            for model in ADAPTERS[adapter_id].known_models:
                if model not in seen:
                    seen.add(model)
                    models.append((model, adapter_id))
        return {
            "object": "list",
            "data": [
                {
                    "id": model,
                    "object": "model",
                    "created": int(time.time()),
                    "owned_by": f"freeapi/{adapter_id}",
                }
                for model, adapter_id in models
            ],
        }

    def _submit_fresh(
        prompt: str, options: dict[str, Any], adapter_id: str
    ) -> asyncio.Queue:
        # Stateless protocol -> every request runs in its own fresh tab,
        # i.e. a brand-new page conversation.
        session_id = uuid.uuid4().hex
        store.create_session(session_id, adapter_id)
        target_worker = workers[adapter_id]
        try:
            job = target_worker.submit(
                session_id, prompt, None, fresh_tab=True, options=options
            )
        except asyncio.QueueFull:
            raise HTTPException(status_code=429, detail="job queue is full")
        subscription = target_worker.subscribe(job.id)
        assert subscription is not None
        _job, queue = subscription
        return queue

    async def _collect(queue: asyncio.Queue) -> tuple[str, str]:
        content = ""
        reasoning = ""
        failure: dict[str, Any] | None = None
        while True:
            message = await queue.get()
            event = message["event"]
            if event == "response.completed":
                content = message["data"].get("text", "")
                reasoning = message["data"].get("reasoning", "")
            elif event in {"job.failed", "human_action.required"}:
                failure = message["data"]
            elif message is EVENT_STREAM_END or event == "stream.end":
                break
        if failure is not None:
            raise HTTPException(
                status_code=502,
                detail={
                    "error_kind": failure.get("error_kind"),
                    "message": failure.get("diagnostic", "generation failed"),
                },
            )
        return content, reasoning

    @app.post("/v1/chat/completions", dependencies=[Depends(require_token)])
    async def chat_completions(body: ChatCompletionRequest) -> Any:
        messages = [m.model_dump(exclude_none=True) for m in body.messages]
        base_prompt = build_prompt(messages)
        images = extract_images(messages)
        if not base_prompt:
            if not images:
                raise HTTPException(
                    status_code=400, detail="messages contain no text"
                )
            base_prompt = "请根据图片回答。"
        tool_instr = (
            tools_instruction(body.tools) if body.tool_choice != "none" else ""
        )
        instruction = format_instruction(body.response_format)
        prompt = base_prompt
        if tool_instr:
            prompt += f"\n\n{tool_instr}"
        if instruction:
            prompt += f"\n\n{instruction}"
        if len(prompt) > MAX_MESSAGE_CHARS:
            raise HTTPException(
                status_code=400,
                detail=f"flattened prompt exceeds {MAX_MESSAGE_CHARS} characters",
            )

        route_adapter, options = _route_model(
            body.model,
            {
                "temperature": body.temperature,
                "top_p": body.top_p,
                "stop": body.stop,
                "max_tokens": body.max_tokens,
                "enable_thinking": body.enable_thinking,
                "thinking_budget": body.thinking_budget,
                "enable_search": body.enable_search,
            },
        )
        if len(images) > MAX_IMAGES_PER_REQUEST:
            raise HTTPException(status_code=400, detail="too many images")
        for url in images:
            if not url.startswith(("http://", "https://", "data:")):
                raise HTTPException(
                    status_code=400, detail="image_url must be http(s) or data URL"
                )
        if images:
            options["images"] = images

        cid = completion_id()
        model = body.model or ADAPTERS[route_adapter].known_models[0]

        if not body.stream:
            content, reasoning = await _collect(
                _submit_fresh(prompt, options, route_adapter)
            )
            if tool_instr:
                calls = parse_tool_calls(content)
                if calls is not None:
                    return completion(
                        cid, model, "", reasoning, tool_calls=calls, prompt=prompt
                    )
            if instruction:
                # No constrained decoding: validate the reply and retry once
                # with an explicit correction before returning it raw.
                extracted = extract_json(content)
                if extracted is None:
                    retry_prompt = f"{prompt}\n\n{RETRY_INSTRUCTION}"
                    content, reasoning = await _collect(
                        _submit_fresh(retry_prompt, options, route_adapter)
                    )
                    extracted = extract_json(content)
                if extracted is not None:
                    content = extracted
            return completion(cid, model, content, reasoning, prompt=prompt)

        queue = _submit_fresh(prompt, options, route_adapter)
        include_usage = bool((body.stream_options or {}).get("include_usage"))

        async def stream():
            def sse(payload: dict[str, Any]) -> str:
                return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"

            answer_parts: list[str] = []
            reasoning_parts: list[str] = []
            yield sse(chunk(cid, model, {"role": "assistant"}))
            while True:
                message = await queue.get()
                event = message["event"]
                data = message["data"]
                if event == "response.delta":
                    if data.get("channel") == "reasoning":
                        reasoning_parts.append(data["text"])
                        yield sse(chunk(cid, model, {"reasoning_content": data["text"]}))
                    elif tool_instr:
                        # The answer may turn out to be a tool call: buffer it
                        # and decide when the reply is complete.
                        pass
                    else:
                        answer_parts.append(data["text"])
                        yield sse(chunk(cid, model, {"content": data["text"]}))
                elif event == "response.completed":
                    if tool_instr:
                        text = data.get("text", "")
                        answer_parts = [text]
                        calls = parse_tool_calls(text)
                        if calls is not None:
                            for index, call in enumerate(calls):
                                yield sse(
                                    chunk(
                                        cid,
                                        model,
                                        {"tool_calls": [{"index": index, **call}]},
                                    )
                                )
                            yield sse(chunk(cid, model, {}, finish_reason="tool_calls"))
                        else:
                            yield sse(chunk(cid, model, {"content": text}))
                            yield sse(chunk(cid, model, {}, finish_reason="stop"))
                    else:
                        yield sse(chunk(cid, model, {}, finish_reason="stop"))
                elif event in {"job.failed", "human_action.required"}:
                    yield sse(
                        {
                            "error": {
                                "message": data.get("diagnostic", "generation failed"),
                                "type": data.get("error_kind", "generation_failed"),
                            }
                        }
                    )
                elif message is EVENT_STREAM_END or event == "stream.end":
                    break
            if include_usage:
                yield sse(
                    usage_chunk(
                        cid,
                        model,
                        prompt,
                        "".join(answer_parts),
                        "".join(reasoning_parts),
                    )
                )
            yield "data: [DONE]\n\n"

        return StreamingResponse(stream(), media_type="text/event-stream")

    @app.post("/v1/jobs/{job_id}/cancel", dependencies=[Depends(require_token)])
    async def cancel_job(job_id: str) -> dict[str, Any]:
        job_worker = _worker_for_job(job_id)
        job = job_worker.jobs.get(job_id) if job_worker else None
        if job is None or job_worker is None:
            raise HTTPException(status_code=404, detail="job not found")
        accepted = job_worker.cancel(job_id)
        return {"job_id": job_id, "accepted": accepted, "state": job.state.value}

    return app
