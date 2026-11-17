# E24：MCP 多轮用户输入与历史 elicitation 接入设计

E29 补充：下面按历史批次保留的“仅 elicitation / 不启动 roots/sampling”表示默认权限。当前个人显式启用后的工作区 URI、纯文本模型双阶段确认和预算见 [资源权限设计](EXTENSION_CLIENT_RESOURCES_DESIGN.md)，未启用的 mixed 请求仍整批拒绝。

状态：**包含接入前研究和分阶段实测；E24 当前代码已完成本机验收，最终 Docker 验收仍待环境恢复**。研究/更新日期：2026-11-13（Asia/Shanghai）。
范围：当前 TC 调用/等待链、已安装官方 `mcp==2.3.0`、固定官方源码与文档、仅临时合成探针。
本文件不改变 E21–E23 的已有验收，也不将 SDK 探针算作 TC HTTP/UI、多 worker 或真实供应商验收。
第 1–6 节保留接入前的 SDK 分析、源码快照和建议值，其中“未配置回调”等当时状态不代表当前实现；第 7–11 节按时间保留 E24 实测。E25 已给资源/提示的公开 `send_request` 显式传入交互读取预算，避免 legacy 人工等待仍按普通短 `call_timeout` 终结；两个新增慢等待 TCP 回归使本模块增至 **48 passed**。E25 还完成本机双 HTTP worker 发起/答复一次消费验证。当前限制以 [运行说明](EXTENSION_OPERATIONS.md#会话中的-mcp-补充输入) 为准，最新整批及 Docker 未验边界见 [实施记录](EXTENSION_IMPLEMENTATION.md)。

## 1. 建议与关键发现

**现代协议由 TC 显式驱动单轮 `client.session.call_tool(..., allow_input_required=True)`；历史协议注册 `elicitation_callback`。两者共用独立 SQLite 输入记录与宿主输入代理。**
答复经带完整身份和运行绑定的响应端点写入加密短期记录，由原 owner worker 消费；`request_state`、原参数和 SDK 活对象留在 owner 内存。
不把表单字典送入现有 `approval_requester` / sandbox RPC。用户输入同意、工具业务审批、连接 OAuth 是三个独立决议。

已确认的 SDK 行为直接影响实现：

1. **高层 `Client.call_tool()` 隐藏中间轮次并自行重发。** 本研究读取的接入前 TC 外层复核只包住一次高层调用，不会自动在下一轮执行；主线程随后已改为 session 显式循环。
   SDK 没有公开的 `before_continuation` 参数；`message_handler` 接收通知/传输异常，也不是发送前授权 hook。[高层发送源码][sdk-call]、[回调上下文/处理器][sdk-context]、[手动循环官方文档][doc-manual]
2. **只在 elicitation callback 检查不完整。** state-only 结果没有回调，驱动器直接退避后重发；同轮问题默认并发，必须在整轮收集完后统一复核。
   本次探针复现了“回答期间撤权，自动续传仍发送”，手动单轮循环则在续传前阻断。[驱动器][sdk-driver]
3. **还存在独立的自动重发分支。** 现代 `HEADER_MISMATCH`（`-32020`）触发高层 Client 重新列工具并重发一次；它不比较 TC 保存的批准摘要。
   TC 切到 session 单轮 API 后应把该错误作为目录漂移终止/要求重新审核，不使用高层自动恢复绕过批准定义。本次合成正反探针已验证 SDK 两种 API 的差别；第 8 节另验证 TC 回答后定义漂移阻断，未覆盖首次发包时的 HEADER_MISMATCH 竞态。[高层发送源码][sdk-call]
4. **SDK 接受 `ElicitResult` 不等于按问题 schema 校验。** session 分派直接调用回调；合成回调把 boolean 字段答成字符串，仍到达低层测试服务。
   TC 必须在响应端点和 owner 消费时验证 schema，不能依赖结果模型自动完成。官方高层服务另有模型校验，这不替代客户端边界。[分派源码][sdk-dispatch]、[服务端校验][sdk-elicit-validation]

文中的“`call_policy` 最后复核”指产品复核谓词；当前源码实际是 `McpRuntime.call_tool()` 内的 version/policy/definition 检查及传入的 `guard()`，并无同名公开函数。

## 2. 固定基线与一手证据

官方 tag `v2.3.0` 本次解析为 commit **`2118f14f8a19bc158d8a1cf90af58d85d187f849`**。[官方 tag API][sdk-tag]
下文 SDK 链接全部固定该 commit，不使用浮动 main。GitHub Git tree / blob SHA 已与下载文件核对；关键客户端、驱动器、服务端和类型文件与本地安装逐字节一致。

实测环境：Python **3.13.2**；`mcp` / `mcp-types` **2.3.0**；`anyio` **4.16.0**；`pydantic` **2.14.3**；`httpx2` **2.16.0**。
SDK 根目录：`/Users/wifibaby4u/IdeaProjects/tim/.venv/lib/python3.13/site-packages/mcp/`。
类型根目录：同级 `mcp_types/`。本次未改变依赖或执行安装。

| 协议/API 事实 | 固定一手证据 | 对 TC 的含义 |
|---|---|---|
| `2026-07-28` 以 `InputRequiredResult.input_requests` / `request_state` 请求补充输入；同方法、目标、参数续传，响应按原 key 对应 | [多轮机制 L9–18][doc-mechanism]、[手动循环 L69–86][doc-manual] | 不改写原参数，不把后续请求当作模型发起的新工具调用 |
| `tools/call`、`prompts/get`、`resources/read` 都可能返回输入请求 | [多轮文档 L34–46][doc-other-methods]、[session API][sdk-session-call] | 共用交互代理；E24 若仅交付 tools，其他入口必须显式拒绝交互，不默默挂起 |
| 独立 server→client 请求在现代协议不存在；旧连接仍能通过 `elicitation/create` 调用同一个 callback | [迁移说明 L2790–2799][doc-migration]、[分派源码][sdk-dispatch] | 根据实际 `client.protocol_version` 分流；不因发现失败或输入失败自动降级重试有副作用的调用 |
| 自动驱动默认 10 轮，同轮并发；state-only 按 50ms 到 250ms 退避；每次重发独立请求 ID | [驱动器 L23–127][sdk-driver] | 回调次数不等于轮数；TC 自有轮数/等待/发送预算，并覆盖 state-only |
| callback 类型是 `(ClientRequestContext, ElicitRequestParams) -> ElicitResult | ErrorData`；context 只有 session/request_id/meta | [session L197–219][sdk-context] | `meta`、问题 key、上游文字不提供可信用户身份、BOT、运行或权限 |
| 注册一个 callback 就会同时声明 form 和 url；未提供 mode 细分配置 | [能力生成 L614–649][sdk-capabilities] | form-only 的实现不能声称完整支持两种模式；见第 4 节的明确处理 |
| form 为扁平非敏感输入；accept/decline/cancel 三态；url 的 accept 表示同意跳转，不证明完成外部认证/付款 | [类型 L1950–2040][sdk-types-elicit]、[官方 elicitation L97–139][doc-elicit] | 不收集凭据，不将点击继续标成授权成功；URL 不回传 content |
| URL 的 `elicitation_id` 在 `2025-11-25` wire 必填，现代 wire 已无该字段 | [类型说明 L1973–1998][sdk-types-elicit]、[现代 wire L143–185][sdk-wire-modern]、[历史 wire][sdk-wire-legacy] | 产品 input_id 独立生成；不能依赖 URL id 在两代协议中统一关联 |
| `request_state` 对客户端是原样回显的不透明字符串，可能没有 input_requests，也可能没有 state | [结果类型 L2074–2104][sdk-types-input]、[驱动器][sdk-driver] | 不解码作权限依据；不要求每轮都有 state；不臆造或复用另一轮 state |
| 官方 `MCPServer` 默认封装 state，默认密钥属于服务端进程，默认 TTL 600 秒且逐轮刷新；低层 `Server` 不自动提供这层保护 | [保护 state L88–158][doc-state] | TC 本地 SQLite 不能使远端 state 自动跨实例/重启有效；不承诺任意供应商可恢复或恰好一次 |
| session 请求超时/取消有 best-effort courtesy cancel，清理 pending waiter | [JSONRPCDispatcher L421–458][sdk-cancel] | 取消不保证撤回已发生的远端副作用；关闭连接仍是本地清理要求 |

核对方式：已读取固定文档正文和对应安装源码。Context7 仅用于定位同版本官方文档，事实引用回到上述固定官方文件。
下载、blob 核验清单及全部探针位于 `/tmp/tc-e24-input-design-20261113-hxi34fns/`，不是运行所需文件。

## 3. 当前 TC 链路与最小接缝

下列行号/事实为本次读取的接入前工作区快照；主线程随后已新增 inputs/interaction/runtime 接入，后续按函数定位复核，不能将此表当作接入后的缺口清单。

| 本地路径 / 函数 | 已读事实 | E24 设计接缝 |
|---|---|---|
| `core/extensions/mcp_runtime.py:120` `connect()` / `:164` `Client(...)` | 每操作建连接，无输入回调；外层 `fail_after(connect_timeout + call_timeout)` 覆盖整个连接生命周期 | 可选传入宿主 input context/callback；连接/活跃请求超时与人工等待分别计时 |
| 同文件 `:227` `call_tool()`，`:260–305` | 首次审批后重查 asset/policy/远端定义/guard；0.25s watcher；最终一次 `await client.call_tool(...)` | 保留首次批准链，将每次 session 单轮发送都包在同一最终复核入口；轮询 watcher 只负责尽快取消 |
| 同文件 `:73` `_slot()` / `:138` OAuth lease | 调用/授权租约 TTL 基于 connect+call+30s；调用期间固定 Token，避免 OAuth 自动重放写入 | 人工等待可能超出租约，必须续租或调整生命周期；不能租约已过期仍继续发送 |
| `core/extensions/agent_tools.py:41` `ExtensionRun.check()` / `:118` `_cancelable_call()` / `:233` `use()` | 宿主捕获 scope、绑定、版本，外层 0.1s 检查撤权；MCP 调用传 `guard` 和取消函数 | 扩展宿主 context 带 run/attempt/target，不向沙箱暴露代理；`check()` 不是完整的角色实时重验 |
| `core/agent/capabilities.py:239` `CapabilityContext` / `core/runtime_context.py:8` `AuthScope` | 有 bot、kind、call_chain、approval_requester、scope/cancel ContextVar；尚无输入代理或 run_id 字段 | 显式注入 host-only input broker/run context；不要从上游 meta 或 LLM 参数补身份 |
| `core/agent/run_manager.py:135` `request_approval()` / `:168` `resolve_approval()` / `:314` `AgentRunManager` | 进程内单个 pending_approval + `threading.Event`；只收 approve/reject，重复响应会被消费标记拒绝 | 保留业务审批；输入单独 SQLite 记录/响应接口，不能视作跨 worker 输入存储 |
| `core/agent/engine.py:507` `_ProcessApprovalRequester` / `:723` `_request_approval_from_child()` / `:867` RPC | 返回/IPC 决策强制 `str`；部分分支直接阻塞父线程回调 | 不通过这条链传 form 字典；输入通知采用非阻塞宿主事件，不等待旧审批事件 |
| `apis/agent.py:2134` approvals 端点 / `web/src/components/panels/agent/ConsentGateCard.tsx:17` | 完整身份传入本进程 manager；UI 仅审批/OAuth 两类，无 schema 表单 | 新 input 响应路由按 run_id/input_id 定位；独立卡片/明确 kind；旧 approve 不能提交输入 |
| `core/agent/run_manager.py:103` `request_stop()` / `core/agent/engine.py:765,878` | stop 清旧审批并终止执行器；宿主工具等待不计 Python 代码执行预算 | 同步终结 SQLite inputs 并唤醒 owner；不把人工等待误判为 Python 执行时间 |
| `core/extensions/secrets.py:58–77` `associated()/seal()/unseal()` | AES-GCM，AAD 绑定完整 scope+asset+field；seal 不自动提供 TTL/单次消费 | 复用加密原语，另表保存 key_id/ciphertext 与 CAS/到期状态；不用 `put()` 以免变更连接 credential_version |

`core/task_runner.py` 的批处理重试/取消链也已定向读取；其 SQLite batch 状态与 rate-limit retry 不承载 Agent 输入，更不能用于重放 MCP 写调用。
现有 extension jobs/leases 可参考身份、CAS、租约模式，但不是已实现的 input 表。

## 4. 接入方案与续传前安全复核

### 4.1 现代：TC 拥有循环，不接 SDK 私有自动驱动器

采用官方公开 session 单轮 API；`elicitation_callback` 仍注册为共同输入处理器和 capability 声明，现代循环可经公开
`client.session.dispatch_input_request(ClientRequestContext(...), req)` 分派已允许的 `ElicitRequest`。
**session 单轮 API 本身不会启动自动输入循环，也不会自动处理 HEADER_MISMATCH 重发。**[session 单轮源码][sdk-session-call]、[官方示例][sdk-example]

拟实现顺序（设计伪代码，非已落产品实现）：

```python
responses, state, input_rounds = None, None, 0
while True:
    # 每次都查 live schema；包括 state-only；其网络等待结束后再做本地最后复核。
    await verify_live_definition_and_pin(client, expected_definition_digest)
    permit = final_policy_cas(context, response_ids)  # 见下；首次也执行
    result = await client.session.call_tool(
        tool_name, original_arguments,
        input_responses=responses, request_state=state,
        allow_input_required=True, read_timeout_seconds=remaining_leg_budget(),
    )
    if not isinstance(result, InputRequiredResult):
        return validate_and_bound_terminal_result(result)
    input_rounds += 1
    enforce_round_count_total_deadline_and_envelope_limits(result, input_rounds)
    # 先校验整批类型/大小，再创建问题；不启动 sampling/roots/未知能力。
    responses = await broker.collect_allowed_elicitations(result.input_requests) if result.input_requests else None
    if not result.input_requests:
        await bounded_state_only_backoff()
    state = result.request_state  # 原样、仅内存；下一次发送必经上述复核
```

`final_policy_cas` 必须在**答复全部收齐、等待结束、必要的网络目录核对完成以后**执行；对 state-only 一样执行。
它检查：原身份/当前授权、BOT/委派绑定、连接与共享/stdio 模板启用及版本、固定凭据版本、目录/定义摘要、整条工具策略、运行/attempt/owner 租约、取消/总截止、问题批次/schema 摘要与单次响应状态。
拒绝、异常或 schema 漂移直接终结；不从初始参数重新开始，不自动重新授权，不重放未知写入。

以短 SQLite 事务同时检查可事务化的版本/取消/owner 状态并将 `answered -> consumed`、登记本轮 sending；事务结束后立即发单轮请求，不在事务中等待网络。
后续人工/网络等待必须重新取 permit；持有旧 permit 不跨轮。消费后崩溃或发送结果不明标 `interrupted/unknown`，不把 consumed 回滚成可重发。
目录核对后发生的本地撤权以最后 CAS 为线性化点；已在线性化点之后开始的远端请求只能尽力取消。
**SQLite 事务与外部网络副作用不能原子提交，本方案不声称撤权可以回滚在途请求。**

不建议以 HTTP request hook 作为唯一复核：它不覆盖 stdio，也不覆盖历史回调答复的发送；普通通知 handler 更不是 hook。
若将来必须使用 SDK 自动循环，可研究自管 `ClientSession(dispatcher=...)` 的公开 Dispatcher 包装边界，但 `Client` 当前不提供 session/continuation factory；本批优先采用官方建议的显式循环，不覆写 `_drive_input_required` 或修改 `_dispatcher`。[session 构造/发送][sdk-session-constructor]、[高层 Client 配置][sdk-client-options]

### 4.2 历史：同一输入代理，回调返回前复核

`Client(..., elicitation_callback=callback)`，按已协商版本走历史请求；同一 callback 先检查本连接是否属于允许交互的活动调用，再写 SQLite、发通知、异步轮询答复。
用户回答后，校验/消费并执行相同最终复核，才返回 `ElicitResult`。
撤权/超时/停止返回安全的 `ErrorData` 或取消整次操作并关闭 session；不返回 accept，不复用原工具调用重启工作。
可正常传回的 decline/cancel 是协议结果；远端如何处理由服务端决定，不能声称拒绝一定撤销其已做的操作。[答案语义][doc-elicit]、[历史分派][sdk-dispatch]

每个 client 仅允许一个顶层交互操作；目录同步、测试连接、参数补全不主动收集输入。callback 的 `context.request_id` 是请求 ID，现代是问题 key，历史是反向 RPC id；它不包含可信 parent run/target。
通过宿主闭包绑定运行上下文；只接受本 client 活跃操作窗口内的输入，不根据远端自报 ID 切换用户/工具。
历史返回 callback 后由 SDK 发 RPC response；复核应尽量贴近返回，watcher 继续生效，但不声称具有远端事务原子性。

### 4.3 form / URL 的能力广告与行为

`mcp==2.3.0` 注册 callback 默认同时广告 form/url。本批建议**交付两者的明确受控行为**：form 渲染许可子集，URL 只提供经过策略校验的显式跳转与继续/拒绝/取消。
URL accept 不带 content，不代表 OAuth 成功；现代以后续服务响应确认是否仍需输入，旧 `elicitation/complete` 按旧能力另行承接，不套用现代 URL id。
URL 必须 HTTPS、无 userinfo/控制字符，限制长度；不给客户端自动打开，不由后端代抓，不把当前连接 Token 附加到外部 URL；新来源显式展示完整 host、`noopener,noreferrer` 和无 referrer。
不接受 `javascript:`/`file:`/本机管理地址；OAuth 回到 TC 自有授权入口的场景仍使用独立 OAuth 机制。

如首批仅实现 form，则必须记录“URL 不支持/拒绝”，并对能力声明做固定版本窄适配；SDK 目前没有公开的 elicitation modes 构造参数，不能把 form-only callback 声称为完整标准模式支持。[能力源码][sdk-capabilities]

## 5. SQLite 输入记录、端点与安全上下文（拟议）

采用独立 `extension_mcp_inputs`（或等价专表），不要在既有 approvals 中塞任意 payload。
`pending -> answered -> consumed`，另有 `declined/cancelled/expired/revoked/interrupted` 终态；批次/调用状态独立保存。
任何 worker 可认证并写入响应，只有持有效租约的原 owner 消费/续传。owner 消失则输入终结，不由其他 worker 取得 SDK 对象或重建原调用。

| 绑定字段 | 产生与校验方式 |
|---|---|
| `issuer + tenant_id + subject` | 从认证上下文产生；所有读、响应、消费 SQL 均带三元组；管理员不代替用户回答 |
| `run_id`, `attempt_id`, `input_id`, `batch_id`, `round`, `generation` | 宿主产生不可猜 id；响应只针对同运行/同轮次 pending 行；旧轮次/重放 CAS 失败 |
| `owner_worker_id`, `lease_id`, `lease_generation`, `lease_until` | 宿主进程/租约；每次消费和发送复核；API worker 不接管执行权 |
| `bot_id`, `caller_bot_id`, `target_bot_id`, `call_chain`, `execution_kind` | 来自实际宿主执行/委派上下文；复核目标访问权及当前绑定，不使用 LLM/上游传值 |
| `target` / `suite_digest` | target 固定 asset、工具、方法、原参数与批准定义的绑定；若由合成验证 suite 发起还固定 suite_digest。普通 Agent 输入此值明确为 null，不把用户输入记作技能业务验证通过 |
| asset/template/config version、credential version、policy digest、catalog/definition digest | 初始批准后、合法 OAuth 准备完成且冻结 Token 时建立执行快照；等待后任一变化均终结，不静默迁移连接 |
| question key/mode/schema+message digest、opaque state 关联 | 上游 key 仅在本 batch 内有效；owner 保存原文/state，数据库保存绑定元数据；问题改变必须新建记录重新问 |
| expires_at、status、cancel flag、response key_id/ciphertext | 以 CAS 消费；终态删除密文；API 的“已接收答复”不等于工具已经续传成功 |

**Token 刷新基线：** 当前 `TokenStorage.set_tokens()` 经 `SecretVault.put(..., invalidate_config=False)` 保存安全刷新结果，仍会增加 `credential_version`。
因此最终 guard 必须以完成 Token 获取/合法刷新后的版本为基线；不能把连接前捕获的旧凭据版本当作执行基线，否则合法刷新也会被误判为撤权。
建立基线之前仍须验证原批准配置、目标和策略；建立后任何 disconnect/凭据更换均拦截，不把“允许初始化刷新”扩大为允许等待期间变更。

建议路由：`GET /agent/runs/{run_id}/mcp-inputs`（仅所属身份，返回尚待处理的最小问题视图），
`POST /agent/runs/{run_id}/mcp-inputs/{input_id}/response`（严格 body：`generation, action, content?`）。
body 不接受身份、target、request_state、schema 或任意额外字段；form accept 必须 content，其他 action/URL 不允许 content。
读取和写入都重验 BOT 访问/operator、完整身份、run/attempt、到期及 owner 存活；不存在/无权统一 404，过期/已响应 409，超限 413/422。
以版本 CAS 保证第一次回答胜出，后到请求不能覆盖；owner 消费时再验证一次。端点只快速落库，不在 HTTP POST 内等 MCP。

**短期密文：** 使用 `SecretVault.seal(scope, asset_id, field, canonical_json)`，field 建议为
`mcp.input.response.` + SHA256(规范编码的 `run_id/attempt_id/input_id/batch_id/round/generation/owner lease/target digest/suite digest/schema digest`)。
`associated()` 已把 scope/asset/field 纳入 AAD；owner 从权威记录和自身快照重新计算 field 后 `unseal`，不能相信可被交换的 ciphertext 自带绑定。
响应状态/expiry/CAS 仍由数据库实现，AEAD 不防重放、不提供到期删除。[本地原语](../core/extensions/secrets.py#L58)

问题正文/schema/URL 也可能包含上游带回的任务信息：建议同样加密为独立 `mcp.input.prompt.<binding>` 短期字段；GET 只向已认证用户解密必要视图。
SSE/旧 approval 通知只包含 kind、input_id、run_id、状态与可安全展示的来源摘要，不含回答、request_state、Token 或表单正文；前端再读专用视图。
所谓“approval callback 仅通知”必须是**非阻塞宿主通知入口**：现有 `request_approval()` 会阻塞，不能直接调用后假设它已变成通知。
若无可用主密钥，涉及落库的交互按 `input_storage_unavailable` 拒绝，不能静默明文保存；也可将来采用每 owner 临时密钥，但需另行设计跨 worker 写入，不是现有原语的能力。

消费/超时/取消后删除 response/prompt 密文，仅保留身份限定的事件码、轮次、耗时、批准定义/策略摘要；不记录原始 content 或可枚举的回答 SHA（boolean/短值会泄露）。
API/access/error 日志不带 body/URL query；不把答案喂回模型或 Agent 历史。服务端最终工具结果仍可能回显用户输入，这需要遵守既有结果处理策略，不能宣称 SDK 会自动净化。

## 6. Schema、预算与取消/撤权边界（接入前建议值，历史）

以下均是**接入前拟议值，不是协议默认保证或当前配置**。最终实现收紧为最多 12 个字段、Schema 16 KiB/答复 8 KiB/state 16 KiB、4 轮/8 题、单题 90 秒/整次 180 秒；不要将本节历史建议的 3 轮/12 题或较大字节上限用于当前部署。

- **Schema：** 顶层 object，最多 32 个字段；string/有限 number/integer/bool、字符串单选/多选 enum（含官方 titled 变体）；无嵌套对象/任意数组/引用/动态引用/可执行表达式。
  不支持的 keyword 显式拒绝；required/enum/数值界限/string 长度由服务端验证，date/date-time/email/uri 若支持则用明确离线校验，不发网络请求。
  `True` 不当 integer，拒绝 NaN/Infinity、隐式类型转换、额外 answer keys。可复用 `contracts.validate_arguments()` 的受限 spawn 校验，但先增加 elicitation 子集白名单；该现有函数本身支持更宽 schema，不能直接当 form 子集判定。
  逐版本 wire 的 `properties` 是 `dict[str, Any]`，不能仅通过 Pydantic envelope 就断言严格表单兼容。[现代 wire][sdk-wire-modern]、[属性 schema 联合类型][sdk-wire-primitives]
- **大小：** 每 question message 8 KiB、schema 32 KiB、answer 16 KiB；整轮 input envelope 128 KiB；state 64 KiB；字符串输入和枚举选项均有独立数量/长度上限。
  先测有限 JSON/字节/复杂度，再执行 schema 工作进程；客户端校验用于体验，后端两次校验负责约束。超限终结，不截断 schema/answer/state。
- **轮次：** 最多 3 个 InputRequiredResult（包含 state-only），每轮最多 4 个问题、全调用最多 12 个；最多初始+3 次工具发送。
  state-only 退避 50→100→200→250ms（上限），仍算一轮和时间；多次表单校验失败另限每题 3 次，不无限延长 TTL。
- **时间：** 整次交互硬上限 300s，每题/批次人工等待最多 120s 且受剩余总时限限制；每活跃请求受 `config.call_timeout` 和剩余总时限共同限制。
  SDK 单轮 read timeout 不是整个多轮期限；现代 callback 在两次请求间等待，历史 callback 则还在原请求的 read timeout 内。
  历史不能简单“暂停客户端 timeout”：服务端/代理有自己的期限，超过即终结，不伪装可恢复。[单轮 timeout 定义][sdk-call]
- **租约/并发：** 现有 `_slot` 和 OAuth lease 的 TTL 可能短于人工等待；owner 需周期续租并有 generation/fencing 复核，续租失败立即停止。
  等待仍占有受控的每用户/全局交互名额，另限制每 run 一个可见批次；不能让多个 callback 覆盖同一个旧 pending_approval。
  SQLite 不跨等待持写锁。无 Redis 要求，owner 约 0.1–0.25s 异步轮询；不使用无限 `to_thread(threading.Event.wait)` 阻塞线程池。
- **取消/撤权：** stop、绑定撤销、工具停用、策略/schema/config/凭据变更、owner 租约失效都终结等待行与未消费回答，取消当前请求并关闭 client/transport。
  API 先标终态、owner 下轮 final CAS 再拦截；迟到回答拒绝，不因刷新浏览器/重复通知重新建调用。
  用户明确 decline/cancel 可按协议回传同一调用的负决议；本地撤权/超时则禁止再发送工具续传。负决议若允许发送也要经过权限复核，不能为了“通知远端拒绝”忽略撤权。
- **能力隔离：** 只允许已实现的 elicitation；不由表单输入授予 roots、sampling、宿主文件、云 API、任意 URL 抓取能力。
  整批含未支持请求先拒绝该批，不展示部分问题后再发现越权。采样/roots 属独立规划，现代探测与 E24 不等于可选交互全覆盖。[同表分派][sdk-dispatch]、[弃用/年代区别][doc-migration]

等待状态前端可重连并由专用 GET 恢复；运行上下文和 SDK 仍属于 owner，进程重启后本批仅展示 interrupted，不自动迁移。
远端 state TTL/密钥/身份绑定未知时不承诺重启恢复，更不承诺只因保存 SQLite input_id 就能重试原操作。[state 部署限制][doc-state]

## 7. 实际合成探针与验收限度

执行：`rtk proxy .venv/bin/python /tmp/tc-e24-input-design-20261113-hxi34fns/probe.py`。
结果：**18 / 18 断言通过**。脚本为本次研究单独编写；只 import 官方 SDK/标准库，不初始化 TC manager/config/存储，不使用真实 Token、BOT 或用户输入。
报告：`/tmp/tc-e24-input-design-20261113-hxi34fns/results.json`；来源清单：同目录 `official-*-fetch.json`、`official-git-blob-verification.json`。

| 探针组（完整名称在 results.json） | 实测结果 |
|---|---|
| modern_auto_two_rounds | 2 次回答，3 次工具 handler，模拟副作用 1 次；外层 policy check 仅 1 次，原参数/state 对应不变 |
| modern_auto_revoke_in_answer / modern_manual_revoke_in_answer | 自动：撤权后仍第 2 次 handler、效果 1；显式 session 循环：第 2 次 check 拒绝，handler 1、效果 0 |
| modern_auto_state_only_no_callback / modern_manual_state_only_final_guard | 自动：callback 0、handler 2；显式循环：退避后复核拦截，handler 1、效果 0 |
| modern_auto_batch_entry_guard_gap / modern_manual_batch_final_guard | 同批两个回调入口均检查仍不足；显式整轮最终检查使效果从 1 降为 0 |
| modern_auto_header_mismatch_resend / modern_session_header_mismatch_no_resend | 高层自动 list 2/call 2，变更定义后继续；session API list 1/call 1，原样抛 `-32020`，效果 0 |
| legacy_accept / legacy_decline / legacy_cancel | 实际 legacy 协商 `2025-11-25`；同一 callback 生效，均只有 1 次 tools/call；合成服务 accept 效果 1，负决议 0 |
| legacy_revoke_before_callback_return | 回调在返回答案前查权限，返回安全 ErrorData，客户端获 `-32600`，效果 0 |
| modern_state_only_round_cap | SDK cap=2 时 handler 共 3 次，随后 `InputRequiredRoundsExceededError`，无模拟效果 |
| modern_manual_cancel_wait / modern_manual_timeout_wait | 等待被取消/60ms 超时后无第 2 次 handler，callback finally 完成，效果 0 |
| legacy_timeout_wait_cleanup | 超时后、client 关闭前 callback 尚未结束；退出 client 后 finally 完成，效果 0；证明需清理整个 session |
| modern_callback_does_not_validate_question_schema | `{"ok":"not-a-boolean"}` 到达故意不校验的低层合成 handler；说明客户端需自校验，非声称官方高层 resolver 不校验 |

**证据边界：** 现代为同进程 DirectDispatcher，历史为同进程 InMemoryTransport / JSONRPCDispatcher；无 TCP、HTTP/SSE/stdio、真实 OAuth、跨 worker 或浏览器交互验收。
低层 Server 未加密 synthetic state；只验证 API/循环/回调顺序，不验证服务端 state 加密、业务幂等、数据库 CAS 或密钥轮换。
探针的“副作用”仅内存计数器，负决议不产生效果是合成服务自身的处理，不能外推到不可信供应商。
临时目录可能被系统清理；文档表格保留结果，实际产品验收需新增隔离测试。

实施验收至少包括：现代真实 localhost HTTP 连续输入/负决议/state-only/漂移、历史 HTTP 与 SSE callback、双 worker 响应/原 owner 消费、跨完整身份/BOT/委派/attempt/suite 拒绝、密文交换 AAD 失败、第一次回答 CAS、撤权/超时/取消/owner 退出后迟到回答、所有租约与连接清理。
现有 E21–E23 及其 838 passed / 2 skipped 由主线程记录；本次 18 个 SDK 断言单列。本研究未修改产品代码，主线程的 E24 接入及验收另行记录；未提交或推送。

## 8. 接入后的真实本机 TCP 专项（2026-11-13）

按后续授权仅新增 `tests/test_extensions_input_protocol.py`，复用 `test_extensions_mcp.py` 的真实 Uvicorn loopback TCP peer、临时 SQLite、身份与连接 fixture。
通过 `Resolve + Elicit` 注册额外合成工具；现代使用 `mode="auto"` 并断言实际协议为 `2026-07-28`，历史实际协议为 `2025-11-25`。
观察公共 server middleware 接收到的真实 tools/call 数量与请求 ID，独立 store/vault 回答输入，未改产品实现或既有 fixture。

执行：`rtk proxy .venv/bin/python scripts/run_isolated_checks.py pytest -q tests/test_extensions_input_protocol.py --tb=short`。
结果：**17 passed in 14.26s**。

- 9 例：现代 HTTP、历史 HTTP、历史 SSE 各覆盖 accept/decline/cancel。现代 accept 共两次协议调用、工具体一次；历史 accept 仅原调用、工具体一次。负决议均无工具副作用，现代不发续传；历史 unwrapped resolver 返回正常 `isError` 工具结果。
- 2 例：无 `input_context` 时不收集输入且不执行工具体。
- 2 例：用户回答前修改远端工具定义，现代续传和历史 callback 返回前均被阻断，第二次工具调用未发生。
- 2 例：等待中取消任务，迟到回答被拒，SDK 调用结束并清理输入/租约。
- 2 例：现代 state-only 后撤销工具策略阻断续传；state-only 后正常表单确认则共三次协议调用、工具体一次。

用例核对协议调用的原参数不变；全部用例检查输入记录不再待处理、短期答复密文清除、无有效调用租约。
该结果验证当前 runtime + SDK + TCP HTTP/SSE + 临时输入存储链；第二 store 位于同一测试进程，不作为双 API worker HTTP 验收。
尚未覆盖真实 OAuth/Token 刷新、stdio、浏览器 Inbox、父 Agent/委派 ContextVar 传递、服务端崩溃恢复和生产环境。
第 7 节 SDK-only 的 18 个断言与这里的 17 个产品专项分开统计，不累计到主线程已有通过数。

## 9. E24 新后端定向安全复审（2026-11-13）

历史记录：本节保留拒绝窗口修复前及磁盘满时的证据；最新修复与补验结果见第 10 节。
本次仅补本文件与独占 `tests/test_extensions_input_protocol.py`，不修改产品代码、运行配置或其他测试。
第 8 节是此前 17 项基线；本节扩展结果为 **44 passed in 26.72s**，不是再增加 44 项，也不与第 7 节 SDK-only 18 项相加。
同一隔离命令随后加入两项包配额用例，收集到 46 项；该轮 **46 errors in 10.38s，全部发生在临时 SQLite fixture 初始化**，错误为 `sqlite3.OperationalError: database or disk is full`，不是产品断言失败，也不算通过。
当时宿主 `df` 仅余 216 MiB；仅清理本次已结束的 protocol 临时目录 `pytest-124/125`（约 28 MiB），暂停新测试，未清理其他任务目录或 Docker。两项新增包配额用例保留但明确未验证。

### 已确认的结果与语义边界

| 项目 | 证据与结论 |
|---|---|
| OAuth 刷新后的交互 | **2 项 TCP 通过**，现代/历史 HTTP：真实调用合成授权码/刷新端点，过期 Token 在本次工具连接初始化时刷新，`credential_version` 增加后输入仍能接受并执行一次；现代协议调用两次，历史一次。目录仅为探针安排保存到刷新前版本，没有在交互前另做 discover 掩盖此问题。[owner 合法写入版本](../core/extensions/oauth.py#L60)、[执行基线](../core/extensions/mcp_runtime.py#L265) |
| 等待期间撤权和授权继承 | **6 项 TCP 通过**：现代/历史各验证工具策略停用、实际委派 BOT 绑定删除、显式凭据更换。使用真实 `ExtensionRun.check()`，问题显示继承根 run/BOT，guard 复核实际委派 BOT；第二 store 撤权后无工具体效果、无现代续传，迟到答案被拒。[上下文捕获](../core/extensions/agent_tools.py#L24)、[绑定复核](../core/extensions/agent_tools.py#L43) |
| 资源/提示输入 | **12 项 TCP 通过**：resource template / prompt × 现代/历史 HTTP × accept/decline/cancel。现代通过 `InputRequiredResult` 和 `ctx.input_responses`，历史通过 `Context.elicit()`；正向仅完成一次，现代负决议不续传，历史负决议按本次合成服务返回 refusal。不是只测试工具后推断其他方法支持。[官方方法边界][doc-other-methods]、[TC read](../core/extensions/mcp_runtime.py#L352) |
| mixed 请求预检 | **2 项 TCP 通过**：同轮先放合法表单，再放 roots 或 sampling。整批拒绝，数据库没有创建任何输入行，无工具体效果；不因允许 elicitation 而授予宿主文件或模型调用。[整批类型预检](../core/extensions/interaction.py#L114)、[SDK 分派][sdk-dispatch] |
| 输入创建配额失败 | **2 项 TCP 通过**：真实元数据事务配额可容纳调用租约但容不下输入的保留槽；现代/历史都终止，没有遗留待处理行、密文或有效租约。历史回调异常可被包装为安全 UpstreamError，不能要求两代异常类型相同。[输入创建](../core/extensions/inputs.py#L225)、[事务回滚](../core/extensions/store.py#L149)、[连接 finally](../core/extensions/mcp_runtime.py#L122) |
| legacy 拒绝/取消与 later requests | **新增 3 项 TCP 通过**：用户回答 `decline/cancel` 后，旧输入已终态、prompt/answer 密文已删；合成远端仍能在同一次 tools/call 内发第二题，得到不同 input_id。取消整个调用任务时，刻意忽略 courtesy cancel 的远端再发题也不能创建第二条等待，迟到答案拒绝。不是旧等待/旧答案被恢复。[callback finally](../core/extensions/interaction.py#L43)、[活动窗口](../core/extensions/interaction.py#L90)、[SDK 取消][sdk-cancel] |

**修复前发现：legacy 单题 `cancel` 后仍可再次收集输入。** 当时现代 `cancel` 直接终止显式循环，历史 `cancel/decline` 作为该题响应返回，远端可再提问，受总时限和最多 8 次请求限制。
这一差异已交主线程处理，第 10 节验证主线程以 `interaction.refused` 关闭后续输入窗口的修复；本研究未改产品实现。
本探针没有发现旧答复复用、取消任务后遗留可续传等待、或上述撤权后继续执行；也不保证不可信远端尊重拒绝、回滚此前效果或不绕过自己的业务校验。[协议结果语义][doc-elicit]

**默认 callback 不是默认 decline。** 固定 SDK `_default_elicitation_callback()` 返回 `ErrorData(INVALID_REQUEST, "Elicitation not supported")`；没有 callback 不能当作用户主动 `decline`，更不能算作已完成输入支持。[固定默认回调][sdk-default-callbacks]
本次已重新比较安装 `session.py` 与固定官方缓存，逐字节相同，SHA-256 `17895bd7fc0b98fd78f1ec48be89a3f27dca483f587cb32a4298ad9a6ba347eb`。
表单 `default` 是显示元数据；`checked_form()` 不补值，`validate_answer()` 对 required 与本地格式校验，缺失 required 不因 default 通过；此项为本次静态核验及现有存储专项源码证据，不另记本轮通过数。[默认值与校验](../core/extensions/inputs.py#L42)、[既有默认值用例](../tests/test_extensions_inputs.py#L165)

### 已修链路的只读复核与剩余验证

已静态确认：问题 message/schema/URL 与答案均 seal，答案 AAD 绑定记录 payload；owner 在 `anyio.to_thread.run_sync(inputs.take, ...)` 中再次验证答案；消费/关闭均删除 prompt 与 answer 密文；retention 的到期输入清理按 limit 取批。44 项 TCP 专项均断言结束后无待处理输入、无 prompt/answer 密文、无有效 extension lease。
这不把 retention、密钥轮换或真实跨进程响应当作本轮 TCP 已测。[seal/begin](../core/extensions/inputs.py#L225)、[消费校验/删除](../core/extensions/inputs.py#L326)、[off-loop/清理](../core/extensions/interaction.py#L67)、[有界过期清理](../core/extensions/retention.py#L35)

本次读取的关键工作区源码 SHA-256：`interaction.py=e4352ff2ede159b629c6783f25f9c86ae1e7d31b3867785f66fb8f8d0ce8990c`；`inputs.py=acb57736e2ecb7f03fa90ac40538f903c48112a29e267998f3942b56dca8fe29`；`oauth.py=b0123613c38a0437b75d1b306f2a5ed413b6eafa2c0b09342f7ae9637e3278e3`；`mcp_runtime.py=007126bf775570a13735adebe2b62fc126e3aeaf7d0c157280413f209019d972`。主线程并行实施，后续变更需按函数/新哈希重核，不能将这些静态快照自动视为后续代码验收。

当时未验证项（第 10 节已补验）：新增 `test_tcp_package_quota_failure_during_wait_does_not_block_finally[accept/cancel-task]` 因 diskfull 未进入测试体；其目标是已有包额度超限且新增 reserve 回滚时，输入消费/取消和 finally 仍能缩减记录。静态 `enforce_quotas()` 允许既有超额指标不增加的事务，但不能代替动态结果。[配额规则](../core/extensions/quotas.py#L178)
OAuth 是本机合成 HTTP 端点，未接外部供应商/真实凭据/浏览器；第二 responder store 与 owner 在同一测试进程，不算多 API worker 验收。未测 Inbox 浏览器、主 Agent 父子进程完整授权继承、实时角色撤销、stdio 输入、owner 崩溃恢复、物理磁盘满时的清理保证或远端副作用回滚。未提交或推送。

## 10. legacy 拒绝窗口修复与包配额补验（2026-11-13）

主线程在 `McpInteraction` 增加 `refused`：首次 decline/cancel 正常回协议，同时关闭本 invocation 后续输入窗口；后续 callback 立即返回 `INVALID_REQUEST`，不再创建问题。现代负决议仍不发续传。[当前入口与拒绝标记](../core/extensions/interaction.py#L45)
本次只调整原两项 retry-question 测试，未改产品或其他测试用例。合成 legacy 服务在首次负决议后故意再调用一次 `Context.elicit()`，确认收到真实 wire 错误 `MCPError.code == INVALID_REQUEST`；原问题终态、prompt/answer 密文已删除，数据库始终仅一条输入记录、无新 pending，旧输入再答被拒，effects 为 0。[两项回归](../tests/test_extensions_input_protocol.py#L518)
这关闭后续交互权限，不保证终止远端自身的任意业务代码或回滚远端效果。

完整专项只跑一次：`rtk proxy .venv/bin/python scripts/run_isolated_checks.py pytest -q tests/test_extensions_input_protocol.py --tb=short`，结果 **46 passed in 25.94s**。
两项包配额单独补验：`rtk proxy .venv/bin/python scripts/run_isolated_checks.py pytest -q tests/test_extensions_input_protocol.py -k package_quota_failure --tb=short`，结果 **2 passed, 44 deselected in 1.83s**；这两项已包含在 46 项内，不额外累加。
已动态确认：已有包 reservation 超限、第二次 reserve 因配额失败回滚后，正常输入消费和任务取消两条路径都能完成 finally 清理，无待处理输入、prompt/answer 密文或有效租约。[包配额专项](../tests/test_extensions_input_protocol.py#L618)
此前单独补验的首次尝试在隔离源码复制阶段再次 `ENOSPC`，尚未进入 pytest；保留为环境失败记录，不算产品失败或通过。上述成功结果取代第 9 节两项包配额“当时未验证”的状态。

本次读取 `interaction.py` SHA-256 为 `0a127a643f75bc1598fe41d07d5e82eb9df0272be83cbfde69fb704fbfea9c89`；测试文件 SHA-256 为 `72a336459593d4c13d55877bb8be33c68ed972709f576b9a757b4de79fd93158`。
第 9 节的合成 OAuth、同进程双 store、未测浏览器/生产/物理磁盘满清理等证据限制继续有效。本轮未扩大研究范围；仅改独占测试与本设计文档，未提交或推送。

## 11. E24 当前整批验收汇总（2026-11-13）

前述研究已接入 `inputs.py / interaction.py / mcp_runtime.py`、根 Agent invocation 上下文、API 及正式 Inbox。第 8–10 节为研究人员各阶段证据，不自动外推到整批；以下由主线程另行验证：

- **全部 55 个测试模块逐批隔离通过，933 passed / 2 skipped，229.26s**。不是单一 pytest 进程全量通过；一次单进程全量因 diskfull/ENOSPC 产生 41 failed / 120 errors，原失败保留。115 项受影响专项和本文件 46 项 TCP 已包含在 933 项内。
- **保留的锁定 Python 3.11.11 / 3.12.9 环境，各 161 项通过**，六个受影响模块逐批执行；前序干净创建证据单列，不声称本批重新创建了环境。
- **前端真实 TSX 审查/输入卡片/Inbox 分别 3/55/6 项通过**。实际浏览器使用合成 MCP + 正式 runtime/Inbox，验证现代确认效果一次、历史拒绝无新效果；首次现代取消遇磁盘满明确失败，清理后在最终源码重新验证取消及页面刷新后取消，无续传、pending=0；390×844 无溢出。最终 bundle `index-CW96IYbc.js`。
- **最终 Docker 双 worker HTTP 未验收**。daemon `metadata_v2.db` 只读导致最终构建失败；较早镜像不含最后 Inbox/legacy 拒绝修复，不能替代。未重启 Docker、用户容器或全局清理数据。

新 SQLite 通道有真实 spawn 争答/原 owner 消费证据，但第 8–10 节 TCP responder 是同进程第二 store，不能混作双 HTTP worker；浏览器也不是带真实模型的完整 Agent/委派生产验收。旧 AgentRun/业务审批的进程内状态未在本批整体改造；owner 失联不自动迁移或重放，物理磁盘满时清理仅尽力而为，待恢复后维护补偿。Linux/OIDC、真实供应商、stdio 输入和故障/压力验收仍按主矩阵逐项处理。

[sdk-tag]: https://api.github.com/repos/modelcontextprotocol/python-sdk/git/ref/tags/v2.3.0
[doc-mechanism]: https://github.com/modelcontextprotocol/python-sdk/blob/2118f14f8a19bc158d8a1cf90af58d85d187f849/docs/handlers/multi-round-trip.md#L9-L18
[doc-other-methods]: https://github.com/modelcontextprotocol/python-sdk/blob/2118f14f8a19bc158d8a1cf90af58d85d187f849/docs/handlers/multi-round-trip.md#L34-L46
[doc-manual]: https://github.com/modelcontextprotocol/python-sdk/blob/2118f14f8a19bc158d8a1cf90af58d85d187f849/docs/handlers/multi-round-trip.md#L48-L86
[doc-state]: https://github.com/modelcontextprotocol/python-sdk/blob/2118f14f8a19bc158d8a1cf90af58d85d187f849/docs/handlers/multi-round-trip.md#L88-L158
[doc-elicit]: https://github.com/modelcontextprotocol/python-sdk/blob/2118f14f8a19bc158d8a1cf90af58d85d187f849/docs/handlers/elicitation.md#L97-L145
[doc-migration]: https://github.com/modelcontextprotocol/python-sdk/blob/2118f14f8a19bc158d8a1cf90af58d85d187f849/docs/migration.md#L2790-L2799
[sdk-client-options]: https://github.com/modelcontextprotocol/python-sdk/blob/2118f14f8a19bc158d8a1cf90af58d85d187f849/src/mcp/client/client.py#L300-L361
[sdk-call]: https://github.com/modelcontextprotocol/python-sdk/blob/2118f14f8a19bc158d8a1cf90af58d85d187f849/src/mcp/client/client.py#L756-L850
[sdk-driver]: https://github.com/modelcontextprotocol/python-sdk/blob/2118f14f8a19bc158d8a1cf90af58d85d187f849/src/mcp/client/_input_required.py#L23-L127
[sdk-context]: https://github.com/modelcontextprotocol/python-sdk/blob/2118f14f8a19bc158d8a1cf90af58d85d187f849/src/mcp/client/session.py#L197-L238
[sdk-default-callbacks]: https://github.com/modelcontextprotocol/python-sdk/blob/2118f14f8a19bc158d8a1cf90af58d85d187f849/src/mcp/client/session.py#L249-L277
[sdk-dispatch]: https://github.com/modelcontextprotocol/python-sdk/blob/2118f14f8a19bc158d8a1cf90af58d85d187f849/src/mcp/client/session.py#L1337-L1388
[sdk-session-constructor]: https://github.com/modelcontextprotocol/python-sdk/blob/2118f14f8a19bc158d8a1cf90af58d85d187f849/src/mcp/client/session.py#L404-L422
[sdk-session-call]: https://github.com/modelcontextprotocol/python-sdk/blob/2118f14f8a19bc158d8a1cf90af58d85d187f849/src/mcp/client/session.py#L1052-L1109
[sdk-capabilities]: https://github.com/modelcontextprotocol/python-sdk/blob/2118f14f8a19bc158d8a1cf90af58d85d187f849/src/mcp/client/session.py#L614-L649
[sdk-example]: https://github.com/modelcontextprotocol/python-sdk/blob/2118f14f8a19bc158d8a1cf90af58d85d187f849/docs_src/mrtr/tutorial002.py#L1-L22
[sdk-elicit-validation]: https://github.com/modelcontextprotocol/python-sdk/blob/2118f14f8a19bc158d8a1cf90af58d85d187f849/src/mcp/server/elicitation.py#L103-L143
[sdk-types-elicit]: https://github.com/modelcontextprotocol/python-sdk/blob/2118f14f8a19bc158d8a1cf90af58d85d187f849/src/mcp-types/mcp_types/_types.py#L1950-L2040
[sdk-types-input]: https://github.com/modelcontextprotocol/python-sdk/blob/2118f14f8a19bc158d8a1cf90af58d85d187f849/src/mcp-types/mcp_types/_types.py#L2074-L2104
[sdk-wire-modern]: https://github.com/modelcontextprotocol/python-sdk/blob/2118f14f8a19bc158d8a1cf90af58d85d187f849/src/mcp-types/mcp_types/_v2026_07_28/__init__.py#L105-L185
[sdk-wire-legacy]: https://github.com/modelcontextprotocol/python-sdk/blob/2118f14f8a19bc158d8a1cf90af58d85d187f849/src/mcp-types/mcp_types/_v2025_11_25/__init__.py#L1788-L1820
[sdk-wire-primitives]: https://github.com/modelcontextprotocol/python-sdk/blob/2118f14f8a19bc158d8a1cf90af58d85d187f849/src/mcp-types/mcp_types/_v2026_07_28/__init__.py#L1666-L1676
[sdk-cancel]: https://github.com/modelcontextprotocol/python-sdk/blob/2118f14f8a19bc158d8a1cf90af58d85d187f849/src/mcp/shared/jsonrpc_dispatcher.py#L421-L458
