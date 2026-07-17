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

    def __init__(
        self,
        profile_dir: Path,
        headless: bool = False,
        target_url_fragment: str = "",
    ) -> None:
        self.profile_dir = profile_dir
        self.headless = headless
        self.target_url_fragment = target_url_fragment
        self._playwright: Playwright | None = None
        self._context: BrowserContext | None = None
        self._page: Page | None = None

    @property
    def running(self) -> bool:
        return self._context is not None

    async def start(self) -> None:
        if self._context is not None:
            return
        self.profile_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        if self._playwright is None:
            self._playwright = await async_playwright().start()
        try:
            self._context = await self._playwright.chromium.launch_persistent_context(
                str(self.profile_dir),
                headless=self.headless,
                viewport=None,
            )
        except Exception:
            # A crashed Playwright driver can leave the Python handle present but
            # unusable. Recreate the driver once; request-level error handling will
            # report the original provider failure if the second launch also fails.
            try:
                await self._playwright.stop()
            except Exception:
                pass
            self._playwright = await async_playwright().start()
            self._context = await self._playwright.chromium.launch_persistent_context(
                str(self.profile_dir),
                headless=self.headless,
                viewport=None,
            )
        self._context.on("close", self._on_close)

    def _on_close(self, _context: BrowserContext) -> None:
        self._context = None
        self._page = None

    async def page(self) -> Page:
        """Return the dedicated working page.

        Keeps a stable page handle across calls so stray tabs (e.g. an
        about:blank page opened by the site or by Chromium itself) are never
        picked up by mistake. Prefers an existing tab already on the target
        site, then any non-blank tab.
        """
        if self._context is None:
            raise RuntimeError("browser is not running")
        if self._page is not None and not self._page.is_closed():
            return self._page
        pages = [p for p in self._context.pages if not p.is_closed()]
        chosen: Page | None = None
        if self.target_url_fragment:
            for candidate in pages:
                if self.target_url_fragment in candidate.url:
                    chosen = candidate
                    break
        if chosen is None:
            for candidate in pages:
                if candidate.url not in ("", "about:blank"):
                    chosen = candidate
                    break
        if chosen is None:
            chosen = pages[0] if pages else await self._context.new_page()
        self._page = chosen
        return chosen

    @property
    def current_page(self) -> Page | None:
        """The stable working page, if one has been chosen and is still open."""
        if self._page is not None and not self._page.is_closed():
            return self._page
        return None

    @property
    def pages(self) -> list[Page]:
        """Return all live pages in this account's persistent context."""
        if self._context is None:
            return []
        return [page for page in self._context.pages if not page.is_closed()]

    def adopt(self, page: Page) -> None:
        """Make ``page`` the stable working page returned by :meth:`page`."""
        self._page = page

    async def new_page(self) -> Page:
        """Open a fresh tab, without touching the stable working page."""
        if self._context is None:
            raise RuntimeError("browser is not running")
        return await self._context.new_page()

    async def stop(self) -> None:
        self._page = None
        if self._context is not None:
            context, self._context = self._context, None
            try:
                await context.close()
            except Exception:
                pass
        if self._playwright is not None:
            playwright, self._playwright = self._playwright, None
            await playwright.stop()
