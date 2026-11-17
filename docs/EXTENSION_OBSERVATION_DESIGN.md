# E25：MCP 订阅、进度与目录变化接入设计

状态：**E25 本机限定实现已验收；第 9–10 节保留研究、复现与修复前后快照，最终结果见 10.5 及实施记录。当前 E26 已接入容量控制，记账版本为 1.5，不能把历史 1.4 行当作当前源码值**。日期：2026-11-13（Asia/Shanghai）。
固定官方基线：`mcp==2.3.0` / `mcp-types==2.3.0`，commit **`2118f14f8a19bc158d8a1cf90af58d85d187f849`**。[官方 tag][sdk-tag]
范围：官方文档、安装 SDK 的公开接口与实现、临时合成 TCP 探针；第 9 节追加当前实现只读复核。只维护本文件，不改产品代码、测试或 E24 文档。
后续容量、短租约和 OAuth 初始化心跳修复见 [E26 设计](EXTENSION_ADMISSION_DESIGN.md)；当前证据与 Docker 只读失败见 [实施记录](EXTENSION_IMPLEMENTATION.md)。下文研究阶段的“执行中/未结束”只描述记录时点。

## 1. 可直接采用的结论

1. **现代使用 `Client.listen()`，legacy 使用 `subscribe_resource()` 和 `message_handler`。** 按实际 `client.protocol_version` 分流；`subscriptions/listen` 是一个长期请求，其 response stream 承载事件，不是另一个后台消息队列。现代已移除 `resources/subscribe` / `unsubscribe`。[现代接口][client-listen]、[年代边界][doc-era]
2. **订阅事件只提示失效。** tools/resources/prompts 目录变化先置 stale；URI 更新只使已批准资源缓存失效。自动刷新快照不等于自动启用新工具、更新批准摘要或继续已失效的 E24 调用。事件不提供业务结果或新权限。[事件语义][doc-client]、[事件词汇][events]
3. **SDK 不自动重新 listen，也不回放漏失事件。** graceful end 与 `SubscriptionLost` 都要进入失联/待重建状态；仅重建观察连接和读取快照，不重放工具调用。legacy Streamable HTTP 的底层 GET 自动重连没有公开的逐次 reconnect callback，不能以未报错声称全程连续观察。[结束语义][doc-end]、[legacy GET 实现][http-get]
4. **进度按单次请求注册。** 工具直接 `client.session.call_tool(..., progress_callback=...)`；resource/prompt 便捷方法没有此参数，可用公开 `session.send_request()` 加公开类型和 `TypeAdapter`，仍由 TC 驱动 E24 每轮续传。不要回到高层 Client 自动输入循环。[session 公开请求][session-send]、[工具][session-tool]、[resource][session-resource]、[prompt][session-prompt]
5. **进度不是终态，也不是心跳。** 真实 TCP 中 callback 可晚于结果完成；以 owner/run/invocation/leg generation 和终态 CAS 拦截迟到写入。SDK 不给 TC 持久任务、租约或跨 worker 恢复保证。[进度时序][doc-progress]、[分派实现][dispatcher-progress]

## 2. 固定来源、安装路径与证据边界

本地 Python **3.13.2**，`mcp` / `mcp-types` **2.3.0**，AnyIO **4.16.0**，httpx2 **2.16.0**；未安装或改变依赖。
SDK 路径：`/Users/wifibaby4u/IdeaProjects/tim/.venv/lib/python3.13/site-packages/mcp/`；类型位于同级 `mcp_types/`。
20 个相关文档/源文件均按固定官方 Git tree 中的 blob SHA 校验；安装源与相应固定 blob 匹配。没有使用浮动 main 或 Context7 的未固定结果。
首次 raw 文档下载有 `IncompleteRead`，改用固定 Git blob API 补齐并验证，未把不完整正文作为证据。

临时材料目录：`/tmp/tc-e25-observation-20261113-101pme1n/`，约 **0.87 MiB**；`sources.json` 保存固定文件 URL、blob SHA 和核对方式，`official/` 为已读正文，`probe.py` / `results.json` 为合成 TCP 探针。
没有访问真实 BOT/config/Token/用户存储，没有启动 Docker。临时目录可能被系统删除，本文件保留核心事实和结果。

## 3. 订阅公开 API 与两代通知

### 3.1 现代：进入即等待 ACK；先订阅，再取快照

```python
from mcp.client.subscriptions import (
    ListenNotSupportedError, SubscriptionLost,
    ToolsListChanged, ResourcesListChanged, PromptsListChanged, ResourceUpdated,
)

# client 已进入上下文，且实际协商为 2026-07-28。
async with client.listen(
    tools_list_changed=True,
    resources_list_changed=True,
    prompts_list_changed=True,
    resource_subscriptions=["synthetic://e25/report"],
) as sub:
    # ACK 可能只兑现请求的一部分；逐项记录 sub.honored。
    honored = sub.honored
    # 在此启动短小的消费任务，再读取初始快照；快照提交须比较失效代数。
    async for event in sub:
        # TC 接缝：只更新有界失效状态；不在这里调用工具或授予权限。
        if isinstance(event, ToolsListChanged):
            pass  # mark_tools_stale()
        elif isinstance(event, ResourcesListChanged):
            pass  # mark_resources_and_templates_stale()
        elif isinstance(event, PromptsListChanged):
            pass  # mark_prompts_stale()
        elif isinstance(event, ResourceUpdated):
            pass  # invalidate_approved_resource(event.uri)
```

这是公开 API 骨架，`mark_*` 是拟议 TC 接缝，不是 SDK 方法。`Client.listen()` 自身**没有** `on_event=` 参数；需要自定义迭代前 barrier 时，公开低层入口为 `mcp.client.subscriptions.listen(client.session, ..., on_event=async_handler)`，不要修改私有 route/dispatcher。[Client 包装][client-listen]、[公开底层 listen][listen-driver]

- `sub.subscription_id` 是本次 listen 请求 JSON-RPC id；`sub.honored` 是 `SubscriptionFilter`，属性为 `tools_list_changed` / `prompts_list_changed` / `resources_list_changed` / `resource_subscriptions`。现代能力仍使用相应 `list_changed` / `resources.subscribe` 信号，不能只看能力就假设请求的每项都被兑现；ACK 和拒绝结果才是本次流的事实。[能力生成][server-capabilities]、[类型][subscription-types]
- 进入 context 等待 ACK，受 session read timeout 限制；ACK 后 driver 不设置整个 listen 请求的结果超时。退出 context 或取消拥有它的任务即结束订阅，无现代 `unsubscribe()`。所有 enter/exit 保持同一 owner 任务，消费子任务先停止再退出 context。[driver 生命周期][listen-driver]、[官方取消说明][doc-client-lifecycle]
- 四种事件是可合并的 level trigger。SDK 合并积压的相同事件，最多 1024 个未消费不同事件，超限为 `SubscriptionLost`；不是逐次变更审计日志。默认服务端 bus 精确匹配 URI，但协议允许报告子资源；客户端只要有兑现的资源订阅就可接收不同 URI，TC 不应无条件读取任意 `event.uri`。[客户端队列][listen-route]、[URI 边界][doc-server-filter]

