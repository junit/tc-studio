# 技能形态重构实施与验收

依据：[ADR-0004](adr/0004-script-skills-and-skill-packages.md)。开始日期：2026-11-17。
原始基线 HEAD：`a9e8580005901e05ebf51813c0062242b3e28d84`；实施前工作区已有大量修改。
本文件只记录当前工作，旧扩展审查文档中的通过数不能充当本次验收。
状态：D0、R0、P0–P2 已实现并通过本地验收；生产升级与部署尚未执行。

## 交付清单

- [x] D0：领域词汇、权限矩阵、生命周期及破坏性切换决策。
- [x] R0：新模型工具、能力、API、类型、当前提示词和文案，无旧运行时别名。
- [x] R0：一次性迁移脚本定义、版本、参数格式、权限及验证历史；完整身份和权限不扩张。
- [x] R0：脚本技能 Runner、技能包 Runner、MCP 运行职责分离，共享受控 Python 执行器。
- [x] P0：脚本技能创建/编辑、expected_revision、参数说明/JSON Schema、CodeEditor。
- [x] P0：历史完整源码、差异、回滚及归档；切换版本与源码/操作保持一致。
- [x] P0：聊天运行和直接参数调试；确认删除并刷新智能体数量。
- [x] P0：包文件发现、能力解耦、allowed-tools 声明说明、受控同包文件读取。
- [x] P1：包版本跨进程运行固定；安全归档历史版本及归档 UI。
- [x] P1：管理员创建共享包/公共模板；个人转共享采用显式副本。
- [x] P1：在线编辑 SKILL.md 保留其他文件；不可变新版本和 CAS；更新态多文件上传。
- [x] P1：检查、安装、关联状态引导。
- [x] P1：市场固定版本预览、脚本提示、确认导入安装。
- [x] P2：抽屉“脚本技能 / 已关联技能包”，包管理精准跳转和正确默认标签。
- [x] P2：脚本生成标准技能包草稿，保留原脚本，不自动共享或安装。
- [x] 验收：后端回归、前端类型/交互测试和构建、隔离浏览器流程、旧入口不存在检查。
- [x] 文档：当前接口、使用方式、迁移/回退操作及实测边界。

## 需求与实现对应

| 范围 | 主要实现 | 关键证据 |
| --- | --- | --- |
| 命名与迁移 | `core/skill_migrations.py`、`core/persistence.py`、`core/agent/bot_manager.py`、`core/agent/capabilities.py`、`core/extensions/store.py` | 新进程升级保留同名不同 issuer/tenant 的源码、历史、回滚及拒绝策略；已填充旧包表保留版本、安装、绑定、记账及外键；旧工具、能力、路由不注册 |
| 脚本技能闭环 | `ScriptSkillEditor.tsx`、`SkillReviewPanel.tsx`、`AgentSkillsTab.tsx`、`AgentPanel.tsx`、`apis/agent.py` | 创建/编辑使用 CAS；历史源码与选择版本一致；真实 Python 直接调试；回滚追加版本；取消删除与确认删除分别验证 |
| 包运行时 | `core/extensions/agent_tools.py`、`package_runner.py`、`package_pins.py` | 文件清单、包脚本独立权限、固定版本只读文件 RPC、越界拒绝与权限撤销、跨进程租约与归档保护 |
| 包生命周期和共享 | `core/extensions/service.py`、`store.py`、`SkillPackagePanel.tsx`、`ExtensionManagerDialog.tsx` | Markdown 更新保留同包文件、并发冲突拒绝、共享副本与公共模板、绑定保留时可归档无引用历史 |
| 市场审阅 | `core/extensions/marketplace.py`、`apis/extensions.py`、`ExtensionMarketPanel.tsx` | 预览不创建资产；确认核对 instructions_digest 与 bundle_digest；说明相同但脚本变化也拒绝；实际导入并安装 |
| 两形态协作 | 抽屉分组、技能包精准跳转、`package-draft` 接口 | 脚本生成未保存包草稿；不自动安装/关联/共享；保存草稿保留 Python 文件；已有包可直接定位 |

