import asyncio

import pytest

from freeapi.adapters.base import AdapterError, AdapterOutcome
from freeapi.config import Settings
from freeapi.direct import DirectAuthExpired, DirectUnavailable
from freeapi.state import JobState
from freeapi.store import Store
from freeapi.worker import Job, Worker


class FakePage:
    def __init__(self) -> None:
        self.closed = False

    def is_closed(self) -> bool:
        return self.closed

    async def close(self) -> None:
        self.closed = True

    async def goto(self, _url: str, **_kwargs) -> None:
        pass


class FakeBrowser:
    def __init__(self) -> None:
        self._page: FakePage | None = None
        self.new_pages: list[FakePage] = []
        self.stop_calls = 0
        self.start_calls = 0

    async def start(self) -> None:
        self.start_calls += 1

    async def page(self) -> FakePage:
        if self._page is None or self._page.is_closed():
            self._page = FakePage()
        return self._page

    @property
    def current_page(self) -> FakePage | None:
        if self._page is not None and not self._page.is_closed():
            return self._page
        return None

    def adopt(self, page: FakePage) -> None:
        self._page = page

    async def new_page(self) -> FakePage:
        page = FakePage()
        self.new_pages.append(page)
        return page

    async def stop(self) -> None:
        self.stop_calls += 1
        if self._page is not None:
            await self._page.close()
        for page in self.new_pages:
            if not page.is_closed():
                await page.close()
        self._page = None


class FailingAdapter:
    def __init__(self, state: JobState) -> None:
        self.state = state


def make_worker(tmp_path, state: JobState) -> tuple[Worker, FakeBrowser]:
    browser = FakeBrowser()
    worker = Worker(
        Settings(profile_dir=tmp_path / "profile", db_path=tmp_path / "db.sqlite"),
        browser,  # type: ignore[arg-type]
        FailingAdapter(state),  # type: ignore[arg-type]
        Store(tmp_path / "db.sqlite"),
    )

    async def converse(job: Job, page: FakePage) -> None:
        raise AdapterError(state, f"page not ready: {state.value}")

    worker._converse = converse  # type: ignore[method-assign]
    return worker, browser


def run_job(worker: Worker, fresh_tab: bool) -> Job:
    async def go() -> Job:
        job = Job(id="j1", session_id="s1", text="hi", fresh_tab=fresh_tab)
        with pytest.raises(AdapterError):
            await worker._execute(job)
        return job

    return asyncio.run(go())


def test_fresh_tab_kept_open_on_login_required(tmp_path):
    worker, browser = make_worker(tmp_path, JobState.LOGIN_REQUIRED)
    run_job(worker, fresh_tab=True)
    assert len(browser.new_pages) == 1
    assert not browser.new_pages[0].is_closed()
    assert browser.current_page is browser.new_pages[0]
    assert browser.stop_calls == 0


def test_second_login_required_tab_is_closed(tmp_path):
    worker, browser = make_worker(tmp_path, JobState.LOGIN_REQUIRED)
    run_job(worker, fresh_tab=True)
    run_job(worker, fresh_tab=True)
    assert len(browser.new_pages) == 2
    assert not browser.new_pages[0].is_closed()
    assert browser.new_pages[1].is_closed()
    assert browser.stop_calls == 0


def test_fresh_tab_closed_on_other_errors(tmp_path):
    worker, browser = make_worker(tmp_path, JobState.SITE_CHANGED)
    run_job(worker, fresh_tab=True)
    assert len(browser.new_pages) == 1
    assert browser.new_pages[0].is_closed()
    assert browser.stop_calls == 1


def test_human_action_page_is_kept_open(tmp_path):
    worker, browser = make_worker(tmp_path, JobState.HUMAN_ACTION_REQUIRED)
    run_job(worker, fresh_tab=True)
    assert not browser.new_pages[0].is_closed()
    assert browser.current_page is browser.new_pages[0]
    assert browser.stop_calls == 0


def test_successful_fresh_tab_closes_entire_browser(tmp_path):
    worker, browser = make_worker(tmp_path, JobState.SITE_CHANGED)

    async def converse(job: Job, page: FakePage) -> None:
        return None

    worker._converse = converse  # type: ignore[method-assign]

    async def go() -> None:
        job = Job(id="j1", session_id="s1", text="hi", fresh_tab=True)
        await worker._execute(job)

    asyncio.run(go())
    assert browser.new_pages[0].is_closed()
    assert browser.stop_calls == 1


def test_successful_fresh_tab_reuses_browser_while_another_job_is_queued(tmp_path):
    worker, browser = make_worker(tmp_path, JobState.SITE_CHANGED)

    async def converse(job: Job, page: FakePage) -> None:
        return None

    worker._converse = converse  # type: ignore[method-assign]

    async def go() -> None:
        queued = Job(id="j2", session_id="s2", text="next", fresh_tab=True)
        worker._queue.put_nowait(queued)
        current = Job(id="j1", session_id="s1", text="hi", fresh_tab=True)
        await worker._execute(current)

    asyncio.run(go())
    assert browser.new_pages[0].is_closed()
    assert browser.stop_calls == 0


