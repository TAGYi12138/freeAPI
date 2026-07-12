# freeAPI

freeAPI 是一个本地、单用户的 AI 网页自动化网关实验项目。

## 当前状态

Python 实现（`freeapi/` 包）已覆盖首版 MVP 的核心闭环：

- 本地网关：只监听 `127.0.0.1`，所有业务端点要求本地访问令牌。
- 浏览器控制器：可见专用 Chromium，独立持久化 profile。
- 百炼适配器：页面识别、就绪检测、输入发送、新回复识别、增量提取、完成判定。
- 任务状态机、串行队列、幂等键、取消和超时。
- SQLite 最小状态存储（不保存提示词、回复、Cookie 或令牌）。
- SSE 事件流：`job.status` / `response.started` / `response.delta` /
  `response.completed` / `human_action.required` / `job.failed`。

原有 Node.js/TypeScript 代码（`src/`）保留为阶段 0 的页面导航 PoC。

## 环境要求

- Python 3.10+
- Playwright Chromium

## 安装

```bash
python -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
playwright install chromium
```

## 使用

无需手工登录：网关自动打开模型体验页面，等待输入框加载后即可对话；
对话过程中出现的登录弹窗会被自动关闭。

1. 启动本地网关：

```bash
freeapi serve                       # 默认同时挂全部适配器，按模型名自动路由
freeapi serve --no-headless         # 显示浏览器窗口（首次登录或排查问题时用）
freeapi serve --adapter glm         # 只挂单个适配器
freeapi serve --adapter deepseek,glm  # 逗号分隔挂多个
```

> 默认 `--adapter all`：一个网关同时服务 deepseek / glm / bailian，
> `/v1/chat/completions` 按请求的 `model` 自动路由到对应适配器
> （如 `deepseek-v4-flash` → DeepSeek，`glm-5.2` → GLM，其余 id 兜底走
> Bailian），`/v1/models` 返回全部可用模型。各适配器的浏览器按需启动，
> 用不到的提供方不会打开浏览器。默认无头运行，首次使用请先对需要登录的
> 提供方运行 `freeapi open --adapter <名字>` 完成登录。

每个适配器使用独立的浏览器配置目录（`~/.freeapi/profiles/<adapter>`）。

2. 发送消息并流式接收回复：

```bash
freeapi send "你好"
freeapi send "你好" --think   # 同时打印思考过程
```

3. 多轮对话（REPL，流式输出思考 + 回复，上下文由页面会话自动保持）：

```bash
freeapi chat            # /exit 或 Ctrl+C 退出
freeapi chat --no-think # 隐藏思考过程
```

查看本地访问令牌：`freeapi token`（令牌保存在 `~/.freeapi/token`）。
如需手动打开页面查看：`freeapi open`。

### 网页对话界面

`serve` 启动后，用浏览器打开网关根地址即可使用内置的轻量对话界面：

```
http://127.0.0.1:8765/
```

界面支持选择模型、开关「深度思考」与流式输出，会把当前对话历史完整发送到
一个临时会话（回答后自动清理）。页面由网关自身返回并内联本地令牌，仅接受
同源请求，其它站点无法读取令牌或调用接口。

### OpenAI 兼容接口

提供 `/v1/chat/completions` 与 `/v1/models`，可直接用 OpenAI SDK/客户端调用
（`base_url` 指向本网关，`api_key` 填 `freeapi token` 的值）。协议是无状态的，
**每个请求会在一个全新标签里开启全新对话**，整段 `messages` 会被拼成一段提示；
支持 `stream=true`（流式 `chat.completion.chunk`），思考过程通过
`delta.reasoning_content` / `message.reasoning_content` 返回。

```bash
curl http://127.0.0.1:8765/v1/chat/completions \
  -H "Authorization: Bearer $(freeapi token)" \
  -H "Content-Type: application/json" \
  -d '{"model":"bailian","messages":[{"role":"user","content":"你好"}]}'
```

支持 `response_format`（结构化输出）：`{"type":"json_object"}` 或
`{"type":"json_schema","json_schema":{"schema":{...}}}`。实现方式是提示注入 +
回复抽取校验（剥离代码围栏/多余文字）+ 失败自动重试一次，没有官方 API 的
约束解码，极端情况下仍可能返回非 JSON 原文；流式模式只注入指令、不做校验重试。

支持工具调用（function calling）：请求带 `tools`（`tool_choice:"none"` 可禁用），
模型决定调用时返回标准 `message.tool_calls` + `finish_reason:"tool_calls"`；
客户端执行工具后按 OpenAI 惯例把 `role:"tool"` 消息发回即可继续。同样是
提示注入 + 回复解析实现，无并行调用保证。流式模式下思考照常流式返回，
但答案通道会先缓冲、回复结束时才判定是工具调用还是普通回答再一次性下发。

支持模型选择：`model` 字段映射到体验中心 URL 的 `modelId`。`"bailian"`
是默认模型（`qwen3.7-max`）的别名；也可以直接填任意页面支持的 modelId
（如 `"qwen3.7-Plus"`）。`GET /v1/models` 返回已知模型列表，但不在列表中的
modelId 同样可用。

支持采样/功能参数并原生生效（注入到页面推理请求的 `modelParam`）：
标准字段 `temperature`（0–2）、`top_p`、`stop`、`max_tokens`；
百炼专属开关 `enable_thinking`（深度思考）、`thinking_budget`（思考预算，
1–32768）、`enable_search`（联网搜索）——OpenAI SDK 里通过 `extra_body` 传入：