## 验收证据

以下结果均为本次命名切换后的实际运行结果，后端使用临时源码与数据副本。

| 检查 | 最终结果 | 范围与限制 |
| --- | --- | --- |
| 后端全量 | **1917 passed / 4 skipped**，740.43 秒 | 在追加三项回归前运行；其后未修改后端产品代码，不将追加测试数相加冒充另一轮全量结果 |
| 后端最终受影响回归 | **129 passed / 4 skipped**，38.09 秒 | 包括新增的旧入口移除、已填充旧包表迁移、预览后仅脚本变化三项回归 |
| 前端 | **380/380 passed**，19 组 | `web/package.json` 全部 18 个 `test:*` 及 `antigravity-review.test.ts`；最终 CodeEditor 修复后全部重跑 |
| 正式构建 | **通过** | `tsc && vite build`；既有大 chunk 提示仍存在 |
| 真实本地浏览器 | **19/19 passed**，`browser_errors: []` | 临时 HTTP、SQLite、受控 Python worker；市场供应方使用固定响应 |

后端全量与最终受影响回归命令：

```sh
rtk proxy .venv/bin/python scripts/run_isolated_checks.py pytest -q
rtk proxy .venv/bin/python scripts/run_isolated_checks.py pytest -q -rs tests/test_skill_forms.py tests/test_extensions_marketplace.py tests/test_extensions_stdio.py tests/test_extensions_script_runtime.py tests/test_extensions_container_validation.py tests/test_antigravity_acceptance_scripts.py
```

四项跳过均要求显式提供 Docker 测试镜像，位于 `test_extensions_stdio.py`（两项）、`test_extensions_script_runtime.py` 和 `test_extensions_container_validation.py`。没有把它们记作通过。

前端在 `web/` 中运行全部 `test:*` 脚本，并额外执行：

```sh
rtk proxy node --experimental-strip-types --test tests/antigravity-review.test.ts
rtk proxy pnpm build
```

浏览器在仓库根目录运行：

```sh
rtk proxy .venv/bin/python scripts/verify_skill_forms_ui.py
```

19 项浏览器检查覆盖：抽屉分组；真实创建与 JSON Schema/Python 编辑；直接参数运行；历史完整源码；回滚追加版本；脚本历史归档；包草稿无提前持久化；草稿保存保留 Python 文件；已关联包精准跳转；Markdown 编辑保留脚本；仍有绑定时归档无引用旧包版本；管理员共享副本与公共模板；市场预览无资产；确认导入有安装；390×844 无水平溢出；取消删除保留脚本；确认删除刷新数量；无浏览器运行时错误。

验收过程中发现并修复了保存后的抽屉旧 revision 竞争，以及 CodeMirror 切换只读状态时补全延迟回调访问已移除状态的异常。最终浏览器流程和前端全部测试均在修复后重跑通过。

`verify_extension_discovery_ui.py` 已更新技能包标签和预览确认流程，语法与验收脚本回归通过；该脚本完整的 MCP 浏览器流程本轮未重跑。上述 19 项来自独立的 `verify_skill_forms_ui.py`，不据此声称全部 MCP 浏览器流程也已复验。

## 交付及未验证边界

- 迁移回归使用合成旧库、旧目录和独立新进程；本轮没有读取、升级或改写真实用户 BOT、配置和数据库。
- 包 Python 真实运行可调用 `read_package_file`；Python 合成用例不注入该 RPC 或平台能力，涉及这些能力需在已授权任务内验证。
- 未运行真实外部模型、云 API、公开市场/私有供应方、Linux/nsjail 或新 Docker 镜像验收；本地结果不替代这些部署环境证据。
- 数据升级与恢复步骤见 [迁移说明](SKILL_FORMS_MIGRATION.md)。部署需结束旧 worker，并成对备份 SQLite、源码、包 Blob、配置和密钥，禁止新旧版本混跑。
- 保留实施前已有的工作区修改；本轮未暂存、提交、推送或部署。
