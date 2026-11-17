# MCP 工作区与模型请求：权限、实现和验收

更新：2026-11-13，E29。范围为单机多进程、个人连接、公共 BOT 的个人运行上下文。本说明只审查本批改动，不代替整仓安全审计或生产验收。

## 一、审查全景评估与证伪结论表

| 风险维度 | 审查假设 / 潜在风险点 | 检验方法与实测结论 | 严重级别 | 处置与状态 |
|---|---|---|---|---|
| 沙箱与凭据 | Roots 使远端读取宿主文件；Sampling 泄露模型对象或凭据 | 【证伪为假警报】Roots 仅返回个人填写且逐次确认的 URI；没有打开文件、遍历目录或新增挂载；模型实例仅留宿主，TCP 提供商探针验证参数仅含确认后的消息和固定模型 | 本批未确认 P0/P1 | 不引入宿主目录浏览、文件代理或模型工具调用 |
| 鉴权和门禁 | 共享配置继承个人授权；表单同意可当作模型授权 | 【证伪为假警报】共享模板不能启用资源权限；个人克隆默认关闭；issuer/tenant/subject、asset、run、版本、凭据及当前工具/BOT 绑定沿用现有围栏；输入、模型结果分别确认 | 本批未确认 P0/P1 | 资源确认复用加密等待通道，但不复用表单内容或工具审批决议 |
| 并发和状态 | 取消后请求仍占额度；legacy 拒绝被报告为断流 | 【确凿证实】TCP 负路径曾把模型结果拒绝变成连接错误；已用 ErrorData 回应，宿主按资源失败标记返回可解释错误。原表单异常保持原语义 | P2 | 已修；取消、撤权、配置变化、流关闭和配额回归覆盖 |
| 外部输入与资源炸弹 | 外部服务要求无限调用、巨量消息、上下文或工具 | 【证伪为假警报】只接受预算内纯文本；超大输入/输出、多请求批次、无正常终止的流及未授权字段拒绝；滚动预算跨两个真实进程验证 | 本批未确认未受限入口 | 固定 30 秒、输入 12 KiB、输出 8 KiB；具体限制见第三节 |
| 渲染安全 | 外部提示或生成文本执行 HTML | 【证伪为假警报】实际 TSX 将内容作为 React 文本渲染，恶意标签没有成为 DOM 节点；不用 Markdown、HTML、自动链接或自动打开页面 | 本批未确认 XSS | 审批内容只读，浏览器和组件测试分别记录 |
| 持久化和幂等 | 失败刷新预算；答复以明文留库；重试重复收费 | 【证伪为假警报】短期问题/答复加密且消费后擦除；滚动尝试预算完成后仍保留至 60 秒；无模型请求自动重试 | 本批未确认 P1 | SQLite 共享名额，网络 I/O 不占写事务；物理满盘擦除仍属尽力补偿 |
| 供应链和版本 | 新增未声明运行依赖，最低 Python 不兼容 | 【部分证实】本批只使用已有 mcp、OpenAI extra、httpx2、AnyIO；实现已改用生产声明的 httpx2，避免依赖开发组 httpx。解释器结果见实施记录 | 生产遗漏风险已消除 | 不新增依赖、不改锁；未把复用锁定环境说成重新完成干净安装 |
| 防御有效性 | UI 看似保存，其实丢弃新权限字段 | 【确凿证实】真实浏览器保存后查 SQLite，发现统一保存遗漏资源字段；已将默认值、具名字段和保存参数统一，并补 TSX 回归 | P2 | 已修；最终实际浏览器重新验证后计入通过 |

## 二、核心确诊问题深度剖析（P0 / P1）

本批没有证据充足的 P0/P1 确诊项。以上结论限于这些新增调用链，不是对所有历史模块、外部提供商、容器或生产部署的无漏洞保证。

实现位置：`core/extensions/config.py`（个人配置）、`service.py`（共享模板约束）、`interaction.py`（协议与逐次确认）、`sampling.py`（宿主模型与预算）、`inputs.py`（加密等待）、`mcp_runtime.py`（协议回调和当前权限复核）、`agent_tools.py`（当前 BOT 模型选择）。界面为 `ExtensionManagerDialog.tsx` 与 `McpInputCard.tsx`。

## 三、P2 / P3 弹性与工程边界

### 产品含义

公共 BOT 仍只共享配置。本人启用连接上的兼容选项后，运行时也不能直接调用模型或共享目录。模型生成前展示完整请求，生成后再展示答复；只有再次确认才返回给外部服务。拒绝输出不退还已经发生的模型请求预算，也不能撤销提供商已完成的计费。

Roots 是工作区提示，不是操作系统文件权限。这里接受**外部服务已经存在的工作区**的 `file:///` URI；TC Studio 不检查这些远端目录是否存在、不读取其内容、不挂载同名宿主目录，也不提供任意文件读取 RPC。当前 stdio 容器仍无宿主挂载。需要实际目录/文件访问的服务应通过显式资源 URI、工具参数或管理员的独立数据集成提供，不把字符串根路径当安全沙箱。

