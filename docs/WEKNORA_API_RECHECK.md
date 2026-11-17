# WeKnora Agent / MCP / Skills API 复核

日期：**2026-11-13（Asia/Shanghai）**。状态：**上游资料复核完成；最终选型已采纳；TC 完整实施仍在进行**。

本次承接 [源码附录](WEKNORA_SOURCE_NOTES.md) 与 [开源选型](EXTENSION_OPEN_SOURCE_SELECTION.md)，只复核上游一手资料，不重复审计 TC Studio 当前实现。结论是：**继续将 WeKnora 用作产品流程、领域分层和回归场景参考；没有新证据支持为接入 MCP / Skills 整体引入其产品，或给 TC 增加 Redis 前置要求。** TC 的实际支持范围、官方 Python SDK 行为和运行验收由主线程记录。

## 1. 在线页面、源码与发布边界

- 用户 URL [Agent、MCP 与技能 API][live] 本轮在线读取成功（HTTP 200），页面标题为“API 参考：Agent、MCP 与技能”。空间服务、传输、认证、高级配置、个人 OAuth、对外端点和技能入口等关键条目，与固定提交的 [API Markdown][api] 核对未发现矛盾。网页本身没有源码行号，下文用其固定 Markdown 和实现文件定位；不声称整个网页与该提交逐字相同。
- 固定源码：[`cbdcebabf48c5ee2d6868b370326aa8341703f62`][commit]，提交时间 `2026-11-09T15:19:49Z`。本轮 [main commit API][main-api] 返回同一 SHA，**未观察到 main 相对指定基线发生变化**。
- 本轮 [latest release API][release-api] 返回 `v0.9.0`，发布时间 `2026-10-29T06:59:12Z`；[tag ref][tag-api] 指向另一个提交 `f17ee8a8da901bd658a4cb25f40b5fd41adbfdd7`。`target_commitish=main` 不能证明 release 包含当前 main。**本次没有逐功能比对 release tag，以下实现结论只适用于固定源码。** 官网响应的 `Last-Modified: Thu, 29 Oct 2026 07:01:13 GMT` 也不能替代发布归属证据。
- 直接读取的 [LICENSE L7–29][license] 确认本体 MIT，并保留第三方例外；GitHub 自动分类的 `NOASSERTION` 不应解释为没有许可证。[go.mod L1–3、37][gomod] 声明 Go 1.26.0 和 `mark3labs/mcp-go v1.1.1`，并非可直接嵌入 TC 的 Python 管理库。

## 2. 关键结论复核矩阵

以下“确认”均为文档和静态实现证据，不表示本次运行通过。

