# freeAPI

> **免责声明：** 本项目是实验性、非官方工具，通过浏览器自动化驱动 DeepSeek、GLM、MiniMax、百炼和 Devin 等第三方 AI 网页，可能违反相关平台的服务条款。仅供个人学习和研究使用，使用风险由你自行承担。本项目不隶属于任何被集成的服务方。
>
> **Disclaimer:** This is an experimental, unofficial tool that uses browser automation to drive third-party AI websites, including DeepSeek, GLM, MiniMax, Bailian, and Devin. This may violate their terms of service. For personal learning and research only; use it at your own risk. This project is not affiliated with any integrated service provider.

[English](README.en.md) | 简体中文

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
freeapi serve --adapter deepseek,glm,devin  # 逗号分隔挂多个
freeapi serve --adapter devin --model devin-lite  # 默认使用 Devin Lite
```

> 默认 `--adapter all`：一个网关同时服务 deepseek / glm / devin / minimax /
> bailian，`/v1/chat/completions` 按请求的 `model` 自动路由到对应适配器
> （如 `deepseek-v4-flash` → DeepSeek，`glm-5.2` → GLM，`MiniMax-M3` →
> MiniMax，其余 id 兜底走 Bailian），`/v1/models` 返回全部可用模型。各适配器的浏览器按需启动，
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

### 本地管理控制台

`serve` 启动后，用浏览器打开网关根地址即可使用内置控制台：

```
http://127.0.0.1:8765/
```

控制台包含服务总览、统计分析、Playground、Devin 账号池、模型能力矩阵、请求
时间线、异常监测、实时日志、手动兼容性测试、API Key、模型路由和系统信息页面。
非 Devin 适配器现在可以在总览中点击对应的“打开浏览器登录”按钮；它会打开 serve
机器上的提供方页面，需使用 `--no-headless` 才能看到浏览器窗口。
Playground 支持指定模型/Devin 账号、流式输出、思考内容、图片和 JSON 结构化
输出，会把当前对话历史完整发送到一个临时会话（回答后自动清理）。账号池页面
可以刷新账户额度、打开对应的可视浏览器，并持久化调度策略和额度监控设置。

管理员令牌由 `freeapi token` 管理，仅用于本地控制台和管理接口。控制台可以创建
独立调用 API Key；数据库只保存 Key 的 SHA-256 摘要，明文仅在创建成功时显示一次。
调用 Key 可限制允许模型、并发数、每分钟请求数、每日请求数（UTC）和有效期，
支持编辑、轮换、立即停用或删除，并提供最近 30 天逐模型调用趋势。轮换成功后
旧 Key 立即失效，新明文仍然只显示一次。OpenAI SDK 的
`api_key` 参数可直接使用该调用 Key；管理员令牌仍向后兼容 `/v1/models` 和
`/v1/chat/completions`。

页面由网关自身返回并内联本地令牌，仅接受同源请求；请求任务页面只展示状态、
耗时和错误等非敏感元数据，不保存提示词、回复、Cookie 或 Token。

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
客户端执行工具后按 OpenAI 惯例把 `role:"tool"` 消息发回即可继续。内部为每次
请求生成随机工具边界，只接受边界内通过工具名白名单和 JSON Schema 校验的 JSON；
边界外文字不会被执行。强制调用格式错误时会纠正重试一次，仍失败则返回
`tool_protocol_error`。这是提示注入 + 严格回复解析实现，无并行调用保证。
流式模式下思考照常流式返回，
但答案通道会先缓冲、回复结束时才判定是工具调用还是普通回答再一次性下发。
`tool_choice:"required"` 或指定函数名时，会在提示中明确强制调用；由于底层网页
模型没有原生 function calling，模型极端情况下仍可能不遵循该约束。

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

### Devin 适配器（非官方）

`freeapi serve --adapter devin` 将同一套 OpenAI 兼容接口对接到已登录的
Devin 网页（app.devin.ai）：

- 首次使用先运行 `freeapi open --adapter devin`，在打开的浏览器中登录；
  登录态仅保存在 `~/.freeapi/profiles/devin`，不要提交、上传或共享该目录。
- 模型名支持 `devin`（默认，等同 Normal）、`devin-lite`、`devin-normal`、
  `devin-ultra`、`devin-swe-1.7`、`devin-swe-1.7-lightning`、
  `devin-gpt-5.6` 和 `devin-fusion`。网页返回的 `devin_thoughts` 会映射到
  OpenAI 扩展字段 `reasoning_content`。其中 Ultra 显著更昂贵，Fusion 会同时使用
  多个模型；预览模型的可用性由 Devin 账户和网页功能开关决定。
- 适配器复用网页自身登录态，直接调用同源会话接口并监听实时 WebSocket；不会把
  Authorization、Cookie 或 WebSocket token 写入 freeAPI 数据库。
- 每个 OpenAI 请求创建独立临时会话，回复完成后尽力归档；取消请求会发送
  `pause`。图片输入会先上传到 Devin 的附件接口；暂不支持仓库选择。
- 这是依赖私有网页协议的实验性适配器，页面协议变化后可能失效。请求仍会消耗
  你的 Devin 账户额度，并不等于免费或官方 API；请遵守账户方案和服务条款。

```bash
freeapi open --adapter devin
freeapi serve --adapter devin --no-headless

