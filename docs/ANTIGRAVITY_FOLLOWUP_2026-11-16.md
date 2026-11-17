# Antigravity 第二轮问题复核、证伪与修复

日期：2026-11-16。仓库：`/Users/wifibaby4u/IdeaProjects/tim`。分支：`main`。HEAD：`a9e8580005901e05ebf51813c0062242b3e28d84`。

本记录对应用户补充的 P1/P2/P3 清单，是[第一轮独立复核](ANTIGRAVITY_REVIEW_2026-11-16.md)的补充和更正。原始外部报告保持不变。仓库已有大量未提交改动，下面只描述本轮处理和实测证据，不把整份 Git diff 都归为本轮新增。

随后收到的世界时间熔断、MCP 连接阻塞和智能体关联反馈，另见 [MCP 使用问题复核与修复](MCP_CONNECTION_REVIEW_2026-11-16.md)。该文独立记录后续代码快照、验证结果及开发实例尚未切换的边界。

## 结论

补充清单中的核心缺口成立：OAuth 兄弟刷新会误终止活跃调用、工作区静态产物未同步、观察异常组与 URI 边界不完整、部分 API/Compose 契约和失败导入个人配额补偿遗漏。本轮已修复这些路径，同时补齐前端合法低值、输入区稳定性、错误中文提示和清理项。

以下主张需要缩小范围，不能按原措辞全部确认为缺陷：

- NaN/Infinity 在旧的 timeout 上下界约束下已经会被拒绝；确认缺口是 bool/数字字符串会被转换为数值。本轮仍显式设置 strict/finite，固定契约。
- 默认直接运行 discovery 验收脚本会转入隔离 runner，其 TMPDIR 随隔离根清理，“正常默认入口长期遗留截图目录”不成立。本轮增加局部 `TemporaryDirectory`，明确资源所有权。
- 移除 `new_slice` 等冗余后，摘要仍按当前历史窗口重建，末条记录未变时复用。没有实现或声称实现真正增量摘要。
- 113 个静态文件不代表首屏发生 113 次请求；裁剪语言 registry 和重建产物已完成，但主 JS 仍约 4.09 MB，加载性能问题不能宣布解决。
- legacy 文件防护有本地链接/特殊文件反例，未证明普通远端上传能任意在宿主创建链接或利用该入口。

## P1：OAuth 兄弟刷新、冻结令牌与撤销

### 确认的错误路径

`SecretVault.put(..., invalidate_config=False)` 为合法 token 刷新推进 `credential_version`，不推进配置 `version`。第一轮已让当前 owner 的 admission/catalog 基线随刷新变化，但其它活跃调用和观察/input fence 仍比较旧凭据世代，产生本地 `ExtensionConflict`/`ExtensionPermissionError`，即使它们已持有自己的有效 token。

第一轮 `connect()` 到 MCP 初始化结束才释放 OAuth lease，也会让有效缓存 token 的握手过程占有刷新锁。用户指出这两项遗漏成立。

### 修复与保持的边界

- `core/extensions/mcp_runtime.py` 在缓存 token 有效时，于 MCP 握手之前固定 Authorization 并释放刷新 lease；需获取/刷新 token 时，在认证资源请求发送前固定实际 token 并释放。
- 固定后不再运行 SDK 自动刷新流程；同源守卫禁止向另一 origin 转发个人 token，业务写调用不因晚到的 401 自动重放。
- connect/send、tool、resource、prompt、completion 的活跃 fence 对 `OAUTH_TYPES` 忽略单纯刷新引起的凭据世代推进。仍检查配置 `asset.version`、资产可用性、工具 policy、取消和网络撤销。
- `observation_store.py` 的 check/record 与 `inputs.py` 的请求、答复、消费 fence 使用同样区分，避免前台刷新误杀后台观察或待答输入。
- 显式改密/配置修改/断开会推进配置版本，禁用直接改变可用状态，仍立即阻断后续发送或继续。非 OAuth 静态凭据世代仍严格检查。

**保留的条件性冲突**：获取/刷新凭据仍互斥；admission 排队中的请求保守检查凭据世代。等待期间另一 owner 刷新可能要求新请求重试，本轮没有实现任意并发启动请求跨世代自动迁移。冻结令牌也不能保证远端已撤销 token 的 RPC 必然成功。

### 正反例证据

`tests/test_antigravity_followup_oauth.py` 包含：冻结连接经历兄弟刷新；tool/resource/prompt 活跃 RPC 不被本地误杀；后台 watcher 存活；有效缓存 token 初始化中已不持 OAuth lease；modern/legacy 待答输入经历刷新后只继续执行一次。反例是显式改密、禁用、静态凭据变化仍中止 RPC，OAuth watcher 手工改密后仍停止。