| 问题 | 一手证据与复核结果 | 原结论需补清的边界 / TC 判断 |
|---|---|---|
| 空间配置还是个人连接 | **确认空间级服务定义 + 独立个人授权。** API 明示服务读 Viewer+、创建/更新/删除/测试/凭据写 Admin+；实际路由一致，OAuth authorize/status/revoke 为 Viewer+。[API L154–173、280–293、332–375][api-mcp]；[路由 L159–196][routes]。服务模型含 `TenantID`，OAuth token 的键含 tenant、principal type/id、service。[模型 L29–49][service-model]；[token L71–92][token-model]。 | 普通成员可以授权自己的身份，不等于可以自由创建个人 MCP 服务。TC 的个人连接、管理员共享模板与个人 token 仍应分别建模；不能把空间静态凭据当作个人授权。 |
| HTTP / SSE / stdio | **确认外部服务接入支持 `sse`、`http-streamable`。** client 分别构建 SSE 与 Streamable HTTP transport；创建服务和 client 构造均明确拒绝 stdio。[client L234–279][transport]；[service L38–50][create-service]。 | “WeKnora 不支持 stdio”须限定为 `/mcp-services` 客户端接入路径。仓库另有对外 Python MCP Server，实际提供 `run_stdio_async()` 与 stdio/sse/http 参数分支；它不能让上述管理接口运行本地命令。[Python server L1174–1177、1232–1265][python-server]。两条路径均未运行。 |
| 现代 / 旧协议 | **确认不是只做旧 Initialize。** transport 识别 `server/discover`，构造客户端设置探测超时，失败后可在独立连接上重新探测并仅采纳现代协议结果。[client L95–124][discover]；[L282–323][client-build]；[L559–596][reprobe]。 | 方法名 `Initialize` 不能用来推断只支持旧协议；反过来，现代协商成功也不能推出可选交互全部接好，详见第 3 节。 |
| 认证覆盖 | **确认 API Key、自定义 key header、Bearer、自定义 headers、OAuth scopes/metadata URL/预注册 client。** 公共认证模型有具体字段，服务响应 DTO 对具名 API key/token/client secret 返回配置状态而非这些秘密字段。[模型 L92–120][auth-config]；[DTO L19–70][dto]。 | 这是所查产品契约，不是任意认证方式或所有 headers 的保密保证；CIMD、mTLS、全部企业授权流程仍不能由这些字段推定已覆盖。 |
| 个人 OAuth | **确认预注册客户端或 DCR、PKCE、state、回调换取并保存本人 token。** `newHandler` 注入 DB TokenStore、PKCE 和 HTTP client；发起流程生成 verifier/state 并保存身份；回调一次消费 state 后换 token。[manager L54–79、102–183、224–278][oauth-manager]。另有 JWT Bearer assertion grant，见第 3 节。[assertion L19–38、56–123][assertion]。 | 不应写成“只有静态 token”或“完全没有企业断言入口”；同样不能把一个断言转交接口描述成完整企业 IdP / ID-JAG 生命周期实现。 |
| 高级配置 | **确认公共 `MCPAdvancedConfig` 只有 `timeout / retry_count / retry_delay`，文档默认 30 秒 / 3 次 / 1 秒。** timeout 在 client 中实际选用。[API L168–173][api-mcp]；[模型 L128–133][advanced]；[client L312–323][client-build]。另有独立 URL 检查和 SSRF HTTP client。[security L11–35][security]；[client L206–216][http-security]。 | 不能称为完整网络/并发/输出预算配置，也不能据字段承诺任意失败自动重放工具。`CallTool` 对结果不明的失败返回“可能已完成，先核对远端结果”。[client L833–856][call-tool]。本次未逐项验证 retry 字段的所有生效路径。 |
| Skills 包、上传与来源 | **确认真实包处理和产品接口。** 支持 ZIP 上传、来源登记、按沙箱安装；来源说明含 ClawHub/SkillHub、自托管 registry、GitHub/GitLab、skills.sh、直接 ZIP/SKILL.md。[技能 API L106–149][skills-api]；[功能文档 L49–63][skill-sources-doc]。登记代码确实走 `ParseSkillBundle` 或来源解析再保存包。[catalog L213–231][catalog]。 | 不能再归为“只有 Markdown 展示”。但“支持标准包”不代表严格格式全兼容、安装必成功或全部市场可达。来源要求匿名可读，私有包可上传 ZIP；具体格式和 skills.sh 限制见第 3 节。 |
| Skills 安装与执行 | **确认目录、安装状态和执行环境分离。** 远程安装创建维护会话/沙箱、拷贝包、安装依赖并验证，随后才进入快照发布；运行时筛选启用及实际可服务版本。[install L528–601][install]；[effective L82–151][effective]。文档明确登记不执行安装、失败可继续服务旧就绪版本。[功能文档 L23–40][skill-lifecycle]。 | TC 应借鉴包版本、安装目标、ready/served 的分层；不能把其安装智能体/镜像快照直接等同 TC 受控 Python 脚本。导入包本身不保证依赖、隔离或执行能力。 |
| MCP Client 与对外 Server | **确认是两套资源。** `/mcp-services` 配置外部工具；`/mcp-endpoints` 管理空间对外端点，公开入口 `/mcp/:endpoint_id` 使用独立 bearer auth。内置 Server 构造 Streamable HTTP handler，工具目录列知识库/文档/检索/Wiki/ask 及文档写操作。[API L381–412][api-endpoints]；[路由 L13–46][endpoint-routes]；[server L108–121、207–220][endpoint-server]。 | 所查目录不是任意上游服务的透明转发目录；`ask` 可能间接调用 Agent，也不能据此认定为通用 MCP 网关。将来若需要其知识能力，可另评估把 WeKnora 作为一个远程服务接入。 |
| SQLite / Redis / 多进程 | **确认不是“一律必须 PostgreSQL + Redis”。** container 有 SQLite driver、WAL/busy timeout 和无 Redis 的 Lite 分支；SQLite 初始 schema 有 OAuth client/token 和刷新租约字段。[container L982–986、1066–1081][storage]；[SQL L507–539][sqlite-oauth]。但 state 在无 Redis 时落进程内存，连接缓存也在 manager 内存；共享数据库没有替代它们。[state L38–79、187–212][state]；[manager L15–86][connection-manager]。 | 无 Redis 的单进程回退不能证明单主机多 worker 已适配。保留 TC 的 SQLite 方案，借鉴 DB 租约和版本校验，独立实现临时状态及任务协调，不照搬内存回退。详见第 4 节。 |

