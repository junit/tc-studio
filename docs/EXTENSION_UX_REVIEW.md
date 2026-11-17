# Skills / MCP 交互重构与边界复审（E33）

日期：2026-11-13。范围为用户指出的协议选项、技能编辑/目录预览、删除确认、重新载入、导入历史和执行模板。承接 [E32 安全复审](EXTENSION_DELIVERY_REVIEW.md)，遵守 [统一交互约定](EXTENSION_UI_CONTRACT.md)。同机多进程、共享 SQLite/Blob 的部署范围及未来增强规划保持原决策。

## 一、审查全景评估与证伪结论表

| 风险维度 | 假设 / 风险点 | 检验方法与实测结论 | 严重级别 | 处置与状态 |
|---|---|---|---|---|
| 1. 沙箱与凭据 | 查看文件会安装或运行代码；启动模板就是任意宿主命令 | 【证伪为假警报】新预览仅走 scoped version → Blob.read；安装、执行分别走原门禁。模板使用固定摘要容器和命令数组，保存不运行 | 未新确诊 P0 | 保留已有执行边界；模板在管理员区解释用途 |
| 2. 鉴权与门禁 | 未安装预览会跨用户/租户/issuer 读取，或跨包引用版本 | 【证伪为假警报】API 回归覆盖三种身份变化、跨包 version ID 和删除后访问，均 404；安装指针保持不变 | 未新确诊 P1 | 新入口逐次检查资产及版本关系，旧执行入口不变 |
| 3. 并发与状态机 | 切换文件/版本后旧响应覆盖；重复点当前资产清空版本 | 【部分证实】旧 choose 对相同对象清空 versions，但 selected 依赖不变而不重新请求；文件/差异预览的迟到响应以新回归验证围栏有效 | P3：重复选择；其余已防护 | 当前选择不重复清空；请求 abort/代次/身份围栏，错误有局部重试 |
| 4. 输入与资源 | 直接把大型/二进制文件当字符串预览 | 【证伪为假警报】新增资源读取限 256 KiB；大文件返回 too_large、非法 UTF-8/控制字符返回 binary，不返回正文；下载原限 4 MiB | P2 风险已约束 | 对应异常状态有明确说明和原名下载；不自动渲染主动内容 |
| 5. 渲染与客户端 | Markdown 加载追踪图片或执行 SVG/图表；操作各自造按钮 | 【部分证实】原技能 UI 缺少目录、只有 textarea 和散落的内联操作，真实页面确认。新增被动 Markdown 的外部图片/图表和 SVG 事件载荷在浏览器未触发 | P3：交互；未确诊 XSS | CodeMirror 编辑/预览、版本文件树、统一按钮和确认框；窄屏目录折叠 |
| 6. 持久化与幂等 | 删除后显示已完成意味着技能仍在；预览会切换安装 | 【部分证实】旧列表只显示任务终态，缺少资源现状，造成误解。删除并未改写历史成功；预览新旧版本后 SQL 安装指针仍为原版本 | P3：状态表达 | 改为“导入记录”，补齐 deleted/available 与时间/来源/版本/摘要，继续保留历史事实 |
| 7. 依赖与环境 | Markdown 编辑必须再引入另一套库；本地 UI 通过代表生产容器通过 | 【证伪为假警报】复用现有 CodeMirror、Marked、MarkdownView；不新增第三方依赖；正式构建和锁检查通过 | 无新增供应链项 | 真实容器、实际认证供应方、Linux/OIDC 仍独立验收 |
| 8. 防御有效性 | 有目录预览即可能穿越 Blob 目录，attachment 只是摆设 | 【证伪为假警报】实测 `../`、绝对路径、反斜线、空段、NUL 均 422；缺失文件 404，篡改 Blob 422；下载检查真实 attachment/octet-stream/nosniff/no-store 及中文文件名 | 未确诊越界/执行 | 保留 safe_path + manifest + 摘要 + 非链接检查，新增版本入口共用原 Blob 防御 |

## 二、核心确诊问题深度剖析（仅针对 P0 / P1）

本次未新增确诊 P0/P1。不能把 UI 难用、协议术语不清楚或保留成功历史解释成越权、RCE 或存储型 XSS。新增预览入口通过有权访问的 asset → version → manifest → Blob 路径读取，未调用 install/execute。

因此没有可提供实证 PoC 的新增 P0/P1 漏洞补丁；实际改动和证据集中在下一章，安全防御的已验收范围与环境未验收项分别列出。

## 三、P2 / P3 重点弹性与工程边界修复

