# E27：MCP 机器认证、企业授权与远端令牌撤销

更新：2026-11-13。适用单机多进程、共享本机 SQLite；沿用官方 `mcp==2.3.0`、完整身份隔离和 E26 容量约束，不要求 Redis。
本文件描述实际产品入口、信任边界和本机验收，不将外部服务互操作或生产 OIDC 验收标成完成。

## 一、决策与能力范围

个人 OAuth、机器身份、企业用户授权是三种不同的授权关系。公共 BOT 只共享配置：用户复制模板得到自己的连接，秘密、令牌、授权状态和撤销记录按 `issuer + tenant_id + subject + asset_id` 隔离。
即使多个用户填入同一服务账号，TC 的状态仍分开；但服务商会把它们视为同一个账号，这是部署方选择的外部权限边界。

| `auth_type` | 产品行为 | 凭据与限制 |
|---|---|---|
| `oauth` | 保留浏览器授权码 + PKCE、预注册/DCR/CIMD、持久化刷新 | `client_secret` 单独加密；可配置固定 `oauth_issuer`。浏览器授权按钮仅用于此模式 |
| `client-credentials` | 官方 `ClientCredentialsOAuthProvider`；机器服务账号 | 必填固定 `oauth_issuer`、预注册 `client_id`；Basic/Post 二选一，密钥走凭据接口，无动态注册 |
| `private-key-jwt` | 官方 `PrivateKeyJWTOAuthProvider`；`client_credentials` grant + JWT 客户端认证 | 私钥加密保存；RS256/RSA 2048–4096 或 ES256/P-256，每次生成 60 秒、新 `jti`、固定 issuer audience 的断言，可填 `kid` |
| `enterprise` | 官方 `IdentityAssertionOAuthProvider` + TC 的 RFC 8693 IdP 交换适配器 | MCP AS 与企业 IdP 分别固定 issuer/client ID/Basic 或 Post。当前用户单独提供 IdP subject token 和 IdP 客户端密钥；不使用 TC 登录令牌 |

机器与企业模式在令牌到期后重新获取访问令牌，不保存/使用服务商顺带返回的 refresh token；访问令牌必须有正数有效期。服务商要求的额外 scope 不自动批准，返回提示要求用户修改配置并重新审核。

企业模式的两步交换为：

```mermaid
sequenceDiagram
    participant C as TC个人连接
    participant I as 固定企业IdP
    participant A as 固定MCP授权服务器
    participant M as MCP服务
    C->>I: RFC8693 subject_token + audience + resource
    I-->>C: 本次ID-JAG
    C->>A: jwt-bearer grant + ID-JAG + MCP客户端认证
    A-->>C: 有期限访问令牌
    C->>M: Bearer访问令牌
```

IdP 必须实际支持 ID-JAG，并为该用户、客户端和 MCP 配置授权。`subject_token_type` 可选 ID Token 或 Access Token；到期后由用户更新。当前没有自动登录企业 IdP、保存企业用户密码、自动刷新 subject token 或任意脚本回调。ID-JAG 不缓存、不写库；外部 AS 负责验签、完整 claims 校验和一次性消费。合成 AS 测试实际验证签名、aud/iss/exp/iat/sub/jti/client_id/resource 及重复消费。

企业自动登录/subject token 续期与云工作负载身份适配已按用户决定列入 [后续增强规划](EXTENSION_ROADMAP.md)。当前收尾已有认证链，不将这两项视为所有 MCP 连接的前置条件。

## 二、凭据边界、生命周期和版本围栏

