# 会话中使用 MCP 与 Skills：官方产品事实参考

核对日期：**2026-11-14，Asia/Shanghai**。用途：为 TC Studio 日常使用界面的简化提供外部产品事实，供主线程结合本地界面审查采用。本文不判定 TC 当前已经实现哪些交互，也不代替运行验收。

**可直接回答用户：进入会话后，先查看当前可用的 MCP 服务、工具和技能，再用自然语言提出任务；技能还可以通过命令显式选用。普通 MCP 工具调用不以用户手动“启动变化监听”为前置。** Claude Code 官方同时给出了普通接入、工具调用和客户端自动更新目录的明确路径。`npx`、`uvx` 则属于 stdio 服务的启动命令，由 MCP 客户端启动子进程；放到多人服务器产品中时，必须说明命令实际在哪个执行环境运行。[C-quick]、[C-mcp]、[C-updates]、[P-tools]、[P-stdio]

## 1. 证据口径与版本基线

| 标记 | 本文的含义 |
| --- | --- |
| **官方明确** | 本次在线取得的官方产品文档或版本化 MCP 规范直接描述了该行为。产品文档支持不等于本机已安装版本具备，也不等于本次已运行验证。 |
| **未描述／未确认** | 所查页面未提供足够说明，或本次未核对该项；**不能据此断言功能不存在**。 |
| **TC 建议** | 本文对 TC 的产品取舍或部署推论，不是上游产品保证，也不是 TC 当前实现事实。 |

- **Claude Code**：以 `code.claude.com` 当前英文 MCP、MCP quickstart、Skills 和 Commands 正文为主。Context7 用于发现和交叉检索，最终入口及行为以直接读取的官网正文为准。官网含版本、运行环境和 feature flag 条件；本文不把这些功能无条件推广到所有历史版本或 Agent SDK。[C-mcp]、[C-skills]、[C-commands]
- **MCP 当前规范**：本次访问 `https://modelcontextprotocol.io/specification/latest`，实际跳转到 **`2026-07-28`**。与用户问题有关的 `resources/subscribe` 另按 **`2025-11-25`** 规范说明。没有用 `draft` 代替已发布版本。两代的版本兼容规则不同，应按实际采用的协议版本解释。[P-latest]、[P-versions]、[P-changes]
- **补充产品**：VS Code 文档区分 Copilot harness 与旧 Local harness；Cursor 文档区分本地、Cloud Agents 与团队分发。本文只采用各自页面明确描述的入口，不混用产品命令或配置格式。[V-mcp]、[V-tools]、[V-skills]、[R-mcp]、[R-skills]

## 2. Claude Code：在会话中看什么、怎么用

### 2.1 经核实的实际入口

以下 `/`、`@` 输入发生在 **Claude Code 会话输入框**；`claude mcp …` 是 **操作系统终端中的 CLI 命令**。这些是 Claude Code 的入口，并不表示 TC 已实现同名语法。[C-quick]、[C-commands]

| 用户目的 | 官方明确的入口与行为 | 使用边界／证据 |
| --- | --- | --- |
| 看当前有哪些 MCP 服务 | `/mcp` 打开交互列表，查看连接、认证、启用状态；连接成功的服务显示工具数量。选中服务可查看其工具列表。 | 保存了配置不代表连接或工具调用已经成功。[C-status]、[C-tools]、[C-quick] |
| 登录、重连、启用／停用 MCP | `/mcp` 内的服务菜单提供授权和连接管理；Commands 还列出 `/mcp reconnect <server>`、`/mcp reconnect all`、`/mcp enable <server>`、`/mcp disable <server>` 等形式。 | `reconnect all` 的文档语义是重试失败或需要认证的服务；停用连接、清除认证和删除配置是不同操作。[C-commands]、[C-status]、[C-auth] |
| 让 MCP 工具处理任务 | 直接描述任务，例如要求从某服务查询信息。Claude 根据任务发现、选择并调用可用工具；默认工具搜索可按需加载定义。 | 仍受服务可用性、认证、工具权限及模型／平台条件限制。按需加载定义不等于调用前必须由用户手动同步或监听。[C-mcp]、[C-search]、[P-tools] |
| 明确指定某个 MCP 工具 | 在自然语言中点名所需服务或工具，并检查实际工具调用记录。 | 点名是对模型的指示；不能把普通文本请求当作已经执行成功。所查 Claude Code 页面没有将任意 MCP tool 定义为通用 `/tool-name` 命令。[C-mcp]、[C-quick]、[P-tools] |
| 查看可用 Skills | `/skills` 列表，可按名称、描述和来源筛选；`/` 命令菜单也可发现可手动调用的技能。也可问 `What skills are available?`。 | `/skills` 是本次官网明确列出的入口，不能沿用旧资料写成“只能问模型、没有列表”。[C-commands]、[C-skill-controls]、[C-skills] |
| 显式使用一个 Skill | 在消息开头输入 `/skill-name`，参数放在后面，例如 `/summarize-changes` 或 `/deploy staging`。插件技能有 `/plugin-name:skill-name` 命名形式。 | 仅限允许用户调用的技能；名称冲突或命名空间会影响实际命令名，以当前列表为准。[C-skill-invoke]、[C-skill-names] |
| 自动使用一个 Skill | 正常描述任务。Claude 根据技能描述及上下文判断是否加载技能。 | “已安装／可见”不保证每次匹配请求都会被选中；自动加载受 frontmatter 和可见性设置约束。[C-skills]、[C-skill-invoke] |
| 使用 MCP 提供的 Prompt | 输入 `/`，列表显示 `/servername:promptname (MCP)`；官网还明确支持 `/mcp__servername__promptname`，例如 `/mcp__github__pr_review 456`。 | 这些是 **MCP prompts** 的入口；不能据此给任意 MCP tool 编造同形 slash command，也不能把它们统称为 SKILL.md 技能。[C-prompts]、[P-prompts] |
| 引用 MCP Resource | 输入 `@` 浏览资源，或用 `@server:protocol://resource/path`，例如 `@github:issue://123`。引用后客户端取得内容并加入上下文。 | 这是读取／引用上下文；与订阅后续更新不同。官网另说明 MCP Apps 的 UI resource 有独立展示规则。[C-resources] |

