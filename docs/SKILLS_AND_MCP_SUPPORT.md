# 脚本技能、技能包与 MCP：当前使用指南

更新：2026-11-19。架构决定见 [ADR-0004](adr/0004-script-skills-and-skill-packages.md)，本次验证见 [实施与验收](SKILL_FORMS_IMPLEMENTATION.md)，升级及恢复见 [迁移说明](SKILL_FORMS_MIGRATION.md)。
本文件描述当前工作区的契约；切换前的调查和阶段记录保存在 [历史归档](SKILLS_AND_MCP_SUPPORT_HISTORY.md)。

## 三种独立的能力

| 形式 | 用途与所有权 | 创建与使用 | 模型工具 / 能力开关 |
| --- | --- | --- | --- |
| 脚本技能 | 当前身份在当前智能体下的 Python 自动化 | 无需打包，可手工编写或由模型自主沉淀；参数调试或聊天运行 | `save_script_skill`、`list_script_skills`、`run_script_skill` / `script_skills` |
| 技能包 | SKILL.md 指令与同包资料、静态资产及可选脚本 | 导入并检查，个人安装固定版本，再显式关联智能体；个人或管理员共享资产 | `list_skill_packages`、`use_skill_package` / `skill_packages` |
| MCP 连接 | 外部服务的工具、资源与提示 | 保存个人连接，授权和读取目录，选择工具并用于智能体 | `list_mcp_connections`、`use_mcp_connection` / `mcp` |

技能包可以只有说明文档，不要求包含脚本。技能包可描述如何使用 MCP，但文档、安装和激活不自动建立连接或授予工具权限。
三者可独立启用，也可由智能体在同一任务中按授权组合使用。脚本技能不作为技能包执行的依赖；包脚本单独受 `skill_package_scripts` 限制，该能力依赖 `skill_packages`。

## 在聊天中显式选择命令

输入框行首输入 `/`，按名称、说明筛选当前身份在当前智能体中可用的技能包和 MCP 提示。使用 ↑↓ 选择、Enter / Tab 插入、Esc 关闭；插入后补充任务并再次发送。原有 `@` 协同入口和普通文件路径输入继续可用。

- 技能包：例如 `/grilling 评估聊天室限流方案`。仅列出已安装、已启用且已关联当前智能体的包；宿主在模型推理前加载所选版本的完整 SKILL.md，不自动运行脚本。未关联 grilling 时不会激活它；显式 `/grilling` 续访仍检查当前访谈上下文，缺失时拒绝套用旧业务任务。
- MCP 提示：例如 `/mcp:Review:review`。仅列出 operator 可用的已关联连接及已同步的本地提示目录，输入 `/` 不连接远端；选择后按声明填写字符串参数。也可直接在命令后填写 JSON 对象，如 `/mcp:Review:review {"topic":"rate limits"}`。连接名和提示名中的特殊字符采用 URL 编码，以菜单插入的文字为准。
- 同名包会在命令后追加资产 ID，避免选错；实际请求携带稳定 ID、固定版本和参数，界面中的命令文字不授予额外权限。无法匹配的普通 `/xxx` 保留为聊天文字，显式 `/skill:`、`/mcp:` 前缀不存在时会报错。

发送前后均复核身份、能力开关、安装、关联和版本。版本变化返回 409；停用或撤销关联会拒绝执行。聊天记录保存命令、版本和 MCP 参数；重新生成优先使用原技能版本并持有运行租约，已归档的版本或已改变的 MCP 定义要求重新选择。没有命令元数据的旧消息不因重放而自动激活命令。

重新生成入口仅出现在最新助手答案上，与接口“重做最后一轮”的语义一致。请求获准后才替换原答案；权限、版本或网络错误不会提前移除原答案和题卡。切换智能体后，旧请求不能清除新会话的执行状态或显示过期错误。

命令通过原有扩展运行会话加载，MCP 提示获取继续受授权、网络策略、远端目录核对及任务取消约束。参数表单不提供凭据收集入口，请在“我的扩展”中配置授权。技能包的 `allowed-tools`、MCP 提示内容都不能跳过现有审批。

选择访谈类技能后，模型会在现有可交互会话内使用 `ask_user`；每轮最多三组提问的额度及凭据保护保持有效。`token bucket` / `令牌桶` 算法术语可用于一般提问，包含真实密码、令牌、密钥收集要求的提问仍会拒绝。Slash Commands 固定了本轮技能选择，并不保证任意外部模型都严格遵从指令。

### 提问超时与补答

