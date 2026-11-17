# 扩展能力实施与验收记录

2026-11-17 技能形态重构：当前命名、权限和生命周期以 [ADR-0004](adr/0004-script-skills-and-skill-packages.md) 及 [本次实施与验收](SKILL_FORMS_IMPLEMENTATION.md) 为准。下方 E 系列通过数是各阶段历史记录，不代表本次改名后的回归结果。

目标：按 Skills / MCP 选型方案实现 TC Studio 的个人扩展、共享模板和 BOT 绑定。
开始/更新日期：2026-11-13 / 2026-11-14。状态：E01–E31 已实现能力经过 E32–E35 修复；最新 [E35 产品减法、统一界面与编辑器复审](EXTENSION_PRODUCT_REFINEMENT.md) 和 [本机功能收尾](EXTENSION_CLOSEOUT.md) 为当前依据；企业自动登录/续期和云身份适配已转入 [后续增强规划](EXTENSION_ROADMAP.md)。最终 Docker 新镜像和新容器运行时验收待环境恢复，尚未提交。
单机多进程、SQLite 是当前部署边界；Linux/OIDC 生产验收和多机部署另行验收。
选型见 [开源复用结论](EXTENSION_OPEN_SOURCE_SELECTION.md)，用户/部署操作见 [运行说明](EXTENSION_OPERATIONS.md)。
本期逐项完成判定见 [交付核对](EXTENSION_COMPLETION_AUDIT.md)，最新汇总见 [收尾清单](EXTENSION_CLOSEOUT.md)；历史首期通过不表示后续批次或未验环境也通过。
**当前 E35 快照：** Python 3.13.2 全仓 77 模块同次隔离运行 **1292 passed / 4 skipped（371.50s）**，前端 13 组 **244 passed**，正式构建及静态检查通过；新目录冻结锁离线安装/构建的 115 个产物逐字节一致。界面和入口以 [交互约定](EXTENSION_UI_CONTRACT.md) 为准。四项跳过仍为真实容器 opt-in；本轮未重新运行 Docker 或实际私有供应方认证。此前数字只代表各自历史快照。

## 验收范围

| 编号 | 要求 | 状态 / 证据 |
|---|---|---|
| E01 | SQLite 扩展存储、完整身份作用域、并发版本与审计 | 已实现。`store.py`；存储测试验证 issuer/tenant/subject、管理员不能读他人个人资源、CAS、目录与租约 fencing |
| E02 | 密钥受认证加密、密钥轮换、脱敏元数据与导出 | 已实现。AES-GCM / AAD、configured 元数据、省略/删除、轮换及失效写入回归；主密钥独立部署，缺失时拒绝保存秘密 |
| E03 | 现有脚本技能：手工创建、版本、强契约与验证状态分离 | 已实现。BOT UI 新建入口、SQLite 历史、revision CAS、回退、description-map 与 JSON Schema 分开，业务验证保持 not_run |
| E04 | 标准 SKILL.md 解析、上传、路径/链接/炸弹限制、不可变发布 | 已实现。StrictYAML、包限制、摘要和只读内容地址；攻击包/篡改/目录冲突测试通过，安装不执行代码 |
| E05 | 个人安装、公共模板、BOT 关联、渐进加载和授权资源读取 | 已实现。真实 spawn Agent RPC 读取标准技能；二进制 assets 与受控 Python 产出共享当前文件会话；模板/个人绑定及解绑撤销回归 |
| E06 | 升级、回退、删除、安装任务租约与崩溃恢复 | 已实现。不可变版本 + 个人安装 CAS；发布后完成前的故障注入恢复；取消/旧租约不能发布或覆盖结果。删除立即逻辑撤销，超过保留期的无引用 Blob 按 E15 回收 |
| E07 | 官方 SDK、HTTP/SSE 兼容、版本与 schema、结果大小/取消/超时 | 已实现。锁定 mcp 2.3.0；真实 TCP 合成服务验证现代/历史 HTTP、旧 SSE、tools/resources/templates/prompts/completion；Schema 工作进程有资源/时间和跨 worker 名额限制 |
| E08 | MCP 个人连接、共享模板、工具目录/过期/分页/刷新 | 已实现。每身份目录、schema 摘要、分页/数量/循环限制、配置与凭据版本 fencing；测试连接不持久化目录，也不执行工具 |
| E09 | 静态凭据、个人 OAuth/PKCE/CIMD/预注册、state 一次消费和刷新租约 | 已实现。静态头实测；预注册/DCR/CIMD、PKCE 换码、Basic/Post 客户端认证、过期/issuer/版本/重放拒绝、另一 store 回调和两个独立进程刷新通过。真实供应商另验 |
| E10 | 工具启停/权限/审批、Agent 使用、会话内授权恢复、未知写操作不重放 | 已实现。新工具默认拒绝，远端定义变化阻断；MCP 工具和资源的授权暂停恢复；模板仅接续本轮允许的个人连接。合成服务实际执行写入后返回 401，断言只执行一次 |
| E11 | 受控 stdio 执行模板、最小环境、进程生命周期与运行限制 | 已实现。固定镜像、非 root/只读/无网及资源配置；真实 Docker 的发现、调用、秘密环境/文件权限、正常回收与过期孤儿容器回收通过；无负载型 OOM/CPU 压力验收 |
| E12 | 精选/Git/市场来源适配、固定版本与许可证、依赖/运行时兼容性 | 首期提供 ZIP/手工与管理员精选 GitHub 适配器。固定 commit、tree/blob SHA、禁链接/submodule；合成来源正反例通过。保留市场来源扩展点，不声称有统一官方市场 API 或任意来源安装器 |
| E13 | 用户扩展管理界面、配置导入、个人授权、BOT 选择和错误恢复 | 已实现。个人/共享分开；单连接 JSON 草稿导入，秘密专用字段；异步 epoch/abort/finally、未保存更改保护、等待中断；浏览器复验详情见下文 |
| E14 | 有针对性的自动化回归、双进程与合成服务联调、可重复构建与文档 | 分批证据见下表：前序干净锁定构建/单次全量/Docker，本批 3.13 逐模块与 3.11/3.12 专项、TypeScript/Vite。E24 最终 Docker 未完成，不替代生产或真实供应商验收 |
| E15 | 删除后包回收、崩溃临时目录、发布与回收竞态 | 已实现。默认 7 天保留期、按引用保护全部有效历史版本与可恢复任务；自动有界批次、管理员预览/执行和 CLI。真实独立进程验证发布到 SQL 间隙的互斥及 SIGKILL 后锁释放 |
| E16 | 精选来源/stdio 模板编辑、停用与版本冲突 | 已实现。管理员 PUT + expected_version CAS、界面编辑与启停；旧 stdio 个人连接不能静默切换到新模板；来源下载完成先复核版本 |
| E17 | 运行数据与构建上下文隔离 | 已补齐 `.gitignore` 的 `.env`/技能包目录及 `.dockerignore` 的配置/整个 storage/包目录排除。真实 Docker scratch 构建验证 13 个合成私有文件被排除、3 个正常源码/示例文件保留 |
| E18 | 扩展配额、预留、历史回填与跨进程记账 | 已实现个人/部署 assets、records、metadata、packages 和独立审计环；真实 spawn 争最后额度仅一方成功、满额 Token 轮换不受阻、同摘要去重、崩溃预留和回收有界。逻辑用量不等于磁盘硬限额 |
| E19 | 结构化元数据保留和包计费释放 | 已实现终结任务/审计/过期 OAuth state/旧租约/已删除扩展的有界清理；可恢复任务保留。预览与执行候选一致、长包保留期、真实非 root 不可读目录拒绝盘点通过 |
| E20 | 本人导入任务发现、分页、恢复/取消和用量 | API/UI 已实现完整身份隔离与 keyset 分页；恢复只登记版本，不自动安装或绑定。独立浏览器验证配额错误恢复、任务恢复/取消和窄屏布局 |
| E21 | 目录/多文件导入及更新 | multipart 入口和目录/多选界面共用包检查与发布链；解析前限制请求体，拒绝路径/冲突/超限，不读取客户端或宿主绝对路径，不自动安装 |
| E22 | 标准包与旧脚本历史版本差异 | 已鉴权的同资产版本比较，逐文件复核大小和摘要；文本差异受输入/输出/匹配预算限制，二进制仅比较摘要，省略原因明确展示 |
| E23 | 合成用例、验证记录、取消与版本/运行时匹配 | 标准包和旧脚本均可登记/执行/取消；实际 spawn 沙箱、SQLite 预留与名额、完整身份、在途撤销和结果 fencing；浏览器验证正反例与旧版本警示。不代表真实云业务认证 |
| E24 | 现代补充输入、历史 elicitation、显式答复/拒绝/取消 | Tools/Resources/Prompts 的受控循环、SQLite 加密等待/回答、原 owner 一次消费、实际绑定撤销及表单 Inbox 已实现；E25 输入 TCP 48 项，补齐资源/提示慢等待超时；本机双 HTTP worker 发起/答复通过。Docker 新镜像待验，不外推整个 Agent 生命周期 |
| E25 | 有期限监听、目录变化与进度活动 | modern listen / legacy subscribe、实际确认范围、批准父 URI 重读、摘要/快照、revision CAS/旧策略停用；15 分钟/每人 2/全局 16/最多 8 URI；3 次重连、20 秒 owner 租约/3 秒心跳、legacy 10 秒 ping/30 秒核对。数值进度有 SQL/本地 leg 围栏及取消，1.4 活跃额度预留；真实 TCP、双 HTTP worker 接管、TSX 与浏览器通过，网络/代理物理断线未验 |
| E26 | 连接预算、有限等待、退避/熔断和容量状态 | 全站 32/64、本人 4/8、连接 FIFO、启动窗口、唯一探测与 generation、20 秒短租约/3 秒续租/锁后取时；OAuth 自身刷新保留预算，活动事实覆盖等待。API 429/503 和安全 Retry-After、同一保存表单和只读状态；真实 TCP、三进程竞争、双 HTTP worker 和浏览器通过，Docker 重试环境失败单列 |
| E27 | 机器/私钥 JWT/企业 ID-JAG 授权与远端 revoke | 固定 AS/IdP issuer、官方 provider、加密秘密及跨 worker 单次获取、过期重取、无写重放；本地原子断开、短期快照/唯一撤销 owner、部分/未知结果、主动重试和 Retry-After，具名配置与统一保存。TCP/双 Uvicorn/桌面/窄屏与版本回归见 [认证设计](EXTENSION_AUTH_DESIGN.md)；真实供应商/自动 IdP 登录未验或未提供 |
| E28 | 固定 GitLab/ZIP/Ed25519 来源、来源升级和容器脚本 profile | 具名来源字段、原安装不移动、发布/恢复事务围栏；固定部署镜像/命令、Bash/Node 协议、operator 每次确认、有界结果/产出、SQLite 本人/全站名额及崩溃标签回收。真实 TCP/本机进程/浏览器通过，Docker 创建仍因只读失败；见 [来源与运行时](EXTENSION_SOURCE_RUNTIME_DESIGN.md) |
| E29 | 个人 Roots/Sampling 兼容与两阶段明确确认 | 默认关闭、配置 URI、仅确认文本的模型输入/输出、SQLite 预算；不挂载宿主目录或附带会话上下文，见 [资源权限](EXTENSION_CLIENT_RESOURCES_DESIGN.md) |
| E30 | 非 Python 容器脚本合成验证 | 固定版本/脚本/profile，专用确认、个人记录、原子领取/过期/owner fencing 和跨 worker 取消；文件不发布，见 [验证设计](EXTENSION_VALIDATION_DESIGN.md) |
| E31 | 两市场目录、固定技能预览/导入与个人私有来源 | skills.sh 与官方 MCP Registry，MCP 仅草稿；GitHub/GitLab/ZIP 的个人加密令牌，当前模板/请求/发布/恢复复核；公开只读、双 HTTP worker、真实页面与回归通过，见 [市场设计](EXTENSION_MARKETPLACE_DESIGN.md) |
| E33 | 扩展管理交互重构与版本文件浏览 | 统一操作和确认、Markdown 编辑/预览、文件树/搜索、被动渲染、未安装版本检查、导入记录现状和管理员启动模板；测试、范围见 [E33](EXTENSION_UX_REVIEW.md) |
| E34 | 技能/MCP 聚合、容量与操作记录、网络配置 | 两个顶层 TAB、各自发现页；独立容量与个人审计/任务记录；旧库补列及名称快照；明确 Fake-IP/准确来源/Compose 参数与重建步骤，见 [E34](EXTENSION_INFORMATION_ARCHITECTURE.md) |
| E35 | 产品减法、统一弹窗、开源编辑器与智能体命名 | 复用模型设置视觉；重复日志退出主流程、来源降级；待处理导入上下文恢复；CodeMirror 正式语言与只读代码；权限草稿围栏、产物可重复构建，见 [E35](EXTENSION_PRODUCT_REFINEMENT.md) |