# 设置请求未填写 model 时使用的默认 Devin 模型
freeapi serve --adapter devin --model devin-lite --no-headless

curl http://127.0.0.1:8765/v1/chat/completions \
  -H "Authorization: Bearer $(freeapi token)" \
  -H "Content-Type: application/json" \
  -d '{"model":"devin","messages":[{"role":"user","content":"你好"}],"stream":true}'

# 查询 Devin 当前方案、按需余额、日/周配额和 ACU 上限
curl http://127.0.0.1:8765/v1/providers/devin/usage \
  -H "Authorization: Bearer $(freeapi token)"

# 图片输入使用标准 OpenAI image_url 内容块，支持 data: 和 http(s) URL
curl http://127.0.0.1:8765/v1/chat/completions \
  -H "Authorization: Bearer $(freeapi token)" \
  -H "Content-Type: application/json" \
  -d '{"model":"devin-normal","messages":[{"role":"user","content":[{"type":"text","text":"描述图片"},{"type":"image_url","image_url":{"url":"data:image/png;base64,..."}}]}]}'
```

#### Devin 账号池

每个账号别名使用独立 Chromium profile；网页 Bearer、Cookie 和组织信息不会暴露给
API 调用方。可以逐个手工登录，再启动账号池：

```bash
freeapi open --adapter devin --account main
freeapi open --adapter devin --account backup

freeapi serve --adapter devin \
  --devin-accounts main,backup \
  --devin-pool-strategy highest-balance