- `config.py` 只接受公共配置；PEM、client secret、IdP subject token 只能通过 `/credentials` 保存到现有 AES-GCM vault。API/list/template 不返回秘密值。私钥仅允许两种明确算法和匹配密钥类型。
- 配置中的 issuer 先经 NetworkPolicy；每个实际元数据/token/IdP/revoke 请求仍经 DNS 校验、IP 固定和响应大小限制。令牌端点必须与其 issuer 同源，拒绝跨源元数据注入；不跟随撤销重定向。
- 机器认证必须在 MCP 声明的授权服务器中找到配置 issuer；企业认证直接向配置的 AS 取元数据，MCP 无法替换目标 IdP/AS。企业第一步响应必须明确为 ID-JAG token type，错误响应不交给第二步。
- 复用 E26 准入及 `oauth` SQLite 租约；网络不在写事务中执行。自己的合法令牌写入推进 admission/活动/监听的凭据版本，保留健康状态、启动预算和熔断 generation。
- 显式改凭据会清除派生 token/client/discovery 并递增配置/凭据版本；更改服务地址、issuer、客户端、scope、IdP 或签名设置同样失效秘密。旧配置先按模型补默认值再比较，避免升级默认字段导致误清凭据。
- 发送前检查配置/凭据版本和租约；撤销时删除 `oauth` 租约、递增版本。旧 worker 即使收到迟到 token，也不能写回或继续发请求。网络已经收到的请求无法本地回滚。
- 监听初始化后固定访问令牌、释放刷新租约；工具调用发送前也移除 OAuth 自动认证器。远端执行写入后再返回 401，不会触发换令牌重放工具。

身份、issuer 和凭据是彼此独立的：TC 当前登录身份决定能管理哪个连接，外部凭据决定服务商授予什么权限。保存同一个高权限机器账号不会获得 TC 内其他人的知识库或会话访问权，但可能获得该机器账号在服务商的权限。

## 三、明确区分本地断开与 RFC 7009 撤销

接口均在 `/api/extensions/mcp/{id}` 下。新增远端操作使用 operator 身份；本人可以清除本地凭据。共享模板不直接授权或撤销。

| API / 用户动作 | 行为 |
|---|---|
| `GET /oauth/status` | 本人已保存 token/到期时间、配置版本及脱敏远端撤销状态；`Cache-Control: no-store` |
| `DELETE /oauth/token?expected_version=N` / 仅清除本地授权 | 原子删除此连接所有本地秘密、OAuth state、刷新租约及旧撤销快照，递增版本；不向远端发请求。兼容旧调用时可省版本，新 UI 始终带当前版本 |
| `POST /oauth/revoke`，正文 `{"expected_version":N}` / 撤销服务商令牌并断开 | 先原子失效本地凭据，再使用原授权发现的 revoke 端点显式请求；失败时可同入口主动重试。不能将接口成功的 HTTP 200 直接解释成远端撤销成功，须读取 `remote_revocation.state` |

远端撤销只处理当前连接 access/refresh token，不注销企业登录、不删除服务账号/客户端注册、不撤销 IdP subject token，也不回滚已经执行的工具操作。停用、删除和清除单个凭据不会偷偷触发外部 revoke。

1. 在一个 SQLite 写事务中，读取并加密封装原 token、必要客户端认证和原端点，删除可用于 MCP 的所有秘密/state/刷新租约，增加配置/凭据版本，再保存撤销事实。
2. 不猜 `/revoke`；只接受原 AS 元数据声明且与其 issuer 同源的端点。没声明返回 `unsupported`，来源不安全返回 `unsafe_endpoint`，不支持认证返回 `unsupported_auth`；本地仍已断开。
3. 脱敏快照用原身份/连接及 `oauth.revocation` 作为 AAD，最多 120 KiB，每资产仅一条，重试领取窗口为 24 小时。成功、仅本地清除、删除资产会擦除；到期禁止领取新 owner，已领取的一次操作仍受 30 秒网络期限及 45 秒租约约束，后续有界维护擦除密文。物理磁盘满时擦除仍受既有存储故障边界约束。
4. 最多 16 个全局、每完整身份 2 个远端撤销 owner，SQLite 45 秒租约；实际整次网络上限 30 秒，每请求 10 秒，响应最多 16 KiB。崩溃不后台重发，租约到期后用户可从另一 worker 主动重试。
5. refresh token 优先，然后 access token；已获 HTTP 200 的项不再请求。RFC 7009 的 200 同时覆盖已无效 token，所以只表示“服务商接受请求”，不表示所有分布式资源服务器瞬时失效。响应正文不保存、展示或记录。
6. 失败保留 `failed / partial`；取消、断网和超时可能已经产生远端效果，记录 `unknown / partial`。不自动重试。显式重试至少等待指数退避 2–32 秒，尊重服务商 `Retry-After` 并限制为 300 秒；429/503 或明确冷却会停止本批后续 token 请求。
7. 有旧快照但又手工保存了新凭据时，远端操作拒绝混合两轮授权。先重试旧撤销，或选择仅本地清除；旧撤销完成不会删除新凭据。状态会显示当前是否又有访问令牌。

