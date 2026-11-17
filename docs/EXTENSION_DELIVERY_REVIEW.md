# Skills / MCP 交付复审与修复（E32）

日期：2026-11-13。对象为当前工作区已实现的 Skills / MCP 及受影响的 Agent 操作，基线 HEAD 为 `a9e8580`；大量未提交的扩展实现也在审查范围内。未清理、覆盖或提交此前工作。

部署范围仍为**同机多个进程、共享 SQLite 与不可变包目录**。公共 BOT 共享配置，安装、授权、输入和关联按 issuer / tenant / subject 隔离。同一 Agent 会话仍需固定到所属 API 实例。企业登录自动接续、工作负载身份、多主机 / 多 Pod、生产 OIDC 和 Linux 隔离最终验收沿用原顺序，不增加为本次功能需求。

这次复审由真实页面反馈触发。此前的组件测试主要模拟成功响应，不能证明布局、鼠标反馈、中文输入或当前网络可用。下列发现以失败复现、实际调用链及修复后的验证为依据，不把已有测试数量当作无缺陷证明。

## 一、审查全景评估与证伪结论表

| 风险维度 | 审查假设 / 潜在风险点 | 检验方法与实测结论 | 严重级别 | 处置建议与状态 |
|---|---|---|---|---|
| 1. 沙箱与凭据 | 技能导入运行代码；Agent 获取宿主 MCP 客户端或个人凭据；超时仅放弃线程 | 【证伪为假警报】追踪 `import_skill → inspect_zip → _import_inspected`，导入仅检查和登记；`ExtensionRun → RunSkillTool` 复用隔离进程/RPC。宿主对象访问、真实 spawned Python 技能、容器命令约束/回收回归覆盖该边界。真实容器四项仍是单独的环境验收，不能据此宣称容器隔离已验收 | 未新确诊 P0 | 保留 `_TOOL_DEPS`、AST / RPC、执行确认、资源限制和进程回收；实际容器限制见后文 |
| 2. 鉴权与门禁 | 公共 BOT 导致串读；共享模板携带用户令牌；工具注解自动授予写权限 | 【证伪为假警报】API 身份进入 `scope_values`；资产、凭据、安装、输入、目录及关联均有完整身份条件。共享 MCP 必须创建个人连接，AAD 绑定身份/资产/字段。schema 摘要、本地权限、逐次确认、撤权围栏均有专项回归 | 未新确诊 P1 | 沿用现有防护；个人配置保存与 operator 执行分开。页面未逐个写 Authorization 头，由入口安装的同源 API 拦截器统一附加 |
| 3. 并发与状态机 | 重复点击产生两次保存；StrictMode 重放被旧请求锁住；清除/同步丢失草稿 | 【确凿证实】旧组件同一事件循环调用两次 `onClick` 产生 2 次 PUT；Effect 重放只有 1 次已取消的初始化请求；清除按钮在草稿变化后仍可调用并 reload。对应失败用例已转绿 | P2 | ref 操作票据、组件生命周期代次、旧响应围栏；草稿变化时禁用会重载或覆盖本地编辑的已保存状态操作。已修复 |
| 4. 输入、解析与 DoS | ZIP 限制发生在缓存之后；JSON 在业务检查前无请求上限；错误字段类型崩溃 | 【确凿证实】旧 ZIP 路由先由 FastAPI multipart 缓存完整请求，再执行 16 MiB 检查；旧大 JSON 进入 422 业务校验。`scopes` 字符串造成 `.join is not a function`，未完成 JSON 切换 stdio 抛 SyntaxError。ZIP 成员/路径/压缩比已有防御，不能混同请求上限 | P2 | JSON 解码前 2 MiB；ZIP multipart 解析前 17 MiB；包本身 16 MiB、目录上传原有 34 MiB 请求上限继续有效。类型检查和错误恢复已修复 |
| 5. 渲染与客户端 | 市场描述插入 HTML；按钮无手形、分类挤成多行、窄屏编辑区不可用 | 【部分证实】浏览器确认所有旧扩展按钮 `cursor=default`；旧侧栏多行小标签且缺少键盘分类模型。恶意市场标题作为纯文字，真实浏览器 `dialog img/script` 为 0；资源导出已有 attachment / nosniff | P3；未证实存储型 XSS | 分类导航、独立资产列表/窄屏选择框、编辑区独立滚动；按钮及内联动作统一 hover/focus/disabled。390px 无内容横向溢出，方向键同步焦点。已修复 |
| 6. 持久化与幂等 | SQLite 跨进程丢更新；重复导入/未知写请求被自动重放；导出失败没有反馈 | 【部分证实】跨 worker 的 CAS、租约、输入单次消费、取消/崩溃恢复有回归，未发现改回全量 JSON 读写。导出 `void downloadWithAuth(...)` 的拒绝 Promise 确认未捕获 | P3（导出反馈）；其他假设证伪 | 导出接入统一操作/错误恢复；市场/来源/写调用继续不隐式重试。保存配置+凭据分步的已保存事实仍明确反馈，不把网络失败解释为未发生。已修复 |
| 7. 依赖与环境 | 新功能需要额外未锁定依赖；本机通过等于真实生产交付 | 【证伪为假警报】本次补丁使用已有 FastAPI/Starlette/React，无新增依赖或锁变化；正式 TypeScript/Vite 构建验证。既有新环境冻结安装证据保留为历史，未冒称本次重装 | P3 / 验收边界 | 同机 SQLite 方案不强制 Redis。实际供应方、最终容器、Linux/OIDC 验收分别记录 |
| 8. 防御有效性与搜索证伪 | 搜索参数未生效；DNS 保护误判；中文 Enter 在上屏前提交 | 【部分证实】两家真实公开目录对 `pdf`、`github`、不存在的词返回不同结果，否定“上游忽略查询”假设；本机保留网段 DNS 被默认策略拒绝，旧泛化错误无法区分原因；DNS 失败还会落入文件存储错误。中文 IME Enter 旧逻辑确实提前提交 | P2（网络失败定位）；P3（输入/说明） | 区分安全策略与 DNS 错误且不回传 IP/远端正文；保留准确来源批准；显示本次关键词和结果数，说明 MCP 按服务名称搜索；IME 不提交半成品，清空取消旧请求。已修复 |

