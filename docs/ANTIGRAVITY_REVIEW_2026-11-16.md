# Antigravity 工作区审查报告独立复核与修复记录

日期：2026-11-16。仓库：`/Users/wifibaby4u/IdeaProjects/tim`。分支：`main`。基线 HEAD：`a9e8580005901e05ebf51813c0062242b3e28d84`。

复核对象：`/Users/wifibaby4u/.gemini/antigravity-cli/brain/bf847ace-d304-4422-9cea-4accfde807ac/workspace_code_review_report.md`。原报告保留，本文件记录独立结论、代码处理和本轮验证。

> **第二轮更正（同日）**：用户补充清单确认第一轮仍有遗漏，详见[第二轮复核、证伪与修复](ANTIGRAVITY_FOLLOWUP_2026-11-16.md)。D-02 的活跃 OAuth fence、D-10 的个人包账释放、D-15 的实际工作区产物、L-02 的显式 challenge、L-04 的异常组/URI、L-20 的 legacy 打开、C-20 和 H-01 的前端契约已补齐。下表相应行同步更正；文末 1774/333 等数字是**第一轮历史结果**，当前最终结果以第二轮记录为准。

## 结论与证据规则

原报告确实指出了 OAuth、目录失效、配额、回收、文件发布、运行上下文和前端状态处理等可复现缺陷；但将多项源码推演、性能猜测、兼容范围和维护性意见都标为“实锤确认”，证据强度不足。不能把表中所有行理解为独立安全漏洞，也不能把“含常量”直接理解为缺陷。

正文实际有 **96 个编号**：D-01–16、L-01–25、C-01–20、U-01–10、H-01–12、F-01–13。其中疑似问题 83 项、原报告的证伪项 13 项。总览称 U 类 14 项，正文只有 10 项。一个编号经常包含数个不同结论，下面分别说明已修部分和保留部分，不以单个状态掩盖差异。

- **已修复**：复核中确认具体错误路径，已改代码并有对应回归；并不代表同一行中所有性能或生产后果均被实测。
- **条件性**：需要指定坏数据、部署或时序条件；写明必要条件，不泛化为必现。
- **设计选择**：现有行为符合明确的权限、隔离或产品范围；不据此放宽边界。
- **静态风险**：有可维护性或潜在性能依据，但尚无故障/延迟基准，不沿用原报告 P1/P2 结论。
- **假警报**：给出可检查的反证，证明所声称的路径不能由该理由推出。
- **未验证**：缺少真实 Docker、生产 Linux 或实际外部服务证据。

测试始终使用源代码隔离副本、临时 SQLite、虚构身份与测试凭据。不读取真实配置/令牌/开发者数据库，不重启开发服务，不扩大部署白名单。保留既有工作区修改，未提交或推送。

## 验证索引

表中测试索引对应以下文件，函数名可直接检索；最终统一执行结果见文末。

| 索引 | 测试或验证文件 | 主要覆盖范围 |
| --- | --- | --- |
| A | `tests/test_antigravity_auth_review.py` | OAuth 刷新目录、固定 issuer、scope、并发租约、回调 state |
| B | `tests/test_antigravity_build_review.py` | 镜像标签、轮转扫描、intent 配额、共享桶、错误文案、满配额删除 |
| I | `tests/test_antigravity_api_review.py` | 撤销、旧密钥、任务视图、导入补偿、版本归档/恢复、上传、历史 fingerprint |
| S | `tests/test_antigravity_storage_review.py` | SQL trace、真实 SQLite 连接次数、列表和目录批量读取 |
| E | `tests/test_antigravity_extensionrun_review.py` | 凭据变更后的继续、配置变化拒绝、共享模板去重 |
| R | `tests/test_antigravity_runtime_review.py` | stdio 预算、超时熔断、目录复核、SSE、日志、企业认证撤销 |
| M | `tests/test_extensions_machine_auth.py` | 本地真实 TCP 授权端点、缓存过期、撤销和多进程认领 |
| P | `tests/test_antigravity_sampling_review.py` | 合法收尾帧、DNS 固定、真实本地 TCP 重绑定对照、schema、回调异常 |
| K | `tests/test_antigravity_package_review.py` | 市场安装分支、包计量/完整性、来源、取消、BOM、差异、验证预算 |
| Z | `tests/test_antigravity_archive_review.py` | PAX 声明长度、对象放大、嵌套、稀疏解析、正常 GNU/PAX 长文件名 |
| G | `tests/test_antigravity_agent_review.py` | Agent 最后一步、委派、历史锁、策略、RAG 迁移、文件导出、记忆、版本 |
| Q | `tests/test_antigravity_permissions_review.py` | 配置/执行权限分离、共享模板、禁用能力、下载作用域、验证并发认领 |
| T | `tests/test_antigravity_acceptance_scripts.py` | 验收脚本有/无 RTK 的 CLI 兼容性 |
| V | `tests/test_antigravity_model_config_review.py` | sampler/Agent 实际交给模型客户端的 URL、区域/自定义地址与默认兼容 |
| W | `web/tests/antigravity-review.test.ts` 及 `web/package.json` 的全部 `test:*` | 前端状态、超时、草稿、复制、可访问按钮、安装、历史源码、确认框 |
| UI | `scripts/verify_extension_discovery_ui.py` | 隔离构建后的真实浏览器/HTTP/SQLite 流程，外部 provider 与 Docker 执行使用 fixture |

