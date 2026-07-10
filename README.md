# freeAPI

freeAPI 是一个本地、单用户的 AI 网页自动化网关实验项目。当前阶段只提供阿里云
百炼页面的**只读状态探针**：打开专用浏览器 profile，判断页面是否需要登录、
是否需要人工处理，以及是否存在唯一可见的聊天输入框。

探针不会输入或发送消息，不会处理验证码，也不会读取或导出 API Key、Cookie
或登录凭据。

## 当前状态

已实现的状态：

| 状态 | 含义 | 退出码 |
| --- | --- | --- |
| `ready` | 找到唯一可见聊天输入框 | `0` |
| `login_required` | 需要用户手工登录 | `2` |
| `human_action_required` | 出现验证码、权限或额度提示 | `3` |
| `site_changed` | 页面未知或定位不安全 | `4` |

设计和调研：

- [项目开发计划](DEVELOPMENT_PLAN.md)
- [阿里云百炼阶段 0 调研](docs/bailian-phase0-research.md)

## 环境要求

- Node.js 24
- npm
- Playwright Chromium

## 安装

```bash
nvm install
nvm use
npm install
npm run prepare:browsers
```

## 运行只读探针

使用全新或已有的专用 profile 做一次检查：

```bash
npm run probe:bailian -- --headless
```

打开可见浏览器，等待用户手工登录后重新检查：

```bash
npm run probe:bailian -- --wait-for-ready
```

指定独立 profile 和最长等待时间：

```bash
npm run probe:bailian -- \
  --profile ~/.freeapi/profiles/bailian \
  --wait-for-ready \
  --max-wait-ms 300000
```

默认 profile 位于 `~/.freeapi/profiles/bailian`。不得将该目录提交、上传或共享。

## 开发检查

```bash
npm run typecheck
npm test
npm run build
```

## 安全与合规边界

- 只在用户本机运行，默认不提供远程服务。
- 登录和验证必须由用户手工完成。
- 不绕过权限、验证码、额度、限流或异常访问提示。
- 当前探针只读取页面状态，不发送消息。
- 应遵守目标网站服务协议、页面规则和对应模型条款。
- 如果目标只是稳定调用模型，应优先使用阿里云百炼官方 API。
