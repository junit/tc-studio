# WeKnora 源码附录：界面、Agent 绑定与生命周期

日期：2026-11-12；补充复核：2026-11-13。状态：**Research / Proposed**。本附录仅补充产品与源码边界，协议、鉴权、SDK 选型及总体结论以主调研为准。

2026-11-13 实施说明：此附录仍仅记录对 WeKnora 的静态研究，未运行或整体接入上游产品；TC Studio 按自身身份/SQLite/执行边界实现的结果见 [实施记录](EXTENSION_IMPLEMENTATION.md)。下文“未实施”指研究时的建议，不能替代该实施记录。

官方上游为 [Tencent/WeKnora](https://github.com/Tencent/WeKnora)：GitHub 仓库元数据的 `homepage` 指向 `https://weknora.weixin.qq.com`，与用户提供文档的域名一致。本次沿用并通过 GitHub commit API 复核提交 [`cbdcebabf48c5ee2d6868b370326aa8341703f62`](https://github.com/Tencent/WeKnora/commit/cbdcebabf48c5ee2d6868b370326aa8341703f62)；下列源码链接全部固定在该提交。读取的 58 个源码文件已对照该提交完整 tree 的 Git blob SHA 核验，未将 main 后续变化混入。

**版本边界：**“所查最新 release v0.9.0”仅指 2026-11-12 的调研快照；缓存的 [release 元数据][v1]记录发布时间为 `2026-10-29T06:59:12Z`、`target_commitish=main`。该字段不能证明 tag 对应上述固定提交；本次未重新查询当前 latest，也未逐项比对 v0.9.0 tag。下文功能证据只适用于固定 main 提交，不能据此认定全部已随 v0.9.0 发布。

**证据限度：仅静态阅读。** 未启动 WeKnora、渲染其界面、运行上游测试或接入 TC Studio；源码中的测试文件不等于本次测试通过。未安装依赖、操作用户数据或修改运行代码。下列“已实现”仅表示固定提交中存在具体实现，不表示兼容性、安全性或多进程行为已验收。

## 1. 实际产品界面与客户端／服务端区别

| 已核对的实现 | 可借鉴的概念与限制 |
|---|---|
| MCP 管理页呈现服务卡片、启停、编辑与删除；新增后保持抽屉打开并绑定已保存的服务 ID。[管理页:78–119、207–249][u1] | 服务是独立可管理资源；管理页操作与 Agent 选用分开。前端角色判断只是界面行为，本附录不据此证明服务端授权完整。 |
| MCP 配置抽屉分“连接”和“工具与用法”两步，先保存连接，再进入工具页；用法说明与目录同步状态分别管理。工具详情可看说明、参数及原始 schema，并有启用／审批开关。[抽屉:1–41、352–376、1010–1032][u2]、[工具列表:45–91][u3] | 借鉴逐步配置、显式同步和可读工具目录；审批机制的安全结论留给主调研。保存配置、获取目录、实际调用应显示不同状态。 |
| Agent 编辑器对 MCP 和 Skills 都提供 `all / selected / none`；MCP 按服务选择，Skills 随所选执行环境展示。[AgentEditorModal.vue:1243–1277][u4]、[1369–1381][u5] | 不应把“系统已配置”直接解释成“所有 Agent 已获准使用”。 |
| Skills 设置有来源输入、ZIP 上传、目录登记后的目标沙箱选择；提交分为登记与安装，并呈现部分安装失败。[SkillSettings.vue:222–272][u6]、[1106–1178][u7] | **该提交确有 Skills 产品面及后端链路**，不能只把它称为 MCP 管理项目。未验证来源覆盖范围或完整 Agent Skills 格式兼容性。 |
| 对外 MCP Server 另有 endpoint 管理界面。`MCPEndpoint` 持有独立知识库范围、工具白名单与默认 Agent；公开入口由独立路由挂载。[服务端界面:1–33][u8]、[endpoint 类型:11–44][u9]、[路由:31–46][u10] | **调用外部 MCP 的客户端配置**与**向外发布 WeKnora 能力的服务端 endpoint**是两个领域对象。后者不能替代 TC Studio 的外部工具连接管理。旧 `mcp-server/` Python 包本附录未展开。 |

## 2. 存储与归属边界

| 对象 | 固定提交中的归属与存储证据 |
|---|---|
| MCP 服务配置 | `MCPService` 有 `TenantID`、全局主键 ID、租户内名称唯一约束、`UpdatedAt` 和软删除字段；读取允许本租户或 builtin，更新／删除按 ID 与 tenant 约束。[类型:29–49][o1]、[repository:27–94、136–146][o2]。这是工作区配置，不能直接视为 TC 的个人连接模型。 |
| Agent 配置 | 创建时从上下文写入 tenant；普通用户另记 `CreatedBy`。按 ID 与 tenant 查询、软删除。[创建:79–98][o3]、[repository:30–61][o4]。Agent 创建者与其引用的服务／技能所有者不是同一字段。 |
| MCP 工具目录 | 持久化查询键为 `tenant_id + service_id + principal`，upsert 使用同一复合键，并限制较旧刷新结果覆盖较新结果。[mcp_metadata.go:12–28、55–73][o5]。目录快照与进程内连接分离，不能仅按工具显示名称缓存。 |
| Skills 定义、安装与文件 | catalog 属于 tenant，记录说明、包引用和 SHA；安装行另带 `SandboxConfigID + CatalogID`。新安装由 catalog 持有归档，归档通过租户文件服务保存，数据库元数据不是完整执行文件。[类型:50–76、231–246][o6]、[归档保存:410–443][o7]。安装查询实际约束 `tenant + config + skill ID`；个人环境值另按 tenant、principal、config、skill 查询。[repository:112–118、329–339][o8]。 |

## 3. 连接管理、工具绑定与删除：窄调用链

1. **Agent 绑定有运行范围。** `registerMCPTools` 将 `all` 冻结为本轮实际读到的已启用服务 ID，然后注册目录与调用代理；不会因随后新增服务而自动扩大该运行的集合。[agent_service.go:426–499][m1]。目录属于一个 engine 和身份上下文；调用前核对上下文，并重新读取服务是否仍可用、是否启用、`UpdatedAt` 是否变化。[mcp_catalog.go:129–145、237–314][m2]。
2. **工具定义也重新匹配。** `tool_ref` 绑定原始服务 ID、原始工具名和输入 schema；直接工具调用重取目录，定义变化或删除时要求重新发现。代理调用同样在限定目录内重新解析。[引用:391–397][m3]、[直接调用:43–71][m4]、[代理调用:894–931][m5]。目录读取并非只有显式刷新才访问上游：未配置 `metadata`／`Get` 时直接调用上游加载器（663–665）；配置读取器且 `live=false` 时，非 stale 快照命中便直接返回，读取出错或快照标记为 stale 则报错，不自动回退（667–677）。缺少快照或 `live=true` 时会进入上游加载分支；OAuth 服务仍要求 `ToolExec` 上下文，否则先报错（679–684）。加载成功后，若配置了 `Put` 则尝试持久化，写入失败仅记日志（688–695）。因此不能据此承诺每次调用都实时发现远端删改。[mcp_tool.go:654–695][m6]。
3. **连接缓存属于进程。** `MCPManager` 使用内存 `clients / connecting` 与 mutex；普通配置按 service ID 缓存，OAuth 配置另含 principal。连接可按 `UpdatedAt` 重建；建连属于 manager 生命周期，等待者取消与连接生命周期分开，网络连接操作不持有全局锁。[manager.go:15–39、54–87、95–201][m7]。这证明存在进程内复用，不能证明共享 SQLite 后多个 worker 共用连接或能立即互相取消请求。
4. **更新、删除与退出各有处理。** 服务更新落库后，在禁用或关键配置变化时关闭本进程该服务连接；删除先关闭，再按 tenant 软删除配置。[服务更新／删除:275–371][m8]、[repository:142–146][o2]。`CloseClient` 同时取消待建连接并移除该服务各身份缓存，断连在锁外执行。[manager.go:239–271][m9]。退出注册了 `Shutdown`，随后取消 manager 并并发关闭连接，等待上限 5 秒。[退出挂钩:1925–1931][m10]、[manager.go:433–479][m11]；不能将“等待结束”写成远端清理全部成功。
5. **清理名称不能代替实际语义。** `cleanupIdleConnections` 每 5 分钟检查的是 `IsConnected()`，所查路径并不按闲置时长淘汰健康连接，也未形成容量有界的连接池证据。[manager.go:481–515][m12]。删除 Agent 的所查函数仅删除该租户 Agent 记录，未调用 MCP 关闭或技能卸载；符合资源独立归属，但不证明完整租户销毁／文件擦除。[custom_agent.go:429–471][m13]。租户删除、进程崩溃及其他 worker 的在途调用，本附录未完整追踪。

## 4. Skills 已实现的链路与采用建议

上传路径实际调用 `ParseSkillBundle`，来源路径获取规范化归档，再登记到租户 catalog；不是仅靠目录或关键词判断存在 Skills。[登记入口:213–231][s1]。运行时根据真实执行环境筛选可用技能：镜像可用性、启用状态与 `ServedView` 决定可提供的版本；Lite 路径另检查主机文件是否已安装。[tenant_skill_effective.go:82–151][s2]。Agent 创建 manager 后发现元数据，并将技能资源接到 `read_file`；资源读取沿安装行所属 tenant 取包，避免以可变 catalog 的新包冒充已安装旧包。[agent_service.go:881–1025][s3]。这些是实现证据，未运行脚本，也未验证沙箱隔离效果。

技能卸载是异步流程：先写 `removing`，后台执行不继承 HTTP 取消；源码明确该后台任务不能跨进程重启持久执行。[tenant_skill_remove.go:23–55][s4]。完成后删除安装行、仅释放无人引用的包，并在镜像改变时标记相关沙箱过期；catalog 仍被安装引用时拒绝删除，包删除为 best effort。[卸载完成:400–440、529–556][s5]、[目录删除:289–319][s6]。不能把接口接受卸载当成文件已全部清除。

**供主选型采用的 Proposed 边界：**

- **采用产品概念：** 服务管理、Agent 显式选用、目录同步／失效、技能目录登记与安装分开、可服务版本与安装状态分开。界面组件和后端模块需按 TC Studio 的 Python/smolagents、React/Vite 重建，不整体迁入 Go/Vue 与上游身份体系。
- **改造归属模型：** 公共 BOT 保存可共享的配置模板与资源引用；个人授权、目录和运行缓存继续绑定实际调用身份。TC 的持久化键应覆盖其自身 `issuer + tenant_id + subject` 等身份维度，不能把 WeKnora 数字 tenant 或 Agent 创建者直接当作全部权限范围。此项是设计建议，未实施。
- **适配单主机多进程 SQLite：** 数据库保存配置版本、状态及目录；每个 worker 自管连接，使用可观察的版本／失效机制，并在调用前重新校验引用。上游进程内锁与关闭方法可参考，不能当作 TC 已有跨 worker 协调。采用前仍需验证双进程配置变更／删除传播、在途取消、重启恢复、共享包清理及多身份隔离；本附录未完成这些验收。

[v1]: https://api.github.com/repos/Tencent/WeKnora/releases/427549803
[u1]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/frontend/src/views/settings/McpSettings.vue#L78-L249
[u2]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/frontend/src/views/settings/components/McpServiceDialog.vue#L1-L1032
[u3]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/frontend/src/views/settings/components/McpToolsList.vue#L45-L91
[u4]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/frontend/src/views/agent/AgentEditorModal.vue#L1243-L1277
[u5]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/frontend/src/views/agent/AgentEditorModal.vue#L1369-L1381
[u6]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/frontend/src/views/settings/SkillSettings.vue#L222-L272
[u7]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/frontend/src/views/settings/SkillSettings.vue#L1106-L1178
[u8]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/frontend/src/views/integrations/McpServerIntegrationSettings.vue#L1-L33
[u9]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/internal/types/mcp_endpoint.go#L11-L44
[u10]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/internal/router/routes_mcp_endpoint.go#L31-L46
[o1]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/internal/types/mcp.go#L29-L49
[o2]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/internal/application/repository/mcp_service.go#L27-L146
[o3]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/internal/application/service/custom_agent.go#L79-L98
[o4]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/internal/application/repository/custom_agent.go#L30-L61
[o5]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/internal/application/repository/mcp_metadata.go#L12-L73
[o6]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/internal/types/tenant_skill.go#L50-L246
[o7]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/internal/application/service/tenant_skill_catalog.go#L410-L443
[o8]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/internal/application/repository/tenant_skill.go#L112-L339
[m1]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/internal/application/service/agent_service.go#L426-L499
[m2]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/internal/agent/tools/mcp_catalog.go#L129-L314
[m3]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/internal/agent/tools/mcp_catalog.go#L391-L397
[m4]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/internal/agent/tools/mcp_exposure.go#L43-L71
[m5]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/internal/agent/tools/mcp_catalog.go#L894-L931
[m6]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/internal/agent/tools/mcp_tool.go#L654-L695
[m7]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/internal/mcp/manager.go#L15-L201
[m8]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/internal/application/service/mcp_service.go#L275-L371
[m9]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/internal/mcp/manager.go#L239-L271
[m10]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/internal/container/container.go#L1925-L1931
[m11]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/internal/mcp/manager.go#L433-L479
[m12]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/internal/mcp/manager.go#L481-L515
[m13]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/internal/application/service/custom_agent.go#L429-L471
[s1]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/internal/application/service/tenant_skill_catalog.go#L213-L231
[s2]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/internal/application/service/tenant_skill_effective.go#L82-L151
[s3]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/internal/application/service/agent_service.go#L881-L1025
[s4]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/internal/application/service/tenant_skill_remove.go#L23-L55
[s5]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/internal/application/service/tenant_skill_remove.go#L400-L556
[s6]: https://github.com/Tencent/WeKnora/blob/cbdcebabf48c5ee2d6868b370326aa8341703f62/internal/application/service/tenant_skill_catalog.go#L289-L319
