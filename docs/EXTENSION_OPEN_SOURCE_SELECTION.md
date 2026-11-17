# Skills / MCP 开源复用调研与选型建议

研究快照：2026-11-12；实施与复核更新：2026-11-13。审查前基线：`a9e8580`。状态：**选型已采纳，完整实现仍在进行**，尚未提交。
下文候选对照保留研究时的版本与证据边界；当前代码和实际测试见 [实施记录](EXTENSION_IMPLEMENTATION.md)，操作方式见 [运行说明](EXTENSION_OPERATIONS.md)。
本次针对用户提供的 WeKnora API 再次核对后的决定见第 3.5 节；上游复核证据见 [API 复核记录](WEKNORA_API_RECHECK.md)。E24 输入交互及 E25 有期限监听/进度已实现本机链路，最终 Docker 新镜像验收待环境恢复，仍不代表完整规划已交付。

后续 E30 已接入 [容器脚本合成验证](EXTENSION_VALIDATION_DESIGN.md)，E31 已接 [市场发现与私有来源](EXTENSION_MARKETPLACE_DESIGN.md)。保持官方格式/SDK 与 TC 自有安装、身份、审批和记录边界；当前无需新框架、Redis 或动态依赖安装。公开市场只读核对与合成私有来源证据分列，不能外推真实私有供应方授权已验。

## 1. 结论与实施范围

值得规划并分期实现。用户安装技能、配置外部工具和使用个人凭据，是现有脚本技能之外的产品需求。
先用开源组件完成格式与协议，再由 TC Studio 管理安装、身份、权限和执行；现阶段不替换 Agent 引擎，也不要求新增 Redis。

补充 WeKnora 官方文档与源码调研后的最终建议：

- **MCP 协议层采用官方 Python SDK 路线**，通过产品内部连接接口隔离上游实现；FastMCP 客户端保留为备选，不在首期同时引入两套生产实现。当前已固定 `mcp==2.3.0`、更新锁文件并完成合成服务互操作；真实供应商仍需单独验证。
- **WeKnora 作为首要产品流程和架构参考**：采用服务配置、个人授权、目录同步、单工具策略和会话内审批/授权恢复的分层。其 Go/Vue 模块不作为本项目的直接依赖，不整体替换当前 Agent、身份或存储系统。
- **标准 Skills 采用官方格式，使用 TC 自有的 StrictYAML 解析与安全归档实现**。研究阶段曾考虑局部摘取 `skills-ref`；最终只参考其校验概念，没有 vendor 该演示包源码，也未将其作为生产依赖。安装来源、个人版本库和沙箱执行接入沿用产品自己的边界。详见 [Skills 生态调研](SKILLS_ECOSYSTEM_RESEARCH.md)。
- **现有 smolagents MCP 适配器可做对照验证**；其当前发布依赖和初始化路径不能直接证明支持项目全部 Python 版本及新版 MCP。
- **ContextForge 是独立网关候选，LibreChat 是产品交互参考**。评估的是实际接入成本；如果未来多个应用需要统一工具治理，可重新评估网关部署。
- **官方 Registry 用作发现来源，Inspector 用作开发验证工具**；二者不承担 TC Studio 的安装授权、业务审批和个人身份模型。

现状与完整目标矩阵见 [Skills 与 MCP 支持范围及扩展方案](SKILLS_AND_MCP_SUPPORT.md)。本文件只记录开源复用取舍。

## 2. 调研方法和证据边界

直接读取发布仓库、release 元数据、固定 tag 的源码/依赖声明/许可证，以及项目官方文档。
下表“具备”表示所查文档或源码存在相应实现，不表示已在 TC Studio 完成互操作、负载或安全验收。

2026-11-12 的研究阶段未安装候选服务、执行市场安装脚本或调用真实外部工具。
2026-11-13 已选定并锁定官方 SDK，在隔离源码和数据副本完成实现与合成服务联调；未安装/运行整个 WeKnora 或 FastMCP 服务。
下文“尚未验证”若无特别日期，描述的是研究时的候选比较，不覆盖后续实施记录。

## 3. MCP 候选对照

版本为本次调查快照，不等于已批准的生产依赖；采用时重新固定版本和摘要。

