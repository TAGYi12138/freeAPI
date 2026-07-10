export type BailianProbeStatus =
  | "ready"
  | "login_required"
  | "human_action_required"
  | "site_changed";

export interface BailianSignals {
  currentUrl: string;
  pageTitle: string;
  chatTextareaCount: number;
  loginControlVisible: boolean;
  challengeMessages: string[];
}

export interface BailianProbeResult extends BailianSignals {
  status: BailianProbeStatus;
  reason: string;
}

const BAILIAN_HOST = "bailian.console.aliyun.com";
const EXPERIENCE_HASH = "/efm/model_experience_center/text";

export function classifyBailianSignals(
  signals: BailianSignals,
): BailianProbeResult {
  const pageUrl = parseUrl(signals.currentUrl);

  if (
    pageUrl === undefined ||
    pageUrl.hostname !== BAILIAN_HOST ||
    !pageUrl.hash.includes(EXPERIENCE_HASH)
  ) {
    return result(signals, "site_changed", "当前页面不是百炼文本模型体验中心。");
  }

  if (signals.challengeMessages.length > 0) {
    return result(
      signals,
      "human_action_required",
      `页面需要人工处理：${signals.challengeMessages.join("、")}`,
    );
  }

  if (signals.chatTextareaCount === 1) {
    return result(signals, "ready", "已找到唯一可见的聊天输入框。");
  }

  if (signals.chatTextareaCount > 1) {
    return result(
      signals,
      "site_changed",
      "发现多个可见输入框，无法安全确定聊天输入目标。",
    );
  }

  if (signals.loginControlVisible) {
    return result(signals, "login_required", "需要用户手工登录阿里云账号。");
  }

  return result(
    signals,
    "site_changed",
    "未找到聊天输入框，也未识别到明确的登录或人工处理状态。",
  );
}

function parseUrl(value: string): URL | undefined {
  try {
    return new URL(value);
  } catch {
    return undefined;
  }
}

function result(
  signals: BailianSignals,
  status: BailianProbeStatus,
  reason: string,
): BailianProbeResult {
  return {
    ...signals,
    status,
    reason,
  };
}
