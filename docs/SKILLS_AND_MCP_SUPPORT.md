# 脚本技能、技能包与 MCP：当前使用指南

更新：2026-11-17。架构决定见 [ADR-0004](adr/0004-script-skills-and-skill-packages.md)，本次验证见 [实施与验收](SKILL_FORMS_IMPLEMENTATION.md)，升级及恢复见 [迁移说明](SKILL_FORMS_MIGRATION.md)。
本文件描述当前工作区的契约；切换前的调查和阶段记录保存在 [历史归档](SKILLS_AND_MCP_SUPPORT_HISTORY.md)。

## 三种独立的能力

| 形式 | 用途与所有权 | 创建与使用 | 模型工具 / 能力开关 |
| --- | --- | --- | --- |
| 脚本技能 | 当前身份在当前智能体下的 Python 自动化 | 无需打包，可手工编写或由模型自主沉淀；参数调试或聊天运行 | `save_script_skill`、`list_script_skills`、`run_script_skill` / `script_skills` |
| 技能包 | SKILL.md 指令与同包资料、静态资产及可选脚本 | 导入并检查，个人安装固定版本，再显式关联智能体；个人或管理员共享资产 | `list_skill_packages`、`use_skill_package` / `skill_packages` |
| MCP 连接 | 外部服务的工具、资源与提示 | 保存个人连接，授权和读取目录，选择工具并用于智能体 | `list_mcp_connections`、`use_mcp_connection` / `mcp` |

技能包可以只有说明文档，不要求包含脚本。技能包可描述如何使用 MCP，但文档、安装和激活不自动建立连接或授予工具权限。
三者可独立启用，也可由智能体在同一任务中按授权组合使用。脚本技能不作为技能包执行的依赖；包脚本单独受 `skill_package_scripts` 限制，该能力依赖 `skill_packages`。

## 脚本技能

在“智能体设置 → 技能 → 专属脚本技能”新建或编辑。Python 与入参 JSON 都使用 CodeEditor。
名称是 1–128 个英文字母、数字或下划线，编辑时固定名称。`description-map` 是参数说明字典；`json-schema-2020-12` 在执行前校验入参，二者不能混用。

保存携带 `expected_revision`：创建为 0，编辑为读取到的当前 revision。并发冲突保留编辑草稿，重新读取并合并后再保存。
“源码”可以选择历史版本、查看该版本完整源码及入参契约、与上一版本比较、回滚或归档。回滚追加新当前版本，保留已有历史；当前版本不能归档。

“在聊天中运行”由智能体组织任务；“直接参数调试”把 JSON 对象直接传给当前版本的 `execute()`，携带 expected_revision，避免在查看之后脚本已变更却执行新代码。查看历史版本时不提供直接参数调试，可先回滚发布为新当前版本。
直接调试使用真实平台能力，可能产生业务副作用；没有聊天审批上下文，需要交互审批的调用会拒绝。合成用例验证与直接调试分开，合成用例不连接云 API、MCP 或真实工作区。

删除使用明确确认，完成后刷新抽屉与智能体列表的脚本数量。
完整性 `verified` 只表示源码摘要吻合；保存、回滚、包检查和合成通过都不自动把真实业务状态 `not_run` 改为通过。

## 技能包

“我的扩展 → 技能包”默认显示我的技能包；智能体抽屉中的“已关联技能包”可以直接打开对应包。
支持 SKILL.md 手工创建、ZIP、目录和多个文件上传。导入和发布新版本只登记不可变版本，安装与关联各自明确操作。
管理员可在创建时选择共享包；个人包“发布共享副本”创建独立共享资产，再通过“设为智能体公共模板”接入公共配置，原个人包仍独立存在。
公共模板不共享个人安装、访问令牌或 MCP 凭据。

选中已有包后“编辑 SKILL.md”发布新版本：服务端读取最新固定包，替换 SKILL.md 并保留全部其他文件，以 expected_version 防止覆盖并发更新。
更新态也可上传多个文件。普通上传提交完整包文件集合；只编辑说明而保留其他文件时使用 SKILL.md 编辑入口。
发布新版本不会移动个人安装；选择安装版本后才切换。查看历史版本本身不更改安装。

历史归档可删除非最新、无任何用户安装、无活动导入或验证任务、无有效运行固定记录的冗余版本。
智能体仍有关联不阻止这种历史清理。SQLite 中的版本运行租约跨进程生效，失去租约的任务不能继续使用版本；不是仅用进程内字典保护。

模型列举或激活包会得到 manifest 中的完整文件路径清单。读取资料、激活指令和下载资源均不执行脚本。
`allowed-tools` 只是包作者声明，界面明确提示权限以智能体和平台策略为准；它不是运行时硬白名单，也不授予任何权限。