## 3. 本轮需要收紧或补充的表述

**现代探测不等于可选交互覆盖。** 所查 client 初始化传入空 `ClientCapabilities{}`，调用封装投影的是 `IsError / Content / StructuredContent`。[client L470–488][capabilities]；[L791–856][call-tool]。在已缓存的 `internal/mcp/client.go`、`internal/mcp/manager.go`、`internal/agent/tools/mcp_tool.go` 中定向搜索 `input_required`、`input_requests`、`request_state`、`elicitation`、`sampling`、`list_roots` 未命中。因此本次**没有取得 WeKnora 产品层处理现代多轮输入请求的实现证据**；不能仅凭 `server/discover` 或底层依赖版本声称覆盖。这个负面结果仅限所查封装，不证明整个仓库或依赖绝无相关能力，也不替代主线程对官方 SDK 的回调、弃用及订阅研究。

**企业断言入口应准确表述。** `AuthorizeWithAssertion` 将调用方提交的 assertion 原样交给授权服务器，使用预注册或已有客户端，不在该路径做 DCR，再保存当前 principal 的 token；注释明确 ID-JAG 使用 JWT Bearer grant。[assertion L19–38、56–123][assertion]。这比“没有企业授权”更具体；本次没有验证断言签发、企业 IdP、完整端到端交换、CIMD 或 mTLS。具名 OAuth 秘密字段的加密实现仍以 `GetAESKey()` 非空为条件，不能从模型推定所有部署都强制密文。[token model L60–76、131–145][secret-storage]。

**Skills 解析存在产品容错，不能称为官方严格校验器。** 包必须含 `SKILL.md`，其解析器允许多文字体系名称/下划线、slug 替代和派生名称；YAML 初次解析失败会尝试有限修复。[bundle L304–325][bundle-parse]；[skill L25–48、81–136][skill-parser]；[frontmatter L15–37][frontmatter]。它有路径越界、保留文件 symlink、文件数量与解压体积限制，属于明确的静态防护证据，不能升级为沙箱安全验收。[bundle L24–37、135–217][bundle-security]。

**skills.sh 接入有额外依赖。** 三段 `skills.sh/owner/repo/slug` URL 实际交给默认 ClawHub registry 的 install resolver；404 明确要求改用 GitHub 目录 URL。两段仓库 URL 可直接转 GitHub，而未指定版本的 Git 来源可用 `HEAD`。[source L474–490、578–631、645–663][source-resolution]。不能写成调用 skills CLI、对 skills.sh 全站保证直连、统一市场协议或所有输入天然固定 commit。下载按整仓压缩包计体积，并经过 URL 检查；本次没有向市场实际下载技能。[source L820–872][source-download]。

**管理策略与会话内裁决不是相同权限。** 单工具 enabled/require_approval 策略写为 Admin+，但运行中的审批裁决路由为 Viewer+；所查函数上方旧注释仍有 Admin+ 描述，应以实际路由为准。[routes L138–145、187–208][approval-routes]。在线 API 也将会话审批/OAuth 恢复单列为交互接口。[API L415–459][api-interaction]。这不构成本次对处理器身份校验完整性的审计结论。

## 4. 对 TC 单主机、多进程、SQLite 的具体结论

