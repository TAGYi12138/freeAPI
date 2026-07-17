# Devin 私有网页接口适配器：可行性分析与修改指南

分析日期：2026-07-16

分析素材：`scripts/webchat_capture.jsonl`

## 1. 结论

结论是：**技术上有条件可行。当前抓包已经足够实现“每次新建远端 session”的
单轮文本 happy-path PoC，但仍不足以实现可靠的多轮、真流式和可取消适配器；不建议把
非官方网页接口路径作为公开或生产方案。**

现有抓包已经证明以下最小闭环存在：

1. 已登录网页会为 API 请求附加一个不透明的 Bearer 会话凭据。
2. `POST /api/sessions` 可以创建 Devin session，并返回 `devin_id`。
3. `GET /api/events/first-load/{devin_id}` 可以读取会话消息历史。
4. `GET /api/events/{devin_id}/stream?order=desc` 返回事件集合，响应类型为
   `application/x-ndjson`。
5. 助手可见回复出现在 `type == "devin_message"` 的事件中。
6. `status_update.enum` 至少观察到了 `working` 和 `blocked`；样本中的
   `blocked` 出现在 `devin_message` 之后，表现为 Devin 等待用户继续输入。
7. 创建请求体、运行时 planner/version 参数和归档请求体已经完整捕获。

因此现在可以开始写纯解析函数和实验性单轮 adapter：创建 session，轮询事件，在本轮
`devin_message` 之后看到 `blocked` 时返回完整回复，再归档该 session。当前仍没有捕获
同 session 追问的发送协议和主动 Stop；`/stream` 也只观察到单行事件快照，不能宣称为
实时 token 流。

还要明确两点：

- 这不是“免费推理”。抓包中存在 session 级用量接口和
  `acu_consumption_at_last_user_interaction` 事件，调用仍会消耗账号 ACU/额度。
- Cognition 现行平台条款限制逆向工程、竞争性服务以及向非授权用户提供服务。
  非官方适配器即使只使用自己的账号，也可能违反账号协议。正式使用前应取得书面许可；
  对外发布、多用户代理和账号池模式不应进入实现范围。

如果账号可以创建 Service User，优先接官方 v3 API。官方接口已经覆盖 session 创建、
消息、状态、归档和终止，并提供 RBAC 和审计能力：

- <https://docs.devin.ai/api-reference/overview>
- <https://docs.devin.ai/api-reference/authentication>
- <https://docs.devin.ai/api-reference/common-flows>
- <https://cognition.com/legal/platform-terms-of-service>

## 2. 抓包证据摘要

文件包含 403 行记录，对应 278 个逻辑请求；重复行来自抓包器对进行中请求的周期性
刷新，并不代表请求被重复发送。

与第一版适配器直接相关的请求如下，所有真实 ID 均用占位符表示：

| 阶段 | 请求 | 当前证据 |
| --- | --- | --- |
| 创建会话 | `POST /api/sessions` | 请求体完整；已观察到 200，返回相同 `devin_id`、`is_new_session`、`created_at` |
| 首屏历史 | `GET /api/events/first-load/{devin_id}` | 已观察到 200 JSON |
| 事件读取 | `GET /api/events/{devin_id}/stream?order=desc` | 已观察到 200，类型为 NDJSON |
| 会话详情 | `GET /api/sessions/{devin_id}` | 已观察到 200 |
| 排队状态 | `GET /api/queue-position/{devin_id}` | 已观察到 200 |
| 标记已读 | `POST /api/sessions/{devin_id}/update-unread` | 已观察到；适配器不需要调用 |
| 归档 | `POST /api/sessions/bulk-archive` | 请求体为 `archive: true` + `session_ids`；已观察到 200 |
| 用量 | `GET /api/billing/usage/session/{devin_id}` | 已观察到 200；只用于成本保护，不属于生成主链路 |

事件样本中出现的主要类型：