可选协议扩展只宣告实际实现和验证的能力。市场是来源适配器，安装不执行不受控脚本；更多运行时和对外 MCP Server 按选型方案单独规划。

## 实施约束

- 脚本技能采用独立新契约；旧数据一次性迁移，不提供旧工具或路由别名；公共 BOT 的个人扩展、凭据、运行状态不串用。
- 所有身份键包含 issuer、tenant、subject；公共模板不携带用户的个人密钥。
- 活 SDK 对象、管道、网络连接只由所属进程持有，密钥不注入代码沙箱。
- 网络/文件工作在短 SQLite 事务之外；安装先完成不可变文件发布再更新可见版本。
- 测试在独立源码和数据副本运行，不使用实际 BOT、Token 或外部云服务。
- 不将单元测试冒充真实 OAuth 提供商、Linux 隔离或生产环境验收。

## 实现位置

- `core/extensions/store.py`：`extension_assets / versions / installs / bindings / bot_templates / secrets / catalogs / tool_policies / oauth_states / leases / jobs / audit`，与既有元数据库共用本机 SQLite。
- `bundles.py / sources.py / contracts.py`：格式、不可变包、精选来源、强契约工作进程。
- `marketplace.py / source_access.py`：固定目录发现与 GitHub commit/路径解析；私有来源的模板、完整身份和当前授权快照。
- `maintenance.py / BundleStore.locked`：引用感知的包回收、保留期、管理员预览与部署 CLI；POSIX 发布/回收锁，SQLite 事务内不遍历文件。
- `quotas.py / package_accounting.py / retention.py`：SQL 增量用量、包预留/一次盘点与有界释放、元数据保留；相同根目录绑定，首次预览可能初始化记账。
- `config.py / network.py / oauth.py / mcp_runtime.py / stdio.py`：官方 SDK 适配、网络/个人凭据、OAuth、工具权限和生命周期。
- `service.py / apis/extensions.py`：产品操作与 `/api/extensions`，普通导出不包含秘密。
- `version_diff.py / skill_review.py`：标准包与旧脚本的已鉴权版本检查、差异预算和固定验证目标；`validation_runner.py / validations.py`：有界合成执行、runtime 指纹和持久验证任务。
- `inputs.py / interaction.py`：短期加密输入任务、完整身份/运行/凭据版本绑定、原 owner 消费与显式协议续传；`McpInputCard.tsx / McpInputInbox.tsx`：会话内表单及刷新后等待视图。
- `observation.py / observation_store.py / activity.py`：有期限的 SQLite owner、版本化订阅、目录失效、摘要快照、跨 worker 取消和数值进度；`McpObservationPanel.tsx / McpActivityInbox.tsx` 展示实际确认范围与活动。`extension_catalog_revisions` 由显式同步确认，后台读取不能自动恢复授权。
- `admission.py / mcp_failures.py`：SQLite 活动/等待名额、短租约/绝对期限、启动窗口、退避/熔断与唯一探测、传输事实分类；`McpCapacityPanel.tsx` 只读已保存连接状态。记账 1.5 为健康状态预留固定有界载荷。
- `agent_tools.py`：独立宿主工具 `list_skill_packages / use_skill_package` 与 `list_mcp_connections / use_mcp_connection`；SDK 和秘密依赖不作为工具公开实例属性，也不进入代码执行进程。
- `core/agent/* / core/persistence.py / apis/agent.py`：脚本技能 schema、不可变历史和独立接口；`web/.../ExtensionManagerDialog.tsx` 为产品入口。
- `THIRD_PARTY_NOTICES.md / LICENSES/mcp-sdk-MIT.txt`：SDK OAuth adapter 的来源、改动和 MIT 声明。

## 验证记录（隔离源码和数据副本）