## D：设计问题逐项复核

| 编号 | 结论 | 独立证据、处理与边界 |
| --- | --- | --- |
| D-01 | 已修复 | `secrets.py` 在同一次令牌写事务内，仅对旧凭据基线和目录 revision 仍一致的目录推进 `credential_version`。显式配置变更和真正远端 drift 仍保持 stale。A 的刷新/预先失效对照覆盖，不能用无条件刷新目录掩盖撤权。 |
| D-02 | 第二轮补齐；保留条件性冲突 | 第一轮仍会因兄弟刷新误杀活跃调用/观察，且握手持 lease。第二轮在有效 token 可固定时于握手前释放 lease，活跃 OAuth runtime/watch/input fence 忽略单纯刷新世代，显式配置/改密/禁用仍撤权。获取/刷新及排队 admission 仍保守互斥，等待者可能需重试，不能保证任意同时启动均无冲突；正反例见第二轮 OAuth 记录。 |
| D-03 | 确认同步 I/O；静态性能风险 | `NetworkPolicy` 的实时撤销检查和若干异步路径仍访问 SQLite/文件。D-07 已减少重复 DDL 和 N+1；这些是操作计数证据。没有生产事件循环延迟、锁等待和负载基准，不能证明报告所谓 P1 卡顿，也未用长期策略缓存削弱即时撤销。 |
| D-04 | 已修复 | `build_recipes.py` 将提交后的镜像标为 runtime，保留 build lease 标记供孤儿扫描；`build_maintenance.py` 使用持久化有界轮转游标；`reserve_collection` 推进 `updated_at`，失败队首不长期独占窗口。B 覆盖超过 32 张旧引用镜像与失败轮转，Docker CLI 为替身。 |
| D-05 | 已修复 | `builds.py` 将个人终态 intent 的 24h 回收与共享 build 回收分开；所有者仍持有效产物权限时保留。B 验证另一用户继续使用同一 build 时，原用户无用 intent 仍能回收。 |
| D-06 | 已修复 | `quotas.py` accounting 升至 1.8，共享 build/resolution/artifact 只计部署总量，个人 intent 计完整 issuer/tenant/subject；不再占管理员共享资产的个人桶。B 和既有 build 配额测试覆盖。 |
| D-07 | 已修复明确放大路径；剩余优化为静态项 | `ExtensionStore` 用 PID/路径/设备/inode/schema/accounting 版本的有界缓存跳过热构造 DDL；`public_assets` 共用读事务，catalog 批量读 policy。S 用 SQL trace 及 24 资产、128 工具请求的连接数断言，未把连接减少等同生产吞吐提升。按 ID 取版仍有有界列表过滤，100 版上限内可用。 |
| D-08 | 已修复 | `ExtensionRun.authorized_call` 显式审批后只接纳定义完全相同的凭据版本推进，并继续检查关联、能力及目录；定义变化仍报冲突。E 验证接受仅凭据变化、拒绝 URL/定义变化；缺目录路径仍先要求同步，未绕过工具审批。 |
| D-09 | 设计选择；缓存效率待测 | 当前 build key 含完整 runtime spec，产物里也固定 command/secret names。同包不同参数可能重复构建，源码可以确认。直接从 key 删除参数会导致不同 intent 共用错误的运行定义；需先分离镜像层缓存和 runtime artifact 才能优化。本轮保留正确性，不宣称已完成镜像去重。 |
| D-10 | 第二轮补齐个人包账 | 第一轮补偿无版本空壳但遗漏 `extension_blob_owners`。第二轮失败导入立即释放当前 owner 无引用 digest 的个人账；已提交/保留版本、live import 和其它 owner 引用保持，全局物理库存仍待 GC。I 及 followup contracts 验证失败释放与已发布保留。 |
| D-11 | 已修复 | `capabilities.py`/`network_settings.py`/`web_policy.py` 使用统一严格持久化策略解析；schema 类型、未知字段、列表和启禁冲突一致拒绝。G 以同一坏记录通过三种读取入口验证，未放松损坏配置的拒绝策略。 |
| D-12 | 已修复 | `AgentRunManager._run_key` 对同一私有 Bot 的 owner 与同租户管理员收敛到 owner 会话槽，issuer/tenant 继续隔离。G 验证槽位一致及身份边界；并不证明跨宿主多机任务调度。 |
| D-13 | 设计选择；生产隔离未验证 | `.py` 为既有受限 Python 执行器，非 Python CLI 为管理员部署的容器 profile，两者能力、包访问和产物契约不同。K 验证 review target 明确区分。路径不同不能证明 Python 任意宿主执行/逃逸；真实 Linux/nsjail、容器强度和包内依赖兼容性需另验。 |
| D-14 | 已修复事务缺口；巨型模块为静态风险 | `save_mcp` 去掉新建前空事务，INSERT/UPDATE 内再次校验模板/产物引用并转换重名冲突；大组件和路由职责问题仍存在。相关 API/setup/source 回归覆盖业务行为，本轮未为行数指标大拆组件。 |
| D-15 | 第二轮重建工作区；性能待测 | 第一轮只修 Docker 合并并在副本构建，实际 static 仍旧。第二轮按授权重建实际工作区并裁剪 CodeMirror 全量语言 registry，assets 113→4，index 指向当前 hash。主 JS 约 4.09 MB/gzip 1.28 MB，chunk 警告保留；文件数不等于首屏请求数，真实镜像/加载性能未验。 |
| D-16 | 已修复轮询/锁范围；密钥生命周期为设计选择 | `AgentPanel` 仅运行中挂载 InputInbox；`collect_blobs` 将无文件发布关系的 record GC 移到 blob 锁外。环境密钥在进程启动时加载，需重启生效；不存在 UI 修改宿主环境后自动刷新进程变量的承诺。W/maintenance 回归覆盖可验证部分。 |

