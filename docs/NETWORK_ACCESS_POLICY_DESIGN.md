# 网络访问策略：实现、配置与验证

更新：2026-11-14，E37。本文件描述已实现的行为，替代 E36 的待实施方案。当前仍以单机、共享本地 SQLite、多进程为范围，无需 Redis；多主机、多 Pod、生产 OIDC 和 Linux 隔离验收按原计划另验。

## 1. 现在怎样配置

管理员在 **AI 智能体 → 列表底部「配置」→「网络访问」** 管理网页读取、技能来源与 MCP HTTP 的网站范围。仍使用窗口底部唯一的「保存更改」，与模型、能力设置共用草稿、错误提示和关闭保护。

网站范围有「关闭」「仅允许指定网站」「允许所有公网 HTTPS 网站」三种模式；允许列表和拒绝列表均支持域名及受限子域通配。扩展默认为所有公网，以兼容原有目录和服务连接；网页读取继续默认关闭。扩展规则覆盖发现、技能来源下载、MCP HTTP/SSE/Streamable HTTP 及其授权服务；stdio 容器的出站网络继续由受控启动模板决定。

「部署级私网例外」默认折叠，仅部署网络管理员可见。它用于可信内网服务或 Fake-IP 解析，网页和扩展分别批准，不能用它绕过拒绝域名。它影响共享此数据库的部署内所有认证范围，故普通租户管理员不能修改。

### 部署配置文件

支持项目根目录的 `network.toml`，或者通过 `TC_STUDIO_NETWORK_CONFIG` 指定文件。可从 [示例文件](../network.example.toml) 开始：

```toml
[network]
extension_private_origins = [
  "https://skills.sh",
  "https://registry.modelcontextprotocol.io",
  "https://api.github.com",
]
# 仅需要网页读取访问可信内网/Fake-IP 时另行配置；两类例外不互通。
# web_private_origins = ["https://docs.example.com"]
# extension_proxy_url = "http://127.0.0.1:7890"
# extension_ca_file = "/etc/tc-studio/ca.pem"
# extension_client_cert = "/etc/tc-studio/client.pem"
# extension_client_key = "/etc/tc-studio/client.key"
```

**只写确实需要锁定的字段。** 字段的优先级固定为：显式环境变量 > 文件 > 页面保存的 SQLite 值 > 默认值；不静默合并列表。环境变量显式为空、文件显式 `[]` 都表示零个例外，并锁定页面；遗漏字段才允许使用下一层。页面显示有效内容，并说明被环境或文件锁定。

文件仅接受 `[network]`，未知字段、错误类型、超过 64 KiB、显式指定但不存在的文件均拒绝，不回退放行。默认文件不存在时使用下一层；文件会重新读取，原子替换文件后，后续策略检查读取新值。证书与代理属于部署配置，已有客户端的 TLS/连接池在重建客户端时使用新配置；更新证书后应重新建立相关连接。

环境变量继续兼容：`TC_STUDIO_EXTENSION_PRIVATE_ORIGINS`、`TC_STUDIO_WEB_PRIVATE_ORIGINS`、`TC_STUDIO_EXTENSION_PROXY_URL`、`TC_STUDIO_EXTENSION_CA_FILE`、`TC_STUDIO_EXTENSION_CLIENT_CERT`、`TC_STUDIO_EXTENSION_CLIENT_KEY`。来源变量为逗号分隔字符串。直接 `python app.py` 不会自动读取 `.env`，但会读取 `network.toml`；云账号 `config.json` 不承担网络策略存储。

Compose 的网络变量使用未设置时不传入的映射，避免空默认值意外盖掉文件或页面。Docker 中需显式把文件只读挂载到 `/app/network.toml`，或挂载后设置容器内的 `TC_STUDIO_NETWORK_CONFIG`；复制一个宿主文件而不挂载不会生效。配置例子：