### 配置与共享模板

“我的扩展 → 个人连接 → 外部服务资源权限”，随“保存连接”统一保存：

```json
{
  "roots_enabled": true,
  "roots": [{"name": "Remote project", "uri": "file:///projects/example"}],
  "sampling_enabled": true,
  "sampling_max_tokens": 1024
}
```

四项均为个人权限字段。共享模板不能设置启用项或目录；个人克隆默认关闭，可以自行编辑这些字段，模板其余定义仍由管理员管理。保存更新连接版本，会使旧调用失效；不会从工具审批、模型文字、导入包或远端请求自动开启权限。

最多 8 个唯一的规范 file URI；拒绝主机部分、查询、fragment、控制字符、反斜线、点路径跳转、双重编码和不规范百分号编码。URI 本身是用户选择公开的信息，不包含密钥。空列表需要本人确认后返回空根目录列表。

### 模型选择与数据边界

Agent 使用当前 BOT 的有效模型配置；手动 HTTP 工具/资源调用使用全局模型。只有宿主代码创建 `ConfiguredSampler`，模型名称由该配置决定，忽略外部 `modelPreferences`；不把服务推荐的模型、地址、认证头或任意 metadata 传给提供商。

仅发送确认页上的外部 system/user/assistant 文本、Token 上限、可选温度与停止序列。拒绝 image/audio、工具和工具选择、任务扩展、metadata、非 `none` 的 `includeContext`；不附加 TC 的系统提示词、历史对话、知识库、其他 MCP 数据、云客户端或模型凭据。不给 `sampling.tools` 能力。

输入确认和输出确认分别使用 `sampling` / `sampling-result` 模式。确认答复只包含 action，不能用 content 换掉原消息或模型结果。待处理问题继续使用 SecretVault 按完整身份和任务加密，最终消费/取消后擦除。模型内容可能由远端随后返回并进入正常对话；短期审批擦除不等于清除已授权的对话历史。

### 固定预算与失败处理

| 限制 | 当前值 / 行为 |
|---|---|
| 整次交互 | 沿用 180 秒、4 轮、8 个确认/问题；每题最多 90 秒 |
| 采样次数 | 每次工具、资源或提示调用最多 2 次，输入/输出两次确认均计入问题数 |
| 生成预算 | 每次配置 1–2048 tokens，默认 1024；外部请求超过该值直接拒绝 |
| 输入 | 最多 16 条消息；构建后的请求最多 12 KiB；可选停止序列最多 4 条、每条 128 字符 |
| 输出 | 最多 8 KiB 纯文本；只接受一个正常结束的候选，断流不把半截结果当成功 |
| 执行时间与并发 | 30 秒；SQLite 全局 4 个、本人 1 个活动采样名额；45 秒固定名额有效期 |
| 滚动尝试预算 | 60 秒内全局最多 64 次、完整用户身份最多 8 次；完成/失败/取消均不提前退款 |
| 网络 | 既有模型 URL 守卫；不读取代理环境、不跟随重定向，OpenAI 客户端 max_retries=0 |
| 配置变化与取消 | 输入等待、模型执行和输出等待期间复核；取消异步 HTTP 流、关闭客户端、清理活动名额，不自动再调用 |

预算事务取得 SQLite 写锁后取时间；事务内没有网络等待。`extension_leases` 的 `sampling-window` 行仅记录身份、随机标识和期限，没有提示词、模型密钥或结果。完成后保留至滚动窗口到期是计费尝试预算，不是泄漏的活动锁；下次请求会有界清理已过期行。`mcp-sampling` 活动名额则正常释放。

原 owner 崩溃后，其他 HTTP worker 可以处理尚存的答复接口，但不能迁移 SDK、重新发起模型请求或重放整个 MCP 调用。提供商是否在客户端断开后停止计算/计费，要以该提供商实际行为为准。

### 协议兼容与修复

现代 `2026-07-28` 通过 `InputRequiredResult.input_requests`，逐轮显式验证后返回 `ListRootsResult` / `CreateMessageResult`；未启用、混入未授权请求或超过预算的批次，在显示任何表单前拒绝。历史 HTTP/SSE 使用同一授权逻辑的 SDK 回调，只有存在有效调用上下文时才声明能力；目录发现和监听不会取得资源能力。

legacy 负决议用 `ErrorData(INVALID_REQUEST)` 返回；宿主只按**资源请求失败标记**解释随后的协议错误，不将表单的 Schema 漂移、配额或网络错误改写成用户拒绝。首次负决议后，该次调用不能继续创建新问题。现代负决议不发送带答复的续传。

管理界面曾漏传新字段，已把 `resourceDefaults / resourceFields` 和具名字段一起纳入统一保存，避免“提示保存成功但权限未持久化”。对应自动化和真实浏览器结果见实施记录。

### 上游依据

已核对锁定版本 **mcp 2.3.0** 的安装源码及官方版本化文档：