现代 wire 示例（camelCase；Python 属性为 snake_case）：

```json
{"jsonrpc":"2.0","id":"listen-1","method":"subscriptions/listen","params":{"notifications":{"toolsListChanged":true,"resourceSubscriptions":["synthetic://e25/report"]}}}
{"jsonrpc":"2.0","method":"notifications/subscriptions/acknowledged","params":{"notifications":{"toolsListChanged":true,"resourceSubscriptions":["synthetic://e25/report"]},"_meta":{"io.modelcontextprotocol/subscriptionId":"listen-1"}}}
{"jsonrpc":"2.0","method":"notifications/tools/list_changed","params":{"_meta":{"io.modelcontextprotocol/subscriptionId":"listen-1"}}}
{"jsonrpc":"2.0","method":"notifications/resources/updated","params":{"uri":"synthetic://e25/report","_meta":{"io.modelcontextprotocol/subscriptionId":"listen-1"}}}
```

最终 JSON-RPC result 表示 graceful close，`_meta` 同样携带 subscriptionId。ID 只作该 SDK session 内分流，不能作 TC 身份、owner、run 或授权凭证。[固定类型][subscription-types]、[官方 wire 示例][doc-server-wire]

### 3.2 legacy：连接通知与逐 URI subscribe

```python
from mcp import Client, types

async def messages(message):
    if isinstance(message, Exception):
        return  # mark_observation_uncertain(); 不保留原始异常正文
    if isinstance(message, types.ToolListChangedNotification):
        pass  # mark_tools_stale()
    elif isinstance(message, types.ResourceListChangedNotification):
        pass  # mark_resources_and_templates_stale()
    elif isinstance(message, types.PromptListChangedNotification):
        pass  # mark_prompts_stale()
    elif isinstance(message, types.ResourceUpdatedNotification):
        pass  # invalidate_approved_resource(message.params.uri)

# transport 必须保留 TC 现有网络/stdio/凭据限制。
async with Client(transport, mode="legacy", cache=None, message_handler=messages) as client:
    await client.subscribe_resource("synthetic://e25/report")
    try:
        ...  # owner 等待停止、撤权或期限
    finally:
        # 实际实现用有界、shielded best effort；失败后仍必须关闭整个 client。
        await client.unsubscribe_resource("synthetic://e25/report")
```

`subscribe_resource()` / `unsubscribe_resource()` 在 2.3.0 会发弃用警告，仍是 legacy 的公开接口；现代调用返回 method not found（探针验证）。legacy 调 `listen()` 会在本地抛 `ListenNotSupportedError`。[年代边界][doc-era]
目录变化无需另一个 legacy list-subscribe 方法；看 `server_capabilities.tools/prompts/resources.list_changed`，资源更新另看 `resources.subscribe`。支持标志不是送达/不断线保证。[能力生成][server-capabilities]

| 信息 | 现代 listen | legacy message_handler |
|---|---|---|
| 工具目录 | `ToolsListChanged()` | `ToolListChangedNotification`，method=`notifications/tools/list_changed` |
| 提示目录 | `PromptsListChanged()` | `PromptListChangedNotification`，method=`notifications/prompts/list_changed` |
| 资源目录 | `ResourcesListChanged()` | `ResourceListChangedNotification`，method=`notifications/resources/list_changed` |
| 单个资源 | `ResourceUpdated(uri)` | `ResourceUpdatedNotification.params.uri`，method=`notifications/resources/updated` |
| ACK | `sub.honored`；活跃流 ACK 不进入 message_handler | 无 listen ACK；subscribe 返回 `EmptyResult` |
| 取消通知 | SDK 内部处理，不进入 message_handler | 同左；不能依赖 handler 收到 cancelled 来完成本地清理 |

现代变化通知**也会 tee 到 `message_handler`**，ACK 被活跃 listen route 消费；同时使用两个入口会重复处理变化。建议现代以迭代器为变化入口，message_handler 只收 transport faults/其他必要通知；legacy 以 message_handler 为变化入口。幂等的 stale 更新仍需 generation 防旧 owner 覆盖。[session 分流/tee][session-notify]、[IncomingMessage 契约][session-message]

合成服务端注意：`Context.notify_*()` 发布现代 bus，不替代 legacy `ctx.session.send_tool_list_changed()` / `send_resource_list_changed()` / `send_prompt_list_changed()` / `send_resource_updated(uri)`；这些旧 push 在现代会被丢弃。`MCPServer` 默认提供现代 listen，不自动为测试实现 legacy subscribe 业务；真实 legacy 订阅用低层 `Server(on_subscribe_resource=..., on_unsubscribe_resource=...)`。[迁移边界][doc-push]、[server 构造][server-hooks]

## 4. 失联、重连与 owner/租约设计

**固定 SDK 事实：**

- graceful 结束表现为迭代终止；异常 EOF/transport 失败在 ACK 后表现为 `SubscriptionLost`。ACK 前还可能有 `MCPError`、`TimeoutError` 或版本不支持。未 ACK 就收到完整最终 result 可打开为“已正常关闭”的空订阅；不能只因 context enter 返回就记录持续在线。[driver][listen-driver]
- `listen()` 不自动重订阅，事件不回放；关闭与丢失都需要先退避，再显式 listen、检查 honored、重拉所依赖快照。[官方恢复要求][doc-end]
- legacy Streamable HTTP 的 standalone GET 会自行带 Last-Event-ID 重连，异常只在实现内部记录；没有公开的逐次 reconnect/GET 已耗尽 callback。`message_handler(Exception)` 是传输异常入口，**不是完整重连审计**。legacy SSE transport 的 reader 结束会退出/报错，也没有同名 listen 恢复契约。[GET 实现][http-get]、[session exception][session-notify]、[legacy SSE][sse-client]
- `ClientMessageMetadata(resumption_token=..., on_resumption_token_update=...)` 经 `session.send_request(metadata=...)` 可用于旧 Streamable HTTP 单请求恢复；这不是 modern listen 事件游标。固定文档/CallOptions 明确现代移除 SSE replay。底层 HTTP reader 仍有收到 `id:` 后尝试 GET resume 的通用实现，不能由此声称现代供应商支持重放；TC 不给现代 listen 注入 resumption hints，失联后 refetch。[CallOptions][call-options]、[HTTP 断流实现][http-eof]
- 无事件可能只表示无变化；SDK 不提供观察心跳 SLA。不能用“多久没通知”断言连接已死，也不能把 HTTP 200/最后一次 ACK 当作租约持续有效。

**拟议 TC 执行方案（不是 SDK 保证）：**