## 二、核心确诊问题深度剖析（仅针对 P0 / P1）

**本次证据链中没有新确诊的 P0 / P1。** 不把上表有边界条件的项目提升为已证实的远程执行、越权或存储型 XSS。

核对入口包括手工 API、Agent 扩展工具、技能包/来源导入、个人安装/绑定、OAuth/机器凭据、补充输入、Roots/Sampling、变化监听、合成验证和跨 worker 任务恢复。安全结论限于追踪与测试覆盖的链路；真实容器、实际私有供应方认证及生产登录仍需相应环境验收。

因此本章没有可提供真实最小攻击证据的新增 P0 / P1 原子补丁；本次实际代码补丁和确定性失败证据全部对应下一章的 P2 / P3。

## 三、P2 / P3 重点弹性与工程边界修复

### 1. 在解码和临时盘缓存之前限制请求

入口：[JSON 请求限制](../apis/extensions.py#L45)、[ZIP 上传](../apis/extensions.py#L498)。原 ZIP 调用链为 `File(...) → request.form() → MultiPartParser → SpooledTemporaryFile → route → file.read(MAX_ARCHIVE + 1)`。后置检查无法限制前面的缓存。

已将 ZIP 改为先检查真实流量，再解析最多一个 file；成功或业务异常均关闭表单句柄。普通 JSON 在 FastAPI 反序列化前受限：

```python
async for chunk in self.stream():
    if len(body) + len(chunk) > 2 * 1024 * 1024:
        raise HTTPException(413, detail="扩展 JSON 请求超过 2 MiB 上限",
                            headers={"Cache-Control": "no-store"})
    body.extend(chunk)
```

ZIP 使用相同的实际字节计数，线上请求最多 17 MiB，包最多 16 MiB；原多文件上传总请求上限保持 34 MiB。保护不依赖 Content-Length。ZIP 的 MIME/OpenAPI 上传契约保留，表单拒绝多个文件或额外字段。

确定性证明采用缩小的测试上限：旧实现返回 422 且已进入表单解析；新实现返回 413，`MultiPartParser.parse` 调用数为 0。JSON 超限及无长度的分块请求也均为 413、零资产写入。

### 2. 错误 JSON 不得破坏表单状态

入口：[草稿解析与类型检查](../web/src/components/panels/agent/ExtensionManagerDialog.tsx#L43)、[连接 JSON 导入](../web/src/components/panels/agent/ExtensionManagerDialog.tsx#L84)、[高级配置编辑](../web/src/components/panels/agent/ExtensionManagerDialog.tsx#L450)。

最小触发：在 OAuth 连接高级 JSON 输入 `{"scopes":"bad"}`，旧逻辑直接展开进 `config`，渲染时执行字符串 `.join()` 使页面崩溃；`roots={}` 等也有同类风险。输入 `{` 后切换 stdio 模板，旧 onChange 在事件处理器中直接 `JSON.parse` 并抛出异常。

修复保留原始草稿，只把通过形状检查的专用字段同步到表单。有效高级配置仍可更新并发等字段；专用字段修改后移除对应重复键，保存时统一生成配置。错误类型、null/数组、不完整 JSON 和错误导入均可修正，失败前不替换当前表单、不发保存请求。stdio 更新捕获错误并保留原文。

### 3. 一次操作只持有一个有效票据

入口：[操作票据](../web/src/components/panels/agent/ExtensionManagerDialog.tsx#L122)、[perform](../web/src/components/panels/agent/ExtensionManagerDialog.tsx#L219)。仅检查 React `busy` state 无法拦截同一事件循环中的两次回调；新实现同步占用 ref，并只允许同一票据释放锁：

```tsx
if (performing.current) return
const action = {}
performing.current = action
try { await operation() }
finally {
  if (performing.current === action) {
    performing.current = null
    if (current()) setBusy('')
  }
}
```

请求另行捕获组件生命周期代次。Effect 清理时取消请求并废弃旧票据；React StrictMode 重放会启动新读取。旧响应和旧 finally 不能覆盖新初始化。回归分别断言同拍两次点击只有一次 PUT、重放有两次读取且第一次已取消。

### 4. 清除、同步与导出的失败恢复

入口：[凭据清除及已保存操作](../web/src/components/panels/agent/ExtensionManagerDialog.tsx#L452)、[技能导出](../web/src/components/panels/agent/ExtensionManagerDialog.tsx#L480)。

有未保存的配置、凭据或工具策略时，清除凭据及测试/同步等已保存状态操作禁用，防止 reload 丢草稿或目录同步覆盖权限编辑。原先个人 OAuth、来源令牌已有的禁用规则继续保留。切换/关闭仍走未保存更改确认。

导出接入 `perform`，网络/鉴权失败显示错误并释放按钮。旧的 `void downloadWithAuth(...)` 在拒绝 Promise 时没有反馈，新增回归先实证失败，再确认由统一错误路径处理。

### 5. 搜索的真实原因与页面修复

入口：[市场网络错误分类](../core/extensions/marketplace.py#L109)、[DNS/来源防护](../core/extensions/network.py#L30)、[搜索输入](../web/src/components/panels/agent/ExtensionMarketPanel.tsx#L24)。

- 公开目录实测：两家目录分别搜索 `pdf`、`github`、随机不存在词；正常网络边界下结果不同，不存在词为 0。搜索不是对当前页面已有列表做本地过滤。
- 本机默认 DNS 将公开目录解析到保留网段，原安全策略实际阻断。只在隔离进程批准两家目录的准确来源后公开只读查询才成功；用户正式配置没有更改。不会因“修复搜索”而自动授权私网目标。
- 旧错误把策略拒绝和响应异常混成“稍后重试”，底层 DNS 异常还可能由通用 OSError 处理器误报文件存储不可用。新错误明确指向管理员检查 DNS/代理/准确来源授权，不包含解析地址、密钥或远端正文。
- 官方 MCP Registry 按服务名称匹配，说明文字与任意中文语义不属于其搜索契约，页面现明确说明。搜索成功显示关键词与已显示结果数，空结果和失败有不同反馈。
- 中文输入法确认 Enter 不发查询；用户再次 Enter 或点搜索才提交。清空会中止请求、清理预览/错误/结果，迟到响应不能恢复已清空内容。

部署方需根据真实网络配置 `TC_STUDIO_EXTENSION_PRIVATE_ORIGINS` 的准确来源，见 [操作说明](EXTENSION_OPERATIONS.md)。这是部署网络授权，普通用户不能通过查询或市场元数据授予。

### 6. 导航与按钮

入口：[扩展对话框](../web/src/components/panels/agent/ExtensionManagerDialog.tsx#L368)、[Button](../web/src/components/ui/button.tsx#L5)、[内联动作](../web/src/index.css#L77)。

桌面采用分类、资产列表、编辑区三个明确区域；发现扩展/任务不显示无用的资产栏。中等宽度和手机将资产列表收成原生选择框，手机分类横向滚动，编辑区单独滚动。分类具有 tab/tabpanel 关系、roving tabIndex、方向键和 Home/End；取消切换时焦点不越过草稿确认。

统一可点击光标、hover、focus、禁用反馈，移除公共 Button 的缩放动效。Agent 顶部“我的扩展”补齐图标、尺寸与其他操作一致，“清空”补齐无障碍名称和同组字体/配色。内联清除、卸载、版本比较、验证取消等动作使用相同命中区域与反馈。

### 7. 全仓测试中识别的旧测试竞态

`test_batch_task_pause_stop_finalizes` 曾以 `end_time != None` 作为末条事件已经发布的条件。`refresh_from_store` 能先暴露数据库 finished_at，worker 随后才发 complete；因此这个测试偶发把 progress 当成最终结果。此次只修正等待条件，使用单调时钟同时等待结束时间和终态事件，保留末条必须为 complete 的断言，没有放宽运行时成功条件。

## 四、证伪为假警报的分析

| 被怀疑的问题 | 底层防护及验证 | 结论边界 |
|---|---|---|
| 请求没有逐个写 Authorization 头 | `main.tsx` 先安装 `installApiAuthInterceptor`；同源 `/api/` 附加身份头和 no-store，身份变化前后检查并重载工作区 | 组件使用同源 API 的这条路径不是漏鉴权；跨域请求不会带走该登录头 |
| 公共 BOT 会共享个人凭据和安装 | `ExtensionStore._get` 先限定 issuer/tenant，再限制本人或共享资产；SecretVault 只接受个人资产，AAD 绑定完整身份和字段；绑定/安装/输入使用本人键 | 同 BOT 下的个人状态隔离。共享定义内容按产品设计可见，不能混同私人数据 |
| 通过 ../、编码路径或链接读取宿主文件 | `safe_path`、包目录归一化、大小写/NFC 冲突检查、ZIP 模式限制；资源读取必须存在于不可变 manifest 且校验摘要。已有穿越/链接/压缩炸弹回归 | 已证明这些向量被拒绝；新修复的是更早的网络请求体边界 |
| 市场元数据会执行命令、带入秘密或插入 HTML | 适配器只保留限定文本/无认证远程草稿，丢弃包命令、图标、头值；实际浏览器危险标题为纯文字，零 img/script 节点；导入还需后续安装与绑定 | 市场收录不等于可信内容，实际执行仍走本地策略 |
| 远端提示“只读”就绕过确认 | 默认工具拒绝、权限绑定 schema 摘要；本地风险和精确调用审批独立于远端注解；参数/权限变更与撤销有围栏 | 手工、Agent 执行和异步答复链分别有回归，不将目录收录作为授权 |
| roots 的 file URI 会自动读取宿主文件；sampling 会发送整个会话 | roots 只分享经确认的配置 URI；sampling 输入和输出分别确认，模型调用不附带会话、知识库、工具或凭据；测试拦截文件访问、撤销/超时和跨身份答复 | 该协议桥接路径的假设被证伪；开启外部能力仍需用户选择 |
| DNS 保留地址限制使搜索失效，因此应删除保护 | 默认拒绝已实测；精确来源批准仅用于隔离只读探针，跳转、元数据地址、IP 固定及跨来源凭据限制继续生效 | 保留安全策略，修复错误定位与产品说明；不把网络拒绝当作关键词被忽略 |

## 五、针对性回归测试用例清单（Automated Test Matrix）

| 自动化用例 / 组 | 断言目标 |
|---|---|
| `test_zip_upload_wire_limit_rejects_before_multipart_spooling` | 超限 ZIP 普通和无长度请求返回 413；表单解析次数 0，不先占用临时盘 |
| `test_extension_json_wire_limit_applies_before_validation_and_mutation` | JSON 在解码前拒绝，返回 413/no-store；普通及分块两种输入，零资产写入 |
| `test_market_dns_failure_has_actionable_safe_error_instead_of_storage_error` | DNS 失败成为明确的安全 UpstreamError，不能落入文件存储错误或泄露底层诊断 |
| `test_market_private_dns_denial_explains_deployment_boundary_without_granting_it` | 保留网段仍被拒绝；说明准确来源授权；不回传地址、不放宽策略 |
| `advanced JSON stays a draft instead of crashing typed authentication controls` | 错误 scopes/roots/header 类型、null、数组和不完整 JSON 不破坏渲染，不发保存请求 |
| `choosing a stdio template reports invalid JSON without throwing or discarding it` | stdio 选择保留无效草稿，提供可恢复错误 |
| `imported malformed typed fields are rejected before replacing the current form` | 错误导入在进入表单之前拒绝，原有输入保留 |
| `clearing a saved credential cannot silently discard unrelated unsaved configuration` | 修改草稿后清除/同步禁用，当前草稿不丢失 |
| `same event loop double submission starts exactly one connection save` | 两次同步点击只有一条 PUT |
| `React StrictMode effect replay starts a fresh load and ignores the aborted mount` | 两次初始化读取，旧读取取消；新锁/新响应不受旧 finally 影响 |
| `skill export failure is displayed and releases controls without an unhandled rejection` | 下载失败有可见错误，控件恢复，无未捕获 Promise |
| `Chinese IME confirmation does not submit an incomplete search` | 上屏 Enter 不请求；普通 Enter 正确 URL 编码查询 |
| `clearing search aborts pending work and fences late results` | 清空中止请求；迟到结果不恢复旧列表 |
| 前端既有 capacity / auth / sources / market / inputs / observation / validation 组 | 有效高级配置同步、分页编码、身份变化、卸载、失败重试、明确安装/升级语义继续成立 |
| 后端 storage / network / sources / agent / OAuth / machine auth / input / sampling / observation / validation / workers 组 | 完整身份、包完整性、精确确认、取消、过期租约、跨 worker 单次消费与不可重放写入 |

当前执行汇总、首次失败、最终重跑及环境未验项统一登记于 [本期收尾](EXTENSION_CLOSEOUT.md)。公开市场读取、隔离真实产品浏览器、合成 TCP/worker、真实供应方授权、真实容器是不同证据层级，不互相替代。没有执行提交或推送。