- `initial_user_message` / `user_message`：用户输入。
- `devin_message`：面向用户的 Devin 回复，字段 `message` 是候选答案文本。
- `status_update`：状态事件；已见 `working`、`blocked`、`finished`。
- `is_typing`：输入状态，不应单独作为完成信号。
- `iteration_checkpoint`：轮次检查点。
- `initializing` / `initialized`：session 初始化。
- `simple_activity_update`、`context_growth_update`：执行过程和上下文统计。
- `acu_consumption_at_last_user_interaction`：用量事件。

`order=desc` 的结果是倒序事件。消费时必须用 `event_id` 去重，并按
`created_at_ms` 升序处理，不能直接把数组顺序当作生成顺序。

## 3. 当前不能确定的内容

### 3.1 已确认的创建与归档请求体

修复 `Request.clone().text()` 捕获后，新建 session 的请求体结构已经确认：

```json
{
  "additional_args": {
    "planning_mode": "automatic",
    "planner_type": "fast",
    "devin_version_override": "devin_lite"
  },
  "devin_id": "devin-<32位小写十六进制>",
  "repos": [],
  "rich_content": [{"text": "<用户输入>"}],
  "snapshot_id": null,
  "tags": [],
  "user_message": "<与 rich_content[0].text 相同>",
  "username": "<当前登录用户名称>"
}
```

`devin_id` 由前端预生成，服务端响应返回同一个值。当前用户名称可以从
`GET /api/users/current-membership` 的 `user.name` 获取；该响应同时提供当前 org 信息。

归档请求体已经确认：

```json
{"archive": true, "session_ids": ["devin-<id>"]}
```

这些是“已观察到可工作”的完整形状，不等于每个字段都是服务端必需字段。第一版应照原
形状发送，不要在没有单独实验的情况下擅自删字段。

### 3.2 “stream” 是否真增量尚未证实

已抓到的 `/stream` 响应每次只有一个 JSON 行，内容是一组事件快照。没有抓到 Devin
正在生成时的多行 NDJSON，也没有证据表明 `devin_message.message` 会以累计文本方式
更新。第一版必须允许“最后一次性返回完整回复”，不能伪装成已经验证过的 token 流。

### 3.3 后续消息和取消仍缺失

样本没有覆盖：

- 在同一 session 中发送后续用户消息的真实请求。
- 生成中点击 Stop 后的请求。
- 超时、额度耗尽、排队、人工确认和执行失败时的完整事件组合。
- 模式或 Agent Version 切换时的创建参数。
- 附件上传和图片输入。

这些能力不能靠猜 endpoint 或字段名实现。

## 4. 抓包器的当前状态与下一步

`scripts/webchat_capture.py` 已经按以下优先级读取请求体：

1. `init.body` 是字符串：直接保存。
2. `input instanceof Request`：对 `input.clone()` 调用 `text()`。
3. `URLSearchParams`：保存 `toString()`。
4. `FormData` / `Blob`：只记录字段名、类型和大小，不记录附件二进制或敏感值。

当前实现的核心逻辑类似：

```javascript
const rec = newRec("fetch", method, url, reqHeaders, null);

if (init && typeof init.body === "string") {
  rec.reqBody = init.body.slice(0, CAP);
} else if (input instanceof Request && !["GET", "HEAD"].includes(method)) {
  input.clone().text().then((text) => {
    rec.reqBody = text.slice(0, CAP);
  }).catch(() => {});
}
```

读取使用 `clone()`，不会消费原请求 body。这次能抓到创建和归档 body，说明修复有效。

下一步不是继续改 fetch body，而是扩大传输覆盖。已有 session 的后续用户消息出现在
事件历史中，但同一时间窗口没有对应 fetch/XHR 请求，说明它可能经由 WebSocket、
Web Worker、Service Worker 或其他未被页面 hook 覆盖的通道发送。本次抓包器升级已经
增加：

- `BrowserContext.on("request")`：捕获页面、worker 和 service worker 的请求元数据与
  `request.post_data`，作为页面 hook 的交叉验证。