1. SQLite 持久 observation 意图：完整 `issuer/tenant/subject`、root run/BOT、实际 target BOT/绑定、connection/config/template version、批准资源选择、owner lease id+generation、state、expires_at、last_ack_at、last_snapshot_at、stale generation。subscriptionId/SDK 活对象留 owner 内存。
2. 每个完整身份+连接+观察用途只由一个 owner 持有流；其他 API worker 可读取状态/设置取消，不接管旧 SDK 对象。新 owner 领取新 generation、建新连接/订阅、重新取快照，旧 owner 的进度/失效写入通过 CAS 拒绝。owner 消失为 interrupted/uncertain，不称可恢复旧流。
3. 观察租约与短调用/OAuth 刷新租约分开；不要让无限 listen 永久占住一次调用槽或 OAuth 锁。owner 周期续租并检查取消、连接/模板启停、凭据版本和实际 BOT 绑定；续租失败即取消流、关闭 client，不能等待下一条事件才撤权。安全 Token 获取/合法刷新后建立当前 owner 基线，仍拒绝外部断开/换凭据。
4. 状态区分 starting/live/uncertain/backoff/stopped/interrupted/unsupported；live 要求 ACK 兑现必需过滤项且当前 generation/租约有效。`last_ack` 与本地 owner heartbeat 分别展示；没有远端通知不更新“远端健康”。legacy 标明 best-effort，定时安全目录重拉或有限观察会话轮换补足不可观测的 GET 重连窗口。
5. graceful/lost 均先把依赖目录/资源置 uncertain/stale；有界指数退避后重建只读观察。不要捕获所有业务错误后无限重连：版本不支持、权限拒绝/换凭据、配置漂移需停止或重新授权。重连预算/最多活跃观察数/流寿命由产品明确设置；连接空闲 read timeout 与总观察期限分开。
6. finally 先结束消费任务，再退出 listen；legacy unsubscribe 给短 deadline 并 shield，失败仍关闭 transport；SSE 的后台 `post_writer` 可能在 enqueue 后随 client context 关闭，因此 unsubscribe 是 best effort，关闭会话、取消观察和释放 lease 才是最终清理边界。cleanup guard 要保持到 client context 关闭，同时仍保留同源、资产版本和网络策略检查；清理写库失败也不能继续远端观察，可由后续到期回收状态，但不能声称物理 diskfull 下一定已删库记录。

无需 Redis：SQLite 足够协调本机多个 API worker 的意图、租约与失效代数。远端官方服务默认 `InMemorySubscriptionBus` 属**远端单进程**；远端多副本可能漏送，TC 的 SQLite/重连不能修复该供应商 bus。官方 Redis bus 是 server 示例，不构成 TC client 的 Redis 依赖。[远端部署边界][doc-server-scale]

## 5. 目录失效、快照竞态与授权

所有事件只在固定 owner/scope/connection/generation 下解释；上游 `_meta`、URI、progressToken 不提供 TC 身份。

- tools/list_changed：原子增加 `catalog_invalidation_generation`、置 tools stale。目录同步只更新候选定义；新工具默认未授权，变更摘要不继承旧批准。下一次发包/每次 E24 续传继续检查 policy、批准 digest、当前定义和 guard；不能让同步自动改 `schema_digest` 来通过复核。
- resources/list_changed：使资源目录及 templates 失效，避免仅清静态 URI 而保留旧模板；prompts/list_changed 对应提示目录。resource updated 只失效已有批准目标/可接受子资源范围的缓存，不将事件 URI 作为任意 HTTP URL 代抓或直接加入目录。
- 在 modern ACK 后启动消费任务再取初始快照；读取开始时捕获 generation，提交快照时 CAS generation/asset/credential/owner。读取期间到达变化事件不得被较晚的旧快照清掉。legacy 无 ACK 的列表变化监听也用同一代数，定时重拉解决断线缺口。
- 多个相同变化合并为一次 stale 写入/待刷新工作，不为每条通知创建无限 jobs/audits。失联同样增加代数，不能重连后沿用“上次已同步”冒充新鲜。
- `Client(cache=None)` 只关闭 SDK response cache，并不使 TC SQLite 目录自动失效。Client.listen 内置 eviction 也只覆盖 SDK cache，不能替代 TC 的授权/失效事务。[Client cache barrier][client-listen]

这些是产品设计要求；本研究没有修改 TC schema、runtime、授权端点或测试。

## 6. Tools / Resources / Prompts 的进度接口

### 6.1 工具：保留 E24 单轮 API

```python
async def on_progress(progress: float, total: float | None, message: str | None) -> None:
    # TC 接缝：检查 owner/invocation/leg 仍活跃，有限数值与文本限长；只入有界队列。
    pass

result = await client.session.call_tool(
    tool_name, arguments,
    read_timeout_seconds=leg_timeout,
    progress_callback=on_progress,
    input_responses=responses, request_state=state,
    allow_input_required=True,
)
```

每轮注册自己的 closure（固定 invocation + leg generation），仍在发送前经过 E24 verifier。进度不自动完成 `InputRequiredResult`、不延长人工等待 TTL、不授予 form/roots/sampling 能力。[工具公开签名][session-tool]

### 6.2 资源/提示：公开 send_request，显式 result union

以下调用形态已分别在 modern/legacy TCP 探针成功，未访问 SDK 私有适配器：

```python
from mcp import types
from pydantic import TypeAdapter

READ_RESULT = TypeAdapter(types.ReadResourceResult | types.InputRequiredResult)
PROMPT_RESULT = TypeAdapter(types.GetPromptResult | types.InputRequiredResult)

resource_result = await client.session.send_request(
    types.ReadResourceRequest(params=types.ReadResourceRequestParams(
        uri=uri, input_responses=responses, request_state=state,
    )),
    READ_RESULT,
    request_read_timeout_seconds=leg_timeout,
    progress_callback=on_progress,
)
prompt_result = await client.session.send_request(
    types.GetPromptRequest(params=types.GetPromptRequestParams(
        name=prompt_name, arguments=prompt_arguments,
        input_responses=responses, request_state=state,
    )),
    PROMPT_RESULT,
    request_read_timeout_seconds=leg_timeout,
    progress_callback=on_progress,
)
```

`send_request()` 完成 SDK 元数据/header stamping、协议结果验证和超时/回调绑定；union 返回 `InputRequiredResult` 时仍交 TC E24 `interaction.drive()` 处理，发送下一轮前同样复核目录/guard。这里没有 `allow_input_required` 参数：该标志属于便捷方法，公开 union adapter 已明确允许返回输入结果。[send_request 实现][session-send]
便捷 `Client.read_resource/get_prompt` 自动驱动输入，`ClientSession.read_resource/get_prompt` 虽允许显式输入但没有 `progress_callback`；不要凭工具签名给这些方法传不存在的关键字。[resource][session-resource]、[prompt][session-prompt]

### 6.3 wire、时序与进度限制

```json
{"method":"tools/call","params":{"name":"probe","_meta":{"progressToken":7}}}
{"method":"notifications/progress","params":{"progressToken":7,"progress":1,"total":2,"message":"synthetic-start"}}
```

