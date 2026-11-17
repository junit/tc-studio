# E30：Python / 容器脚本合成验证与生产边界

更新：2026-11-13。本文对应当前工作区，保持单机多进程、共享本机 SQLite；真实 Docker、Linux 生产隔离与 OIDC 单独验收。这里的“通过”只表示给定合成用例符合预期，不改变技能的业务 `validation_status=not_run`。

## 一、审查全景评估与证伪结论表

| 风险维度 | 审查假设 / 潜在风险点 | 检验方法与实测结论 | 严重级别 | 处置建议与状态 |
|---|---|---|---|---|
| 沙箱与凭据 | 新增 Bash/Node 验证是否绕回宿主执行、带入环境或发布测试文件 | 【部分证实】产品复用固定 digest 容器执行器；本机合成 CLI 验证固定参数、无凭据环境、限时与清理请求。真实 Docker 创建仍失败，不能据此证明内核隔离 | P0 假设未证实；容器验收待补 | 不添加宿主 fallback；测试文件只返回数量/字节数，不进入会话工作区 |
| 鉴权与门禁 | 登记是否即执行，或直接调用 execute 就能跳过确认 | 【证伪为假警报】登记不创建进程；缺失/错误确认返回 403，改用例返回 422，确认绑定 job/目标/套件/运行时；operator 与能力仍受校验 | P1 假设已拒绝 | 手工验证使用专用确认步骤；不会授权 Agent，Agent 仍需本次 `extension_script` 审批 |
| 并发与状态机 | 过期后被继续领取、取消检查短暂失效、旧 owner 取消接管者 | 【确凿证实】整合中复现租约取消状态未保持及旧 owner 边界不足；新增解析期间过期探针也证明必须事务内判断 | P2 | 已修复原子领取、持续取消标记、强制终态检查和带 lease_id 的停止；真实双 HTTP worker 通过 |
| 解析与资源炸弹 | 非对象入参、非有限 JSON、大结果/洪泛是否被当作成功 | 【证伪为假警报】复用有限 JSON 的 1–5 用例/32 KiB 单例/128 KiB 总量；布尔不同于数值、无效/超限输出不通过；已有文件边界仍由执行器复核 | P2 假设已拒绝 | 5 秒单例、18 秒整组调度预算；清理另有界，不重试 |
| 渲染与客户端 | 用例名/运行时名称中的 HTML 是否变成活动内容，失败后是否锁死 | 【证伪为假警报】真实浏览器 `<img ...>` 无 image 元素；171 项 TSX 回归含取消失败重试、过期、迟到响应、重复确认；390×844 无横向溢出 | P1/P2 假设已拒绝 | React 文本与只读 pre；运行时未知/停用仍可读历史，执行按钮停用 |
| 持久化与幂等 | 是否增加另一套文件结果存储或重复启动同一任务 | 【证伪为假警报】继续复用 SQLite `extension_jobs`、结果额度和完整身份；两个独立进程领取同一记录只有一次执行；另一个 HTTP worker 可取消 | P2 假设已拒绝 | 不存入参、期望值、stdout、stderr、文件名或正文；只保存摘要/状态/计数，原包保持不可变文件 |
| 供应链与环境 | 新运行时是否需要动态装库，最低 Python 是否可用 | 【部分证实】复用已锁定的 AnyIO/Pydantic 等依赖，3.11/3.12/3.13 回归通过；本批没有重建生产镜像 | P3，镜像验收未完成 | 不改锁文件、不执行 pip/npm 安装；额外 CLI 仍须部署方逐镜像验证 |
| 防御有效性 | 路径限制、源码摘要和运行时撤权是否只是静态假设 | 【确凿证实】路径穿越、脚本篡改、profile 改变/停用均被拒绝；反向删除两项 SQL 围栏产生预期 2 failed | P2 防御已验证 | 保留定向回归；本机协议、进程、浏览器与真实容器证据分开记账 |

## 二、核心确诊问题深度剖析（仅针对 P0 / P1）

本批没有新增可确诊的 P0/P1。先前接口仅接受 `.py`，因此“尚未提供非 Python 验证”是功能缺口，不能被描述成此前已存在的无确认容器执行漏洞。新入口没有取消原来的 Agent 审批、安装/绑定或身份边界。