```yaml
services:
  tc-studio:
    volumes:
      - ./network.toml:/app/network.toml:ro
```

该段是 Compose 覆盖片段，应合并到现有服务并保留原有数据卷。文件和私钥由部署账户管理、限制读取权限；含凭据的代理 URL 不进入页面返回值，页面只显示去掉凭据的代理地址。`network.toml` 已排除出 Git 与 Docker 构建上下文，不打包部署秘密。

## 2. 规则的准确含义

| 输入或组合 | 实际结果 |
|---|---|
| `example.com` | 只匹配自身 |
| `*.example.com` | 匹配 `a.example.com`、`a.b.example.com`，不包含根域 `example.com` |
| `evil-example.com`、`example.com.evil.test` | 不命中上述精确域名或通配 |
| 同时命中允许和拒绝 | 拒绝优先，私网例外也不能覆盖 |
| 允许列表只填 `*` | 规范化为全公网模式，继续执行私网/元数据/资源限制 |
| `*` 混合其他域名、`example.*` | 拒绝，避免歧义 |
| 大小写、尾点、Unicode / punycode | 统一按实际 HTTP 客户端的 IDNA 规则规范化 |
| 私网例外 `https://service.example:8443` | 只批准相同 scheme、host、port；不授予子域、其他端口、其他协议 |
| 网页私网例外 | 仍仅 HTTPS / 443、完整非本地域名；不允许 IP 字面量 |
| 扩展私网例外 | 可准确批准内部 HTTP；默认仍要求 HTTPS；不接受路径、查询、凭据、通配 |

每类域名/来源列表最多 64 项。所有公网模式是网站业务范围，不是关闭 SSRF 防护。环回、私网及保留地址默认拒绝；准确例外之外的来源仍拒绝。云元数据和平台禁访地址、IPv4 映射绕过、NAT64/6to4/Teredo 等受限转换形式仍受硬性检查，批准准确来源也不能放开这些地址。

Chrome 企业策略、Dify 官方代理模板及 OWASP 两种业务场景见 [官方资料对照](NETWORK_POLICY_REFERENCE.md)。拒绝优先是 TC Studio 的契约，不推断其他产品使用相同匹配顺序；浏览器 URL 策略也不能替代服务端 SSRF 防线。

## 3. 权限、SQLite 和一次保存的边界

| 内容 | 管理者 | 存储及并发 |
|---|---|---|
| 网页、扩展网站规则 | 当前认证范围的管理员 | 既有 SQLite 能力策略，按完整 issuer/tenant 隔离，schema 3；旧 schema 1/2 可读取 |
| 部署级私网例外 | `admin` 且有已验证 `network_admin` 角色；本机关闭认证的管理员可管理本机 | 同一 SQLite 的独立部署设置行，独立版本 CAS |
| 代理、CA、mTLS 路径 | 部署账户 | 环境或只读文件；不由普通网页表单保存秘密 |
| MCP 个人连接、个人秘密 | 既有个人扩展权限 | 保持完整 issuer/tenant/subject 隔离，不因网站获准而授予他人连接权限 |

不把普通 OIDC 租户 `admin` 提升为部署网络管理员。生产身份角色映射本轮只有应用侧权限回归证据，真实 IdP 验收仍另列。

`GET /api/agent/capabilities` 返回当前网站策略；只有部署网络管理员收到 `deployment_network` 的有效来源与来源标签，其他管理员为 `null`。`PUT /api/agent/capabilities` 保存能力与两类网站规则；`PUT /api/agent/network/deployment` 保存部署例外：

```json
{
  "expected_version": 0,
  "extension_private_origins": ["https://skills.sh"],
  "web_private_origins": []
}
```

两类 CAS 冲突或改变被环境/文件锁定的值返回 409；无权返回 403；无效部署配置返回安全的 503，不带配置正文或代理凭据。读取响应 `Cache-Control: no-store`。审计记录修改人、版本及数量，不写私密配置正文。