## L：逻辑与实现问题逐项复核

| 编号 | 结论 | 独立证据、处理与边界 |
| --- | --- | --- |
| L-01 | 已修复 | 固定客户端不伪装为 DCR issuer-bound 记录，`_expected_issuer` 始终锚定配置 issuer，无 PRM 时也恢复固定 AS。A 模拟资源域与独立 AS，断言不访问 register；M 用本地 TCP 覆盖机器流。 |
| L-02 | 第二轮补齐 challenge 边界 | 第一轮 metadata 最小 scope 修复仍混淆与其全集相同的显式 challenge。第二轮在 SDK 合并前检查实际 401/insufficient_scope 403，超配置直接要求审核，无额外授权 URL/token 请求；OAuth/机器流与 metadata 对照见 followup OAuth 测试。 |
| L-03 | 已修复 | `complete_authorization` 先拿刷新租约再消费 state；竞争失败保持 state 可再试，已开始交换的失败擦密文。A 覆盖忙租约后同 state 重试。 |
| L-04 | 第二轮补齐异常组/URI | 第一轮摘要对比已修，但多叶异常组重连与 URI 归属遗漏。第二轮只有全部叶子可重连才重连，夹领域错误即停止；modern/legacy 通知仅接纳 exact honored URI，越界/子 URI 无计数和回读，同一 stream 的批准事件仍正常。 |
| L-05 | 已修复 | `_attempt` 优先传播 owner_error，再处理 SDK 异常组；撤权/租约错误不误归网络断连。observation 边界测试覆盖，工具禁用只用于相应远端不可信路径。 |
| L-06 | 已修复 | `errors()` 对领域 `ExtensionConflict` 返回安全具体文案，SQLite 完整性错误仍泛化。API 回归确认冲突原因可操作，同时不泄露 SQL。 |
| L-07 | 已修复 | 重授权后先重试旧撤销，再处理当前凭据；忙或失败时返回已提交的本地断开事实和 retry 信息，`disconnected=false` 时前端不虚报断开。I 通过真实 Vault/SQLite、替身远端撤销测试旧/新凭据与忙场景。 |
| L-08 | 已修复 | 连接定义变更的凭据失效字段包含 secret headers、API key header、stdio template version；全 null 删除也允许已存旧字段。I 验证旧头字段消失且计量释放；保留变更与清密钥原子性。 |
| L-09 | 已修复 | retention 将过期 validation 终结为 worker_lost 并擦 reservation；满配额删除允许有界审计记账，不因首次 owner 桶插入回滚。I/B 验证预留释放及精确满配额删除。 |
| L-10 | 已修复 | `_BoundedStream` 无论 pending/guard 的异常组合都最终关闭 source；interaction 将宿主领域错误保留给 owner，发给 MCP 的错误依然脱敏。R/P 含错误组、本地真实 TCP callback 对照。 |
| L-11 | 已修复 | 构建引入有安全文案的 BuildStateError/配额分支；script 异常组有界解包并优先保留领域异常，BrokenPipe 为“结果未知”。B/K 及 script_runtime 取消/撤权测试覆盖；Docker 为替身，不声称真实容器 I/O 验收。 |
| L-12 | 部分假警报；状态残留已修复 | 正常 API 对 automatic_build 有独立 202 提交分支，未进入需 config 的 add_mcp，故“用户正常添加必然 KeyError”不成立。`decorate_mcp` 清派生残留并补 needs_credentials。K/API package-build 回归覆盖。 |
| L-13 | 已修复 | `package_accounting` 轮转扫描待回收对象，所有者账与全局物理 blob 分开回收，并让多个动作共用 batch allowance。K 验证窗口前有文件仍推进、最后 owner 宽限期释放、单批上限。 |
| L-14 | 已修复 | sampling 允许合法空尾帧，拒绝结束后额外正文/tool/冲突原因；显式 stop_sequence 映射，不从 stop 猜命中序列。使用 GuardedTransport 固定检查后的 IP、Host 与 TLS 名称。P 含真实本地 TCP DNS 二次解析对照；外部模型供应商兼容性未实测。 |
| L-15 | 已修复 | schema walker 区分关键字节点、properties 名称和 const/default 等实例字面量；外部 Registry 检索仍拒绝，包括用本地 pointer 间接指向隐藏外部 ref。P 有合法和恶意对照。 |
| L-16 | 已修复 | jobs/resume/validation/import/policy 响应投影只留公开字段，去身份、租约、内部 blob URI 和 reservation；终态 cancel 不改结果/时间。I/API 断言敏感字段集合及终态幂等。 |
| L-17 | 已修复 | 包和 legacy script 增加显式历史归档入口，保留最新/安装/关联/活动任务固定版本；legacy 无历史时投影当前 baseline，100 限制按保留版数而非累计 revision。发布同步描述，同摘要不空增 revision；recover 读全包校验且始终经发布 CAS/来源校验。只有同 job 事务提交的准确 publication receipt 可完成崩溃恢复，不凭“旧 digest 存在”跳过校验。I/G 覆盖容量释放、保护、过期 CAS 拒绝及精确收据。 |
| L-18 | 已修复 | 删除最终答案 Markdown rescue 执行，最后允许步骤正常 final_answer 不误判超限；失败 ActionStep 保留 error。G 用示例代码不应执行、真实超限对照和失败状态验证。 |
| L-19 | 已修复 | 子任务设置/恢复 runtime invocation，异常补成对 assistant 错误历史；clear/truncate/regenerate 先停止旧 run 并序列化历史修改。G 覆盖委派上下文和清空竞态。 |
| L-20 | 第二轮补齐 legacy 打开；影响有边界 | 第一轮 Bundle 防护未覆盖 legacy_version。第二轮 legacy 增加祖先/最终链接、lstat/fstat 常规文件、O_NOFOLLOW/O_NONBLOCK 和有界 hash 读取。链接/FIFO/普通文件对照通过，未证明普通远端能任意创建宿主链接；web/source 处理沿用第一轮。 |
| L-21 | 部分假警报；条件性防护及文件元数据已修复 | 标准 legacy RAG 的 document_id 主键使原报告重复行前提不成立，不能称标准迁移必坏。异常无主键旧库可能歧义，本轮 fail closed，防止切片误归属。文件已缺失或后缀回退删除时也清 metadata。G 有标准/损坏旧库与文件配额释放对照。 |
| L-22 | 已修复 | tracked_activity 保留快速最终进度，优先领域错误，取消等待本地 SQLite 收尾；UTF-8 diff 截断视为耗尽该预算，不生成下一文件残片。K 覆盖终值、并发清理失败、取消及多字节边界。 |
| L-23 | 已修复 | InputInbox 首轮失败仍显示错误，输入/活动/观察/历史请求有超时、abort、重试与身份 fence；Manager 保存不多次重复 catalog/oauth，导入终态刷新资产。W 全组件测试和隔离 UI 验证，未用轮询次数代替生产压测。 |
| L-24 | 已修复 | 复制 await 成功才提示，拒绝可见且卸载清理；技能/指南操作触屏常显并支持 focus，去重复入口。W 覆盖拒绝/卸载和按钮可访问性。 |
| L-25 | 设计选择；条件性兼容风险 | 解析出多 IP 后固定一个检查通过的目的地址且不自动重放写操作；代理也要求本地 DNS/私网校验。R 明确证明这些行为。双栈首地址不可达和仅代理 DNS 环境确有兼容边界，但无证据支持普遍故障，也不以开启任意 DNS/自动写重试来“修复”。 |