| 候选 | 实测读取基线 / 许可证 | 可复用内容 | TC Studio 接入判断 |
|---|---|---|---|
| [官方 Python SDK](https://github.com/modelcontextprotocol/python-sdk/tree/v2.3.0) | v2.3.0，release 2026-10-02；MIT；Python ≥3.10 | 客户端、标准传输、协议类型、工具/资源/提示接口、OAuth provider 与可替换存储/回调 | **已采用**。直接依赖；由产品封装身份、网络策略、凭据和调用门禁；OAuth Web 适配的来源和改动已记录 |
| [FastMCP](https://github.com/PrefectHQ/fastmcp/tree/v4.1.8) | v4.1.8，release 2026-11-10；Apache-2.0；Python ≥3.10 | 更高层 Client、modern/legacy 协商、OAuth、配置解析；提供 `fastmcp-slim[client]` | **保留备选，未引入**。SDK 路线出现实质阻塞时再做同契约比较；当前未做同等运行验收 |
| [smolagents](https://github.com/huggingface/smolagents/tree/v1.26.0) + [MCPAdapt](https://github.com/grll/mcpadapt/tree/v0.1.20) | 本项目 smolagents 1.26.0 / Apache-2.0；MCPAdapt v0.1.20，release 2025-10-24 / MIT | 将 MCP 工具转为 smolagents Tool，托管同步/异步桥接 | **可复用适配思路，需兼容验证**。最新所查 MCPAdapt 要求 Python ≥3.12；其 `initialize()` 路径属于历史协议时代，不能据此声明新版协议覆盖 |
| [Tencent WeKnora](https://github.com/Tencent/WeKnora/tree/cbdcebabf48c5ee2d6868b370326aa8341703f62) | main `cbdceba`，2026-11-09；所查最新 release v0.9.0；本体 MIT、第三方保留各自许可证 | 完整的 MCP 配置、个人 OAuth、持久目录、工具审批、Agent 恢复，以及 Skills 目录/沙箱安装流程 | **首要产品/架构参考**。借鉴数据分层与契约，按现有 Python/React 与完整身份作用域实现薄管理层；不整体移植 Go/Vue 产品 |
| [IBM ContextForge](https://github.com/IBM/mcp-context-forge/tree/v1.1.1) | v1.1.1，release 2026-11-10；Apache-2.0；pyproject 要求 Python ≥3.12,<3.15 | 独立网关、工具目录、虚拟服务、管理界面、鉴权与多用户 OAuth 等 | **保留独立服务候选**。已有可用产品面，但需对齐两套用户/团队/凭据/审计模型；避免把整套网关复制进业务代码 |
| [LibreChat](https://github.com/LibreChat-AI/LibreChat/commit/2e6b23cb08b99b2b682ad83d92148c64e40e53f7) | main 快照 `2e6b23c`；仓库 LICENSE 为 MIT，具体文件/包另有声明时仍需保留 | 用户 MCP 设置、个人变量、OAuth 和管理配置等交互设计 | **参考交互和领域模型**。它是完整聊天产品，Node 后端不是当前 Python 服务的直接嵌入库；摘取代码需保留具体文件许可证 |
| [官方 Inspector](https://github.com/modelcontextprotocol/inspector/tree/2.15.0) | 2.15.0，release 2026-11-12；许可证为 MIT → Apache-2.0 过渡说明 | 开发时检查发现、工具调用、传输与认证问题 | **开发验收工具**。不把其调试代理或界面作为生产用户连接管理器 |
| [官方 Registry](https://github.com/modelcontextprotocol/registry/tree/v1.8.9) | v1.8.9，release 2026-11-10；许可证为 MIT → Apache-2.0 过渡说明 | MCP 服务元数据和发现来源 | **接来源适配器**。收录不等于发布方可信、包可安全运行或用户已授权；不需要为浏览目录先部署整套 Registry |

许可证结论来自所查版本的 LICENSE/pyproject，不以 GitHub `NOASSERTION` 或徽章代替。
Inspector、Registry 当前许可证说明区分新贡献和未完成重许可的历史贡献；若分发代码，应保留适用声明。

### 3.1 官方 SDK 与 FastMCP 的具体取舍

官方 SDK v2.3.0 已提供可复用的 OAuth provider、TokenStorage 和 redirect/callback 接口。
因此不需要重写 OAuth 协议流程，但仍需实现网站用户对应的授权回调、一次消费 state、加密存储和跨 worker 刷新协调。
不能将示例里的终端输入、内存存储或本地浏览器回调直接作为多用户 Web 服务的实现。

FastMCP v4 提供 `mode="auto"`、`mode="legacy"` 和现代协议版本选择，客户端包可单独安装。
其 OAuth 默认 token 存储为内存；持久化、身份命名空间和 Web 回调需要显式接入。
客户端源码具备某项协议功能，不代表 TC Studio 已有对应用户交互，例如 sampling 预算或 Apps 渲染。

两者的依赖都需要纳入现有可重复构建流程：SDK v2.3.0 使用 `httpx2`；FastMCP v4.1.8 客户端依赖 SDK ≥2.3,<3 和额外 auth/storage 包。
本项目当前锁文件已有 `httpx2=2.16.0`、`pydantic=2.14.3`、`starlette=1.10.0`，静态下限比较未发现这些基础项的必然冲突。
研究阶段这只是下限比较，不能预判安装成功，也不应沿用旧版 SDK 的 `httpx` 示例。
后续官方 SDK 已完成完整锁定安装及 Python 3.11/3.12 干净环境验证；FastMCP 未做同等运行比较，不据此声称官方 SDK 在性能或协议覆盖上胜出。

最终优先官方 SDK 的依据：现有 TC Studio 已有执行、权限、审批与持久化边界；WeKnora 也证实完整产品需要在协议库之外管理这些职责。
直接使用 SDK 可保持协议调用、网络客户端、OAuth 存储/回调和能力宣告的控制面清晰，首期不额外引入完整框架。
首期已对协议覆盖、错误/取消可观测性、受控 HTTP 注入、用户凭据隔离和依赖增量做本地隔离验证，具体证据见实施记录。
若 SDK 接口出现实质阻塞，再以同一内部接口验证 FastMCP，更新取舍记录；不把尚未运行的比较写成性能或兼容性胜出。

### 3.2 为什么不直接启用 smolagents 的 MCP extra 就结束

审查前基线中的 smolagents 1.26.0 确实包含 `ToolCollection.from_mcp` 和 `MCPClient`，但当时产品没有调用，锁文件也没有安装 MCP/MCPAdapt。
当前已直接依赖官方 SDK，未采用该 extra 的 MCPAdapt 路线。
它支持把 stdio、Streamable HTTP、旧 SSE 工具交给 Agent，主要解决框架适配。

核对到的具体限制：

1. smolagents 的可选依赖为 `mcpadapt>=0.1.13` 与 `mcp`，不能靠无上限的 extra 声明保证可重复构建。
2. MCPAdapt v0.1.20 的 `requires-python = ">=3.12"` 与项目最低 Python 3.11 不一致；需要验证其他版本组合或另写薄适配，不能静默取消项目兼容承诺。
3. MCPAdapt v0.1.20 使用 `ClientSession.initialize()`。官方 SDK 虽保留历史客户端接口，这条路径仍不等于已经覆盖 `2026-07-28` 现代语义。
4. smolagents 当前 `MCPClient.get_tools()` 返回建立连接时的工具集合。目录刷新与变更授权仍需产品定义。
5. 连接管理器和通用 Tool 可以持有 SDK 连接或闭包。接入前必须检查这些对象如何经过 TC Studio 的父进程 RPC/沙箱边界，不能直接将带连接与凭据的对象注入代码执行域。

以上属于兼容与集成边界，**没有据此声称上游适配器存在已证明的凭据泄露漏洞**。

### 3.3 对独立网关的判断

ContextForge 并非只能运行 PostgreSQL + Redis：其固定版本 README 也列出 SQLite 的单机多 worker 模式。
因此“引入网关就必然需要 Redis”是错误前提。

当前不优先引入的原因是接入成本：TC Studio 已有 BOT、完整身份作用域、审批、执行策略和 SQLite 持久化；
还需证明网关的用户映射、个人 OAuth、审计和故障语义能与之对齐，不能只以“有管理界面”判断改造很少。
其 README 仍出现 Python ≥3.11，而同 tag 的 pyproject 为 ≥3.12；依赖兼容以包元数据与实际安装验证为准。

后续若多应用共用工具目录、集中审核多个 MCP、独立扩缩容成为实际需求，再用同一契约验证远程网关实现。
届时优先把网关作为独立受控服务接入，保持 TC Studio 业务权限为权威来源。

### 3.4 WeKnora 专项核对与最终取舍

用户提供的 [Agent、MCP 与技能 API](https://weknora.weixin.qq.com/docs/04-api/02-api-agent-mcp) 已直接读取，
并结合 [MCP 功能文档](https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/website-docs/03-features/08-mcp.md)、
[Skills 与沙箱文档](https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/website-docs/03-features/22-skills-sandbox.md) 和实际代码核对。
核对基线为 main `cbdcebabf48c5ee2d6868b370326aa8341703f62`，不能把 main 后续功能全部当成 v0.9.0 已发布功能。
UI、Agent 和技能源码的补充证据见 [WeKnora 源码调研](WEKNORA_SOURCE_NOTES.md)。

| 问题 | 核对结论 | 对 TC Studio 的决定 |
|---|---|---|
| 是否已有完整的产品流程可参考 | 有服务 CRUD、独立 credentials、个人 OAuth、目录快照/刷新、工具启停/审批和会话内恢复，不只是一段 SDK 示例 | 以该流程为主要蓝本；列表读本地目录，显式同步连接外部；测试连接不等同工具授权 |
| 用户是否能自由创建个人 MCP | 所给 API 中服务定义为**空间级**，创建/修改为 Admin+，普通调用者可做个人 OAuth | TC 仍需单独提供“个人连接”和“管理员共享模板”；公共 BOT 模板不能共享个人 Token 或冒用空间凭据 |
| 是否覆盖全部传输 | 外部服务管理 `/mcp-services` 的客户端路径支持 SSE / Streamable HTTP，明确拒绝 stdio；仓库内独立的对外 Python Server 另有 stdio，二者用途不同 | 已实现远程 HTTP、旧 SSE 兼容及批准的 Docker 隔离 stdio 模板；不直接开放服务器任意命令，默认主服务镜像的 stdio 部署条件另见运行说明 |
| 是否只是旧协议 | 源码有 `server/discover`、现代协议判定和探测恢复；不能从 `Initialize` 方法名推断只能旧协议 | 借鉴正反例测试，按实际互操作公布版本矩阵；不夸大为已经验证全部协议与扩展 |
| 认证覆盖 | API/源码确认 API Key、Bearer、个人 OAuth，预注册/DCR、PKCE，另有 JWT Bearer 断言接口 | 复用相同的概念分层；CIMD、企业身份、mTLS 等分别列支持矩阵，不因有 OAuth 字段就声称全部覆盖 |
| 高级配置是否齐全 | 公共 `MCPAdvancedConfig` 是 timeout / retry_count / retry_delay；不是所有网络、容量和运行限制的总配置 | 分开建模传输、认证、并发/预算和 stdio 运行配置；不盲目暴露无效字段或通用重试开关 |
| 单机多进程能否照搬 | 有 SQLite 与无 Redis 的 Lite 分支；Token 刷新已有 DB 租约，但 OAuth state 另用 Redis 或进程内存，连接也由进程缓存 | 借鉴 DB 刷新租约；state/PKCE/attempt 一次消费由 SQLite 协调，避免发起和回调跨 worker 丢失；不要求 Redis，也不把支持 SQLite 当作多 worker 已验收 |
| 技能支持是否只是 Markdown | 有包解析、上传/多来源、目录与沙箱安装分离、就绪版本与升级回退、个人变量；解析有容错，部分 skills.sh URL 经 registry resolver 获取 | 借鉴版本与状态模型；其安装 Agent/容器快照不能直接等同现有受控 Python；来源覆盖不等于严格格式全兼容或统一市场 API |
| 是否可以作为独立 MCP 网关直接拿来用 | 它同时提供外部 MCP Client 与对外 MCP Server，但所查 `/mcp-endpoints` 主要暴露知识/RAG/Agent 等业务工具，不据此认定是透明上游代理 | 当前不为接外部工具新增整套 WeKnora 服务；未来需要其知识能力时，可把 WeKnora 作为一个远程 MCP 服务接入 |

**值得采用的具体机制：**

- 连接定义、凭据、个人 OAuth、工具目录、单工具策略和 Agent 绑定分开；设置页读取本地状态，刷新是明确的外部操作。
- 目录记录 schema 和版本/过期状态；连接配置变化使目录失效，刷新失败保留旧快照但不能冒充当前可执行授权。
- OAuth 用户授权与业务操作审批分别判断；授权完成后恢复原任务，不能把“取得 Token”当作批准本次写入。
- 远程工具按需加载，避免一次把所有描述和 schema 注入上下文。
- Token 刷新用数据库租约；歧义网络失败不重放未知写操作，区分安全的连接恢复和工具重试。
- Skills 保存目录包与实际运行环境安装状态分离，升级失败继续提供旧就绪版本；个人变量与公共配置分离。

**需要按 TC Studio 约束改造的部分：**

1. 身份键使用现有 issuer / tenant / subject，再加 connection / version，不能直接照搬空间共享静态凭据。
2. SQLite 保存结构化目录、配置、安装、OAuth 临时状态与租约；完整包用不可变 Blob，活连接留在其所属进程。
3. 强制配置 secret provider 主密钥，持久密钥使用受认证加密；元数据返回 configured 状态，普通导出不含秘密。WeKnora 模型存在“配置 AES key 时加密”的条件分支，本轮未验证其所有启动模式是否强制主密钥，不能据此声称它的所有部署都强制密文。
4. 保留本地权威风险判断，不以远程 `readOnlyHint` 直接降权。WeKnora 的默认风险映射会读取该提示；其工作空间可覆盖风险，TC 继续遵循既有本地门禁。
5. 标准包导入不自动装依赖或执行安装脚本；需要额外运行时的技能先标记不兼容。以后做安装 Agent 时，在单独、已批准的构建隔离域中实施。

源码附录还确认了两个生命周期边界：MCP manager 的连接缓存和关闭属于本进程，不能把一次 `CloseClient` 当作所有 worker 已取消在途请求；
技能卸载的后台任务也不承诺跨进程重启继续执行。TC 需为配置失效建立版本校验，为安装/卸载建立 SQLite 任务、租约和崩溃恢复，
并单独验证双 worker 禁用/删除传播与在途取消。以上是适配要求，不把上游的单进程实现误报为已证实的越权漏洞。

所查后端为 Go/Gin/GORM，前端为 Vue/TDesign，协议层复用 `mark3labs/mcp-go`。
MIT 允许按条件使用和修改，但将内部模块移植成 Python/React 仍需要重做框架适配、身份和存储接入；不是改接口地址即可嵌入。
本轮建议复用其契约、状态模型和回归场景，必要的小段代码单独记录来源，不整体 fork 产品。

**最终实施顺序：**

1. 确立个人扩展库、公共连接模板与 BOT 绑定的身份/版本契约；修正现有脚本技能的验证状态、schema 和手工创建入口。
2. 基于标准解析实现 Skills 上传、按需加载与版本管理，保留现有 Python 技能兼容；首批使用精选来源。
3. 以官方 Python SDK 接入 MCP HTTP、个人认证、目录同步、工具治理、会话内审批/授权恢复；SQLite 完成跨 worker 协调。
4. 根据实际需求补受控 stdio、市场导入适配和更多协议能力。对外 MCP Server、独立网关、更多沙箱运行时分别验收，不成为首期前置依赖。

### 3.5 再次复核后的最终决定（2026-11-13）

**TC Studio 继续采用官方 Python MCP SDK + 标准 Agent Skills + 自有扩展管理层；以 WeKnora 的产品流程和状态模型为主要参考。**
现有 Python/smolagents、React/Vite、完整身份作用域和单机多进程 SQLite 契约继续作为实现基础。
WeKnora 的 Go/Vue 产品不是可直接安装进此 Python 应用的插件；即使整体部署，个人身份、审批和凭据映射仍需产品集成。
不为接外部 MCP 额外部署整套 WeKnora 或网关，也不因此引入 Redis。

本次对用户 URL 的再次在线读取与固定源码复核未发现上游变化；18 个缓存文件重新通过 Git blob SHA 校验，4 个关键文件重新在线下载并一致。
最终业务取舍和后续 E26 的落地状态集中记录在 [API 复核第 6 节](WEKNORA_API_RECHECK.md#6-给-tc-studio-的最终决定与立即后续)，容量机制见 [专项设计](EXTENSION_ADMISSION_DESIGN.md)。
该决定依据当前技术栈、身份和部署契约的适配成本；没有将未运行的 WeKnora/FastMCP 比较表述为性能或安全性胜出。

| 领域 | 最终采用方式 | 必须保持的产品语义 |
|---|---|---|
| MCP 协议 | 正式依赖官方 `mcp==2.3.0`，经内部适配器调用 | 传输连通、目录可读、用户授权、工具获准执行是不同状态；按实际协商版本声明能力 |
| WeKnora | 借鉴服务管理、个人授权、目录同步、单工具策略、Agent 绑定与任务恢复 | 采用概念和可验证的契约；上游空间级服务定义不能替代 TC 的个人连接；许可证允许复用不等于零适配成本 |
| 标准 Skills | 标准 `SKILL.md` + references/assets/scripts，TC 自有解析、安全归档和渐进加载 | 导入、检查、安装、绑定、执行分开；`allowed-tools`、Markdown 指令和来源排名不授予权限 |
| 来源与市场 | 用户上传与编写、管理员固定来源；E31 skills.sh 搜索/固定 GitHub 解析和官方 MCP Registry 搜索/草稿；个人 GitHub/GitLab/ZIP 令牌 | 记录固定 commit/包摘要、目录、许可证；skills.sh 为供应方接口，不是全生态统一官方技能市场；公开读取不证明私有授权兼容 |
| 个人与公共 BOT | 公共 BOT 共享配置/模板，用户安装和连接绑定实际调用身份 | 按 `issuer + tenant_id + subject` 隔离安装、Token、目录和任务；多人可同时使用公共 BOT，各自完成授权和操作审批 |
| 传输与认证 | HTTP 主路径、旧 SSE 兼容、管理员批准的容器 stdio；认证按支持矩阵扩展 | Web 配置中的 stdio 在部署服务器执行，不能解释成访问用户电脑；新增授权方式必须交付存储/刷新/撤销/交互与回归 |
| 存储与协调 | SQLite 保存结构化事实、版本、OAuth state、租约、任务与审计；包保存在不可变 Blob | 共享同一本地数据库和包目录；每个 worker 自管 SDK 对象；未来迁 PostgreSQL 时保留身份/CAS/租约契约，Redis 按通知/队列需求引入 |
| 管理入口 | “我的扩展”统一个人安装/连接，BOT 仅选择引用；部署能力由管理员管理 | 常用连接项使用表单，高级项折叠；保存、授权、测试、同步、启用各表达真实结果，不以 JSON 字段存在冒充完整产品支持 |

#### 现代协议必须补进原规划的差异

再次核对固定版本官方资料后，原来的“补 roots/sampling/elicitation 与订阅”需要按协议年代细化，不能直接照旧回调实现：

1. **现代补充输入使用显式多轮交互。** SDK v2.3.0 的 `2026-07-28` 连接使用 `InputRequiredResult.input_requests + request_state`。
   E24 已在 Tools/Resources/Prompts 使用公开 `client.session.*(..., allow_input_required=True)` 驱动循环，历史模式注册 `elicitation_callback`，共用 SQLite 输入通道和会话表单。
   没有直接依赖高层 `Client.call_tool()` 自动循环：state-only 不触发表单回调，且 `HEADER_MISMATCH` 高层可自动重新列工具/重发；TC 必须在每次续传前复核已批准远端定义和本地权限。
   当前按完整身份/run/版本加密等待和答复、两端校验 schema，支持确认/拒绝/取消，限制轮次/时间，恢复前复核实际 BOT 绑定和凭据；legacy 首次负决议后禁止本 invocation 再创建表单。
   协议续传与“网络故障后重放未知写入”分别处理；用户补充信息不等于批准其他高危操作。[SDK 多轮请求][modern-input]；探针、实现理由和历史快照见 [输入设计与实测](EXTENSION_INPUT_DESIGN.md)。
2. **Roots 与 Sampling 已弃用，兼容需求仍要有明确处理。** 固定规范将 Roots、Sampling、Logging、DCR 列为 Deprecated，
   其中 Roots 建议迁到工具参数/资源 URI，Sampling 建议由应用直接接模型。
   Deprecated 不是当前版本已全部移除；现代连接不再使用独立的服务端反向请求，SDK 可通过多轮请求承接对应输入。
   原规划中需要兼容的能力继续单独实现并验收，但新设计优先使用明确资源范围和宿主模型接口，不以弃用接口数量衡量完整度。
   新 OAuth 接入优先预注册或 CIMD，DCR 保留兼容。[规范弃用清单][modern-deprecated]、[SDK 迁移说明][modern-migration]
3. **订阅按版本实现。** E25 现代目录/资源通知通过 `client.listen(...)` / `subscriptions/listen` 接收，历史订阅按声明能力订阅与退订。
   监听有最长 15 分钟的所属 worker、SQLite 租约、重连/失效、快照核对和退出清理；页面展示实际协议与服务确认范围，不能以 SSE 连通推导订阅全部兑现。
   legacy 每 10 秒 ping、每 30 秒摘要核对只能发现持续变化，不保证瞬态零丢失。服务端数值进度已接入会话活动 UI，并有取消/单轮 generation/终态围栏；不保存远端自由文本。
   不把“客户端到服务端进度被弃用”扩大成所有进度通知都被移除。[SDK 订阅][modern-subscriptions]、[SDK 迁移说明][modern-migration]

此处调整实现方式，不将既定规划中未交付的交互、订阅、认证或运行时任务重新划为完成。

#### 当前实现事实与验收边界

本次重新读取了 `core/extensions/config.py`、`service.py`、`store.py`、`mcp_runtime.py`、`agent_tools.py`、
包/来源与 OAuth/密钥实现，以及 `ExtensionManagerDialog.tsx`；当前环境安装的 SDK 版本确认为 `2.3.0`。
代码中已有个人标准包与 MCP 主链、共享模板、SQLite 完整身份、受控 Python、OAuth 与工具治理。
当前不能宣布“全协议、全认证、任意市场技能均可运行”或“全部工作完成”。

- **E25 历史实施验收：** [实施记录](EXTENSION_IMPLEMENTATION.md) 的 60 个测试模块逐批隔离运行 **974 passed / 2 skipped（261.36s）**；最低 Python 3.11/3.12 的 13 模块各 **234 passed**。五套 TSX **3/55/6/32/33**、TypeScript/Vite、本机双 HTTP worker 与实际浏览器通过。输入交互、监听与数值活动按当前范围可用，390×844 无溢出；旧 E24 的 933 项单列为历史。单次 pytest 全量 diskfull 与 Docker daemon 只读失败保留，旧镜像不能替代新源码验收。
- **SDK 选型探针（历史）：** 同进程合成 `MCPServer` 的 `Resolve(...) + Elicit` 正反例证明未注册能力时工具体 0 次，注册回调后效果仅 1 次；后续 18 个 SDK 断言和 TC 实际 TCP/UI 验收分别记录在输入设计文档。不能把 SDK-only 结果作为产品多 worker 或真实供应商验收。
- **前序验收与当前边界：** E21–E23 的全量 838 项、两种最低解释器各 170 项、镜像双 worker 和技能审查浏览器是历史证据；E18–E20 的显式 Docker stdio 2 项亦不是本批新跑。目录/版本/合成验证及前序配额/保留/任务功能继续有效；合成通过不代表真实业务认证，不自动改写 `not_run`，逻辑配额不是磁盘硬限额，包和数据库仍需同路径成对恢复。
- **E25 当前落地：** 有期限监听、实际确认范围、目录 revision/旧工具失效及数值进度 UI；真实 TCP 与本机双 HTTP worker 的 owner 接管、跨进程输入答复已验证，最终回归与范围见 [实施记录](EXTENSION_IMPLEMENTATION.md)。协议和配额边界、已修缺陷见 [专项设计](EXTENSION_OBSERVATION_DESIGN.md)。
- **E26 当前落地：** 连接级预算、有限等待、退避/熔断及单一恢复探测已接入运行时、API 与同一连接保存界面；20 秒短租约及 3 秒续租，写锁取得后取时，不重放未知写入。本批 20 个相关模块 **342 passed / 2 skipped**、容量/监听真 TSX **14/32**、正式构建与桌面/390×844 浏览器通过，详见 [容量设计](EXTENSION_ADMISSION_DESIGN.md) 和实施记录；E25 数字保留为历史快照，不累计认证 E26。
- **已有能力的后续验收：** 最终新镜像双 worker HTTP 验收；Docker 创建探针在 E28 仍因 daemon overlay2 只读失败。E27 已接机器/私钥 JWT/企业 ID-JAG 与远端 OAuth revoke，见 [认证设计](EXTENSION_AUTH_DESIGN.md)；E28 新增固定 GitLab/ZIP/Ed25519 来源与容器运行时 profile，见 [设计说明](EXTENSION_SOURCE_RUNTIME_DESIGN.md)。E29 已交付按弃用边界约束的 Roots/Sampling：个人配置、URI 元数据、模型双阶段确认和预算，见 [资源权限设计](EXTENSION_CLIENT_RESOURCES_DESIGN.md)。真实供应商及实际容器单独验收；企业自动登录/subject token 刷新和云身份适配已转入 [后续增强规划](EXTENSION_ROADMAP.md)。当前集中 [已有功能收尾](EXTENSION_CLOSEOUT.md)，旧 AgentRun/业务审批仍有进程内通道。
- **用户已明确延后：** Linux 生产隔离/OIDC 验收放最后，多主机/多 Pod 与 PostgreSQL/Redis 部署留待后续阶段。保持当前单机多进程目标，不用延后的环境项目阻塞可独立完成的代码任务。

详细未完成项以 [完整实现核对](EXTENSION_COMPLETION_AUDIT.md) 为清单。上游仅做文档/源码复核，未运行 WeKnora；TC 本地实现与验收单列于实施记录，未触及实际用户数据，未提交或推送。

[modern-input]: https://github.com/modelcontextprotocol/python-sdk/blob/v2.3.0/docs/handlers/multi-round-trip.md#the-client-side
[modern-deprecated]: https://github.com/modelcontextprotocol/modelcontextprotocol/blob/2026-07-28/docs/specification/2026-07-28/deprecated.mdx
[modern-migration]: https://github.com/modelcontextprotocol/python-sdk/blob/v2.3.0/docs/migration.md#server-initiated-sampling-elicitation-and-roots-raise-nobackchannelerror
[modern-subscriptions]: https://github.com/modelcontextprotocol/python-sdk/blob/v2.3.0/docs/client/subscriptions.md

## 4. Skills 候选与复用方式

以下结论来自独立的 [Skills 生态调研](SKILLS_ECOSYSTEM_RESEARCH.md)，其中保存了固定 commit、直接读取的许可证、接口和证据边界。

| 候选 | 已核对内容 | 建议 |
|---|---|---|
| [Agent Skills / skills-ref](https://github.com/agentskills/agentskills/tree/83021e2be457a9b6679148719c1f6074f0ad975e/skills-ref) | Python ≥3.11，Apache-2.0；提供实际解析/校验代码，但 README 明确不用于生产；缺少用户/安装/执行管理 | 采用标准格式并对照校验概念/测试样例；最终使用 TC 自有 StrictYAML 解析与资源边界，未 vendor 或依赖该演示包 |
| [Vercel skills](https://github.com/vercel-labs/skills/tree/v1.8.1) | 1.8.1，MIT，Node ≥22.20；已有公开 `resolveSource` / `installSkills` 等 API，不仅是 CLI | 需要广泛 Git/来源支持时，作为隔离导入 worker 的候选；先导入私有暂存目录，固定 commit、copy 模式并拒绝链接，检查后再发布 |
| [OpenSkills](https://github.com/numman-ali/openskills/tree/v1.5.0) | 1.5.0，Apache-2.0，Node ≥20.6；以 CLI 和本地目录约定为主 | 参考发现、按需读取与目录交互；不把其 shell/宿主目录安装路径直接接到用户输入 |
| [Anthropic Skills](https://github.com/anthropics/skills/tree/2c5958ecac7cee2b583967a2c4981d0f4a75c579) | 内容与模板来源；当前已抽查的 docx/frontend-design 为 Apache-2.0；不同技能有不同依赖 | 首批人工精选目录和兼容样例；逐项记录来源/许可证/固定版本，不把全部技能假定为当前运行时可执行 |

Vercel API 虽有路径、归档和链接防护，仍以本地安装为主要边界：默认选项、Git 环境/子模块、下载重定向、取消和文件锁语义都需适配。
其本地 JSON 锁不是多用户 SQLite 目录，也不提供产品级原子激活。部署前端构建工具并不能证明后端容器已有所需 Node/Git 运行环境。
因此首期可先交付 Python 加载器、上传包和精选来源；是否加入 Node 导入 worker，以来源覆盖收益和维护成本决定。

## 5. 可复用与必须接入的边界

| 部分 | 复用方向 | TC Studio 仍需承担的工作 |
|---|---|---|
| Skills 格式与校验 | 官方规范、参考校验实现和测试样例 | 用户安装/版本/来源、资源边界、兼容性、启用与 BOT 关联 |
| Skills 来源安装 | 借鉴已验证的来源/目录发现实现 | 上传安全、不可变发布、SQLite 事务、许可/升级差异、失败回退 |
| MCP 协议与 OAuth | 官方 SDK 或高层客户端 | 完整身份键、网络规则、Web 授权流程、secret provider、刷新协调 |
| MCP → Agent | 复用适配模型，必要时写小型 Tool 代理 | 工具稳定 ID、参数与结果契约、审批、能力快照、父端 RPC，凭据留在连接管理器 |
| MCP 界面 | 借鉴成熟产品的连接/授权交互 | 适配当前配置保存、个人安装与公共 BOT 模板、错误恢复与操作权限 |
| 发现和验证 | Registry、Inspector、官方 conformance 测试资产 | 发布方/包审查、适用测试选取、单机多 worker/进程回收的产品级回归 |

复用方式优先级：**正式依赖 → 明确来源的小型适配 → 有记录的局部摘取 → 维护 fork**。
只有上游缺少关键接口、且提交上游补丁无法满足实际交付时，才考虑 fork；记录基线、许可证、差异和安全更新责任。

## 6. 原研究阶段的最小技术验证清单

下表保留进入实现前的候选验证建议。当前已采用官方 SDK，并完成其本地隔离验收；FastMCP 未做同等运行比较。
具体通过项目以实施记录为准，不能将原建议中的对照或离线重建要求自动列为已验收。

| 验证项 | 成功标准 |
|---|---|
| 依赖与语言版本 | 在临时项目/容器固定候选版本，验证项目声明的 Python 版本范围；完整锁定、离线/干净重建与依赖检查可重复 |
| Skills 三类样例 | 纯指令、带 references/assets、带现有受控 Python 脚本均可按需加载；安装时不执行代码，不能自动扩大权限 |
| MCP 协议对照 | 官方 SDK 与 FastMCP 对同一现代/历史合成服务完成发现、schema、调用、结果与取消；版本不兼容返回明确错误 |
| 个人认证 | 两个身份连接相同 MCP URL，凭据/回调/配额不串用；重启可恢复持久凭据；OAuth 回调一次消费 |
| 公共 BOT 与两个 worker | 共享定义保持独立授权；两个进程刷新同一凭据不会互相覆盖；锁内不做网络等待 |
| stdio 生命周期 | 只执行批准模板，最小环境，超时/取消/崩溃后清理进程组；SDK 对象与 secret 不进入代码沙箱 |
| 调用治理 | 未授权工具不可调用，未知写操作不会因超时自动重试；工具改 schema/风险后触发重新审核 |
| 失败与体验 | 安装、保存、授权、测试连接语义清楚；坏包、401、失效 token、断流和过期回调有可恢复状态 |

PoC 只解决实现选择与关键边界；通过后将所选包纳入 `pyproject.toml`、`uv.lock`、兼容 requirements 锁和前后端回归。
如果某个 Python 版本或传输不支持，先明确产品契约，不用解析器自动降级掩盖差异。

## 7. 研究结果与后续实施的证据分界

- 已在线核对上述仓库的 release/维护状态、固定版本依赖和主要接口；项目当前锁文件与安装的 smolagents 源码也已读取。
- Skills 的详细来源、CLI 适配与许可证证据见独立调研文档；审查前缺口和当前交付矩阵分别列在支持范围文档中。
- 研究阶段没有运行候选库。后续实施固定官方 `mcp==2.3.0`，实现 SDK 适配、SQLite 管理、Skills 与界面；合成 HTTP/SSE/OAuth、双进程刷新、Docker stdio 和浏览器的通过证据见实施记录。
- WeKnora 仍仅静态核对，没有运行上游服务或测试；真实服务商、Linux/OIDC 生产环境和多机部署验收仍按既定边界另行完成。
- E31 已接 skills.sh 与官方 MCP Registry 发现及个人私有来源令牌，未接任意市场/通用 Git 安装器或对外 MCP Server。E28 固定来源和受控运行时不扩大为任意来源/命令；E27 机器/企业手工授权不代表云身份专用适配器或自动企业登录。E25 监听不扩大为无限长连接、全网络无丢失或跨 worker 共享 SDK 对象。

## 8. 主要一手来源

- 官方 SDK：[release](https://github.com/modelcontextprotocol/python-sdk/releases/tag/v2.3.0)、[README](https://github.com/modelcontextprotocol/python-sdk/blob/v2.3.0/README.md)、[依赖声明](https://github.com/modelcontextprotocol/python-sdk/blob/v2.3.0/pyproject.toml)、[OAuth 接入](https://github.com/modelcontextprotocol/python-sdk/blob/v2.3.0/docs/client/oauth-clients.md)、[LICENSE](https://github.com/modelcontextprotocol/python-sdk/blob/v2.3.0/LICENSE)。
- FastMCP：[release](https://github.com/PrefectHQ/fastmcp/releases/tag/v4.1.8)、[客户端包](https://github.com/PrefectHQ/fastmcp/blob/v4.1.8/docs/clients/client-only-package.mdx)、[客户端协议模式](https://github.com/PrefectHQ/fastmcp/blob/v4.1.8/docs/clients/client.mdx)、[OAuth](https://github.com/PrefectHQ/fastmcp/blob/v4.1.8/docs/clients/auth/oauth.mdx)、[slim 包依赖](https://github.com/PrefectHQ/fastmcp/blob/v4.1.8/fastmcp_slim/pyproject.toml)、[LICENSE](https://github.com/PrefectHQ/fastmcp/blob/v4.1.8/LICENSE)。
- smolagents：[1.26.0 ToolCollection](https://github.com/huggingface/smolagents/blob/v1.26.0/src/smolagents/tools.py)、[MCPClient](https://github.com/huggingface/smolagents/blob/v1.26.0/src/smolagents/mcp_client.py)。
- MCPAdapt：[依赖声明](https://github.com/grll/mcpadapt/blob/v0.1.20/pyproject.toml)、[连接与初始化源码](https://github.com/grll/mcpadapt/blob/v0.1.20/src/mcpadapt/core.py)。
- ContextForge：[README / 部署矩阵](https://github.com/IBM/mcp-context-forge/blob/v1.1.1/README.md)、[包声明](https://github.com/IBM/mcp-context-forge/blob/v1.1.1/pyproject.toml)。
- WeKnora：[API 文档](https://weknora.weixin.qq.com/docs/04-api/02-api-agent-mcp)、[LICENSE](https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/LICENSE)、[后端依赖](https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/go.mod)、[前端依赖](https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/frontend/package.json)。
- WeKnora MCP 证据：[传输/现代协议探测/重试边界](https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/internal/mcp/client.go#L84)、[OAuth 注册与 PKCE](https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/internal/mcp/oauth_manager.go#L102)、[state 存储与单次消费](https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/internal/mcp/oauth_state.go#L38)、[Token 刷新租约](https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/internal/mcp/oauth_lifecycle.go#L146)、[凭据 DTO](https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/internal/handler/dto/mcp.go#L21)、[加密模型条件](https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/internal/types/mcp_oauth.go#L131)、[风险映射](https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/internal/agent/approval/mcp_risk.go#L20)。
- WeKnora 回归场景（本轮只读、未执行）：[协议探测/协商](https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/internal/mcp/client_protocol_test.go)、[歧义执行不重试](https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/internal/agent/tools/mcp_call_retry_test.go)。
- LibreChat：[MCP 配置与个人变量](https://www.librechat.ai/docs/configuration/librechat_yaml/object_structure/mcp_servers)、[源码基线](https://github.com/LibreChat-AI/LibreChat/tree/2e6b23cb08b99b2b682ad83d92148c64e40e53f7)、[LICENSE](https://github.com/LibreChat-AI/LibreChat/blob/2e6b23cb08b99b2b682ad83d92148c64e40e53f7/LICENSE)。
- Inspector：[固定版本 LICENSE](https://github.com/modelcontextprotocol/inspector/blob/2.15.0/LICENSE)。Registry：[固定版本 LICENSE](https://github.com/modelcontextprotocol/registry/blob/v1.8.9/LICENSE)。

在线文档会随上游变化；实际实施以固定依赖、源码和本项目互操作测试结果为准。
