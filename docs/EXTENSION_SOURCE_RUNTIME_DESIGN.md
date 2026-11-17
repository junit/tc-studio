# E28：技能来源与受控运行时

后续 E31 已接 [市场发现与个人私有来源授权](EXTENSION_MARKETPLACE_DESIGN.md)：skills.sh、官方 MCP Registry、固定 GitHub 预览/导入及 GitHub/GitLab/ZIP 个人访问令牌。下文记录 E28 当时的公开固定来源与运行时边界，不将历史“未交付”覆盖当前 E31 状态。

2026-11-13，当前工作区实现。部署边界仍为单机、多进程、共享本机 SQLite；Git 提交、最终 Docker 镜像、Linux/OIDC 生产及多机部署分别验收。本文不把本机进程测试写成 Docker 隔离验证。

## 一、审查结论与设计决定

继续采用官方 MCP Python SDK、标准 Skills 与 TC 自有管理链。新增来源和解释器不会直接得到宿主命令、目录、数据库、网络或凭据。公共 BOT 仍只共享配置，个人安装、审批、租约和产出按完整身份隔离。

| 审查维度 | 本批检验与结论 | 处置 |
|---|---|---|
| 沙箱/凭据 | 【部分证实】本机进程已验证超时、取消、输出上限、环境不转发；Docker daemon 当前只读，隔离效果未验 | digest 容器、非 root、无网、只读、无挂载和资源参数已接入；需补真实 Docker |
| 鉴权/门禁 | 【确凿证实】新容器脚本必须具备 operator、能力开关、当前 BOT 绑定与每次确认；审批后改 profile 或解绑会拒绝 | 使用专用 `extension_script` 确认卡；签名不授予执行权 |
| 并发/状态 | 【确凿证实】仅在下载后检查来源仍有发布窗口；最终发布和恢复导入需要同事务检查 | 已在版本发布事务内校验来源版本/启用；SQLite 共享工作名额 |
| 解析/DoS | 【确凿证实】有界下载、分页、摘要/验签、JSON/文件输出、输入未被脚本读取的超时均有正反例 | 不重定向、不自动安装依赖；限制数量、总量、时长和并发 |
| 客户端渲染 | 【证伪为假警报】新来源字段和签名状态使用 React 文本/输入控件，无 HTML 拼接 | 真实页面与 TSX 回归；未知运行时状态明确显示 |
| 持久化/幂等 | 【确凿证实】新增来源版本保留原安装；两个进程仅一方占本人名额；错误不自动重试 | 来源、版本、名额继续 SQLite；包内容继续不可变文件 |
| 依赖/环境 | 【部分证实】本批复用已锁定的 cryptography/Pydantic/httpx2/anyio；Python 及前端矩阵见实施记录 | 不新增运行期 pip/npm 安装；镜像内的 CLI 由部署方锁定 |
| 防御证伪 | 【证伪为假警报】GitLab 路径限定、ZIP 链接防护、签名错误、大小写重复、不同 issuer/tenant 名额均实际拒绝 | 保留有针对性的回归，不把固定下载来源当通用 Git 安装器 |

## 二、来源、签名与不可变发布

| provider | 配置与校验 | 边界 |
|---|---|---|
| `github` | repository + 40 位 commit + subdirectory + license；commit/tree/blob SHA、模式和大小 | 公开 GitHub 精选来源；兼容旧配置省略 provider |
| `gitlab` | 准确 base_url + repository + 40 位 commit + subdirectory + license；commit、分页 tree、blob SHA/大小 | GitLab.com 或部署明确批准的内部服务；不读取任意 Git URL |
| `archive` | 原始 ZIP URL + SHA-256 + license，可选 Ed25519 公钥/签名 | 不跟随重定向、不收查询凭据、不收 HTTP 压缩编码 |

公网使用 HTTPS。内部 HTTP/私网依旧要求 `TC_STUDIO_EXTENSION_PRIVATE_ORIGINS` 批准准确 origin，逐请求解析并固定 IP。GitLab 项目路径作为单个 URL 编码参数，最多读取六页/512 个目录条目；返回的绝对路径、目录外路径、重复、链接、submodule 和摘要错误均拒绝。

archive 的 Ed25519 公钥和签名分别为规范 Base64 的 32 和 64 字节，签名覆盖整个 ZIP 原始字节。公钥由管理员在来源配置里固定；管理员须独立核对发布方公钥。产品记录 `digest_only` 或 `ed25519` 和公钥指纹，内容审核仍是 `unreviewed`。市场收录、HTTPS、摘要或签名通过都不等于内容安全认证。

调用链：