1. **术语和流程**：[扩展工作区](../web/src/components/panels/agent/ExtensionManagerDialog.tsx#L400)将协议配置移入高级区，用“自动适配 / 旧版服务兼容 / 固定协议版本”解释 SDK 的真实行为。“执行模板”改为管理员的“MCP 启动模板”，加入普通表单和使用位置说明。
2. **编辑和查看**：[MarkdownEditor](../web/src/components/common/MarkdownEditor.tsx#L16)复用 CodeMirror 与现有渲染器；[SkillPackagePanel](../web/src/components/panels/agent/SkillPackagePanel.tsx#L111)以版本和文件为主，提供目录/搜索、源码/预览、版本差异和可选脚本测试。无脚本不显示空选择框，缺少运行环境显示实际限制。
3. **统一确认**：[ConfirmationDialog](../web/src/components/common/ConfirmationDialog.tsx#L8)统一删除、卸载和放弃草稿。原生 modal 聚焦取消、限制焦点、Esc 返回、关闭后恢复原焦点。确认后才发送写入，取消不发写请求。
4. **版本文件边界**：[service](../core/extensions/service.py#L238)、[API](../apis/extensions.py#L720)新增版本预览/下载。UTF-8 文本受 256 KiB 预览上限，下载继续使用 manifest 大小和摘要检查。回归发现预览缺少显式 no-store 后已补齐，缓存策略不只依赖浏览器 fetch 选项。
5. **防止晚到覆盖**：[文件浏览](../web/src/components/panels/agent/SkillPackagePanel.tsx#L44)对文件、版本、身份、卸载生命周期作废旧响应。差异请求有独立取消/超时/局部重试；重复点当前技能不再清空版本，初次和详情错误各有针对性重试。
6. **历史语义**：[list_jobs](../core/extensions/store.py#L697)从任务中提取安全结构摘要，显示当时导入结果和当前资产状态，不返回整个 payload。删除后记录仍成功且标记 deleted，版本、时间和摘要保留。字段来自现有表，不需要数据库迁移。

关键边界代码示意（实际实现见上述路径）：

```python
version = self.skill_version(scope, asset_id, version_id)  # 验证完整身份和归属
path = safe_path(path)
entry = version["manifest"]["files"].get(path)
if entry is None:
    raise ExtensionNotFound("技能资源不存在")
if entry["size"] > 256 * 1024:
    return {**result, "preview": "too_large"}
content = self.blobs.read(version["digest"], version["manifest"], path, limit=256 * 1024)
```

技能说明预览通过 `MarkdownView passive` 使用独立 Marked 实例：HTML 转义、图片替代文字、不进入 ECharts 渲染分支、不套用聊天协议文本清理。其他聊天渲染沿用既有行为。

## 四、证伪为假警报的分析

- **“协议日期是乱写的”**：锁定 SDK 明确支持 `2026-07-28`；它是固定协议模式。问题是 UI 没有解释含义，而非配置无效。`legacy` 也不是指定一个日期，它强制旧式 initialize 协商。
- **“删除技能还显示成功，说明没删除”**：删除已失效资产、安装和关联，历史任务代表过去的导入结果。真实浏览器创建并删除技能后，记录标记已删除；API 验证内容入口 404。修复的是表达，不把历史改为“失败”。
- **“未安装预览绕过执行权限”**：预览不调用任何运行器；跨身份/跨包/已删除访问拒绝。预览新版本和历史版本不移动个人安装指针。
- **“有了 Markdown 预览就会请求外部图片或运行 SVG”**：真实页面包含追踪图片、ECharts 和 SVG onload；没有自动图片请求或注入的 SVG 元素，脚本变量未改变。HTML/SVG 文件作为源码，下载为附件。
- **“必须引入新编辑器依赖”**：当前仓库原本只有 Markdown 渲染器和 JSON CodeMirror 编辑器，没有独立 Markdown 编辑器；新组件复用既有依赖，锁文件无需因本轮交互改造而变化。

## 五、针对性回归测试用例清单

| 测试名称 / 入口 | 必须断言的目标 |
|---|---|
| `test_version_preview_works_before_install_without_changing_pinned_version` | 安装前可查看；新旧版本预览不改安装；跨包及 issuer/tenant/subject 变化 404；删除后 404 |
| `test_version_resource_preview_is_bounded_path_safe_and_digest_checked` | UTF-8/二进制/256 KiB 边界；穿越/绝对路径/反斜线/NUL；篡改摘要；下载响应头和中文文件名 |
| `test_deleted_skill_import_history_retains_safe_outcome_and_original_version` | 成功事实不改写；deleted 状态可区分；版本/摘要/时间完整；不泄露内部 payload/租约 |
| `test:extension-workspace` | 多层目录与搜索、移动端折叠、晚到响应/身份变化、源文与被动预览、安装显式性、脚本筛选、运行环境缺失、差异失败重试、删除确认、重复选择、详情重试、历史与启动模板 |
| `test:skill-review` | scripts 空数组不显示空下拉、用例输入或执行按钮；无历史请求。原取消/版本/容器确认竞争回归继续通过 |
| 真实隔离浏览器 | 桌面/390px/浅色/深色、目录与文件搜索、Markdown 编辑/预览/保存、确认取消与 Esc 焦点恢复、实际删除后历史、模板表单、兼容设置、HTML/SVG/图表/外部图片主动内容检查 |

后端全仓同次隔离运行 **1283 passed / 4 skipped（348.49s）**。四项跳过仍为显式 opt-in 的真实容器测试，不计作通过。前端全部测试与构建、最后资源版本及浏览器结论统一维护在 [收尾记录](EXTENSION_CLOSEOUT.md)，不把 E32 的旧截图作为本轮界面证据。测试使用隔离源码和合成数据，未读取或修改真实用户的 BOT/凭据。
