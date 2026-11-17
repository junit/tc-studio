# E34：扩展分类、容量、操作记录与网络配置复审

当前发现页行布局、单步安装／添加和 stdio 包环境衔接见 [E38 操作契约](EXTENSION_DISCOVERY_INSTALL.md)，其余导航结构沿用本文。
> 历史记录：当前界面以 [E35 产品减法与统一规范](EXTENSION_PRODUCT_REFINEMENT.md) 为准。E34 的常驻来源/导入任务/操作记录入口已收起或移除；后台隔离、审计及网络防御结论仍保留。

日期：2026-11-13。承接用户对“容量藏在导入记录里”“缺少全功能操作记录”“技能/MCP 入口混杂”以及市场网络拒绝的反馈。单机共享 SQLite 范围，不新增 Redis；保留此前所有安装、审批、身份和沙箱边界。

## 一、审查全景评估与证伪结论表

| 风险维度 | 审查假设 / 潜在风险点 | 检验方法与实测结论 | 严重级别 | 处置与状态 |
|---|---|---|---|---|
| 执行与凭据边界 | 操作记录会公开用户参数、凭据和远端正文 | 【证伪为假警报】新聚合查询只投影安全元数据；MCP 任务 payload/结果/异常、scope 和租约不返回，覆盖回归 | — | 沿用加密及最小返回；新接口不授予执行权 |
| 鉴权与门禁 | 管理员/共享资产能看到别人的操作记录 | 【证伪为假警报】审计、任务和资源名称按完整 issuer/tenant/subject 围栏；角色升到 admin 仍看不到其他人的历史 | — | `/history` 仅个人记录，no-store；旧数据补齐同样检查身份 |
| 并发与状态机 | 切换技能/MCP、筛选历史时迟到回调污染当前页面 | 【确凿证实】原并列结构不满足用户流程；新增分类键控重建发现页、AbortController/代次/身份围栏；新历史页取消时立即清定时器 | P3 / P2 | 两个顶层 TAB；跨页草稿确认、局部重试、取消回归 |
| 外部输入与解析 | 搜索拒绝是关键词没有生效 | 【证伪为假警报】实际参数正确；本机 DNS 返回保留地址，默认安全策略拒绝；隔离准确批准后两目录各返回 20 条 | — | 不改变 SSRF 默认保护；补配置指引和专用错误码 |
| 渲染与客户端 | 记录/市场名称可以注入 HTML | 【证伪为假警报】React 文本渲染；攻击标签作为名称文本呈现，不产生 img/script 或 dangerouslySetInnerHTML | — | 沿用包内被动 Markdown、附件安全头 |
| 数据与持久化 | “导入记录”就是完整操作日志；资源清理不影响追溯 | 【确凿证实】旧页面只查 import job；BOT 关联未记审计，资产物理清理会失去历史名称/类型 | P3 | 新接口合并审计和各类任务；补关联/连接测试事件；新审计名称/类型快照，旧库事务迁移 |
| 供应链与环境 | 在 Compose `.env` 设置来源授权就能传进后端 | 【确凿证实】原 Compose 无对应 environment 映射，不能自动传入 | P2（功能不可用） | 显式传入两个网络参数，文档说明重新创建容器；未增加依赖 |
| 防御有效性 | 放开搜索必须关闭内网防护 | 【证伪为假警报】只批准准确 origin 已可用，其他来源、元数据地址和 TLS 边界继续受控 | — | 未修改实际部署授权；运维按真实网络选择修 DNS 或批准准确来源 |

## 二、P0 / P1 核心确诊

本轮新增链路未确认 P0/P1。此结论限于本轮变更、隔离回归和本机只读目录探测；不扩张为整个项目或生产 OIDC/容器的安全承诺。

## 三、P2 / P3 具体修复

信息结构：

```text
我的扩展
├─ 技能 TAB
│  ├─ 我的技能
│  ├─ 发现技能（skills.sh）
│  ├─ 技能来源
│  └─ 导入任务（恢复 / 取消 / 查看导入结果）
├─ MCP TAB
│  ├─ 我的连接
│  ├─ 发现 MCP（官方 Registry）
│  └─ 启动模板（管理员）
└─ 顶栏通用管理：容量与配额 / 操作记录
```