| 验证 | 本次结果 | 能证明什么 / 不能证明什么 |
|---|---|---|
| E26 最终 Python 3.13.2 相关模块 | **342 passed / 2 skipped，144.10s**；20 个模块一次隔离运行 | 包括准入、真实故障协议、两个 HTTP worker 模块、OAuth/监听、API、输入、存储/配额/维护、网络与 Agent 扩展。两项 skip 是默认未启用镜像的 stdio；不是全仓测试或生产压力验收 |
| E26 最终 Python 3.11.11 / 3.12.9 | 各 6 个相关模块 **134 passed，63.33s / 66.58s** | 同组准入、协议失败、错误分类、监听/OAuth、MCP 及 API，使用保留的锁定环境；不是本批重新安装。两版不相加，不外推整个仓库 |
| E26 中间取消回归（失败及修复） | 修复前 Python 3.12.9 **1 failed / 129 passed，60.41s**；新增三个确定性窗口后专项 **17 passed / 13.52s**，最终已纳入上方 342 / 134 | 直接 Task.cancel 在 SQL 提交和 ticket 交回间留下等待租约；现在 shield 独立 SQL task 并等所有权交接后清理，重复取消、立即授予及恢复探测晋升均验证零 wire send/零遗留。没有删除或用旧通过数掩盖中间失败 |
| E26 本地校验取消对照 | 隔离副本恢复旧 await 后 **1 failed / 1.09s**；修后协议模块 **18 passed / 14.02s**，最终已纳入上方 342 / 134 | 原写法在有界校验线程/子进程未结束时释放名额；现在入参/结构化结果校验保留名额直到完成进程清理，新请求不能绕过并发上限。复现只改临时源码副本，证据 `/tmp/tc-admission-validator-proof-result.json` |
| E26 真实多进程与故障 | 两个独立 HTTP worker 模块均通过，包含于 338；三进程竞争/唯一探测、杀长调用 owner 的短租约回收、锁等待到期围栏亦包含 | 真实 20 秒监听 owner/capacity 回收，连接并发=1；跨 worker 读到相同 active/waiting，队列满 429，效果次数等于已明确发送次数。HTTP 429/503 在写入后返回仍不重放，不假设远端回滚 |
| E26 前端/浏览器 | 真 TSX **14/32/33 passed**（容量/监听/活动）、typecheck/build；桌面/390×844 实际操作通过 | 当前 bundle `index-BJ4QNS-5.js`；未保存并发 2 与 saved 上限 1 并存、实际 1 active/1 waiting、队列满提示、503/open/冷却与显式恢复、一次保存 version+1；组件 key 冲突已修，单一面板/无横向溢出。无 LLM 或真实供应商，合成服务已清理 |
| E26 显式 Docker stdio 重试 | **2 failed / 0.91s**，daemon `mkdir /var/lib/docker/overlay2/...-init: read-only file system` | 使用已有合成 peer 镜像 `tc-studio-mcp-probe:local`；不能把默认 skip 或较早 stdio 通过当成本批通过，也不是当前应用新镜像验收。未重启 daemon/用户容器、未全局 prune，原 `tim-tc-studio-1` 仍 healthy |
| E25 最终 Python 3.13.2 全模块逐批 | **974 passed / 2 skipped，261.36s**，60/60 模块通过；墙钟累计 295.03s | 每模块新建源码/数据/TMPDIR，退出清理；2 个 skip 为镜像 opt-in 的 stdio，不计为通过。全部模块分别运行，不证明单一 pytest 进程无状态干扰 |
| E25 最终 Python 3.11.11 / 3.12.9 | 各 13 模块 **234 passed**，累计 pytest **126.29s / 130.07s** | 保留的锁定环境，覆盖观察/ACK/配额、输入、MCP、API、维护、存储及双 HTTP worker；不是本批重新创建环境或真实供应商验收 |
| E25 真实协议与边界 | observation protocol **14**、edges **14**、输入 protocol **48**，均包含于 974 | modern/legacy HTTP/SSE、ACK 部分兑现、子/未知 URI 不扩大读取、graceful 最后通知、unsupported 零重试、legacy 周期发现持续变化、慢人工等待；满配额 9→10 仍失效目录及旧策略。没有 socket RST/代理切换验收 |
| E25 最终双 HTTP worker | **1 passed / 23.45s**，包含于 974 | 两个独立 spawn Uvicorn 共享临时 SQLite；worker A 发起输入、B 答复、效果一次；SIGKILL 监听 owner、等待真实 20 秒租约后另一 worker 接管、快照重取且旧授权不恢复。本机 macOS 进程，不是 Docker/Linux 验收 |
| E25 前端与浏览器 | TSX **3/55/6/32/33 passed**，typecheck/build 通过；实际监听启停/变化 stale、父 URI 摘要更新、数值进度取消及刷新终态，390×844 无横向溢出 | `index-BUOzrlCS.js` / `index-BNaD-emE.css`；最后合成服务 accounting 1.4，calls=1、reads=2、activity/watch 均 cancelled；legacy 范围/局限在同一前端构建复核。无 LLM/真实供应商，隔离服务和浏览器已清理 |
| E25 静态检查 | Ruff **F 选择检查**、diff 空白检查通过 | 全规则 Ruff 仍有既有格式/框架用法等 184 项告警，不表述为全规则通过；本批没有依赖变更。最终 Docker 新镜像仍受下列只读错误阻塞 |
| E24 Python 3.13 全模块逐批（历史） | **933 passed / 2 skipped，229.26s**，55/55 模块通过 | 不覆盖 E25；每模块新建源码/数据/TMPDIR，退出即清理。2 个 skip 为显式镜像 opt-in 的 stdio 用例 |
| E24 后端专项（历史） | 受影响存储/驱动/API/配额/维护 **115 passed（17.92s）**；真实 TCP 协议 **46 passed（25.94s）** | 均已包含在当时 933 项内，不累加；不覆盖 E25 |
| E24 Python 3.11.11 / 3.12.9（历史） | 保留的锁定环境各 **161 passed**，六模块累计 pytest 时间 **56.87s / 58.48s** | 存储/驱动/真实协议/API/配额/维护逐模块隔离；两个版本执行同组用例，不累加。没有重建环境，不覆盖 E25 |
| E24 单次 pytest 全量（失败记录） | **41 failed / 812 passed / 2 skipped / 120 errors，139.14s** | 观察到 SQLite diskfull 与 ENOSPC；不能称通过，也不能用逐模块结果抹去这次失败。隔离检查器现将 TMPDIR 放入本次副本并在退出时清理 |
| E24 最终 Docker 构建与双 worker HTTP | **未完成**：`write /var/lib/docker/buildkit/metadata_v2.db: read-only file system` | 较早 E24 镜像 `sha256:314d0c57a680456732fdccdbe70df4389d4285b8d3210b073cfa72e8d6741307` 未包含最后 Inbox/legacy 拒绝修复，也未做验收。未重启 Docker 或正在运行的用户容器，未全局 prune |
| E24 浏览器与前端回归 | 实际 Inbox + 合成 MCP：现代确认效果一次、历史拒绝无新效果、最终源码取消及刷新后取消通过；390×844 无溢出；审查/卡片/Inbox **3/55/6 passed** | `index-CW96IYbc.js` / `index-BZhtMqbS.css`；首次现代取消因磁盘满失败单列保留，清理后复验无续传、pending=0。没有 LLM、真实供应商或完整父 Agent 生命周期验收；独立服务/session 已清理 |
| E21–E23 Python 3.13（历史） | **838 passed / 2 skipped，144.48s** | 当批单一 pytest 进程全量；不能作为新增 E24 的验收 |
| E21–E23 Python 3.11.11 / 3.12.9（历史） | 锁定环境各 **170 passed（37.16s / 39.79s）** | API、包检查/差异、合成 runner 和记录专项；不包含新增 E24。前序干净锁定创建和 pip check 证据仍保留 |
| E21–E23 Docker 双 worker（历史） | image ID `sha256:36a2ca91a767aae02ab6d5a3fd185d79809c8535de5b65ddd2eea9631d923c41`，构建/运行通过 | 目录导入/升级/diff、竞争验证 200/409、16 次历史读取一致、在途取消、不自动安装；UID 10001、SQLite integrity=ok。该镜像不包含 E24 |
| E21–E23 技能审查浏览器（历史） | 目录上传、文本/二进制 diff、合成正反例、旧版本警示和窄屏通过 | 当批 bundle `index-8YwkVHHX.js`；当前真实 TSX 审查回归仍通过 3 项，不将旧浏览器快照称为当前全部功能验收 |
| E18–E20 配额与任务验收（历史） | 全量 682 passed / 2 skipped；镜像 `sha256:8306aa5b71109dc022fa41e8100a8fd6a502889ff049af500b998678008f9baa` | 最后额度竞争 200/413、配置 CAS 200/409、32 组并发用量/任务读取、非 root 不可读盘点；浏览器 limit=2 受控分页、真实恢复/取消、错误恢复，未自动安装；不外推为所有数据量 |
| 上一批 Python 3.11.11 | `uv sync --locked`、`uv pip check`；原 79 项专项通过，随后 50 项回归通过（9.77s） | 原专项含 HTTP/SSE/OAuth；50 项覆盖 E15–E17 回收、管理员维护、真实 spawn 技能 RPC/文件发布和存储；两组有重叠，不相加当作不同用例 |
| 上一批 Python 3.12.9 | 同上，原 79 项专项通过，随后 50 项回归通过（10.32s） | E15–E17 源码的回收/模板/技能/存储在该解释器通过；两组有重叠，不相加，不覆盖之后的 E18–E20 |
| 上一批真实 Docker stdio | 2 passed，2.54s | 正常 stdio + 过期孤儿回收；镜像为独立合成镜像，未使用真实用户文件/Token；验证资源配置和 uid/只读，不冒充负载极限测试 |
| 上一批完整 Docker 镜像 | 独立源码上下文构建成功；旧 image ID 见下文 | Node 22 / pnpm 12.15 冻结安装与前端构建、Python 3.13.18 / uv 冻结生产依赖安装成功；未发送真实 config、.env、数据库或上传文件 |
| 上一批 Docker 双 worker HTTP | 健康检查/创建 200；32 次并发读取均通过；同版本竞争更新返回 200 / 409；来源编辑/停用与管理员 GC 预览均 200 | E15–E17 镜像实际启动两个 uvicorn worker、共享本机 SQLite。Linux 容器内 uid 10001 的独立进程探针验证发布锁互斥、SIGKILL 后释放及遗留临时目录回收；使用独立匿名数据卷，结束后容器与卷已删除 |
| 前端 | TypeScript + `pnpm run build` 通过 | Vite 保留既有大 bundle 告警；不将它当成所有运行流程完成 |
| 浏览器 | 独立 session、隔离后端；桌面与 390×844 通过 | 原标准技能/导入/错误恢复/未保存保护通过；本轮实际创建、编辑并停用来源/执行模板，HTTP 复核两者 version=2、enabled=false，来源获取按钮禁用；窄屏无横向溢出 |
| 静态与锁文件 | Ruff F 检查与 diff 空白检查通过；requirements 锁已重导出 | 新增 SDK/httpx2/anyio/加密/Schema/StrictYAML 都是显式依赖；第三方声明已保留 |
| Docker 上下文排除 | 13 个合成私有文件排除、3 个正常文件保留；Git ignore 实测通过 | 包括配置备份、.env、SQLite/WAL、旧 history JSON、批次结果和包目录；只使用合成临时上下文，未发送真实数据 |