连接状态也不宜只分“已经连接／不能使用”。当远程 HTTP／SSE 服务使用目录发现缓存时，`/mcp` 可显示 `cached … · connects on first use · N tools`；官网明确这些工具从第一条消息起即可使用，客户端在首次工具调用时连接，用户不需要额外操作。该缓存当前默认关闭，除非账户的渐进发布已启用或用户显式开启；不能由此宣称所有 MCP 服务都延迟到首次调用才连接。[C-mcp]

Claude Skills 官方原文：

> “Claude uses skills when relevant, or you can invoke one directly with `/skill-name`.” [C-skills]

### 2.2 “自动调用”与“显式调用”要分别显示

| 对象 | 自动路径 | 显式路径 | 不应混为一谈的动作 |
| --- | --- | --- | --- |
| MCP tool | 模型根据任务发现并选择工具；客户端发送 `tools/call`。 | 用户点名工具或服务，引导模型使用；各产品可以另外提供选择器。 | 选中服务、成功获取目录、发出调用、拿到成功结果是不同事实。[C-search]、[P-tools] |
| SKILL.md skill | 模型按描述加载操作指导。 | `/skill-name [arguments]`。 | 加载指导不等于其中脚本、MCP 调用或整个工作流已经完成。[C-skills]、[C-skill-invoke] |
| MCP prompt | 规范将其设计为用户选择的提示模板；实际产品可自由设计交互。 | Claude Code `/` 菜单中的 MCP prompt 命令。 | 取得／注入 prompt 不等于它提到的工具已经执行。[P-prompts]、[C-prompts] |
| MCP resource | 由宿主决定何时将内容作为上下文，产品也可提供模型读取工具。 | Claude Code `@` 引用。 | 一次读取不自动表示持续订阅更新。[P-resources]、[C-resources] |

**Skill 的默认状态允许人和模型调用，但不是所有技能都应该“自动运行”。** Claude Code 明确给出以下控制：[C-skill-invoke]

| Claude Code 技能设置 | 用户显式调用 | 模型自行调用 | 官方说明 |
| --- | --- | --- | --- |
| 默认 | 可以 | 可以 | 常规会话先提供描述，调用时才加载完整正文。 |
| `disable-model-invocation: true` | 可以 | 不可自行触发 | 适合需要用户控制时机的工作流；不应解释成后台监听开关。 |
| `user-invocable: false` | 不可以 | 可以 | 不作为用户 slash command 暴露，适合背景知识。 |

此外，当前 `/skills` 可为适用技能调整可见性，`skillOverrides` 有 `on`、`name-only`、`user-invocable-only`、`off` 四态；`/skills` 将第三种显示为 `user-only`。插件技能不受这组 override 管理，需通过 `/plugin` 管理；frontmatter 已设置 `disable-model-invocation: true`、受托管设置或 `--settings` 锁定的技能也不能在列表中随意轮换状态。不要把这个入口简化成“所有技能都有同一种启停开关”。[C-commands]、[C-skill-controls]