## C：契约与一致性问题逐项复核

| 编号 | 结论 | 独立证据、处理与边界 |
| --- | --- | --- |
| C-01 | 已修复；长时真实 Docker 未验证 | `open_stdio` 必传 operation_timeout，容器 expiry 使用实际 connect+call+interaction+lifetime 预算及清理余量；调用点同步。R 以 900s lifetime 的标签/清扫时钟测试证明不再是 600s，未声称真的等待 900s 运行容器。 |
| C-02 | 已修复 | remote_deadline 只将自身远端预算超时转 MCP REQUEST_TIMEOUT；feedback 解包连接组超时并保持失败 sticky。本地权限/配置/调用方取消不计远端熔断。R 包括 RPC hang、交互预算、取消和本地错误对照。 |
| C-03 | 已修复；原示例混淆数据与 ref | default 在入库前检查字段类型/枚举/范围，但不隐式替用户提交答案。对象 default 的 `$ref` 字样应按数据处理，不能当远端 schema ref。P 验证无不可回答问题入库及无隐藏默认答复。 |
| C-04 | 已修复 | wheel 文件名合法字符包含 PEP 440 epoch `!`，与版本校验一致；原 lock 域名/哈希/大小校验保留。build package 测试覆盖。 |
| C-05 | 已修复 | argv[0] 仍是非空绝对可执行路径；后续 argv 允许合法空串，保留 NUL/长度限制；registry named argument 缺 name 在提交前拒绝。R 与 package-build 测试覆盖，不需真的耗时构建才能发现。 |
| C-06 | 已修复；32MiB 不是无条件可导入承诺 | 来源打包选用有界压缩，高压缩比条目用 STORED 防止触发炸弹限制；最终 archive cap 仍 16MiB、expanded cap 32MiB。K 分别测可压缩、高压缩比和不可压缩超限包；不可压缩 16–32MiB 仍可能拒绝，两个上限约束不同。 |
| C-07 | 设计选择 | 合成验证为单用例 5s/整组 18s 调度预算，交互运行 profile 默认 20s，两个用途不同。清理在 shield 下可能额外占最多 12s，后续用例可能标 timeout。K 固定该语义；未证明两类预算必须相等，也未把 18s 说成含所有清理的硬墙钟上限。 |
| C-08 | 已修复 BOM/非脚本误分类；部分设计选择 | 一致使用 utf-8-sig 解码源码，digest 仍针对原始字节；md/txt/无后缀不路由为可执行脚本。JSON 也可能是部署 CLI profile 输入，仅凭后缀不能认定错误。K 覆盖 BOM 与只读资源目标。 |
| C-09 | 已修复 | 释放 lease 写当前时间保留真实 24h 语义，删 asset 清关联 leases。不是永久保留 generation；最终 GC 后可删，租约 ID 仍防旧 owner 恢复。storage/maintenance 回归覆盖。 |
| C-10 | 已修复公开状态投影；可恢复导入另有语义 | input=expired，watch/activity 过期=failed，validation worker_lost 在 GC 前后均显示 interrupted；retention 使用对应 error code。import 保留任务状态并给 can_resume，表示可恢复发布，不与失败且禁止重放的执行任务等同。I/history/observation/input 回归覆盖。 |
| C-11 | 设计选择；越权怀疑需以执行链验证 | bindings 是保存个人配置；setup 还写工具授权并可操作远端，权限更高。运行时再次校验 extensions 能力、operator、个人连接和 tool policy；直接绑定 shared 不直接带凭据执行。已停用技能的作用域内下载与激活执行分开。Q 给角色/开关/模板/工具/下载负向对照。 |
| C-12 | 已修复 | token 固定/同源检查集中到 connect，无交互的 read/complete 也复核目录；shared 解析到 personal 后 directory 隐藏对应模板项。R/E 分别断言漂移前不发送和无重复目录。 |
| C-13 | 已修复 | 一键导出只用当前 scope 的已发布 bot_files metadata，核对 size/已记录 hash、拒临时/链接、用 original_name；不扫描磁盘并顺手登记未发布文件。G 覆盖公开/未发布/篡改/临时文件组合。 |
| C-14 | 已修复端口与撤销缺口；loopback 为明确部署选择 | local model 省略端口也走 allowed ports；web 返回前再验 origin 批准；metadata/链路本地与映射地址明确拒绝。精确批准的 loopback 内部站点仍允许，不能与云 metadata 等同。G 有端口、元数据、最终撤权对照。 |
| C-15 | 已修复 | system prompt 的各能力指导与后台 memory/RAG 均服从 CapabilitySnapshot；禁用 knowledge 不调用后台 search，禁用 prompt 不注入自定义扩展提示。G 用无权限 prompt 与 spy 验证。 |
| C-16 | 已修复 | 只读记忆预览使用对应历史语义，不误删最后 assistant，turn/char 同一切片。G 覆盖单条及末条回复。 |
| C-17 | 已修复 | 前端在首写前全量校验 web hostname、IP、单标签、保留后缀、IDNA、端口、exact origin 和锁字段；web 与 extension 的私网例外规则保持不同。W/settings 有阻止任何写请求与合法配置对照。 |
| C-18 | 部分假警报；包面板已修复 | 市场页 installed 后本来有另一条“配置使用”渲染路径，因此“两处配置入口 100% 不可达”不成立。包面板确实剔除 installed，本轮保留完成行及配置入口。W/UI 验证列表仍在与管理跳转。 |
| C-19 | 已修复交互一致性；空数组未必非法 | JSON Schema required 只要求属性存在，不等于 minItems=1；未操作/选后取消统一成相同合法空值，由 minItems 决定是否拒绝。旧版技能 review 选版后源码/测试一致，非当前版隐藏最新源码运行入口。W 覆盖两种空状态、minItems 和历史选版。 |
| C-20 | 第二轮补齐剩余契约 | 第一轮遗漏 PUBLIC_URL/build/observation/GC/network 透传、market admin、source/market 创建 409 和 timeout/root 一致性；第二轮已补并以 API/Compose config 验证。NaN/Infinity 原已被范围拒绝，strict 修复 bool/字符串转换。stdio headers 仍是受控 env profile，Docker socket/运行部署仍需独立验收。 |

