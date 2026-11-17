# 网络策略参考：允许名单、拒绝名单与公网访问

查证与抓取日期：**2026-11-14，Asia/Shanghai**。只采用 Chromium/Chrome 企业管理、Dify 官方源码、OWASP 官方指南三组原始资料；下列资料均实际抓取成功。Dify、OWASP 源码链接固定到本次查证的提交。

**状态：资料研究。第 3 节是拟议建议，本任务未实现或验收，本次仅新增本文档。** 其中部分防护可能已存在；本研究不追溯 TC Studio 最初选择白名单的原因，也不以外部产品行为推断当前代码能力。

## 1. 对问题的直接回答

- **只有白名单适合目标可枚举的场景，但不是唯一合理的产品设计。** OWASP 将“只调用已知可信应用”和“调用任意外部地址”分成两种情况；后者的目标未知且动态变化，无法靠预先列举全部目标完成业务。[O1][O2]
- **黑名单、默认允许、`*` 都有合理用途。** Chrome 企业策略明确支持“允许全部、阻止部分”及“阻止全部、允许例外”。对 TC Studio，动态公网资料读取、用户自行接入不同公网服务可作为需求候选；这些是产品建议，不是已实现功能。[C1]
- **业务允许访问与 SSRF 防护要分开。** “允许所有公网 HTTPS”不等于允许内网、回环、链路本地或云元数据地址；Dify 的代理模板和 OWASP 的第二类场景均提供了这种边界的参考。[D1][D2][D4][O1]

## 2. 官方能力与适用边界

### 2.1 Chromium：同时支持 URLBlocklist / URLAllowlist

Google 官方说明：不配置 URLBlocklist 时默认可访问所有网站；可只阻止部分 URL，也可将 `*` 放入 URLBlocklist，再通过 URLAllowlist 指定例外。[C1]

Chromium 官方匹配文档给出的主要语义如下；**同一模式产生允许还是阻止，取决于放在哪张列表**。[C2]

| 模式 | 匹配范围 |
| --- | --- |
| `*` | 所有主机；放入阻止列表可实现全阻止，再配置允许例外 |
| `https://*` | 任意主机的 HTTPS URL；没有“仅公网”含义 |
| `example.com` | 该域名及其子域名 |
| `.example.com` | 仅准确主机 `example.com`，不包括子域名 |
| `example.com/stuff` | 域名及子域名下，路径以 `/stuff` 开头的 URL |
| `*:8080` | 任意主机、端口 8080 |

匹配按具体程度选择：先主机匹配长度，排除协议/端口不符的规则，再比较路径长度、查询条件数量；`*` 主机最后搜索。到相同匹配具体程度时，允许规则优先；最终没有规则匹配则默认允许。**不能将其概括为“拒绝永远优先”。** 协议、主机不区分大小写；路径、查询区分大小写。[C2]

适用边界：这是浏览器的基础 URL 访问管理。Google 明确建议更强的过滤使用内容过滤代理或扩展；不能把它直接当作服务端 SSRF 防护方案，也不能将其通配语法视为 TC Studio 已支持的输入格式。[C1]

### 2.2 Dify：代理层区分公网、私网与显式例外

核实版本：抓取时官方仓库 `main` 提交 **`05f3723c6f4b11441192eff9d0627edf8b425348`**，不是对所有已发布版本的承诺。Compose 挂载了下列普通代理和 Agent 专用代理模板。[D5]

- **普通代理**：公共配置用 `dst` 定义私网、回环、链路本地等目标范围，包含 `169.254.0.0/16`；主模板在端口限制、显式例外之后执行 `deny to_private_networks`，再按来源等条件允许请求。`client_localnet` 是调用方地址的 `src` ACL，不能误读为目的地址白名单。[D1][D2]
- **显式私网例外**：入口脚本读取 `SSRF_PROXY_ALLOW_PRIVATE_IPS` / `SSRF_PROXY_ALLOW_PRIVATE_DOMAINS`，生成放行规则并在私网拒绝之前引入。因此该产品也不是所有拒绝规则无条件优先。[D1][D3]
- **Agent 专用代理**：模板包含 `agent_backend` 的 `/agent-stub/` 和 `api` 的 `/files/` 路径例外；经过端口限制、私网例外及私网拒绝后，以 `http_access allow all` 允许其余请求。这是“广泛公网访问 + 受限私网”的源码例子。[D4]

适用边界：以上证实的是**部署模板能力**，不证明界面提供可编辑黑名单，也不证明每种流量都必经代理。模板的 Safe_ports 包含 HTTP 等端口，CONNECT 限制为 443，不能称为“仅允许公网 HTTPS”的现成模式。本次未部署 Dify、未做防绕过验证。[D2][D4][D5]

### 2.3 OWASP：按业务是否能枚举目的地选择防护

OWASP 是安全实践指南，不是某个产品的功能说明。[O1][O2]