部署暂时缺主密钥或旧密文不可解时，仍允许本地原子断开；远端操作标明 `credentials_unavailable`，不阻止清除，也不发送无法认证的请求。

记账版本升级到 **1.6**：待处理密文槽固定 131100 字节载荷 + 128 字节行开销，成功/到期后缩为 1024 + 128。创建记录会替代至少一条被删除的同尺寸秘密槽，在刚好满额时仍能断开。槽内失败/结果/租约更新不增长额度。升级会重算账本，历史业务事实不回退为 JSON。

界面新增三种认证选项、issuer/client/scope/签名/IdP 具名字段，和原凭据一起用“保存连接”；高级 JSON 导入仍可用。授权/撤销是明确外部动作，草稿未保存时禁用。撤销请求失败也会重新读取本地状态，避免将服务器已断开的连接显示为仍授权。

## 四、实证缺陷与证伪

| 检验项 | 结论与处置 |
|---|---|
| 非法 issuer、跨源 token endpoint、扩大 scope 会窃取机器密钥 | 【证伪为假警报】实际 TCP 中 grant/注册均为零；企业 AS 不可信时连 IdP 交换也不发起。外部业务权限仍取决于 IdP/AS 正确实现 |
| 长监听必须一直占有刷新锁 | 【证伪为假警报】初始化后有效租约为零，另一独立存储实例可成功取得；历史租约行 `expires_at=0` 保留，不能把行仍存在当成锁仍持有 |
| 一个 worker 换令牌会使另一 worker 重复交换 | 【证伪为假警报】真实双 Uvicorn worker，对三种模式分别验证首次一次交换、过期再一次交换；并发者可得到 409，显式后续请求使用已缓存 token |
| 远端撤销失败代表本地凭据仍有效 | 【证伪为假警报】503 和取消后秘密已清空，另一个 worker 立即看到未保存 token；界面显示失败及主动重试，成功后清除快照 |
| 旧配置没有新增字段时误清凭据 | 【确凿证实，已修】模型默认值规范化后再比较；专门回归旧 Bearer 配置改名保留凭据，真正 issuer 变化仍清除 |
| 写锁前旧配置被并发修改，失效判断仍使用旧快照 | 【确凿证实，已修】凭据边界比较移入写事务；确定性插入另一已提交 URL/凭据，再请求改回旧 URL，断言新目标 token 不被保留 |
| 成功测试连接后 UI 仍显示未保存 token | 【确凿证实，已修】浏览器复现，成功操作后刷新授权事实，并用 target/version/identity 围栏过滤迟到结果 |
| 旧协议取消清理窗口仍可创建第二个问题 | 【确凿证实，已修】22 模块初轮出现 1 failed / 372 passed / 2 skipped；owner task 进入 cancelling 后分配等待记录前拒绝，网络 URL 校验后再复核。只在隔离副本移除 owner 围栏时，新确定性测试失败，修后通过 |
| OAuth 回调在 DNS 解析后断开授权仍发送 client secret | 【确凿证实，已修】在 `NetworkPolicy.resolve` 后注入本地 disconnect，旧 token exchange transport 没有发送前 OAuth lease 检查；现在使用 `GuardedTransport(request_guard=storage.check)`，断开后底层 exchange 为 0 |

这次未发现或声称修复“企业 IdP 已授权账号之间越权”之类未实证外部漏洞；验证范围是 TC 的连接隔离、出站边界及生命周期。

## 五、回归与验收边界