```

请求可用 `X-FreeAPI-Account` 固定账号；未指定时使用启动参数选择的策略：
`manual`、`round-robin`、`highest-balance` 或 `smart`。逻辑会话以及一次 OpenAI 请求的内部
重试会始终绑定原账号，不会在生成过程中跨账号迁移。
`highest-balance` 会缓存额度，并在该账号完成一次生成或发生限额错误后使缓存失效；
下一次请求会重新比较余额。它不会对已经开始或失败的生成自动跨账号重发。

自动策略会跳过控制台中手动停用、仍在冷却期或低于余额阈值的账号。限速、登录失效、页面异常、
超时等失败会让对应账号进入退避冷却；连续失败最多放大到基础冷却时间的三倍。
手动指定账号可以绕过冷却，但不能使用已停用或低余额账号。调度策略、余额阈值、
额度检查周期以及账号健康状态保存在 SQLite，服务重启后自动恢复。额度检查最短间隔
为 60 秒，设置为 `0` 可关闭；每次成功读取都会写入不含凭据的余额历史样本。
控制台可以在线添加、停止或移除 Devin 账号。移除会停止对应 Worker 和浏览器，但
不会删除 Chromium Profile 或登录数据；使用启动参数明确声明的账号会在下次启动时
重新加入账号池。

控制台“Devin 账号池 → 辅助登录”默认处理 Devin 官方邮箱密码登录流程：

- 账号密码可只在一次后台任务的内存中使用；任务结束后不再保留。
- Windows 上可选择使用当前用户绑定的 DPAPI 密文保存 Devin 邮箱和密码。
- 登录状态机会在 `app.devin.ai/auth/login` 依次提交邮箱和密码；旧账号仍可回退到
  GitHub OAuth 登录流程。
- CAPTCHA、Passkey、新设备验证、邮件验证码和组织 SSO 不会被绕过；
  登录任务会进入“等待人工”状态，由账号所有者在可视浏览器中完成。
- 自动提交密码最多一次，失败后转人工处理，避免连续重试触发账号锁定。
- API 和控制台只显示脱敏邮箱、阶段和时间，不会返回密码。

保存的 DPAPI 密文包含在 SQLite 备份中，但只能由保存它的同一 Windows 用户解密。
将备份恢复到其他机器或其他 Windows 用户后，应删除旧密文并重新配置凭据。移除账号
会保留 Chromium Profile，但删除该账号单独保存的辅助登录凭据。

点击“添加账号”会直接打开辅助登录弹窗，不需要先创建空账号条目。提交弹窗时，服务端
一次完成账号 ID 生成、独立 Profile 建立和辅助登录启动；启动前验证失败会回滚条目。
账号 ID 固定为规范化后的 Devin 登录邮箱本地部分（`@` 之前）。首次添加直接使用该本地部分，同名账号由服务端自动生成
`本地部分-YYYYMMDD-HHMMSS`，极端情况下同一秒再次重名才追加序号。账号 ID 创建后
不会因为后续登录信息变化而自动改名，便于查找并保持 Profile 路径稳定。

“批量添加”支持每行 `邮箱----密码`。控制台会先在本地校验全部行，随后立即清空
输入框，并按顺序逐个创建账号和完成登录，避免同时启动大量浏览器。结果只显示行号、
脱敏邮箱、账号 ID 和登录状态，不回显密码；单个账号失败不会阻止后续账号继续处理。
批量任务也可以选择使用 Windows DPAPI 分别保存凭据。

额度查询、成功登录和 OpenAI 兼容接口的一次性对话完成后会关闭整个浏览器 Context，
不会只关闭标签页后留下 `about:blank`。同一账号仍有排队请求时会暂时复用浏览器，
最后一个请求结束后再关闭；需要人工登录/验证或用户主动点击“打开浏览器”时会保留窗口。
账号列表中每行的“刷新额度”只查询对应账号；完成后会同步更新该行的计划/余额、顶部
“已读取余额”的总金额与已读取账号数，以及最近额度历史。

如果 Devin 更新了登录页面，运行专用的可视登录发现脚本并手动登录一次：

```bash
python scripts/devin_login_capture.py
```

该脚本支持 macOS、Linux 和 Windows。

成功回到 Devin 后在终端按 Enter。结果写入已被 Git 忽略的
`scripts/devin_login_capture.jsonl`。该脚本只记录脱敏后的导航、document/XHR/fetch
方法与状态、可见控件元数据；不读取输入值、请求/响应正文、请求头、Cookie、浏览器
存储或查询参数值。分享前仍应人工搜索邮箱、用户名和密钥，确认没有页面文本意外包含
个人信息。已有同名输出时脚本会拒绝覆盖，请先改名或使用 `--out` 指定新文件。

`smart` 会先排除停用、冷却、无法读取额度或余额为零的账号，再综合剩余额度、
当前队列、连续失败次数、浏览器是否已启动和最近使用时间评分。评分只决定下一次
请求使用哪个账号，不会迁移或重复提交已经开始的请求。

```bash
curl http://127.0.0.1:8765/v1/chat/completions \
  -H "Authorization: Bearer $(freeapi token)" \
  -H "X-FreeAPI-Account: backup" \
  -H "Content-Type: application/json" \
  -d '{"model":"devin-lite","messages":[{"role":"user","content":"你好"}]}'

# 列出池成员；额度接口不指定账号时返回全部账号
curl http://127.0.0.1:8765/v1/providers/devin/accounts \
  -H "Authorization: Bearer $(freeapi token)"
curl http://127.0.0.1:8765/v1/providers/devin/usage \
  -H "Authorization: Bearer $(freeapi token)"
```

综合兼容性测试脚本位于 `scripts/compat_test.py`，覆盖逐模型非流式与 SSE 流式、
`json_object` / `json_schema` 结构化输出、两轮工具调用，以及 LangChain 的
`ChatOpenAI.invoke`、流式输出和 LCEL：

```bash
pip install -e ".[compat]"

# 默认只测试 Lite + Normal；结构化、工具、LangChain 使用 Lite
python scripts/compat_test.py --plan-only
python scripts/compat_test.py

# 只复测工具调用（2 个会话）
python scripts/compat_test.py --skip-basic --skip-structured --skip-langchain

# 只复测 LangChain（3 个会话）
python scripts/compat_test.py --skip-basic --skip-structured --skip-tools

# 指定模型并生成 JSON 报告
python scripts/compat_test.py \
  --models devin-lite devin-swe-1.7-lightning devin-gpt-5.6 \
  --report compat-report.json