| 官方场景 | 原文主张及边界 |
| --- | --- |
| Case 1：只访问已知可信应用 | 可以使用允许名单；应用层验证与网络层限制同时加固 |
| Case 2：访问任意外部 IP/域名 | 目的地未知且动态变化，允许名单不可行；使用阻止策略，但“外部”明确指经公网访问、位于内部网络之外的目标 |

Case 2 要求检查域名全部 A/AAAA 地址并只连接已验证的地址；指南明确指出，单独检查 DNS 答案不能阻止 DNS 重绑定，并建议禁用自动跟随重定向。其云环境章节解释了元数据凭据窃取风险，另有“拒绝名单是最后手段、容易被绕过”的提醒。因此，**允许任意公网业务目的地，不代表一份域名黑名单就足以防 SSRF**。[O1][O2]

## 3. 给 TC Studio 的简要建议（本任务未实现）

1. **分开两个层次。** 业务层决定哪些目标被允许/拒绝；底层 SSRF 防线控制协议、端口、实际连接 IP、内网及元数据风险。一次请求必须同时通过两层。业务允许名单和 `*` 均不能跳过底层校验。
2. **提供两个清楚的业务模式。** “仅允许指定目标”适合固定集成；“允许所有公网 HTTPS（默认 443）”适合动态公网目标，并可叠加业务拒绝名单。若未来支持输入 `*`，只将其作为后一个模式的快捷输入并明示含义，不能赋予不受限网络权限。
3. **拟定业务规则为拒绝优先。** 同时命中业务允许、拒绝规则时拒绝；其余请求按所选模式决定。**这是 TC Studio 的拟定规则，不是 Chromium 的规则，也不是所有产品的通例。** 后续实现需把主机、子域名、协议、端口的匹配范围写清楚，不能默认套用 Chrome 全套语法。
4. **公网模式保持连接边界。** 校验 IPv4/IPv6 的实际解析结果，连接只使用已验证地址，并保持 TLS 主机名及证书校验；重试、地址回退也要执行相同策略。默认不自动跟随重定向；若业务需要支持，则每一跳重新检查。私网、回环、链路本地、保留目标及云元数据不因业务 `*` 放开。[O1][O2]
5. **合法内网需求单独授权。** 内网 MCP/私有服务若需支持，应由管理员独立批准具体 origin（协议、主机、端口）及必要目标范围；普通业务允许/拒绝设置不能隐式获得该权限，云元数据不随之开放。Dify 的显式私网例外可作为分层参考，不照搬其全部 ACL。[D3][D4]

## 4. 原始资料链接

以下各项抓取日期均为 **2026-11-14（Asia/Shanghai）**。源码的行号链接用于定位证据；在线指南后续可能更新。

- **[C1]**：Google Chrome 企业帮助，Allow or block access to websites；“When to block and allow URLs”“Step 1: Review policies”。
- **[C2]**：Chromium，URL Blocklist filter format；通配、主机/路径/查询匹配及冲突优先级。
- **[D1]、[D2]、[D3]、[D4]、[D5]**：Dify 官方仓库，固定提交 `05f3723c6f4b11441192eff9d0627edf8b425348`；分别对应普通模板、公共 ACL、私网例外生成、Agent 模板与 Compose 挂载。
- **[O1]**：OWASP 在线 SSRF Prevention Cheat Sheet，Cases、Case 2、IMDSv2、Deny-list 章节。
- **[O2]**：同指南源码，固定到该文件最近提交 `89bb89baf52774a8e6f2b87fb1cf9b2a6825f58c`；Case 2、DNS 连接校验及云元数据说明；Case 1 见同文件第 35 行起。

[C1]: https://support.google.com/chrome/a/answer/7532419?hl=en
[C2]: https://www.chromium.org/administrators/url-blocklist-filter-format/
[D1]: https://github.com/langgenius/dify/blob/05f3723c6f4b11441192eff9d0627edf8b425348/docker/ssrf_proxy/squid.conf.template#L1-L17
[D2]: https://github.com/langgenius/dify/blob/05f3723c6f4b11441192eff9d0627edf8b425348/docker/ssrf_proxy/squid-common.conf.template#L3-L40
[D3]: https://github.com/langgenius/dify/blob/05f3723c6f4b11441192eff9d0627edf8b425348/docker/ssrf_proxy/docker-entrypoint.sh#L29-L56
[D4]: https://github.com/langgenius/dify/blob/05f3723c6f4b11441192eff9d0627edf8b425348/docker/ssrf_proxy/squid-agent.conf.template#L1-L22
[D5]: https://github.com/langgenius/dify/blob/05f3723c6f4b11441192eff9d0627edf8b425348/docker/docker-compose.yaml#L777-L824
[O1]: https://cheatsheetseries.owasp.org/cheatsheets/Server_Side_Request_Forgery_Prevention_Cheat_Sheet.html#cases
[O2]: https://github.com/OWASP/CheatSheetSeries/blob/89bb89baf52774a8e6f2b87fb1cf9b2a6825f58c/cheatsheets/Server_Side_Request_Forgery_Prevention_Cheat_Sheet.md#L266-L341
