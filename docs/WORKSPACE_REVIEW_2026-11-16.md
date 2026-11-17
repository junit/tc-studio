# TC Studio 工作区审查与修复

日期：2026-11-16。审查基线为 `main` 的 `a9e8580005901e05ebf51813c0062242b3e28d84`，覆盖已跟踪修改和未跟踪实现，包含 `core/extensions/`、`apis/extensions.py`、网络设置、技能管理和前端扩展工作区。原会话的三路审查与主线程构建审查一并纳入，继续执行“发现、证伪、确认、修复、回归”，不以历史测试数量代替当前复现。

当前修复包含原会话确认的 13 项问题，以及交接后确认的 OAuth 回调发送围栏、监听清理和安装状态语义。部署范围为单机多进程、共享 SQLite 与同一个 Docker daemon；AgentRun 和旧业务审批继续遵守原有会话路由条件。没有暂存、提交、推送、重启开发服务或向开发者数据库写测试资产。

## 一、八维度评估与证据

规范轴依据现有身份、网络、配额、事务和界面契约；需求轴依据普通用户完成安装、连接、选择工具、用于智能体，以及失败后恢复的实际路径。两轴分开判断，避免将可接受的设计取舍列为安全漏洞。

| 维度 | 规范轴 | 需求轴与当前结论 | 证据入口 |
|---|---|---|---|
| 沙箱与凭据 | 宿主秘密不暴露给技能工具对象；来源、MCP 和授权发送都经过网络围栏 | 确认 MCP 请求及 OAuth callback 的 DNS 后撤权窗口，已修；既有沙箱/RPC 保护继续有效 | `mcp_runtime.py`、`oauth.py`、`test_workspace_extensions_review.py`、既有 executor 回归 |
| 鉴权与门禁 | 完整 issuer / tenant / subject；共享定义、个人安装、秘密和授权分别管理 | 未复现公共智能体串读和自动工具授权；新工具仍默认关闭，写操作逐次确认 | `store.py`、`secrets.py`、`agent_tools.py`、setup/API/身份回归 |
| 并发与状态机 | owner、generation、lease、CAS 和前端请求代次必须共同约束迟到结果 | 确认等写锁后过期 owner、取消被旧状态覆盖、重复验证登记等问题，已修 | `builds.py`、`McpPackageInstallPanel.tsx`、`SkillReviewPanel.tsx` |
| 输入与资源限制 | 请求体、归档、schema、下载和元数据分别有界；取消/失败需可在配额边界完成 | 确认构建四表遗漏统一计量，记账升级至 1.7；原有包路径、链接、解压量及请求上限保留 | `quotas.py`、`build_schema.py`、`build_recipes.py`、quota/build/API 回归 |
| 渲染、布局与人体工学 | 复用设置弹窗、公共按钮、固定页脚、焦点和离开确认；不可信文本不执行 | 两个顶层 TAB、常用/高级分层、紧凑工具目录符合当前流程；确认手工包草稿、部分保存和安装状态语义问题并修复 | [交互契约](EXTENSION_UI_CONTRACT.md)、前端组件回归、隔离浏览器 |
| 持久化与幂等 | SQLite 是任务事实来源；发布、删除、配额和外键处理保持事务完整性 | 确认删除自动构建连接后阻断 GC，以及技能回滚/删除源码竞争，已修；关闭页面继续保留后台任务 | `retention.py`、`bot_manager.py`、三份 workspace 回归 |
| 依赖与环境 | 保持锁定依赖；区分本机、Docker、供应方和生产证据 | 本轮无新增应用依赖；正式构建通过；大 chunk 提示和生产环境边界保留 | `uv.lock`、前端锁、构建命令、[收尾清单](EXTENSION_CLOSEOUT.md) |
| 防御有效性与产品对齐 | 拒绝规则优先，保存状态应可在运行时使用；竞品事实按固定来源比较 | 确认网页例外接受运行时禁止来源，已修；参考产品的日常连接/工具选择和诊断分层，不据文档声称运行过竞品 | `network_settings.py`、[产品参考](MCP_SESSION_PRODUCT_REFERENCE.md)、[WeKnora 复核](WEKNORA_API_RECHECK.md) |

设计判断：共享 SQLite 和后台构建适用于本次单机范围；构建规格、共享产物和个人安装意图分表，支持跨用户复用公开材料而保持个人权限。普通流程把“已添加、已连接、已选择工具、已用于智能体”分别显示，监听和容量诊断放在管理员低频入口。几十个工具通过搜索、20 项分页和详情查看保持可操作性。上述判断有当前代码及本机流程证据，人体工学仍不能由自动检查推导为所有设备和辅助技术均已验收。