# 全模型，包括高成本的 Ultra 和 Fusion
python scripts/compat_test.py --all-models --allow-expensive
```

每个测试都会创建真实 Devin 会话并消耗账户额度。脚本默认在测试间等待
10–11 秒；遇到容量排队、429 或超时只进行 1 次明确可见的退避重试，同时关闭
OpenAI SDK 和 LangChain 的隐式重试。可通过 `--delay`、`--retries` 和
`--retry-backoff` 调整，使用 `--retries 0` 可完全禁用重试。为避免误操作，Ultra/Fusion
没有 `--allow-expensive` 时会被脚本拒绝；结构化、工具和 LangChain 测试不会对
每个模型重复执行，可通过 `--feature-model` 指定承载这些功能测试的模型。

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

### MiniMax 适配器（非官方）

`freeapi serve --adapter minimax` 把同一套 OpenAI 兼容接口对接到 MiniMax
网页版（agent.minimaxi.com）：

- 需要登录：首次使用先运行 `freeapi open --adapter minimax` 在弹出的浏览器里
  登录一次，登录态保存在 `~/.freeapi/profiles/minimax`。
- 模型：`MiniMax-M3`（默认，上下文 400k，可切深度思考）、`MiniMax-M2.7`、
  `MiniMax-M2.7-highspeed`（后两者强制开启思考）；`minimax` / 空 id 是 M3 的
  别名。
- 参数（extra_body）：`enable_thinking` 仅对 `MiniMax-M3` 生效，开启后走
  `thinking` variant，思考过程在 `reasoning_content` 返回；M2.7 系列思考由
  服务端强制开启。采样类参数（temperature 等）网页版不支持，会被忽略。
- 适配器复用网页自身登录态：遵循网页当前选中的模型（默认 MiniMax-M3）并监听消息
  SSE 流；通过 API 的模型/深度思考切换尚未接入。停止生成调用同源 `session/{id}/abort`，
  请求结束后通过网页 UI 尽力删除当前临时会话，避免侧边栏被塞满；图片走网页自带的
  上传流程。
- 每次发送前会关闭网页中的“Agent 团队”模式，确保走普通单模型路径。
- 图片消息会等待附件就绪后点击网页的发送按钮提交。
- 这是依赖私有网页协议的实验性适配器，页面协议变化后可能失效。

### HTTP 接口

| 方法 | 路径 | 用途 |
| --- | --- | --- |
| `GET` | `/health` | 进程健康状态 |
| `GET` | `/health/ready` | SQLite 与 Worker 就绪检查（失败返回 503） |
| `GET` | `/v1/browser/status` | 浏览器和页面就绪状态 |
| `GET` | `/v1/dashboard/overview` | 控制台聚合状态和请求统计 |
| `GET` | `/v1/requests` | 最近请求的非敏感元数据 |
| `GET` | `/v1/requests/export` | 按筛选条件导出 CSV 或 JSON |
| `GET` | `/v1/requests/{job_id}` | 单个请求的状态、耗时和错误元数据 |
| `POST` | `/v1/requests/{job_id}/retry` | 重试仍保留在内存中的历史请求 |
| `GET` | `/v1/stats` | 按小时请求量、成功率和 p50/p95 延迟 |
| `GET` | `/v1/logs` | 查询内存运行日志 |
| `GET` | `/v1/logs/stream` | 订阅实时运行日志 SSE |
| `GET` | `/v1/logs/history` | 查询脱敏后持久化的 freeapi 日志 |
| `POST` | `/v1/sessions` | 创建逻辑会话 |
| `GET` | `/v1/sessions/{id}` | 查询会话状态 |
| `POST` | `/v1/sessions/{id}/messages` | 提交消息（支持 `idempotency_key`） |
| `GET` | `/v1/jobs/{id}` | 查询任务状态和最终文本 |
| `GET` | `/v1/jobs/{id}/events` | 订阅 SSE 事件 |
| `POST` | `/v1/jobs/{id}/cancel` | 取消排队或生成中任务 |
| `GET` | `/v1/models` | OpenAI 兼容：模型列表 |
| `GET` | `/v1/model-capabilities` | 模型提供方和网关兼容能力 |
| `POST` | `/v1/chat/completions` | OpenAI 兼容：对话补全（支持 `stream`） |
| `GET` | `/v1/providers/devin/usage` | Devin 当前方案、余额、配额与 ACU 上限 |
| `GET` | `/v1/providers/devin/usage/history` | 查询账号余额历史样本 |
| `GET` | `/v1/providers/devin/accounts` | Devin 账号池成员与运行状态 |
| `POST` | `/v1/providers/devin/accounts` | 在线添加独立 Profile 的 Devin 账号 |
| `POST` | `/v1/providers/devin/accounts/onboard` | 一次创建账号、Profile 并启动辅助登录 |
| `DELETE` | `/v1/providers/devin/accounts/{account}` | 移除账号但保留 Profile 数据 |
| `POST` | `/v1/providers/devin/accounts/{account}/stop` | 安全停止空闲账号浏览器 |
| `GET/PUT` | `/v1/providers/devin/pool/config` | 持久化账号池策略、余额阈值和检查周期 |
| `POST` | `/v1/providers/devin/accounts/{account}/open` | 打开账号的可视浏览器 |
| `PATCH` | `/v1/providers/devin/accounts/{account}` | 启停账号或解除冷却 |
| `GET/POST` | `/v1/providers/devin/accounts/{account}/login` | 查询或启动辅助登录任务 |
| `POST` | `/v1/providers/devin/accounts/{account}/login/cancel` | 取消辅助登录任务并保留浏览器 |
| `DELETE` | `/v1/providers/devin/accounts/{account}/credentials` | 删除 DPAPI 加密保存的登录凭据 |
| `GET/POST` | `/v1/admin/api-keys` | 查看或创建调用 API Key |
| `GET` | `/v1/admin/api-key-usage` | API Key 按天、模型统计 |
| `PATCH/DELETE` | `/v1/admin/api-keys/{id}` | 启停或删除调用 API Key |
| `POST` | `/v1/admin/api-keys/{id}/rotate` | 轮换调用 Key 并使旧值失效 |
| `GET` | `/v1/alerts` | 查询额度、登录、限速和监控告警 |
| `POST` | `/v1/alerts/{id}/acknowledge` | 确认活动告警 |
| `GET/PUT` | `/v1/admin/model-routing` | 配置默认模型、别名和解析回退 |
| `GET` | `/v1/admin/system` | 查询版本、运行时间和本地存储信息 |
| `GET` | `/v1/admin/backup` | 在线生成一致的 SQLite 数据库备份 |
| `POST` | `/v1/admin/restore` | 验证并恢复 SQLite 备份，完成后需重启 |
| `GET/PUT` | `/v1/admin/log-config` | 设置脱敏日志持久化和保留天数 |

除 `/health` 外均要求 `Authorization: Bearer <token>`。管理接口只接受管理员令牌；
`/v1/models`、`/v1/model-capabilities` 和 `/v1/chat/completions` 同时接受启用中的调用
API Key。模型回退仅用于路由解析失败，不会对已经提交给网页上游的失败生成自动重发。
持久化日志仅接收 `freeapi.*` logger，并在写入前遮盖 Bearer、Cookie、Token、Secret、
调用 API Key、URL 查询凭据和图片 data URL；默认保留 7 天，可关闭或设置 1–90 天。

默认 profile 位于 `~/.freeapi/profiles/bailian`。不得将该目录提交、上传或共享。

## 开发检查

```bash
pytest
python -m compileall freeapi
python scripts/e2e_console.py
```

旧的 TypeScript PoC 检查：`npm run typecheck && npm run build`。

### Windows 安装与升级

```powershell
# 首次安装 Conda 环境、Python 依赖和 Chromium
powershell -ExecutionPolicy Bypass -File scripts\install_windows.ps1