- `Page.on("websocket")`：记录连接 URL、`framesent` 和 `framereceived`；正文按默认
  脱敏规则处理。
- 新页面创建时自动安装 WebSocket 监听，避免只监听最初 tab。
- `sendBeacon` 和 `EventSource` 事件捕获。
- 不记录 OAuth code、state、Bearer、Cookie 或完整消息正文。

写盘前脱敏也已实现：

- 删除 `authorization`、`cookie`、`set-cookie`。
- 对 `x-cog-org-id`、`devin_id`、`user_id`、`event_id` 做稳定占位符映射。
- 对 email、GitHub 用户名、提示词、回复正文默认替换为长度和哈希摘要。
- 原始抓包只保留在已忽略的本地文件中，不提交、不上传。
- 默认拒绝向已存在的输出文件追加；只有显式 `--append` 才允许混合多次运行。

现有 `.gitignore` 已覆盖 `scripts/*_capture.jsonl`，这一点是正确的。当前文件包含两个
不同的真实不透明 Bearer 会话凭据，证明凭据会轮换；还包含 GitHub OAuth exchange
请求体。这一版原始文件尤其不应再分享。分析完成后应退出 Devin/GitHub 授权会话或撤销
相关登录态，再删除原始文件，只保留脱敏 fixture。

## 5. 必须补录的最小样本

创建、单轮回复和归档已经补齐。剩余样本使用一个专用测试 session 录制：

1. **同 session 追问**：重点观察 WebSocket/worker 通道，发送第二条唯一消息并等待回复。
2. **主动停止**：发送一个会运行较久的安全任务，看到生成开始后点击 Stop。
3. **长回复**：保持页面打开，观察 `/stream` 是否重连、追加多行或反复返回全量快照。
4. **排队样本**：如果自然遇到排队，保留事件；不要人为制造高并发。

每一步发送后至少继续抓取 20～30 秒，确认 NDJSON 连接是否关闭、重连或继续追加。
使用唯一消息文本是为了把用户事件、助手事件和请求体准确关联起来。

补录后必须回答这些问题，才能从单轮 PoC 扩展为完整适配器：

- 后续消息使用哪个 endpoint 和 body？
- `/stream` 是长连接、长轮询还是普通快照请求？是否有 cursor？
- `devin_message` 是增量、累计快照还是只在完成时出现？
- 用户确认/权限问题如何区别于正常等待输入？
- Stop 的 endpoint、body、成功响应分别是什么？

## 6. 推荐实现架构

### 6.1 第一选择：官方 v3 适配器

如果能创建 Service User，新增一个官方 HTTP transport，使用：

```text
https://api.devin.ai/v3/organizations/{org_id}/sessions
```

凭据从环境变量或操作系统密钥存储读取，不写入浏览器 profile、SQLite 或日志。该方案
不需要逆向页面 Bearer，也不受网页前端字段变化影响。

当前 `ProviderAdapter` 强依赖 Playwright `Page`。不要为了官方 API 硬塞一个假 Page；
更干净的长期改法是抽出 `ConversationBackend`，让浏览器适配器和 HTTP 适配器共享
`build_options`、`send`、`observe`、`cancel`、`cleanup` 生命周期。

### 6.2 实验路径：浏览器内的私有 API 适配器

如果只做获准的本机研究 PoC，建议仍保留 Playwright 和持久 profile：

```text
freeAPI localhost
  -> DevinAdapter
  -> 专用 Chromium profile（用户手工登录）
  -> 页面内同源 fetch
  -> app.devin.ai 私有 API
```

不要把抓包里的 Bearer 写死到 Python 配置中，也不要用它在独立 `httpx` 客户端里长期
复用。推荐在页面加载后安装一个最小 fetch hook：

