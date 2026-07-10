import { mkdir } from "node:fs/promises";
import { homedir } from "node:os";
import { join, resolve } from "node:path";
import { parseArgs } from "node:util";

import { chromium } from "playwright";

const DEFAULT_TIMEOUT_MS = 30_000;
const BAILIAN_EXPERIENCE_URL =
  "https://bailian.console.aliyun.com/cn-beijing?tab=model#/efm/model_experience_center/text?modelId=qwen3.7-max";

interface CliOptions {
  profileDir: string;
  timeoutMs: number;
}

async function main(): Promise<void> {
  const options = readOptions();
  await mkdir(options.profileDir, { recursive: true, mode: 0o700 });

  const context = await chromium.launchPersistentContext(options.profileDir, {
    headless: false,
    viewport: null,
  });
  const contextClosed = new Promise<void>((resolveClosed) => {
    context.once("close", () => resolveClosed());
  });
  const closeContext = (): void => {
    void context.close();
  };

  process.once("SIGINT", closeContext);
  process.once("SIGTERM", closeContext);
  try {
    const page = context.pages()[0] ?? (await context.newPage());
    await page.goto(BAILIAN_EXPERIENCE_URL, {
      waitUntil: "domcontentloaded",
      timeout: options.timeoutMs,
    });
    console.log(`已打开：${page.url()}`);
    console.log("请直接查看浏览器页面；关闭浏览器窗口或按 Ctrl+C 退出。");
    await contextClosed;
  } finally {
    process.removeListener("SIGINT", closeContext);
    process.removeListener("SIGTERM", closeContext);
    await context.close().catch(() => undefined);
  }
}

function readOptions(): CliOptions {
  const { positionals, values } = parseArgs({
    allowPositionals: true,
    options: {
      profile: { type: "string" },
      "timeout-ms": {
        type: "string",
        default: String(DEFAULT_TIMEOUT_MS),
      },
    },
  });

  if (positionals.length !== 1 || positionals[0] !== "bailian") {
    throw new Error(
      "用法: node dist/cli.js bailian [--profile PATH] [--timeout-ms NUMBER]",
    );
  }

  const timeoutMs = positiveInteger(values["timeout-ms"], "--timeout-ms");
  const defaultProfile = join(homedir(), ".freeapi", "profiles", "bailian");

  return {
    profileDir: resolve(values.profile ?? defaultProfile),
    timeoutMs,
  };
}

function positiveInteger(value: string, option: string): number {
  const parsed = Number(value);

  if (!Number.isSafeInteger(parsed) || parsed <= 0) {
    throw new Error(`${option} 必须是正整数。`);
  }

  return parsed;
}

main().catch((error: unknown) => {
  const message = error instanceof Error ? error.message : String(error);
  console.error(message);
  process.exitCode = 1;
});