- `ProgressFnT` 为 `async (progress: float, total: float | None, message: str | None) -> None`，按单请求传入，不是 Client 构造参数；通知结构为 `ProgressNotification.params.progress_token/progress/total/message`。现代只保留 server→client progress，旧 client→server progress 不是 E25 新实现目标。[callback 类型][progress-type]、[wire 类型][progress-types]、[方向边界][doc-progress-era]
- JSONRPCDispatcher 在 opt-in 时自动把请求 id 写成 progressToken，回调只关联仍 pending 的请求；外来 token 不调用该请求 callback。但 progress 通知仍可进入 message_handler，不能再把其中任意 token 挂到当前 run。[token 生成][dispatcher-send]、[关联与 tee][dispatcher-progress]
- 未 opt-in，官方 `report_progress()` 是 no-op。服务端统一使用 `Context.report_progress()` / `ctx.session.report_progress()`，不要手工按 meta 是否有 token 判断；同进程 DirectDispatcher 无 wire token 仍能回调。[官方报告][doc-progress]、[服务端实现][server-progress]
- 规范要求每次递增，SDK 原始分派并不强制单调或把进度变成百分比。TC 检查有限非负数、有效 total，按 invocation/leg 丢弃重复/倒退/不合法值；total 未知展示活动，不假造百分比。多轮 leg 可从头计数，不能把每轮 100% 当整个 invocation 成功。[规范说明][doc-progress]、[分派实现][dispatcher-progress]
- 真实传输上 callback 单独 task 执行，可能并发/晚于结果；不能在 callback 内等待需要该 callback 完成的主操作，不能依赖顺序完成写库。异常会被 SDK 捕获记录，不能通过 callback raise 实现可靠撤权/取消。真正取消由 owner task/cancel scope，late callback 由本地终态 CAS 丢弃。[callback 屏障][dispatcher-callback]、[官方时序限制][doc-progress]
- 推荐只留最新进度（如每 200ms 合并，单条 message 上限 1 KiB，总队列有界）；message 为不可信远端文本，不进 Agent 历史/审计原文，不当 HTML、不自动发链接或收集凭据。progress 不重置调用硬 deadline/续租，不证明网络/业务成功。上述频率/长度是 TC 建议值，不是 SDK 保证。

## 7. 已运行的真实 TCP 合成探针

执行：`rtk proxy .venv/bin/python /tmp/tc-e25-observation-20261113-101pme1n/probe.py`。
结果：**18 / 18 断言组通过**，本次约 0.82s。纯 SDK + Uvicorn ephemeral loopback TCP + 内存数据，**不 import TC**，没有数据库/OAuth/Token/BOT/用户文件。

| 探针组 | 结果 |
|---|---|
| modern_ack_four_events_and_message_handler_tee | 真实协议 `2026-07-28`；ACK honored；四种 typed events；事件 tee 至 message_handler，ACK 不 tee |
| modern_graceful_close | 公开 `ListenHandler.close()` 后迭代正常结束 |
| modern_abrupt_drop_lost_no_automatic_relisten | 合成 ASGI 发送有效 ACK 后 HTTP EOF、不发 JSON-RPC result；客户端获 SubscriptionLost；未自动发第二次 listen |
| modern_explicit_relisten_refetch_and_exit_cleanup | 显式重开、list_tools、收事件；退出 context 后远端 bus listener 归零 |
| modern_owner_task_cancel_releases_server_listener | 取消 owner 任务后远端 listener 归零 |
| modern_legacy_subscribe_removed / legacy_modern_listen_unsupported | modern subscribe 为 METHOD_NOT_FOUND；legacy listen 为 ListenNotSupportedError |
| auto/legacy × tool/resource/prompt progress（6 组） | 公开 session API 均收两次 progress；callback 刻意等待时请求结果已返回，随后释放并完成回调 |
| auto/legacy × no_progress_optin（2 组） | 无 callback 的调用不收到官方 report_progress 通知 |
| auto/legacy × foreign_progress_token（2 组） | 外来 token 可作为通知被看见，但不进入该调用 progress callback |
| legacy_subscribe_four_notification_types_unsubscribe | 实际 `2025-11-25`；subscribe、四类 legacy wire 通知、unsubscribe 成功 |

合成断流是协议层 EOF，无 socket RST/代理/真实重连网络验收；未测 legacy SSE、stdio、ACK 部分兑现/超时、backlog overflow、慢盘、跨 API worker owner、OAuth 刷新/断开或 TC 权限/目录事务。
SDK-only 探针不累计进 E24 46 项或主线程 E25 产品测试。读取快照与实际目录授权变化、owner CAS、终态进度持久化均尚需产品专项。

## 8. 建议主线程的 TCP 验收顺序

1. 新建或扩充合成 peer：modern `ListenHandler(bus)`；legacy 明确实现 subscribe/unsubscribe，并分别用旧 send helpers 发布；不要把只会 modern bus 的 fixture 当作 legacy 已测。复用 E24 的隔离测试入口与临时 SQLite即可，不使用真实配置。
2. modern ACK/partial-honored、四事件、同事件合并、未知 URI 不自动读、事件 tee 不重复业务处理；通知前后工具策略始终不自动启用。变化与 catalog refresh 并发，验证旧快照不能清掉新 stale generation。
3. graceful/ACK 后 EOF/no-ACK、owner cancel、其他 worker 撤权/凭据更换、owner 租约过期；无重复 listener、无有效僵尸租约。重建后先 ACK 再 snapshot，不重放任何工具。
4. 两代 Tools/Resources/Prompts 的进度正向、无 opt-in、外来 token、倒退/非有限/过长消息、慢 callback 晚于结果；终态后无写回，progress 不延长 hard deadline。
5. E24 多轮/legacy 输入与观察并存：每 leg progress 独立；等待期间目录变更或观察失联置 stale 后，下一次续传仍被 verifier 拦截；legacy refusal 不因新通知重新创建问题。

本批按以上边界交付研究文档；未改产品或其它文件，未提交或推送。

## 9. 初版实现只读复核与 legacy 缺口（2026-11-13 追加）

### 9.1 可直接交给实现的 SDK 结论

- **resource/prompt progress 接法正确。** 当前 `McpRuntime._read.operation()` 使用公开 `session.send_request(request, TypeAdapter(Result | InputRequiredResult), progress_callback=...)`，两代输入仍交 E24 显式驱动，不依赖 SDK 私有 dispatcher。注意该方法未传 `request_read_timeout_seconds` 时使用 session 默认 `config.call_timeout`；外层 180s 并不扩大内层时限。legacy elicitation 等待仍在原请求内，应按既有交互预算显式选择 leg timeout。此超时点为静态结论，未另跑慢人工等待产品验收。[请求超时/union 实现][session-send]
- **legacy 能力必须按实际声明判断。** 默认 `NotificationOptions()` 的三个列表变化标志均 false，资源 `subscribe` 则取决于 subscribe handler；modern 的能力由 listen handler 推导。`_connection()` 的两代能力分流成立，不能为了让 fixture 通过而把未声明能力一律当 true。需要目录通知的 legacy 合成服务端应正确生成初始化能力。[默认选项][notification-options]、[两代能力生成][server-capabilities]
- **modern 正常关闭仍是观察结束。** SDK 先排空 graceful 前积压事件，随后终止迭代；它不自动重建。本地收到最后事件后也必须提交失效，不能因结束消费任务把批次一起丢掉。[SDK 排空顺序][listen-route]、[结束/恢复契约][doc-end]
- **两代取消由 owner task 实施。** `notifications/cancelled` 不进入 `message_handler`；不能用等待 handler 收到 cancelled 来判断清理已完成。进度 callback 可能晚于主结果，终态数据库围栏必须保留。[通知过滤][session-notify]、[callback 时序][dispatcher-callback]

