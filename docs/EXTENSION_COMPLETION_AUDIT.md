# Skills / MCP 本期交付核对与收尾

更新：2026-11-16。按用户最新决定，本期集中收尾 E01–E31 已新增功能，并完成 E32–E45 的复审、修复和本机证据整理；企业授权自动登录与续期、云工作负载身份适配转入 [后续增强规划](EXTENSION_ROADMAP.md)，不作为本期功能缺项。
当前收尾状态以 [收尾清单](EXTENSION_CLOSEOUT.md) 和 [工作区完整审查](WORKSPACE_REVIEW_2026-11-16.md) 为准：E45 当前全仓为 1463 passed / 4 skipped，前端 16 组 / 298 passed，发现与安装浏览器 61 项、网络设置浏览器 16 项通过。历史 E34 批次为 1291 passed / 4 skipped、前端 239 passed。统一交互标准见 [操作约定](EXTENSION_UI_CONTRACT.md)；版本预览、身份/路径、文件树、确认框、跨类型历史和网络错误有专项回归。仍须区分本机通过、未验环境和后续增强，不能用此前通过数替代新问题复现。
原要求来自 [支持范围与扩展方案](SKILLS_AND_MCP_SUPPORT.md) 第 3–6 节及
[最终选型](EXTENSION_OPEN_SOURCE_SELECTION.md) 的实施顺序；本表区分代码、自动化证据和环境验收。
WeKnora 再次复核后的架构决定、现代协议交互/弃用差异见 [最终决定第 3.5 节](EXTENSION_OPEN_SOURCE_SELECTION.md#35-再次复核后的最终决定2026-11-13)。该复核不将尚未实现的完整规划项改判为完成。

## E45：交接后的全面复审收尾（2026-11-16）

本轮从会话 `01a1ae7e-9fe1-7993-941c-f31e7dcfcde7` 的中断点继续，恢复主线程和三路审查记录。当前共确认并处理 **15 项 P2、1 项 P3**：原会话 13 项，加交接后的 OAuth callback、监听清理和安装状态语义修复。本轮没有新确诊 P0/P1。完整八维度、规范轴/需求轴、逐项 PoC、原子补丁、假警报和回归矩阵见 [工作区审查](WORKSPACE_REVIEW_2026-11-16.md)。没有 reset、提交或推送工作区历史修改。

| 发现 | 证据链 | 结论与处置 |
|---|---|---|
| 构建四表没有统一配额 | 私人意图、共享构建、完整锁及产物未进入 records/metadata 账本，小配额下仍可增长 | 【确凿证实，已修】记账 1.7；完整身份/共享作用域、终态预留、超额原子回滚及存量升级重算；先建构建表再初始化账本 |
| 等写锁后过期 owner 仍更新 | 检查时间取在 `BEGIN IMMEDIATE` 等待前；lease 在等待期间过期，旧 owner 仍 heartbeat/finish/fail | 【确凿证实，已修】拿到写事务后取时，并约束有效 lease、generation 和活动状态 |
| 构建连接保留清理被外键阻断 | 删除连接后 `extension_build_intents.asset_id` 阻止硬删资产，整个 GC 事务回滚 | 【确凿证实，已修】事务内解除终态引用并保留 removed；非终态、其他用户缓存和旧发布不复活均有回归 |
| 技能回滚源码与删除竞争 | 两个 Manager 在版本查询/读取/CAS 间删除历史源码，可导致非受控错误 | 【确凿证实，已修】完整跨进程锁，缺历史源码受控 422，保留当前版本 |
| 网页例外保存与运行时不一致 | 部署接口接受运行时禁止的 IP/本地域名并返回 200 | 【确凿证实，已修】复用运行时 hostname 校验，七类非法输入 422 且版本不变，合法扩展例外保留 |
| MCP DNS 后撤权仍发送旧请求 | HTTP/SSE 的请求 hook 在 DNS 前，缺最后发送围栏 | 【确凿证实，已修】静态/OAuth 凭据和清凭据/停用八组合回归；两传输共用发送前配置、凭据、lease 和取消检查 |
| 七项界面状态/草稿缺陷 | 旧状态覆盖取消、未知误报关闭、部分保存重写定义、中断后后续写、重复验证登记、手工包草稿丢失、旧列表抹掉新任务 | 【确凿证实，已修】八个修前失败的 TSX 回归全部转绿，当前全部前端测试重跑通过；草稿/部分保存/中断另补真实页面证据 |
| legacy SSE 取消订阅没有到达远端 | owner 停止后，SSE SDK 的 `post_writer` 仍在后台发送；观察 owner guard 曾拒绝队列中的 `resources/unsubscribe`，远端计数保持 0 | 【确凿证实，已修；SSE 保留 best effort 边界】清理阶段保留同源、资产版本和网络策略检查，暂时跳过已停止观察 job 的 owner 检查，并把 cleanup 许可保持到 MCP client context 关闭；streamable HTTP 要求远端 unsubscribe，SSE 以关闭会话、取消观察和释放租约为最终清理事实 |
| OAuth callback 在 DNS 后仍可能发送已撤销 client secret | `complete_authorization` 的 token exchange 使用 `GuardedTransport`，但没有 `request_guard`；在 `NetworkPolicy.resolve` 后注入本地 disconnect，底层仍发出带 `Authorization` 的请求 | 【确凿证实，已修】token exchange transport 加 `request_guard=storage.check`，发送前再次验证资产版本和 OAuth lease；断开竞态专项通过且断开后 exchange 次数为 0 |
| 安装状态名称缺语义角色 | 自动审计将通用 div 的 aria-label 列为不能判定 | 【P3，已修】使用有名称的 group，内部 status 保留；页面审计此项不再出现 |
| 构建回收升级测试拿不到可回收行 | 测试在 `finish` 后留下 `extension_build_intents.state='queued'`；生产回收器按设计保护仍等待发布的构建，因此 `reserve_collection()` 返回 `None` | 【测试前置条件误报】保留生产保护；测试先取消待发布订阅，再验证孤儿构建的父子记账回收 |
| OAuth 初始化心跳是否允许自有刷新 | 延迟 `TokenStorage.set_tokens` 让 heartbeat 落在 token 提交与观察基线之间；独立专项和全量回归均通过，外部编辑仍被版本围栏拒绝 | 【证伪为假警报】保留初始化阶段只续租、不推进外部凭据基线的设计 |

最终隔离后端全仓命令：

```sh
rtk proxy .venv/bin/python scripts/run_isolated_checks.py pytest -q tests
```

结果为 **1463 passed / 4 skipped（453.05s）**。4 个跳过项仍是原有需要显式测试镜像的 opt-in 容器用例，不计为通过。补强真实客户端关闭/退订尝试后，观察协议整文件和三份 workspace 回归共 **44 passed（38.49s）**，不与全量相加。当前前端全部 **16 组 / 298 passed**；最后语义角色补丁后相关三组 **46 passed**，TypeScript 和正式 Vite 构建通过，保留既有大 chunk 警告。

当前构建页面的发现与安装验收已重跑并扩至 **61 项通过**，包含包草稿关闭/切类型、取消保留/确认放弃、成功提交清标记，以及真实定义已提交后凭据失败只重试凭据、中断等待不继续后续凭据写入。网络设置浏览器另有 **16 项通过**。两套均为隔离真实 HTTP/SQLite，自动无障碍 **0 violations**，分别保留 **1 incomplete** 对比度项；无浏览器运行错误。目录/构建上游为受控响应，不将其计为真实包安装或外部业务工具执行。脚本在动作前刷新浏览器引用，并等待主题过渡和明确控件状态，避免把自动化时序误判为产品问题。

当前源码另以一次性 SQLite 重跑 `acceptance_mcp_package_builds.py --approve-test-proxy-dns`：`@modelcontextprotocol/server-memory`、`@modelcontextprotocol/server-everything`、`mcp-server-time`、`mcp-server-fetch` **四包全部真实构建、握手和读取目录通过**，分别为 **9 / 22 / 3 / 1 工具**。npm/PyPI 各一个包在首次完整锁保存后中断并按相同锁重试；跨用户缓存与个人连接隔离、禁 lifecycle、宿主测试 canary 缺失、uid 65534、真实取消和资源限制、过期 lease 回收/有效及其他实例保护、活动连接保护缓存和无引用标签回收均通过，**0 测试孤儿容器**。准确包源例外只在隔离测试进程生效；开发配置未改，真实供应方业务副作用、技能容器和生产 Linux/OIDC 仍各自验收。

## 当前证据和缺口

| 规划要求 | 当前事实与直接证据 | 判定 / 后续动作 |
|---|---|---|
| 保留旧技能、显式 schema、手工创建、历史版本与回退 | `core/agent/*`、`skill_review.py / validations.py`；旧技能历史差异与实际 spawn 合成验证 API/UI 通过 | E22–E23 已交付版本比较及绑定代码/运行时的合成记录；业务 `not_run` 不自动改为真实业务已验证 |
| 标准 SKILL.md、资料/二进制资产、按需激活和受控脚本 | `bundles.py`、`agent_tools.py`；目录/多文件与 ZIP 共用检查、实际浏览器目录上传、攻击包与摘要测试 | E21 已交付本地目录/多文件产品入口；只读取上传字节，不读取宿主路径或自动安装依赖 |
| 用户安装、不可变版本、升级/回退、公共 BOT 个人隔离 | `store.py`、`service.py / version_diff.py`；完整身份、安装 CAS、公共模板、文本/二进制差异与预算回归 | 当前链及 E22 已验证；省略内容也校验摘要，差异结果不授予执行权限 |
| 按部署运行时判断 Python/Bash/Node/额外 CLI 能力 | E28 `script_runtime.py`：固定 digest/命令/profile、无网/只读/非 root/无挂载；E30 加入固定版本/脚本/运行时的合成验证登记、明确确认、执行、取消和个人历史 | 本机 Bash/Node 协议、双进程及双 HTTP worker、真实 UI 已验；测试文件不发布，原 Python 与业务 not_run 保持；见 [验证设计](EXTENSION_VALIDATION_DESIGN.md)。E30 真实 Docker 创建仍只读失败，额外 CLI 需逐镜像验收 |
| MCP 现代 HTTP、历史 HTTP/SSE、受控 stdio | 官方 SDK 2.3.0；合成 TCP 服务、正常/异常调用和实际 Docker stdio | 已通过当前矩阵；不是任意自定义传输适配器或桌面本地 MCP 桥接 |
| 静态凭据、个人 OAuth、机器/企业授权及撤销 | `secrets.py / oauth.py / machine_auth.py / revocation.py`；个人 PKCE/刷新，机器 Basic/Post 与私钥 JWT，企业两步 ID-JAG、固定 issuer；本地原子失效和显式 RFC 7009 撤销 | E27 已实现；真实 TCP/双 HTTP worker/取消/失败/版本及界面证据见 [认证设计](EXTENSION_AUTH_DESIGN.md)。企业用户手工提供 IdP subject token；其自动登录/续期与云身份适配列为后续增强，真实供应商另验 |
| Tools、Resources、Prompts、补全、Schema/结果限制和取消 | `mcp_runtime.py`；普通操作及 E24 现代/历史输入的真实 TCP、schema 漂移、分页、取消和契约回归；资源/提示交互 RPC 已修正为显式交互超时 | 本机操作与输入链有证据；日志按协议弃用与隐私边界单独处理，不保存任意远端日志文本 |
| 有期限监听、目录失效及数值进度 | `observation.py / observation_store.py / activity.py`；实际协议/确认范围、最多 8 个明确 URI、15 分钟监听、租约接管、revision CAS、旧策略停用、进度/取消 UI | E25 已落地；partial ACK/不可信 URI、graceful 末通知、legacy 周期核对、满额失效及双 HTTP worker 有本机证据。legacy 无瞬态零丢失承诺，真实网络/代理断线和 Docker 新镜像未验 |
| 现代补充输入 / 历史 elicitation | `inputs.py / interaction.py`、正式 Inbox；90 秒单题/180 秒整次、4 轮/8 题、受限表单和 HTTPS 主动链接；加密问题/答复，原 owner 一次消费 | E25 已补真实双 HTTP worker 发起/答复及资源/提示慢输入回归；Docker 新镜像仍受 daemon 只读阻塞。原 owner 崩溃不迁移或重放工具调用 |
| 受控 roots / sampling | E29：个人默认关闭、独立确认、现代显式多轮与历史回调；仅共享配置 URI，纯文本模型输入/输出分别确认，SQLite 跨进程并发和滚动尝试预算 | 本机 HTTP/SSE、双进程预算、真实模型协议 TCP 和产品浏览器通过；见 [资源权限设计](EXTENSION_CLIENT_RESOURCES_DESIGN.md)。不提供宿主目录挂载、上下文采集、多模态或模型工具；真实提供商与最终镜像未验 |
| 全局/用户/连接容量与故障语义 | E26 已将运行时/API/UI 接入 `McpAdmission`；全局 32/64、本人 4/8 的执行/等待和连接预算、短租约、启动窗口、退避/熔断及单一探测；真实三进程竞争、双 HTTP worker、写入后 429/503 不重放、浏览器验证通过 | 本机实现已验，见 [容量设计](EXTENSION_ADMISSION_DESIGN.md)；E26 历史 20 模块 342 passed / 2 skipped，当前汇总见收尾清单。显式 Docker stdio 曾因 daemon 只读失败，不能宣称当前镜像已验 |
| SQLite 事实、完整身份、配置版本、跨 worker 失效、可恢复任务 | `store.py` 及扩展/租约/任务回归；前序 Docker 双 worker 共享 SQLite/CAS；E25 本机双 HTTP worker 输入答复与监听接管 | 扩展事实链有证据；E24/E25 最终 Docker 链未验，AgentRun/旧业务审批仍有进程内状态，不能宣称任意 worker 可接续整个 Agent。PostgreSQL/Redis/多机按用户要求延后 |
| 用户可找到并恢复崩溃导入任务 | 本人任务列表、完整身份隔离、keyset 分页、恢复/取消和用量界面已交付；API 与独立浏览器验证实际恢复/取消，不自动安装或扩大绑定 | E20 已完成本批验收；浏览器分页使用受控首屏 limit=2 和真实后续 cursor，不外推为所有数据量均验收 |
| 引用释放后清理文件、崩溃恢复与发布竞态 | `maintenance.py / quotas.py / package_accounting.py / retention.py`；包预留、真实进程竞争、SIGKILL、不可读盘点、Token 轮换、保留清理及输入过期擦除回归 | 当前逐模块回归通过；E21–E23 镜像双 worker 是历史证据。逻辑配额不等于物理磁盘硬限额；磁盘满时擦除仅尽力而为，恢复后维护补偿；跨路径 rebind 工具尚未提供 |
| 精选来源、市场发现、固定版本、个人私有授权 | E28 固定 commit/ZIP/Ed25519；E31 skills.sh 与官方 MCP Registry 搜索、固定 GitHub 解析/预览/导入、MCP 草稿；私有 GitHub/GitLab/ZIP 的个人 AES-GCM 令牌、模板/请求/发布/恢复复核 | 公开只读市场、合成来源/真实 TCP 双 worker 与产品浏览器通过，见 [市场设计](EXTENSION_MARKETPLACE_DESIGN.md)；实际私有供应方令牌未验，通用 Git 安装器/动态命令和提交签名不在交付范围 |
| 我的扩展、个人/公共模板、保存/授权/测试分开和异步恢复 | 管理页/ConsentGate/MCP Inbox 与监听/活动页；E34 全部 12 组前端 239 passed；技能/MCP 两个顶层 TAB，容量/个人操作记录独立；文件树/被动 Markdown/版本预览和统一确认保留 | 当前入口有本机证据；跨类型历史按完整身份隔离，旧库补齐不跨身份；迟到响应不覆盖当前页。后续协议能力仍须配套交互 |
| 依赖锁、最低 Python 版本、可重复构建与文档 | `uv.lock`、requirements 哈希锁、前端锁；E31 最低 3.11/3.12 相关 8 模块各 146 passed。收尾新建生产环境按锁安装 69 包，前端冻结锁重新构建与交付 HTML/JS/CSS 完全一致 | 本期干净锁定安装/构建通过，当前全仓结果见收尾清单。E24 diskfull 与当前 Docker 只读失败保留，不将旧镜像称为当前修复镜像 |
| 真实提供商、Linux 生产隔离/OIDC、压力与跨机故障 | 当前以隔离合成服务、macOS 进程与 Docker 探针为证据 | 未完成生产验收；Linux/OIDC 生产验收和多机/多 Pod 按用户先前顺序处理，当前不据此停止单机多进程及可独立完成的代码任务 |

## 本轮落地与下一顺序

1. 已补齐包回收、保留期、发布/恢复与回收互斥；删除资源同步取消未结束任务。
2. 已补齐来源与 stdio 模板的编辑、停用、CAS 接口和界面，以及 MCP 连接启停入口。
   已同步排除 Git/Docker 中的运行数据；实际合成 Docker 上下文验证通过。
3. 已完成 E18–E20 配额/保留/导入恢复和 E21–E23 目录/版本差异/合成验证；各批单次全量、Docker 与浏览器结果保留为对应源码的历史证据。
4. E24 已实现现代输入、历史 elicitation、短期加密等待与会话表单。本机全部模块逐批 933 passed / 2 skipped；3.11/3.12 受影响模块各 161 项、前端 3/55/6 项和实际 Inbox 浏览器通过。最终 Docker 构建受环境只读阻塞，后续恢复可写后补新镜像双 worker HTTP，保持正在运行的用户容器和数据。
5. E25 已按协议版本处理有期限监听/进度/清单变化，修复 graceful 尾通知、legacy 断流可观测性补偿、旧轮进度、资源/提示慢输入、配额导致失效回滚和初读异常外溢；结果以实施记录为准。Docker 新镜像仍待环境恢复。
6. E26 已接入连接级预算、有限等待、启动频率、退避/熔断、唯一恢复探测及状态界面；20 秒活动租约/3 秒续租、取得写锁后取时，取消/撤权/崩溃不重放工具。本机跨进程、协议失败和浏览器通过；会话/补全超时、OAuth 初始化心跳、活动额度阻断排队、组件 key 冲突、原生取消线程交接及校验清理前提前释放名额已修复。最终 3.13 相关模块 342 passed / 2 skipped，最低 3.11/3.12 各 134 passed。新增设计/API/运维和实测矩阵见 [容量设计](EXTENSION_ADMISSION_DESIGN.md)。Docker stdio 重试仍因 overlay2 只读失败，保留未验状态。
7. E27 已实现机器/私钥 JWT/企业 ID-JAG，以及显式远端 revoke：先原子断开，再以短期加密快照请求；失败、部分成功和结果未知不冒充撤销成功。补齐具名字段、统一保存、失败后重读状态及主动重试界面；另修旧配置默认值误清凭据、事务外旧配置比较和 legacy 取消清理窗口的新问题分配。各版本与实测结果见 [实施记录](EXTENSION_IMPLEMENTATION.md)。
8. E28 已实现 GitLab/固定 ZIP/Ed25519 来源、来源升级、发布事务围栏，以及部署 profile 的容器脚本协议、专用确认和当前 Agent 产出。本机测试和真实 UI 通过，Docker 探针仍只读失败；见 [来源与运行时设计](EXTENSION_SOURCE_RUNTIME_DESIGN.md)。不开放宿主脚本或动态依赖安装。
9. E29 已交付 Roots/Sampling 兼容边界：只共享明确工作区 URI，模型输入和结果分开确认；个人完整身份、当前版本及跨进程预算。最终 3.13 的 15 模块 335 passed，3.11/3.12 各 8 模块 187 passed，8 组 TSX 160 passed、正式构建和实际浏览器通过，见 [资源权限设计](EXTENSION_CLIENT_RESOURCES_DESIGN.md)。未将 Roots 当宿主文件访问，也未开放模型工具或会话上下文。
10. E30 已接入非 Python 容器脚本合成验证，补齐原子过期领取、持续取消和旧 owner 不能取消新 lease 的围栏。最终 3.13 的 8 模块 254 passed / 2 skipped，3.11/3.12 各 4 模块 56 passed / 1 skipped；TSX 171、正式构建、双 HTTP worker 与实际浏览器通过。两项跳过均为真实容器 opt-in，E30 独立 Docker 探针仍 exit 125；见 [本批验收](EXTENSION_IMPLEMENTATION.md#e30-非-python-合成验证验收2026-11-13)。
11. E31 已交付 skills.sh / 官方 Registry 搜索、固定技能预览和明确导入、MCP 连接草稿；个人私有来源、加密令牌与完整身份、下载/模板/发布事务围栏。两真实 HTTP worker 验证在途撤销不发布和共享市场预算，公开只读接口及真实产品页面通过；详见 [市场与私有来源设计](EXTENSION_MARKETPLACE_DESIGN.md) 和 [本批验收](EXTENSION_IMPLEMENTATION.md#e31-市场发现与私有来源授权验收2026-11-13)。不开放任意 Git URL、供应方安装命令或自动依赖安装。
12. 当前转入 [本期收尾](EXTENSION_CLOSEOUT.md)：全仓集成回归、锁定构建、文档和交付核对。企业自动 IdP 登录/subject token 刷新、专用云身份适配已列为 [后续增强](EXTENSION_ROADMAP.md)。旧 AgentRun/业务审批进程内状态保持原路由约束。最终 Docker 新镜像待环境可写，Linux/OIDC 生产最后，多机/多 Pod/PostgreSQL/Redis 后续。真实私有来源和认证供应方需使用独立测试账号逐项验收，公开市场读取不替代它们。

## 本次协议复核补充的回归要求

下表将原建议转为实际回归映射；历史 E24 与当前 E25 总数分别记录，不重复累计。SDK-only 探针不算产品验收。

| 回归映射 | 断言与当前证据 |
|---|---|
| `test_tcp_input_answer_uses_owner_and_never_replays_effects` | 现代 HTTP/历史 HTTP/SSE × accept/decline/cancel；现代确认两次协议调用、效果一次，负决议不续传；46 项 TCP 内已通过 |
| `test_cancelling_wait_clears_input_and_never_resumes_remote_call`、`test_declared_defaults_do_not_fill_a_missing_required_answer` | 取消与缺失 required 不自动接受；输入到期、密文清理与迟到答案另由存储/维护回归覆盖，已通过；物理磁盘满擦除不作保证 |
| `test_public_bot_inputs_are_private_to_full_identity`、`test_two_real_workers_answer_once_and_only_invocation_owner_consumes` | 同 subject 的其他 issuer/tenant 不可答，同身份其他 worker 可答、仅原 owner 一次消费；真实 spawn 及 E25 双 HTTP worker 输入答复通过，Docker 新镜像未验 |
| `test_round_limit_and_oversize_state_do_not_keep_polling`、`test_tcp_waiting_revocation_fences_answer_and_reclaims_input` | 连续多轮/超大状态及工具策略/实际委派绑定/凭据变更阻断；state-only 与定义漂移也单独覆盖，已通过 |
| `test_tcp_mixed_modern_batch_rejects_before_any_form`、`test_tcp_legacy_refusal_rejects_later_questions_without_reusing_answer` | 默认未启用的 mixed roots/sampling 在创建输入前拒绝；legacy 首次负决议后再问返回 INVALID_REQUEST、不新增行，已通过；E29 显式启用后的成功/拒绝矩阵另列于专项设计 |
| `web/scripts/test-mcp-input.mjs`、`test-mcp-input-inbox.mjs` | 真实 TSX 55/6 项通过；目标切换/重复提交/失效/错误恢复、401/403 停轮询与已处理问题不复现；实际浏览器另验 |
| `test_tcp_observation_refetch_invalidates_tools_and_cleans_owner`、`test_tcp_graceful_close_drains_last_notice_before_relisten` | modern/legacy HTTP/SSE 的变化、重取、合并、退订；graceful 最后通知先失效，再重建，不自动恢复工具授权 |
| `test_tcp_partial_ack_and_untrusted_update_read_only_honored_parent`、`test_tcp_tools_notice_at_exact_quota_still_invalidates_catalog_and_policy` | 只读已批准且获确认的父 URI；满额度计数 9→10 仍失效目录和旧策略；旧 owner 不覆盖新 owner |
| `test_progress_from_old_leg_and_after_completion_never_overwrites_new_leg`、`test_worker_initial_read_error_terminates_only_that_watch` | SQL 与本地 generation 拒绝旧回调；单 watch 读错不取消同组任务，不作为完整 ASGI/真实 diskfull 验收 |

本文件不将未做的功能重新定义为已完成。真实供应商或生产环境的缺失证据也不由单元测试替代。