## U：维护性与性能意见逐项复核

| 编号 | 结论 | 独立证据、处理与边界 |
| --- | --- | --- |
| U-01 | 输出预算已修复；进程隔离为设计选择 | MCP structuredContent 用 2MiB 输出预算和“MCP 工具输出”文案，入参仍 128KiB。P 验精确 UTF-8 字节边界和硬超时。spawn 用于限制恶意 schema 消耗，不未经隔离设计就改线程/进程池。 |
| U-02 | 已修复明确重复；高频实时复核开销待测 | 每个 history 响应按 executor/script 缓存 runtime fingerprint，删除 execute 尾部重复检查及 container stopped 中同次重复。I 断言三条相同 profile 只计算一次。执行期实时撤销/运行时 fingerprint 仍保留；无生产性能基准，不宣称所有读盘均已消除。 |
| U-03 | 静态性能风险；完整性校验为必要契约 | `version_diff` 的 generic BlobReader 不能假定下层已验 hash，有独立完整性责任；unchanged 仍验证内容，可检出坏文件。K/既有 version diff 测试覆盖完整性。是否为 64MiB 场景瓶颈无 benchmark，本轮未盲删校验。 |
| U-04 | 已修复 | SSE 工厂只创建一个 owner client，OAuth 固定逻辑集中 connect。R 统计实际 client 创建与使用数。 |
| U-05 | 已修复 | OAuth 日志 filter 保留 DEBUG/INFO，warning/error 去响应/异常细节，并覆盖当前固定 SDK 的 oauth2 及 machine extension loggers。R 参数化级别/logger 回归；升级 SDK 后仍需重新查日志源。 |
| U-06 | 请求 fence 已修复；SDK 私有接口为静态维护风险 | IdP/AS metadata/DNS/实际发送均接 storage.check；R 验撤权后零后续发送。Enterprise 缓存初始化恢复绝对 expiry，避免 SDK 相对 0 秒重新变有效，M 有 TCP 过期对照。跨类 hooks 依赖锁定 MCP 2.3.0，未宣称可无回归升级 SDK。 |
| U-07 | 静态维护/条件性兼容风险 | PyPI broker 固定 request ID 属实，但它是串行 HTTPServer，没有证据导致并发错配；启动器目标有格式校验及 repr。npm URL 切分受固定前缀/base64url 结构约束，未证实合法输入失败。Docker CLI 宿主环境不等于容器环境泄漏；不同封装对 DOCKER_HOST/CONTEXT 的继承不一致可能影响仅用该配置选 daemon 的部署，未实跑该条件。 |
| U-08 | 第二轮清理冗余 | 移除 `_entity_cache`、空 user_ids 和未真正增量的 new_slice，保留 accounts 公共投影。摘要仍按窗口重建、尾记录未变时复用，未声称实现真正增量算法或性能提升。 |
| U-09 | 第二轮去测试耦合/no-op 审计 | 移除两处 PYTEST_CURRENT_TEST 生产分支，测试显式注入 fake model；rotate count=0 不写审计。运维/兼容 API 保留，无当前调用仍不证明无用途，未将整个技能 RPC 判为死代码。 |
| U-10 | 第二轮补齐体验与局部清理 | 非终止断流保留 InputInbox running 状态并查询后台、key 固定 botId；非法测试 JSON 先用中文拦截。默认 runner 已清 TMPDIR，长期泄漏主张不成立；第二轮仍给截图目录加 TemporaryDirectory，验收结束后目录删除，持久证据以日志为准。 |