**可见性、正文是否已经进入上下文、执行权限也应分开理解。** 官方说明已调用技能的正文会留在后续对话上下文中，`allowed-tools` 的该次授权则在用户下一条消息到来时清除。因此，不能向用户承诺“关闭技能后，本会话已加载的所有指导立即被擦除”。这是对文档生命周期的边界说明，不是 TC 当前行为判断。[C-skill-lifecycle]

### 2.3 会话内变化：技能文件、连接配置与服务目录不是一回事

| 变化对象 | Claude Code 官方明确行为 |
| --- | --- |
| 现有技能目录中的 `SKILL.md` 新增／修改／删除 | 除 bare mode 外，客户端观察技能目录变化，在当前会话拾取，无需重启。若顶层技能目录在启动时不存在，使用 `/reload-skills` 重新扫描，并按文档说明再次扫描后续变化。[C-skill-live]、[C-commands] |
| 手工编辑项目 `.mcp.json` | 官方 quickstart 明确说启动时读取，编辑后退出并重新启动会话。不要把“连接配置重读”与下行 `list_changed` 自动更新混为一谈。[C-quick] |
| 已连接 MCP 服务改变工具／资源／提示目录 | 交互终端会话收到 `list_changed` 后自动获取新目录，无需用户重连；`-p` 与 Agent SDK 在这种通知下只刷新工具目录。刷新失败会暂留此前目录。[C-updates] |
| v2 runtime 的新版协议通知流关闭 | 客户端自动重开，但有快速关闭重试次数和小时级预算；预算用尽时保留上次目录，用户可在 `/mcp` 重连以更早取得变化。不能承诺通知始终在线或无限自动恢复。[C-updates] |

## 3. stdio：`npx`／`uvx` 如何加入

### 3.1 个人 Claude Code CLI 的正常配置路径

**官方明确：stdio 是客户端启动的本地子进程。** 官方原文：

> “In the **stdio** transport, the client launches the MCP server as a subprocess.” [P-stdio]

Claude Code 的命令结构是 `claude mcp add [options] <name> -- <command> [args...]`。`--` 之前是客户端的配置参数，之后是启动服务的完整命令和参数；`npx`、`uvx`、可执行文件都可按这个结构加入。它们不是不同的 MCP 协议，也不要求用户另开终端手动运行一个长期监听进程。[C-stdio]

**下列均为未执行的文档示例。** 为遵守本仓库命令约定，shell 示例使用 `rtk proxy` 包装；官方产品命令主体仍是 `claude mcp …`。`/path/to/repository` 需替换为执行环境中实际存在的仓库路径。

```bash
rtk proxy claude mcp add --transport http --scope local claude-code-docs https://code.claude.com/docs/mcp

rtk proxy claude mcp add --transport stdio --scope local playwright -- npx -y @playwright/mcp@latest

rtk proxy claude mcp add --transport stdio --scope local git -- uvx mcp-server-git --repository /path/to/repository

rtk proxy claude mcp list
rtk proxy claude mcp get playwright
```

- HTTP 和 Playwright 示例来自 Claude Code 官方 quickstart；该页面说明 Playwright 需要 Node.js 18 或更新版本。`uvx mcp-server-git --repository …` 的程序及参数经 MCP 官方 servers 仓库 Git 服务 README 核实；将其放到 `claude mcp add … --` 后是按 Claude 官方通用语法组合，未实际安装或启动。[C-quick]、[C-stdio]、[S-git]
- 服务需要的 Node／`npx`、uv／`uvx`、环境变量和路径必须存在于**启动 MCP 客户端的执行环境**。`npx -y` 可以在启动时下载包，并不表示一定预先安装成功、网络可达或免除权限控制。[C-quick]、[V-remote]、[S-git]
- `Added …` 只确认配置已写入。接着检查服务状态，必要时完成项目服务批准／OAuth，再在会话中发起低影响任务并检查真实工具调用；不要以“配置保存成功”代替调用验证。[C-status]、[C-auth]、[C-quick]、[V-mcp]

也可以在 Claude Code 项目的 `.mcp.json` 中描述同样的服务；以下只是配置结构示例，不是本次写入的文件：[C-quick]、[C-stdio]

```json
{
  "mcpServers": {
    "playwright": {
      "type": "stdio",
      "command": "npx",
      "args": ["-y", "@playwright/mcp@latest"]
    },
    "git": {
      "type": "stdio",
      "command": "uvx",
      "args": ["mcp-server-git", "--repository", "/path/to/repository"]
    }
  }
}
```