这些是本地 TCP MCP/授权 fixture、真实运行时/Vault/SQLite 证据，不是生产 IdP、真实业务工具或跨宿主验收。

## P2：构建产物与编辑器语言

确认源码与工作区 `static/` 不同步。本轮已按用户授权直接重建实际工作区产物，`static/index.html` 指向新 hash，所引用文件均存在。构建前备份在 `/tmp/tim-followup-20261116/static-before.tar`。

`web/src/lib/editor-languages.ts` 去掉全量 `@codemirror/language-data` registry，明确保留 JavaScript/JSX、TypeScript/TSX、Python、JSON、YAML、Shell。Markdown 的 fenced code 使用同一组描述；未知格式退化为惰性纯文本。Python/Shell 懒加载，已经进入主包的 JS/JSON/YAML 复用静态 support。依赖和 pnpm lock 同步，未将产物迁出既有 `app.py` 分发入口。

| 产物 | 最终大小 |
| --- | ---: |
| `index-CysMZ22-.js` | 4,087,037 bytes；gzip 1,281.44 kB |
| `dist-I8AKYcr1.js` | 44,510 bytes |
| `shell-DwuoZtxw.js` | 2,434 bytes |
| `index-BY3YuMzA.css` | 184,903 bytes |

assets 从构建前 113 个变为最终 4 个。最终构建日志为 `build-final.log`，清单、大小和 index SHA-256 为 `static-manifest.json`。Vite 的 >500 kB chunk 警告仍保留；没有做冷启动、低带宽或生产加载性能基准。

## P2：观察重连和通知预算

两项均确认并修复：

1. `_watch_error()` 有界遍历异常组的全部叶子（最多 128 个节点）。只有所有叶子均属于可重连的 `WatchDisconnected`/`SubscriptionLost`/`UpstreamError` 才重连；夹有权限、配置、租约等错误时保留领域错误并停止，不能借异常组把撤权变成重试。
2. modern `ResourceUpdated` 与 legacy notification 都要求事件 URI 精确属于本次 honored 集合。未知 URI、子 URI 不增加 `event_count`，不触发回读。SDK 可以接纳子资源通知，但产品本轮明确采用精确批准 URI，监听不因丢弃通知而终止。

`tests/test_antigravity_followup_observation.py` 覆盖嵌套全可重连异常与混合 conflict 的对照、modern/legacy 未订阅通知。真实 TCP ACK 测试 `tests/test_extensions_observation_edges.py` 进一步发送越界通知，再在同一 stream 发送批准 URI：前者无计数/无回读，后者计数 1 并正常回读。只接收部分 ACK 的其它资源不被读取。

## P2：Compose、路由和 McpConfig

| 项目 | 复核与处理 | 证据边界 |
| --- | --- | --- |
| 部署变量 | 可选透传 `TC_STUDIO_PUBLIC_URL`、`TC_STUDIO_MCP_BUILD_ENABLED`、`TC_STUDIO_EXTENSION_OBSERVATION_ENABLED`、`TC_STUDIO_EXTENSION_GC_ENABLED`、`TC_STUDIO_EXTENSION_DOCKER_NETWORKS`，另补 GC grace。避免插入默认空字符串接管应用默认行为。 | 真实 `docker compose config` 在 `env -i`、`--env-file /dev/null` 下检查：未提供时为 null，合成值逐项准确透传。未启动容器，未读取真实 `.env`。 |
| 市场技能管理员升级 | `market_import` 的 editable 和 import 都传 `user.is_admin`，管理员可更新共享技能，普通用户仍拒绝。 | 真实 API、鉴权依赖和 SQLite；下载使用固定 fixture。 |
| 新建 expected_version | source import / market import 新建携带非空已有版本改为 `ExtensionConflict`/HTTP 409，与其它创建接口一致。 | 断言在下载前拒绝，不以 422 代替版本冲突。 |
| timeout/root | connect/call/stream timeout 显式 strict、finite；root 尾斜杠规范化后检查重复。 | bool/字符串/非有限值负例和规范 root 正例。旧范围已拒绝 NaN/Infinity，因此不将这两种值算作旧行为新增漏洞。 |

对应回归位于 `tests/test_antigravity_followup_contracts.py`；Compose 原始结果为 `compose.json`、`compose-fixture.json`、`compose-check.txt`。

## P2：模型设置下限