## H：常量与硬编码逐项复核

| 编号 | 结论 | 独立证据、处理与边界 |
| --- | --- | --- |
| H-01 | 第二轮补齐前端 | 第一轮仅后端。第二轮校验和 Dialog number input 统一 modelLimits，下限 1/1024/1、预算 step=1；单测及真实浏览器/HTTP/临时 SQLite 保存回读通过。 |
| H-02 | 演示记录已修复；其余设计/静态项 | 已复现管理员空历史 GET 会自动读取旧演示 JSON 并落库固定日期/耗时；移除该读取副作用，I 确认空历史不生成假记录。最终回答的视觉 sleep 只占该 run 工作线程，不是事件循环普遍阻塞；旧 URI 不是磁盘读取依据，实际按当前身份目录/hash 解析，不证明跨分区读取。 |
| H-03 | 假警报与静态兼容风险 | 当前是 2026-11-16；项目锁定 SDK 2.3.0 已支持 2026-07-28，R 直接检查该 SDK 的支持版本，原“未来未发布”不成立。未来新增版本的等值分支需随升级更新，这是维护风险。 |
| H-04 | 静态维护风险 | 配额 SQL 计量与 reservation 常量分散，真实字节错账应靠 accounting 回归证明；目前无该项独立错账证据。配额迁移/边界回归仍保留。 |
| H-05 | 设计选择；部分绝对主张被证伪 | 官方源、固定镜像、解释器、UID/资源上限构成受控 builder profile；profile 已允许覆盖基础镜像/platform，但仍需固定摘要和接口兼容。企业任意源/任意发行版不在当前支持范围。不能为了配置化删除供应链白名单或可重复构建约束。 |
| H-06 | expiry 已修复；容量主张未验证 | C-01 已按操作预算设标签。nofile=128、work=32MiB、memory=512MiB 是当前资源限制，原“极易 EMFILE/ENOSPC”无实际容器复现。超大工作集需容量验收；本轮不盲目提高隔离资源。 |
| H-07 | 设计选择 | 当前容量/速率/市场 URL 为有界支持配置。D-05/06 的不当耦合已修复；常量本身不证明越权或错误。 |
| H-08 | 自定义 Qwen URL 已修复；其余设计选择 | 独立复核发现 Qwen 只要 URL 含 aliyuncs.com 且末尾非 /v1 就会被改到固定 DashScope。sampler/Agent 均改为只归一化两个准确的旧官方入口，保留区域/自定义完整 URL；新增 model_config_review 对照两调用者的实际模型参数。provider 默认及快拒绝限流器的 250ms 不必等同主事务 5000ms；外部供应商和锁争用性能未生产实测。 |
| H-09 | 已修复 | 导出/下载增加实际名称 UTF-8 filename*，保留安全 ASCII fallback；不把不可信名称直接插入响应头。API/下载测试覆盖。 |
| H-10 | 已修复 | discovery/network/public_bot 三个脚本仅在 shutil.which(rtk) 可用时加 RTK 前缀，否则直接调用 agent-browser；T 覆盖三脚本的有/无 RTK 及参数/结果。实际浏览器仍使用本机已安装 RTK，未声称在无 RTK CI 启动过 Chromium。 |
| H-11 | 已修复 | ConfirmationDialog 用 useId，多个弹窗标题不冲突；API 数量显示真实 length，不以 427 假数填空。W 有同时打开确认框的可访问性断言，typecheck 覆盖 AgentPanel。 |
| H-12 | 静态维护风险；具体缺陷已在 L-23 修复 | 轮询/提交/长验证的预算不同并不必然错误；已有无限挂起和卸载问题已补。集中常量可作后续维护，不能凭数值不同判定运行缺陷。 |

