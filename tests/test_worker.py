import asyncio

import pytest

from freeapi.adapters.base import AdapterError
from freeapi.config import Settings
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


class FakeBrowser:
    def __init__(self) -> None:
        self._page: FakePage | None = None
        self.new_pages: list[FakePage] = []

    async def start(self) -> None:
        pass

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


def test_second_login_required_tab_is_closed(tmp_path):
    worker, browser = make_worker(tmp_path, JobState.LOGIN_REQUIRED)
    run_job(worker, fresh_tab=True)
    run_job(worker, fresh_tab=True)
    assert len(browser.new_pages) == 2
    assert not browser.new_pages[0].is_closed()
    assert browser.new_pages[1].is_closed()


def test_fresh_tab_closed_on_other_errors(tmp_path):
    worker, browser = make_worker(tmp_path, JobState.SITE_CHANGED)
    run_job(worker, fresh_tab=True)
    assert len(browser.new_pages) == 1
    assert browser.new_pages[0].is_closed()