1. **持久数据和活连接分开。** 参考上游空间服务、个人凭据、目录与连接分层；身份仍映射 TC 的 issuer / tenant / subject，活连接由各 worker 持有。上游 manager 的 `clients / connecting` 和锁均是进程内结构，一次本地关闭不能当作所有 worker 已取消。[manager L15–86][connection-manager]。
2. **刷新租约值得借鉴，不等于全部协调完成。** repository 用身份条件、租约过期条件和 `RowsAffected == 1` 抢占刷新资格，释放时核对 lease ID。[repository L149–194][refresh-lease]。state/PKCE/attempt 则采用 Redis 或内存，并未复用该数据库租约；TC 可用 SQLite 做一次消费和超时协调，无需因此新增 Redis。[state L16–79、187–212][state]。此处是适配建议，未验收 TC 或上游多 worker。
3. **安装/卸载需要可恢复任务边界。** 上游两者由脱离请求取消的 goroutine 执行，源码明确不跨重启持久执行，另有卡住任务回收补偿。[install L199–209][install-background]；[remove L45–55][remove-background]。TC 应以 SQLite 任务状态/租约/恢复规则承接，不能把 HTTP 202、连接断开或表中 installing 状态当作持续执行证明。
4. **上游的 Redis 要求有范围。** 沙箱部署文档明确多副本需共享 Redis 保存 session→sandbox 绑定等状态；Docker 技能快照是本地镜像，不自动跨 daemon 分发，卸载也可能在父镜像层保留文件。[部署文档 L41–59][sandbox-deployment]。这是其沙箱架构的约束，不是 TC SQLite 扩展基础的必需依赖。

## 5. 证据限度与最终建议

本轮在线读取官网 HTML、GitHub 元数据及固定源码；缓存位置 `/tmp/tc-weknora-recheck-pup71uxg`。已对所下载的关键源码/文档按固定提交 tree 的 Git blob SHA 校验。个别 raw 下载发生截断后改用 GitHub blob API 读取并通过摘要校验，没有把截断内容作为结论依据。

没有启动上游服务、执行其测试、安装依赖、调用真实 MCP/市场/身份提供方、操作用户数据或验证沙箱隔离；没有重做 TC 源码矩阵或把主线程探针算作本附录的实测。发布 tag 的逐功能覆盖、真实供应商 OAuth/协议互操作、可选交互全覆盖、SQLite 多进程取消/失效传播、安装崩溃恢复和实际文件擦除仍未验收。

**最终建议保持：采用 WeKnora 的产品契约和状态分层，按 TC 已有 Python/React/SQLite 与身份、审批、执行边界实现；不整体 fork 产品，不把其对外 Server 当通用网关，不把现代发现或标准包导入写成完整能力承诺。** 本轮需集成到主文档的是上述范围修正与证据边界，不改变主线程已决定的 SDK 路线。

2026-11-13 再次在线复核：重新下载的[官网][live] HTML 与前次缓存逐字节一致；[main][main-api]仍为上述固定提交，[latest release][release-api]仍为 v0.9.0，[tag][tag-api]仍指向不同提交。本轮重新下载 API Markdown、`client.go`、`oauth_state.go`、`types/mcp.go` 四个固定源码文件，与缓存及 tree 中的 Git blob SHA 一致；本报告涉及的 18 个缓存文档/源码也重新通过 blob SHA 校验。未观察到需要改变选型的新上游内容，仍限在线/静态证据，不能写成上游运行验收。

## 6. 给 TC Studio 的最终决定与立即后续

**最终组合：官方 Python MCP SDK + 标准 Agent Skills + TC Studio 扩展管理层；WeKnora 作为产品契约和状态分层的主要参考。**
这项决定采用现有 Python/smolagents、React/Vite、完整身份和单机多进程 SQLite 基础。协议报文、传输和 OAuth 协议复用 SDK；TC 管理个人安装、凭据归属、BOT 绑定、风险审批、配额和任务生命周期。
官方 SDK 已提供可替换 `TokenStorage`、Web 授权回调和 OAuth provider；无需为了这些协议功能迁入 Go/Vue 产品。[SDK OAuth 客户端][sdk-oauth]