## F：原报告的证伪项独立复核

| 编号 | 结论 | 独立证据、反证与边界 |
| --- | --- | --- |
| F-01 | 假警报；有运行反证 | `core/auth.py` 先复制 callback_scope，再清空外层 scope query；`test_extensions_api.py::test_only_exact_oauth_callback_skips_login_and_access_logs_redact_query` 直接检查下游参数及外层 query。没有采集真实代理/Uvicorn 日志，不泛化为所有日志均安全。 |
| F-02 | 假警报；有精确负向回归 | `BotManager._prune_skill_source` 检查当前及历史 digest 引用；Q 强制修订冲突，分别验证当前引用、仅历史引用时不删文件、记录不变且仍可回滚。结论限正常管理器路径，不保证外部进程直接删文件。 |
| F-03 | 假警报；显式传参路径成立 | `McpRuntime.connect` 构造 NetworkPolicy 时显式传 scope/store.path；`test_network_settings.py` 验指定 DB、issuer/tenant 及动态撤权。不能外推所有无参 NetworkPolicy 构造；完整 Agent 携错误 ambient context 路径没有单独动态探针。 |
| F-04 | 假警报；当前 SDK 静态反证 | pyproject/lock/本地安装固定 mcp 2.3.0，OAuthClientProvider 确有选择器；Enterprise 的 super 实际为 IdentityAssertionOAuthProvider._auth_flow。A/M 也验证正常授权。方法存在不等于无 PRM 分支一定调用，L-01 的 issuer 缺口另行修复。 |
| F-05 | 假警报；有运行反证 | connect/_slot/on_refresh 共享 asset，请求守卫还读取 storage.credential_version；admission protocol 用本地 TCP 验合法 owner 刷新，A 验目录条件同步。结论限当前 owner 连接，不自动接纳其他连接的显式修改。 |
| F-06 | 假警报；真实 Docker 未验证 | stdio env 先从受控名单构造，只有声明 secret_env_names 变成 docker --env；SDK env 先给宿主 Docker 客户端，并非容器全环境。没有证明宿主所有密钥进入容器；Docker 客户端继承变量和镜像自带 env 仍须区别。 |
| F-07 | 所称任意 SSRF 为假警报 | `build_recipes.upstream` 验 HTTPS/443/官方 host/no query，GuardedTransport 固定地址、禁重定向；package-build 非法来源与 DNS 后 fence 回归覆盖。管理员明确批准的 exact private origin 是部署例外，不能说“一切私网均阻断”。真实整包构建未跑。 |
| F-08 | 原“全面证伪 OOM”不成立；解析边界已修复 | 原预解压仅限制 gzip 实际字节，PAX 在成员产出前按头声明尺寸读取并构造对象。Z 用安全探针复现巨大声明/密集元数据进入解析器、嵌套 80 层被接受，未真的制造 OOM。新增 TarInfo 解析前检查：头数≤20000、声明数据不超实际剩余、PAX/GNU 扩展元数据总量≤1MiB、嵌套≤32，拒绝 GNU sparse 与 PAX sparse parser。正常 GNU/PAX 长名仍通过。本轮证明有界拒绝，不宣称完成所有 Python 版本内存基准。 |
| F-09 | 原“读凭据后无复核”是假警报 | source_snapshot 在 vault 读取后复核并把 check 传至 DNS/发送边界；private_sources/network 回归覆盖读取间轮换、下载中撤权。最后检查与网络发送不是原子操作，已发送数据不可撤回；测试证明拒收/零安装，不夸大为零在途报文。 |
| F-10 | 假警报；有确定性交错反证 | validations 在 BEGIN IMMEDIATE 内按完整身份、queued、未取消、未过期 CAS 认领并检查 rowcount；Q 强制两个独立 Store 都先读 queued，再竞争，执行入口只进一次，一方冲突。认领前解析/指纹计算仍可能重复。 |
| F-11 | 假警报；入口静态反证 | `test-mcp-observation.mjs` 的 main-file 判断包含编译与测试注册，九个普通 import 不触发该入口。W 全部脚本已运行；没有另写“所有顶层行为均为零”的主张。 |
| F-12 | 当前技能预览路径为假警报 | MarkdownEditor/SkillPackagePanel 显式 passive，MarkdownView 图片变文本、HTML 转义并跳过 ECharts；W 有主动内容无执行回归。浏览器 UI 验证不可信标记为文本，但未做覆盖所有网络请求的抓包。其他默认 passive=false 的调用和用户主动外链不同。 |
| F-13 | 本对话框 beforeunload 怀疑为假警报 | AgentSettingsDialog 发现 token 改变即不阻止卸载；API 拦截器据变化触发 reload。合成事件/前端状态证据不等于真实 OIDC 切换完成；token 比较和没有新 API 时的刷新时机仍属边界。 |

### 权限项 C-11 的限定

Q 使用真实鉴权依赖和中间件，证明 viewer/无 operator 可以保存本人绑定，但不能 setup/手动工具调用；绑定后没有自动产生 tool policy。共享模板必须解析到本人绑定的个人 clone，不能借其他 subject 的连接；工具 policy 缺失、停用或 schema digest 不匹配，HTTP/Agent 均拒绝且不进入远端连接。