# 启动；首次登录或排障时追加 -VisibleBrowser
powershell -ExecutionPolicy Bypass -File scripts\start_windows.ps1 -VisibleBrowser

# 升级依赖、执行迁移前检查和完整 pytest
powershell -ExecutionPolicy Bypass -File scripts\upgrade_windows.ps1
```

升级及回滚注意事项见 `docs/upgrade-guide.md`，版本变化见 `CHANGELOG.md`。SQLite
迁移在服务启动时自动执行，当前迁移版本可在系统信息页面查看。

## 安全与合规边界

- 只在用户本机运行，默认不提供远程服务。
- 辅助登录只为用户本人拥有或获授权的账号填写标准表单；不会绕过 CAPTCHA、
  Passkey、设备验证、邮件确认或组织 SSO，这些步骤必须由用户完成。
- 不要向不受信任的 freeAPI 实例提交账号密码；远程部署控制台前必须先实现 TLS、
  独立管理员认证和访问审计。
- 使用第三方 OTP 服务意味着该服务持有或能接触 TOTP 主密钥，并可持续生成验证码；
  仅在你信任服务提供方时启用。链接或聊天记录泄露后应立即重新配置上游 2FA。
- 应遵守目标网站服务协议、页面规则和对应模型条款。
- 如果目标只是稳定调用模型，应优先使用阿里云百炼官方 API。

## 许可证

本项目基于 MIT License，详见 [LICENSE](LICENSE) 文件。Copyright (c) 2026 TAGYi12138。

设计和调研：

- [项目开发计划](DEVELOPMENT_PLAN.md)
- [阿里云百炼阶段 0 调研](docs/bailian-phase0-research.md)