```python
client.chat.completions.create(
    model="qwen3.7-max",
    messages=[{"role": "user", "content": "你好"}],
    temperature=0.2,
    extra_body={"enable_thinking": False, "enable_search": True},
)
```

未提供的参数保持页面默认值。`system` 消息通过提示拼接生效。

支持视觉输入（需选择支持视觉的模型，如 `qwen3.7-Plus`）：按 OpenAI 惯例
在最后一条用户消息的 `content` 里带 `image_url` 内容块，支持 http(s) URL
和 `data:` base64 两种形式（单图 ≤15MB，每次最多 10 张）。图片会被下载/解码
后通过页面附件上传，随消息一起发送：

```python
client.chat.completions.create(
    model="qwen3.7-Plus",
    messages=[{"role": "user", "content": [
        {"type": "text", "text": "这张图里有什么？"},
        {"type": "image_url", "image_url": {"url": "https://example.com/cat.png"}},
    ]}],
)
```

### DeepSeek 适配器

DeepSeek 是默认适配器（`freeapi serve` 即可），把同一套 OpenAI 兼容接口
对接到 DeepSeek 网页版（chat.deepseek.com）：

- DeepSeek 网页版必须登录：首次使用先运行 `freeapi open`
  （需先停掉占用同一 profile 的 `serve`），在弹出的浏览器里登录一次，
  登录态会保存在 `~/.freeapi/profiles/deepseek`。也可以直接启动 `serve`
  （非无头）后发一个请求：请求会以 `login_required` 失败，但登录页标签
  会保留在浏览器里，在里面登录后重试即可。
- 模型：`deepseek-v4-flash`（默认，快速模式，默认关闭智能搜索）、
  `deepseek-v4-pro`（专家模式）；新对话会先自动点选对应模式。旧模型名
  `deepseek-chat`（= flash）和 `deepseek-reasoner`（= flash + 深度思考，
  思考过程在 `reasoning_content` 返回）仍可用。
- 参数：`enable_thinking` / `enable_search`（extra_body）直接注入请求体的
  `thinking_enabled` / `search_enabled`；采样类参数（temperature 等）网页版
  不支持，会被忽略。
- OpenAI 兼容接口每个请求新开一个对话；请求完成后会自动删除该临时对话
  （先调用页面的删除接口，失败则回退到侧边栏悬停 → “…” → 删除的界面操作），
  避免侧边栏被临时会话塞满。
- 结构化输出、工具调用、流式与百炼适配器行为一致。

### GLM 适配器

`freeapi serve --adapter glm` 把同一套 OpenAI 兼容接口对接到智谱清言网页版
（chatglm.cn）：

- 需要登录（默认微信扫码）：首次使用先运行 `freeapi open --adapter glm`
  在弹出的浏览器里登录一次，登录态保存在 `~/.freeapi/profiles/glm`。
- 模型：`glm-5.2`（默认，快速模式）；`glm` / `chatglm` 是它的别名。
- 参数（extra_body）：`enable_thinking` 开启深度思考（对应页面
  「深度思考·深度」，思考过程在 `reasoning_content` 返回）、`enable_search`
  开关联网搜索，直接注入请求体 `meta_data` 的 `chat_mode` / `is_networking`；
  采样类参数（temperature 等）网页版不支持，会被忽略。
- 请求结束后尽力删除临时会话（从 SSE 流取 conversation_id，页面内调用
  `conversation/bulk_delete`），避免侧边栏被塞满。

### HTTP 接口

| 方法 | 路径 | 用途 |
| --- | --- | --- |
| `GET` | `/health` | 进程健康状态 |
| `GET` | `/v1/browser/status` | 浏览器和页面就绪状态 |
| `POST` | `/v1/sessions` | 创建逻辑会话 |
| `GET` | `/v1/sessions/{id}` | 查询会话状态 |
| `POST` | `/v1/sessions/{id}/messages` | 提交消息（支持 `idempotency_key`） |
| `GET` | `/v1/jobs/{id}` | 查询任务状态和最终文本 |
| `GET` | `/v1/jobs/{id}/events` | 订阅 SSE 事件 |
| `POST` | `/v1/jobs/{id}/cancel` | 取消排队或生成中任务 |
| `GET` | `/v1/models` | OpenAI 兼容：模型列表 |
| `POST` | `/v1/chat/completions` | OpenAI 兼容：对话补全（支持 `stream`） |

除 `/health` 外均要求 `Authorization: Bearer <token>`。

默认 profile 位于 `~/.freeapi/profiles/bailian`。不得将该目录提交、上传或共享。

## 开发检查

```bash
pytest
python -m compileall freeapi
```

旧的 TypeScript PoC 检查：`npm run typecheck && npm run build`。

## 安全与合规边界

- 只在用户本机运行，默认不提供远程服务。
- 当前只导航到页面，不执行页面交互。
- 登录和验证后续也必须由用户手工完成。
- 应遵守目标网站服务协议、页面规则和对应模型条款。
- 如果目标只是稳定调用模型，应优先使用阿里云百炼官方 API。

设计和调研：

- [项目开发计划](DEVELOPMENT_PLAN.md)
- [阿里云百炼阶段 0 调研](docs/bailian-phase0-research.md)