- 从网页自身发出的成功请求中捕获最新 `Authorization` 和 `x-cog-org-id`。
- 凭据只保存在当前页面 JavaScript 内存中。
- 适配器的内部请求通过 `page.evaluate()` 执行同源 fetch。
- Python 侧只接收状态码和已脱敏 JSON，不打印请求头。
- 401 时清空内存凭据并返回 `login_required`，不尝试绕过登录或刷新机制。
- 403 时返回权限错误或 `human_action_required`，不更换账号、不重放别人的 session ID。

PoC 初期还可以更保守：仍通过页面输入框触发创建/追问，只被动解析 fetch 响应。等补录
确认最小请求体和 token 生命周期后，再切换为直接页面内 fetch。

## 7. 在当前仓库中的修改清单

### 7.1 新增 `freeapi/adapters/devin.py`

实现 `DevinAdapter(ProviderAdapter)`：

```text
adapter_id    = "devin"
target_url    = "https://app.devin.ai/"
url_fragment  = "app.devin.ai"
known_models  = [
  "devin", "devin-lite", "devin-normal", "devin-ultra",
  "devin-swe-1.7", "devin-swe-1.7-lightning",
  "devin-gpt-5.6", "devin-fusion"
]
```

后续模型专项抓包和官方前端常量已确认这些映射：`devin` / `devin-normal` →
`devin-2-5`，Lite → `devin_lite`，Ultra → `devin-ultra`，SWE-1.7 →
`devin-swe-1-7`，SWE-1.7 Lightning → `devin-swe-1-7-lightning`，
GPT-5.6 Sol → `devin-gpt-5-6`，Fusion → `devin-auto`。

建议内部状态：

```text
_devin_id              当前远端 session ID
_current_user_event_id 当前轮用户事件 ID（若协议提供）
_started_at_ms          本轮提交时间下界
_seen_event_ids         已处理事件 ID 集合
_sent_answer            已下发的累计答案
_last_status            最近 status_update enum
```

当前每个 adapter 对应一个串行 `Worker`，所以单实例状态在第一版可接受。以后如果允许
同一 adapter 并发，必须把这些字段迁移为按 Playwright `Page` 或本地 job ID 隔离的状态。

各方法职责：

#### `build_options()`

- 仅接受上述已验证模型名和明确记录过的内部值别名。
- 暂时忽略 `temperature`、`top_p` 等 Devin 网页不支持或未验证的参数。
- 只有补录证明请求字段后才映射 `mode`、额度上限、仓库和 playbook。

#### `detect_page()`

- 校验 `page.url` 的 host 为 `app.devin.ai`。
- 不用宽泛的 `"devin" in url`，避免误认第三方页面。

#### `inspect_readiness()`

- 页面不属于 Devin：`site_changed`。
- 显示登录墙，或最新同源 API 返回 401：`login_required`。
- 出现验证码、SSO、权限确认、额度确认：`human_action_required`。
- 已观察到带授权的 200 API 请求，且页面主应用已加载：`ready`。
- 不自动填写账号密码、OTP、验证码或 SSO。

#### `send_message()`

- 安装网络 hook，并记录本轮开始时间和事件基线。
- 新 session：使用本次已确认的完整 `POST /api/sessions` body；“最小必需字段”尚未验证。
- 成功后保存响应中的 `devin_id`。
- 逻辑多轮 session：仅在补录确认追问 endpoint 后实现；否则明确返回
  `site_changed`/`unsupported`，不要误建新 session 冒充多轮。
- 只接受自己刚创建或从当前页面确认归属的 `devin_id`。

#### `observe_response()`

解析流程：

1. 读取 NDJSON 时逐行 `json.loads`，忽略空行，单行坏数据应保留诊断后继续处理。
2. 收集每行的 `result` 数组。
3. 以 `event_id` 去重，按 `created_at_ms` 升序处理。
4. 忽略早于本轮用户事件/提交时间的历史 `devin_message`。
5. 对新的 `devin_message.message`：
   - 若是累计快照且以前缀包含 `_sent_answer`，只发送后缀 delta。
   - 若补录证明它只在完成时出现，直接发送一次完整 answer delta。
   - 若新文本不是旧文本前缀，不覆盖旧文本；记录协议漂移并返回失败。