这里的 `command` 是真正的服务启动程序，不需要为了文档中的 shell 约定把它改写成 `rtk`。配置中的路径属于运行端；共享绝对路径前应考虑其他机器是否存在该路径。若从其他客户端复制远程配置到 Claude Code，带 `url` 的条目要明确 `type: "http"` 或相应 transport，不能直接沿用缺 `type` 的条目。[C-stdio]、[C-mcp]

### 3.2 配置作用域不等于执行位置或共享登录

| Claude Code MCP scope | 官方存储与可见范围 | 不应推导出的结论 |
| --- | --- | --- |
| `local`，默认 | `~/.claude.json` 内当前项目条目，仅本人当前项目使用。 | 这里的 local 是配置作用域，不代表服务一定是 stdio；远程 HTTP 也可用 local scope。 |
| `project` | 项目根目录 `.mcp.json`，可通过版本控制共享。交互会话在使用项目服务前有批准步骤。 | 共享配置不等于共享一个已运行进程或所有人的 OAuth 登录。 |
| `user` | `~/.claude.json`，本人跨项目使用。 | 不是“团队所有用户默认可用”，也不是服务器管理员权限。 |

以上配置作用域由官方明确；执行位置仍由客户端所在环境及 transport 决定。项目批准在非交互、SDK、云端等环境有不同规则，不能把交互 CLI 的批准弹窗直接当作 TC 多用户服务器的权限设计。[C-scopes]、[C-auth]、[V-remote]

## 4. 是否必须“启动监听”：协议与产品分层回答

### 4.1 普通使用的前置条件与变化通知分开

**不需要用户先手动启动一项长期变化监听作业，才能进行普通工具发现和调用。** 依据不是“文档没写监听按钮”，而是以下正面证据：

1. Claude Code 官方 quickstart 给出“添加 → 检查连接 → 在会话中使用”的完整路径，包括按需授权和实际工具调用验证。[C-quick]
2. MCP Tools 规范分别定义 `tools/list`、`tools/call`；其消息流将目录变化通知放在 **`opt listChanged`** 可选分支，普通调用与订阅是不同操作。[P-tools]
3. Claude Code 明确由客户端在收到通知时刷新目录，并在 v2 runtime 维护通知流和有限重开。这是产品自动管理的连接行为。[C-updates]

应保留的前置条件是：服务进程／远程端点可用、配置有效、必要认证完成、工具对当前执行者可用，并满足产品权限要求。若某个工具的业务本身是“启动监控任务”，那是该工具的用途，不能扩大成所有 MCP 工具的通用前置。[C-quick]、[C-auth]、[P-tools]

### 4.2 最新与旧版通知语义

| 事项 | `2025-11-25`，旧版 | `2026-07-28`，本次 latest | 共同边界 |
| --- | --- | --- | --- |
| 工具目录变化 | `tools.listChanged` 声明能力；`notifications/tools/list_changed` 提示目录变化。 | 客户端用 `subscriptions/listen` 请求 `toolsListChanged: true`；支持该能力的服务向已订阅客户端发送同名通知。 | 通知不是新工具定义本身；客户端重新 `tools/list`。获取新定义也不自动授予执行权限。[L-tools]、[P-tools]、[P-subs] |
| 提示目录变化 | `prompts.listChanged` 与 `notifications/prompts/list_changed`。 | `promptsListChanged: true` 过滤器与同名通知。 | 重新 `prompts/list`；不代表用户执行了某个 prompt。[L-prompts]、[P-prompts]、[P-subs] |
| 资源目录变化 | `resources.listChanged` 与 `notifications/resources/list_changed`。 | `resourcesListChanged: true` 过滤器与同名通知。 | 目录变化与某个资源内容变化是两种通知。[L-resources]、[P-resources]、[P-subs] |
| 指定资源内容更新 | `resources.subscribe` 能力；客户端发 `resources/subscribe`，带具体 `uri`；收到 `notifications/resources/updated` 后可重新读取。`resources/unsubscribe` 取消该 URI 的更新通知。 | `resources/subscribe`／`resources/unsubscribe` 已移除，由 `subscriptions/listen` 的 `resourceSubscriptions: [uri, …]` 替代；能力字段仍可叫 `resources.subscribe`。 | 能力字段名保留不表示旧 RPC 在新版仍存在；订阅 URI 与一次 `resources/read` 是不同操作。[L-resources]、[L-schema]、[P-resources]、[P-changes] |
| 是否支持订阅／目录变化 | 资源的 `subscribe` 与 `listChanged` 都是独立可选能力。 | 仍分别声明支持；listen 首条 `notifications/subscriptions/acknowledged` 返回实际接受的过滤项。 | 看到了能力或发出了请求，不等于本次订阅的每项都被接受，更不保证始终在线。[L-resources]、[P-resources]、[P-subs] |
| 断流／重建 | 旧 Streamable HTTP 可选提供事件 ID 与恢复机制；不能视为所有服务器必然回放。 | 最新版移除 `Last-Event-ID` 恢复；重新建立 stdio 后须重发 listen，服务不跨重连保留订阅状态。 | 不能把“已连接过／曾订阅”展示为永久持续观察；重连策略与状态提示由客户端具体实现。[L-http]、[P-http]、[P-subs] |