| 决定 | 对用户的实际含义 | 不得遗漏的边界 |
| --- | --- | --- |
| 采用 WeKnora 的配置/授权/目录/工具策略分层 | 保存连接、个人授权、测试连接、同步目录、批准工具各有明确结果 | WeKnora 的服务写入是空间 Admin+；TC 继续提供个人连接与管理员共享模板，不能照搬为空间共享凭据 |
| 公共 BOT 共享模板，运行资源归实际用户 | 多人可同时使用同一个公共 BOT，各自授权、安装和保存个人数据 | 完整隔离键仍是 `issuer + tenant_id + subject`；不能因引用相同 URL 或服务名就共用 Token/目录/运行会话 |
| HTTP 为主，旧 SSE 兼容，stdio 仅批准的隔离模板 | 远程服务填写地址，本地命令由管理员先部署模板 | Web 配置中的 stdio 在部署机器执行，不能理解为访问用户电脑；WeKnora 外部 Client 禁用 stdio 不替代 TC 容器验收 |
| 标准技能包与执行环境分开 | 用户可以导入指令、资料和资源；是否可运行由部署的运行时决定 | 不因包含安装说明就自动装依赖或执行脚本；Bash/Node/CLI、更多市场来源和构建环境分别交付 |
| 当前保持 SQLite，不新增 Redis 前置依赖 | 单机多个 worker 共享结构化事实、OAuth 临时状态和协调租约 | 活 SDK 对象由所属 worker 持有；上游无 Redis 时的进程内 state 不能直接照搬。未来 PostgreSQL 保留身份/CAS/租约契约，Redis 按实际通知/队列需求再评估 |
| 可用性控制按 E26 落地 | 排队有数量和时限，连续失败限制后续请求，恢复时只放行一个试探请求 | 熔断/退避不等于自动重发工具；结果不明的写调用先核对远端结果 |

**后续实现更新：E26 已完成本机接入与专项验收。** 最初研究复核时只有协调器草稿；之后 `mcp_runtime.py::_slot`、容量 API 和界面均已接入。当前具有连接/本人/全局预算、有限等待、启动窗口、退避/熔断、唯一恢复探测和 20 秒短租约。真实三进程、双 HTTP worker、写入后 429/503 不重放及桌面/窄屏通过；当前 20 个相关模块 342 passed / 2 skipped、真 TSX 容量/监听 14/32 passed。详细契约和证据见 [容量设计](EXTENSION_ADMISSION_DESIGN.md) 与 [实施记录](EXTENSION_IMPLEMENTATION.md)，E25 结果继续保留为独立历史快照。

**后续实现更新：E27 已落地。** 官方 SDK 的 Client Credentials / 私钥 JWT / 企业 ID-JAG 已接入 TC 的完整身份、加密凭据和 SQLite 租约；企业第一步由受控 RFC 8693 适配器完成，subject token 独立输入。RFC 7009 远端撤销与本地断开分开，失败/部分/未知结果及显式重试均有 API/UI，见 [认证设计](EXTENSION_AUTH_DESIGN.md)。这不代表 WeKnora 或真实企业供应商已运行互操作验收。

**后续实现更新：E28** 增加 GitLab 固定 commit、固定 SHA-256 ZIP 与可选固定公钥 Ed25519，及部署 profile 的容器脚本协议/每次确认/有界产出；见 [来源与运行时设计](EXTENSION_SOURCE_RUNTIME_DESIGN.md)。Roots/Sampling、任意市场发现 API、私有来源授权和非 Python 合成验证继续单独补齐。Docker 新镜像仍未验，E28 独立创建探针仍失败于 overlay2 只读，没有重启用户容器。Linux/OIDC 生产最后，多机/多 Pod 后续。上游依旧仅文档/源码复核，未运行 WeKnora；TC 实现与测试单独记账，未提交或推送。

