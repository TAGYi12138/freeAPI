import type { Locator, Page } from "playwright";

import {
  classifyBailianSignals,
  type BailianProbeResult,
} from "./classify.js";

export const BAILIAN_EXPERIENCE_URL =
  "https://bailian.console.aliyun.com/cn-beijing?tab=model#/efm/model_experience_center/text";

const CHAT_TEXTAREA_SELECTOR =
  'textarea[placeholder*="在这里输入内容"], #root textarea';

const HUMAN_ACTION_PATTERNS = [
  "请完成验证",
  "安全验证",
  "访问受限",
  "检测到异常访问",
  "当前账号无权限",
  "暂无权限",
  "权限不足",
  "额度不足",
] as const;

export interface ProbeOptions {
  timeoutMs: number;
}

export async function probeBailianPage(
  page: Page,
  options: ProbeOptions,
): Promise<BailianProbeResult> {
  await page.locator("body").waitFor({
    state: "visible",
    timeout: options.timeoutMs,
  });

  const chatTextarea = page.locator(CHAT_TEXTAREA_SELECTOR);
  const loginControl = page.getByText("登录", { exact: true });
  const challengeLocators = HUMAN_ACTION_PATTERNS.map((pattern) => ({
    pattern,
    locator: page.getByText(pattern, { exact: false }),
  }));

  await waitForKnownState(
    [
      chatTextarea,
      loginControl,
      ...challengeLocators.map(({ locator }) => locator),
    ],
    options.timeoutMs,
  );

  const chatTextareaCount = await countVisible(
    chatTextarea,
  );
  const loginControlVisible = await hasVisible(loginControl);
  const challengeMessages: string[] = [];

  for (const { pattern, locator } of challengeLocators) {
    if (await hasVisible(locator)) {
      challengeMessages.push(pattern);
    }
  }

  return classifyBailianSignals({
    currentUrl: page.url(),
    pageTitle: await page.title(),
    chatTextareaCount,
    loginControlVisible,
    challengeMessages: [...challengeMessages],
  });
}

async function countVisible(locator: Locator): Promise<number> {
  const count = await locator.count();
  let visibleCount = 0;

  for (let index = 0; index < count; index += 1) {
    if (await locator.nth(index).isVisible()) {
      visibleCount += 1;
    }
  }

  return visibleCount;
}

async function hasVisible(locator: Locator): Promise<boolean> {
  return (await countVisible(locator)) > 0;
}

async function waitForKnownState(
  locators: Locator[],
  timeoutMs: number,
): Promise<void> {
  try {
    await Promise.any(
      locators.map(async (locator) => {
        await locator.first().waitFor({
          state: "visible",
          timeout: timeoutMs,
        });
      }),
    );
  } catch {
    return;
  }
}