def test_account_usage_closes_entire_browser(tmp_path):
    class UsageAdapter:
        adapter_id = "devin"

        def target_url_for(self, _options) -> str:
            return "https://app.devin.ai/"

        async def get_account_usage(self, _page) -> dict[str, float]:
            return {"remaining_balance": 12.5}

        async def cleanup_conversation(self, _page) -> None:
            pass

    browser = FakeBrowser()
    worker = Worker(
        Settings(profile_dir=tmp_path / "profile", db_path=tmp_path / "db.sqlite"),
        browser,  # type: ignore[arg-type]
        UsageAdapter(),  # type: ignore[arg-type]
        Store(tmp_path / "db.sqlite"),
    )

    assert asyncio.run(worker.account_usage())["remaining_balance"] == 12.5
    assert browser.new_pages[0].is_closed()
    assert browser.stop_calls == 1


def test_successful_assisted_login_closes_entire_browser(tmp_path, monkeypatch):
    class LoginAdapter:
        adapter_id = "devin"

    async def fake_login(*_args, **_kwargs) -> str:
        return "authenticated"

    monkeypatch.setattr("freeapi.devin_login.run_assisted_login", fake_login)
    browser = FakeBrowser()
    worker = Worker(
        Settings(profile_dir=tmp_path / "profile", db_path=tmp_path / "db.sqlite"),
        browser,  # type: ignore[arg-type]
        LoginAdapter(),  # type: ignore[arg-type]
        Store(tmp_path / "db.sqlite"),
    )

    result = asyncio.run(
        worker.assisted_login(None, lambda *_args: None, asyncio.Event())
    )
    assert result == "authenticated"
    assert browser.stop_calls == 1


def make_direct_worker(tmp_path, adapter) -> tuple[Worker, FakeBrowser]:
    browser = FakeBrowser()
    worker = Worker(
        Settings(profile_dir=tmp_path / "profile", db_path=tmp_path / "db.sqlite"),
        browser,  # type: ignore[arg-type]
        adapter,
        Store(tmp_path / "db.sqlite"),
    )
    return worker, browser


def test_direct_success_does_not_start_browser(tmp_path):
    class DirectAdapter:
        adapter_id = "direct"
        supports_direct = True

        async def direct_converse(self, _text, on_submitted, on_delta, *_args, **_kwargs):
            await on_submitted()
            await on_delta("OK", "answer")
            return AdapterOutcome("OK", "direct")

    worker, browser = make_direct_worker(tmp_path, DirectAdapter())

    async def go() -> Job:
        job = Job(id="direct-ok", session_id="s1", text="hi", fresh_tab=True)
        await worker._execute(job)
        return job

    job = asyncio.run(go())
    assert job.state == JobState.COMPLETED
    assert job.final_text == "OK"
    assert browser.start_calls == 0


def test_missing_direct_credentials_falls_back_to_browser(tmp_path):
    class DirectAdapter:
        adapter_id = "direct"
        supports_direct = True

        async def direct_converse(self, *_args, **_kwargs):
            raise DirectUnavailable

    worker, browser = make_direct_worker(tmp_path, DirectAdapter())

    async def converse(_job: Job, _page: FakePage) -> None:
        return None

    worker._converse = converse  # type: ignore[method-assign]
    asyncio.run(
        worker._execute(
            Job(id="direct-missing", session_id="s1", text="hi", fresh_tab=True)
        )
    )
    assert browser.start_calls == 1


def test_rejected_direct_credentials_are_invalidated_before_browser_fallback(tmp_path):
    class DirectAdapter:
        adapter_id = "direct"
        supports_direct = True

        def __init__(self) -> None:
            self.invalidations = 0

        async def direct_converse(self, *_args, **_kwargs):
            raise DirectAuthExpired

        def invalidate_direct_credentials(self) -> None:
            self.invalidations += 1

    adapter = DirectAdapter()
    worker, browser = make_direct_worker(tmp_path, adapter)

    async def converse(_job: Job, _page: FakePage) -> None:
        return None

    worker._converse = converse  # type: ignore[method-assign]
    asyncio.run(
        worker._execute(
            Job(id="direct-expired", session_id="s1", text="hi", fresh_tab=True)
        )
    )
    assert adapter.invalidations == 1
    assert browser.start_calls == 1


def test_direct_failure_after_submission_is_never_replayed(tmp_path):
    class DirectAdapter:
        adapter_id = "direct"
        supports_direct = True

        async def direct_converse(self, _text, on_submitted, *_args, **_kwargs):
            await on_submitted()
            raise DirectAuthExpired

    worker, browser = make_direct_worker(tmp_path, DirectAdapter())

    async def go() -> None:
        job = Job(id="direct-accepted", session_id="s1", text="hi", fresh_tab=True)
        with pytest.raises(AdapterError) as raised:
            await worker._execute(job)
        assert raised.value.state == JobState.FAILED

    asyncio.run(go())
    assert browser.start_calls == 0
