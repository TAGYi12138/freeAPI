import { mkdir } from "node:fs/promises";
import { homedir } from "node:os";
import { join, resolve } from "node:path";
import { parseArgs } from "node:util";

import { chromium, type BrowserContext } from "playwright";

import {
  BAILIAN_EXPERIENCE_URL,
  probeBailianPage,
} from "./bailian/probe.js";
import type { BailianProbeResult } from "./bailian/classify.js";

const DEFAULT_TIMEOUT_MS = 30_000;
const DEFAULT_MAX_WAIT_MS = 300_000;
const POLL_INTERVAL_MS = 2_000;

interface CliOptions {
  profileDir: string;
  headless: boolean;
  waitForReady: boolean;
  timeoutMs: number;
  maxWaitMs: number;
}

const exitCodes = {
  ready: 0,
  login_required: 2,
  human_action_required: 3,
  site_changed: 4,
} as const;

async function main(): Promise<void> {
  const options = readOptions();
  await mkdir(options.profileDir, { recursive: true, mode: 0o700 });

  const context = await chromium.launchPersistentContext(options.profileDir, {
    headless: options.headless,
    viewport: options.headless ? { width: 1280, height: 900 } : null,
  });

  try {
    const result = await runProbe(context, options);
    console.log(JSON.stringify(result, null, 2));
    process.exitCode = exitCodes[result.status];
  } finally {
    await context.close();
  }
}

async function runProbe(
  context: BrowserContext,
  options: CliOptions,
): Promise<BailianProbeResult> {
  const page = context.pages()[0] ?? (await context.newPage());
  await page.goto(BAILIAN_EXPERIENCE_URL, {
    waitUntil: "domcontentloaded",
    timeout: options.timeoutMs,
  });

  let result = await probeBailianPage(page, {
    timeoutMs: options.timeoutMs,
  });

  if (!options.waitForReady || result.status !== "login_required") {
    return result;
  }

  if (options.headless) {
    throw new Error("--wait-for-ready 不能与 --headless 同时使用。");
  }

  console.error("请在打开的浏览器中手工登录；探针只读取页面状态。");
  const deadline = Date.now() + options.maxWaitMs;

  while (Date.now() < deadline) {
    await delay(POLL_INTERVAL_MS);
    result = await probeBailianPage(page, {
      timeoutMs: options.timeoutMs,
    });

    if (result.status !== "login_required") {
      return result;
    }
  }

  return {
    ...result,
    reason: `等待手工登录超过 ${options.maxWaitMs}ms。`,
  };
}

function readOptions(): CliOptions {
  const { positionals, values } = parseArgs({
    allowPositionals: true,
    options: {
      profile: { type: "string" },
      headless: { type: "boolean", default: false },
      "wait-for-ready": { type: "boolean", default: false },
      "timeout-ms": {
        type: "string",
        default: String(DEFAULT_TIMEOUT_MS),
      },
      "max-wait-ms": {
        type: "string",
        default: String(DEFAULT_MAX_WAIT_MS),
      },
    },
  });

  if (positionals.length !== 1 || positionals[0] !== "bailian") {
    throw new Error(
      "用法: node dist/cli.js bailian [--headless] [--wait-for-ready] [--profile PATH]",
    );
  }

  const timeoutMs = positiveInteger(values["timeout-ms"], "--timeout-ms");
  const maxWaitMs = positiveInteger(values["max-wait-ms"], "--max-wait-ms");
  const defaultProfile = join(homedir(), ".freeapi", "profiles", "bailian");

  return {
    profileDir: resolve(values.profile ?? defaultProfile),
    headless: values.headless,
    waitForReady: values["wait-for-ready"],
    timeoutMs,
    maxWaitMs,
  };
}

function positiveInteger(value: string, option: string): number {
  const parsed = Number(value);

  if (!Number.isSafeInteger(parsed) || parsed <= 0) {
    throw new Error(`${option} 必须是正整数。`);
  }

  return parsed;
}

function delay(milliseconds: number): Promise<void> {
  return new Promise((resolveDelay) => {
    setTimeout(resolveDelay, milliseconds);
  });
}

main().catch((error: unknown) => {
  const message = error instanceof Error ? error.message : String(error);
  console.error(message);
  process.exitCode = 1;
});