页面先完整校验所有分区，再按需保存：范围策略 → 部署例外 → 模型。各部分确认成功才推进相应基线，后续失败保留尚未完成的草稿，重试只保存未完成部分。统一按钮不伪装成跨配置文件和 SQLite 的事务；断连时若结果未知，提示重新读取核对。环境或文件锁定值允许等值写入 SQLite，以建立未来撤去部署覆盖后的持久回退值，但不能在页面改变其有效范围。

单机多进程只需共享同一本地 SQLite；没有进程永久缓存，也没有持有数据库写锁进行 DNS/网络 I/O。不同主机各自使用独立 SQLite 不能据此推导全局一致性。

## 4. 请求发送及撤销

纯匹配实现位于 [network_rules.py](../core/network_rules.py)，加载/持久化在 [network_settings.py](../core/network_settings.py)。两类传输保留各自执行模型：

- **扩展 HTTP**：[GuardedTransport](../core/extensions/network.py) 在解析前检查网站规则，DNS 后及发送前再次复核；固定目标 IP，保留原域名 Host/SNI/TLS。静态秘密不转发给其他来源，不自动采纳通用代理环境变量，不自动重试有副作用的请求。响应与长流使用原有限额，空闲读取每 0.5 秒复核策略，撤销时取消待读并关闭源流。
- **网页读取**：[web_access.py](../core/agent/web_access.py) 每次读取最新授权与规则，父进程每 0.25 秒复核网站授权及原已批准的私网例外；撤销会终止并回收网络进程，包含 DNS 或正文无响应期间。子进程在发送和正文读取时再检查，保持 HTTPS/443、内容类型、大小、时间和 SQLite 配额限制。

其他执行能力仍按任务启动快照工作；网络权限收紧会影响正在运行任务的后续网络请求，不能拿旧快照持续访问已禁止的网站。撤销不能撤回远端已经收到或完成的操作。策略轮询间隔不是实时系统的硬时延保证，进程调度和回收仍有开销。

## 5. 已实测的问题与证伪

| 假设 / 问题 | 结论及证据 | 处置 |
|---|---|---|
| 仅环境变量、无页面或配置文件 | 【确凿证实】E36 的功能缺口 | E37 补齐加载器、权限 API、统一页面和 SQLite |
| 单独 `*` 会放开私网/元数据 | 【证伪为假警报】模式匹配后仍校验全部 DNS 地址和硬禁访目标，混合安全/危险结果也拒绝 | 保留负向回归 |
| 通配可以命中伪后缀或根域 | 【证伪为假警报】按带 `.` 的完整后缀匹配，精确规则与子域规则分别处理 | 覆盖根域、深层子域、假后缀 |
| Unicode 拒绝域名与实际 HTTP 域名相同 | 【确凿证实】实现验证发现内置 IDNA 把 `faß` 折成 `fass`，而 HTTP 客户端发送 `xn--fa-hia`，可漏过拒绝规则 | 与现有 HTTP 传输统一规范化；Unicode/punycode 拒绝与允许均回归 |
| 准确私网例外可经映射地址碰到云元数据 | 【确凿证实】E36 合成 DNS 复现两个 IPv4 禁访地址的映射写法差异；未请求真实云元数据 | 规范化地址后硬拒绝，补充 Azure/AWS IPv6、转换地址及混合 DNS 回归 |
| 长流或网页空闲时撤销不能生效 | 【确凿证实】仅在收到下一块数据检查会等待远端；网页原父循环也未复核部署例外 | 增加扩展空闲轮询、网页父循环撤销，并验证源流关闭/子进程回收 |
| 填入 `*` 后再关闭扩展网络仍会关闭 | 【确凿证实】原草稿规范化无视关闭，误变回全公网，可能判断为无变化而不保存 | 关闭优先；设置用例先失败再通过，真实 HTTP 页面断言最终为 disabled |
| 通配私网来源在前端已被拦下 | 【部分证实】Node 校验通过，但真实 Chromium 将 `*` 编成 `%2A`，此前仍提交；后端已拒绝，未扩大权限 | 同时检查原始输入和 URL；浏览器与解析差异回归均补齐 |
| 网站规则拒绝就是 DNS 问题 | 【证伪为假警报】真实 HTTP 证明命中拒绝域名即可阻断，无需 DNS 故障 | 新增 `market_website_policy`，搜索页指向正确分区；部署/DNS 错误另给排查入口 |
| 跨进程修改会被进程缓存忽略或覆盖 | 【证伪为假警报】运行中的独立进程读取最新策略，两个独立进程竞争同一版本恰有一个成功 | 复用现有 SQLite CAS，409 保留页面草稿 |
| 三项技能市场例外也允许网页访问它们 | 【证伪为假警报】两类例外分开，网站业务授权仍独立 | 保持分别批准，不扩展网页权限 |

