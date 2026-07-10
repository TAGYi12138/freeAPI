import assert from "node:assert/strict";
import test from "node:test";

import {
  classifyBailianSignals,
  type BailianSignals,
} from "./classify.js";

const validUrl =
  "https://bailian.console.aliyun.com/cn-beijing?tab=model#/efm/model_experience_center/text";

test("reports ready for exactly one visible chat textarea", () => {
  const result = classifyBailianSignals(
    signals({ chatTextareaCount: 1, loginControlVisible: true }),
  );

  assert.equal(result.status, "ready");
});

test("reports login_required when the login control is visible", () => {
  const result = classifyBailianSignals(
    signals({ loginControlVisible: true }),
  );

  assert.equal(result.status, "login_required");
});

test("requires human action before considering an input ready", () => {
  const result = classifyBailianSignals(
    signals({
      chatTextareaCount: 1,
      challengeMessages: ["请完成验证"],
    }),
  );

  assert.equal(result.status, "human_action_required");
});

test("fails safely when multiple candidate inputs are visible", () => {
  const result = classifyBailianSignals(signals({ chatTextareaCount: 2 }));

  assert.equal(result.status, "site_changed");
});

test("rejects pages outside the Bailian text experience center", () => {
  const result = classifyBailianSignals(
    signals({ currentUrl: "https://example.com/" }),
  );

  assert.equal(result.status, "site_changed");
});

test("fails safely when the page state is unknown", () => {
  const result = classifyBailianSignals(signals());

  assert.equal(result.status, "site_changed");
});

function signals(overrides: Partial<BailianSignals> = {}): BailianSignals {
  return {
    currentUrl: validUrl,
    pageTitle: "大模型服务平台百炼控制台",
    chatTextareaCount: 0,
    loginControlVisible: false,
    challengeMessages: [],
    ...overrides,
  };
}
