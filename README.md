# freeAPI

freeAPI 是一个本地、单用户的 AI 网页自动化网关实验项目。

## 当前状态

当前代码只完成第一步：

- 启动一个可见的专用 Playwright Chromium。
- 使用独立持久化 profile 打开阿里云百炼模型体验页面。
- 页面打开后停住，供用户直接查看和决定下一步。

当前代码不会判断登录状态、查找输入框、输入或发送消息，也不会读取回复。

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

## 打开百炼页面

```bash
npm run open:bailian
```

页面打开后进程会保持运行。关闭浏览器窗口或在终端按 `Ctrl+C` 退出。

指定独立 profile：

```bash
npm run open:bailian -- --profile ~/.freeapi/profiles/bailian
```

默认 profile 位于 `~/.freeapi/profiles/bailian`。不得将该目录提交、上传或共享。

## 开发检查

```bash
npm run typecheck
npm run build
```

## 安全与合规边界

- 只在用户本机运行，默认不提供远程服务。
- 当前只导航到页面，不执行页面交互。
- 登录和验证后续也必须由用户手工完成。
- 应遵守目标网站服务协议、页面规则和对应模型条款。
- 如果目标只是稳定调用模型，应优先使用阿里云百炼官方 API。

设计和调研：

- [项目开发计划](DEVELOPMENT_PLAN.md)
- [阿里云百炼阶段 0 调研](docs/bailian-phase0-research.md)