MCP 最新版官方原文：

> “It replaces the former `resources/subscribe` RPC and the HTTP GET endpoint.” [P-subs]

因此，下面两种绝对说法都不准确：

- “MCP 的目录变化从来不用订阅”：对新版不成立，客户端要显式发 `subscriptions/listen` 才接收相应变化类型。
- “既然协议要 listen，用户就必须点 TC 的启动监听才能用工具”：把客户端协议动作、用户交互和普通工具调用混在了一起；规范并未要求这种 UI 绑定，工具消息流也将其分开。[P-tools]、[P-subs]

Claude Code 当前 MCP 文档明确存在 v1／v2 两种 runtime，v2 会探测对端是否支持新版，其他服务按旧版连接；版本和 feature flag 还会影响选择。**不能仅凭“使用 Claude Code”就断言所有连接均采用 `2026-07-28`，也不能把最新规范直接套到旧服务器。**[C-runtime]、[P-versions]

### 4.3 HTTP／SSE 底层流不等于 TC 可选的长期观察作业

| 层次 | 准确含义 | 用户应如何理解 |
| --- | --- | --- |
| transport 中的请求响应 | Streamable HTTP 的一次 POST 可以返回 JSON，也可以返回该请求的 SSE 流。`tools/call` 的结果／进度可以随该流返回。 | “界面正在接收结果”不等于另建了后台观察任务。[P-http] |
| 旧版额外收消息的通道 | `2025-11-25` Streamable HTTP 允许客户端额外 GET 打开 SSE；服务也可返回 405 表示不提供该通道。更早的 HTTP+SSE transport 又有自己的连接机制。 | “用了 SSE”本身不足以判断是否启用了某种目录或 URI 订阅。[L-http]、[P-http] |
| 新版协议变化订阅 | `subscriptions/listen` 是长期请求；HTTP 下其 POST 响应是承载已选择变化类型的 SSE 流；stdio 下在共享标准输出通道上按订阅 ID 分流。 | 这是客户端为获得变化通知执行的协议动作；可以由产品自动维护。[P-subs]、[P-http]、[P-stdio]、[C-updates] |
| TC 的长期变化监听作业 | **TC 建议／产品定义**：若 TC 暴露跨页面存活、有期限、可停止、可查看运行状态的观察作业，这包含宿主管理的生命周期、身份、资源配额等额外语义。 | 作为高级可选能力单独说明，不能把某条 SSE 流或一次协议订阅等同于 TC 已提供这些保证。 |

还需区分两种“推送”：标准 `list_changed`／`resources/updated` 用于变化告知；Claude Code **Channels** 则明确允许外部事件进入会话，需要 `claude/channel` 能力和启动时 `--channels` opt-in，且文档另列新版协议下的兼容限制。不能把 Channels 的启用步骤推广为所有 MCP 工具的使用步骤，也不能因研究目录通知就断言产品完全不支持主动事件。[C-channels]

## 5. VS Code／Cursor 的补充事实

| 产品与范围 | 查看／管理入口 | 会话内使用 | 对 TC 可借鉴的事实与限制 |
| --- | --- | --- | --- |
| VS Code，当前 Copilot 路径 | Command Palette → `Chat: Open Customizations` → `MCP Servers`；`MCP: Add Server` 提供向导；`MCP: List Servers` 提供服务操作。工具在 Customizations 的 `Tools` 中管理。 | 自然语言触发相关工具；输入 `#` 浏览／引用工具。客户端可在提交消息时启动服务发现工具，也提供 Start／Stop 等管理动作。 | 文档明确 Stop 只结束当前运行，后续请求仍可能启动；不等同永久停用。不能把旧 Local harness 的 `Configure Tools` 界面无条件说成当前所有会话入口。[V-mcp]、[V-manage]、[V-tools] |
| VS Code Skills | `Chat: Open Customizations` → `Skills`；输入 `/` 列出技能和 prompts。 | 描述匹配时可自动加载，也可显式选择技能并带任务文本；文档提供调用控制字段。 | 页面说明这些控制默认针对 Copilot，其他 harness 的支持位置和可选字段可不同；不能仅因都叫 Agent Skills 就假设设置完全一致。[V-skills] |
| Cursor MCP | 当前文档入口为侧栏 `Customize`，或配置 `mcp.json`；可按服务启用／停用。 | Agent 根据相关性自动使用 `Available Tools` 中的工具，也可在请求中点名工具／任务；调用确认另有设置。 | 官网传输表将 stdio 写为本地、Cursor 管理；HTTP／SSE 写为可部署服务、面向多用户。它描述 Cursor 的产品模式，不是 MCP 禁止服务器部署 stdio 的规范限制。[R-mcp]、[P-stdio] |
| Cursor Skills | `Customize` → `Skills`；聊天中输入 `/` 搜索技能。 | 启动时发现技能，Agent 按上下文选择；也可手动选用。当前文档还区分单条消息附加与作为 Custom Mode 在整段会话使用。 | 不应将 Cursor 的单条附加语义照搬成 Claude Code 的正文生命周期，也不能把它自动当作 TC 的语义。[R-skills]、[C-skill-lifecycle] |