| 测试与证据 | 断言 |
|---|---|
| `test_real_machine_grants_cache_expiry_and_remote_revoke` | Basic/Post、RS256/ES256、企业两种认证的真实 TCP，缓存、过期、fresh jti、远端撤销、清除bootstrap与不自动重连 |
| `test_untrusted_authority_endpoint_and_scope_never_receive_machine_secret` | issuer/端点/scope 被替换时没有 token grant 或 DCR |
| `test_enterprise_does_not_forward_login_token_or_accept_wrong_idp_grant` | IdP 拒绝、错误 issued token type、AS 指向其他源不发第二步；两步 token 不串用 |
| `test_two_real_http_workers_share_machine_acquisition_and_remote_revocation` | 两个独立 spawn Uvicorn、同 SQLite；三种模式首次/到期单次交换、跨 worker 状态/重复撤销 429、本地撤权后测试 428 |
| `test_revocation_during_token_exchange_fences_late_secret_write` | 迟到 token 不能越过版本/租约写回 |
| `test_real_machine_write_effect_then_401_is_not_replayed` | 三种认证发生写入后 401 只执行一次，无自动换令牌重放 |
| `test_machine_auth_legacy_http_and_sse_discover_and_call` | 三种认证 × 历史 HTTP/旧 SSE，真实 TCP 发现目录与显式批准后执行一次；独立生命周期关闭 |
| `test_machine_listener_uses_frozen_token_after_releasing_refresh_lease` | 真实 TCP 初始化后固定令牌，另一存储实例能取得刷新租约 |
| `test_partial_revocation_skips_already_accepted_refresh_token_on_retry` | 明确部分成功，重试只请求未成功 token |
| `test_revocation_honors_bounded_provider_retry_after_without_replaying` | 数值 900 限为 300 秒；429 后只发一条，refresh/access 不串行冲破冷却 |
| `test_two_processes_have_one_revocation_owner`、取消/失败用例 | 真 spawn 竞争仅一 owner、取消结果 unknown、完整身份隔离、另一 store 读取及重试 |
| `test_extensions_oauth_api.py` | 无效配置 422、秘密脱敏、错误曲线、派生 token 清理、旧配置兼容、满额撤销/到期擦除及资产删除 |
| `test_cancelled_owner_rejects_reverse_rpc_during_sdk_cancellation_drain`、旧协议 TCP 取消用例 | owner 已取消但 drive.finally 尚未执行时拒绝新问题，不新增 SQLite 等待记录 |
| `web/scripts/test-mcp-auth.mjs` | 具名字段统一保存、PEM 多行、草稿不触发已保存动作、失败仍载入本地状态、授权事实刷新、模板没有秘密/撤销入口 |
| 真实浏览器桌面 1280×633 / 窄屏 390×844 | Client Credentials 503 失败再主动重试成功，企业 ID-JAG 测试及改名只增加一次版本、秘密保留，企业仅本地清除不增加 revoke；私钥连接成功且 PEM 不回显；无横向溢出 |

运行测试必须使用 `scripts/run_isolated_checks.py`。本次依赖未新增，保留现有锁定 SDK/加密依赖；测试和浏览器全部使用合成数据，无真实提供商凭据，不读取开发者 BOT/配置/数据库。
三种新认证都有现代 HTTP、历史 HTTP 与旧 SSE 的真实 TCP 证据；两种密钥认证方法和两种私钥签名算法的详细组合见测试参数，不扩大成任意提供商或任意认证方法均已互操作。

最终 Python 3.13 的 22 模块 **385 passed / 2 skipped**，3.11 / 3.12 的 9 模块分别 **192 passed**，认证/容量/监听/活动 TSX 共 **87 passed**，正式构建及桌面/窄屏浏览器通过，详情汇总在 [实施记录](EXTENSION_IMPLEMENTATION.md)。真实供应商兼容、新镜像 Docker、Linux 隔离及生产 OIDC 仍未验；Docker daemon 只读是前批已记录的环境阻塞，本批不重启现有用户容器。更多来源/受控运行时、roots/sampling 兼容等继续按 [剩余任务](EXTENSION_COMPLETION_AUDIT.md) 执行，整体目标未完成。

官方依据（本次在线文档及锁定 SDK 源码核对，未运行 WeKnora）：

- [MCP Client Credentials 扩展](https://modelcontextprotocol.io/extensions/auth/oauth-client-credentials)
- [MCP Enterprise-Managed Authorization](https://modelcontextprotocol.io/extensions/auth/enterprise-managed-authorization)
- [Python SDK 2.3.0 OAuth clients](https://github.com/modelcontextprotocol/python-sdk/blob/v2.3.0/docs/client/oauth-clients.md)
- [Python SDK 2.3.0 Identity Assertion](https://github.com/modelcontextprotocol/python-sdk/blob/v2.3.0/docs/client/identity-assertion.md)
- [RFC 7009，尤其 2.1 / 2.2 / 2.2.1](https://www.rfc-editor.org/rfc/rfc7009)
- [RFC 8693 Token Exchange](https://www.rfc-editor.org/rfc/rfc8693)