后端已允许合法低值而前端拒绝，确认成立。`web/src/lib/agent-settings.ts` 导出统一 `modelLimits`，校验和 `AgentSettingsDialog` 原生 number input 复用：`max_steps=1..200`、`context_budget=1024..2000000`、`max_context_turns=1..200`；字符预算 step=1，1024 不再触发步长不匹配。

前端单测覆盖合法低值及越界拒绝。网络浏览器验收实际输入 1/1024/1，逐项确认 DOM 数值、检查原生有效性，再点击统一保存，通过真实 HTTP 回读临时 SQLite 确认三个数值未被改写。该操作只保存模型配置，没有发送模型请求。

验收脚本最初对视口外 summary 点击后 `<details>` 仍关闭，隐藏字段 fill 造成空值/按钮 disabled；空字段 checkValidity 不能当低值验收。本轮保留失败日志，脚本改为滚动、键盘展开并等待 `open=true` 后输入，最终通过。未用直接赋 DOM/JS click 绕过用户交互。

## P2：scope challenge、legacy 文件和失败导入配额

### 显式 scope challenge

确认旧选择器无法区分“metadata 支持全集”与“WWW-Authenticate 显式要求的 scope 恰好等于全集”。新增 `ConfiguredScopeProvider`，在 SDK 合并 challenge/metadata 之前检查实际 401，以及带 `insufficient_scope` 的 403。显式要求超出配置时抛 `AuthorizationRequired`，不生成额外授权 URL，也不发送 token 请求。`DurableProvider` 与 `_DurableMachine` 共同复用，元数据单纯声明支持更多 scope 时仍使用配置最小权限。

`test_explicit_scope_challenge_is_not_metadata_default` 覆盖 OAuth/机器流 × 401/403，旧 metadata 对照回归继续通过。旧 OAuth fixture 补声明服务端原本要求的 `tools` scope，使正常回调/DNS 撤销测试继续检验其原目标；没有为兼容旧 fixture 取消 scope 防护。

### legacy 源码打开

确认最终 path 的 symlink 检查不足以覆盖祖先链接/FIFO。本轮 `legacy_version()` 检查 path 及全部祖先链接，lstat 拒绝非常规文件和超限长度，使用 `O_NOFOLLOW | O_NONBLOCK` 打开并 fstat 再验常规文件，64 KiB 有界读取并验证已登记 hash。

测试覆盖最终链接、祖先链接、FIFO 和普通文件。该防护不是宿主文件系统并发不可篡改的证明；普通远端可利用性也未被实测。

### 失败导入个人配额

确认删空壳 asset/job 没有释放 `extension_blob_owners`。在 blob publication lock 下，失败补偿调用 `PackageAccounting.release_unpublished()`，只删除当前 owner 对无引用 digest 的个人账。已提交版本、保留 deleted 资产的版本、另一 live import、其它 owner 引用都保持。

故障注入覆盖 publish/create_job 失败后个人 `package_bytes` 立即回到基线、初版空壳可重新导入；publish_version 已提交后再失败仍保留真实版本及计费。全局物理 object 库存继续计费至正常 GC，不把释放个人账写成删除物理文件。

## P3：体验与清理

| 项目 | 结论与改动 | 验证 |
| --- | --- | --- |
| policy 布尔值 | 确认 SQLite 1/0 泄入公开 JSON；`_public_policy` 对 enabled/require_approval 转 bool，避免取消再勾选触发 `1 !== true`。 | API 断言实际 bool，前端既有 policy 状态回归。 |
| InputInbox 抖动 | 确认临时 run ID 切实际 ID 会换 key、非终止断流会过早删除 running map。key 固定为 botId；非终止 EOF/异常保留 map 并重新查询后台，terminal/Stop 仍清理。 | 专项测试编译并执行实际 `consumeSSEStream` 源码，通过受控 reader 覆盖 EOF/失败/terminal；实际 JSX key 断言。不是完整真实业务运行的浏览器 SSE 断网实验。 |
| JSON 错误提示 | `SkillReviewPanel.run` 在 busy/请求前解析，非法 JSON 显示明确中文说明并返回。 | 实际 TSX mount，断言无写请求和可再次操作。 |
| 临时截图目录 | 默认 runner 长期泄漏主张被证伪；仍用 `TemporaryDirectory` 明确生命周期。 | discovery 61 项通过后，日志中的截图目录已不存在。持久证据保留文本日志，不把已清理截图路径当可交付截图。 |
| memory 冗余 | 移除 `_entity_cache`、无填充的 user_ids 与未真正增量的 new_slice；保留公共 accounts 返回形状。 | 既有记忆与上下文回归；只作冗余清理，不宣称增量算法或性能提升。 |
| pytest 生产分支 | 移除 BotManager 两处 `PYTEST_CURRENT_TEST` 条件。旧测试显式注入 fake model，测试应走与生产相同的模型生成路径。 | 参数化覆盖 prompt/skill 生成，确认 pytest 下仍调用模型路径。未调用真实模型。 |
| no-op rotate | count=0 不再写 `credentials.rotate` 审计；保留有效轮转运维 API。 | 既有 Vault/轮转回归与本轮完整套件。 |