6. `working` 表示继续等待。
7. 只有“本轮已有 `devin_message` + 随后的已验证终态”才返回成功。
8. `blocked` 在当前样本里很像正常等待用户，但仍需结合
   `user_action_required` 和是否已有答案判断；不能把所有 `blocked` 无条件当成功。

如果没有可靠的实时增量，就让 OpenAI `stream=true` 只发一个最终 delta。不要用定时器
把最终文本切成假 token 流。

#### `cancel_generation()`

- 只调用补录得到的 Stop endpoint。
- 验证返回的 session ID 等于 `_devin_id`。
- 401/403 不重试；返回失败并让 Worker 完成取消状态映射。
- 在 Stop 协议未补录前返回 `False`，不要猜测 DELETE/terminate 请求。

#### `cleanup_conversation()`

- 只归档本适配器为当前 job 创建的临时 session。
- 使用本次已确认的 `{"archive": true, "session_ids": [...]}` body。
- 归档失败只记录不含凭据的诊断，不把主回复改成失败。
- 不删除用户原有 session，不扫描或批量处理 session 列表。

### 7.2 注册适配器

修改：

- `freeapi/adapters/__init__.py`：导入 `DevinAdapter` 并加入 `ADAPTERS`。
- `freeapi/config.py`：把 `devin` 放在 `bailian` 之前，例如
  `deepseek, glm, devin, bailian`。`bailian` 是任意模型兜底，必须最后路由。
- `freeapi/cli.py`：更新 `serve/open --adapter` 帮助文本。
- `README.md`：记录首次手工登录、只支持文本、可能消耗 ACU、非官方路径风险。

不需要修改 `/v1/chat/completions` 主流程；当前 Gateway 已经能按 `known_models` 路由到
新增 adapter。

### 7.3 先修本地暴露风险

当前 `freeapi/config.py` 的 `DEFAULT_HOST` 是 `0.0.0.0`，但 README 描述的是本机网关；
同时 `/` 会把本地访问 token 内联进 HTML。如果监听所有网卡，同一网络中的访问者可能
直接取得 token。

在接入 Devin 登录态之前应先：

1. 把默认 host 改为 `127.0.0.1`。
2. 仅在用户显式传 `--host 0.0.0.0` 时允许外部监听。
3. 外部监听模式不要在无鉴权 HTML 中内联 token；若确有需要，应另做认证和 TLS。
4. 不把 Devin Bearer 复用为 freeAPI 本地访问 token。

这是接入私有网页登录凭据前的阻断级安全项。

## 8. 错误映射建议

| 上游现象 | freeAPI 状态 |
| --- | --- |
| 401 / 登录墙 | `LOGIN_REQUIRED` |
| 403 / SSO / 权限或确认页面 | `HUMAN_ACTION_REQUIRED` 或明确的 `FAILED` |
| 429 | 有上限的指数退避；超过总超时后 `TIMEOUT` |
| session 排队 | 保持 `WAITING_FOR_RESPONSE`，可在诊断事件中报告 queue position |
| NDJSON 无法解析 | `SITE_CHANGED`，保存脱敏的行号和字段列表 |
| 已验证的错误终态 | `FAILED` |
| 总时间超过配置 | 先调用 Stop，再 `TIMEOUT` |
| 用户取消 | 调用 Stop；无 Stop 协议时本地停止等待并明确远端可能仍在计费 |

Devin 任务可能比普通聊天耗时更长。不要硬编码 300 秒；为 Devin 增加独立可配置总超时，
并保留 ACU/额度上限。超时必须和远端 Stop 绑定，否则本地断开后任务仍可能继续消耗。

## 9. 测试清单

新增 `tests/test_devin.py`，全部使用脱敏固定 fixture，不访问真实站点：