```text
管理员保存来源 CAS
 → 用户选择“新建个人技能”或“已有技能新增版本”
 → 下载前校验来源版本、目标所有权和目标版本
 → 取得 skill-download 工作名额，下载/验签
 → 下载后校验来源
 → 共用包格式/路径/链接/炸弹检查
 → 发布不可变文件
 → SQLite 写事务内再次校验来源版本、启用状态及导入 owner
 → 登记新版本；个人安装指针不自动移动
```

每身份最多一个下载、全站四个，网络总期限 120 秒、工作租约 150 秒。网络等待和文件工作不在 SQLite 写事务内。恢复导入也执行来源检查，停用来源不能通过崩溃恢复绕过。

实现入口：[来源模型与适配](../core/extensions/sources.py#L43)、[来源导入 API](../apis/extensions.py#L763)、[版本发布事务](../core/extensions/store.py#L453)。

新增接口参数：

```text
POST /api/extensions/sources/{source_id}/import
  ?expected_source_version=N
  &asset_id=<可选的本人技能ID>
  &expected_version=<目标技能版本>
```

## 三、容器脚本、资源和生命周期

部署提供 `TC_STUDIO_SKILL_DOCKER_ENABLED=true` 和 `TC_STUDIO_SKILL_RUNTIME_PROFILES`。普通用户无权通过技能、BOT、MCP 或脚本入参修改这些配置。各 worker 须使用一致配置；变更部署 profile 后重启对应 worker。当前 profile 不是一个通过 UI 修改的插件市场。

profile 字段为 `id`、`label`、固定 digest `image`、容器内 Python3 `launcher`（默认 `/usr/local/bin/python3`）、`command` 参数数组、`suffixes` 和 1–30 秒 `timeout`。命令必须包含且仅包含一个完整参数 `{script}`；其他占位符拒绝。Python `.py` 保留原执行器。

典型 command：Bash 用 `/bin/bash --noprofile --norc {script}`；Node 用镜像内绝对 Node 路径和 `{script}`；额外 CLI 同样只能使用管理员固定的绝对命令和参数。bootstrap 需要镜像中有 Python3 标准库；所需 Bash/Node/CLI/依赖必须预先构建进镜像并固定摘要。

调用必须满足当前完整身份、安装/绑定、扩展及技能开关、operator、脚本版本和 profile 匹配，然后确认本次入参/版本/profile 指纹/超时。审批后的 caller 字典变动不能替换已确认入参；解绑、撤权、取消或 profile 改变会终止执行。

启动前以有界 `docker image inspect` 拒绝声明 VOLUME 的镜像，避免镜像隐式创建可写磁盘卷；关闭继承的健康检查和 Docker 日志驱动。容器固定 `--pull=never`、`--read-only`、UID 65534、`--network=none`、`--cap-drop=ALL`、`no-new-privileges`；无宿主挂载、Docker socket、配置、数据库、秘密或 RPC 云客户端。限制为 32 pids、512 MiB 内存/同额 swap、1 CPU、128 文件描述符；`/tmp` 和 `/work` 为各 32 MiB 的 noexec/nosuid/nodev tmpfs。

实现入口：[部署 profile](../core/extensions/script_runtime.py#L28)、[镜像检查](../core/extensions/script_runtime.py#L156)、[执行器](../core/extensions/script_runtime.py#L191)、[Agent 审批与产出](../core/extensions/agent_tools.py#L263)、[跨进程名额](../core/extensions/work_limits.py#L13)。

脚本协议：stdin 接收一个 JSON 对象，stdout 返回一个 JSON 值。可向 `TC_STUDIO_OUTPUT_DIR` 写直接文件，bootstrap 收集后封装为协议结果；宿主重新校验，再通过当前 Agent 文件工作区登记产出。

| 限制 | 当前值 |
|---|---|
| 单次包内容/协议输入 | 8 MiB / 12 MiB |
| 脚本 stdout/stderr/结果 | 128 KiB / 32 KiB / 128 KiB |
| 产出 | 最多 16 个直接普通文件，单个 1 MiB、合计 4 MiB |
| 并发 | 每完整身份 1、全站 4；120 秒固定工作租约 |
| 执行 | profile 1–30 秒，宿主总预算加 5 秒，清理另限 10 秒 |
| 崩溃补偿 | 标签 45 秒到期；共享回收器每 30 秒扫描本数据库所有者的 MCP/skill 容器 |

产出拒绝链接、特殊文件、隐藏/越界路径、大小写重名和超额内容；JSON 拒绝 NaN/Infinity。宿主不回显任意容器 stderr、环境、脚本或路径。结果未知时不自动重放。名额是事实协调，不是跨机器执行器或可恢复容器任务。

## 四、回归与证伪

| 自动化用例 | 断言 |
|---|---|
| `test_archive_pins_bytes_and_optional_publisher_without_executing` | 摘要、签名、跳转、编码、超大响应必须分别拒绝 |
| `test_real_tcp_archive_with_deployment_origin_and_digest_only` | 真 TCP 下载沿用准确 origin/DNS/IP 策略，不附 Authorization |
| `test_gitlab_fixed_commit_tree_and_blob_fences` | 固定 commit/内容 SHA、目录范围、模式、大小、重复和形状 |
| `test_source_pin_upgrade_preserves_install_and_checks_current_target_before_network` | 过期来源/目标先拒绝；升级只增加版本；完整身份隔离 |
| `test_source_revocation_at_publication_and_recovery_is_fenced_inside_transaction` | 发布和恢复都不能使用已停用/改版来源 |
| `test_container_script_requires_exact_consent_and_current_binding` | 缺确认、拒绝、运行时变更、解绑无执行/无产出；入参不被后来变动覆盖 |
| `test_timeout_output_flood_and_start_failure_kill_client_and_release_slot` | 限时终止 Docker 客户端、请求清理容器、释放名额且不重试 |
| `test_inflight_cancellation_revocation_and_profile_change_stop_without_retry` | 取消/撤权/profile 变更只启动一次并清理 |
| `test_trusted_launcher_local_protocol_and_file_checks` | 本机 Bash/Node 协议、链接产出、洪泛、无效 JSON、拒读 stdin 的超时 |
| `test_two_real_processes_share_one_personal_execution_slot` | 两个独立 spawn 进程只能一个取得本人名额 |
| `test_janitor_selects_only_owned_expired_extension_containers` | 只清本数据库、正确类型、已到期容器 |
| `test_image_declared_volume_is_rejected_before_any_container_start` | 声明隐式磁盘卷的镜像在启动前拒绝 |
| `test_cancel_during_client_creation_keeps_handle_for_cleanup` | OS 创建到 handle 交接窗口取消后，客户端仍被终止，清理请求已发送 |
| `test_skill_only_lifespan_runs_and_stops_container_janitor` | 仅启用技能容器时仍启动并可停止回收器 |
| `web/scripts/test-extension-sources.mjs` | 具名表单、版本化导入、失败恢复、内容/签名事实区分与专用审批 |

实际浏览器另验证：签名包导入、旧签名拒绝且错误后按钮恢复、正确签名登记第二版而第一版仍安装、GitLab 表单保存及 390×844 无横向溢出。测试在源码/数据副本运行，不访问真实 BOT、Token 或用户文件。完整数字见 [实施记录](EXTENSION_IMPLEMENTATION.md)。

## 五、验收和后续边界

E28 独立 Docker 探针仍因 `overlay2` 只读在创建阶段失败；没有重启、清理或改动现有用户容器。本机进程/伪 Docker CLI 测试只证明协议、参数、超时和清理编排，不证明内核隔离。

Docker 可写后，用只包含合成代码的独立固定镜像，通过 `TC_STUDIO_TEST_SKILL_IMAGE` 运行 `test_real_skill_container_limits_and_cleanup_opt_in`，并补超时/SIGKILL/orphan、网络及压力实测。最终新镜像双 worker、真实 GitLab/市场供应商仍另验；Linux/OIDC 生产放最后。

E28 当时未接非 Python 合成验证和 Roots/Sampling。后续 E29 已补 [受限资源权限](EXTENSION_CLIENT_RESOURCES_DESIGN.md)；E30 已补 [容器脚本合成验证](EXTENSION_VALIDATION_DESIGN.md)，包括本次明确确认、固定版本/profile、取消和私人历史，测试文件不加入会话，Python 原协议保持兼容。真实 Docker 验收没有因此自动完成，E30 独立创建探针仍 exit 125 / overlay2 只读。

E28 当时未提供市场发现或私有来源；后续 E31 两目录和个人令牌的当前范围见本页开头。任意 Git URL、源码提交签名验证、自动依赖安装、对外 MCP Server、PostgreSQL/Redis 或多主机/多 Pod 仍未交付。固定 ZIP 的 Ed25519 不冒充通用供应链证明，固定 image digest 的内容完整性仍以 Docker daemon 的镜像存储为信任前提。

依据：[GitLab Repositories API](https://docs.gitlab.com/api/repositories/)、[HTTPX Async streaming](https://www.python-httpx.org/async/)、[Agent Skills](https://agentskills.io/specification)。GitLab 文档直取返回 403，接口字段通过 Context7 的官方文档索引核对，未用真实仓库下载冒充供应商验收。