### 9.2 legacy GET 隐式重连：ping 与定时快照的实际保证

`StreamableHTTPTransport.handle_get_stream()` 中，正常 SSE EOF 直接重开；网络/HTTP 异常由内部 `except Exception` 记 debug、累计尝试，耗尽后直接 return。两条路径均不保证向 read stream 写入异常，因此 **`message_handler(Exception) → lost` 不能覆盖所有缺口**。Last-Event-ID 只提供尝试恢复所需信息，不保证远端实际保留/回放事件。[固定实现 224–274 行][http-get]

`streamable_http_client()` 的公开参数没有 disconnect/reconnect callback。`ClientMessageMetadata.on_resumption_token_update` 属于单请求的续传 token 更新；旧 SSE 的 `on_session_created` 属于 session 创建，均非独立 GET 的重连通知。[公开 transport 签名][http-public]、[请求 metadata][message-metadata]、[SSE callback][sse-public]

拟议 **10s legacy ping + 30s 目录/已批准资源快照核对**可以采用，但须明确以下产品语义：

1. legacy 用 `await client.session.send_ping()`，给短小、独立的 hard timeout；modern 已移除 ping，不共用这个探活分支。POST ping 成功只证明该请求通路可用，GET 通知流可能已断开或耗尽重试。[Session 入口][session-ping]、[年代限制][client-ping]
2. 使用 `cache=None` 的实际 list/read 核对摘要，比较上一次观察快照；发现变化先原子增加 stale generation，工具变化停用既有策略，再更新摘要。后台快照不 acknowledge 目录修订，不恢复工具批准，不重放调用。
3. 定时核对补偿的是**仍然存在的变化**；两次快照之间发生又恢复的变化可能完全不可见，无法宣称连续观察或零漏通知。展示 `last_snapshot_at` 与本地 owner heartbeat；ping 成功不清除 stale。核对失败转 uncertain/backoff，仍受总期限、取消和 owner fence 约束。
4. 如需额外提示，可用已注入 HTTP client 的公开 request hook 观察再次 GET **尝试**并保守标记 uncertain；这是 HTTP 层信号，不是 SDK 提供的断线/送达回执，不能消除缺口。无需 hook 才能实施上述定时方案。

以上 GET 路径与钩子边界为固定源码证据；本批没有模拟 legacy GET 的物理断线/代理切换，不能计为网络恢复验收。

### 9.3 ResourceUpdated 子 URI 的有界处理

可以把**本次已 ACK 流**的任意 `ResourceUpdated` 折叠成重读 TC 明确批准的固定父 URI 集合（最多 8 个），不直接读取 `event.uri`。SDK 允许子资源且不会验证 URI 是否真属该父资源，不能把上游字符串当权限依据。[客户端准入规则][listen-route]、[官方子资源说明][doc-server-filter]

合并突发事件后再执行有界读取；每次读取仍验证 owner/配置/凭据与当前目录。持久化仅保留父 URI、摘要、大小、时间；正文只在有界内存中求摘要，不进记录。`sub.honored.resource_subscriptions` 部分兑现必须如实展示，通知与 30s 周期核对不能自动扩大批准集合。

### 9.4 已运行实现探针及发现

临时材料仍在第 2 节目录。`review_probe.py` 的 **3 组 loopback TCP + 显式临时 SQLite** 探针执行完成，`review-results.json` 保存逐组结果和产品源文件 SHA-256；执行期四个被测源文件字节未变化。`activity_probe.py` 的 **1 组本地活动取消**探针执行完成，另存 `activity-results.json`。仅 import 无默认业务存储副作用的扩展模块，每次显式指定临时 DB；无 Service/BOT manager 或真实配置。

| 项目 | 结果与实现含义 |
|---|---|
| **确认：graceful 前最后事件未提交** | 发送 `ToolsListChanged` 后立即正常关闭 listen，结果 `succeeded`、`event_count=0`、`catalog_stale=false`、原工具策略仍 enabled。`McpObserver._connection.modern_events()` 取消批次任务组后，`clean_end` 正常返回；`run()` 标记成功。应保留/提交待处理失效，正常结束仍按观察中断处理并按意图重建。 |
| **确认：不支持被误归类为重连耗尽** | 实际 legacy 的三个 list_changed=false，subscribe=true，但用户未选 URI，故无可监听范围。`WatchUnsupported` 穿过 `McpRuntime.connect()` 被通用异常处理包装为 `UpstreamError`；最终 `failed/reconnect_exhausted`、持久 reconnects=3、目录 stale。应在净化错误正文时保留这类安全的本地域错误类型，无需反复联网。 |
| **通过：跨 store 停止观察** | 另一个 `ExtensionStore` 实例设置取消，owner 结束，状态 `cancelled`，远端 bus listener=0，`mcp-call` 槽=0。此处为同进程两 store，不是多进程 owner 接管验收。 |
| **通过：活动取消及迟到进度** | 另一个 store 取消活动后调用失败、终态 `cancelled`；迟到 callback 不改变记录，result 仍仅有 `progress/total` 两个数值字段，无 remote message。此组无 TCP，仅验证实际活动逻辑与 SQLite 围栏。 |

缺陷基线 `observation.py` SHA-256 为 `1b3c0542bc6fdfbd623b2e688e9f2439409514c0f146867817fbd4b3e1023a4f`，对应 `modern_events`/`clean_end` 与 `run`；安全错误归类链为 `McpRuntime.connect → McpObserver._attempt/run`。主线程同时实施中，以上是该探针基线的发现，修复后须以其专项重跑为准，不能把本报告当作后续代码仍有缺陷的证明。

复现命令（不改产品/依赖）：

```text
rtk proxy .venv/bin/python -B /tmp/tc-e25-observation-20261113-101pme1n/review_probe.py
rtk proxy .venv/bin/python -B /tmp/tc-e25-observation-20261113-101pme1n/activity_probe.py
```

本批没有重复主线程的产品 TCP 全套测试；没有测 OAuth、Docker/stdio、浏览器、真实账户或多 worker 崩溃恢复。E24 多轮跨 leg 进度目前仍建议绑定 leg generation；当前终态围栏通过不等于旧 leg 的迟到数值隔离已验收。未修改产品文件或主线程测试，未提交/推送。

## 10. 限定独立复核与修复状态：ACK、owner、配额与 worker（2026-11-13 追加）

本节更新第 9 节的缺陷状态，并保留历史复现。此前仅新增独占 `tests/test_extensions_observation_edges.py`，未改产品或已有测试；本节已收取的运行均经 `scripts/run_isolated_checks.py`，仅复制源码及使用临时合成数据。**10.1–10.3 的动态结果属于 quota 1.3 / worker 初读保护修复前证据，不是 1.4 的验收结果。** edges 已移交主线程接管，本次只更新本设计文档，不再修改该测试或启动探针。