`extensions` 能力快照约束 Agent 运行；手动管理 API 的 operator/tool policy 属另一入口，未承诺同一 Agent 能力开关禁掉所有管理功能。停用资产/安装后本人仍可导出备份，但资源激活被拒绝，换 subject/tenant/issuer 返回 404。若要让“停用”同时撤销文件下载，应先修改产品契约，不能把当前差异直接命名为已证实越权。

## 第一轮历史验证与未覆盖范围

以下是第一轮当时的最终结果，保留作历史证据；不代表用户补充清单已经全部收口。第二轮代码、实际工作区构建产物和当前验证结果见[第二轮记录](ANTIGRAVITY_FOLLOWUP_2026-11-16.md)。

| 验证 | 本轮结果 | 证明范围与证据 |
| --- | --- | --- |
| 后端完整隔离 pytest | **1774 passed，4 skipped，0 failed**；528.09s | 通过 `scripts/run_isolated_checks.py` 复制源码、清除开发环境配置并使用临时 SQLite。最终日志 `/tmp/tc-antigravity-backend-verified-au0kr2on/pytest.log`，JUnit `/tmp/tc-antigravity-backend-verified-au0kr2on/pytest.xml`。 |
| 前端类型检查 | 通过 | 隔离副本中 `pnpm run typecheck`。 |
| 前端全部测试 | **333 passed，0 failed** | package.json 的全部 16 个 `test:*` 为 303，加专项 30；完整日志 `/tmp/tc-antigravity-web-tests-final-zpc9zoqr/`。 |
| 前端生产构建 | 通过，有体积警告 | `pnpm run build` 在隔离副本输出 static，不覆盖工作区已有构建产物。当前主 chunk 约 3.76MB、gzip 1.17MB，Vite 的 >500KB 警告保留，是加载性能风险，未伪装为错误或清零。日志 `/tmp/tc-antigravity-browser-final-9fehxfnc/build.log`。 |
| 发现/安装/工具授权浏览器 | **61 检查通过** | 实际浏览器 + 本地 HTTP/SQLite，桌面/390px/深色、安装并发、筛选/分页、显式工具授权、草稿与部分保存、中断写入。外部 registry/source/MCP discovery、Docker executor 为 fixture，未实际安装外部包或执行真实 MCP 业务工具。日志 `/tmp/tc-antigravity-browser-final-9fehxfnc/`，截图 `/tmp/tc-studio-review-ui-n7yy9dps/`。 |
| 网络设置浏览器 | **16 检查通过** | 实际浏览器 + 本地 HTTP/SQLite，拒绝优先、CAS 草稿保留、重载、文件锁字段与移动端。外部请求在 DNS 前被策略拒绝。日志 `/tmp/tc-antigravity-network-ui-final-bp37ol8h/`。 |
| 静态检查 | 通过 | 生产 Python 范围 Ruff F 规则；新增 review tests 同规则，沿用 pytest 导入 fixture 的 F811 例外；`git diff --check`、暂存区同项检查及本记录空白检查均通过。 |

4 项跳过均为显式镜像条件未满足：`test_extensions_container_validation.py` 和 `test_extensions_script_runtime.py` 各 1 项需要提供 Python3/Bash 容器运行镜像，`test_extensions_stdio.py` 的 2 项需要预先构建 MCP 镜像。没有把替身 Docker 测试计为这些真实容器用例通过。

浏览器 a11y 检查无 violation，但自动工具各有 1 个 incomplete，需要人工判断，不能写“完成无障碍认证”。发现脚本最初在窄屏下点击“添加”被 footer 遮挡；用正常滚动、等待可点击和 elementFromPoint 命中检查修正定位后重跑通过，没有用 JS click 绕过真实交互。

完整回归中修正了旧测试契约：重新生成历史的假 Bot 换为隔离真实 Bot；导出测试显式注册发布 metadata 和身份；上传过大由 422 改为 413，格式攻击仍 422。退订回归现在区分远端 ACK 与 SDK 后台发送器先被取消的实际异常：有 ACK 必须远端收到，无 ACK 必须是限定的取消/关闭/协议异常，同时断言尝试退订、HTTP 关闭、owner/名额释放。HTTP 和 SSE 的取消清理均为 best effort，未承诺取消后远端必收到最后一条 RPC。

### 新增接口与兼容边界

- 包历史归档：`DELETE /api/extensions/skills/{asset_id}/versions/{version_id}`。拒绝当前最新、任何安装、BOT 关联及活动任务固定版本；物理 blob 仍遵守原 GC grace。
- legacy script 历史归档：使用相应 Bot 技能 version 删除入口；保留当前 revision，100 上限约束保留版数，先归档旧版后可继续保存/回滚。
- 损坏库存 manifest 按保守 GC 路径处理。描述同步不会再假定 manifest 必是 object；损坏清单不能导致回收误删。
- 对元数据超量、深度过大的 tar 扩展头和 sparse npm 包增加拒绝。这是有界包检查的支持范围，非所有 tar 特性均可用。

真实 Docker 镜像构建/容器资源容量、实际外部市场包安装、生产企业 IdP/OIDC、Linux/nsjail 和跨宿主多机仍需独立验收。SQLite 多进程与本地 TCP fixture 只能证明其实际覆盖范围。
