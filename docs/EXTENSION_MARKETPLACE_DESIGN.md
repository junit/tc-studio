# E31：市场发现与私有来源授权

> 此文保留 E31 时点的接口、安全审查与验收记录。当前发现页操作已由 [E38：结果直接安装／添加](EXTENSION_DISCOVERY_INSTALL.md) 替代；原 resolve/import API 仍兼容，npm/PyPI 等 stdio 包已增加识别及精确批准环境匹配。请勿用下文旧版“草稿／预览／导入”步骤指导用户。

更新：2026-11-13。范围为单机多进程、共享本机 SQLite。实现入口为
[市场适配器](../core/extensions/marketplace.py)、[来源授权](../core/extensions/source_access.py)、
[来源下载](../core/extensions/sources.py)、[API](../apis/extensions.py) 和
[市场界面](../web/src/components/panels/agent/ExtensionMarketPanel.tsx)。
精确验收数字、过程失败和当前指纹见 [实施记录](EXTENSION_IMPLEMENTATION.md#e31-市场发现与私有来源授权验收2026-11-13)。

## 一、审查全景评估与证伪结论表

| 风险维度 | 审查假设 / 潜在风险点 | 检验方法与实测结论 | 严重级别 | 处置建议与状态 |
|---|---|---|---|---|
| 执行沙箱 / 凭据 | 市场收录或导入会执行安装脚本，令牌进入技能包 | 【证伪为假警报】搜索/解析无安装写入；导入仅登记不可变版本。源码链、API 与实际浏览器确认未安装、未关联；来源头只在宿主 HTTP 构造，清单不含令牌 | — | 延续原沙箱、profile 和逐次执行确认；本批不改其权限 |
| 鉴权 / 门禁 | 共享来源能携带他人令牌；个人副本改绑目标后复用旧令牌 | 【证伪为假警报】共享来源不能保存秘密。个人副本必须精确匹配当前管理员模板，不能改绑；不同 issuer/tenant/subject 均 404，管理员也无读取特权 | — | 个人来源 + AES-GCM/AAD；旧模板改版后重新创建并授权，已实现 |
| 并发 / 状态 | 在途撤销后继续发请求或发布；A worker 缓存看不到 B 的清除 | 【确凿证实】反向移除发布或 DNS 后检查会让回归失败。正式代码两真实 Uvicorn worker：A 下载、B 清除，A 返回 409、零发布；原 owner 的网络结果不自动重试 | P2 | 下载前、DNS 后发包前、响应/分块后、最终发布事务与恢复复核；已实现 |
| 输入 / 资源 | 目录任意 URL、过大/压缩/嵌套 JSON、ZIP 炸弹 | 【证伪为假警报】目录地址固定，分页仅作为参数；市场 2 MiB，响应拒绝压缩；JSON 非对象/无效结构安全失败；导入复用 ZIP 大小/成员/链接防护 | — | 市场独立 25 秒总期限，来源沿用 120 秒；不运行解析到的命令 |
| 渲染 | 市场标题/描述注入 HTML，远程 SVG 或元数据头自动生效 | 【证伪为假警报】React 文本、无图标请求，无动态 HTML；API 丢弃 packages、icons、所有头值；实际浏览器恶意文本零 img 节点 | — | MCP 只填入待核对草稿，工具仍需同步审核；已实现 |
| 持久化 / 幂等 | 新增 JSON 文件目录、每次重写全部记录；失败下载占锁 | 【证伪为假警报】无新文件型元数据或全量目录缓存；SQLite 短事务写额度/凭据/版本，网络不持写锁；取消/失败释放工作名额，崩溃名额按 TTL 回收 | — | 个人安装指针不随导入移动；Blob 文件保留，Redis 非前置依赖 |
| 依赖 / 环境 | 为市场引入未锁定 CLI、npm/pip 或最低 Python 不兼容 | 【证伪为假警报】复用锁定 httpx2、AnyIO、Pydantic、cryptography；无新依赖、无外部安装器。3.11/3.12 同八模块各 146 passed | — | 原锁文件继续有效；本批复用已锁定环境，不冒充重新安装 |
| 防御有效性 | DNS 变为内网、重定向或签名来源可绕过既有边界 | 【部分证实】本机 DNS 返回保留网段，默认策略确实拒绝；在隔离进程批准三个准确来源后公开市场读取通过。跳转拒绝、跨来源敏感头拒绝、摘要/模板事务检查均有回归 | P2 / 部署边界 | 保留默认拒绝；企业 DNS/代理由部署方批准准确来源，不能由市场结果或普通用户授权 |

## 二、核心确诊问题深度剖析（仅 P0 / P1）

本批没有确认的 P0/P1 代码漏洞，不将“以前没有私有来源功能”写成凭据泄露。
下载已经发出的请求无法通过本地撤销收回；本地检查可阻止后续请求和新版本发布。
已导入、已安装的个人版本继续保留，来源授权清除不会追溯删除这些资源。

市场收录、Git 对象摘要、ZIP 的 Ed25519、合成验证通过分别是不同事实，均不能替代技能内容审核、许可核对、实际业务认证或执行审批。

### 一手接口依据与复用结论

| 来源 | 核对的一手契约 | TC 采用方式 |
|---|---|---|
| skills.sh | [Vercel skills v1.8.1 find.ts](https://github.com/vercel-labs/skills/blob/v1.8.1/src/find.ts)：`GET /api/search?q=...`，skills 的 id/name/source/installs；实际响应另有 skillId | 直接小型 HTTP 适配；不调用 `npx skills`，不摘取其安装器。此接口属于供应方，不是 Agent Skills 统一标准 |
| MCP 官方 Registry | [v1.8.9 OpenAPI](https://github.com/modelcontextprotocol/registry/blob/v1.8.9/docs/reference/api/openapi.yaml)：`GET /v0.1/servers` 的 search/limit/cursor/version；search 为名称子串 | 固定 `version=latest`，每页 20 条，原样传递有界 opaque cursor；保留发布状态，只对 active 条目提供 HTTP/SSE 草稿 |
| GitHub | [REST commits](https://docs.github.com/en/rest/commits/commits)、[Git database](https://docs.github.com/en/rest/git) | 只读默认分支最新 commit 一次，此后使用固定 40hex commit/tree/blob；解析确定实际目录和 frontmatter，再次导入固定提交 |
| GitLab | [REST authentication](https://docs.gitlab.com/api/rest/authentication/) | 个人访问令牌使用 PRIVATE-TOKEN；固定 commit/tree/blob 下载继续复用原适配器 |

实际公开只读核对：Skills/MCP 搜索各返回 20 条；`anthropics/skills` 的 pdf 解析为
commit `2c5958ecac7cee2b583967a2c4981d0f4a75c579`、目录 `skills/pdf`。
这次没有安装外部包、运行第三方脚本或使用真实私有来源令牌。

## 三、P2 / P3 重点弹性与工程边界修复

### 私有来源的完整链路

```text
管理员创建共享来源：固定 commit 或 ZIP SHA-256、许可证、auth_type
  → 用户按 expected_version 创建个人来源（不复制秘密）
  → 专用个人凭据接口保存 source.token，加密且 version 递增
  → 来源快照与 vault 读取前后检查
  → 每次请求前检查；GuardedTransport 在 DNS 后、发包前再次检查
  → 响应及 ZIP 分块后检查
  → SQLite 发布事务内复核个人来源版本、当前模板版本与启用状态
  → 登记个人技能版本；用户另行安装和关联 BOT
```

共同身份是 `issuer + tenant_id + subject + asset_id`。模板停用、删除、改版，个人来源停用/删除，
或者令牌清除/更新均阻止旧快照继续发布。恢复导入调用相同事务检查。
模板改版后不能将已有个人来源改绑新模板/新版本；重新创建个人来源并重新授权，防止令牌被转发给新的目标。
重复创建时新副本自动选择数字后缀，不覆盖旧副本或旧凭据；名称按 Unicode 码点截断，避免截断代理对。
清除令牌不要求模板仍可用，避免被撤销模板困住秘密。

[SecretVault.put](../core/extensions/secrets.py#L105) 在自身写事务内检查新来源凭据所引用的当前模板；
[publish_version](../core/extensions/store.py#L470) 在发布写事务内调用 `current_source`；
[GuardedTransport](../core/extensions/network.py#L123) 的 `request_guard` 位于 DNS 等待之后、底层请求之前。
这些检查不持有 SQLite 写锁进行网络 I/O。

### API 契约

| API | 参数 / 结果 | 权限及限制 |
|---|---|---|
| `GET /api/extensions/market/skills?q=...` | 2–100 字符，最多显示 20 条有效候选；无供应方分页契约时明确 truncated | operator，搜索主动触发，不缓存个人查询/结果 |
| `GET /api/extensions/market/mcp?q=...&cursor=...` | 名称子串搜索、最新版本；cursor 最多 1024 字符，作为查询值编码 | operator，绝不把 cursor 当 URL |
| `POST /api/extensions/market/skills/resolve` | `{repository, skill}` → 固定 source、指令 digest、名称、说明 | operator；不创建来源、技能、安装或 BOT 绑定 |
| `POST /api/extensions/market/skills/import` | `{source, instructions_digest, asset_id?, expected_version?}` | operator；仅公开固定 GitHub；下载后指令摘要需与预览一致；升级先检查本人目标 CAS |
| `POST /api/extensions/sources/{id}/clone` | `{name, expected_version}` | 本人身份；必须是当前可见、启用的共享来源；存个人副本 |
| `PUT /api/extensions/sources/{id}/credentials` | `{expected_version, values:{"source.token":"..."}}`；清除用 null | 当前个人来源，不能向共享来源保存；无主密钥拒绝明文回退 |
| `POST /api/extensions/sources/{id}/import` | expected_source_version、可选升级目标 | operator；私有来源必须先克隆与个人授权 |

本地冲突/过期 409，身份无访问 404，共享秘密/未授权 403，非法配置 422，额度 413，供应方错误/超时 502。
列表、凭据成功响应及市场成功响应使用 `Cache-Control: no-store`；本地频率限制为 429，含安全 Retry-After。
普通凭据清除只删除 TC Studio 保存的副本，服务商侧令牌由用户在其账户设置中撤销。

### 资源和错误边界

- 市场搜索/解析合用 SQLite：每身份同时 1 个、全站 4 个；最多 25 秒，名额 TTL 35 秒。
- 尝试窗口为滚动 60 秒：每完整身份 20 次、全站 120 次，跨 worker 共享；失败也计次，过期票据下次清理。错误不自动重试。
- 市场响应最多 2 MiB，不接受压缩；技能候选最多读取 1000 条，UI 展示前 20；MCP 单页最多 20，单条 remotes 最多 32。
- GitHub 解析目录最多 5000 条，truncated 拒绝；SKILL.md 继续 128 KiB。没有唯一目录、只有仓库根文件、或名字不符时要求人工登记固定来源。
- 来源下载沿用本人 1 / 全站 4、120 秒 / TTL 150 秒、16 MiB ZIP、成员/展开量/链接检查；原文及 Blob 不改为 SQLite BLOB。
- GitHub/ZIP 仅 Bearer，GitLab 仅 PRIVATE-TOKEN；令牌限 1–8192 无空白 ASCII。URL 不收查询凭据，所有跳转拒绝，不从元数据推导认证头。
- 浏览器目录/查询切换、停止等待、卸载和身份切换通过 AbortController + generation 拒绝迟到回调。停止等待不保证撤销服务器已开始的导入，用户应核对导入任务；服务器有固定总期限。

### 用户操作

在“我的扩展 → 发现扩展”主动搜索，技能先“查看固定版本”，核对仓库、提交、目录和许可后再“导入此固定版本”。
导入后检查内容、安装所选版本、关联当前 BOT。MCP 只“填入连接草稿”，核对 URL 和认证后保存、授权、同步并审核工具。
npm/PyPI/stdio 命令包只显示需管理员配置，不自动翻译为宿主命令或 npx/uvx。

私有来源在“来源”中从管理员模板创建个人来源，再填个人令牌。公共 BOT 不携带令牌；来源不会自动出现在模型工具环境。
无需 Redis，无需新增 JSON 存储开关，也没有增加默认外部网络执行能力。

## 四、证伪为假警报的分析

1. **“给来源加令牌就会共享给整个公共 BOT”**：模板不保存秘密，克隆不复制秘密；vault 的 AAD 绑定完整身份与 asset。
   他人即便知道 source id 或具有 admin，也不满足 `_get` 的个人访问条件。双真实 worker 用不同 subject/tenant/issuer 验证为 404。
2. **“GuardedTransport 检查 URL 后仍会 DNS 重绑定”**：逐次 resolve 检查全部地址、固定实际 IP、保留原 Host/SNI。
   新回归在 resolve 时撤销授权，断言底层 transport 零请求；删掉 request_guard 的隔离副本会失败。
3. **“市场元数据中的命令和认证头会被自动执行”**：API 仅输出有限文本及 HTTP/SSE 的无认证草稿，删除包执行参数、头值与图标。
   UI 点击只填表；SQLite 中零 MCP 资产，合成上游没有收到 MCP 请求。
4. **“停止来源或清除令牌没有效果，因为旧版本还在”**：来源授权控制新下载和新发布；已导入个人内容的保留是明确产品语义。
   不能把保存已获得的文件误报成继续读取私有服务。删除个人技能或卸载由独立操作控制。
5. **“公网 HTTPS 天然允许内网 DNS”**：默认策略实测拒绝本机代理 DNS 的保留地址。只在隔离只读验收中将三个准确市场/API 来源加入部署批准表，公开接口才读取成功；正式配置没有变化。

## 五、针对性回归测试用例清单

| 用例 / 文件 | 自动化断言目标 |
|---|---|
| `test_personal_source_credentials_are_encrypted_scope_bound_and_never_in_shared_config` | 密文不含输入令牌；配置/列表只返回 configured；完整身份和管理员隔离 |
| `test_private_source_clone_cas_cannot_rebind_or_send_before_authorization` | stale clone、未授权、错误字段/改绑在零网络时拒绝 |
| `test_private_source_rejects_invalid_header_tokens_without_saving` | 空值、空白、控制符、Unicode、8193 长度不保存 |
| `test_source_snapshot_catches_rotation_between_asset_and_vault_read` | 双连接读取窗口内的轮换不能发送旧令牌 |
| `test_private_source_revocation_during_fetch_discards_response_and_prevents_install` | 模板/个人停用、删除、令牌清除后响应不发布，名额释放 |
| `test_private_source_publish_and_recovery_recheck_template_under_transaction` | 发布/崩溃恢复均在当前模板检查下执行；模板撤销后仍可清除秘密 |
| `test_request_guard_rechecks_revocation_after_dns_before_any_header_is_sent` | DNS 等待后撤销，底层请求和头发送为零 |
| `test_private_adapter_headers_are_provider_specific_and_redirects_never_leak` | 三供应方准确头名；302 不跟随且仅一次请求 |
| `test_skills_search_matches_provider_contract_filters_invalid_and_never_installs` | 真实字段契约、重复和非法条目过滤、仅固定目录请求 |
| `test_registry_latest_cursor_and_safe_remote_drafts_strip_commands_credentials_and_icons` | latest、opaque cursor、active 草稿；删除不可信头值/命令/图标/模板 URL |
| `test_market_failures_are_bounded_private_and_never_retried` | 跳转、429、压缩、超限、顶层数组、坏 JSON、超时及错误 cursor；不泄露远端正文 |
| `test_market_resolves_actual_skill_directory_at_immutable_commit` | 目录不唯一、截断、链接、名称、SHA、bool size、浮动 commit 失败；正常固定解析 |
| `test_market_import_uses_fixed_pin_digest_and_existing_personal_publication_chain` | 指令 digest 不符零发布；成功仍未安装；不接私有令牌或浮动版本 |
| `test_market_api_no_store_errors_release_slot_and_shared_sqlite_rate_limit` | 错误释放名额；20 次后 429；另一 store 同额度，不同租户隔离 |
| `test_market_total_deadline_releases_slot_without_retry` | 整体超时返回安全错误并释放工作名额 |
| `test_two_tcp_workers_revoke_private_download_and_share_market_budget` | 两个真实 Uvicorn + 一个真实 TCP 来源；跨 worker 撤销/重授权、身份隔离、共享预算 |
| `web/scripts/test-extension-market.mjs` | 真 TSX 搜索/预览/明确导入、切换/卸载/身份/取消与迟到结果、异常恢复、游标编码、纯文本渲染 |
| `web/scripts/test-extension-sources.mjs` | 共享克隆、个人专用令牌保存/清除、版本更新、失败恢复和 MCP 草稿不自动保存 |

实际产品浏览器覆盖桌面、390×844、市场固定预览/导入、MCP 草稿和私有 ZIP 授权/下载/清除；
使用合成来源及独立 SQLite，不使用真实用户数据。公开只读接口另验，不能替代真实私有 GitHub/GitLab Token、OAuth 供应方或生产容器验收。