### 10.1 已收取的验证结果

| 证据 | 已收取结果与限度 |
|---|---|
| 独占 edges 专项 | **11 passed / 3.75s**；5 项真实 loopback TCP ACK/URI 边界，6 项 SQLite 精确额度/失败清理。随后仅移除“revision 必须回滚”的断言，避免把下述失效缺陷固化为正确行为。 |
| edges + 两个历史问题回归 | **13 passed / 5.46s**，含 graceful 尾通知失效后重建，以及 legacy unsupported 不重连。后者已有 fixture middleware 顺序修正及 5s 上限；之前 hang 不能作为产品 SDK context 退出故障的证据。 |
| `/tmp/.../recheck_probe.py` | **7 组全部收取：6 组安全/清理断言通过，1 组故障传播缺陷复现**。`recheck-results.json` 保存 SHA-256，执行期间 6 个产品源文件字节未变化；该结果不能简写为“7 项功能通过”。 |
| `/tmp/.../quota_fail_closed_probe.py` | **1 组缺陷复现断言完成（1.20s）**，详见 10.3；这不是安全回归通过。 |

13 项执行命令：

```text
rtk proxy .venv/bin/python scripts/run_isolated_checks.py pytest -q tests/test_extensions_observation_edges.py tests/test_extensions_observation_protocol.py::test_tcp_graceful_close_drains_last_notice_before_relisten tests/test_extensions_observation_protocol.py::test_tcp_unsupported_watch_preserves_domain_error_and_never_reconnects
```

具体边界：

- **实际 honored**：partial ACK 仅兑现一个 URI 时只读取该 URI；只兑现 tools 时不读取用户请求但未兑现的资源。未知/子 URI 的同流更新只触发已兑现的批准父 URI 重读，不读取事件 URI；空 ACK 或含未请求 URI 的 ACK 为 `unsupported_or_budget`、零重连、无资源读取、占位及调用槽释放。
- **owner heartbeat**：临时 DB 中令原 owner 租约过期，并使连接协程停在等待；真实 `_attempt()` 的 3s heartbeat 取消该等待，旧 owner finish 无法覆盖新 owner，新 owner finish 可释放初始占位。此组用合成停驻连接，未计为 TCP 断线或多进程崩溃恢复。
- **配额清理**：额度精确等于当前计费量时，初始占位的 renew/finish/cancel 可完成；RPC 槽申请因记录/字节额度失败后，活动终态失败、占位清除、无调用槽遗留；结果增长被拒后 finish 本身仍可完成。这些证明清理，**不证明目录失效在配额失败时仍生效**。
- **已知修复的证据分级**：graceful/unsupported 有上述独立 TCP 回归；legacy 长人工等待超时及 SQL close-leg CAS 由主线程实施/验证，本批未额外宣称其竞争条件全部验收。旧 leg 围栏与终态进度不应合并为同一证明。

### 10.2 修前确认：owner 首次读取异常可终止观察 worker

基线 `observation.py` SHA-256：`ccdf3b82cf6cc1196ad6d060c8adb8ab4bc303abea422248552e8cccce70107a`。源码链为 `McpObserver.run()` 开头 `get_job()`/结果初始化（当时 263–266 行，在 try 之外）→ `observation_worker.run()` 子任务只有 finally（320–324 行）→ worker task group → `app.py:114–124` lifespan task group。

**最小复现**：显式临时 DB 建 queued watch；仅将该 store 实例的 `get_job` 第一次读取替换为抛出 `sqlite3.OperationalError`，随后恢复正常读取；实际启动 `observation_worker()`，同层另放一个停驻合成任务。结果 worker 向外抛 `OperationalError`，兄弟任务被取消，watch 留在 running，初始 reservation 尚在。

此为**修前故障注入确认的可靠性缺陷**，不是已经观测到真实磁盘错误，更不是外部用户利用链。对 app lifespan 的影响有修前调用链依据，但没有启动完整 ASGI 服务验证退出行为。修复方向是把初始读取纳入 run 的安全错误边界，并在单 job worker wrapper 隔离普通异常；保留外部任务取消传播。初始化失败的占位随后可按到期/接管处理，不能为清理旧 owner 绕过 lease CAS。当前可见修改见 10.4，不再将此复现直接描述为当前实现缺陷。

### 10.3 修前确认：配额 1.3 可把安全失效与结果增长一起回滚

涉及 `McpObservations.record()`：先更新 `result_json`，再增加 revision/停用策略，统一受 `ExtensionStore.connection()` 提交时额度校验。配额 1.3 按当前 `payload_json + result_json` 大小计费，首次正常 record 会把初始 24KiB 占位释放掉。[本地代码](../core/extensions/observation_store.py)、[额度计费/校验](../core/extensions/quotas.py)、[事务提交](../core/extensions/store.py)

**实际 TCP 最小复现**：

1. 用合成 peer、临时 SQLite、modern tools-only ACK 建 watch；预置 `event_count=9`，初始快照完成，并启用合成 `write` 工具的逐次确认策略。
2. 将该 store 的记录数/字节额度设为当前精确用量，发送一个真实同流 `ToolsListChanged`。计数 9→10 增加 1 字节，提交触发 `ExtensionQuotaExceeded`，失效事务随结果一起回滚。
3. 实际结果：watch `failed/storage_or_contract_error`，持久 event_count 仍为 9，`catalog_stale=false`，旧策略 enabled。仅恢复额度，不同步/不重新授权，用原摘要及正常逐次确认调用同定义工具，合成服务端 `writes=1`。

`quota-fail-closed-results.json` 保存上述结果。此证明收到变化后没有按产品承诺失效；**未绕过现有 schema 摘要复核或逐次确认**，不应扩写为任意工具或无确认执行。最初一个临时尝试修改了存储计数但未更新 owner 内存，未触发增长并超时，不作为该结论证据；调整为 owner 启动前读取同一计数后，完整复现已收取。

应消除“安全失效依赖观察元数据增长”的耦合。主线程正在实施 **quotas 1.4 活跃期固定逻辑预留**，本复核支持以下合同：

- mcp-watch 的 queued/running/reconnecting 全期按固定 24KiB result 槽计费；mcp-activity 的 running 全期按固定 2KiB result 槽计费。payload 与行开销另计，结果严格不超过各自槽。
- finish/cancel/expire 原子切终态后按实际保留量计费，不能在首次 record/open_leg 时提前释放。初始化 revision 行，避免安全失效临时新增记录撞记录数额度。
- 1.4 accounting 升级重算旧计数；已有超额数据仍允许不增加用量的续租、失效、取消/释放。固定预留不替代 owner、身份、版本和取消 CAS。
- 所需回归：exact quota 下 9→10 及更长摘要更新仍可失效；首次 record 不释放 active 槽；不同 worker begin/finish/cancel/expire 计数一致；终态释放仅一次，旧 owner 不得覆盖；升级重算与超额存量退出可重复执行。