## 二、P0 与 P1 的证据判定

本轮没有新确诊达到 P0 / P1 证据标准的问题。两个 DNS 后撤权缺陷按 P2 处理：复现需要已经批准的连接或授权服务器、有效凭据，以及 DNS 等待期间的本地撤销；实证是撤销后继续发送，发送目标仍受原来源、同源与网络策略限制。没有建立任意目标取得密钥、公开 HTTP 越权或远程代码执行的攻击链。

安全修复不依赖把轮询周期调短。`McpRuntime.connect` 在请求 hook 和 `GuardedTransport.request_guard` 都校验当前配置、凭据、lease 及调用取消条件；OAuth callback 的 token exchange 单独接入 `storage.check`。前者覆盖 HTTP/SSE、静态/OAuth 凭据及清凭据/停用组合，后者覆盖回调已领取但 DNS 期间断开的情况。

最小复现保留在 `tests/test_workspace_extensions_review.py`：执行真实运行时或 callback，等待网络策略完成解析前同步改变凭据/配置或断开授权，再观察底层发送与真实 TCP 服务。修复前可发出旧请求；修复后该窗口的底层发送数为零。测试只使用隔离数据及合成秘密，不访问真实账户。

## 三、已确认的 P2 与 P3 修复

### 后端状态、资源与生命周期

| 编号 / 级别 | 根因和修复前证据 | 原子修复与回归 |
|---|---|---|
| B01 / P2 构建配额遗漏 | builds、intents、resolutions、artifacts 不在统一 records/metadata 账本；小额度下新增意图、完整锁和共享构建仍可写入 | `build_schema.py` 将建表提前；`quotas.py` 1.7 加四表触发器、完整身份/共享计量及有界终态预留，升级重算存量；超额写入整笔回滚。`test_workspace_build_review.py` 前四项覆盖额度与升级/回收 |
| B02 / P2 过期 owner 继续更新 | 时间在等待 `BEGIN IMMEDIATE` 前取得；拿到写锁时 lease 已过期仍可能 heartbeat/finish/fail | `claim`、`heartbeat`、`finish`、`reserve_collection` 在取得写事务后取时；`fail` 校验活动状态、lease、generation 和期限。三参数回归确认旧状态不被改写 |
| B03 / P2 保留清理被外键阻断 | 自动构建连接逻辑删除、越过保留期后，intent 的 `asset_id` 外键导致 `FOREIGN KEY constraint failed`，整个 GC 回滚 | `retention.py` 同事务解除终态引用并保留 removed；非终态继续保护。真实 SQLite 生命周期验证 foreign_key_check、dry-run、另一用户缓存资格和旧发布不复活 |
| B04 / P2 无效网页私网例外 | 部署接口允许保存网页运行时禁止的 IP/本地域名，返回 200；用户获得不可用配置 | `PrivateOrigins` 复用网页运行时 hostname 校验；七类非法输入变 422、配置版本不变，合法扩展内网例外及 CAS 保留。见 `test_workspace_core_review.py` |
| B05 / P2 技能回滚源码竞态 | 两个 Manager 下，查询旧版本后可被删除方先清源码，回滚产生非受控错误 | `rollback_skill` 将版本查询、源码读取和 CAS 纳入同一跨进程锁；已有缺失历史源码返回受控 422，当前版本保留。见同文件两个源码回归 |
| B06 / P2 MCP 撤权发送窗口 | HTTP/SSE 客户端 hook 位于 DNS 前，静态凭据缺最后复核；DNS 后清凭据或停用仍可发旧请求 | `mcp_runtime.py` 给两个传输接入同一个发送前 guard，保留配置/凭据版本、OAuth lease 与外部 guard。八组合真实运行时回归通过 |
| B07 / P2 OAuth 回调发送窗口 | callback token exchange 未传 `request_guard`；DNS 期间 disconnect 后仍能发送 client secret | `oauth.py` token exchange transport 使用 `request_guard=storage.check`；callback 专项确认断开后零 exchange |
| B08 / P2 停止监听阻断自身清理 | job 已停止后的 owner guard 会阻止 legacy unsubscribe；取消又可结束 SDK 的后台 SSE writer | `observation.py` 清理阶段只略过已停止观察 owner 检查，保留资产、运行时版本和网络边界，并保持到 client context 关闭。三个协议组合确认客户端关闭、观察终态和租约释放；legacy 均尝试退订，streamable HTTP 还确认远端收到 |

B01 的个人意图按完整身份计费，共享构建、锁和产物按 issuer / tenant 共享作用域计费并计入部署总量。旧数据超过新限制时允许删除或缩减，新增超额增长才拒绝；逻辑额度不能代替 SQLite/WAL 或 Docker daemon 的物理磁盘管理。