**后续实现更新：E29** 已接 Roots/Sampling 的现代多轮与历史回调兼容，个人默认关闭、工作区 URI 逐次共享、模型纯文本输入和输出各自确认、完整身份与 SQLite 预算。见 [资源权限设计](EXTENSION_CLIENT_RESOURCES_DESIGN.md) 和 [本批验收](EXTENSION_IMPLEMENTATION.md#e29-工作区与模型请求验收2026-11-13)。这不改变上文对所查 WeKnora 源码的证据边界，也不代表宿主目录访问、多模态或模型工具调用已支持。

**后续实现更新：E30** 已补 [非 Python 合成验证](EXTENSION_VALIDATION_DESIGN.md)：本人固定版本、明确确认、受控容器、取消和 SQLite 历史；测试文件不发布，原 Python/业务 not_run 语义保持。双 HTTP worker 和产品浏览器有本机证据，真实 Docker 创建仍只读失败。下一代码批次为市场发现 API 与私有来源授权，不将上述本机结果冒充 WeKnora 互操作或生产验收。

**后续实现更新：E31** 已接 [市场与个人私有来源](EXTENSION_MARKETPLACE_DESIGN.md)：直接适配 skills.sh 和官方 MCP Registry，固定 GitHub 解析/预览/明确导入，MCP 只填草稿；个人 GitHub/GitLab/ZIP 令牌不进入共享模板。公开市场只读、双 Uvicorn 在途撤销与真实产品页面通过，真实私有授权另验。无需整体引入 WeKnora 或 Redis，本附录的一手源码调研与 TC 运行结果继续分开记账。

[live]: https://weknora.weixin.qq.com/docs/04-api/02-api-agent-mcp
[api]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/website-docs/04-api/02-api-agent-mcp.md#L154-L466
[commit]: https://github.com/Tencent/WeKnora/commit/cbdcebabf48c5ee2d6868b370326aa8341703f62
[main-api]: https://api.github.com/repos/Tencent/WeKnora/commits/main
[release-api]: https://api.github.com/repos/Tencent/WeKnora/releases/latest
[tag-api]: https://api.github.com/repos/Tencent/WeKnora/git/refs/tags/v0.9.0
[license]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/LICENSE#L7-L29
[gomod]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/go.mod#L1-L37
[api-mcp]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/website-docs/04-api/02-api-agent-mcp.md#L154-L375
[routes]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/internal/router/routes_infra.go#L159-L196
[service-model]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/internal/types/mcp.go#L29-L49
[token-model]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/internal/types/mcp_oauth.go#L71-L92
[transport]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/internal/mcp/client.go#L234-L279
[create-service]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/internal/application/service/mcp_service.go#L38-L50
[python-server]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/mcp-server/weknora_mcp_server.py#L1174-L1265
[discover]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/internal/mcp/client.go#L95-L124
[client-build]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/internal/mcp/client.go#L282-L323
[reprobe]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/internal/mcp/client.go#L559-L596
[auth-config]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/internal/types/mcp.go#L92-L120
[dto]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/internal/handler/dto/mcp.go#L19-L70
[oauth-manager]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/internal/mcp/oauth_manager.go#L54-L278
[assertion]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/internal/mcp/oauth_assertion.go#L19-L123
[advanced]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/internal/types/mcp.go#L128-L133
[security]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/internal/mcp/security.go#L11-L35
[http-security]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/internal/mcp/client.go#L206-L216
[call-tool]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/internal/mcp/client.go#L791-L856
[skills-api]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/website-docs/04-api/02-api-sandbox-skills.md#L106-L149
[skill-sources-doc]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/website-docs/03-features/22-skills-sandbox.md#L49-L63
[catalog]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/internal/application/service/tenant_skill_catalog.go#L213-L231
[install]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/internal/application/service/tenant_skill_install.go#L528-L601
[effective]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/internal/application/service/tenant_skill_effective.go#L82-L151
[skill-lifecycle]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/website-docs/03-features/22-skills-sandbox.md#L23-L40
[api-endpoints]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/website-docs/04-api/02-api-agent-mcp.md#L381-L412
[endpoint-routes]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/internal/router/routes_mcp_endpoint.go#L13-L46
[endpoint-server]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/internal/mcpserver/server.go#L108-L220
[storage]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/internal/container/container.go#L982-L1081
[sqlite-oauth]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/migrations/sqlite/000000_init.up.sql#L507-L539
[state]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/internal/mcp/oauth_state.go#L16-L212
[connection-manager]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/internal/mcp/manager.go#L15-L86
[capabilities]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/internal/mcp/client.go#L470-L488
[secret-storage]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/internal/types/mcp_oauth.go#L60-L145
[bundle-parse]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/internal/application/service/tenant_skill_bundle.go#L304-L325
[skill-parser]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/internal/agent/skills/skill.go#L25-L136
[frontmatter]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/internal/agent/skills/skill_frontmatter.go#L15-L37
[bundle-security]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/internal/application/service/tenant_skill_bundle.go#L24-L217
[source-resolution]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/internal/application/service/tenant_skill_source.go#L474-L663
[source-download]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/internal/application/service/tenant_skill_source.go#L820-L872
[approval-routes]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/internal/router/routes_infra.go#L138-L208
[api-interaction]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/website-docs/04-api/02-api-agent-mcp.md#L415-L459
[refresh-lease]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/internal/application/repository/mcp_oauth.go#L149-L194
[install-background]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/internal/application/service/tenant_skill_install.go#L199-L209
[remove-background]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/internal/application/service/tenant_skill_remove.go#L45-L55
[sandbox-deployment]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/website-docs/06-development/04-sandbox-deployment.md#L41-L59
[sdk-oauth]: https://github.com/modelcontextprotocol/python-sdk/blob/v2.3.0/docs/client/oauth-clients.md
