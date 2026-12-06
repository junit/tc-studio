> 历史归档：本文保存 2026-11-17 技能形态切换之前的调查和分阶段记录，其中旧名称、兼容策略及直接安装流程已被 [ADR-0004](adr/0004-script-skills-and-skill-packages.md) 替代。当前支持范围见 [使用指南](SKILLS_AND_MCP_SUPPORT.md)。

# Skills 与 MCP：当前支持范围及扩展方案

E44 更新（2026-11-15）：标准公开 npm / wheel-only PyPI 包已有通用自动构建器。发现结果一次添加，或直接填写包名与版本，后台锁依赖、受限 Docker 构建并创建个人连接，支持取消、重试和关页恢复；用户仍需连接、选择工具。共享本机 SQLite 协调多进程，不引 Redis；特殊系统依赖、私有包、持久文件和命令 JSON 导入仍另行适配。当前实现、部署要求和实测边界以 [自动构建说明](MCP_AUTOMATIC_BUILD_DESIGN.md) 与 [最新收尾记录](EXTENSION_CLOSEOUT.md) 为准，下面早期阶段的 Docker 未验状态保留为历史记录。

E35 更新（2026-11-14）：扩展管理以模型设置统一视觉，按“技能 / MCP”两个 TAB 聚合各自“我的 / 发现”。仓库与私有来源、管理员启动模板、容量、诊断收入“更多”；删除独立导入记录页，未完成导入在我的技能内恢复/取消。完善开源 CodeMirror 的正式语言、搜索替换及只读代码浏览，产品文案统一“智能体”。完整规则见 [交互约定](EXTENSION_UI_CONTRACT.md)，必要性/证伪见 [E35 复审](EXTENSION_PRODUCT_REFINEMENT.md)，网络配置见 [E34 记录](EXTENSION_INFORMATION_ARCHITECTURE.md)。这不增加运行权限；查看版本不切换个人安装。

更新日期：2026-11-13。审查前基线：`a9e8580`；实施状态指当前工作区，尚未提交。

**当前已实现个人标准技能包与 MCP 客户端：标准包检查/安装/版本管理、个人连接与共享模板、OAuth、工具治理及 BOT 绑定。既有 Python 脚本技能保留兼容，Bash/Node/CLI 可按部署固定的容器 profile 执行。**
本轮不提供对外 MCP Server，也不承诺所有生态技能都能运行。E28 的新增来源与容器边界见 [设计说明](EXTENSION_SOURCE_RUNTIME_DESIGN.md)；下面的“审查前基线”保留原始证据，实际验收以 [实施记录](EXTENSION_IMPLEMENTATION.md) 为准。
开发助手宿主提供的 Skills/MCP 工具不属于 TC Studio 产品功能。