B08 的 `unsubscribe_resource` 等待响应，不能解释为“返回只表示入队”。legacy SSE 使用独立 POST writer，屏蔽 owner task 的取消不能保证兄弟 writer 继续运行。清理最多等待两秒，SSE 退订保留 best effort 语义；本地最终事实是客户端关闭、任务取消和有效调用租约清零，远端持久订阅是否释放由服务方行为决定。

### 界面状态与操作恢复

下列 U01–U07 来自原会话，七个问题对应八项新增受控 TSX 回归；修复前失败日志已从原会话恢复，修复后由当前源码重新执行。U08 来自本次真实页面无障碍复核。

| 编号 / 级别 | 修复前证据及影响 | 当前行为与入口 |
|---|---|---|
| U01 / P2 取消被旧轮询覆盖 | 先发 GET 后取消，状态序列实际为 cancelled、installed | 取消推进读取代次并中止旧 GET；迟到 installed 不改状态或触发安装回调。`test-mcp-package-builds.mjs` |
| U02 / P2 未知状态误报关闭 | 初次渲染即显示“部署未启用”；超时错误分支另由源码确认，修前用例在第一条断言已结束 | enabled 采用未知/开/关三态，超时给独立反馈和局部重试。原失败不外推为已经执行到超时断言 |
| U03 / P2 凭据失败重复写定义 | 定义 PUT 成功、凭据 503 后重试，定义 PUT 数为 2，期望 1 | 定义成功即保存基线和资产，保留失败凭据草稿；重试只继续未完成写入。`ExtensionManagerDialog.tsx` / `test-mcp-setup-ui.mjs` |
| U04 / P2 中断后继续后续写 | 请求 signal 已 aborted 后送达成功响应，仍发一次后续凭据请求 | JSON 解析后再查 abort 与生命周期，迟到成功不能推进保存链。停止等待不回滚服务端已提交事实 |
| U05 / P2 重复验证登记 | 同一渲染前触发两次 run，登记 POST 实际 2 次、期望 1 | `SkillReviewPanel.tsx` 同步 ref 锁与目标代次控制；证据只证明重复登记，未推断重复执行脚本 |
| U06 / P2 手工包草稿丢失 | 包字段在子组件，父弹窗 dirty 不包含；填包名关闭未出现确认 | 草稿通知接父级离开保护，仅成功提交推进基线；只编辑包不启用远程连接保存。关闭/切类型、取消保留与确认放弃均纳入回归 |
| U07 / P2 旧列表抹掉新任务 | 添加返回 202 后，旧列表空快照删除前端新任务行 | 列表读取捕获代次，任务更新推进代次，拒绝旧快照；后台任务并未因此被删除 |
| U08 / P3 安装状态缺语义 | axe 将通用 div 上的 aria-label 列为 incomplete，该容器没有支持名称的角色 | `McpBuildStatus` 使用有名称的 `role=group`，内部状态保留 `role=status`；现有浏览器审计继续验证 |

### 产品布局与取舍

沿用 [统一交互标准](EXTENSION_UI_CONTRACT.md)：技能/MCP 两个顶层 TAB；“我的”和“发现”分别承载管理与寻找；私有来源、运行环境、容量和诊断放低频入口。日常 MCP 使用只需添加、读取目录、选择工具和一次保存个人关联；管理员监听测试不占普通用户必经路径。固定页脚和错误区让保存结果可见，取消默认焦点与草稿确认保护输入。

[官方产品参考](MCP_SESSION_PRODUCT_REFERENCE.md) 保留 2026-11-14 的 Claude Code、VS Code、Cursor 文档来源；[WeKnora 复核](WEKNORA_API_RECHECK.md) 保留固定 commit 的界面和协议代码依据。本轮没有安装或运行这些产品。可借鉴目录搜索/分页、状态分层和普通流程，公共模板的权限、服务端隔离和逐次审批仍由 TC Studio 自身契约决定。

## 四、假警报与有条件的结论