以上为网络变更链路的审查范围，不宣称重新完成全仓八维度生产验收。没有把测试中替换 DNS 的本地 TLS 夹具说成公网实证，也没有据此宣布外部供应方或生产身份配置已验收。

## 6. 回归入口与验收矩阵

在开发者真实数据之外运行后端检查：

```sh
rtk proxy .venv/bin/python scripts/run_isolated_checks.py pytest -q --tb=short
rtk pnpm --dir web run test:settings
rtk pnpm --dir web run test:extension-market
rtk pnpm --dir web run build
rtk proxy .venv/bin/python scripts/verify_network_settings_ui.py
rtk proxy .venv/bin/python scripts/verify_public_bot_ui.py --capabilities
```

`verify_network_settings_ui.py` 自行建立一次性源码/数据副本和真实 HTTP 服务，在共享保存、关闭重开、并发写冲突、文件锁定、错误定位、发现页拒绝诊断、390px 明暗表单上使用真实 SQLite；只发本地请求，发现请求在 DNS 前拒绝。脚本退出会关闭自己的浏览器和临时服务，不改真实实例。

| 自动化用例 / 文件 | 必须保持的断言 |
|---|---|
| `test_website_modes_patterns_and_deny_precedence` | 三模式、拒绝优先、IDNA、大小写、尾点、通配边界 |
| [网络设置回归](../tests/test_network_settings.py) | 显式空、文件刷新、未知字段、缺失/错误配置拒绝、锁定与凭据脱敏 |
| `test_http_deployment_permission_cas_and_tenant_settings` | 普通租户管理员 403、部署管理员可保存、旧版本 409、其他 issuer 不继承网站规则 |
| `test_two_process_deployment_writes_have_one_cas_winner` | 两个进程只有一个同版本写入成功 |
| `test_running_process_reads_latest_policy_without_restart` | 已存在的独立进程看到最新 SQLite 规则 |
| `test_idle_stream_revocation_closes_without_another_remote_event` | 撤销不等待远端下一个事件，源流被关闭 |
| `test_private_origin_revocation_kills_idle_worker_without_waiting_for_dns` | 网页私网例外撤销后回收等待中的子进程 |
| [扩展地址及真实本地 TLS 回归](../tests/test_extensions_network.py)、[网页回归](../tests/test_web_access.py) | 全 DNS 校验、映射/元数据/隧道拒绝、Host/SNI/证书、正文限额、取消和进程回收 |
| [设置状态测试](../web/tests/agent-settings.test.ts) | 所有校验在写入前完成；保存顺序、独立 CAS、部分成功、草稿保护、解析差异 |
| [发现页测试](../web/scripts/test-extension-market.mjs) | 网站拒绝与 DNS/私网错误分开，指向页面与文件；查询改变清除旧错误 |

本轮精确计数、真实本地实例配置及未验条件统一记录在 [E37 收尾清单](EXTENSION_CLOSEOUT.md)，历史 E35/E36 批次不与新计数相加。