实现：[管理页分类](../web/src/components/panels/agent/ExtensionManagerDialog.tsx#L420)、[个人操作记录](../web/src/components/panels/agent/ExtensionHistoryPanel.tsx#L18)、[发现页](../web/src/components/panels/agent/ExtensionMarketPanel.tsx#L11)。保留公共 Button、确认框、上传样式和明暗主题，不再有两层竖排分类菜单；小屏仍用资产选择框。

存储：[list_history](../core/extensions/store.py#L789) 和 [API](../apis/extensions.py#L209) 每次从两张表各读取最多 `limit+1` 条，在内存合并最多 102 行，以创建时间/类型前缀/ID 做 keyset 分页，无全量 JSON 读改写。审计索引按完整身份、创建时间、ID；任务沿用 owner 索引。任务状态按创建顺序分页，状态改变不导致分页游标漂移。

新审计同时保存资源名称和类型，仅记录必要元数据。[老表迁移](../core/extensions/store.py#L182)在 SQLite 写锁内重新检查列，兼容多进程同时启动；只补齐当前身份可访问的旧资源，不编造已丢失的数据。[个人关联](../core/extensions/store.py#L387)与[公共模板关联](../core/extensions/store.py#L423)对新旧 ID 集合的对称差记录事件，重复保存同一关联不会产生重复关联日志。新增 MCP 连接测试完成审计；调用/资源/提示、脚本验证、输入、监听及导入直接展示既有任务事实。

范围：不是全站 HTTP 请求日志，不记录每次列表读取、搜索关键词或文件预览；尚未登记任务就被拒绝的请求也不会冒充已完成操作。现有调用审计和调用任务可能分别形成“结果登记”和“调用状态”两条事实。远端副作用不由本地成功状态保证。OAuth 远端撤销目前记录请求，本页不把请求视为服务商撤销成功；原连接授权区仍显示精确撤销状态。

网络：后台错误带安全的 `code/message/origin`，页面展开具体操作。设置位置、正确来源、Fake-IP 解释、Compose 重新创建和专用代理见 [运行说明](EXTENSION_OPERATIONS.md#发现页网络配置与故障处理e34)。本轮只修复配置通路和可操作性，没有写入用户的真实网络授权或重启服务。

## 四、证伪为假警报的分析

- 搜索被阻止不等于关键词无效：本机 DNS 确实把公开目录解析成保留地址，默认拒绝符合预期；隔离进程准确批准后公开目录可查。
- 跨用户历史不可通过 admin 或相同 subject 绕过：issuer、tenant、subject 均参与事件查询；资源关联附带相同身份约束。跨域补齐旧历史也不泄露资源名称。
- 保存/已记录不等于执行成功：审计用“已记录”，任务保留 failed/cancelled/interrupted；导入任务仍区分“导入成功”与技能当前已删除，安装和关联保持独立动作。
- 读历史不触发执行或改写任务结果；切换分类或浏览版本不安装技能，不自动调用 MCP 或运行市场命令。
- 只批准准确 origin 即可通过可信代理映射；未加入通配符、私网 CIDR 或跳过 TLS/元数据地址限制。

## 五、针对性回归测试矩阵与证据

| 用例 | 断言目标 |
|---|---|
| `test_history_aggregates_skill_and_mcp_facts_without_private_payloads` | 配置、安装、凭据、关联、调用/交互都有记录；原参数、提示、密钥和异常不返回 |
| `test_history_requires_full_actor_identity_even_for_administrators` | subject / issuer / tenant 各变化均隔离，admin 不扩大读取范围 |
| `test_history_keyset_pages_ties_without_duplicates_and_rejects_malformed_cursor` | 相同时间审计和任务完整分页、不重复；错误 cursor/limit/family 为 422 |
| `test_history_expired_and_deleted_facts_are_not_reported_as_success` | 失效 owner 显示中断，删除保留事实且取消活动任务 |
| `test_history_records_shared_template_bind_changes_once_without_read_side_effects` | 关联幂等、公共模板操作覆盖、读取无重复事件 |
| `test_history_keeps_safe_asset_name_and_type_after_physical_asset_collection` | 物理回收后名称、类型和筛选仍有效 |
| `test_history_migrates_old_audit_schema_and_backfill_respects_full_identity` | 老库列迁移、重复初始化、身份严格补齐 |
| `test_market_network_error_api_is_structured_and_does_not_echo_query_or_network_details` | 502/no-store/安全 origin；不公开查询和原异常 |
| 前端 `test:extension-workspace` | 仅两个顶层 TAB、次级功能归属、独立容量、跨页草稿保护、日志筛选/分页/重试/中断/迟到回调/身份与定时器清理 |
| 前端 `test:extension-market` | 无目录下拉、按所属 TAB 搜索、网络配置指引、切换取消、IME/清空等原回归 |

本轮最终测试和真实隔离页面证据见 [交付收尾](EXTENSION_CLOSEOUT.md)。不把模拟目录或本机公开只读请求写成真实私有供应方、生产容器或 Linux/OIDC 验收。