**未描述的边界**：本次读取的 Cursor MCP 页没有给出与 Claude Code `/mcp` 相同的聊天命令，也没有具体说明它如何在两代 MCP 协议下维护目录变化流。本文只记录已核实的 `Customize` 和会话工具行为，**不据此判断 Cursor 不支持其他命令或不处理通知**。[R-mcp]

## 6. 个人 CLI 与 TC 多用户服务器的边界

### 6.1 可确认的执行环境事实

| 情境 | 有来源支持的事实 | 对 TC 的含义，属部署推论／建议 |
| --- | --- | --- |
| 个人本地 CLI 的 stdio | MCP 客户端启动服务子进程；Claude Code 称其运行在使用者机器上。 | 用户向个人 CLI 添加 `npx`／`uvx` 时，程序、权限和路径跟随 CLI 所在环境。[P-stdio]、[C-stdio] |
| SSH／容器／远程 harness | VS Code 明确要求在 harness 所在 host 配置本机 MCP、安装 stdio runtime、提供凭据；本地客户端个人配置不会自动转发到远端。 | 不能用“用户电脑已装 Node／uv”替代服务器依赖检查，不能假设浏览器访问者的文件和 CLI 环境自动可用。[V-remote] |
| HTTP MCP | 标准中的 HTTP 服务为可处理多个客户端连接的独立进程；客户端用 URL 访问。 | 远程服务拥有自己的部署位置。配置保存在 TC 上不等于 MCP 服务随之迁移到 TC 主机。[P-http]、[V-remote] |
| 分享连接定义 | Claude Code project scope 共享配置；Cursor 明确将团队分发、安装／启用和 allowlist 区分。 | 分享地址／启动描述、准入批准、当前智能体选用、本人 OAuth、工具调用权限需要分别表达。[C-scopes]、[R-mcp] |
| 云端技能 | Claude Code 说明本机 `~/.claude/skills/` 不自动供云会话读取；Cursor 也区分本机技能、受控同步和项目／团队发布。 | 浏览器里可见“个人技能”不能暗示服务器已经拥有用户电脑上的全部技能目录、脚本或依赖。[C-skill-locations]、[R-skills] |

**TC 建议：若 MCP 客户端运行在 TC 部署服务器，stdio 文案应写“服务器本地服务”，并显示实际执行环境。** 浏览器上的“本机”容易被理解为访问者的电脑；只有明确实现本地代理等能力后，才能承诺访问用户电脑上的程序或文件。该结论来自 stdio 的执行模型，不是本次对 TC 代码或部署状态的认证。[P-stdio]

多人环境的易用性建议是：普通用户选择管理员提供的服务程序／启动配置，再填写该服务允许的参数并完成本人授权；管理员负责程序依赖、运行身份、目录／网络边界和配额。若允许自由输入 `command`／`args`，这代表在运行端执行程序的能力，不能仅按“给个人 CLI 增加一个服务”的交互照搬。**这是 TC 的产品与部署建议；MCP 规范不规定 TC 必须采用哪种模板或审批流程。**

### 6.2 明确留给本地审查与产品决策的问题