复现入口：

```bash
rtk proxy .venv/bin/python scripts/run_isolated_checks.py pytest -q --tb=short
rtk proxy .venv/bin/python scripts/run_isolated_checks.py pytest -q tests/test_extensions_agent.py tests/test_extensions_mcp.py tests/test_extensions_api.py tests/test_extensions_network.py tests/test_extensions_sources.py tests/test_extensions_storage.py
rtk proxy node web/scripts/test-skill-review.mjs
rtk proxy node web/scripts/test-mcp-input.mjs
rtk proxy node web/scripts/test-mcp-input-inbox.mjs
rtk proxy node web/scripts/test-mcp-observation.mjs
rtk proxy node web/scripts/test-mcp-activity.mjs
```

磁盘受限时对 `tests/test_*.py` 的每个模块分别调用同一隔离入口，记录每个模块退出码；本次全部 55 个模块如此执行。它降低临时数据峰值，也会隔开模块间全局状态，报告必须注明这一差异。

Docker 用例只在显式提供 `TC_STUDIO_TEST_MCP_IMAGE`（独立合成镜像 image ID）时启用；测试 runner 只透传此测试变量，
不复制真实 config/.env/数据库/上传或读取生产凭据。`tests/test_extensions_stdio.py` 说明合成工具期望响应。

上一批完整主服务验收镜像为 `tc-studio-extensions-acceptance:local`，image ID（不含之后的 E18–E20 增量）：
`sha256:f715852642517bc3adc233a371269e349c5ed5f41517b22003703cae18979e12`。
Docker 双 worker HTTP 使用该镜像及 `uvicorn app:app --host 0.0.0.0 --port 8000 --workers 2`，
仅绑定本机回环地址并显式设置 development / auth disabled；该配置是隔离探针，不是生产鉴权配置。
首次探针的 `docker top -eo args` 因 daemon 要求 PID 列而中断；改为 `docker top -eo pid,args` 后整轮通过，未修改应用来绕过该问题。

E21–E23 镜像 `tc-studio-extensions-review:local` 使用相同双 worker 启动参数，独立匿名卷、仅 loopback 端口和合成 development/auth-disabled 配置；当批容器及匿名卷已删除。`tc-studio-extensions-quota:local` 是 E18–E20 历史镜像，两者均不是 E24 最终镜像。
E25 证据暂存 `/tmp/tc-observation-all-modules-result.json`、`/tmp/tc-observation-compatibility-result.json`、`/tmp/tc-observation-browser-result.json`；每模块退出码与原输出保留其中，独立复核材料见观察设计文档。E24 证据为 `/tmp/tc-input-all-modules-result.json`、`/tmp/tc-input-compatibility-result.json`、`/tmp/tc-input-full-environment-failure.json`、`/tmp/tc-input-browser-result.json`。历史证据为 `/tmp/tc-review-docker-result.json`、`/tmp/tc-review-browser-result.json`、`/tmp/tc-quota-docker-result.json`、`/tmp/tc-quota-jobs-browser-result.json`、`/tmp/tc-quota-compatibility.json`，均不作为仓库永久测试资产。
这些验证不覆盖 Linux 生产 nsjail/cgroup 压力或生产 OIDC，也不证明多机运行。

### 针对性回归矩阵