- 等待超时仅结束当前运行的等待，未回答事项仍未确认；模型只可汇总事实与待确认的假设草案，不能以“默认定案”代替用户决定。超时或主动跳过后关闭本运行的提问通道，原运行不重复追问；用户补答后的新运行可以继续访谈。
- 最新结果中的超时卡片提供“补答并继续访谈”。请求携带原消息 ID、提问 ID 和结构化答案；服务端只从当前身份的最新历史中解析原题并逐项校验选项，再继承原命令及固定版本，重新检查权限与关联。已有运行时拒绝补答，不中断正在执行的任务。
- 原超时事件保留；补答另存为关联的用户消息，卡片显示“已补答”及实际选择，刷新与重新生成仍保留关联。流式完成事件返回持久化消息 ID，刚结束的运行无需刷新即可补答。提交失败保留已选答案。
- 显式 `/grilling` 和结构化补答运行增加最终输出检查：若模型沿技能的 `❓ Q…` 模板只在正文列待回答问题，反馈给模型改用 `ask_user`，每批 1–4 题。超时、跳过、不可用和额度耗尽时允许总结未确认事项；达到步数上限仍未能提交问题时，明确告知访谈未完成。此检查覆盖该模板，不将任意 Markdown 自动解析成选项，也不保证任意外部模型的全部行为。
- `/grilling` 选择技能，不切换智能体，也不跨智能体读取原访谈。对“根据刚才补答继续第二轮”等仅引用旧上下文的请求，若当前智能体最近结果不是带问题记录的访谈，服务端直接提示切回原智能体或提供主题、原问题和补答，不进入模型推理及业务接口执行；明确附带新背景或附件时允许重新开始。自然语言触发且已有真实问题记录的访谈也可续接，不要求最初由 Slash 启动。仅加载过技能但未发出问题的错误运行不算原访谈。此判断是保守的续接请求检查，不是通用语义解析器。
- 主会话执行时，连续三步相同代码得到相同观察结果，或连续三步遇到相同错误，会提前停止并持久化 `execution_guard` 原因；代码指纹忽略注释及排版，结果持续变化则可继续。停止后不再调用模型生成步数上限兜底报告，也不将未完成任务描述为已完成。该保护限制连续重复，不保证识别所有语义偏离或变化中的循环。
- 补答卡片失去“最新结果且无运行中任务”的资格后停止编辑；提交期间选项、文本和数字快捷键统一禁用。点击停止后等待接口确认，此期间禁止继续提交或启动任务；停止成功关闭未答题卡，接口拒绝或网络错误会明确提示并重新读取后台任务状态。
- 执行事件中的显式 `error` 状态同时保留于实时界面和重连快照，后续输出答案或完成事件不会将该步骤改为成功。旧协议未提供状态的执行结果仍按成功兼容。
- 重连快照保留本轮已结束的问题、答案和持久化消息 ID；连接晚于运行完成时，超时题卡仍可据原消息补答。停止或异常结束时，未完成步骤显示异常，兼容旧记录的 `failed` 状态。
- 普通聊天被 HTTP 明确拒绝时，撤回未接受的本地消息并恢复草稿、附件和命令参数，保留等待期间输入的新草稿。未收到 HTTP 响应或获准后断流时，保留本地记录并查询后台状态。补答、普通发送和重新生成均遵守已知后台任务的忙碌状态；旧轮询不得覆盖较新的流状态或复活已结束的同一任务。

本阶段支持技能包和 MCP Prompts；不增加直接执行 MCP Tools 或专属脚本技能的 Slash 命令。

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
显式关闭运行同步释放租约；垃圾回收仅唤醒租约线程，由该线程释放记录，避免回收回调在数据库初始化锁内重入连接。执行流在恢复原身份上下文前关闭，清理仍使用发起运行的身份与调用范围。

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
| 当前智能体的 Slash 命令目录 | `GET /api/agent/bots/{bot_id}/commands` |
| 聊天命令选择 / 记录重放 | `POST .../{bot_id}/chat` 携带 `command: {id, version, arguments}`；`POST .../{bot_id}/regenerate` |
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

Slash Commands 本轮验证（2026-11-18）：

```sh
rtk proxy .venv/bin/python scripts/run_isolated_checks.py pytest -q tests/test_agent_commands.py tests/test_extensions_mcp.py tests/test_extensions_mcp_failures.py tests/test_security_remediation.py tests/test_agent_questions.py tests/test_capability_registry.py tests/test_extensions_agent.py
rtk proxy node --experimental-strip-types --test web/tests/slash-commands.test.ts web/tests/agent-questions.test.ts web/tests/agent-settings.test.ts web/tests/sse.test.ts
rtk proxy node web/scripts/test-slash-commands.mjs
rtk proxy web/node_modules/.bin/tsc --noEmit -p web/tsconfig.json
```