## 验证结果与复现入口

所有后端/浏览器验证使用 `scripts/run_isolated_checks.py` 复制源码和必要静态产物，过滤开发配置/数据/环境变量，在临时 SQLite 运行。不读取真实令牌、开发数据库，不重启开发服务，不修改真实网络策略。

证据目录：`/tmp/tim-followup-20261116/`。

| 验证 | 本轮结果 | 证据 |
| --- | --- | --- |
| 后端完整隔离套件 | **1830 passed，4 skipped，0 failed**；547.49s | `backend-final.log` / `backend-final.xml`，JUnit 记录 1834 cases、0 error/failure。 |
| 新增后端与脚本聚焦 | 62 passed | OAuth 16、observation 4、contracts 36、acceptance CLI 6；后续修订旧契约后 edges/workspace/CLI 再跑 31 passed。 |
| 前端全部 16 个 test:* 加专项 | 336 passed，0 failed | `frontend.log`，各组数量 6/27/3/15/58/6/32/36/14/17/11/8/12/13/22/24/32。 |
| 类型检查、实际 static 构建 | 通过；保留 chunk 体积警告 | 最终 `build-final.log`，构建自带 tsc；最后语言 support 调整后 editor 3/3 再通过。 |
| 发现/安装/授权浏览器 | 61 检查通过 | `browser-discovery.log`；真实浏览器/HTTP/SQLite，provider/source/MCP discovery/Docker executor 使用 fixture。 |
| 网络/模型设置浏览器 | 18 检查通过 | `browser-network-verified.log`；包含实际低值保存。a11y 无 violation，但 1 个 incomplete 需人工判断。 |
| Compose 配置 | 6 个可选键缺省/合成值透传通过 | `compose-check.txt`；没有运行容器。 |
| 本轮范围 Ruff F / diff 空白检查 | 通过 | `ruff-scoped.log` / `final-checks.json`；包括 core/extensions、core/agent、相关 API、测试/脚本及未暂存/暂存 diff 空白检查。 |
| 扩大全仓 Ruff F | **未通过，10 个原有问题** | 位于 batch_presets/cloud_client/common_specs_syncer/registry/tc3_client/tree_syncer 六个未改模块，已核对与 HEAD 一致；未使用导入/变量和无插值 f-string，未扩大本轮修改。不能称全仓 lint 全绿。 |

第一趟完整后端为 **1827 passed、4 skipped、3 failed**（`backend.log` / `backend.xml`）。两个旧 observation 用例仍期待未订阅 URI 触发回读，另一个 OAuth 正常回调 fixture 未声明服务端要求的 tools scope；本轮更新旧断言/前提后，三项与相邻回归均通过。保留原始失败记录，不把首次运行写成一次全绿。

4 项跳过来自 `test_extensions_container_validation.py` / `test_extensions_script_runtime.py` 的真实 Python3/Bash runtime 镜像条件，以及 `test_extensions_stdio.py` 的两个真实 MCP 镜像条件。最终再次核对 HEAD、静态产物大小/index hash、61/18 个浏览器结果、336 个前端结果和截图目录清理，统一记录在 `final-checks.json`。

常用复跑命令（仓库根目录）：

```sh
rtk proxy .venv/bin/python scripts/run_isolated_checks.py pytest -q --tb=short
rtk proxy .venv/bin/python scripts/run_isolated_checks.py /Users/wifibaby4u/IdeaProjects/tim/.venv/bin/python scripts/verify_network_settings_ui.py --isolated-child
rtk proxy .venv/bin/python scripts/run_isolated_checks.py /Users/wifibaby4u/IdeaProjects/tim/.venv/bin/python scripts/verify_extension_discovery_ui.py --isolated-child
```

## 未覆盖范围

真实 Docker 镜像构建/容器执行与资源容量、真实市场包安装、生产企业 IdP/OIDC、实际模型请求、Linux/nsjail 隔离和跨宿主多机没有在本轮验收。4 项容器条件跳过不能算通过。浏览器 fixture 证明页面、HTTP、SQLite 和契约，不能替代这些环境。

本轮未提交、未推送。保留原有工作区；HEAD 未变化。