开源复用的候选、许可证、兼容边界和实施前验证见 [Skills / MCP 开源复用调研与选型建议](EXTENSION_OPEN_SOURCE_SELECTION.md)。
已补充 WeKnora 专项核对；最终采用官方 Python SDK 接协议、以 WeKnora 为主要产品流程参考、Skills 按官方格式使用 TC 自有 StrictYAML 解析并保持现有运行时边界。
再次复核的明确取舍与当前未完成项见 [最终决定](EXTENSION_OPEN_SOURCE_SELECTION.md#35-再次复核后的最终决定2026-11-13)，上游依据见 [WeKnora API 复核](WEKNORA_API_RECHECK.md)。E24 已接入现代 `InputRequiredResult` 显式多轮与历史 elicitation、会话表单和加密 SQLite 等待；E25 增加有期限的监听、目录失效和数值进度/取消，详见 [观察与进度设计](EXTENSION_OBSERVATION_DESIGN.md)。E29 已接个人显式启用的 Roots/Sampling 兼容：只共享工作区 URI，纯文本模型输入/结果分别确认，见 [资源权限设计](EXTENSION_CLIENT_RESOURCES_DESIGN.md)。本机真实 TCP、双 HTTP worker 与浏览器证据单列于实施记录；最终 Docker 新镜像仍待环境恢复。
协议层已固定 `mcp==2.3.0` 并更新锁文件。部署和个人操作步骤见 [扩展运行说明](EXTENSION_OPERATIONS.md)。
E26 已把连接/本人/全站容量、有限等待、启动窗口、退避/熔断和单一恢复探测接入运行时与管理界面，见 [容量设计](EXTENSION_ADMISSION_DESIGN.md)。20 秒短租约及 3 秒续租支持单机 worker 失联回收，不重放未知写入；本机证据与 Docker 只读失败分开记录。

## 当前交付边界

| 范围 | 当前实现 | 明确边界 |
|---|---|---|
| 旧 Python 技能 | 手工创建、不可变历史/回退、版本/契约差异、强校验、合成验证与可取消记录 | 完整性、合成用例、真实业务认证和来源信任分别表达；合成通过不自动更改业务 `not_run` |
| 标准 Skills | SKILL.md、ZIP/目录/多文件、资料/二进制 assets、安装/升级/回退/导出、版本差异、BOT 个人绑定；Python 及部署 profile 内的容器脚本均可登记/执行/取消合成验证并查看个人历史 | 不自动执行安装钩子或装依赖；容器每次确认，固定镜像/命令/无网/资源上限；合成测试文件不发布，不代表业务已验，真实 Docker 仍待验 |
| 来源 | ZIP、目录/多文件、手工编写、管理员固定 GitHub/GitLab/ZIP/Ed25519；skills.sh / 官方 MCP Registry 搜索；个人私有来源令牌 | 发现结果直接安装／添加；固定 GitHub 校验在后台，标准公开 npm / PyPI 可自动构建，特殊 stdio 包继续匹配管理员固定环境。见 [当前发现契约](EXTENSION_DISCOVERY_INSTALL.md)；共享来源不含秘密，无任意宿主 Git/uvx/npx/用户电脑进程 |
| MCP | 官方 SDK 的自动/现代与历史 HTTP、旧 SSE、批准模板或自动构建产物的 stdio；目录分页、工具、资源/模板、提示与参数补全 | 普通操作独立客户端；监听使用有期限的独占 owner。无跨请求连接池或跨进程共享 SDK 对象，程序状态不保证跨调用持久化；可选扩展按实际范围声明 |
| MCP 用户输入 | Tools/Resources/Prompts 的现代补充输入和历史 elicitation；受限表单/HTTPS 主动链接，确认/拒绝/取消，完整身份/run/版本绑定、短期加密和原 owner 一次消费 | 90 秒单题、180 秒整次、4 轮/8 题；不自动填默认值、不收集凭据、不以表单代替操作审批。owner 崩溃不自动重放；E24 Docker 输入链尚未验收 |
| MCP 监听与进度 | modern listen / legacy 能力订阅、实际确认范围、摘要重取、目录 revision / 旧工具失效；Tools/Resources/Prompts 数值进度及取消 UI | 每连接一个、每人 2 / 全局 16、一次 15 分钟、最多 8 个明确资源；legacy 10 秒 ping / 30 秒核对不能保证瞬态零丢失。进度不存远端自由文本，不自动重放调用；Docker 新镜像、真实代理断线仍未验 |
| MCP 容量与故障恢复 | 连接预算、SQLite 全站 32 活动/64 等待、本人 4/8、每连接 FIFO、启动窗口、退避/熔断与唯一探测、容量 API/状态界面 | 20 秒租约/3 秒续租、锁后取时、取消/撤权零重放；原远端效果不能由本地回收撤销。只返回本人计数，按 saved version 读取，不覆盖草稿；不要求 Redis，不外推为跨机队列 |
| 认证 | 无认证、Bearer、API Key、自定义头；个人 OAuth/PKCE、预注册、DCR、CIMD；机器 Client Credentials Basic/Post、私钥 JWT；企业两步 ID-JAG；显式远端撤销 | [E27 设计与验收](EXTENSION_AUTH_DESIGN.md)；固定 issuer、完整身份与 SQLite 租约。企业 subject token 独立输入，到期手工更新；不自动转发 TC 登录，真实提供商仍需逐项互操作 |
| 权限 | 新工具默认拒绝；本地 schema 摘要/风险/逐次审批；公共模板转个人连接；调用前及在途撤销检查 | 远端 readOnlyHint 不直接授予权限；授权成功不代表批准写操作；超时不自动重放未知写入 |
| 存储 | 现有 SQLite 中的扩展事实表、版本、安装、完整身份、目录、加密秘密、OAuth state、租约、任务和审计；个人/部署逻辑配额、有界保留清理 | 包与源码仍使用不可变文件；活 SDK 对象留在宿主进程；配额不等于 SQLite/WAL 或全站磁盘硬限额，当前不需要 Redis |
| UI | 技能 / MCP 两个 TAB，市场直接安装／添加、包自动准备进度／重试／取消、统一连接／工具保存、CodeMirror 多文件浏览、个人智能体关联与可选诊断 | 上传/私有来源导入及恢复不自动安装或绑定；市场“安装”建立个人安装但不绑定。MCP 已添加不等于已授权工具；JSON 每次一个远程服务，命令型配置使用结构化包表单或专用固定模板 |

以下目标章节同时包含已采纳设计与后续范围，不应当作所有可选功能的通过清单。
本期逐项交付见 [交付核对](EXTENSION_COMPLETION_AUDIT.md)，当前集中 [功能收尾](EXTENSION_CLOSEOUT.md)。企业授权自动登录与续期、云工作负载身份适配已按用户决定转为 [后续增强](EXTENSION_ROADMAP.md)，不属于 Skills 格式或所有 MCP 连接的必需条件。首期通过状态不外推到未验环境。

## 1. 审查前基线：当时实际支持什么

| 能力 | 基线支持程度 | 当时的实现证据与限制 |
|---|---|---|
| 智能体自主保存技能 | 已实现 | `engine.py:2171` 注入名称/描述/入参说明，并提示模型调用 `save_skill`。保存是否发生由模型决策，不保证每次执行后自动生成 |
| 用户自行创建技能 | API 已实现 | `POST /api/agent/bots/{bot_id}/skills` 接收名称、描述、Python 代码与入参说明；保存无需先执行成功 |
| 用户技能管理 | 部分实现 | UI 可查看源码、删除、要求智能体运行；存在保存弹窗代码，但 `setIsSaveSkillModalOpen` 没有打开为 `true` 的入口，不能算可用的手工创建/导入入口 |
| 用户上传目录/ZIP 技能包 | 未实现 | 附件上传不是技能安装；没有安装接口、技能包解包器或安装状态机 |
| 标准 `SKILL.md` | 未实现 | 没有 frontmatter 解析、目录发现、正文激活、资源引用或标准包导入导出 |
| 技能市场/仓库安装与更新 | 未实现 | 没有来源管理、固定 revision、版本升级/回退、来源与许可证记录 |
| 技能持久化 | 已实现 | SQLite 存元数据、作用域、源码 URI 和 SHA-256；源码保存在用户隔离目录的不可变 `s_<sha256>.py` 文件中 |
| 技能业务测试认证 | 未实现 | `integrity_status=verified` 只表示源码哈希完整，不表示业务正确、执行成功或发布方可信 |
| 入参校验 | 部分实现 | 运行参数必须为对象；`input_schema` 当前是说明字段，没有对其中的 `required`、类型等执行 JSON Schema 校验 |
| 同名技能版本历史 | 未实现 | 同一作用域同名保存覆盖当前元数据指针；不可变源码用于完整性和原子发布，不是可回退的产品版本管理 |
| 公共 BOT 中的个人技能隔离 | 已实现 | 同一公共 BOT 按 `issuer + tenant_id + subject` 解析资源作用域；SQL 条件包含 BOT 和完整身份维度 |
| 执行权限与高危调用门禁 | 已实现 | 保存个人技能与执行分离；执行要求 operator，云高危操作继续经过确认。手工运行接口没有交互审批时默认拒绝未精确确认的高危操作 |
| Python 执行能力扩展 | 受控、非任意扩展 | 固定模块/属性策略、AST 预检、RPC 能力绑定、25 秒可终止 worker；不能通过上传脚本自行安装 pip/npm 依赖、开放 shell 或注册新能力 |
| MCP 配置、连接和工具调用 | 未实现 | 核心/API/UI 无 MCP 实现，项目依赖未声明 MCP SDK，也没有 MCP 连接表、配置接口或授权回调 |
| 向外提供 TC Studio MCP Server | 未实现 | FastAPI REST API 和会话 SSE 不是 MCP 服务端；需要独立适配，和本次讨论的 MCP Client 接入分别规划 |

主要调用链：

```text
自主沉淀：模型 → SaveSkillTool.forward → AST 预检 → BotManager.save_skill
手工保存：POST /bots/{bot_id}/skills → BOT 访问校验 → AST 预检 → 同一存储实现
持久化：用户隔离源码文件先完整发布 → SQLite 更新元数据及哈希
使用：技能目录注入提示词 → 模型 run_skill → operator/能力/哈希/AST 校验
    → 独立 Python worker → 父端 RPC 能力代理 → 原有云 API 门禁
UI 运行：点击“运行” → 发出“请运行技能 <name>”聊天消息 → 由模型调度
```

对应代码：

- [SkillItem 数据结构](../core/agent/models.py#L33)、[API 保存负载](../apis/agent.py#L813)、[技能 CRUD/运行](../apis/agent.py#L2613)。
- [SaveSkillTool](../core/agent/tools.py#L563)、[RunSkillTool](../core/agent/tools.py#L977)、[worker](../core/agent/tools.py#L918)。
- [技能存储](../core/agent/bot_manager.py#L1733)、[完整性校验](../core/agent/bot_manager.py#L1860)、[保存事务边界](../core/agent/bot_manager.py#L1890)。
- [个人作用域](../core/agent/bot_manager.py#L313)、[SQLite 查询](../core/persistence.py#L2575)、[技能 UI](../web/src/components/panels/agent/drawer/AgentSkillsTab.tsx#L13)。

### 基线已实测的语义缺口（本轮修复前）

1. 通过 `SaveSkillTool` 保存 `def execute(): return 1 / 0`：保存成功，完整性为 `verified`，首次运行返回 `ZeroDivisionError`。
2. 通过现有 API 保存带 `required: [region]` 的 `input_schema`，执行接收 `**kwargs` 的脚本并传 `{}`：执行成功，没有必填项校验。
3. 路由枚举包含技能 CRUD 与 `/run`，没有 MCP 路由；依赖声明没有 MCP SDK。

这些是功能与语义边界的证据，不把它们夸大为已证明可越权或可逃逸。模块白名单、哈希、身份作用域与高危门禁已有防御，不能因缺少技能市场就判定全部失效。

## 2. 三类扩展分别管理

| 类型 | 表达什么 | 应有执行方式 |
|---|---|---|
| TC Studio Python 脚本技能 | 一个可复用的受控业务脚本 | 保留现有 `run_skill` 兼容路径，可逐步增加输入契约、验证记录和版本 |
| Agent Skills 标准技能包 | `SKILL.md` 指令、参考资料、模板及可选脚本 | 先发现目录和描述，按需加载正文/资源，再通过已授权运行时执行需要的部分 |
| MCP 连接 | 外部服务提供的工具、资源、提示模板与协议能力 | 服务端连接管理器处理协议、凭据和生命周期，Agent 只获得受控调用接口 |

标准技能不是一个 `execute()` 函数，也不是必须有可执行脚本；MCP 不是技能包。
技能可以说明如何使用某个 MCP，但安装技能不能替用户创建、授权或授予 MCP 连接。
官方另有 Beta 阶段的 **Skills over MCP** 扩展，通过 MCP resources 发现技能指令和读取支持文件；
它可成为未来的一种技能来源，需要单独实现与启用，不能据此认为装上 MCP SDK 就有技能包安装能力。
现有能力目录管理受信任应用代码提供的能力，它是接入的策略基础，不是动态插件安装系统。

## 3. Agent Skills 的目标范围（Proposed）

以 [Agent Skills 规范](https://agentskills.io/specification) 和 [客户端接入指引](https://agentskills.io/client-implementation/adding-skills-support) 为格式和加载依据：

```text
skill-name/
  SKILL.md              # YAML frontmatter + Markdown 指令
  scripts/              # 可选脚本
  references/           # 可选参考文档
  assets/               # 可选模板、静态资料
```

- 解析并校验必需的 `name`、`description`，保留 `license`、`compatibility`、`metadata` 等标准字段。未知扩展字段不直接执行。
- 名称符合标准并与目录一致；使用独立安装 ID，不复用当前“非字母数字统一改下划线”的脚本命名规则，以免 `a-b` 与 `a_b` 被合并。
- `allowed-tools` 为实验字段。解析和展示不等于授权，不能绕过产品的角色、能力开关、域名批准和高危确认。
- 采用渐进加载：开始仅提供可用技能的描述；用户明确选择或模型匹配后加载正文；参考资料和脚本按需读取，避免所有正文挤进系统提示词。
- 支持本地目录包/ZIP 上传、手工创建、受配置的 Git/市场来源；Git 固定到 commit，包固定到摘要。安装时展示来源、版本、许可证、请求能力和运行时兼容性。
- 技能规范没有定义一个全生态统一的“官方市场 API”。按发布方/组织来源接入目录，预留供应方适配器；不能把“市场收录”当作可信认证。
- 安装分为上传、检查、确认、启用；安装过程不运行脚本、不自动装依赖、不执行安装钩子。解包拒绝路径逃逸、链接、设备文件、重名覆盖和压缩炸弹。
- Python、Bash、Node、外部 CLI 等按部署的运行时能力分别判断。格式可导入但运行时不支持时，应明确标记不可用及缺少项，不能宣称所有生态技能均可运行。
- 模型自主沉淀保留为个人脚本技能；可生成标准包草稿，但发布共享技能、升级来源和扩大执行权限需要显式操作。
- 将 `integrity_status`、业务验证状态、来源信任状态分开；验证记录关联代码摘要、运行时版本、合成用例结果与时间。同名更新保留版本，可查看差异、回退。
- 对旧 `input_schema` 的说明字典保持兼容；新增显式的 schema 格式版本，标准 JSON Schema 经过校验后才标记为契约，执行前强校验。不把旧说明字典误当成强约束。

## 4. MCP 的目标范围（Proposed）

### 4.1 传输与协议版本

“支持所有传输”应具体到标准绑定、兼容版本及自定义扩展，不能只罗列几个 UI 选项。
本次已核对官方 `2026-07-28` 修订的 [传输](https://modelcontextprotocol.io/specification/2026-07-28/basic/transports) 与 [版本规则](https://modelcontextprotocol.io/specification/2026-07-28/basic/versioning)。

| 类型 | 建议支持范围 | 配置/实现要求 |
|---|---|---|
| stdio | 标准支持目标 | 命令、参数数组、批准的工作目录、凭据引用、受限环境变量、启动/调用超时；stdout 只承载协议、stderr 日志脱敏 |
| Streamable HTTP | 标准支持目标 | MCP URL、受控 headers、JSON/SSE 响应、连接/调用/流超时、TLS、取消与错误恢复 |
| 旧 HTTP+SSE | 显式兼容目标 | 仅用于历史服务；已弃用。兼容连接/端点发现，但现代鉴权错误或版本错误不能触发不受控降级 |
| WebSocket、裸 TCP、Unix Socket | 可插拔自定义扩展 | 不是另外三种所有客户端必须实现的标准绑定；未实现时明确提示不支持，不用标准 HTTP SSE 模拟 |

两个版本时代必须分开实现和测试：

- `2025-11-25` 等历史版本使用 `initialize`、能力协商，HTTP 可能包含会话 ID、GET 通知流、DELETE 结束和断流恢复。
- `2026-07-28` 使用每请求版本/客户端元数据，标准 HTTP 请求无上述连接会话语义；服务发现为 `server/discover`，历史版请求回退遵循官方规则。
- 初期可以明确声明仅支持验证过的版本集合；选用并锁定 SDK 后执行互操作测试，不能只因 SDK 有 MCP 类就标记支持最新版。

**服务端产品的 stdio 命令运行在部署 TC Studio 的机器/隔离容器中，不是用户浏览器所在电脑。**
普通用户不得直接在 Web 表单中把任意 `npx`/`uvx`/shell 命令变为宿主机进程；
管理员部署并批准可执行模板及固定包版本，用户选择实例并提供个人参数。
若未来需要连接用户电脑上的本地 MCP，另做受控桌面桥接/本地连接器，不把浏览器当作能启动本地进程。

### 4.2 认证范围

依据 [MCP Authorization](https://modelcontextprotocol.io/specification/2026-07-28/basic/authorization)；MCP 出站认证与 TC Studio 用户登录/OIDC 是两个独立边界。
现阶段暂缓生产 OIDC 验收，不影响在本地合成 OAuth 服务中验证 MCP 的出站授权实现。

| 方式 | 目标行为 |
|---|---|
| 无认证 | 服务明确允许时使用，不在 401 后静默当作免认证重试 |
| 静态 Bearer / API Key / 自定义头 | 产品兼容方式；密钥以 secret 引用保存，限制可设置的头，不允许覆盖协议保留头或通过工具参数替换 Authorization |
| OAuth 2.1 授权码 + PKCE | 受保护资源元数据与授权服务发现、state/PKCE S256、redirect URI 校验、scope/resource 绑定、token 刷新、重新授权、撤销/断开 |
| OAuth 客户端注册 | 支持预注册 client ID；按修订支持 Client ID Metadata Documents；DCR 只为旧服务兼容，不能把它当作新版唯一方案 |
| OAuth 客户端认证 | 区分公开客户端和保密客户端；按授权服务元数据实现批准的方法，记录支持矩阵，不把用户登录密码当作 MCP Token |
| OAuth Client Credentials / 企业管理授权 / 其他机器身份 | E27 已接官方 Client Credentials / 私钥 JWT 和企业 ID-JAG provider，TC 补 IdP RFC 8693 交换、固定 issuer、凭据界面和撤销。两种密钥认证及两种签名算法有 TCP 证据；无自动 IdP 登录/subject token 刷新、云工作负载身份专用适配器。不得将服务账号权限当用户个人资源权限 |
| stdio 凭据 | 按进程注入必要环境变量或受控 secret 文件；不套用 HTTP OAuth 流程，不继承 TC Studio 全部环境和全局云密钥 |
| mTLS / 企业 CA / 网络代理 | 作为传输安全及部署选项；证书与私钥受 secret 管理，保持证书校验，不提供无约束的“关闭 TLS 校验”生产选项 |

凭据属于明确的连接、目标资源与身份。公共 BOT 共享连接模板时，个人授权仍按用户保存，不能共享 token、
OAuth state、刷新锁、旧协议会话或订阅。不得把 TC Studio 自己的登录 token 原样转发给任意 MCP 服务。

### 4.3 不能只实现 tools/list 和 tools/call

至少分别列出下列互操作结果，只有真正实现和测试的功能才对服务端宣告支持：

- 工具发现/分页、输入和输出 schema、结构化/文本/图像等结果、有界结果大小、错误与取消。
- Resources 列出/模板/读取及已支持版本中的订阅；Prompts 列出/获取、参数补全。现代订阅按 `subscriptions/listen` 承接，历史订阅使用对应版本路径。
- 版本相关的日志、进度、工具清单变化、任务取消与超时；不把连接成功等同于所有工具可执行。
- 现代 `InputRequiredResult` 补充输入与历史 elicitation 回调分别验收，提供显式确认/拒绝/取消及轮次/时限；不能从模型文本中自动填密钥。Roots、sampling 兼容需求分别设策略，按规范弃用方向优先改为明确资源参数/URI 与宿主模型接口；Roots 不授予文件系统权限，模型调用另设预算。
- Tasks、MCP Apps、Skills over MCP 等可选扩展单独记录能力、修订和界面支持，默认不启用；没有前端渲染/交互实现就不宣告支持 MCP Apps，不直接执行第三方 HTML。
- 远端 `readOnlyHint` 等注解只是提示。工具权限、风险分类和用户确认由本地策略决定；未知且可能写入的工具不得按只读放行。

网络策略覆盖 MCP 主地址、OAuth 元数据/授权服务/token 地址、旧 SSE 发现端点及重连目标；不能只检查初始 URL。
公网地址按 SSRF/DNS 重绑定策略验证；企业私网目标通过管理员批准的连接模板/网络范围开放。
现有 `read_web_page` 专为免凭据 HTTPS 文本读取设计，不能原样拿来传输带认证和长连接的 MCP。

### 4.4 高级设置应有可验证行为

| 分类 | 需要的设置或约束 |
|---|---|
| 生命周期 | 自动连接、启动/连接/单次调用/流读取/总时限、空闲回收、进程组终止、连接状态与可读错误 |
| 容量 | 用户/连接/全局并发、队列、请求/响应大小、分页上限、工具数量/上下文预算 |
| 容错 | 有界重连、退避/熔断；断线与超时不自动重试未知写操作；只有明确幂等且符合策略的调用才允许重试 |
| 工具治理 | 远端工具稳定 ID 与本地命名空间、允许/禁用清单、风险与确认、BOT 绑定、版本变化审查 |
| 网络与凭据 | TLS CA/mTLS、批准的代理、secret 引用、OAuth 状态/刷新/撤销、日志与导出脱敏 |
| stdio 专属 | 批准模板、固定依赖摘要、参数数组、最小 env、只读根目录与可写临时目录、CPU/内存/进程/文件句柄限制 |
| 测试 | 保存与“测试连接”分开；明确测试草稿还是已保存版本，连接测试不运行有副作用工具 |

UI 采用“我的扩展 → 技能 / MCP”：来源安装、个人连接、授权状态、兼容性和关联 BOT。
平台能力开关仍由管理员管理，普通用户的个人安装/授权有独立管理入口；
配置表单保存持久化修改，OAuth 授权/撤销属于显式动作，不伪装成同一个可回滚保存事务。

## 5. 存储、隔离与单机多进程方案（Proposed）

不因新增 Skills/MCP 强制引入 Redis。继续使用 SQLite 存结构化元数据，文件/Blob 存不可变技能包与资源；
运行中的 SDK 对象、管道和网络连接仍在所属进程内存，不尝试序列化进 SQLite。

| 数据 | 建议持久层与关键字段 |
|---|---|
| 技能定义/版本 | `extension_packages`、`extension_versions`：类型、来源、固定 revision/digest、manifest、兼容性、许可证、状态 |
| 用户安装与授权 | `user_extension_installs`：issuer、tenant、subject、安装 ID、版本、启用状态；权限不由包本身决定 |
| BOT 关联 | `bot_extension_bindings`：公共配置模板/个人关联分别建模，明确优先级，不靠名字覆盖 |
| MCP 定义/连接 | `mcp_server_definitions`、`mcp_connections`：模板、传输、非敏感参数、owner、版本、secret 引用 |
| OAuth 与密钥 | 独立 secret provider；受认证加密的持久 secret/refresh token 可存 SQLite，主密钥不与数据库同存，支持轮换；OAuth state/PKCE 有期限且一次消费 |
| 工具目录/权限 | `mcp_tool_catalog`、`mcp_tool_grants`：connection ID、远端名称、schema 摘要、目录版本、风险与允许范围 |
| 运行协调 | `extension_leases`、`extension_call_audit`：身份、进程/连接 owner、generation、租约/预算/刷新互斥、状态与脱敏结果摘要 |

上表是规划时的逻辑名称，不能作为当前物理表清单。实际已实现 `extension_assets / versions / installs / bindings / bot_templates / secrets / catalogs / tool_policies / oauth_states / leases / jobs / audit`，并加入用量与包记账表，见实施记录及 `core/extensions/store.py / quotas.py`。
当前只使用 `bot_script_skills` 与 `bot_script_skill_versions`。旧表不再读取，研发期清理旧数据库后按当前 schema 初始化。数据库与包根目录仍要求成对且同绝对路径恢复，尚无跨路径 rebind 工具。

单机多进程必须明确连接所有权：

1. 初期可采用运行进程持有自己的 MCP 会话/stdio 子进程，SDK 实例绝不跨 fork/thread 随意共享；全局配额、OAuth 刷新互斥与临时授权状态通过 SQLite 协调。
2. 当前有期限监听通过 SQLite 租约保证同一完整身份/连接只有一个 owner；其他 worker 读取持久状态并可提交停止意图，owner 失联后可接管并重取快照。以后需要复用跨请求本地进程或更长连接时，可增加受鉴权的单机 IPC 管理进程；不得依靠 Web worker 的全局 dict 假装全局唯一。
3. 租约使用 owner/generation 与过期续租，刷新后写入需校验持有者；崩溃回收处理旧进程和租约，SQLite 锁内不等待网络请求。
4. 连接复用键至少包含完整身份、连接 ID、配置/凭据版本；历史协议 session 不跨用户共用。新版无 HTTP 会话也仍需隔离凭据、配额和工具授权。
5. 任务启动固定扩展版本与授权快照；停用立即阻止新任务和新授权，撤销凭据/安全停用可终止运行任务；普通升级不静默替换运行中的版本。
6. 安装/升级先发布完整不可变 Blob，再事务更新元数据；未完成安装不对 Agent 可见。删除先停用，引用释放后清理文件。

以后迁 PostgreSQL 时替换存储实现，Redis 可承担分布式限流/临时协调，但不存活的进程句柄、不替代连接管理进程，
也不把 Redis 是否存在作为当前单机扩展的前提。

## 6. 建议实施顺序与验收门槛

1. **先修正现有技能产品契约**：区分哈希完整/业务验证；新增明确的用户创建编辑入口；保留旧 schema 说明并为新契约增加强校验；增加来源、验证记录与版本。
2. **再交付标准 Skills 最小闭环**：SKILL.md + 资源只读加载、本地上传、用户安装库和 BOT 关联；Python 脚本使用受控运行时；不支持的运行时明确阻断。
3. **交付 MCP 最小闭环**：先远程 Streamable HTTP + 明确版本集合，免认证/secret header/个人 OAuth、工具治理与单机跨 worker 状态；同时设计 stdio 容器模板接口。
4. **补齐兼容与协议功能**：受控 stdio、旧 SSE、resources/prompts、受控 roots/sampling/elicitation、先进扩展及企业认证；每一项通过矩阵后再宣告支持。
5. **最后接市场来源与更多运行时**：E28 已交付 GitLab/固定 ZIP 与部署 profile，E29 补受限 Roots/Sampling，E30 接 [非 Python 验证](EXTENSION_VALIDATION_DESIGN.md)，E31 接 [两个市场目录和个人私有来源](EXTENSION_MARKETPLACE_DESIGN.md)。沿用 SQLite 和当前权限，不自动安装或执行；当前转入收尾，企业自动续期/专用云身份记入后续增强规划，最终新镜像另行验收，Linux/OIDC 生产最后。

| 自动化测试组 | 必须断言的结果 |
|---|---|
| Skills 格式/加载 | frontmatter 缺失/损坏/超限、合法未知字段、目录名称、按需加载、重复激活不扩张上下文 |
| Skills 安装 | ZIP 路径/链接/重复成员/压缩炸弹拒绝；摘要错误、SQL 失败、进程崩溃无半安装；安装不执行代码 |
| Skills 契约 | 旧说明兼容、新 JSON Schema 必填/类型拒绝；保存成功不冒充业务测试通过；验证记录绑定代码摘要 |
| 版本与身份 | 同名跨用户/issuer/tenant/BOT 不串用，升级/回退/删除不破坏运行任务，公共模板不共享个人授权 |
| MCP 版本/传输 | 验证过的现代/历史服务互通；JSON/SSE、取消、分页、旧 session 恢复按版本处理；现代错误不误降级 |
| MCP 认证 | 无认证、静态凭据、OAuth discovery/state/PKCE/resource/scope、token 过期/刷新/撤销、跨 worker 单次消费和刷新竞态 |
| MCP 执行安全 | 工具名冲突、远端误标只读、输出超限、提示注入不自授权；写调用超时不自动重试；秘密不进入提示词/日志/导出 |
| stdio/网络 | 最小环境、批准命令/目录、子进程组回收、超时/CPU/内存限制；MCP/OAuth/SSE 各目标均过网络规则 |
| UI 与生命周期 | 保存、授权、测试语义明确；取消/切换身份丢弃迟到响应；配置冲突、失效凭据、安装回退可恢复 |

### 审查前基线的检查证据

- 固定基线 `a9e8580`；开始检查时工作区干净。
- 复核模型、API、工具、持久化、提示词和 UI 全链路；仓库相关实现及依赖没有 MCP/标准 SKILL.md 接入。
- 独立源码/数据副本执行技能相关既有回归：**27 passed，112 deselected，8.89s**；不更改实际 BOT/配置、不调用真实云服务。
- 独立探针实测“保存未业务验证”和“input_schema 无强校验”，并枚举技能/MCP 路由与直接依赖。
- 已在线核对 Agent Skills 规范及 MCP `2026-07-28` 的传输、版本、授权、客户端注册和弃用说明。
- 上述基线检查只形成现状与 Proposed 方案，当时没有安装外部包、启动外部 MCP 或修改执行权限；后续实现与本地隔离验收另见实施记录，仍未完成生产验收。

### 外部依据

- [Agent Skills 规范](https://agentskills.io/specification)、[客户端接入指引](https://agentskills.io/client-implementation/adding-skills-support)。
- [MCP 传输总览](https://modelcontextprotocol.io/specification/2026-07-28/basic/transports)、[stdio](https://modelcontextprotocol.io/specification/2026-07-28/basic/transports/stdio)、[Streamable HTTP](https://modelcontextprotocol.io/specification/2026-07-28/basic/transports/streamable-http)。
- [MCP 版本与兼容](https://modelcontextprotocol.io/specification/2026-07-28/basic/versioning)、[认证](https://modelcontextprotocol.io/specification/2026-07-28/basic/authorization)、[客户端注册](https://modelcontextprotocol.io/specification/2026-07-28/basic/authorization/client-registration)、[弃用目录](https://modelcontextprotocol.io/specification/2026-07-28/deprecated)。
- [MCP 扩展总览](https://modelcontextprotocol.io/extensions/overview)：认证、Apps、Tasks、Skills over MCP 等各有独立成熟度、修订与启用要求。
- [官方 MCP Registry 项目](https://github.com/modelcontextprotocol/registry)：用于发现服务；目录收录不等于已授权连接或可信代码审查。