后端 224 项、前端逻辑 46 项和命令组件 2 项通过；类型检查、静态构建、Ruff F 检查与 `git diff --check` 通过。后端覆盖完整身份隔离、版本变化与旧版本固定、归档/撤销关联、旧消息重放、真实 CodeAgent 配合脚本化模型的技能加载和问答往返，以及本地合成 MCP 服务的真实协议获取与取消。

8000 页面浏览器检查覆盖真实 `/grilling` 目录、Enter/Tab 插入、Esc 关闭、路径输入和 `@` 协同；MCP 表单、上下键选择和 390×844 宽度检查使用浏览器内的合成目录，结束后已移除拦截并关闭测试会话，未向真实聊天发送测试消息。没有连接第三方 MCP 服务，脚本化模型通过不代表外部模型行为验收。原生后台开发进程继续提供 8000 服务。

### 功能细节复查（2026-11-18 后续）

本次先复现、再修复以下八类问题；测试不复用用户的数据库或配置。

| 确认问题 | 修复与回归证据 |
| --- | --- |
| 版本租约垃圾回收重入数据库初始化锁，组合测试可能卡住 | 回收线程不做数据库 I/O，显式关闭仍同步释放；真实锁与租约回收回归 |
| 执行流清理在身份恢复之后才发生 | 先关闭生成器、再恢复身份；生成器 finally 中断言完整身份与 invocation |
| 有真实问题记录的自然语言访谈被续接检查误拦截 | 用最近问题记录识别访谈，保留错误智能体和无问题记录的阻断回归 |
| 补答资格失效后旧卡片仍可编辑 | 资格变化立即关闭编辑；实际题卡组件回归 |
| 提交期间数字快捷键仍能改答案 | 同一 busy 状态约束键盘、选项和文本；实际事件处理回归 |
| 执行失败被运行快照和实时界面标成成功 | 透传显式错误；快照、真实 SSE 消费函数和浏览器异常卡片回归 |
| 重新生成拒绝导致答案消失，历史入口与后端语义不符，旧请求影响新会话 | 获准才替换，只允许最新答案重做，校验请求所属视图和控制器；真实 AgentPanel 处理函数回归 |
| 停止后题卡仍有效，停止失败却提示成功 | 等待停止结果并阻止新提交，成功关闭题卡，失败提示并重新同步；真实 AgentPanel 与浏览器回归 |

扩大后的后端组合为 405 项通过（189.49 秒）：

```sh
rtk proxy .venv/bin/python scripts/run_isolated_checks.py pytest -q tests/test_agent_commands.py tests/test_agent_questions.py tests/test_capability_registry.py tests/test_extensions_agent.py tests/test_extensions_mcp.py tests/test_extensions_mcp_failures.py tests/test_security_remediation.py tests/test_extension_package_pins.py tests/test_agent_task_boundaries.py tests/test_agent.py tests/test_antigravity_agent_review.py tests/test_extensions_bot_tool_scopes.py tests/test_extensions_input_protocol.py tests/test_extensions_client_resource_protocol.py tests/test_extensions_sampling_protocol.py --tb=short --show-capture=no
rtk proxy node --experimental-strip-types --test --test-concurrency=4 web/tests/*.test.ts web/scripts/test-*.mjs
```

前端逻辑与组件合计 419 项通过，包含 9 项实际 AgentPanel 处理函数与真实 SSE 解码器的状态回归。修正了一条旧 SSE 测试缺少问题状态依赖且吞掉异常的夹具，增加“无解析异常”断言。类型检查、构建、Ruff F 与 diff 格式检查通过；构建仍有已有的大文件体积提示。

本轮独立浏览器使用 8000 的实际静态页面、合成目录/历史/HTTP/SSE，验证重新生成拒绝保留答案、仅最新答案可重做、执行错误展示、停止关闭题卡、Slash 键盘选择与 MCP 必填参数拦截。超时补答携带原消息及问题引用，旧卡显示“已补答”，新一轮出现可操作选项；390×844 下页面无横向溢出，浏览器无未捕获异常。这证明页面交互与受控协议输入下的处理，不代表外部模型会自行作出相同选择。未向真实聊天或云接口发送这些测试请求。

### 二次功能细节复查（2026-11-19）

