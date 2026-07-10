from __future__ import annotations

from pathlib import Path

from playwright.async_api import (
    BrowserContext,
    Page,
    Playwright,
    async_playwright,
)


class BrowserController:
    """Owns a dedicated, visible Chromium with an isolated user profile."""

    def __init__(self, profile_dir: Path, headless: bool = False) -> None:
        self.profile_dir = profile_dir
        self.headless = headless
        self._playwright: Playwright | None = None
        self._context: BrowserContext | None = None

    @property
    def running(self) -> bool:
        return self._context is not None

    async def start(self) -> None:
        if self._context is not None:
            return
        self.profile_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._playwright = await async_playwright().start()
        self._context = await self._playwright.chromium.launch_persistent_context(
            str(self.profile_dir),
            headless=self.headless,
            viewport=None,
        )
        self._context.on("close", self._on_close)

    def _on_close(self, _context: BrowserContext) -> None:
        self._context = None

    async def page(self) -> Page:
        if self._context is None:
            raise RuntimeError("browser is not running")
        pages = self._context.pages
        return pages[0] if pages else await self._context.new_page()

    async def stop(self) -> None:
        if self._context is not None:
            context, self._context = self._context, None
            try:
                await context.close()
            except Exception:
                pass
        if self._playwright is not None:
            playwright, self._playwright = self._playwright, None
            await playwright.stop()