| 怀疑或失败 | 证伪证据 | 结论 |
|---|---|---|
| `PackageBuilds.publish` 直接 INSERT 绕配额 | 写连接在提交前统一执行 `enforce_quotas`，超限整体回滚 | 假警报；真正遗漏是四张构建表未进入账本，已按 B01 修复 |
| 完成构建后无法 GC 就是回收器失效 | 升级测试仍有 queued subscriber 等待发布，回收器应保护它 | 测试前置错误；先取消该意图再验证孤儿回收，保留生产保护 |
| OAuth 初始化自有 token 刷新破坏心跳 | 延迟 token 提交，将 heartbeat 放在提交与观察基线更新之间；专项和全量通过，外部编辑仍被围栏 | 假警报；初始化只续租、不提前推进外部凭据基线 |
| 公共智能体让同 subject 的其他 issuer/tenant 读到个人状态 | scope 查询、SecretVault AAD、安装/关联/输入及现有跨身份回归 | 测试覆盖链路未复现越权；共享定义可见属于产品设计 |
| 私网例外覆盖显式拒绝规则 | runtime 判定拒绝优先；真实网络设置浏览器与后端回归均验证 | 假警报；B04 修复保存可用性，不修改拒绝优先级 |
| 市场文本或包预览能自动执行 HTML/命令 | React 转义、被动 Markdown、manifest 和归档检查，真实页面危险元数据保持文本 | 已测试向量被拒绝；不把市场收录当作信任或执行授权 |
| SSE 未收到退订说明停止后仍保留本地会话 | 观察终态、实际 HTTP client 关闭、有效 lease 归零均独立断言 | 本地清理已验，SSE 远端 ACK 单独保持 best effort 边界 |
| 自动无障碍零 violations 就是所有项符合 WCAG | 自动审计仍有不能判定的对比度项，真实屏幕阅读器与全部设备未验 | 仅报告实际尺寸/主题及审计结果，不宣称完整认证 |

## 五、回归矩阵与交付边界

所有后端检查通过 `scripts/run_isolated_checks.py` 使用一次性源码和数据副本，包含未跟踪源码；真实页面脚本同样自行启动隔离 HTTP 服务并清理浏览器/服务。未读取开发者真实密钥或数据库。

| 检查 | 当前结果与范围 |
|---|---|
| 全仓后端 | `rtk proxy .venv/bin/python scripts/run_isolated_checks.py pytest -q tests`：**1463 passed / 4 skipped，453.05s**。4 项是需显式测试镜像的 opt-in 用例 |
| 补强后端专项 | observation protocol + 三份 workspace 回归：**44 passed，38.49s**；含最后补强的 client 关闭和退订尝试断言，不与全量相加 |
| 前端 | package.json 全部 **16 组 / 298 passed**；最后语义角色补丁后相关三组 **46 passed**；TypeScript 和 Vite 正式构建通过 |
| 发现与安装浏览器 | [验收脚本](../scripts/verify_extension_discovery_ui.py)：**61 项通过**；实际 HTTP/SQLite、合成目录/执行器，含包草稿离开保护、凭据失败只重试未完成部分、已提交定义后中断不继续写凭据；0 violations / 1 incomplete，无浏览器运行错误 |
| 网络设置浏览器 | [验收脚本](../scripts/verify_network_settings_ui.py)：**16 项通过**，实际保存/CAS/重开、拒绝优先、无效输入无写入、390px 明暗布局，0 violations / 1 incomplete |
| 锁与静态检查 | `uv lock --check --offline` 通过；扩展后端、网络设置、workspace 回归及浏览器脚本 Ruff F 通过；OAuth/观察及本次审查测试完整 Ruff 通过 |
| 本机真实 Docker | 当前源码 **四包全部通过**：memory 9、everything 22、time 3、fetch 1 工具；npm/PyPI 各一次完整锁后中断重试，缓存/个人权限、禁 lifecycle、无宿主 canary、uid 65534、真实取消/资源限制、lease 及缓存回收保护全部通过，0 测试孤儿容器。E44 记录保持历史批次身份 |

浏览器使用的目录和构建结果是受控响应，配置、授权选择、保存、故障处理与持久化均走真实页面/HTTP/SQLite。它不替代真实 MCP 工具业务执行。真实 Docker 包验收也只覆盖对应构建、握手、目录和隔离/清理条件，工具访问外部网站、永久业务数据及私有供应方副作用需各自验收。

四包命令：`rtk proxy .venv/bin/python scripts/run_isolated_checks.py /绝对路径/tim/.venv/bin/python scripts/acceptance_mcp_package_builds.py --approve-test-proxy-dns`。该参数只在隔离进程准确批准三个包源的测试 DNS，未修改开发者网络策略；测试只回收本次数据库实例标签，未执行全局镜像清理。

生产 Linux/nsjail/cgroup、OIDC/JWKS、实际企业/私有来源授权、多主机和多 Pod 保持原定后续边界。共享 SQLite 单机多进程实现不引入 Redis；旧 AgentRun/审批进程内状态没有改成任意 worker 接续。前端仍有既有超过 500 KiB 的 chunk 提示，未实施拆包优化。

本次代码复审与本机可独立完成的修复、回归结果应与生产验收分别判断。后续环境结果不能由这份本机报告自动推导。