| 问题 | 本研究的状态 |
| --- | --- |
| TC 是否已支持 `/mcp`、`/skills`、`/skill-name`、`#tool`、`@resource` 的输入解析？ | **未确认**；本次只核实上游入口，不将其宣称为 TC 已实现。 |
| TC 当前“启动监听”是否确实阻断工具调用，还是仅布局造成误解？ | **未确认**；需主线程审查本地调用链和界面，不能凭上游文档定案。 |
| TC 当前 stdio 的进程运行位置、复用范围、身份隔离及可填参数范围？ | **未确认**；应由本地源码和运行证据说明。 |
| 能否让新工具自动启用、凭旧批准运行变更后的定义？ | **TC 策略决策**；上游的自动刷新不为 TC 授权，更不要求继承旧批准。 |
| Claude Code 是否为所有资源提供与 TC 同形的独立长期观察管理页？ | **所查产品页未描述这种同形管理页**；只明确了资源引用、目录更新和通知流行为，不推出产品无相关能力。 |
| 哪些 MCP／Skill 功能已在本机 CLI 或真实服务跑通？ | **本次未验证**；没有运行任何用户私人 CLI 或服务。 |

## 7. 给 TC 日常界面简化的建议

本节全部是**TC 建议**，不表示已有实现。依据是官方产品将“查看当前可用能力、自然语言使用、显式选用、管理配置”分别提供入口，以及 MCP 规范不限定具体 UI。[C-commands]、[P-tools]、[P-prompts]、[P-resources]、[V-mcp]、[R-mcp]

1. **在聊天输入区提供一个“工具与技能”入口。** MCP 按服务列出当前可用工具数、简短用途和状态；Skills 列名称、用途、来源和调用方式。日常入口优先回答“本会话能用什么”，详细参数、认证配置和部署管理放到进一步操作中。
2. **先展示状态，再给一个对应动作。** 例如“需要登录 → 登录服务”“已取得 8 个工具，允许当前智能体使用 0 个 → 选择可用工具”“连接失败 → 查看原因／重试”。“已保存”“已连接”“当前可用”“本次调用成功”分别成立，不将它们合成一个含义不明的成功标记。
3. **自动选择与显式选用并存。** 默认让模型使用已允许且相关的工具／技能；技能提供“使用此技能”，工具提供“在请求中指定此工具”。若提供直接填写参数执行的独立表单，应明确这是另一路执行动作。只有实现并验证输入解析后，才对用户承诺 `/skill-name` 等命令。
4. **正常接入流程不加入“启动长期监听”必做步骤。** 推荐“添加连接 → 按需授权 → 检查并取得工具 → 选择允许使用的工具及目标智能体 → 发起实际任务”。这些步骤可按已有信息合并自动完成；不要求用户每次聊天重复执行，也不增加所有服务必填的模板或手写用途说明。
5. **将可选观察放到高级区。** 可用名称“自动关注服务变化（可选）”，说明用于更新目录／已选资源的变化状态，并显示期限和停止结果。客户端内部协议流由运行层管理；若 TC 额外提供长期观察作业，单独展示其生命周期。监听停止本身不应让普通调用变成“未完成配置”；目录过期、认证失效或工具定义变更仍需各自处理。
6. **stdio 单独解释运行位置。** 先让用户选“远程服务地址”或“服务器本地服务”；仅在后者展示启动程序／允许参数和管理员处理入口。不要让远程 HTTP 用户先接触 `npx`、容器模板或运行时安装。
7. **保留清晰的调用记录。** 在对话中让用户看到实际用了哪个服务／工具／技能、是否待确认、是否成功。选择某能力、加载技能、运行工具和得到业务结果应有不同反馈。停止自动选择或隐藏技能时，也不承诺擦除已经进入本会话的指导内容。

## 8. 来源与本次验证范围

本次直接在线读取下列官方正文；Claude／MCP 主要读取官网 Markdown 版本，VS Code 使用官网正文及其 Markdown 链接，Cursor 读取官网页面正文。旧 Claude URL、旧 VS Code 文档路径等重定向以实际当前页面为准。Git 服务 README 是官方仓库的浮动 `main`，只用于核实 `uvx` 启动程序和参数，不归属到某个未经核对的发行版本。

本次没有启动 Claude／Cursor／VS Code，没有执行示例命令、安装包、读取个人 MCP 配置／凭据、连接真实 MCP、运行 TC 或进行浏览器验收。因此结论属于**官方产品／协议事实研究及标明的产品建议**，不属于 TC 运行证据。研究只新增本文，不提交或推送。

### Claude Code 官方

- [MCP quickstart][C-quick]：添加、验证、使用、stdio 示例和配置重读。
- [MCP reference][C-mcp]：连接管理、传输、认证、目录更新、资源、提示和工具搜索。
- [Skills][C-skills]：技能结构、发现、调用控制、运行中更新和正文生命周期。
- [Commands][C-commands]：当前 `/mcp`、`/skills`、`/reload-skills` 等准确入口。

### MCP 官方规范与示例

