"""Headless end-to-end smoke test for the bundled management console.

This test uses a temporary Bailian + Devin gateway and never opens a provider
browser or sends a model request.
"""

from __future__ import annotations

import asyncio
import os
import re
import socket
import sys
import tempfile
from pathlib import Path

import uvicorn
from playwright.async_api import async_playwright, expect

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from freeapi.config import Settings
from freeapi.gateway import create_app
from freeapi.worker import Worker


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


async def main() -> None:
    root = Path(tempfile.mkdtemp(prefix="freeapi-e2e-"))
    port = free_port()
    os.environ["FREEAPI_TOKEN"] = "e2e-admin-token"
    os.environ["FREEAPI_HOME"] = str(root)
    async def fake_assisted_login(
        self, credentials, update, cancel_event, *, timeout_s=300.0
    ):
        update("authenticated", "E2E 登录成功", False)
        return "authenticated"

    async def fake_account_usage(self):
        return {
            "object": "provider.account_usage",
            "provider": "devin",
            "currency": "USD",
            "remaining_balance": 12.34,
            "plan": "free",
        }

    Worker.assisted_login = fake_assisted_login
    Worker.account_usage = fake_account_usage
    app = create_app(
        Settings(
            host="127.0.0.1",
            port=port,
            adapter="bailian",
            adapters=["bailian", "devin"],
            devin_accounts=["default"],
            profile_dir=root / "profile",
            db_path=root / "freeapi.sqlite",
        )
    )
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    )
    server_task = asyncio.create_task(server.serve())
    try:
        for _ in range(100):
            if server.started:
                break
            await asyncio.sleep(0.05)
        if not server.started:
            raise RuntimeError("test gateway did not start")

        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=True)
            page = await browser.new_page(viewport={"width": 1600, "height": 1200})
            await page.goto(f"http://127.0.0.1:{port}/")
            await expect(page).to_have_title("freeAPI 控制台")
            await expect(page.locator("#serviceText")).to_contain_text("运行中")

            await page.locator('[data-page="keys"]').click()
            await page.locator("#keyName").fill("e2e-client")
            await page.locator("#keyModels").fill("qwen3.7-max")
            await page.locator("#keyMinuteLimit").fill("10")
            await page.locator("#keyDailyLimit").fill("100")
            await page.locator("#createKey").click()
            await expect(page.locator("#newKeyResult code")).to_contain_text("freeapi_")
            await expect(page.locator("#keysTable")).to_contain_text("e2e-client")

            await page.locator('[data-page="routing"]').click()
            await page.locator("#routingDefault").fill("qwen3.7-max")
            await page.locator("#routingAliases").fill(
                '{"e2e-fast":"qwen3.7-max"}'
            )
            await page.locator("#routingFallbacks").fill("{}")
            await page.locator("#saveRouting").click()
            await expect(page.locator("#toast")).to_contain_text("模型路由配置已保存")

            await page.locator('[data-page="requests"]').click()
            async with page.expect_download() as download_info:
                await page.locator("#exportRequestsCsv").click()
            assert (await download_info.value).suggested_filename.endswith(".csv")

            await page.locator('[data-page="accounts"]').click()
            await expect(page.locator("#accountsTable")).to_contain_text("default")
            default_row = page.locator("#accountsTable tr").filter(has_text="default")
            await default_row.get_by_role("button", name="刷新额度").click()
            await expect(default_row).to_contain_text("$12.34")
            await expect(page.locator("#accountSummary")).to_contain_text("$12.34")
            await expect(page.locator("#accountSummary")).to_contain_text("1/1 个账号")
            await page.locator("#accountsTable").get_by_role(
                "button", name="辅助登录"
            ).click()
            await expect(page.locator("#loginDialog")).to_be_visible()
            await expect(page.locator("#loginDialog")).to_contain_text("Devin 辅助登录")
            await expect(page.locator("#rememberLoginCredentials")).to_be_visible()
            await page.locator("#loginUsername").fill("octocat@example.com")
            await page.locator("#loginPassword").fill("not-submitted")
            await page.locator("#startAssistedLogin").click()
            await expect(page.locator("#loginStatusCard")).to_contain_text(
                "E2E 登录成功"
            )
            await page.locator("#closeLoginDialog").click()

            await page.locator("#addAccount").click()
            await expect(page.locator("#loginDialog")).to_be_visible()
            await expect(page.locator("#loginDialogTitle")).to_have_text(
                "添加 Devin 账号"
            )
            await page.locator("#loginUsername").fill("octocat@example.com")
            await page.locator("#loginPassword").fill("e2e-only")
            await page.locator("#startAssistedLogin").click()
            await expect(page.locator("#accountsTable")).to_contain_text("octocat")
            await expect(page.locator("#loginDialogAccount")).to_have_text("octocat")
            await page.locator("#closeLoginDialog").click()

            await page.locator("#addAccount").click()
            await page.locator("#loginUsername").fill("octocat@example.com")
            await page.locator("#loginPassword").fill("e2e-only")
            await page.locator("#startAssistedLogin").click()
            await expect(page.locator("#accountsTable")).to_contain_text(
                re.compile(r"octocat-\d{8}-\d{6}")
            )
            await page.locator("#closeLoginDialog").click()

            await page.locator("#batchAddAccounts").click()
            await expect(page.locator("#batchAccountDialog")).to_be_visible()
            await page.locator("#batchAccountInput").fill(
                "alpha@example.com----batch-secret-one\n"
                "beta@example.com----batch-secret-two"
            )
            await page.locator("#startBatchAccounts").click()
            await expect(page.locator("#batchAccountInput")).to_have_value("")
            await expect(page.locator("#batchAccountSummary")).to_contain_text(
                "成功 2"
            )
            await expect(page.locator("#batchAccountResults")).not_to_contain_text(
                "batch-secret"
            )
            await expect(page.locator("#accountsTable")).to_contain_text("alpha")
            await expect(page.locator("#accountsTable")).to_contain_text("beta")
            await page.locator("#closeBatchAccounts").click()

            await page.locator('[data-page="system"]').click()
            await expect(page.locator("#systemDetails")).to_contain_text("Schema 版本")
            await expect(page.locator("#systemDetails")).to_contain_text("6")
            await browser.close()
    finally:
        server.should_exit = True
        await server_task


if __name__ == "__main__":
    asyncio.run(main())
    print("console e2e: PASS")
