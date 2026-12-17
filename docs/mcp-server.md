# TC Studio Cloud MCP Server

`core/mcp_server` 将 TC Studio 的腾讯云多业务接口能力（Catalog 文档、公共规范、请求签名预览、真实调用、云直播推拉流签名）封装为**完全脱离内置 AI 智能体（`smolagents`）**的标准 MCP Server，供 Claude Code、Cursor、Codex、Antigravity 或任意兼容 MCP 的本地智能体直接接入。

## 核心设计特点

1. **共享云能力底座（零智能体依赖）**：与内置智能体共同复用 `core/cloud_policy.py`（`service/Action` 统一解析、词法权限分级、Fail-Closed 策略评估、预览脱敏、公共规范检索）、`core/registry.py`、`core/cloud_client.py` 与 `core/persistence.py`，不导入 `smolagents`、`AgentEngine` 或 `BotManager`。
2. **三档权限模式（Fail-Closed）**：
   - `readonly`（默认）：仅放行 `Describe / Get / List / Query / Search / Check / Fetch / Pull` 等词法只读接口与签名预览，拦截一切写操作与高危接口。
   - `standard`：放行只读接口与常规配置/发送/创建写接口，继续拦截删除、解散、销毁、封禁等高危接口。
   - `full`：在受控条件下放行全部已注册接口；当 `require_high_risk_confirmation=true`（默认）时，调用高危接口必须显式传入 `confirm_high_risk=true`。
   - **未注册接口**：Fail-Closed（一律判定为高危并拒绝调用）。
3. **服务、接口与环境级精细控制**：
   - `allowed_services`：限制开放的云产品（如 `["live", "im"]`，空列表表示不限服务）。
   - `allow_apis`：接口白名单（支持通配符，如 `live/Describe*`、`tim_114*`、`*Stream*`；非空时仅放行命中白名单的接口）。
   - `deny_apis`：接口黑名单（最高优先级，随时覆盖白名单与模式）。
   - `dry_run_only`：全局只演练不发包，强制所有调用仅返回脱敏后的请求预览与 cURL。
   - `env_id` / `allowed_env_ids`：固定默认云环境或限制单次调用可切换的环境白名单（绝不向工具返回密钥）。
   - `expose_direct_tools`：当设置精确白名单且命中数量在 `1..20` 个时，自动把每个命中 API 额外注册为 `tc_<api_id>` 独立直连工具，方便小范围任务开箱即用；默认仍由 Meta-Tools 覆盖全量目录。
   - **全量调用审计**：每次 `invoke_cloud_api` 都会向 `SqliteAuditStore` 写入只含元数据的审计记录（`mcp_server.cloud.invoke`，区分 `SUCCESS` / `DRY_RUN` / `BLOCKED` / `ERROR`，不记录请求体与密钥）。
4. **双运行形态**：
   - **独立进程**：`stdio`（适合本地 IDE/CLI 启动子进程）或 `streamable-http`（适合独立网关服务）。
   - **FastAPI 挂载**：随主服务挂载在 `/mcp`，受同一套 `AuthenticationMiddleware` 鉴权保护，并支持通过 Web 设置页「MCP Server 开放网关」实时修改与热同步策略。

## 暴露的 MCP 能力

- **Resource**：`tc://policy` —— 读取当前有效策略 JSON 与目录开放覆盖统计。
- **Meta-Tools（8 个）**：
  1. `list_cloud_services` —— 列出已注册云产品及当前策略开放统计
  2. `list_cloud_environments` —— 列出可用云环境摘要（仅返回 ID/名称/标签与已配置服务标志，绝不返回密钥）
  3. `search_cloud_apis` —— 按关键词、服务或权限等级检索接口目录
  4. `get_cloud_api_doc` —— 查询接口请求参数、示例与策略判定详情（兼容 `service/Action` 前缀形式）
  5. `get_cloud_common_specs` —— 查询云产品公共请求头、公共结构（structs）、错误码（errors）与附录（mappings）
  6. `preview_cloud_api` —— 组装签名参数并返回脱敏预览（不发真实网络请求，支持按白名单传 `env_id`）
  7. `invoke_cloud_api` —— 受策略控制的统一执行入口（支持 `dry_run`、`confirm_high_risk` 与按白名单传 `env_id`，自动记审计日志）
  8. `generate_live_stream_urls` —— 本地计算云直播 RTMP/WebRTC 推流与 FLV/HLS 播放鉴权 URL
- **Direct Tools（可选）**：开启 `expose_direct_tools` 且白名单精确匹配 `1..20` 个接口时，动态注册 `tc_<api_id>`。

## 启动与配置方式

### 1. 独立运行（stdio / HTTP）

```bash
# 只读模式运行 stdio 网关（适合 Claude Code / Cursor）
.venv/bin/python tc_mcp_server.py --mode readonly --services live,im

# 仅查看当前有效策略与放行覆盖统计
.venv/bin/python tc_mcp_server.py --no-store --mode readonly --services live --allow-api "live/Describe*" --print-policy

# 启动独立 Streamable HTTP 网关
.venv/bin/python -m core.mcp_server --transport streamable-http --host 127.0.0.1 --port 8765 --mode standard --services live
```

### 2. 策略优先级（从低到高）

1. 默认安全值（`enabled=true`, `mode="readonly"`, `require_high_risk_confirmation=true`）
2. SQLite 持久化策略（`SqliteAppSettingsStore` key: `mcp_server.policy.v1`，可用 `--no-store` 跳过）
3. JSON 配置文件（`--config path/to/policy.json` 或环境变量 `TC_STUDIO_MCP_CONFIG`）
4. 环境变量：`TC_STUDIO_MCP_ENABLED`、`TC_STUDIO_MCP_MODE`、`TC_STUDIO_MCP_SERVICES`、`TC_STUDIO_MCP_ALLOW_APIS`、`TC_STUDIO_MCP_DENY_APIS`、`TC_STUDIO_MCP_DRY_RUN`、`TC_STUDIO_MCP_REQUIRE_HIGH_RISK_CONFIRMATION`、`TC_STUDIO_MCP_EXPOSE_DIRECT_TOOLS`、`TC_STUDIO_MCP_ENV_ID`、`TC_STUDIO_MCP_ALLOWED_ENV_IDS`
5. CLI 参数：`--mode`、`--services`、`--allow-api`、`--deny-api`、`--dry-run`、`--expose-direct-tools`、`--no-high-risk-confirm`、`--env-id`、`--allowed-envs`

### 3. 本地智能体接入示例

**stdio 模式（Claude Desktop / Claude Code / Cursor）**：

```json
{
  "mcpServers": {
    "tc-cloud": {
      "command": "/Users/wifibaby4u/IdeaProjects/tim/.venv/bin/python",
      "args": [
        "/Users/wifibaby4u/IdeaProjects/tim/tc_mcp_server.py",
        "--mode",
        "readonly",
        "--services",
        "live,im"
      ],
      "cwd": "/Users/wifibaby4u/IdeaProjects/tim"
    }
  }
}
```

**FastAPI 挂载 Streamable HTTP 模式**：

```json
{
  "mcpServers": {
    "tc-cloud-http": {
      "type": "streamable-http",
      "url": "http://127.0.0.1:8000/mcp"
    }
  }
}
```

> 若主服务启用了 OIDC / API Key 鉴权，HTTP 请求 `/mcp` 同样需要在请求头携带有效的认证凭据。