| 测试 | 核心断言 |
|---|---|
| `test_full_identity_and_shared_mutation_boundaries` | 同 subject 不同 issuer/tenant 不串用；admin 不能读他人个人资源 |
| `test_authenticated_secrets_identity_binding_and_rotation` | 密文不可跨身份/字段/资源重放，轮换后旧 key 不可读 |
| `test_archive_links_collisions_bombs_and_frontmatter` | 路径、链接、大小、重复、YAML alias/重名和非法名称拒绝 |
| `test_import_recovery_after_publication_and_cancel_fences_stale_worker` | 已发布未完成的任务可恢复，不产生重复版本；取消后禁止旧 worker 提交 |
| `test_standard_skill_uses_real_spawned_agent_rpc_without_host_objects` | 真实子进程经父端读取技能，不能自省带秘密宿主对象 |
| `test_standard_python_skill_outputs_share_the_agent_file_session` | Python 技能正式发布的产出进入本轮 Agent 文件会话 |
| `test_public_template_resumes_only_its_personal_connection_and_revokes` | Bob 的连接不能替 Alice 接续；只接受当前模板，移除公共引用后撤销 |
| `test_two_worker_token_refresh_does_not_rotate_twice` | 两个独立进程持有相同 SQLite，Token 只刷新一次，二者均能继续发现 |
| `test_oauth_invalid_callback_never_exchanges_code` | 过期、错误 issuer、配置版本变化在换码之前拒绝 |
| `test_remote_definition_drift_denies_call` | 远端 schema/说明变化不能沿用旧授权 |
| `test_ambiguous_tool_401_is_never_automatically_replayed` | 远端写入后返回 401，实际写入次数仍为 1 |
| `test_inflight_call_cancelled_when_bot_binding_removed_from_other_store` | 另一 store 解绑能终止本地等待，不承诺撤回远端副作用 |
| `test_rebinding_revalidated_and_transport_pins_host_and_sni` | 每次 DNS 变化重新校验；IP 固定同时保留 Host/SNI |
| `test_real_tls_uses_deployment_ca_client_certificate_and_original_sni` | 真 TLS 服务要求客户端证书，企业 CA/域名校验仍生效 |
| `test_real_explicit_proxy_receives_only_validated_pinned_destination` | 显式代理收到固定目标，不能越过准确 origin 批准 |
| `test_fixed_github_source_checks_tree_blob_and_never_runs_install_hooks` | 固定 commit、blob SHA；symlink/submodule/不完整/超时拒绝，不执行安装脚本 |
| `test_namespaced_tool_names_keep_exact_identity_in_management_routes` | 带 `/` 的远端工具名经配置/调用路由后身份不被截断或归一化 |
| `test_collection_preserves_history_other_identity_and_delete_grace` | 活跃历史版本、其他用户同摘要引用和删除保留期不能被物理回收 |
| `test_real_process_collection_cannot_cross_blob_to_sql_publication_gap` | 一个进程发布文件但未登记时，另一个进程的 GC 被锁阻止；登记后包继续可用 |
| `test_real_process_death_releases_lock_and_orphan_stage_is_collectable` | 强制终止写包进程后 OS 释放锁，过期临时目录可回收 |
| `test_blob_collection_requires_admin_and_defaults_to_preview` | operator 不能调用全局回收；管理员默认预览；实际执行需显式指定 |
| `test_managed_templates_can_update_and_disable_with_admin_cas` | 来源/执行模板可更新和停用；旧版本并发更新拒绝；旧 stdio 连接阻断 |
| `test_curated_source_changed_during_download_is_not_imported` | 下载期间配置版本变化，丢弃结果且不产生技能版本 |
| `test_two_processes_cannot_spend_the_same_last_quota` | 真实 spawn 竞争个人/部署 assets/packages 最后额度，仅一个成功 |
| `test_warm_worker_ledger_reader_does_not_wait_for_another_process_write_lock` | 已初始化 worker 重复创建服务读用量时不为了重写当前记账版本而等待写锁；不承诺冷启动迁移没有锁 |
| `test_job_list_recovers_import_without_install_and_hides_other_identities` | 任务按完整身份隔离，分页/恢复/取消契约正确，恢复不自动安装 |
| `test_quota_api_returns_413_and_preserves_editable_data` | 满额新增/增长返回 413 并回滚，仍可删除已有资源 |
| `tests/test_extensions_package_review.py` | ZIP/文件目录共用边界；二进制、unchanged 也复核 SHA，预算省略不漏报篡改 |
| `tests/test_extensions_validation_runner.py` | 真实 spawn、拒绝 RPC、硬超时/取消、有限 JSON、布尔与数字结果不同、结果不泄露正文 |
| `tests/test_extensions_validation_records.py` | 真实两进程争个人名额；过期释放预留、不自动执行；执行防重入/正文摘要/已完成重放拒绝 |
| `tests/test_extensions_api.py` 新增审查用例 | multipart wire 限制、私有目标与公共 BOT 旧技能完整身份、满额预留结果、另一 store 在途取消 |
| `web/scripts/test-skill-review.mjs` | 内存编译真实 TSX，控制响应顺序，验证取消意图与迟到历史/跨目标响应 fencing；不替代浏览器渲染测试 |
| `tests/test_extensions_inputs.py` | 两个真实 spawn 进程只能争答一次，只有原 owner 消费；完整身份/运行绑定，问题/回答加密、AAD 防交换，默认值不补值、精确字节边界及过期擦除 |
| `tests/test_extensions_input_driver.py` | 显式回传 state/False，负决议不续传，state-only 也复核，轮次/大小/mixed 输入限制，取消后清理 |
| `tests/test_extensions_input_protocol.py` | 真实 TCP 现代/历史 HTTP/SSE；Tools/Resources/Prompts、刷新/撤权/委派、定义漂移、legacy 拒绝后再问被拒、配额失败不阻断 finally |
| `tests/test_extensions_api.py` 输入/依赖故障用例 | run/身份与 operator 校验、16 KiB wire 限制、通用 job 不暴露 owner/密文，依赖初始化失败也返回脱敏 503 |
| `web/scripts/test-mcp-input.mjs` / `test-mcp-input-inbox.mjs` | 真实 TSX 的 False/0/枚举空值、提交防重/过期/错误重试、目标切换和迟到回调；401/403 停轮询，不重现已处理问题 |
| E26 `test_extensions_admission*.py / test_extensions_mcp_failures.py` | 准入边界、真实三进程与独立 HTTP worker、写后故障不重放、取消交接和过期 owner 不能复活；具体名称与断言见 [容量回归矩阵](EXTENSION_ADMISSION_DESIGN.md#6-自动化与实测矩阵) |

## 证伪与适配结论

- “引入 MCP 就必须上 Redis”已否定：SQLite 的单次 state 消费、CAS 和租约已在不同进程验证；SDK 对象仍在所属进程。
- “WeKnora 只支持老协议/没有 Skills”与所查源码不符：它有现代探测及完整 Skills 链，产品概念可借鉴；静态证据不等于本项目验收。
- “关闭一个进程内连接就等于所有 worker 撤权”不成立：本实现按 SQLite 配置版本/工具策略/绑定复核并取消本地等待。
- “只验证最初 MCP URL 就能阻止 SSRF”不成立：元数据、Token、SSE 后续目标也经过同一受控 transport；实际 DNS 重绑定与跨 origin 凭据测试已覆盖。
- “把 Token 放到 Tool 实例方便调用即可”未沿用：宿主依赖注册表与真实 RPC 测试验证执行域不可自省连接/秘密。
- 本轮未认定 WeKnora 的进程内缓存、可选 AES 或无 Redis 内存 state 构成已实证的上游越权；它们是适配 TC 单机多 worker 契约时需要改变的设计边界。
- 仅有 SSE 连接或 ping 通畅不是 E25 监听完整性的证据：只按实际 ACK 读取明确资源，legacy 定时核对仅检测持续变化。空 ACK/越界 ACK 拒绝，不自动扩大资源权限。
- 初版真实 TCP 的 graceful 尾通知和满配额失效回滚已复现并修复；unsupported 的长时间等待另有夹具中间件覆写原因，不能把夹具问题误报为 SDK 退出漏洞。修前与修后证据分别保留。
- E26 已实证并修复原子授予误占队列、活动上限提前拒绝等待、长监听崩溃占位、锁等待后续活过期 owner、单 RPC 竞争超时和自身刷新被心跳误撤销；实际浏览器还复现相同 sibling key 导致面板重复。原生取消的线程交接竞态由最低版本回归暴露，再以三种确定性提交窗口回归关闭。

- E27 首轮机器 provider 适配中的 `super()` 复用方式导致 9 failed / 7 passed，已改为实际继承链上的调用；不是通过吞异常宣告成功。随后监听的 3 个失败证伪为错误断言：释放租约会保留到期为零的行，另一存储实例已能领取。22 模块初轮还暴露 legacy 取消清理窗口分配第二个输入（1 failed / 372 passed / 2 skipped），已用原任务 cancelling 围栏修复。配置默认值误失效、事务外配置比较、成功测试后的旧授权状态及隐藏 CIMD 字段一并修复，两个确定性缺陷均在隔离源码恢复旧逻辑后失败。

## E27 最终本机验收

本批源码、配置与数据均通过 `scripts/run_isolated_checks.py` 隔离；每次只复制允许的源码/示例，不读取开发者配置、BOT、密钥或数据库。下表是最终代码的通过结果，前序失败与 E26 数字保留为独立历史证据。

| 最终检查 | 结果 / 实际范围 |
|---|---|
| Python 3.13.2，22 个相关模块一次运行 | **385 passed / 2 skipped，169.01 秒**；覆盖认证/API/网络/存储/配额/维护/容量/输入/监听/stdio/Agent。两个默认跳过为 Docker stdio，不能算容器验收 |
| Python 3.11.11，9 个受影响模块 | **192 passed，129.56 秒**；machine_auth、oauth_api、mcp、input_driver、input_protocol、admission_protocol、observation_protocol、quotas、maintenance |
| Python 3.12.9，同 9 模块 | **192 passed，138.79 秒** |
| 实际 TSX 编译测试 | **87 passed**：认证 8、容量 14、监听 32、活动 33；无跳过 |
| TypeScript + Vite 正式构建 | 通过；`static/assets/index-D2C5HY-I.js` 与现有 `index-BNaD-emE.css`，仅保留既有大包提示，本批没有新增依赖 |
| 浏览器桌面 / 390×844 | 实际产品路由 + 隔离 SQLite + TCP MCP/AS/签名 IdP：机器测试、503 撤销失败及主动成功重试；企业两步交换、改名版本 2→3 且秘密保留、本地断开未增加 revoke；私钥连接及无 PEM 回显；无页面/对话框横向溢出 |
| 反向缺陷验证 | 仅在隔离副本移除 owner 取消围栏 → 新测试 **1 failed / 1.92 秒**；移回事务外配置比较 → 新测试 **1 failed / 1.18 秒**。正式源码均通过，不将预期失败混入最终通过计数 |
| 静态与文档 | Ruff `--select F`、Git whitespace、8 份当前文档的 86 个本地链接通过；不是全量 Ruff 检查 |
| Docker / 外部提供商 / 生产 | 本批未新建镜像或重启用户容器；E26 的显式 stdio 2 项只读失败继续保留。真实供应商、Linux 隔离、生产 OIDC、负载和跨机验收未完成 |

最终后端/相关测试源码指纹为 `cc56d46163e3e6726beea82c9309bddffee7860a5e7426adb6f014af30477947`。临时机器记录为 `/tmp/tc-e27-final-result.json`、`/tmp/tc-e27-frontend-result.json`、`/tmp/tc-e27-browser-result.json`、`/tmp/tc-e27-cancel-proof-result.json` 和 `/tmp/tc-e27-config-proof-result.json`；它们可能被系统清理，所以关键结论与数字已保存在本文。

完整认证字段、API、短期快照和供应商边界见 [E27 设计](EXTENSION_AUTH_DESIGN.md)。下一代码批次是更多来源/受控运行时，企业自动登录/subject token 刷新与专用云工作负载身份不冒充已交付。整体 Goal 未完成；本批保留原工作区修改，未提交、未推送。

## E28 最终源码验收（2026-11-13）

新增公开 GitLab 固定 commit、固定 SHA-256 ZIP 和可选 Ed25519 来源；来源具名字段、已有技能增加版本但不移动安装、下载前后及最终事务围栏；受控 Bash/Node/CLI 部署 profile、专用确认、固定镜像/命令、输入输出协议、当前文件工作区产出、跨进程名额及回收标签。设计、字段、限制和用例映射见 [来源与运行时](EXTENSION_SOURCE_RUNTIME_DESIGN.md)。没有新增运行期依赖，复用已锁定的 HTTP/加密/校验库；未重新安装锁定环境。

| 检查 | 当前结果 | 证据范围 |
|---|---|---|
| Python 3.13.2 | **14 模块 364 passed / 3 skipped，累计 89.18 秒** | 来源/新适配器/容器 runtime、API/Agent、存储/包审查、验证 runner/记录、维护/配额、stdio/MCP/network，逐模块源码副本 |
| Python 3.11.11 | **9 模块 180 passed / 3 skipped，累计 57.26 秒** | 同组来源/runtime/API/Agent/存储/配额/维护/stdio，复用最低版本环境 |
| Python 3.12.9 | **9 模块 180 passed / 3 skipped，累计 59.72 秒** | 与 3.11 相同，不把两个版本累加为额外用例 |
| 实际 TSX | **8 组 156 passed** | 来源 5、认证 8、容量 14、监听 32、活动 33、输入 55、Inbox 6、技能审查 3；无跳过 |
| TypeScript/Vite | 通过 | `index-DHwckolz.js` / `index-BNaD-emE.css`，保留既有大包提示 |
| 真实浏览器 | 通过 | 实际产品路由、隔离 SQLite 与 TCP ZIP：签名导入、错误签名拒绝并恢复按钮、正确签名增加第二版本而第一版仍安装、GitLab 具名字段保存、390×844 页面和对话框无横向溢出 |
| 真实本机进程 | 通过 | 两个独立 spawn 进程只一方取本人名额；本机 Bash/Node 的 JSON/产出协议。Fake Docker CLI 仅证明参数、限时、创建/取消交接及清理编排，不证明容器隔离 |
| 反向验证 | **预期 1 failed / 1.21 秒** | 只在隔离副本移除来源发布事务围栏，新回归因 `DID NOT RAISE` 失败；不计入通过数 |
| Docker | **独立创建探针 exit 125** | 现有合成镜像创建时仍报 overlay2 只读；3 项默认跳过是旧 stdio 2 项和新技能容器 1 项。没有重启/清理用户容器或构建新镜像 |
| 静态与文档 | Ruff `--select F`、Git whitespace；8 份当前文档的 102 个本地链接通过 | 不是全量 Ruff，也不是仓库全部测试 |

最终源码/相关测试指纹 `d11eeeb929a2c4d85a3863bda5b80aeea78786f82452ac6f9308617816bdcae0`，运行后已复核源码未变；其后仅整理文档。临时证据为 `/tmp/tc-e28-final-result.json`、`/tmp/tc-e28-frontend-result.json`、`/tmp/tc-e28-browser-result.json`、`/tmp/tc-e28-source-proof-result.json`、`/tmp/tc-e28-docker-probe.json`，可能随系统清理，关键结论已保存在本文。

过程中的失败不丢弃：新增 manifest 字段曾使包精确契约 4 项失败，已保持原 manifest 结构并改为动态运行时判断；历史损坏 manifest 的配额故障注入曾触发一次 `AttributeError`，已恢复清单校验路径；创建/取消探针曾错误依赖两个独立 CLI 的日志顺序，改为断言清理确实发起且 OS 进程已退出。最后的三个 Python 版本结果均来自同一最终源码。

复核还补上镜像 `VOLUME` 的隐式可写卷预检、禁继承 healthcheck/Docker 日志、创建到进程句柄交接的取消保护及仅启用技能时的 janitor。VOLUME 预检有本机 CLI 协议回归，实际 Docker 参数效果仍必须待 daemon 可写后验收。

下一代码批次继续 Roots/Sampling 的明确权限/弃用兼容；市场发现、私有来源授权和非 Python 合成验证记录仍在完整清单。整体目标未完成，工作区原有修改保留，未暂存、未提交、未推送。

## E29 工作区与模型请求验收（2026-11-13）

个人默认关闭的 Roots / Sampling、工作区 URI 逐次共享、宿主纯文本模型、输入/结果两次确认、完整身份和当前配置围栏、SQLite 跨进程活动名额与滚动尝试预算已落地。现代通过显式 `InputRequiredResult` 驱动，历史 HTTP/SSE 通过同一授权回调；目录发现和监听不取得这些资源权限。共享模板不能替用户开启，个人克隆可独立设置权限。实现、字段、预算、误报证伪与测试矩阵见 [专项设计](EXTENSION_CLIENT_RESOURCES_DESIGN.md)。

| 检查 | 最终结果 | 证据范围 |
|---|---|---|
| Python 3.13.2 | **15 模块 335 passed / 0 skipped，161.86 秒** | 新资源权限/官方 SDK TCP/模型 SSE TCP，加输入、API、Agent、MCP、容量、监听、机器认证、存储、配额；单次隔离副本 |
| Python 3.11.11 | **8 模块 187 passed / 0 skipped，75.08 秒** | 新增三个模块及输入驱动/存储/协议、API、Agent；复用锁定环境 |
| Python 3.12.9 | **同 8 模块 187 passed / 0 skipped，98.54 秒** | 同一最终源码；不与其他解释器累加为额外用例 |
| 实际 TSX | **8 组 160 passed** | 认证 9、输入 58、Inbox 6、容量 14、监听 32、活动 33、来源 5、技能审查 3 |
| TypeScript / Vite | 通过 | `index-CgDlzDli.js` / `index-CKWfuyof.css`，既有大包提示保留 |
| 真实 TCP / 进程 | 通过 | SDK resolver × modern HTTP / legacy HTTP / legacy SSE × 允许/拒绝输出；流式模型的正常/超大/半截/503/307/取消；两个真实 spawn 进程合计仅 8 次本人滚动预算 |
| 实际产品浏览器 | 通过 | 临时 SQLite：四个资源字段统一保存并查库、目录/输入/输出分别显示、拒绝输出后模型只执行一次且远端未收到结果、待处理行清空；390×844 无横向溢出，恶意 HTML 为文字。一次人工等待及重复轮次曾过期/超时，不算通过，最后以无旧等待的新轮完成三步 |
| 反向验证 | **预期 1 failed / 1.00 秒** | 只在隔离副本删除输出确认门禁，`sampling-result` 负路径回归报告 `DID NOT RAISE`；证明断言能抓住缺失门禁，不计入通过数 |
| 静态、依赖和文档 | Ruff `--select F`、Git whitespace 与本批文档本地链接核对 | 使用生产已声明的 `httpx2`、锁定 SDK/OpenAI extra/AnyIO，无新增依赖；不是重新安装环境或全量 Ruff |
| Docker / 提供商 / 生产 | **本批未运行** | E28 创建探针的 overlay2 只读失败保留，不能把历史镜像当作包含当前改动；Linux/OIDC 最后，真实提供商和压力仍单列验收 |

最终后端及相关测试指纹 `34208c9e7d5430eb858eb9c6de71571fa251f991cc259e36e870275ab1055f32`，三种解释器前后相同。临时证据 `/tmp/tc-e29-final-result.json`、`tc-e29-final-{3.13,3.11,3.12}.log`、`tc-e29-frontend-result.json`、`tc-e29-browser-result.json`、`tc-e29-reverse-result.json`；系统可能清理这些文件，关键结果已写入本节。

过程失败记录：最初 legacy 输出拒绝在宿主表现成断流（2 项 TCP 失败）；改为协议 ErrorData 和资源专用失败标记。一次过宽的错误转换又影响原表单的目录漂移/配额异常（扩大回归 333 passed / 2 failed），已恢复原异常契约，最终 335 项全部通过。真实浏览器还检出了新权限字段从统一保存参数中遗漏，已修保存映射并补 TSX 断言，重新查库通过。发现采样直接引用开发依赖 httpx 后，改用生产锁定的 httpx2；最终三解释器包含真实模型 TCP 回归。

本批不提供宿主文件读取或挂载、多模态采样、模型工具或额外上下文。下一代码批次补非 Python 容器脚本的合成验证记录，再推进市场发现和私有来源授权；完整目标尚未完成。没有暂存、提交或推送，没有运行真实用户数据上的测试。

## E30 非 Python 合成验证验收（2026-11-13）

将既有个人合成验证记录接入部署 profile 内的 Bash/Node/CLI 容器脚本：可见固定版本与脚本、当前运行时指纹、登记后专门确认、执行/取消/历史及环境不匹配提示。共用 SQLite 和受控容器执行器，不新增存储切换、宿主脚本 fallback 或依赖安装。测试文件仍经过产出边界检查，只保存计数与字节数，不加入会话；旧 Python、Agent 独立审批及业务 `not_run` 保持。完整八维结论、准确代码位置、P2 修复与用例见 [验证设计](EXTENSION_VALIDATION_DESIGN.md)。

| 检查 | 最终结果 | 直接证据范围 |
|---|---|---|
| Python 3.13.2 | **8 模块 254 passed / 2 skipped，54.69 秒** | container_validation、validation_workers、validation_records、validation_runner、API、script_runtime、Agent、package_review；同一源码副本，未称为全仓测试 |
| Python 3.11.11 | **4 模块 56 passed / 1 skipped，26.24 秒** | 新容器验证/双 HTTP worker、记录及完整 API 模块；复用已锁定环境 |
| Python 3.12.9 | **同 4 模块 56 passed / 1 skipped，28.33 秒** | 同一最终源码；不与其他解释器累计为额外用例 |
| 实际 TSX | **8 组 171 passed / 0 skipped** | 认证 9、输入 58、Inbox 6、容量 14、监听 32、活动 33、来源 6、技能审查 13 |
| TypeScript / Vite | 通过 | `index-BkiW9dzw.js` / `index-CBr47sbY.css`，保留既有大包提示；本批没有新增依赖或重新安装锁定环境 |
| 本机真实进程 / TCP | 通过 | 同一验证由两个 spawn 进程竞争只执行一次；两个独立 Uvicorn worker 通过 TCP 登记/读记录/确认/拒绝重入，另一 worker 取消正在执行的客户端，成功结果为空、一次启动/清理请求 |
| 本机脚本协议 | 通过 | 实际 Bash / Node 合成脚本、有限 JSON 对比、文件计数、洪泛/错误/超时、取消/撤权/profile/lease/replaced；Fake Docker CLI 只证明进程/协议/编排，不证明 Docker 隔离 |
| 实际产品浏览器 | 通过 | 隔离源码/SQLite/合成 CLI + 正式构建：确认前零执行、确认后一次执行、历史通过；新轮取消确认仍一次执行；文件仅显示 1 个/9 字节未加入会话。运行时/长用例名 HTML 是文本、零 image；390×844 页面宽 390，对话框 scroll/client 均 350；最终源码另验记录行取消也关闭确认并恢复按钮 |
| 反向缺陷验证 | **预期 2 failed，pytest 3.32 秒** | 只在隔离副本移除 owner 停止围栏和领取期限判断：旧 worker 错把 replacement-owner 标成 cancelled；解析后过期的任务进入执行器。正式源码两项通过；不计入成功数 |
| Docker | **独立创建探针 exit 125 / overlay2 只读** | 只尝试固定合成镜像；没有重启、prune 或清理用户容器。3.13 两项跳过为新验证记录和原技能容器的 opt-in；最低版本只包含前者 |
| 静态 / 文档 | Ruff `--select F`、Git whitespace；11 份文档的 157 个本地链接/锚点通过 | 不是全量 Ruff，也没有运行最终 Docker 镜像、真实提供商或生产 OIDC/Linux 验收 |

最终后端及相关测试指纹 `9479fb5148821e1f35348d46643144a7e122cb8f5a18b64e7366e564324e37e8`，三种解释器前后相同。临时证据 `/tmp/tc-e30-final-result.json`、`tc-e30-final-{3.13,3.11,3.12}.log`、`tc-e30-frontend-result.json`、`tc-e30-browser-result.json`、`tc-e30-reverse-result.json`、`tc-e30-docker-probe.json`；这些文件可能被系统清理，关键结论和数字已保存在本文。

本批确认并修复两类 P2 围栏：取消/过期状态一经观察便持续生效，终态强制检查，并以完整身份和 lease_id 限定原 owner 的停止；验证领取单独事务检查 queued/cancel_requested/lease_until，不能套用可恢复导入的 claim 语义。写事务内不执行源码读取或 Docker I/O。前端收尾另修记录行取消没有同步关闭待确认框的问题，两个取消入口共用状态处理；长运行时名/长用例名加换行，新增断言并重新构建及实际浏览器验收。

过程中的失败保留：首轮 49 passed / 2 failed，包含“尚未安装”应抛 NotFound 的夹具断言错误及租约过期状态未保持的实际缺陷；修复后扩大回归 133 passed / 2 failed / 1 skipped，剩余为 0.3 秒预算可能耗在 inspect 前、以及将公开 asset 误传内部序列化函数的测试错误，均已修测试前提。前端新增用例初轮 13 passed / 5 failed 来自虚拟 JSX 文本拼接的额外空白，按浏览器文本规范归一后通过；未用修改产品行为掩盖。最终浏览器自动化曾因点击尚未启用的页签、以及把无障碍名称中的空格当作 DOM 文本等待而各失败一次，后续改为等待启用/使用新快照引用，未把这些尝试计为产品缺陷或通过证据。浏览器第一次人工核对等待约 180 秒超过 90 秒登记有效期，被拒绝且零执行，不计成功；随后新轮在有效期内完成确认/执行和取消验证。

下一代码批次按核对表处理市场发现 API 与私有来源授权；最终新镜像/真实容器待 daemon 可写，Linux/OIDC 生产最后，多机/多 Pod 后续。未修改真实用户数据，没有暂存、提交或推送；整体 Goal 未完成。

## E31 市场发现与私有来源授权验收（2026-11-13）

新增 skills.sh / 官方 MCP Registry 发现，固定 GitHub 提交/目录/指令摘要解析、明确导入及已有同名个人技能升级，MCP 仅填入待核对草稿；GitHub/GitLab/ZIP 私有来源由管理员维护模板，用户创建个人副本并以原有 AES-GCM 主密钥保存自己的令牌。复用 SQLite、Blob 发布和工作名额，无新增依赖或安装器。五章审查、接口、资源预算、反例与回归见 [市场与私有来源设计](EXTENSION_MARKETPLACE_DESIGN.md)。

| 检查 | 最终结果 | 证据范围 |
|---|---|---|
| Python 3.13.2 | **36 模块 723 passed / 4 skipped，229.71 秒** | 当前全部 `tests/test_extensions_*.py` 同一次隔离运行，包含存储/配额/网络/认证/协议/容器/输入/监听/记录/新来源；不是整个仓库测试 |
| Python 3.11.11 | **8 模块 146 passed，17.22 秒** | private_sources、marketplace、source_workers、sources、source_adapters、API、network、storage |
| Python 3.12.9 | **同 8 模块 146 passed，17.50 秒** | 同一后端源码与相关测试指纹，复用已锁定环境 |
| 实际 TSX | **9 组 184 passed / 0 skipped** | 认证 9、输入 58、Inbox 6、容量 14、监听 32、活动 33、来源 11、市场 8、技能审查 13 |
| TypeScript / Vite | 通过，保留既有大包提示 | 最终正式资源 `index-Cu8YgVSv.js` / `index-CBr47sbY.css`；无新增运行依赖、无重新安装环境 |
| 两真实 HTTP worker + TCP 来源 | 通过 | A 正在下载、B 清除令牌后 A 返回 409 且零发布；再授权可导入但未安装；不同 subject/tenant/issuer 为 404；两 worker 共用每分钟 20 次本人市场预算 |
| 真实公开只读供应方 | 通过 | 产品受控 transport：skills.sh / 官方 Registry 各返回 20 条；pdf 技能解析为 `anthropics/skills@2c5958ecac7cee2b583967a2c4981d0f4a75c579` 的 `skills/pdf`。没有导入或执行外部内容 |
| 实际产品浏览器 | 通过 | 隔离源码/SQLite + 真实合成 TCP 上游 + 正式构建：预览前后技能数 0→0，明确导入后 1、安装 0；MCP 只草稿、保存资产 0；私有模板→个人副本→令牌→授权下载→清除后禁用获取。恶意 HTML 为文字、零 img，390×844 页面宽 390、对话框 client/scroll 均 350 |
| 防护反向测试 | **预期 2 failed，1.37 / 0.10 秒** | 分别仅在隔离副本移除发布事务复核与 DNS 后授权检查，对应回归均 DID NOT RAISE；正式源码同项通过，不计入通过数 |
| 静态 / 文档 | Ruff `--select F`、Git whitespace；15 份文档 196 个本地链接/锚点通过 | 不宣称全量 Ruff/重新安装锁定依赖；引用上游一手 API/固定源码，未 vendor 第三方安装器 |
| 真实私有供应方 / Docker / 生产 | **本批未验** | 四项跳过为 2 个 stdio / 2 个技能容器 opt-in。真实私有 GitHub/GitLab/ZIP Token、OAuth 提供商、最终新镜像和生产隔离/OIDC 单列，Linux/OIDC 最后 |

最终后端及全部扩展测试指纹为 `d4bc6d2c94269953656d11d93a2a0ee031e6b99d452db6210fc82e5e5f55ee25`；三解释器前后相同。
临时证据 `/tmp/tc-e31-final-result.json`、`tc-e31-final-{3.13,3.11,3.12}.log`、`tc-e31-frontend-result.json`、
`tc-e31-browser-result.json`、`tc-e31-final-browser-result.json`、`tc-e31-live-read-result.json`、`tc-e31-reverse-result.json`；可能被系统清理，关键结果保存在本节。

本机默认公开读取先被 SSRF 策略拒绝：DNS 返回保留网段。仅在独立只读验收进程批准 skills.sh、官方 Registry 和 api.github.com 三个准确来源后读取通过，未放宽默认代码或修改真实配置。TLS/SNI、IP 固定和禁止跳转继续有效；不能把该部署前提当作任意内网可达。

过程失败保留：初轮 125 passed / 4 failed，为空令牌 403 与所选 422 契约、两个 QueryParams/字典的测试比较、以及同步测试误用异步计时上下文；修正契约和测试环境后 129 项通过。Ruff 首次命令指定不存在的本地二进制，随后使用既有 uvx Ruff；最初夹具 import 命名的 F811 通过显式别名消除。扩大前端首轮 181 passed / 1 failed，为旧监听虚拟宿主缺少新市场组件的 import stub，补齐后 182 项通过；加入市场显式升级及个人副本同名/Unicode 回归后最终 184 项。一次浏览器 `find ... select` 不受 CLI 支持，改用新快照 ref 的 `select`；最后自动化临时脚本还有引号语法错误、搜索后未等待结果两次失败，修正脚本后用最终正式资源完整复验市场升级、MCP 草稿、私有来源与窄屏；这些尝试未计为通过或产品缺陷。

E31 后用户明确将企业 IdP 自动登录/subject token 自动刷新与专用云工作负载身份转入 [后续增强](EXTENSION_ROADMAP.md)，当前集中收尾已新增功能。旧 AgentRun/业务审批仍有进程内状态。最终新镜像待环境可写，Linux/OIDC 生产最后，多机/多 Pod/PostgreSQL/Redis 后续。E31 未修改实际用户数据，未暂存、提交或推送；该批未将整体 Goal 标为完成。

## 当前明确不宣告的能力

本期范围已按用户决定收敛，最新收尾结果与本次发现见 [收尾清单](EXTENSION_CLOSEOUT.md)；以下保留真实支持边界，不表示每个可选增强均属于本期必做任务。

两已接目录以外的任意市场 API / 任意 Git URL / 无约束安装脚本；私有来源暂为用户访问令牌，未提供来源 OAuth 自动登录/刷新或 Basic/自定义头；profile 以外运行时；持久订阅、全量进度 UI、Roots 宿主目录挂载、Sampling 多模态/工具/会话上下文、Tasks/MCP Apps/Skills over MCP 等可选扩展；
企业 IdP 自动登录/subject token 自动刷新、云工作负载身份专用适配器；对外 TC MCP Server、独立网关、多 Pod/PostgreSQL/Redis 部署。E27 已实现的机器/企业手工凭据链和远端 revoke 不代表这些边界自动完成。

未完成的环境验收包括真实 OAuth/MCP 供应商、Linux 生产隔离与生产 OIDC、负载/磁盘/内存压力、跨机故障。E18 提供扩展子系统逻辑配额，未实现全站磁盘硬限额；完整功能目标的剩余项见核对表。
E24 的 SQLite 输入通道允许其他 worker 答复，但 SDK/原始 state 仍在 owner；owner 失联只过期清理，不迁移或重放调用。既有 AgentRun、旧业务审批的进程内等待通道未在 E24 整体改造，不能据此去掉其路由/生命周期约束。物理磁盘满时 finally 擦除仅尽力而为，恢复可写后由有界维护补偿。

## 进展记录

- 2026-11-13：核对固定 WeKnora 源码与 SDK 探针；完成 E01–E14 的首期契约实现及隔离环境、完整 Docker 构建、双 worker HTTP、受控 stdio 与浏览器验收。无真实用户数据变更，无提交或推送；生产及真实服务商验收仍按上文边界单独完成。
- 2026-11-13 E15–E17 核对：复现删除后包文件永久保留，补齐 E15 引用感知回收；确认来源/执行模板缺少更新入口，补齐 E16。新增 18 项回归，当时全量 651 passed / 2 skipped；补做两种最低解释器各 50 项、该批镜像与 Linux 文件锁探针、管理员界面验证。完整目标的剩余项单独列入核对表，目标保持进行中。
- 2026-11-13 E18–E20：扩展逻辑配额/预留、结构化保留、任务恢复入口和用量界面完成本地隔离验收；最终全量 682 passed / 2 skipped、独立 Docker stdio 2 passed、新镜像双 worker 和浏览器通过。随后仍需目录/多文件导入、版本差异/业务验证记录及现代协议交互等；未提交或推送，完整目标保持进行中。
- 2026-11-13 E21–E23：目录/多文件导入、包/旧脚本版本差异、合成验证登记/执行/取消/历史和匹配警示完成；最终全量 838 passed / 2 skipped、两种最低解释器各 170 项、Docker 双 worker 和最终前端浏览器通过。独立复审修复登记期间取消和同目标历史乱序两项竞态，前端 3 项回归通过。合成记录不更改旧技能的业务 `validation_status=not_run`；现代交互等仍待逐项实现。未提交或推送。
- 2026-11-13 E24：现代显式多轮、历史 elicitation、加密 SQLite 输入与会话表单完成本机验证；46 项 TCP、115 项受影响专项和前端 3/55/6 项通过，55 个模块逐批回归 933 passed / 2 skipped。legacy 拒绝后再问和 Inbox 鉴权失败仍排轮询已修。单次全量 diskfull 失败保留；最终 Docker 构建因 daemon 只读未通过，不冒充双 worker HTTP 验收。完整目标仍在进行，未提交或推送。
- 2026-11-13 E25：有期限监听、实际确认范围、快照摘要、目录 revision/工具失效及数值活动/取消完成；修复 graceful 尾事件、旧轮迟到进度、legacy 资源/提示短超时、1.3 配额回滚安全失效及初读异常外溢。1.4 活跃槽固定计费；60 模块逐批 974 passed / 2 skipped，最低两版各 234 passed，五套 TSX 及本机真实双 HTTP worker/浏览器通过。Docker 新镜像仍待环境恢复；连接级预算/队列/熔断、企业/机器认证及更多来源/运行时继续按完整清单实施，目标未完成，未提交/推送。
- 2026-11-13 E26：连接/本人/全站预算、有限等待、启动窗口、退避/熔断、唯一恢复探测、短租约和状态界面落地；最低版本回归暴露原生取消交接竞态，已修并补确定性窗口。最终 3.13 的 20 模块 342 passed / 2 skipped，3.11/3.12 各 134 passed，容量/监听/活动 TSX 14/32/33、正式构建和实际浏览器通过。结果记录 `/tmp/tc-admission-complete-result.json`、`/tmp/tc-capacity-browser-result.json`；这些临时文件可能随环境清理，关键结果已写入本记录。Docker opt-in 重试 2 项因只读 overlay2 失败，未重启现有容器。下一代码批次企业/机器认证与远端 revoke；完整目标未完成，未提交/推送。

- 2026-11-13 E27：机器 Basic/Post、私钥 JWT、企业两步 ID-JAG 和明确远端 revoke 已实现。最终 22 模块 385 passed / 2 skipped，最低 3.11/3.12 各 192 passed；四套 TSX 87 项、正式构建、桌面/窄屏及双真实 HTTP worker 通过。文档/API/记账 1.6 同步，取消清理窗口和凭据失效比较已补反向证据；下一代码批次更多来源/受控运行时，Docker/真实供应商及最终生产验收仍未完成，未提交/推送。
- 2026-11-13 E28：固定 GitLab/ZIP/Ed25519 来源、升级与最终事务围栏，部署容器 profile、专用确认、产出和工作名额完成本机验收；3.13 的 14 模块 364 passed / 3 skipped，最低两版各 180 passed / 3 skipped，TSX 156 项和真实浏览器通过。Docker 独立创建仍只读失败，生产/供应商验收未完成；下一批 Roots/Sampling，完整目标未完成，未提交/推送。
- 2026-11-13 E29：Roots/Sampling 的个人权限、URI 元数据、纯文本模型双阶段确认、当前版本与跨进程预算完成本机验收。最终 3.13 的 15 模块 335 passed，最低两版各 187 passed，TSX 160 项、正式构建和真实产品浏览器通过；反向移除输出门禁产生预期失败。Docker/提供商/生产未验；下一批非 Python 合成验证，完整目标未完成，未提交/推送。
- 2026-11-13 E30：非 Python 容器脚本合成验证、专用确认、固定目标/profile、个人记录及跨 worker 取消落地；原子过期领取和 lease owner 围栏有反向证据。最终 3.13 254 passed / 2 skipped，3.11/3.12 各 56 passed / 1 skipped，TSX 171、正式构建、双 HTTP worker 和实际浏览器通过；Docker 独立探针仍只读失败。下一代码批次市场发现/私有来源授权；完整目标未完成，未提交/推送。
- 2026-11-13 E31：两市场目录/固定预览和导入、个人来源令牌/模板及事务围栏已实现。3.13 扩展 36 模块 723 passed / 4 skipped，最低两版各 146 passed；TSX 184、正式构建、双 worker、公开只读供应方及产品浏览器通过；反向移除两处检查产生预期失败。真实私有供应方、最终镜像及生产单列，完整目标未完成，未提交/推送。
- 2026-11-13 本期收尾：按用户决定将企业自动登录/续期、云身份适配转入增强规划。全仓首次 1274 passed / 2 failed / 4 skipped；确认 ZIP 夹具时间漂移并固定元数据，确认强杀 fsync/索引提交窗口被 UNKNOWN/完整性门禁正确隔离，改为确定性故障与 409/原文件/旧 owner 断言。最终全仓 1276 passed / 4 skipped，前端 11 组 205 passed，干净锁定安装/构建和 19 文档 234 链接通过；隔离副本移除导出门禁产生预期失败。容器创建仍 overlay2 只读，真实私有供应方、最终镜像和生产验收另列；未修改实际用户数据，未暂存/提交/推送。
