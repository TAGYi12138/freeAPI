"""Capture MiniMax delete-flow details (confirm dialog + active session marker).

Run with the freeAPI venv active and `freeapi serve` STOPPED.

    python minimax_probe3.py

Fully automatic: sends a throwaway message, prints the post-send URL, the
active recent-task item's markup, then opens that item's 更多 -> 删除 and dumps
the confirm dialog. Paste the whole output back.
"""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

from playwright.async_api import async_playwright

from freeapi.adapters.minimax import MINIMAX_URL, MinimaxAdapter

APP_DIR = Path(os.environ.get("FREEAPI_HOME", Path.home() / ".freeapi"))
PROFILE = APP_DIR / "profiles" / "minimax"

ACTIVE_ITEM_JS = r"""
() => {
  // Recent-task items are the small buttons in the sidebar; dump each with its
  // classes so we can see which one is marked active/selected.
  const items = Array.from(document.querySelectorAll('button')).filter(b => {
    const c = (b.className||'').toString();
    return c.includes('h-[30px]') && c.includes('transition-colors');
  });
  return items.slice(0, 6).map(b => ({
    text: (b.textContent||'').trim().slice(0, 24),
    cls: (b.className||'').toString(),
  }));
}
"""

DIALOG_JS = r"""
() => {
  const out = [];
  const nodes = Array.from(document.querySelectorAll(
    'button, [role="button"], .ant-btn, .ant-modal-content *'
  ));
  for (const el of nodes) {
    const rect = el.getBoundingClientRect();
    if (rect.width === 0 && rect.height === 0) continue;
    const txt = (el.textContent||'').trim();
    if (!txt || txt.length > 30) continue;
    out.push({
      tag: el.tagName, text: txt,
      cls: (el.className && el.className.toString ? el.className.toString():'').slice(0,70),
    });
  }
  // de-dup by text
  const seen = new Set(); const uniq = [];
  for (const o of out) { if (seen.has(o.text)) continue; seen.add(o.text); uniq.push(o); }
  return uniq;
}
"""


async def main() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
    except Exception:
        pass
    async with async_playwright() as pw:
        ctx = await pw.chromium.launch_persistent_context(str(PROFILE), headless=False)
        page = ctx.pages[0] if ctx.pages else await ctx.new_page()
        await page.goto(MINIMAX_URL, wait_until="domcontentloaded")
        await asyncio.sleep(2.5)

        adapter = MinimaxAdapter()
        if await adapter.inspect_readiness(page) == "login_required":
            print("[probe] NOT LOGGED IN.")
            input("press Enter to close...")
            await ctx.close()
            return

        print("[probe] sending throwaway message...")
        try:
            await adapter.send_message(page, "只回复OK")
            await asyncio.sleep(5.0)
        except Exception as error:  # noqa: BLE001
            print(f"[probe] send failed: {error}")

        session_id = await page.evaluate(
            "() => (window.__freeapiMinimax||{}).sessionId || ''"
        )
        print(f"[probe] page.url = {page.url}")
        print(f"[probe] sessionId = {session_id}")

        print("\n===== RECENT-TASK ITEMS (look for the active/selected one) =====")
        for it in await page.evaluate(ACTIVE_ITEM_JS):
            print(it)

        # Hover the first recent-task item and open its 更多 menu.
        print("\n[probe] opening 更多 menu on the top recent-task item...")
        try:
            item = page.locator(
                'button[class*="h-[30px]"][class*="transition-colors"]'
            ).first
            await item.hover()
            await asyncio.sleep(0.4)
            more = page.locator('button[aria-label="更多"]').first
            await more.click()
            await asyncio.sleep(0.6)
            print("===== DROPDOWN MENU ITEMS =====")
            for it in await page.evaluate(DIALOG_JS):
                print(it)
            # Click 删除
            await page.locator('li.ant-dropdown-menu-item:has-text("删除")').first.click()
            await asyncio.sleep(0.8)
            print("\n===== CONFIRM DIALOG (after clicking 删除) =====")
            for it in await page.evaluate(DIALOG_JS):
                print(it)
        except Exception as error:  # noqa: BLE001
            print(f"[probe] menu/delete flow failed: {error}")

        print("\n[probe] NOTE: do NOT confirm if you want to keep the chat.")
        input("[probe] press Enter to close...")
        await ctx.close()


if __name__ == "__main__":
    asyncio.run(main())