**本段首次记录时，1.4 与 worker 初读保护的回归由主线程执行中，尚未收取最终结果；后续已收取结果见 10.5。** 10.1 的旧结果不能用作新合同验收；edges 原配额增长失败用例及新增边界由主线程适配，本复核不继续并行修改。

### 10.4 最终定向静态复核与剩余证据边界

2026-11-13 最后一次只读检查已看到以下修改；**以下均为静态证据，没有启动新的运行或计入 passed 数**：

| 项目 | 当前可见源码与结论 |
|---|---|
| quota 1.4 活跃槽 | `quotas.py:80,94–98` 已为 `ACCOUNTING_VERSION = "1.4"`；watch queued/running/reconnecting 保留至少 24576 字节 result 槽，activity running 保留至少 2048 字节。按 `max(实际 result 字节数, 活跃槽)` 加 payload 与行开销计费，首次 record/open_leg 不会释放该固定槽；终态按实际保留量计费。[源码](../core/extensions/quotas.py) |
| 升级与已超额存量 | `initialize_accounting():118–169` 在版本不匹配时重建计费触发器并重算；`enforce_quotas():183–189` 仅拒绝相对事务前继续增加的超额指标。升级可重复性、跨 worker 一致性及终态仅释放一次仍须运行回归。[源码](../core/extensions/quotas.py) |
| 目录失效所需记录 | `store.py:set_catalog():540–562` 在目录同步时已写 revision 行；`observation_store.py:begin():27–29` 要求已有且非 stale 的目录，`record():166–190` 限制 watch 结果不超过 24KiB，并在原事务中失效 revision/停用工具。该正常入口避免首次目录失效再新增 revision 行；exact quota 的完整通知链仍待主线程回归。[目录同步](../core/extensions/store.py)、[监听写入](../core/extensions/observation_store.py) |
| worker 初读保护 | `observation.py:McpObserver.run():263–313` 已把首次 `get_job()` 和结果初始化放入 try/finally；`observation_worker.run():320–329` 捕获单 job 的普通 `Exception` 并清理本地 running 集合，不捕获外部取消的 `BaseException`。10.2 的故障外溢路径已有对应保护，但实际兄弟任务/lifespan 存活及失败清理未由本次重跑确认。[源码](../core/extensions/observation.py) |

读取快照 SHA-256：`quotas.py` 为 `acab85112e4edccf5a7e0d7cf3d0e3e31553d39e9af3fd38d574dc6b9dea00d9`，`observation.py` 为 `f383e052c1e5a63e6de5b3ab933aedf5b8ff3eee197889203707d6c86183cd58`，`observation_store.py` 为 `82dab6a2411b8b51b772874977d755675b955ed2cb2cb237d5fb80c7ac4b60ae`，`store.py` 为 `572d35f4f9549f94f538122833ef771c8dd6d6d843f98da249cd52b86fb8ccce`。这些是主线程编辑期间逐文件读取的本地快照，不声称原子工作区快照或已提交版本。

在上述限定静态检查内，10.2/10.3 的已知触发路径已有对应修改；本次没有新增已确认阻塞问题，也不据此宣称修复验收通过。worker 初始读错对兄弟任务/lifespan 的隔离、owner 等待中租约过期、新计费合同的运行结论，以主线程最终收取的回归为准。未做实际 diskfull、真实网络重连、完整 ASGI 退出、OAuth、Docker/stdio、浏览器或线上数据验收。

临时目录统一为 `/tmp/tc-e25-observation-20261113-101pme1n/`，`recheck_probe.py` / `recheck-results.json` 及 `quota_fail_closed_probe.py` / `quota-fail-closed-results.json` 均不进入产品目录。未改 operations、产品或主线程已有测试，未提交/推送。

### 10.5 quota 1.4 已修边界：主线程收取结果

2026-11-13 主线程报告 `tests/test_extensions_observation_edges.py` **14 passed / 4.95s**。此为主线程运行并回传的结果，本复核没有重复执行，也不将其称为新的独立重跑：

- **满额度仍可目录失效**：真实 TCP 的 `ToolsListChanged` 使计数 9→10 时，目录变 stale、旧工具策略 disabled。对应 10.3 的 1.3 修前缺陷已有修后回归；watch 活跃期 24KiB / activity 活跃期 2KiB 的固定计费覆盖正常有界结果更新。
- **首次读取错误只终结单个 watch**：初读已放入 try，child 普通异常独立处理；新增回归覆盖该失败不会带走其他任务。此结果不扩写为真实 diskfull 或完整 ASGI 服务退出验收。
- **满额度 close-leg**：`json_remove` 删除 leg，避免删除围栏时反而增长结果；满额度关闭 leg 的回归已收取。该结果不替代所有用户等待/迟到进度竞争条件的验证。

**最终结果已收取：** Python 3.13.2 的 60 模块逐个隔离 **974 passed / 2 skipped，累计 pytest 261.36s**；Python 3.11.11 / 3.12.9 各 13 模块分别 **234 passed，126.29s / 130.07s**。其中 final edges 为 14 项，observation protocol 为 14 项，双 HTTP worker 为 1 项；不与总数相加。2 个 skip 为需要显式镜像的 stdio 用例，不算通过。10.4 的源码摘要是当时静态快照，本节保留 10.2/10.3 的修前证据。

最后前端五套 TSX 为 **3/55/6/32/33 passed**，typecheck/build 通过，产物 `index-BUOzrlCS.js` / `index-BNaD-emE.css`。独立合成服务和浏览器验证现代 1/1 资源确认、目录 stale/父 URI 摘要更新、监听停止、数值进度取消及刷新后的 cancelled；最后后台为 accounting 1.4、calls=1/reads=2、watch/activity 均 cancelled。legacy 范围及周期限制在同一前端构建上复核；390×844 无横向溢出。服务/session 已清理。它不证明真实代理断线、无限长订阅、Docker 新镜像或完整父 Agent 生命周期。

该轮整批证据见 `/tmp/tc-observation-all-modules-result.json`、`/tmp/tc-observation-compatibility-result.json`、`/tmp/tc-observation-browser-result.json` 和 [实施记录](EXTENSION_IMPLEMENTATION.md)。E24 的 Docker daemon 只读错误仍使最终新镜像验收未完成，未重启用户容器/daemon、未全局清理。

