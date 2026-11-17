# MCP 可用性复核：从添加连接到智能体可以使用

日期：2026-11-14（Asia/Shanghai）。状态：**窄范围调研完成；主线程已在 E40 实施普通接入流程并完成专项及隔离页面验收**。当前用法见 [MCP 使用指南](MCP_SETUP_GUIDE.md)，实施、运行实测与未验范围见 [本期收尾](EXTENSION_CLOSEOUT.md#e40-技能目录识别与-mcp-接入收尾功能基线)。下文保留调研时点的源码快照和建议，不作为实施后的页面说明。

基线：[WeKnora 源码附录](WEKNORA_SOURCE_NOTES.md)、[WeKnora API 复核](WEKNORA_API_RECHECK.md)。本次只核对外部 MCP 的用户配置流程和 TC Studio 对应入口，不重做协议、SDK、安全或部署选型。

**结论：应把“连接已保存”和“当前智能体可以使用”明确区分，并直接告诉用户下一步。** WeKnora 的常规路径是保存连接、按需授权、取得工具目录、检查工具设置和用途说明，再在 Agent 中选用。其外部客户端只支持远程 SSE / Streamable HTTP，既不提供 stdio 接入，也不要求用户先启动变化监听或配置运行模板。另一个关键差异是：WeKnora 无工具策略记录时默认启用且 `require_approval=false`；TC 新工具默认拒绝调用，必须显式保存权限。TC 应借鉴步骤引导，保留自己的授权边界。[W-guide][W-api][W-policies]

**本次独立调研没有复现用户那条连接的失败。** 下文的 TC 阻断条件有调研时点的源码依据；主线程后续确认的开发实例缺凭据／网络拒绝和 UI 修复结果单独记录于 E40，不回写为本次研究已运行的证据。

## 1. 当前上游与证据定位

- 2026-11-14 15:24 在线查询 [GitHub main API][W-main]，HTTP 200，返回提交 **`cbdcebabf48c5ee2d6868b370326aa8341703f62`**，提交时间 `2026-11-09T15:19:49Z`，与两份基线相同。下文源码链接全部固定到该 SHA；没有用浮动 main 链接代替功能证据，也没有重新认定 release 的功能归属。
- [官方 MCP 功能页][W-live-guide]和[官方 Agent / MCP API 页][W-live-api]本次均在线取得 HTTP 200。功能页的两步配置、stdio 不支持、用途说明和工具审批段落与固定 Markdown 对照一致；网页没有源码行号，具体引用用仓库 Markdown 和实际实现定位。不声称整个官网逐字对应这个提交。
- 本次定向下载 18 个上游源码／文档文件，逐个对照该提交完整 Git tree 的 Git blob SHA 校验；没有安装依赖、启动上游或运行上游测试。下文“确认”指文档／静态实现证据。

## 2. WeKnora 的实际用户流程

| 用户动作 | 当前实现与准确含义 | 证据 |
| --- | --- | --- |
| 进入「工具箱 → MCP服务」添加连接 | 空间管理员填写服务名称、远程 URL、SSE / HTTP Streamable 和认证。服务配置属于空间；本人 OAuth 授权另存。普通成员能够授权自己，不等于能够创建服务或改工具策略。 | 功能文档 L5–10、25–32；实际路由 L159–196。[W-guide][W-routes] |
| 保存连接并进入下一步 | 抽屉只有「连接配置」「工具与用途说明」两步，按钮为「保存并下一步」。`handleNext → saveConnection` 调用创建／更新接口，取得服务 ID 后进入第二步；首次保存后父组件保持抽屉打开，绑定刚保存的服务。这里首先完成的是配置保存。 | 抽屉 L1–41、1010–1032；管理页 L204–220；中文文案 L3669–3684。[W-steps][W-save][W-stay][W-labels] |
| 按需完成本人授权 | OAuth 的「去授权」会先保存当前表单，再发起该服务的个人授权。第三方授权与一次工具调用的人工确认分别处理。无需 OAuth 的服务不应展示必做授权步骤。 | 抽屉 L735–743；功能文档 L27–32；路由 L190–196。[W-oauth][W-guide][W-routes] |
| 进入工具页，自动或手动取得工具 | `McpMetadataPanel` 挂载时先读持久目录；**没有快照时自动连接并同步**。有快照时先展示它；旧快照标记过期，需要手动刷新。`synced` 仅在快照存在且未过期时为真。同步会建连、初始化、列出工具并保存目录，完成后断开这次临时连接。 | 面板 L113–170；刷新服务 L190–223、260–271；目录落库 L135–164。[W-metadata-ui][W-refresh][W-persist] |
| 检查工具启停和人工确认设置 | 工具行有「启用工具」「调用需审批」，开关修改即时发接口保存。**缺记录默认 `enabled=true / require_approval=false`**，因此不能把上游描述成“所有新工具都需逐个批准后才出现”。运行时仍会检查工具是否启用；实际调用还受运行权限等其他约束。 | 工具列表 L84–91、138、167–178；API L299–309；运行目录 L317–338、368–381。[W-tools][W-policies][W-runtime-policy] |
| 填写用途说明，完成配置 | 第二步要求工具目录已同步且用途说明非空；可手填，或在同步后让 AI 生成、检查再保存。**AI 生成不是必需步骤，用途说明也不是运行模板。** API 创建时该字段可省略，不能把管理界面的完成条件说成 MCP 协议要求。 | 抽屉 L352–376、1035–1074；API L164–166。[W-usage][W-save][W-api] |
| 在目标 Agent 中选用服务并保存 | Agent 编辑器提供全部／指定／不使用，指定模式再选服务 ID。运行时按这个范围取服务，只注册仍启用的服务；`all` 在本轮冻结为实际集合。添加系统连接不会替代目标 Agent 的选用设置。 | Agent 编辑器 L1243–1277；注册实现 L426–499。[W-agent-ui][W-agent-register] |

### 测试连接与同步目录不能混写

官方文档确实写了“保存后可测试连接”，`POST /mcp-services/:id/test` 和前端 API 包装函数也都存在。后端测试创建临时客户端，连接、初始化并尝试读取工具／资源后返回结果；该函数没有持久化工具目录。`POST /metadata/refresh` 才明确执行同步和目录保存。[W-guide][W-test-api][W-test][W-refresh][W-persist]

但是，本次查看的管理页、配置抽屉和目录面板中，**没有找到单独调用 `testMCPService` 的按钮／处理器**；第二步的实际操作是自动拉取或「刷新 Tools」。源码旧注释和文档中的“可测试”不能证明新版向导必须先手点测试、再手点同步。对 TC 更有用的借鉴是：保存后自然进入连接检查和工具选择，而不是机械增加两次相似操作。[W-stay][W-steps][W-usage][W-metadata-ui][W-test-api]

同样，向导的同步要求不等于所有运行分支都绝对禁止首次发现：底层 `loadMCPDirectory` 在有有效快照时复用，在快照过期时报错；没有快照时存在按身份／执行上下文限制的上游加载与持久化分支。这里仅描述正常配置路径，不将 UI 条件扩大为协议规则。[W-directory-load]

## 3. 监听、运行模板与传输支持的明确答案

**外部服务正常接入不需要用户启动监听。** 所查两步抽屉、目录同步和 Agent 注册链路没有“开始监听／观察”前置步骤。目录刷新自己建立临时连接，Agent 后续按需发现和调用；SSE 传输内部保持事件连接，并不意味着用户还要另点一个监听开关。这个结论限于上述用户路径，不是对整个仓库“不存在通知处理”的断言。[W-steps][W-metadata-ui][W-refresh][W-agent-register][W-transports]

**远程接入不要求运行模板。** 用户填写的是已经提供网络地址的 MCP 服务；WeKnora 的这条客户端路径不负责启动用户提交的本地命令。TC 的 stdio 容器启动模板属于 TC 自己增加的部署能力，不能解释成沿用 WeKnora 的普通接入要求。[W-transport-ui][W-create-guard][W-update-guard]

| 外部客户端接入方式 | 固定提交中的准确支持情况 |
| --- | --- |
| SSE | UI 可选 `SSE`，持久值 `sse`；客户端构造 SSE transport，要求服务 URL。[W-transport-ui][W-transports] |
| Streamable HTTP | UI 可选 `HTTP Streamable`，持久值 **`http-streamable`**；客户端构造 Streamable HTTP transport，要求服务 URL。JSON 导入会把 `http`、`streamable-http` 等别名转换为这个值；不代表任意普通 HTTP API 都能作为 MCP 接入。[W-transport-ui][W-import][W-transports] |
| stdio / command / args | **外部客户端不支持。** UI 无 stdio 选项，JSON 导入遇到 `command` 会拒绝；服务创建、更新和客户端构造也明确拒绝 stdio。类型中残留的 `stdio_config`、卡片的 stdio 标签分支不构成可用证据。[W-transport-ui][W-import][W-create-guard][W-update-guard][W-transports][W-api] |

上述判断针对 `/mcp-services` 外部工具接入。官方文档将向外发布的 MCP endpoint 及已弃用的 `mcp-server/` Python 服务另列；其 stdio 示例不能证明 WeKnora 管理界面可运行本地 MCP。本次没有重新研究或运行那个 Python Server。[W-guide]

## 4. 与 TC Studio 当前代码的具体比较

TC 观察基于 **2026-11-14 15:28:38** 的脏工作树，HEAD 为 `a9e8580005901e05ebf51813c0062242b3e28d84`；以下包含未提交文件，HEAD 本身不能重建这一快照。主线程可能继续改 UI，行号应以这一时点理解。本次仅阅读 TSX 和必要调用链，未打开浏览器、启动 TC 或验证部署中的页面。

| 静态确认的现状 | 对“加了不能用”的解释范围 | 产品处理建议 |
| --- | --- | --- |
| 保存连接的最后提示仅为「已保存」，测试、同步、工具权限和智能体关联各自操作。保存函数没有串接后续步骤。`ExtensionManagerDialog.tsx` L316–338、560–576、634。[T-manager] | 能确认保存不等于完成配置；不能确认某个用户到底遗漏哪一步。 | 保存后展示完成清单和首个待办，不让用户凭按钮名称推断。 |
| 「测试已保存连接」显示成功和发现的工具数量，但 `/test` 调用 `discover(persist=False)`，不会保存可供使用的目录；同步按钮另调用 `/catalog/refresh`。API L305–327；runtime L347–371。[T-api][T-runtime] | **可能出现“测试成功、有工具数量，但目录仍未同步”**。这是可达的静态流程，不是本次复现结果。 | 正常接入合并为「检查连接并获取工具」；保留独立测试作为诊断操作，并明确它不改变工具设置。 |
| 工具权限区写明「新工具默认拒绝调用」，每个工具要保存权限。模型侧只列出已启用且定义摘要匹配的工具；调用前再核对。UI L576；agent tools L231–253；runtime L387–404。[T-manager][T-agent][T-runtime] | 工具同步成功但尚未启用，模型可能拿不到任何可用工具；这与 WeKnora 的默认策略不同。 | 显示「发现 8 个，允许此智能体使用 0 个」及「选择可用工具」入口。保留 TC 的默认拒绝和写操作确认。 |
| 组件顺序是授权／容量、变化监听、工具权限，智能体关联在后面。监听区显示「未启动」「启动监听」、协议、重连和时限。UI L574–576、634；监听 L177–197、219–222。[T-manager][T-watch] | 可确认代码呈现顺序；用户是否因此误认为监听必需，尚无本次观察证据。正常 `discover → connect`、工具调用路径不读取监听状态作为开关。[T-runtime] | 把监听折叠到「高级 → 自动关注服务变化（可选）」，明确“不影响正常调用”。工具选择与关联放在主流程。 |
| 远程 HTTP / SSE 与 stdio 已有区分；模板说明已经写明远程连接不需要模板，模板管理入口仅管理员可见。UI L452、506–508、620。[T-manager] | **不能再写成“TC 没有解释模板用途”。** 现有解释应保留；「本机」仍可能被理解成使用者电脑。 | 用户优先看到服务地址；选 stdio 时再显示「由 TC Studio 部署服务器启动」和管理员预装程序。无需向远程服务用户引入模板。 |
| 运行时检查扩展能力、绑定、启用状态和配置版本；MCP 调用还要求 operator。agent tools L43–60、229–234；测试／同步 API 同样要求 operator。[T-agent][T-api] | 这些是**条件性阻断**：未关联、已停用、缺角色或旧任务配置都可能失败。本次没有读取用户身份、具体连接或日志来判断哪项成立。 | 页面展示当前智能体的使用状态、权限原因和恢复动作；需要新任务时明确提示。不要只抛内部异常。 |

该时点 `ExtensionManagerDialog.tsx` 的 SHA-256 为 `540074f45779d95f7a880fc1d8c4e152559aba20d252933df7a3829ab5557b7f`，`McpObservationPanel.tsx` 为 `5b3429727e1e0e315a28a325c239fb35f30ba29206abf62e8483e7cd17d6f038`，用于辨别并行实施后的代码漂移。

## 5. 可直接交给主线程的产品建议

### 优先完成一条可结束的接入路径

建议主流程：**填写服务地址 → 保存并检查 → 需要时登录授权 → 获取工具 → 选择允许使用的工具 → 供当前智能体使用**。这是产品建议，不是声称当前 UI 已具备该向导。

1. 「保存并检查」先保存连接和凭据；凭据保存失败时保留明确的部分成功提示。完成必要授权后，用一次目录同步同时确认连通性和取得工具，避免正常接入默认重复测试和同步。网络失败不抹掉已保存的配置，下一步直接提供重试。
2. 工具选择区列出用途、输入参数、启用状态及是否每次询问。保留新工具默认关闭；用明确的「保存所选工具权限」结束该步。批量按钮也必须先选择工具、确认范围，不能自动批准全部新工具。
3. 主流程末尾直接提供「供当前智能体使用」，保存后显示当前智能体名称和已允许的工具数。仅有关联时仍不能宣称可用；角色、扩展能力、连接启用、授权、目录新鲜度和匹配的工具权限也应纳入状态。服务没有可调用工具与“有工具但全部关闭”分别解释。
4. 顶部始终给出事实状态及一个主要行动，例如「连接已保存，下一步登录服务」「已连接，下一步选择工具」「已允许 2 个工具，尚未供此智能体使用」。若状态读取失败，显示“暂时无法确认”，不能默认显示就绪。配置就绪仍不等于真实工具执行已成功。
5. 监听、协议详情、容量诊断和高级认证移到按需展开区域。监听停止／到期不得让普通工具使用状态变成未完成配置；实际认证或目录失效仍应独立显示。stdio 缺少程序时给出管理员处理入口，不把模板创建变成所有用户的第一步。

WeKnora 的用途说明有助于模型选服务，TC 可用已有服务描述和工具描述形成简短说明、允许用户修改。**不建议再给 TC 增加“必须手写一段用途说明”的阻断步骤**；是否提供 AI 生成也不应影响连接和授权是否完成。[W-guide][W-usage]

### 用户用语建议

| 现有用语／概念 | 建议展示 |
| --- | --- |
| 同步工具目录 | 获取可用工具；更新时叫「更新工具列表」 |
| 参数契约 | 输入参数；完整 schema 放「技术详情」 |
| 保存此工具权限 | 允许使用／保存所选工具权限，明确保存范围 |
| 个人关联、关联到当前智能体 | 供当前智能体使用，并显示智能体名称 |
| 观察、启动监听 | 自动关注服务变化（可选），旁注“不影响正常调用” |
| 执行模板、启动模板 | 管理员预装的服务程序；只在服务器本地服务场景出现 |
| 本机容器（stdio） | 服务器本地服务（stdio）；注明运行在 TC Studio 部署服务器 |
| Roots / Sampling | 在高级权限中用「允许请求工作区信息」「允许请求模型帮助」解释，协议名留在详情 |

这些文案只改变表达和信息顺序，不替代服务端权限、身份隔离、工具定义校验或逐次确认。

## 6. 建议主线程验证的最小场景（本次未执行）

- 新建一个无需认证的远程 MCP：保存后能继续取得工具；**不启动监听、不配置运行模板**也能完成接入并调用明确允许的工具。
- OAuth 服务未授权／授权中断：显示登录或重试入口，保持已保存连接；授权完成后继续获取工具，不靠用户重新新建连接。
- 测试成功但未保存目录、目录已过期、同步返回零工具、工具全关闭、未关联智能体：分别给出正确状态和下一步；没有真实调用成功时不显示“调用已验证”。
- stdio 没有可用管理员程序时只影响该连接方式，远程 HTTP / SSE 用户仍能正常完成配置；页面明确运行位置。
- 无 operator、扩展能力关闭或配置变更后的旧任务：展示具体限制；恢复步骤不通过自动放开权限解决。
- 关闭或到期的变化监听不阻止普通调用；工具定义变化后的重新审核继续生效。窄屏仍能到达选择工具和当前智能体使用开关。

本次完成的是**官网／GitHub 在线核对 + 两端源码静态追踪**。未安装或运行 WeKnora，未执行上游／TC 测试，未连接真实 MCP，未操作 OAuth，也未做 TC 浏览器验收；没有把基线文档里主线程的历史探针当作本次证据。仅新增本文件，未修改运行代码、原调研文档或其他既有改动，未提交或推送 Git。

## 一手来源与行号

文内 `W-*` 引用跳转到官网或固定提交的具体代码行；`T-*` 引用跳转到本仓库文件，对应行号及快照时点列在比较表中。TC 后续改动可能使这些本地行号移动。

[W-main]: https://api.github.com/repos/Tencent/WeKnora/commits/main
[W-live-guide]: https://weknora.weixin.qq.com/docs/03-features/08-mcp
[W-live-api]: https://weknora.weixin.qq.com/docs/04-api/02-api-agent-mcp
[W-guide]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/website-docs/03-features/08-mcp.md#L3-L32
[W-api]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/website-docs/04-api/02-api-agent-mcp.md#L154-L175
[W-routes]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/internal/router/routes_infra.go#L159-L196
[W-steps]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/frontend/src/views/settings/components/McpServiceDialog.vue#L1-L41
[W-save]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/frontend/src/views/settings/components/McpServiceDialog.vue#L1010-L1074
[W-stay]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/frontend/src/views/settings/McpSettings.vue#L204-L220
[W-labels]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/frontend/src/i18n/locales/zh-CN.ts#L3650-L3684
[W-oauth]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/frontend/src/views/settings/components/McpServiceDialog.vue#L735-L743
[W-metadata-ui]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/frontend/src/views/settings/components/McpMetadataPanel.vue#L113-L170
[W-refresh]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/internal/application/service/mcp_metadata.go#L188-L272
[W-persist]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/internal/application/service/mcp_metadata.go#L135-L164
[W-tools]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/frontend/src/views/settings/components/McpToolsList.vue#L84-L178
[W-policies]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/website-docs/04-api/02-api-agent-mcp.md#L299-L309
[W-runtime-policy]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/internal/agent/tools/mcp_catalog.go#L317-L381
[W-usage]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/frontend/src/views/settings/components/McpServiceDialog.vue#L352-L376
[W-agent-ui]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/frontend/src/views/agent/AgentEditorModal.vue#L1243-L1277
[W-agent-register]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/internal/application/service/agent_service.go#L426-L499
[W-test-api]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/frontend/src/api/mcp-service.ts#L146-L155
[W-test]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/internal/application/service/mcp_service.go#L395-L476
[W-directory-load]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/internal/agent/tools/mcp_tool.go#L654-L695
[W-transport-ui]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/frontend/src/views/settings/components/McpServiceDialog.vue#L102-L134
[W-import]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/frontend/src/views/settings/components/McpServiceDialog.vue#L492-L513
[W-create-guard]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/internal/application/service/mcp_service.go#L38-L62
[W-update-guard]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/internal/application/service/mcp_service.go#L141-L150
[W-transports]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/internal/mcp/client.go#L234-L279
[T-manager]: ../web/src/components/panels/agent/ExtensionManagerDialog.tsx
[T-watch]: ../web/src/components/panels/agent/McpObservationPanel.tsx
[T-agent]: ../core/extensions/agent_tools.py
[T-runtime]: ../core/extensions/mcp_runtime.py
[T-api]: ../apis/extensions.py