围绕命令作用域、问答续接、HTTP 拒绝、停止、轮询乱序和 SSE 恢复再次核查。先用实际 AgentPanel 处理函数及 AgentRun 构造失败回归，新增确认并修复以下五类遗漏：

| 确认问题 | 处理与证据 |
| --- | --- |
| 普通聊天被拒绝后草稿丢失，本地助手消息仍带生成标记 | 仅对明确的 HTTP 拒绝撤回乐观消息，恢复草稿、附件与命令参数；保留新草稿。网络接受状态不明、已接受后断流、切换智能体后的旧拒绝分别有反例回归 |
| 旧运行轮询晚于完成事件返回，可使已结束任务重新显示运行 | 轮询使用请求序号、身份和每个智能体的流状态修订校验，并排除已知结束的同一 run_id；乱序响应、问题事件后旧空快照、真正新任务及身份切换均有回归 |
| 已知后台任务仍在运行时，超时题卡仍提供补答 | 补答、普通发送、重新生成与停止入口使用同一忙碌条件，包含已知但未连接 SSE 的任务；浏览器验证旧卡关闭编辑、新任务保持可见 |
| 完成或中途重连快照丢失已解决的问题及持久化消息引用 | AgentRun 保存有界的结构化问题记录和最终 message_id，快照做独立复制；前端同步及历史恢复一起还原已答题与当前待答题。真实问答超时、终态 SSE 路由、仅终态 sync 后补答均有回归 |
| 停止任务的 `failed` 步骤在恢复时被解释为成功，直播停止也可能标错 | 后端对停止及错误统一使用 error，前端兼容旧 failed；直播停止、错误终止、历史载入与重连分别回归，正常成功及无状态旧协议继续兼容 |

本轮专项 AgentPanel / SSE 回归共 27 项通过。扩大的隔离后端组合共 **467 项通过（343.95 秒）**：在上一节后端组合基础上增加 `tests/test_bot_run_concurrency.py`、`tests/test_antigravity_extensionrun_review.py`、`tests/test_antigravity_runtime_review.py`、`tests/test_extensions_runtime_versions.py`，并运行更新后的 `tests/test_agent_task_boundaries.py`。覆盖命令权限及版本、问题答案校验、重复执行保护、并发任务、包租约、MCP 输入/资源/采样和任务取消。

```sh
rtk proxy .venv/bin/python scripts/run_isolated_checks.py pytest -q tests/test_agent_commands.py tests/test_agent_questions.py tests/test_capability_registry.py tests/test_extensions_agent.py tests/test_extensions_mcp.py tests/test_extensions_mcp_failures.py tests/test_security_remediation.py tests/test_extension_package_pins.py tests/test_agent_task_boundaries.py tests/test_agent.py tests/test_antigravity_agent_review.py tests/test_extensions_bot_tool_scopes.py tests/test_extensions_input_protocol.py tests/test_extensions_client_resource_protocol.py tests/test_extensions_sampling_protocol.py tests/test_bot_run_concurrency.py tests/test_antigravity_extensionrun_review.py tests/test_antigravity_runtime_review.py tests/test_extensions_runtime_versions.py --tb=short --show-capture=no
rtk proxy node --experimental-strip-types --test --test-concurrency=4 web/tests/*.test.ts web/scripts/test-*.mjs
rtk proxy web/node_modules/.bin/tsc --noEmit -p web/tsconfig.json
```

前端合计 **437 项通过**。更新了提取实际 SSE 函数的旧测试夹具，使新上下文依赖显式提供，并断言正常 EOF 没有隐藏执行错误。类型检查、构建、变更 Python 的 Ruff F 与 diff 格式检查通过；构建仍有已有的静态文件体积提示。

独立浏览器加载 8000 的当前构建，使用合成 HTTP/SSE 验证普通聊天拒绝恢复、仅终态快照恢复超时问题、补答的持久化引用和第二轮选项。运行结束后释放多份过期运行快照，任务未被复活；发布一个不同 run_id 的后台任务仍正常显示并阻止旧补答与重做。停止快照的步骤显示“存在异常”；390×844 下页面无横向溢出，未捕获异常为零。所有测试写请求均被浏览器内夹具处理，未向真实聊天或云接口发送；测试会话已关闭，临时夹具已移除。

反例与证伪边界：HTTP 连接失败不能直接等同服务端拒绝；真正的新任务不能被终态防重机制屏蔽，两者均经回归验证，后者另经浏览器复核。静态核查显示技能切换先取得新版本租约、再关闭旧租约，未确认“中间无租约窗口”的怀疑。凭据收集限制继续生效；重复执行保护仍只约束连续相同行为/错误，不宣称识别任意语义循环或保证外部模型永不偏题。