[sdk-tag]: https://api.github.com/repos/modelcontextprotocol/python-sdk/git/ref/tags/v2.3.0
[doc-client]: https://github.com/modelcontextprotocol/python-sdk/blob/2118f14f8a19bc158d8a1cf90af58d85d187f849/docs/client/subscriptions.md#L7-L24
[doc-client-lifecycle]: https://github.com/modelcontextprotocol/python-sdk/blob/2118f14f8a19bc158d8a1cf90af58d85d187f849/docs/client/subscriptions.md#L26-L60
[doc-end]: https://github.com/modelcontextprotocol/python-sdk/blob/2118f14f8a19bc158d8a1cf90af58d85d187f849/docs/client/subscriptions.md#L62-L78
[doc-server-wire]: https://github.com/modelcontextprotocol/python-sdk/blob/2118f14f8a19bc158d8a1cf90af58d85d187f849/docs/handlers/subscriptions.md#L17-L33
[doc-server-filter]: https://github.com/modelcontextprotocol/python-sdk/blob/2118f14f8a19bc158d8a1cf90af58d85d187f849/docs/handlers/subscriptions.md#L35-L63
[doc-server-scale]: https://github.com/modelcontextprotocol/python-sdk/blob/2118f14f8a19bc158d8a1cf90af58d85d187f849/docs/handlers/subscriptions.md#L73-L146
[doc-progress]: https://github.com/modelcontextprotocol/python-sdk/blob/2118f14f8a19bc158d8a1cf90af58d85d187f849/docs/handlers/progress.md#L7-L91
[doc-era]: https://github.com/modelcontextprotocol/python-sdk/blob/2118f14f8a19bc158d8a1cf90af58d85d187f849/docs/migration.md#L2734-L2749
[doc-push]: https://github.com/modelcontextprotocol/python-sdk/blob/2118f14f8a19bc158d8a1cf90af58d85d187f849/docs/migration.md#L2846-L2850
[doc-progress-era]: https://github.com/modelcontextprotocol/python-sdk/blob/2118f14f8a19bc158d8a1cf90af58d85d187f849/docs/migration.md#L2776-L2780
[client-listen]: https://github.com/modelcontextprotocol/python-sdk/blob/2118f14f8a19bc158d8a1cf90af58d85d187f849/src/mcp/client/client.py#L693-L757
[listen-route]: https://github.com/modelcontextprotocol/python-sdk/blob/2118f14f8a19bc158d8a1cf90af58d85d187f849/src/mcp/client/subscriptions.py#L49-L150
[listen-driver]: https://github.com/modelcontextprotocol/python-sdk/blob/2118f14f8a19bc158d8a1cf90af58d85d187f849/src/mcp/client/subscriptions.py#L201-L282
[events]: https://github.com/modelcontextprotocol/python-sdk/blob/2118f14f8a19bc158d8a1cf90af58d85d187f849/src/mcp/shared/subscriptions.py#L35-L111
[subscription-types]: https://github.com/modelcontextprotocol/python-sdk/blob/2118f14f8a19bc158d8a1cf90af58d85d187f849/src/mcp-types/mcp_types/_types.py#L1024-L1092
[progress-types]: https://github.com/modelcontextprotocol/python-sdk/blob/2118f14f8a19bc158d8a1cf90af58d85d187f849/src/mcp-types/mcp_types/_types.py#L744-L770
[session-message]: https://github.com/modelcontextprotocol/python-sdk/blob/2118f14f8a19bc158d8a1cf90af58d85d187f849/src/mcp/client/session.py#L232-L242
[session-notify]: https://github.com/modelcontextprotocol/python-sdk/blob/2118f14f8a19bc158d8a1cf90af58d85d187f849/src/mcp/client/session.py#L1407-L1506
[session-send]: https://github.com/modelcontextprotocol/python-sdk/blob/2118f14f8a19bc158d8a1cf90af58d85d187f849/src/mcp/client/session.py#L540-L615
[session-tool]: https://github.com/modelcontextprotocol/python-sdk/blob/2118f14f8a19bc158d8a1cf90af58d85d187f849/src/mcp/client/session.py#L1052-L1109
[session-resource]: https://github.com/modelcontextprotocol/python-sdk/blob/2118f14f8a19bc158d8a1cf90af58d85d187f849/src/mcp/client/session.py#L912-L991
[session-prompt]: https://github.com/modelcontextprotocol/python-sdk/blob/2118f14f8a19bc158d8a1cf90af58d85d187f849/src/mcp/client/session.py#L1194-L1254
[progress-type]: https://github.com/modelcontextprotocol/python-sdk/blob/2118f14f8a19bc158d8a1cf90af58d85d187f849/src/mcp/shared/dispatcher.py#L73-L79
[call-options]: https://github.com/modelcontextprotocol/python-sdk/blob/2118f14f8a19bc158d8a1cf90af58d85d187f849/src/mcp/shared/dispatcher.py#L100-L131
[dispatcher-send]: https://github.com/modelcontextprotocol/python-sdk/blob/2118f14f8a19bc158d8a1cf90af58d85d187f849/src/mcp/shared/jsonrpc_dispatcher.py#L338-L463
[dispatcher-progress]: https://github.com/modelcontextprotocol/python-sdk/blob/2118f14f8a19bc158d8a1cf90af58d85d187f849/src/mcp/shared/jsonrpc_dispatcher.py#L630-L676
[dispatcher-callback]: https://github.com/modelcontextprotocol/python-sdk/blob/2118f14f8a19bc158d8a1cf90af58d85d187f849/src/mcp/shared/jsonrpc_dispatcher.py#L204-L224
[server-progress]: https://github.com/modelcontextprotocol/python-sdk/blob/2118f14f8a19bc158d8a1cf90af58d85d187f849/src/mcp/server/session.py#L426-L456
[server-hooks]: https://github.com/modelcontextprotocol/python-sdk/blob/2118f14f8a19bc158d8a1cf90af58d85d187f849/src/mcp/server/lowlevel/server.py#L308-L365
[server-capabilities]: https://github.com/modelcontextprotocol/python-sdk/blob/2118f14f8a19bc158d8a1cf90af58d85d187f849/src/mcp/server/lowlevel/server.py#L567-L637
[http-get]: https://github.com/modelcontextprotocol/python-sdk/blob/2118f14f8a19bc158d8a1cf90af58d85d187f849/src/mcp/client/streamable_http.py#L224-L274
[http-eof]: https://github.com/modelcontextprotocol/python-sdk/blob/2118f14f8a19bc158d8a1cf90af58d85d187f849/src/mcp/client/streamable_http.py#L467-L607
[sse-client]: https://github.com/modelcontextprotocol/python-sdk/blob/2118f14f8a19bc158d8a1cf90af58d85d187f849/src/mcp/client/sse.py#L35-L171
[notification-options]: https://github.com/modelcontextprotocol/python-sdk/blob/2118f14f8a19bc158d8a1cf90af58d85d187f849/src/mcp/server/lowlevel/server.py#L108-L112
[http-public]: https://github.com/modelcontextprotocol/python-sdk/blob/2118f14f8a19bc158d8a1cf90af58d85d187f849/src/mcp/client/streamable_http.py#L713-L745
[message-metadata]: https://github.com/modelcontextprotocol/python-sdk/blob/2118f14f8a19bc158d8a1cf90af58d85d187f849/src/mcp/shared/message.py#L21-L28
[sse-public]: https://github.com/modelcontextprotocol/python-sdk/blob/2118f14f8a19bc158d8a1cf90af58d85d187f849/src/mcp/client/sse.py#L35-L64
[session-ping]: https://github.com/modelcontextprotocol/python-sdk/blob/2118f14f8a19bc158d8a1cf90af58d85d187f849/src/mcp/client/session.py#L847-L849
[client-ping]: https://github.com/modelcontextprotocol/python-sdk/blob/2118f14f8a19bc158d8a1cf90af58d85d187f849/src/mcp/client/client.py#L526-L532