真实容器、Linux/OIDC 和真实供应商仍缺最终验收证据，本结论不代表全仓不存在 P0/P1。用户会话和生产数据未用于本批测试。

## 三、P2 / P3 重点弹性与工程边界修复

### 1. 登记、确认和执行的完整调用链

```text
用户选择固定版本与脚本，填写合成用例
 → operator + skills/extensions 能力检查
 → asset/版本可见性、scripts/ 路径、Blob 大小/SHA 检查
 → SQLite 登记个人验证，预留 32 KiB 结果空间；不执行
 → 容器：展示本次版本、脚本、用例、profile 指纹和限时
 → 用户确认并提交 runtime_confirmation
 → 校验完整身份、用例摘要、目标及当前运行时
 → SQLite 写事务领取仍有效的 queued 任务
 → Python spawn 或每用例一个受控容器
 → 在途取消/撤权/版本/profile/租约检查
 → 再检查当前事实，仅原 owner 登记有界结果
```

入口：[API](../apis/extensions.py#L620)、[目标解析](../core/extensions/skill_review.py#L30)、[个人验证记录](../core/extensions/validations.py#L58)、[容器验证器](../core/extensions/container_validation.py#L40)、[实际 TSX](../web/src/components/panels/agent/SkillReviewPanel.tsx#L128)。

原 Python 目标/运行时协议保持兼容。容器目标增加 `executor=container`；运行时指纹包含固定镜像/launcher/command/后缀/超时的 profile 指纹、实际宿主 Python、验证器/执行器/worker/Blob/额度/stdio/权限相关实现及预算。profile 改名同样改变指纹，需要重新确认。

`confirmation_digest = SHA256([job_id, target, suite_digest, runtime])`。它表示调用者确认这个准确范围，不是身份令牌，也不是能够证明真人点击的密码学凭据；身份和权限仍由 API 验证。另一任务的确认值不能直接用于本任务。原始用例仅由浏览器在登记与执行两次请求中提供，服务器只持久化其摘要。

手工测试有意允许验证可见、尚未安装的固定版本，不需要先关联 BOT；测试不安装、不绑定、不获取 BOT 的云权限。Agent 真正使用时仍独立校验本人安装/当前 BOT 绑定并逐次审批。公共 BOT 的配置共享不会共享验证历史，记录以 issuer + tenant_id + subject 隔离，目标另绑定 asset_id。

### 2. 事务内检查过期，拒绝过时领取

[修复位置](../core/extensions/validations.py#L143)。确定性复现见 `test_expiry_during_resolution_is_checked_in_the_claim_transaction`：在首次读取合法任务后、解析目标的回调里将 `lease_until` 改成过去。修复后返回冲突，执行器调用次数为零。

原先先在 Python 判断时间，再调用允许恢复导入的通用 claim，解析期间过期的 queued 验证仍可能领取。验证没有恢复或重放语义，因此改为专属 CAS：

```python
with self.store.connection(write=True) as connection:
    now = time.time()
    claimed = connection.execute(
        "UPDATE extension_jobs SET state='running',lease_id=?,lease_until=?,updated_at=? WHERE id=? "
        "AND issuer=? AND tenant_id=? AND owner_subject=? AND operation='validation' "
        "AND state='queued' AND cancel_requested=0 AND lease_until>?",
        (lease, now + RUN_TTL, now, job_id, *scope_values(scope), now),
    )
    if not claimed.rowcount:
        raise ExtensionConflict("验证已执行、取消或过期，请创建新的验证")
```

锁内只进行有界 SQL 操作，读取当前时间在取得写事务之后；源码读取、Docker 检查和网络不持有该写锁。

### 3. 取消持续生效，旧 owner 不能停止接管者

[取消检查](../core/extensions/validations.py#L158) 每 100ms 核对事实。曾出现“第一次检查为取消，紧接着限频分支却返回 False”的窗口；现在任何取消、过期、owner 改变都保持 `revoked=True`，终态检查强制绕过限频。

[原 owner 停止](../core/extensions/validations.py#L179) 使用以下完整围栏，不能调用无 lease 条件的普通用户取消接口替代：

```sql
UPDATE extension_jobs
SET state='cancelled', cancel_requested=1, result_json=NULL,
    lease_until=NULL, updated_at=?
WHERE id=? AND issuer=? AND tenant_id=? AND owner_subject=?
  AND operation='validation' AND state='running' AND lease_id=?
```

`test_inflight_cross_store_cancel_revocation_and_expiry_withhold_results[replaced]` 在实际本机客户端运行期间换成 replacement-owner，断言旧执行已停止、接管记录仍 running、lease 未变且 cancel_requested 未被修改。它是故障注入，产品仍不提供验证任务自动接管/重放。

容器验证继续共用 Agent 的 `skill-container` 工作额度（每完整身份 1 / 全局 4），验证记录另限本人 1 / 全局 8。单例 5 秒、整组调度 18 秒，包含 inspect/start；`execute_script` 的 shielded finally 清理另限最多 12 秒。调度预算到期后不启动后续用例。每个用例新容器，失败不重试；容器本身还受部署 profile 的超时约束。

### 4. 结果与历史的准确含义

- JSON actual 最多 32 KiB；结果摘要与对比沿用 Python 的有限 JSON/数值规则，`true` 不等于 `1`。
- stdout、stderr、运行时异常正文及产出名称/字节正文不保存、不回显；只有用例名、状态、时长、actual 摘要及测试文件数量/总字节数入记录。
- 测试文件仍经过执行器的路径/类型/数量/大小检查，但不会调用会话 `save_file`，没有下载链接。页面表述为“未加入会话”，不会把发出 `docker rm` 请求写成已验证清理成功。
- 保留历史运行时快照。当前 profile 停用或缺失时仍可读历史，`matches_runtime=false`；同一资产下 Python/容器的历史分别对照各自当前执行器。
- CLI/镜像不可用、协议错误和超限可能统一显示执行失败；这不意味着业务断言本身错误，也不宣告 Docker 验收通过。无法确定原始执行效果时不重放。
- 运行时状态未知时页面禁用容器执行；取消失败可重试、已提出取消后不能再点确认。双击确认只发一次 execute；迟到响应不会恢复旧目标。

## 四、证伪为假警报的分析（False Positives Dismissed）

1. **“去掉 `.py` 筛选会自动执行任意宿主脚本”。** 服务端仍要求规范 `scripts/` 路径、真实包成员与大小/SHA，登记还要求当前部署存在唯一匹配 profile。`scripts/../../config.json`、无 profile 后缀、篡改内容分别有拒绝测试；UI 展示文件不授予执行权。
2. **“确认值本身就是通行证，可以跨用户/任务复用”。** 它只绑定一次范围；读/执行/取消仍按完整身份，execute 要求 operator、当前能力、准确套件与版本。真实两个 HTTP worker 使用相同 subject、不同 issuer/tenant 的反例都被拒绝。
3. **“测试一次成功会完成安装或真实业务认证”。** 测试后的本人安装仍不存在；旧业务字段不变，合成结果独立入 SQLite。文件计数不会产生会话文件或下载地址。
4. **“历史里的通过记录能替换当前执行器的结果”。** 脚本/版本匹配与运行时匹配分开显示。profile 改变/停用后旧记录还保留，但不能成为当前环境通过；跨目标和旧历史响应不能覆盖新终态。
5. **“只在同一线程测试过取消”。** 新增真实 spawn 双进程争同一任务，以及两台 Uvicorn HTTP worker：worker A 执行、B 拒绝重复执行并取消，最终零成功结果、一次启动和一次清理请求。该证据是本机进程/HTTP/编排证据，真实 Docker daemon 当前创建仍失败。
6. **“HTML 字符串必须过滤后才能渲染”。** 本页用 React 字符串和 pre，真实浏览器中的运行时名、用例名 `<img ...>` 没有生成 image 元素；没有进入 HTML/Markdown 解释器。

## 五、针对性回归测试用例清单（Automated Test Matrix）

| 用例 / 入口 | 必须保持的断言 |
|---|---|
| `test_registration_does_not_execute_and_confirmation_is_per_job_suite_and_runtime` | 登记零进程；缺确认/错误确认拒绝；用例篡改拒绝；另一 job 确认值不同 |
| `test_local_containers_get_fresh_workspaces_and_private_bounded_summaries` | 每用例独立名称/工作区；摘要/计数有界；不安装、不保存输入/输出/文件名；释放额度；已完成不能重放 |
| `test_changes_before_execution_never_start_a_process_and_disabled_history_stays_readable` | profile 改变、停用、源码篡改零进程；停用后可读旧结果并显示不匹配 |
| `test_mixed_history_checks_each_script_runtime_and_full_identity` | 同一资产 Python/容器各按当前运行时匹配；不同 issuer/tenant/subject 不读写本人记录 |
| `test_process_errors_are_redacted_not_retried_and_reclaim_slots` | 启动失败/输出洪泛不通过；不泄露异常；一次执行、清理请求和额度释放 |
| `test_case_and_total_deadlines_reap_client_and_never_start_remaining_cases` | 调度预算耗尽后不启动下一用例；客户端终止并请求容器清理 |
| `test_inflight_cross_store_cancel_revocation_and_expiry_withhold_results` | cancel/permission/profile/lease/replaced 五种在途事件均停止；旧 owner 不改接管者 |
| `test_boolean_mismatch_oversize_and_invalid_json_are_not_certified` | 布尔/数值不同；无效 JSON/超大结果不认证成功 |
| `test_two_independent_processes_execute_a_confirmed_job_once` | 两个真实 spawn 共享 SQLite，单个 job 只启动一次 |
| `test_actual_node_launcher_is_used_when_profile_provides_it` | 实际本机 Node 合成脚本按相同 stdin/stdout JSON 协议返回；不是 Docker 内 Node 证明 |
| `test_container_validation_api_explicit_consent_private_results_and_disabled_history` | 403/422/409、路径攻击、测试文件不发布、完整身份隔离和停用历史 |
| `test_container_validation_api_operator_revocation_and_expiration_do_not_execute` | 非 operator 与过期请求零进程 |
| `test_expiry_during_resolution_is_checked_in_the_claim_transaction` | 解析之后过期不能领取，执行器零调用 |
| `test_two_tcp_workers_confirm_claim_and_cancel_one_container_invocation` | 真实 TCP、两 HTTP 进程、本次确认、重复执行拒绝、另一 worker 取消与零结果 |
| `web/scripts/test-skill-review.mjs`，13 项 | 原 Python 3 项保持；容器确认/顶部和记录行取消、运行时未知/停用、双击、过期、取消失败重试及迟到登记 |
| `web/scripts/test-extension-sources.mjs`，6 项 | 真实管理页把容器脚本和当前 profile 传给验证页；原来源/Agent 专用审批保持 |
| `test_real_container_validation_records_opt_in` | 显式提供固定合成镜像后，真实容器完成确认后的记录/文件边界/名额释放；当前默认跳过 |
| `test_real_skill_container_limits_and_cleanup_opt_in` | 原实际容器资源和清理验收；当前默认跳过 |

Docker 恢复可写后，在合成源码副本设置 `TC_STUDIO_TEST_SKILL_IMAGE`，执行这两个 opt-in 用例，并补最终镜像双 worker、超时/崩溃/孤儿容器与压力验收。当前独立创建探针仍 exit 125 / overlay2 只读；不修改、重启或清理用户容器。

最终 Python/TSX 数字、源码指纹、实际浏览器和预期反向失败见 [E30 实施验收](EXTENSION_IMPLEMENTATION.md#e30-非-python-合成验证验收2026-11-13)。部署操作见 [运行说明](EXTENSION_OPERATIONS.md#版本比较与合成验证)，剩余完整目标见 [完成核对](EXTENSION_COMPLETION_AUDIT.md)。本批不引入 Redis 或 PostgreSQL，也不承诺旧 AgentRun/审批通道跨 worker 自动接续。

取消清理的 API 语义已对照 [AnyIO cancellation/finalization](https://anyio.readthedocs.io/en/stable/cancellation.html)：取消后的 await 必须在有界 shield 中执行。当前 Docker 实际隔离仍须独立验收，文档语义不替代运行证据。