- [Sampling and Roots](https://github.com/modelcontextprotocol/python-sdk/blob/v2.3.0/docs/handlers/sampling-and-roots.md)：2026-07-28 已弃用但仍可兼容；推荐改为直接模型 API 与明确目录参数/资源 URI。
- [Multi-round-trip](https://github.com/modelcontextprotocol/python-sdk/blob/v2.3.0/docs/handlers/multi-round-trip.md)：现代问题通过 `InputRequiredResult`，相同类型经回调处理。
- [Client callbacks](https://github.com/modelcontextprotocol/python-sdk/blob/v2.3.0/docs/client/callbacks.md)：注册回调即声明能力；工具采样另有子能力。
- [Migration](https://github.com/modelcontextprotocol/python-sdk/blob/v2.3.0/docs/migration.md)：旧反向 RPC 与现代返回问题是两个兼容路径；非 none 上下文已弃用。

不因此把 Roots 当新文件系统方案，也不把 Sampling 当完整 Agent/模型网关。

## 四、证伪为假警报的分析

1. **“返回 file URI 就能读取宿主”**：Roots 只组装和序列化 `types.Root`；运行链没有文件打开、目录扫描或 mounts。文件访问哨兵与 TCP 对端都只观察到配置值。
2. **“共享 BOT 会串用户模型或答复”**：MCP 连接本身是个人资产，等待记录含完整身份和 run/asset；同 subject 的其他 issuer、其他 tenant、其他用户和不同 run 均被拒绝。BOT 共享不改变这些键。
3. **“批准工具等于批准借模型”**：工具审批不产生 sampling 记录的 accept；输入与输出均需要独立且一次性消费的 action，客户端不能改写内容。拒绝输出时远端未收到模型结果。
4. **“重启或切换连接可立即刷新次数”**：60 秒尝试窗口以完整身份存 SQLite；两个真实 spawn 进程和新建 store 合计只能消耗 8 次。
5. **“模型输出中的标签会执行”**：内容作为 `<pre>` 的 React 文本，未进入 HTML/Markdown 解析或动态 URL；组件拒绝创建标签节点，浏览器验收单列。

## 五、针对性自动化测试矩阵

| 用例 / 位置 | 断言目标 |
|---|---|
| `test_roots_shares_only_confirmed_configured_uris_without_filesystem_access` | 根 URI 原样返回，宿主文件访问哨兵未触发 |
| `test_sampling_requires_separate_input_and_output_consent_and_erases_payloads` | 两阶段允许/拒绝；拒绝输入不调用模型，拒绝输出不续传，密文消费后擦除 |
| `test_resource_consent_full_identity_and_run_cannot_be_bypassed` | issuer/tenant/subject/run 隔离，content 不能替换权限范围 |
| `test_inflight_sampling_is_cancelled_and_never_publishes_output` | 取消、撤权和模型配置变化均停止本地流，活动名额释放、尝试预算保留 |
| `test_sampling_rejects_context_tools_metadata_invalid_bounds` | 上下文、工具、metadata、NaN、空 stop、超大 system prompt 拒绝 |
| `test_roots_canonical_uri_validation` | URL 主机、协议、跳转、编码、query/fragment 等绕过输入拒绝 |
| `test_public_template_never_enables_personal_resource_permissions` | 共享资产拒绝授权、克隆默认关闭、个人权限修改不改模板 |
| `test_sampling_rolling_budget_survives_two_real_workers_and_new_store` | 两个真实进程共用 8 次滚动上限，身份不串用 |
| `test_three_samples_in_mixed_batch_reject_before_any_consent` | 过量 mixed 批次不先诱导用户回答其他问题 |
| `test_legacy_denied_resource_request_cannot_ask_again_in_same_invocation` | 旧协议拒绝后新问题得到 INVALID_REQUEST，无新增等待记录 |
| `test_tcp_roots_sampling_only_return_reviewed_content` | 官方 SDK resolver × 现代 HTTP/历史 HTTP/SSE × 允许/拒绝输出；远端效果只发生一次 |
| `test_model_tcp_bounded_stream_no_retries_redirects_or_private_error_echo` | 真实 TCP 的正常流、超限、半截流、503、307；一次请求，无重定向泄密、无错误正文回显 |
| `test_model_tcp_cancel_closes_stream_without_background_generation_client` | 客户端取消后 TCP 流关闭，合成服务生成器退出 |
| `web/scripts/test-mcp-input.mjs` | 独立资源按钮、文本渲染、无隐式同意及失败可重试 |
| `web/scripts/test-mcp-auth.mjs` | 模板克隆上的个人字段可编辑，统一保存携带新字段且重新读取仍存在 |

最终通过数、解释器、浏览器、反向验证及未验项只以 [实施记录 E29](EXTENSION_IMPLEMENTATION.md#e29-工作区与模型请求验收2026-11-13) 为准。Docker 新镜像、Linux/OIDC、真实模型/MCP 服务商和多机部署不由本地合成测试替代。
