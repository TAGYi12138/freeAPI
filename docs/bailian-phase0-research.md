# 阿里云百炼阶段 0 调研记录

## 1. 结论

阿里云百炼可以作为阶段 0 的候选目标站点，但 PoC 应限定为“用户本机、用户
已授权账号、低频人工可见操作”的技术验证，不能按“无需登录的免费网页 API”
设计。

当前结论：

- **技术线索有价值**：用户录制 JSON 暴露了可复用的输入框定位线索和发送动作。
- **免登录未证实**：全新浏览器 profile 能打开百炼控制台页面壳，但页面显示
  `登录`，未出现录制中的对话输入框文案。
- **合规条件尚未确认**：百炼协议和特别说明要求遵守页面规则、账号权限、免费
  体验额度限制和对应模型服务规则。正式适配前应由账号持有人确认当前用途被允许。
- **官方 API 优先**：如果目标只是“API 式调用模型”，百炼官方 API Key/SDK 是
  更合适路径。网页自动化只适合验证交互适配器和本地网关架构。

## 2. 用户录制素材摘要

用户提供的 DevTools Recorder 风格 JSON 包含：

- 48 个步骤。
- 2 次 `navigate`。
- 5 次 `click`。
- 18 次 `change`。
- 20 次 `keyUp`。
- 2 次 `keyDown`。

录制中出现的候选定位：

```text
aria/在这里输入内容，探索模型的无限可能
#root textarea
xpath///*[@id="InnerLayoutContentArea"]/.../textarea
pierce/#root textarea
```

录制中观察到的动作：

- 进入 `bailian.console.aliyun.com` 的模型体验中心。
- 点击文本输入框。
- 输入中文 `你好`。
- 使用 `Enter` 发送。
- 打开模型下拉菜单并选择 `Qwen3.7-Plus`。

该录制没有包含：

- AI 回复节点。
- 回复增量流式变化。
- 生成结束信号。
- 失败、限流、验证码或需要登录的状态。
- 发送按钮和停止生成按钮的稳定定位。

因此它适合做 PoC 的“输入发送起点”，但不足以实现稳定的响应返回。

## 3. 全新浏览器 profile 验证

验证日期：2026-07-10。

验证方式：

```text
使用全新 Chromium user-data-dir
打开百炼模型体验中心 URL
导出 DOM 并提取页面文本
```

观察结果：

- 页面可加载到百炼控制台壳。
- DOM 文本包含 `大模型服务平台百炼控制台`、`模型体验`、`API Key`、`登录`。
- DOM 文本没有出现录制中输入框的 `在这里输入内容，探索模型的无限可能`。
- 导航栏出现 `登录`，说明本机全新 profile 没有已登录会话。

解释：

用户录制中的“无需登录”不能直接认定为站点匿名可用。更可能的情况是：

1. 用户浏览器已有阿里云登录态。
2. 当前账号已开通百炼或拥有相应业务空间权限。
3. 页面壳匿名可见，但模型体验操作需要登录或授权。

PoC 不能依赖匿名访问，应按“用户手工登录后自动化”的模式设计。

## 4. 条款与产品规则要点

调研来源：

- [阿里云百炼服务协议](https://terms.alicdn.com/legal-agreement/terms/common_platform_service/20230728213935489/20230728213935489.html)。
- [阿里云百炼服务特别说明](https://help.aliyun.com/zh/model-studio/bailian-service-notes)。
- [如何快速体验调用通义大模型](https://help.aliyun.com/zh/document_detail/2856179.html)。

关键要点：

- 协议要求访问产品时按页面引导完成账号、密码、手机验证和协议签署。
- 使用服务前应阅读并遵守官网页面展示的产品说明、技术规范和操作文档。
- 体验服务资源有限，可能存在免费体验额度限制，应遵守页面展示的体验说明或规则。
- 用户输入与输出属于用户内容，平台可能收集，输入不应包含不必要的个人信息。
- 使用第三方模型或服务时，还需遵守第三方模型服务规则。
- 控制台模型体验和 API 调用是不同权限路径；API 调用应使用业务空间 API Key。
- 部分订阅或套餐额度明确禁止用于自动化脚本、自定义后端或非交互式批量调用。

项目侧约束：

- 不规避登录、权限、额度、验证码或异常访问提示。
- 不把控制台网页体验包装成公开、多用户、批量调用服务。
- 不自动创建、读取、导出或复用 API Key。
- 不在仓库或日志中保存账号、Cookie、Token、完整提示词和完整回复。
- 如果百炼官方 API 能满足需求，应优先推荐官方 API。

## 5. 阶段 0 PoC 边界

阶段 0 可以继续，但只验证以下内容：

1. 专用可见 Chromium profile 的启动和用户手工登录流程。
2. 已登录后页面就绪检测。
3. 输入框定位与纯文本写入。
4. 单次 Enter 或发送按钮提交。
5. 新回复节点识别。
6. 回复增量提取。
7. 完成判定。
8. 遇到登录、权限、额度、验证码或异常提示时停止并请求人工接管。

阶段 0 不验证：

- 匿名免登录调用。
- 高频、批量或并发请求。
- 绕过控制台权限。
- 云端托管或远程代调用。
- OpenAI API 完全兼容。
- 自动登录、验证码处理或账号池。

## 6. 建议的第一版适配器探针

探针只做只读检测，避免误操作：

```text
detectBailianPage()
  - host == bailian.console.aliyun.com
  - path contains /cn-beijing
  - hash contains /efm/model_experience_center/text

inspectAuthState()
  - if visible text contains 登录 and no chat textarea: login_required
  - if textarea placeholder contains 在这里输入内容: ready
  - if page shows permission/quota/challenge text: human_action_required
  - otherwise: site_changed

inspectInputTarget()
  - prefer aria placeholder selector
  - fallback to #root textarea only if unique and visible
  - reject if multiple visible textarea candidates exist
```

发送和读取回复应等下一份包含完整回复过程的录制或 Playwright trace 后再实现。

## 7. 继续前需要确认

开始写真实 PoC 前，需要确认：

1. 账号持有人确认百炼网页模型体验允许该用途。
2. 是否接受每次由用户手工登录或手工处理验证。
3. 是否只做本地单用户低频验证。
4. 是否同意如果官方 API 可用，项目优先实现官方 API 路径或在文档中推荐它。
5. 是否能再提供一次“发送后等待完整回复出现”的录制或 trace。