原生 `.venv/bin/python app.py` 后台开发进程继续提供 8000 服务。本轮未启动 Docker、未清理或迁移用户数据及配置，后端测试继续使用隔离目录；未暂存、提交或推送。

### 第三次全面深度复查（2026-11-19）

以 `38ed85a0bccc7c6d6f6431daa8046f145f57ca0a` 和本轮开始时的工作区为审查基线，保留前两轮未提交修复。按实现及安全边界（Standards）与功能契约（Spec）独立审查，再用失败回归确认；以下既有执行器、问答和界面缺口不全部归为 Slash Commands 新引入的回归。

| 审查轴 | 确认的问题 | 修复与反例 |
| --- | --- | --- |
| Standards | 停止成功后，执行器入口仍可启动新的 worker 并派发能力 | 取消永久关闭本运行执行器，启动和终止协调，并在能力派发时复查；真实 AgentEngine / CodeAgent / CloudCallTool 配合合成模型和最终客户端验证，未访问云接口 |
| Standards | 题干通过检查，但选项标签或描述仍能要求用户粘贴凭据 | 校验全部可见问题字段；凭据要求拒绝，`token bucket` 与 `令牌桶` 算法术语保持正常 |
| Standards | 一组问题超时后，原运行仍可再次弹题 | 关闭本运行的问题通道，后续仅返回未确认提示；新运行仍有独立的访谈额度 |
| Standards | 已停止运行仍可进入审批等待并改写终态；审批等待超时能覆盖已接受决定 | 停止或终态拒绝新审批，停止唤醒等待且不恢复 executing；锁内优先读取已接受决定，同时保证停止优先于已授权的尚未派发操作 |
| Spec | MCP 提示总说明、标题或名称可将普通参数框变为凭据收集入口 | 命令目录及服务端执行检查覆盖提示元数据；正常提示与算法术语仍可选择，不能靠手工构造 invocation 绕过 |
| Spec | 命令版本复核后并发同步目录，可加载新提示却记录旧版本 | 选定定义摘要贯穿扩展运行至实际远端提示获取，并持续复核；仅远端变化和本地同步并发变化分别有真实本地 HTTP MCP 协议回归 |
| 原始故障反例 | 当前智能体未关联 grilling，显式续访命令回退为普通文本，绕过仅针对已选技能的上下文检查 | 未选命令但明确使用 `/grilling` 续接旧访谈时，也校验当前问题记录；不自动激活未关联技能。真实 CodeAgent 反例在修复前执行三轮无关代码，修复要求模型调用为零；普通未知命令、文件路径、有效的新背景与附件另有对照 |
| 界面与生命周期 | 页面退出后旧 SSE、问题或审批响应仍写界面、显示通知或继续拉资产；获准 headers 后身份变化，旧 JSON body 仍可显示 | 卸载取消本地读取，统一校验页面生命期、身份和智能体 epoch；保持后台任务运行，离开页面不自动请求停止。身份回归覆盖 headers 获准后 body 晚到，而非声称绕过服务端身份隔离 |
| 历史与数据一致性 | 初次历史晚到覆盖新任务；翻页晚到使已清空记录重新出现；末轮延迟刷新丢失上传附件展示 | 历史读取有代际校验，发送、重做、清空、切换和卸载使旧读取及重试失效；延迟刷新保留原附件 |
| 清空操作 | HTTP 403 等拒绝仍清空界面并提示成功 | 仅成功响应后清消息与运行状态，拒绝保留消息、题卡、草稿和继续中的 SSE；旧智能体清空结果不影响新会话 |
| 问题与审批提交 | 旧问题响应可清掉另一智能体的忙碌状态或草稿；快速事件可重复提交；清空期间回车仍可补答 | 提交有独立控制器与同步在途锁，逐阶段复核所属会话；仅清除实际提交且未被新输入替换的草稿；清空、停止期间统一阻止交互 |
| SSE 容量与恢复 | 慢客户端的有界队列溢出会丢完成信号，或在完成时仍缺少增量内容 | 溢出触发锁内全量快照，清掉旧积压并使已排队回调失效，恢复后新事件继续传递；终态但队列无终止信号时也发送快照及终止事件。丢终态、保留终态但丢中间块、运行中恢复后无重复拼接三个场景均有真实 SSE 路由回归 |