- [latest 入口][P-latest]、[2026-07-28 变更记录][P-changes]、[版本兼容][P-versions]。
- [当前 Tools][P-tools]、[Resources][P-resources]、[Prompts][P-prompts]、[Subscriptions][P-subs]、[stdio][P-stdio]、[Streamable HTTP][P-http]。
- [2025-11-25 Tools][L-tools]、[Resources][L-resources]、[Prompts][L-prompts]、[Schema][L-schema]、[Transports][L-http]。
- [MCP 官方 Git server README][S-git]：`uvx` 与 `--repository`。

### 补充产品官方

- [VS Code：添加与使用 MCP][V-mcp]、[管理 MCP][V-manage]、[使用工具][V-tools]、[Skills][V-skills]。
- [Cursor：MCP][R-mcp]、[Skills][R-skills]。

[C-quick]: https://code.claude.com/docs/en/mcp-quickstart
[C-mcp]: https://code.claude.com/docs/en/mcp
[C-status]: https://code.claude.com/docs/en/mcp#server-status
[C-tools]: https://code.claude.com/docs/en/mcp#tool-availability
[C-stdio]: https://code.claude.com/docs/en/mcp#add-a-server-from-an-npx-uvx-or-binary-command
[C-scopes]: https://code.claude.com/docs/en/mcp#mcp-installation-scopes
[C-auth]: https://code.claude.com/docs/en/mcp#authenticate-with-remote-mcp-servers
[C-runtime]: https://code.claude.com/docs/en/mcp#mcp-client-runtimes
[C-updates]: https://code.claude.com/docs/en/mcp#dynamic-tool-updates
[C-channels]: https://code.claude.com/docs/en/mcp#push-messages-with-channels
[C-search]: https://code.claude.com/docs/en/mcp#scale-with-mcp-tool-search
[C-resources]: https://code.claude.com/docs/en/mcp#use-mcp-resources
[C-prompts]: https://code.claude.com/docs/en/mcp#use-mcp-prompts-as-commands
[C-skills]: https://code.claude.com/docs/en/skills
[C-skill-invoke]: https://code.claude.com/docs/en/skills#control-who-invokes-a-skill
[C-skill-names]: https://code.claude.com/docs/en/skills#how-a-skill-gets-its-command-name
[C-skill-live]: https://code.claude.com/docs/en/skills#live-change-detection
[C-skill-controls]: https://code.claude.com/docs/en/skills#override-skill-visibility-from-settings
[C-skill-lifecycle]: https://code.claude.com/docs/en/skills#skill-content-lifecycle
[C-skill-locations]: https://code.claude.com/docs/en/skills#skills-in-cowork-and-cloud-sessions
[C-commands]: https://code.claude.com/docs/en/commands#all-commands
[P-latest]: https://modelcontextprotocol.io/specification/latest
[P-changes]: https://modelcontextprotocol.io/specification/2026-07-28/changelog
[P-versions]: https://modelcontextprotocol.io/specification/2026-07-28/basic/versioning
[P-tools]: https://modelcontextprotocol.io/specification/2026-07-28/server/tools
[P-resources]: https://modelcontextprotocol.io/specification/2026-07-28/server/resources
[P-prompts]: https://modelcontextprotocol.io/specification/2026-07-28/server/prompts
[P-subs]: https://modelcontextprotocol.io/specification/2026-07-28/basic/patterns/subscriptions
[P-stdio]: https://modelcontextprotocol.io/specification/2026-07-28/basic/transports/stdio
[P-http]: https://modelcontextprotocol.io/specification/2026-07-28/basic/transports/streamable-http
[L-tools]: https://modelcontextprotocol.io/specification/2025-11-25/server/tools
[L-resources]: https://modelcontextprotocol.io/specification/2025-11-25/server/resources
[L-prompts]: https://modelcontextprotocol.io/specification/2025-11-25/server/prompts
[L-schema]: https://modelcontextprotocol.io/specification/2025-11-25/schema#unsubscriberequest
[L-http]: https://modelcontextprotocol.io/specification/2025-11-25/basic/transports
[S-git]: https://github.com/modelcontextprotocol/servers/blob/main/src/git/README.md
[V-mcp]: https://code.visualstudio.com/docs/agent-customization/mcp-servers
[V-manage]: https://code.visualstudio.com/docs/agents/run/manage-mcp-servers
[V-remote]: https://code.visualstudio.com/docs/agents/run/manage-mcp-servers#_remote-workspaces-and-dev-containers
[V-tools]: https://code.visualstudio.com/docs/agents/run/tools
[V-skills]: https://code.visualstudio.com/docs/agent-customization/agent-skills
[R-mcp]: https://cursor.com/docs/mcp
[R-skills]: https://cursor.com/docs/skills
