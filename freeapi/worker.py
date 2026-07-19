from __future__ import annotations

import asyncio
import logging
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from .adapters.base import AdapterError, ProviderAdapter
from .browser import BrowserController
from .config import MAX_QUEUE_SIZE, Settings
from .direct import DirectAuthExpired, DirectProtocolRequired, DirectUnavailable
from .state import JobState, is_terminal
from .store import Store

logger = logging.getLogger("freeapi.worker")

EVENT_STREAM_END = {"event": "stream.end", "data": {}}


@dataclass
class Job:
    id: str
    session_id: str
    text: str
    state: JobState = JobState.QUEUED
    error_kind: str | None = None
    diagnostic: str | None = None
    final_text: str | None = None
    final_reasoning: str | None = None
    fresh_tab: bool = False
    options: dict[str, Any] = field(default_factory=dict)
    cancel_event: asyncio.Event = field(default_factory=asyncio.Event)
    subscribers: list[asyncio.Queue] = field(default_factory=list)
    history: list[dict[str, Any]] = field(default_factory=list)


class Worker:
    """Serial job executor: one browser session, one job at a time."""

    def __init__(
        self,
        settings: Settings,
        browser: BrowserController,
        adapter: ProviderAdapter,
        store: Store,
    ) -> None:
        self.settings = settings
        self.browser = browser
        self.adapter = adapter
        self.store = store
        self.jobs: dict[str, Job] = {}
        self._queue: asyncio.Queue[Job] = asyncio.Queue(maxsize=MAX_QUEUE_SIZE)
        self._task: asyncio.Task | None = None
        self._browser_operation_lock = asyncio.Lock()

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run())

    @property
    def queue_size(self) -> int:
        return self._queue.qsize()

    @property
    def healthy(self) -> bool:
        return self._task is not None and not self._task.done()

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    def submit(
        self,
        session_id: str,
        text: str,
        idempotency_key: str | None,
        fresh_tab: bool = False,
        options: dict[str, Any] | None = None,
    ) -> Job:
        if idempotency_key:
            existing = self.store.find_job_by_idempotency(session_id, idempotency_key)
            if existing is not None:
                job = self.jobs.get(existing["id"])
                if job is not None:
                    return job
        job = Job(
            id=uuid.uuid4().hex,
            session_id=session_id,
            text=text,
            fresh_tab=fresh_tab,
            options=options or {},
        )
        self.store.create_job(job.id, session_id, idempotency_key)
        self.jobs[job.id] = job
        try:
            self._queue.put_nowait(job)
        except asyncio.QueueFull:
            self._set_state(job, JobState.FAILED, "queue_full", "job queue is full")
            raise
        self._emit(job, "job.status", {"state": job.state.value})
        return job

    def cancel(self, job_id: str) -> bool:
        job = self.jobs.get(job_id)
        if job is None or is_terminal(job.state):
            return False
        job.cancel_event.set()
        if job.state == JobState.QUEUED:
            self._set_state(job, JobState.CANCELLED, "cancelled", "cancelled in queue")
        return True

    def subscribe(self, job_id: str) -> tuple[Job, asyncio.Queue] | None:
        job = self.jobs.get(job_id)
        if job is None:
            return None
        queue: asyncio.Queue = asyncio.Queue()
        for event in job.history:
            queue.put_nowait(event)
        if is_terminal(job.state):
            queue.put_nowait(EVENT_STREAM_END)
        else:
            job.subscribers.append(queue)
        return job, queue

    async def _run(self) -> None:
        while True:
            job = await self._queue.get()
            if is_terminal(job.state):
                continue
            try:
                await self._execute(job)
            except AdapterError as error:
                self._set_state(job, error.state, error.state.value, error.diagnostic)
            except Exception as error:  # noqa: BLE001
                logger.exception("job %s failed", job.id)
                self._set_state(job, JobState.FAILED, "internal_error", str(error))

    async def _wait_ready(self, page: Any, job: Job, timeout_s: float) -> str:
        """Poll page readiness while the SPA renders; only login_required
        fails fast. site_changed and human_action_required keep polling
        until the timeout, since a still-loading page can transiently look
        like either before the chat input renders."""
        retriable = ("site_changed", "human_action_required")
        deadline = time.monotonic() + timeout_s
        readiness = await self.adapter.inspect_readiness(page)
        while readiness in retriable and time.monotonic() < deadline:
            if job.cancel_event.is_set():
                raise AdapterError(JobState.CANCELLED, "cancelled while waiting")
            await asyncio.sleep(0.5)
            readiness = await self.adapter.inspect_readiness(page)
        return readiness

    async def _execute(self, job: Job) -> None:
        async with self._browser_operation_lock:
            await self._execute_locked(job)

    async def _execute_locked(self, job: Job) -> None:
        if job.fresh_tab and getattr(self.adapter, "supports_direct", False):
            submitted = False
            try:
                submitted = await self._converse_direct(job)
                if submitted:
                    return
            except DirectUnavailable:
                pass
            except DirectAuthExpired as error:
                if submitted:
                    raise AdapterError(
                        JobState.LOGIN_REQUIRED,
                        "credentials expired after direct submission; request was not replayed",
                    ) from error
                self.adapter.invalidate_direct_credentials()
                logger.info(
                    "job=%s adapter=%s direct credentials rejected; refreshing via browser",
                    job.id,
                    self.adapter.adapter_id,
                )
            except DirectProtocolRequired as error:
                if submitted:
                    raise AdapterError(
                        JobState.FAILED,
                        "provider rejected direct protocol after submission; request was not replayed",
                    ) from error
                logger.info(
                    "job=%s adapter=%s requires browser-generated request metadata",
                    job.id,
                    self.adapter.adapter_id,
                )

        self._set_state(job, JobState.PREPARING_BROWSER)
        try:
            await self.browser.start()
        except Exception as error:
            raise AdapterError(
                JobState.FAILED,
                "browser failed to start (profile may be locked by another "
                f"Chrome instance): {error}",
            )
        # A fresh tab gives the job a brand-new conversation (used by the
        # OpenAI-compatible endpoint, whose protocol is stateless); the
        # default reuses the persistent working page and its context.
        if job.fresh_tab:
            page = await self.browser.new_page()
        else:
            page = await self.browser.page()
        keep_open = False
        preserve_browser = False
        try:
            await self._converse(job, page)
        except AdapterError as error:
            preserve_browser = error.state in {
                JobState.LOGIN_REQUIRED,
                JobState.HUMAN_ACTION_REQUIRED,
            }
            # Leave the tab showing the provider's login wall so the user can
            # sign in there, unless a working tab already sits on the site.
            if (
                job.fresh_tab
                and error.state
                in {JobState.LOGIN_REQUIRED, JobState.HUMAN_ACTION_REQUIRED}
                and not page.is_closed()
                and self.browser.current_page is None
            ):
                self.browser.adopt(page)
                keep_open = True
            raise
        finally:
            if job.fresh_tab and not keep_open:
                try:
                    await self.adapter.cleanup_conversation(page)
                except Exception:  # noqa: BLE001
                    logger.exception("conversation cleanup failed for job %s", job.id)
            if job.fresh_tab and not keep_open and not page.is_closed():
                try:
                    await page.close()
                except Exception:  # noqa: BLE001
                    pass
            # Keep the context only while another queued request can reuse it,
            # or while the account owner must interact with a login/challenge.
            # Closing only the final page of a persistent context creates a new
            # about:blank tab, so idle cleanup must stop the whole context.
            if job.fresh_tab and not preserve_browser and self._queue.empty():
                try:
                    await self.browser.stop()
                except Exception:  # noqa: BLE001
                    logger.exception("browser auto-close failed for job %s", job.id)

    async def account_usage(self) -> dict[str, Any]:
        getter = getattr(self.adapter, "get_account_usage", None)
        if getter is None:
            raise AdapterError(
                JobState.FAILED,
                f"{self.adapter.adapter_id} does not expose account usage",
            )
        async with self._browser_operation_lock:
            try:
                await self.browser.start()
            except Exception as error:
                raise AdapterError(
                    JobState.FAILED,
                    "browser failed to start (profile may be locked by another "
                    f"Chrome instance): {error}",
                ) from error
            page = await self.browser.new_page()
            try:
                await page.goto(
                    self.adapter.target_url_for({}), wait_until="domcontentloaded"
                )
                return await getter(page)
            finally:
                try:
                    await self.adapter.cleanup_conversation(page)
                except Exception:  # noqa: BLE001
                    logger.exception("account usage page cleanup failed")
                if not page.is_closed():
                    try:
                        await page.close()
                    except Exception:  # noqa: BLE001
                        pass
                try:
                    await self.browser.stop()
                except Exception:  # noqa: BLE001
                    logger.exception("browser auto-close failed after account usage")

    async def open_provider_page(self) -> str:
        """Open the provider in this worker's browser without racing a job."""
        async with self._browser_operation_lock:
            try:
                await self.browser.start()
            except Exception as error:
                raise AdapterError(
                    JobState.FAILED,
                    "browser failed to start (profile may be locked by another "
                    f"Chrome instance): {error}",
                ) from error
            page = await self.browser.page()
            if not await self.adapter.detect_page(page):
                await page.goto(
                    self.adapter.target_url_for({}),
                    wait_until="domcontentloaded",
                )
            return await self.adapter.inspect_readiness(page)

    async def assisted_login(
        self,
        credentials: Any,
        update: Any,
        cancel_event: asyncio.Event,
        *,
        timeout_s: float = 300.0,
    ) -> str:
        """Run provider-specific assisted login without racing normal jobs."""
        if self.adapter.adapter_id != "devin":
            raise ValueError("assisted login is only available for Devin")
        from .devin_login import run_assisted_login

        async with self._browser_operation_lock:
            result = await run_assisted_login(
                self.browser,
                self.adapter,
                credentials,
                update,
                cancel_event,
                timeout_s=timeout_s,
            )
            if result == "authenticated":
                try:
                    await self.browser.stop()
                except Exception:  # noqa: BLE001
                    logger.exception("browser auto-close failed after Devin login")
            return result

    async def _converse(self, job: Job, page: Any) -> None:
        settings = self.settings
        if not await self.adapter.detect_page(page):
            await page.goto(
                self.adapter.target_url_for(job.options),
                wait_until="domcontentloaded",
            )

        self._set_state(job, JobState.CHECKING_PAGE)
        readiness = await self._wait_ready(page, job, settings.page_ready_timeout_s)
        if readiness != "ready":
            state = JobState(readiness)
            raise AdapterError(state, f"page not ready: {readiness}")

        if job.cancel_event.is_set():
            raise AdapterError(JobState.CANCELLED, "cancelled before typing")

        # Keep only an in-memory snapshot. The persistent browser profile
        # remains the source of truth and is reopened if the snapshot expires.
        await self.adapter.capture_direct_credentials(page)

        self._set_state(job, JobState.TYPING)
        await self.adapter.send_message(
            page,
            job.text,
            model_param=job.options.get("model_param"),
            images=job.options.get("images"),
            mode=job.options.get("mode"),
        )
        self._set_state(job, JobState.SUBMITTED)
        self._set_state(job, JobState.WAITING_FOR_RESPONSE)

        started = False

        async def on_delta(delta: str, channel: str) -> None:
            nonlocal started
            if not started:
                started = True
                self._set_state(job, JobState.STREAMING)
                self._emit(job, "response.started", {})
            self._emit(job, "response.delta", {"text": delta, "channel": channel})

        outcome = await self.adapter.observe_response(
            page,
            on_delta,
            job.cancel_event,
            start_timeout_s=settings.response_start_timeout_s,
            total_timeout_s=settings.response_total_timeout_s,
            stable_window_s=settings.response_stable_window_s,
            poll_interval_s=settings.poll_interval_s,
        )
        job.final_text = outcome.text
        job.final_reasoning = outcome.reasoning
        self._emit(
            job,
            "response.completed",
            {
                "text": outcome.text,
                "reasoning": outcome.reasoning,
                "completion_signal": outcome.completion_signal,
            },
        )
        self._set_state(job, JobState.COMPLETED)

    async def _converse_direct(self, job: Job) -> bool:
        """Try one stateless turn without launching Chromium.

        ``False`` means no request was accepted and the caller may safely use
        the browser fallback. Once ``on_submitted`` runs, failures are never
        replayed automatically because the provider may already be working.
        """
        settings = self.settings
        submitted = False
        started = False

        async def on_submitted() -> None:
            nonlocal submitted
            if submitted:
                return
            submitted = True
            self._set_state(job, JobState.SUBMITTED)
            self._set_state(job, JobState.WAITING_FOR_RESPONSE)

        async def on_delta(delta: str, channel: str) -> None:
            nonlocal started
            if not submitted:
                await on_submitted()
            if not started:
                started = True
                self._set_state(job, JobState.STREAMING)
                self._emit(job, "response.started", {})
            self._emit(job, "response.delta", {"text": delta, "channel": channel})

        try:
            outcome = await self.adapter.direct_converse(
                job.text,
                on_submitted,
                on_delta,
                job.cancel_event,
                model_param=job.options.get("model_param"),
                images=job.options.get("images"),
                start_timeout_s=settings.response_start_timeout_s,
                total_timeout_s=settings.response_total_timeout_s,
                poll_interval_s=settings.poll_interval_s,
            )
        except (DirectUnavailable, DirectAuthExpired, DirectProtocolRequired):
            if submitted:
                raise AdapterError(
                    JobState.FAILED,
                    "direct request may have been accepted; automatic replay was suppressed",
                )
            raise
        if not submitted:
            raise DirectProtocolRequired
        job.final_text = outcome.text
        job.final_reasoning = outcome.reasoning
        self._emit(
            job,
            "response.completed",
            {
                "text": outcome.text,
                "reasoning": outcome.reasoning,
                "completion_signal": outcome.completion_signal,
            },
        )
        self._set_state(job, JobState.COMPLETED)
        return True

    def _set_state(
        self,
        job: Job,
        state: JobState,
        error_kind: str | None = None,
        diagnostic: str | None = None,
    ) -> None:
        job.state = state
        job.error_kind = error_kind or job.error_kind
        job.diagnostic = diagnostic or job.diagnostic
        self.store.update_job(job.id, state, error_kind, diagnostic)
        logger.info("job=%s state=%s error=%s", job.id, state.value, error_kind or "-")
        payload: dict[str, Any] = {"state": state.value}
        if error_kind:
            payload["error_kind"] = error_kind
        if diagnostic:
            payload["diagnostic"] = diagnostic
        if state == JobState.HUMAN_ACTION_REQUIRED:
            self._emit(job, "human_action.required", payload)
        elif state in {
            JobState.FAILED,
            JobState.TIMEOUT,
            JobState.SITE_CHANGED,
            JobState.LOGIN_REQUIRED,
            JobState.RATE_LIMITED,
            JobState.CANCELLED,
        }:
            self._emit(job, "job.failed", payload)
        else:
            self._emit(job, "job.status", payload)
        if is_terminal(state):
            self._finish(job)

    def _emit(self, job: Job, event: str, data: dict[str, Any]) -> None:
        message = {"event": event, "data": data}
        job.history.append(message)
        if event != "response.delta":
            self.store.add_job_event(job.id, event, data)
        for queue in job.subscribers:
            queue.put_nowait(message)

    def _finish(self, job: Job) -> None:
        for queue in job.subscribers:
            queue.put_nowait(EVENT_STREAM_END)
        job.subscribers.clear()