反向证伪覆盖：技能升级不会移动已选旧版本或改写个人安装；卸载后重装不会恢复旧关联；跨 issuer / tenant / subject 的身份、关联撤销、归档回放、旧消息不自动激活及跨进程租约均有专项验证。结束持久化在历史锁内复查取消，未确认“停止后旧运行必然覆盖新历史”。旧 stop 请求若晚于另一标签页的替换任务到达，接口现有契约仍是停止请求处理时的当前任务；没有据此宣称已实现按客户端所见 run_id 的停止。

本轮前端逻辑与组件 **455 项通过**，其中实际 AgentPanel + SSE 专项 **45 项**，包含原 27 项及新增失败回归和反例。类型检查、静态构建通过；构建继续提示已有的大文件体积。独立浏览器使用 8000 实际页面及合成 HTTP/SSE，确认清空拒绝保留、清空时禁发、旧翻页不能恢复已删消息、跨智能体补答不能清掉新草稿、卸载取消读取且停止轮询；390×844 下无横向溢出，未捕获异常为零。七个测试写请求均在浏览器夹具内处理，未发送到真实后端；会话已关闭，临时夹具已删除。浏览器完成后新增的延迟历史附件修复另由实际组件回归验证。

停止的内存终态、未答卡片与未完成代码在同一锁内关闭；停止之后到达的旧 required、code_start 等进度事件被拒绝。订阅者事件入队调度与日志采用同一顺序，防止并发结束事件越过此前已接受的提问。显式取消永久关闭本执行器，单步执行超时仍可按现有语义恢复；RPC 和 nsjail 代理分别验证继承上层取消。已经向外部服务发出的操作仍需由对应服务处理，本地停止不代表撤回远端已接受的请求。

第一轮完整隔离后端回归为 **2110 passed、4 skipped、1 failed（760.18 秒）**；唯一失败来自旧 nsjail 文件代理夹具通过 `__new__` 绕过构造函数，缺少新增生命周期字段。夹具补齐开放状态和合成进程后保持生产取消检查严格；包含该文件、取消、问答、孤立续访及沙箱策略的组合 **227 passed（179.71 秒）**。随后完成迟到事件顺序和 SSE 容量回归，相关六个文件合计 **133 passed（17.11 秒）**。

最终完整隔离后端回归为 **2134 passed、4 skipped，零失败（742.54 秒）**。全量副本建立后新增的“溢出时真实等待问题仍可回答”和 error / stopped 终态三个组合反例，经 `tests/test_agent_stream_recovery.py` 单独复核，整个文件 **6 passed（0.53 秒）**；该补充没有再修改生产实现。四个跳过用例分别是技能容器验证、技能脚本镜像协议及两个 MCP stdio 镜像协议验证，均要求显式提供合成运行时镜像；本轮未启动 Docker。变更 Python 的 Ruff F、TypeScript 类型检查、静态构建及 `git diff --check` 均通过。原生 `.venv/bin/python app.py` 后台开发进程持续提供 8000 服务，最后检查无活跃 AgentRun；本轮没有清空或迁移用户数据和配置，没有暂存、提交或推送。浏览器测试夹具及两份临时对抗探针均已删除，正式回归保留在仓库中。

本轮全量及补充反例可复现入口：

```sh
rtk proxy .venv/bin/python scripts/run_isolated_checks.py pytest -q tests --tb=short --show-capture=no -rs --durations=10
rtk proxy .venv/bin/python scripts/run_isolated_checks.py pytest -q tests/test_agent_stream_recovery.py --tb=short --show-capture=no
rtk proxy node --experimental-strip-types --test --test-concurrency=4 web/tests/*.test.ts web/scripts/test-*.mjs
rtk proxy web/node_modules/.bin/tsc --noEmit -p web/tsconfig.json
# 在 web 目录中执行构建：
rtk proxy node_modules/.bin/vite build
```

### 第四次全面深度复查（2026-11-20）

继续以 `38ed85a0bccc7c6d6f6431daa8046f145f57ca0a` 为 Git 基线，审查包含前三轮未提交修复的工作区及未跟踪源码。按运行生命周期与实现边界（Standards）、命令/扩展权限及功能契约（Spec）、实际界面交互三个方向交叉核查；候选问题先构造失败回归，再修复，并保留正常对照。以下为第四轮新增确认项，不重复计入前三轮成果。