1. NDJSON 空行、多行和坏行解析。
2. `order=desc` 反转和 `event_id` 去重。
3. 过滤历史 `devin_message`，只返回当前轮回复。
4. 累计快照正确计算 delta。
5. 文本回退/重写触发协议漂移，而不是重复输出。
6. `working -> devin_message -> blocked` 的当前成功候选路径。
7. `blocked` 但无当前轮回复时不能成功。
8. 401、403、429、超时、取消映射。
9. cleanup 只允许当前 job 创建的 session ID。
10. 模型路由中 `devin` 在 `bailian` 兜底之前被选中。
11. 默认监听地址是 `127.0.0.1`。
12. 日志和异常文本不含 Authorization、org ID、email、提示词或回复正文。

集成测试只在用户显式设置环境变量时运行，例如：

```text
FREEAPI_RUN_DEVIN_LIVE_TESTS=1
```

默认 CI 必须跳过真实账号测试，也不能上传 Playwright profile、trace 或原始抓包。

## 10. 建议的实施顺序

1. 立即撤销本次原始抓包中暴露的网页登录/OAuth 登录态，并生成脱敏 fixture。
2. 用 fixture 完成 NDJSON/event 纯函数解析和测试。
3. 修复默认 `0.0.0.0` 暴露问题。
4. 实现只支持单次文本、一次性最终 delta 的实验 `DevinAdapter`。
5. 为抓包器增加 BrowserContext 请求与 WebSocket 帧监听。
6. 补录同 session 追问和 Stop 两条链路。
7. 完成远端取消后，才把 Devin adapter 默认暴露给 OpenAI 兼容入口。
8. 追问、附件、模式选择分别按新抓包逐项启用。
9. 若能获得官方 v3 Service User，停止扩展私有接口，迁移到官方 transport。

第一版验收标准应是：本人账号、本机回环地址、串行单任务、纯文本、可取消、可归档、
不落盘上游凭据、能准确区分成功/登录/权限/超时。达不到这些条件时不要把它标记为
“可用 adapter”。

## 11. 已实现的辅助登录边界

freeAPI 0.3 增加了可视浏览器辅助登录，但没有改变上述授权边界：

- 自动化只识别 Devin 的 GitHub 登录入口、GitHub 标准账号密码表单、TOTP 表单和
  OAuth 授权按钮。
- CAPTCHA、Passkey、安全密钥、GitHub Mobile、新设备/邮件验证及 SAML SSO 会转换为
  `waiting_human`，由用户在账号独立的可视 Chromium 中完成。
- 密码不会自动重复提交；登录页仍存在时进入人工处理，避免触发账号锁定。
- 一次性凭据只存在于登录任务内存。Windows 持久模式使用当前用户作用域的 DPAPI；
  SQLite 只保存密文、脱敏用户名与更新时间。
- 登录状态接口只返回阶段、非敏感诊断、时间和凭据是否已配置，不返回任何秘密值。

0.3.1 的外部 OTP 模式仅允许 `https://kloping.top/api/2fa0?secret=...`。实现必须固定
HTTPS、主机、443 端口和路径，禁止重定向，限制超时与响应大小，并只接受 JSON 中的
6 位 `code`。URL 全文按凭据处理：DPAPI 加密保存、API 不回显、日志遮盖 `secret`
查询参数。第三方能够利用主密钥生成未来验证码，因此它不等同于本地 TOTP，必须由
用户明确选择并承担相应信任风险。

### 登录流程发现脚本

当辅助登录与实际页面不一致时，使用 `scripts/devin_login_capture.py` 打开独立的可视
Chromium Profile，并由账号所有者手动完成一次 Devin → GitHub 登录。脚本只采集登录
状态机重建所需的 URL 路径、查询参数名、请求方法/状态码和可见控件元数据；代码明确
不访问输入值、表单序列化、请求/响应正文、请求头、Cookie 或 storage。URL 查询参数
值在写入 JSONL 前移除。输出仍需在分享前人工检查，原始文件不得提交到仓库。