### 包脚本与同包资源

Python 脚本必须定义 `execute(...)`，使用独立 SkillPackageRunner。它共享受控 Python 的 AST、模块、进程和父端 RPC 基础设施，不调用脚本技能工具。
包内资料通过 `read_package_file(path, encoding="utf-8")` 只读访问；二进制可用 `encoding="base64"`。
读取只允许当前固定版本 manifest 中的文件，单文件最多 256 KiB，每次读复核权限、版本租约与取消。禁止路径逃逸、链接、任意宿主 open 和自动扩张 Python 导入路径。

```python
def execute():
    template = read_package_file("references/template.txt")
    return {"template": template}
```

Bash/Node 等脚本使用管理员固定的容器 profile，包内文件位于容器受控只读包目录；stdin/stdout 使用 JSON，生成文件走受限输出目录。部署未启用对应运行时会明确阻止，不回退到宿主 shell。
Python 合成用例不注入产品能力或 `read_package_file`；涉及真实平台能力或同包读取的脚本需在已授权智能体任务中验证。合成通过只证明给定示例在所记录运行时下的结果。

## 市场与来源

发现技能包采用“预览 → 确认导入并安装”：resolve 固定 commit、下载检查完整包，展示完整 SKILL.md、文件与运行要求；该步骤不创建资产。
确认提交同一来源的指令摘要和完整包摘要，import 重新核对后发布不可变版本并建立个人安装。内容或脚本变化即拒绝，不能只验证说明文档而接受另一套代码。
同名不同来源不覆盖，重复请求只复用本人精确来源及版本；已停用或用户另选的安装不会静默改动。关联智能体仍需显式完成。

仓库和下载来源定义由管理员管理。普通用户可从管理员批准的私有来源建立个人授权并提供自己的令牌，不能自行改写下载目标。
安装不自动运行脚本、安装依赖或扩大网络权限。固定来源、包摘要、许可证、完整性检查及业务验证是不同证据。
MCP 市场的添加、认证、工具选择和容器构建流程见 [MCP 使用指南](MCP_SETUP_GUIDE.md) 与 [发现操作说明](EXTENSION_DISCOVERY_INSTALL.md)。

## 脚本生成技能包草稿

脚本菜单“生成技能包草稿”复制指定 revision，生成 SKILL.md 和 `scripts/<name>.py`，将下划线名称转换为标准包的连字符名称。
草稿保留参数说明和原脚本源码，打开技能包编辑器；确认保存前不会创建资产。保存后仍需检查、安装和关联。
此动作不删除原脚本，不自动共享，也不复制个人凭据。调用平台能力的 Python 依赖 TC Studio 运行时，其他 Agent Skills 宿主应根据其能力重新适配；格式可共享不代表执行环境天然相同。

## 当前接口

| 操作 | HTTP 入口 |
| --- | --- |
| 脚本列表、创建/更新 | `GET/POST /api/agent/bots/{bot_id}/script-skills` |
| 当前脚本、删除 | `GET/DELETE /api/agent/bots/{bot_id}/script-skills/{name}` |
| 版本列表/完整源码/归档 | `GET .../{name}/versions`、`GET/DELETE .../{name}/versions/{revision}` |
| 回滚/直接调试/包草稿 | `POST .../{name}/rollback`、`POST .../{name}/run`、`GET .../{name}/package-draft` |
| 脚本差异和合成验证 | `/api/extensions/script-skills/bots/{bot_id}/{name}/...` |
| 包创建、Markdown 更新、共享副本 | `POST /api/extensions/skill-packages`、`PUT .../{asset_id}/markdown`、`POST .../{asset_id}/shared-copy` |
| 包上传/多文件、版本和资源 | `/api/extensions/skill-packages/import`、`/import-files`、`/{asset_id}/versions/...` |
| 市场审阅/确认导入 | `POST /api/extensions/market/skill-packages/resolve`、`POST .../import` |

旧模型工具、技能路由、能力标识和参数格式不提供运行时别名。旧 SQLite/源码只在迁移层读取；既有历史聊天保留原文，不代表旧工具仍可调用。

## 验证与运行边界

可复现命令及本轮结果见 [验收清单](SKILL_FORMS_IMPLEMENTATION.md)。隔离后端测试、组件状态测试、真实本地浏览器及 HTTP/SQLite/Python worker 分别记录；市场浏览器使用固定供应方响应。
这些结果不能替代真实云平台、外部模型决策、第三方供应方、Linux/nsjail 或新 Docker 镜像的验收。没有提交、推送或部署本轮工作。