| 审查维度 | 确认的问题与影响 | 修复及反例入口 |
| --- | --- | --- |
| 模型派发 / Standards | 代码执行器已经取消，但 CodeAgent 下一次取迭代结果仍可发起新的模型请求；重试器等待后也有此缺口 | 流式与同步兜底入口在实际模型派发和每次重试边界复查取消；真实 OpenAI SDK 配合合成 HTTP，已取消请求数为零，正常对照为一次。同步委派的 generate 前取消、429 后取消分别验证零请求与没有第二次派发，不另算一个已确认缺陷。`tests/test_agent_model_lifecycle.py` |
| 模型资源 / Standards | 关闭模型生成器或取消 Agent 后，底层模型响应依赖垃圾回收才释放 | 显式关闭模型生成器和 SDK 响应，取消时关闭本运行已登记响应；禁止自动 GC 的真实 SDK 流回归覆盖读完、模型提前关闭、Agent 提前关闭与取消。`tests/test_agent_model_lifecycle.py` |
| 结果持久化 / Standards | 最终取消检查之后、追加助手历史之前收到 stop，可能在“停止成功”后追加结果；同步委派的目标历史也能复现 | 每个运行的本地提交与停止共用提交锁，委派继承根运行的提交边界，其 user / assistant / error 写入同样受保护；历史锁在前，运行提交锁在后，终止外部读取在锁外。停止先发生时不提交，已进入本地提交时停止等待该提交结束。`tests/test_agent_model_lifecycle.py` |
| SSE 资源容量 / Standards | 异步队列有容量限制，但事件循环尚未运行时，队列之前的投递回调仍可无限积压；两格队列实际积压 4097 个回调 | 生产端也使用有界缓冲，只安排一个排空回调；快照原子清掉缓冲和队列，正常读者不被慢读者影响。暂停循环、恢复前已排回调、双读者及既有问题/终态回归见 `tests/test_agent_stream_recovery.py` |
| MCP 返回权限 / Spec | 工具 RPC 已结束且监听已关闭，在本地输出校验时撤销策略或 bot 工具范围，结果仍可被接收 | 输出校验后、接受结果前再次复核原始工具摘要、完整策略、连接/凭据版本、取消、能力和 bot 范围；撤权记为中断失败，远端工具错误保持失败，正常返回保持成功。`tests/test_extensions_return_authorization.py` |
| 扩展目录 / Spec | 运行开始时缓存的技能在解绑、停用安装或卸载后，仍在目录标为可用并列出文件名；MCP 解绑、资产停用或连接版本变化后也仍在旧目录出现。实际正文/请求读取会拒绝 | 目录依当前关联、资产及安装资格过滤，MCP 配置版本变化时关闭旧入口；技能仍显示本运行已固定版本的元数据，不把目录失真夸大为读取越权。`tests/test_extensions_return_authorization.py` |
| 断流恢复 / 界面 | SSE 断开后仅更新活跃摘要，后台已完成的答案与超时题卡不回来；另一标签页启动的访谈也无法在当前页面接管 | 延迟重读权威历史和任务快照，再附着实际流；失败有退避、一次只做一份恢复，切换/清空/卸载使旧恢复失效。`web/scripts/test-agent-stream.mjs` |
| 任务归属 / 界面 | 读到 A 的快照后任务被 B 替换，重连会将 B 的答案写在 A 消息下面 | 消费流时校验绑定的 run_id，发现替换即丢弃错配流、重新同步消息与任务；B 正常接管但不能覆盖 A。`web/scripts/test-agent-stream.mjs` |
| 状态查询失败 / 界面 | `/active-run` 返回 503 等失败被当成“没有任务”，可清掉已知忙状态并放开发送 | 失败和权威无任务分开处理；保留已知任务并重试，不用读取失败推断可以发起新任务。`web/scripts/test-agent-stream.mjs` |
| 终态交互 / 界面 | 任务停止、完成或报错后，未决审批仍显示授权按钮；断流后没有本地 streaming 消息时，stop 也无法关闭旧问题 | 终态关闭未决审批，保留已作出决定的卡片；停止同时收尾当前仍等待的题卡。服务端旧审批拒绝对照保留，未发现审批绕过。`web/scripts/test-agent-stream.mjs` |
| 附件与视图生命期 / 界面 | 离开旧智能体或卸载后，迟到的上传失败仍弹全局通知；图片上传网络失败未及时释放本地 Blob 预览 | 所有上传错误先检查请求所属视图，异常释放尚未转交附件的预览；正常上传保留预览、当前页面错误继续提示。新增恢复流程另经反例确认并修正：历史同步保留当前未发送草稿的图片预览。`web/scripts/test-agent-stream.mjs` |

本轮反向证伪包括：旧 stop 的清理不会删除替换运行；旧问题/审批 ID 和错误 issuer 不能操作新运行；clear / truncate 与旧结果提交的交错没有重建已清空历史；技能新版本安装不改变本运行已固定版本。MCP 验证使用真实本地 HTTP 协议及合成供应方，检查失败、异常大响应、活动终态、客户端关闭和租约释放。未用静态疑点推断公开 HTTP 越权。

模型取消的具体边界：已登记的主流响应会显式关闭，连续替换四次阻塞读取的回归确认旧 reader 释放。SDK 仍在等待同步响应或 headers、尚未交出可关闭响应时，无法保证立即解除阻塞；模型传输设置 connect 5 秒、read 60 秒的有限闲置超时，并在重试、返回消费及历史提交时复查取消。这不是线程总时限，也不代表能够撤回外部供应方已接受的请求。慢客户端投递回调的容量问题已处理，没有据此宣称发现永久内存泄漏。

独立浏览器加载 8000 的实际构建，合成 HTTP/SSE 复核断流后自动恢复结果与补答入口、A/B 替换后重新归属消息、停止关闭审批；390×844 下文档宽度为 390，没有横向溢出，未捕获异常为零。三个测试写请求均在浏览器内拦截，没有发送到真实后端；浏览器会话已关闭，临时夹具已删除。随后补充的上传生命周期修复另由实际 AgentPanel 处理函数回归验证。

本轮验证结果分开记录，不能将补充用例折算为“同一最终全量”或外部模型验收：

- 完整隔离后端快照：**2182 passed、4 skipped，零失败（823.78 秒）**。四项跳过仍为技能容器验证、技能脚本镜像协议及两个 MCP stdio 合成镜像协议；本轮没有启动 Docker。
- 全量建立后继续补齐了委派目标历史提交保护、根提交边界继承/恢复，以及协同回归；最新 MCP 目录用例另有专项。最终源码上的独立受影响组合为 **432 passed（230.34 秒）**，包括全部 **23 项模型生命周期**、**25 项返回授权与目录**、取消、任务边界、SSE 恢复、问题、命令、模型配置、公开智能体隔离及沙箱能力。该组合覆盖全量之后的增量，不伪称其已进入前一个全量快照。
- 最终前端全套：**476 passed**，其中真实 AgentPanel 处理函数和 SSE 解码器专项 **66 项**。TypeScript 类型检查、变更 Python 的 Ruff F、静态构建和 `git diff --check` 均通过；构建继续提示约 4.17 MB 的既有主包体积。
- 两个独立审查方向交叉核对：MCP 权限/目录及模板固定对照 **30 项通过**；SSE 恢复 **9 项通过**，并复核生产端缓冲/快照的锁顺序和前端恢复代际。原始错误智能体 `/grilling` 场景继续包含在本轮最终组合的上下文守卫回归中。

可复现入口：

```sh
rtk proxy .venv/bin/python scripts/run_isolated_checks.py pytest -q tests --tb=short --show-capture=no -rs --durations=10
rtk proxy .venv/bin/python scripts/run_isolated_checks.py pytest -q tests/test_agent_model_lifecycle.py tests/test_agent_cancellation.py tests/test_agent_task_boundaries.py tests/test_agent_stream_recovery.py tests/test_agent_commands.py tests/test_agent_orphan_commands.py tests/test_agent_questions.py tests/test_model_runtime.py tests/test_bot_run_concurrency.py tests/test_capability_registry.py tests/test_file_capabilities.py tests/test_public_bot_isolation_audit.py tests/test_antigravity_agent_review.py tests/test_antigravity_model_config_review.py tests/test_antigravity_runtime_review.py tests/test_extensions_agent.py tests/test_extensions_return_authorization.py --tb=short --show-capture=no --durations=5
rtk proxy node --experimental-strip-types --test --test-concurrency=4 web/tests/*.test.ts web/scripts/test-*.mjs
rtk proxy web/node_modules/.bin/tsc --noEmit -p web/tsconfig.json
# 在 web 目录中：
rtk proxy node_modules/.bin/vite build
```

原生后台 `.venv/bin/python app.py` 继续提供 8000 服务。后端验证均在不包含用户数据库、配置和上传文件的临时源码副本中进行；没有清空或迁移用户数据，没有暂存、提交或推送。两份临时后端探针及浏览器夹具均已删除，正式回归保留。

其他阶段的可复现命令及验收记录见 [验收清单](SKILL_FORMS_IMPLEMENTATION.md)。隔离后端测试、组件状态测试、真实本地浏览器及 HTTP/SQLite/Python worker 分别记录；市场浏览器使用固定供应方响应。
这些结果不能替代真实云平台、外部模型决策、第三方供应方、Linux/nsjail 或新 Docker 镜像的验收。没有提交、推送或部署本轮工作。
