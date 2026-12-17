"""Tests for the decoupled TC Studio Cloud MCP Server (`core/mcp_server`)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from core.agent.risk import resolve_api
from core import auth
from core.mcp_server.policy import (
    MAX_DIRECT_TOOLS,
    CloudMcpPolicy,
    classify_api_access,
    evaluate_api_access,
    load_policy,
    load_policy_from_store,
    resolve_direct_tool_apis,
    save_policy_to_store,
    summarize_policy_coverage,
)
from core.mcp_server.server import _redact_preview, build_mcp_server
from core.registry import registry

_PROJECT_ROOT = Path(__file__).resolve().parent.parent


class _FakeCloudClient:
    """Minimal deterministic UniversalCloudClient stand-in for MCP gateway tests."""

    def __init__(self, config: dict[str, Any] | None = None) -> None:
        self.config = config or {}
        self.invoked: list[dict[str, Any]] = []

    def generate_preview(self, api_id: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        return {
            "api_id": api_id,
            "preview_url": "https://console.tim.qq.com/v4/openim/sendmsg?sdkappid=1&usersig=SECRET_USERSIG&random=12",
            "curl_command": (
                "curl -H 'Authorization: TC3-HMAC-SHA256 Credential=ak/date/live/tc3_request, "
                "Signature=SECRET_SIG_HEX' https://live.tencentcloudapi.com/"
            ),
            "headers": {
                "Authorization": "TC3-HMAC-SHA256 Credential=ak/date/live/tc3_request, Signature=SECRET_SIG_HEX"
            },
            "payload": params or {},
        }

    def invoke_api(
        self,
        api_id: str,
        params: dict[str, Any] | None = None,
        *,
        confirm_high_risk: bool = False,
    ) -> dict[str, Any]:
        self.invoked.append(
            {
                "api_id": api_id,
                "params": params or {},
                "confirm_high_risk": confirm_high_risk,
            }
        )
        return {
            "ok": True,
            "api_id": api_id,
            "params": params or {},
            "Response": {"RequestId": "req-mcp-test-001"},
        }


def test_mcp_server_package_has_no_smolagents_dependency() -> None:
    """Importing core.cloud_policy and core.mcp_server must never import smolagents."""
    script = (
        "import sys; "
        "import core.cloud_policy, core.mcp_server, core.mcp_server.policy, core.mcp_server.server, core.mcp_server.__main__; "
        "assert 'smolagents' not in sys.modules, f'unexpected smolagents import: {sys.modules[\"smolagents\"]}'"
    )
    res = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(_PROJECT_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stderr or res.stdout


def test_catalog_lexical_classification_and_fail_closed_unregistered() -> None:
    registry.discover()
    with registry._lock:
        apis = list(registry._ordered_apis)

    counts = {"read": 0, "write": 0, "high_risk": 0}
    for api in apis:
        lvl = classify_api_access(api.api_id, api)
        assert lvl in counts
        counts[lvl] += 1

    assert counts["read"] >= 150
    assert counts["write"] >= 100
    assert counts["high_risk"] >= 50

    bw_api = resolve_api("DescribePushBandwidthAndFluxList")
    assert bw_api is not None
    assert classify_api_access(bw_api.api_id, bw_api) == "read"

    # Unregistered endpoints must always fail closed as high_risk.
    assert classify_api_access("DescribeSecretStuffNotInCatalog", None) == "high_risk"


def test_policy_evaluation_modes_wildcards_and_high_risk_guard() -> None:
    registry.discover()
    read_api = resolve_api("DescribePushBandwidthAndFluxList")
    im_send = resolve_api("sendmsg")
    assert read_api is not None
    assert im_send is not None

    with registry._lock:
        high_risk_api = next(
            a for a in registry._ordered_apis if classify_api_access(a.api_id, a) == "high_risk"
        )

    # Disabled blocks everything.
    disabled = CloudMcpPolicy(enabled=False, mode="full")
    assert not evaluate_api_access(disabled, read_api.api_id, read_api).allowed

    # Readonly allows read, blocks write & high_risk.
    readonly = CloudMcpPolicy(mode="readonly")
    assert evaluate_api_access(readonly, read_api.api_id, read_api).allowed
    assert not evaluate_api_access(readonly, im_send.api_id, im_send).allowed
    assert not evaluate_api_access(readonly, high_risk_api.api_id, high_risk_api).allowed

    # Standard allows write, blocks high_risk.
    standard = CloudMcpPolicy(mode="standard")
    assert evaluate_api_access(standard, im_send.api_id, im_send).allowed
    assert not evaluate_api_access(standard, high_risk_api.api_id, high_risk_api).allowed

    # Full requires explicit confirmation unless relaxed.
    full = CloudMcpPolicy(mode="full", require_high_risk_confirmation=True)
    need_confirm = evaluate_api_access(
        full, high_risk_api.api_id, high_risk_api, confirm_high_risk=False
    )
    assert not need_confirm.allowed
    assert need_confirm.requires_confirmation
    assert evaluate_api_access(
        full, high_risk_api.api_id, high_risk_api, confirm_high_risk=True
    ).allowed

    # Service scoping & allow/deny precedence.
    scoped = CloudMcpPolicy(
        mode="full",
        allowed_services=["live"],
        allow_apis=["live/DescribePush*"],
        deny_apis=["*FluxList*"],
    )
    assert not evaluate_api_access(scoped, im_send.api_id, im_send).allowed
    assert not evaluate_api_access(scoped, read_api.api_id, read_api).allowed

    # Unregistered API cannot bypass fail-closed even in full mode.
    assert not evaluate_api_access(
        CloudMcpPolicy(mode="full", require_high_risk_confirmation=False),
        "UnknownCustomEndpoint",
        None,
    ).allowed


def test_direct_tools_exposure_respects_max_threshold() -> None:
    registry.discover()

    # Without allow_apis, direct tools stay disabled to avoid flooding the agent context.
    broad = CloudMcpPolicy(mode="readonly", expose_direct_tools=True)
    assert resolve_direct_tool_apis(broad) == []

    # Small targeted allowlist registers direct tools dynamically.
    with registry._lock:
        sample_reads = [
            a for a in registry._ordered_apis if classify_api_access(a.api_id, a) == "read"
        ][:3]
    small_policy = CloudMcpPolicy(
        mode="readonly",
        expose_direct_tools=True,
        allow_apis=[a.api_id for a in sample_reads],
    )
    resolved = resolve_direct_tool_apis(small_policy)
    assert len(resolved) == len(sample_reads)

    server, sync_direct_tools, _gateway = build_mcp_server(lambda: small_policy)
    registered_names = sync_direct_tools()
    assert len(registered_names) == len(sample_reads)
    assert all(name.startswith("tc_") for name in registered_names)

    # Matching > MAX_DIRECT_TOOLS suppresses direct tools.
    too_many = CloudMcpPolicy(
        mode="readonly",
        expose_direct_tools=True,
        allow_apis=["*"],
    )
    assert MAX_DIRECT_TOOLS == 20
    assert resolve_direct_tool_apis(too_many) == []


def test_gateway_tools_enforce_policy_and_redact_preview() -> None:
    registry.discover()
    fake_client = _FakeCloudClient()
    active_policy = CloudMcpPolicy(mode="readonly")

    server, _sync, gateway = build_mcp_server(
        lambda: active_policy,
        cloud_client_factory=lambda _cfg: fake_client,  # type: ignore[arg-type]
    )
    assert server is not None

    # Preview redacts secrets.
    preview = gateway.preview_cloud_api("sendmsg", {"To_Account": "alice"})
    assert preview["ok"] is True
    assert "SECRET_USERSIG" not in preview["preview"]["preview_url"]
    assert "SECRET_SIG_HEX" not in preview["preview"]["curl_command"]
    assert "<redacted>" in preview["preview"]["headers"]["Authorization"]

    # Readonly blocks write invoke.
    blocked = gateway.invoke_cloud_api("sendmsg", {"To_Account": "alice"})
    assert blocked["ok"] is False
    assert blocked["blocked"] is True
    assert fake_client.invoked == []

    # Read API invokes normally when not dry_run_only.
    bw = gateway.invoke_cloud_api("DescribePushBandwidthAndFluxList", {})
    assert bw["ok"] is True
    assert len(fake_client.invoked) == 1

    # dry_run_only forces preview even for allowed APIs.
    active_policy = CloudMcpPolicy(mode="standard", dry_run_only=True)
    dry = gateway.invoke_cloud_api("sendmsg", {"To_Account": "alice"})
    assert dry["ok"] is True
    assert dry["dry_run"] is True
    assert len(fake_client.invoked) == 1

    # Policy resource exposes snapshot JSON.
    snap = json.loads(gateway.policy_resource_json())
    assert snap["policy"]["dry_run_only"] is True
    assert snap["coverage"]["total_apis"] > 400


def test_policy_store_roundtrip_and_precedence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_file = tmp_path / "mcp_policy.db"
    cfg_file = tmp_path / "mcp_policy.json"
    cfg_file.write_text(
        json.dumps({"mode": "standard", "allowed_services": ["live"]}),
        encoding="utf-8",
    )

    saved = CloudMcpPolicy(mode="full", allowed_services=["im"], allow_apis=["sendmsg"])
    save_policy_to_store(saved, actor_subject="tester", db_path=str(db_file))
    loaded_store = load_policy_from_store(db_path=str(db_file))
    assert loaded_store.mode == "full"
    assert loaded_store.allow_apis == ["sendmsg"]

    monkeypatch.setenv("TC_STUDIO_MCP_MODE", "readonly")
    effective = load_policy(
        config_path=str(cfg_file),
        cli_overrides={"env_id": "prod-live"},
        use_store=True,
        db_path=str(db_file),
    )
    # Env overrides JSON/store, CLI overrides env.
    assert effective.mode == "readonly"
    assert effective.allowed_services == ["live"]
    assert effective.env_id == "prod-live"


def test_fastapi_mcp_routes_and_mounted_streamable_http(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TC_STUDIO_SQLITE_PATH", str(tmp_path / "app_mcp_test.db"))
    monkeypatch.setenv("TC_STUDIO_AUTH_ENABLED", "false")
    auth.reload_auth_settings()

    import app as app_module

    try:
        with TestClient(app_module.app) as client:
            # 1. Read default policy & preview
            resp = client.get("/api/mcp-server/policy")
            assert resp.status_code == 200
            body = resp.json()
            assert body["policy"]["mode"] == "readonly"
            assert body["coverage"]["total_apis"] > 400
            assert "stdio" in body["client_configs"]
            assert body["client_configs"]["streamable_http"]["mcpServers"]["tc-cloud-http"]["url"].endswith(
                "/mcp"
            )

            # 2. Update policy via PUT
            new_policy = {
                "enabled": True,
                "mode": "readonly",
                "allowed_services": ["live"],
                "allow_apis": ["live/DescribePushBandwidthAndFluxList"],
                "deny_apis": [],
                "dry_run_only": True,
                "require_high_risk_confirmation": True,
                "expose_direct_tools": True,
                "env_id": None,
            }
            put_resp = client.put("/api/mcp-server/policy", json=new_policy)
            assert put_resp.status_code == 200
            put_data = put_resp.json()
            assert put_data["coverage"]["direct_tools_eligible"] is True
            assert put_data["coverage"]["direct_tools_count"] == 1

            # 3. Preview endpoint reports allowed & blocked samples
            prev_resp = client.post("/api/mcp-server/policy/preview", json=new_policy)
            assert prev_resp.status_code == 200
            prev_data = prev_resp.json()
            assert len(prev_data["allowed_sample"]) == 1
            assert len(prev_data["blocked_sample"]) >= 1

            # 4. Mounted Streamable HTTP /mcp responds to JSON-RPC initialize & tools/list
            headers = {
                "Accept": "application/json, text/event-stream",
                "Content-Type": "application/json",
            }
            init_resp = client.post(
                "/mcp",
                headers=headers,
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {},
                        "clientInfo": {"name": "pytest-client", "version": "1.0.0"},
                    },
                },
            )
            assert init_resp.status_code == 200
            init_payload = init_resp.json()
            assert init_payload["result"]["serverInfo"]["name"] == "TC Studio Cloud Gateway (Mounted)"

            list_resp = client.post(
                "/mcp",
                headers=headers,
                json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            )
            assert list_resp.status_code == 200
            tools = list_resp.json()["result"]["tools"]
            tool_names = {t["name"] for t in tools}
            assert {
                "list_cloud_services",
                "search_cloud_apis",
                "get_cloud_api_doc",
                "get_cloud_common_specs",
                "preview_cloud_api",
                "invoke_cloud_api",
                "generate_live_stream_urls",
            }.issubset(tool_names)
            assert any(name.startswith("tc_") for name in tool_names)
    finally:
        monkeypatch.undo()
        auth.reload_auth_settings()


def test_mounted_mcp_requires_auth_when_auth_mode_enabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TC_STUDIO_SQLITE_PATH", str(tmp_path / "app_mcp_auth.db"))
    monkeypatch.setenv("TC_STUDIO_AUTH_ENABLED", "true")
    monkeypatch.setenv("OIDC_ISSUER", "https://issuer.example.test")
    monkeypatch.setenv("OIDC_AUDIENCE", "tc-studio")
    auth.reload_auth_settings()

    import app as app_module

    try:
        with TestClient(app_module.app) as client:
            unauth_mcp = client.post(
                "/mcp",
                headers={
                    "Accept": "application/json, text/event-stream",
                    "Content-Type": "application/json",
                },
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
            )
            assert unauth_mcp.status_code in {401, 403}
    finally:
        monkeypatch.undo()
        auth.reload_auth_settings()


def test_standalone_cli_print_policy_subprocess() -> None:
    res = subprocess.run(
        [
            sys.executable,
            "tc_mcp_server.py",
            "--no-store",
            "--mode",
            "readonly",
            "--services",
            "live",
            "--allow-api",
            "live/DescribePushBandwidthAndFluxList",
            "--expose-direct-tools",
            "--print-policy",
        ],
        cwd=str(_PROJECT_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stderr
    data = json.loads(res.stdout)
    assert data["policy"]["mode"] == "readonly"
    assert data["policy"]["allowed_services"] == ["live"]
    assert data["coverage"]["allowed_apis"] == 1
    assert data["coverage"]["direct_tools_eligible"] is True


def test_redact_preview_strips_signatures_and_usersig() -> None:
    cleaned = _redact_preview(
        {
            "preview_url": "https://a.test/?usersig=eJw12345&other=1",
            "curl_command": "curl -H 'Authorization: Signature=abcdef123456' https://a.test",
            "headers": {"Authorization": "TC3-HMAC-SHA256 Credential=id, Signature=xyz987"},
        }
    )
    assert "eJw12345" not in cleaned["preview_url"]
    assert "abcdef123456" not in cleaned["curl_command"]
    assert "xyz987" not in cleaned["headers"]["Authorization"]


def test_service_prefixed_api_resolution_across_mcp_and_agent() -> None:
    from core.cloud_policy import resolve_cloud_api

    live_meta = resolve_cloud_api("live/DescribePushBandwidthAndFluxList")
    im_meta = resolve_cloud_api("im/openim/sendmsg")
    assert live_meta is not None
    assert live_meta.api_id == "live_DescribePushBandwidthAndFluxList"
    assert im_meta is not None
    assert im_meta.command == "sendmsg"
    assert getattr(im_meta, "service_name", "") == "openim"
    assert resolve_api("live/DescribePushBandwidthAndFluxList") is live_meta

    policy = CloudMcpPolicy(mode="readonly")
    fake_client = _FakeCloudClient()
    _server, _sync, gateway = build_mcp_server(
        lambda: policy,
        cloud_client_factory=lambda _cfg: fake_client,  # type: ignore[arg-type]
    )
    doc_res = gateway.get_cloud_api_doc("live/DescribePushBandwidthAndFluxList")
    assert doc_res["ok"] is True
    assert doc_res["api"]["api_id"] == "live_DescribePushBandwidthAndFluxList"

    prev_res = gateway.preview_cloud_api("live/DescribePushBandwidthAndFluxList", {})
    assert prev_res["ok"] is True
    assert prev_res["api_id"] == "live_DescribePushBandwidthAndFluxList"

    inv_res = gateway.invoke_cloud_api("live/DescribePushBandwidthAndFluxList", {})
    assert inv_res["ok"] is True
    assert len(fake_client.invoked) == 1


def test_mcp_environments_metadata_switching_and_invoke_audit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from core.persistence import SqliteAuditStore

    monkeypatch.setenv("TC_STUDIO_SQLITE_PATH", str(tmp_path / "mcp_env_audit.db"))
    env_file = tmp_path / "envs.json"
    monkeypatch.setattr("core.config.CONFIG_PATH", str(env_file))

    from core.config import save_config

    save_config(
        {
            "active_env_id": "env_dev",
            "environments": [
                {
                    "id": "env_dev",
                    "name": "Dev Env",
                    "tags": ["DEV"],
                    "sdkappid": 1400001,
                    "secret_key": "SUPER_SECRET_IM_DEV_KEY",
                    "tc_secret_key": "SUPER_SECRET_TC_DEV_KEY",
                },
                {
                    "id": "env_prod",
                    "name": "Prod Env",
                    "tags": ["PROD"],
                    "sdkappid": 1400002,
                    "secret_key": "SUPER_SECRET_IM_PROD_KEY",
                    "tc_secret_key": "SUPER_SECRET_TC_PROD_KEY",
                },
            ],
        }
    )

    seen_env_configs: list[dict[str, Any] | None] = []

    def make_client(cfg: dict[str, Any] | None) -> _FakeCloudClient:
        seen_env_configs.append(cfg)
        return _FakeCloudClient(cfg)

    policy = CloudMcpPolicy(
        mode="readonly",
        env_id="env_dev",
        allowed_env_ids=["env_dev"],
    )
    server, _sync, gateway = build_mcp_server(
        lambda: policy,
        cloud_client_factory=make_client,  # type: ignore[arg-type]
    )
    assert any(
        tool.name == "list_cloud_environments"
        for tool in server._tool_manager.list_tools()
    )

    listed = gateway.list_cloud_environments()
    serialized = json.dumps(listed, ensure_ascii=False)
    assert listed["ok"] is True
    assert "SUPER_SECRET" not in serialized
    assert len(listed["environments"]) == 2
    by_id = {e["id"]: e for e in listed["environments"]}
    assert by_id["env_dev"]["selectable"] is True
    assert by_id["env_prod"]["selectable"] is False
    assert "im" in by_id["env_dev"]["configured_services"]

    # Disallowed env override fails closed before invoking cloud client.
    denied_env = gateway.invoke_cloud_api(
        "live/DescribePushBandwidthAndFluxList", {}, env_id="env_prod"
    )
    assert denied_env["ok"] is False
    assert denied_env["blocked"] is True
    assert seen_env_configs == []

    # Allowed env loads env config cleanly and writes invoke audit events.
    ok_res = gateway.invoke_cloud_api(
        "live/DescribePushBandwidthAndFluxList",
        {"SecretTokenPayload": "DO_NOT_AUDIT_ME"},
        env_id="env_dev",
    )
    assert ok_res["ok"] is True
    assert seen_env_configs and seen_env_configs[-1] is not None
    assert seen_env_configs[-1]["id"] == "env_dev"

    # Dry-run & policy block also write bounded metadata-only audit entries.
    gateway.invoke_cloud_api("live/DescribePushBandwidthAndFluxList", {}, dry_run=True)
    gateway.invoke_cloud_api("sendmsg", {"Text": "blocked-in-readonly"})

    audit_rows = SqliteAuditStore().list_recent(limit=20)
    mcp_rows = [r for r in audit_rows if r["action"] == "mcp_server.cloud.invoke"]
    outcomes = [r["outcome"] for r in mcp_rows]
    assert "SUCCESS" in outcomes
    assert "DRY_RUN" in outcomes
    assert "BLOCKED" in outcomes
    for row in mcp_rows:
        assert "DO_NOT_AUDIT_ME" not in str(row.get("metadata_json") or "")


def test_builtin_agent_tools_and_sandbox_align_with_shared_cloud_policy() -> None:
    from core.agent.tool_cloud import (
        CloudCallTool,
        CloudCommonSpecsTool,
        CloudGetDocTool,
        CloudPreviewTool,
        CloudSearchApisTool,
        build_sandbox_scope,
    )
    from core.cloud_policy import CloudAccessPolicy

    doc_tool = CloudGetDocTool()
    doc_out = doc_tool.forward("live/DescribePushBandwidthAndFluxList")
    assert doc_out["api_id"] == "live_DescribePushBandwidthAndFluxList"

    specs_tool = CloudCommonSpecsTool()
    specs_out = specs_tool.forward(service="live", section="summary")
    assert specs_out["ok"] is True
    assert specs_out["service"] == "live"

    fake_client = _FakeCloudClient()
    preview_tool = CloudPreviewTool(cloud_client=fake_client)
    prev_out = preview_tool.forward("live/DescribePushBandwidthAndFluxList", {})
    assert prev_out["ok"] is True
    assert "<redacted>" in prev_out["preview"]["headers"]["Authorization"]
    assert fake_client.invoked == []

    # Shared CloudAccessPolicy enforces readonly & dry_run_only in CloudCallTool too.
    readonly_caller = CloudCallTool(
        cloud_client=fake_client,
        cloud_policy=CloudAccessPolicy(mode="readonly"),
    )
    blocked = readonly_caller.forward("sendmsg", {"To_Account": "alice"})
    assert blocked["ActionStatus"] == "CANCELLED"
    assert blocked["PolicyBlocked"] is True
    assert fake_client.invoked == []

    dry_caller = CloudCallTool(
        cloud_client=fake_client,
        cloud_policy=CloudAccessPolicy(mode="standard", dry_run_only=True),
    )
    dry_res = dry_caller.forward("sendmsg", {"To_Account": "alice"})
    assert dry_res["ActionStatus"] == "OK"
    assert dry_res["dry_run"] is True
    assert fake_client.invoked == []

    scope = build_sandbox_scope(
        readonly_caller,
        CloudSearchApisTool(),
        doc_tool,
        preview_tool=preview_tool,
        common_specs_tool=specs_tool,
    )
    for expected_key in (
        "cloud_call",
        "live_call",
        "im_call",
        "search_apis",
        "cloud_search_apis",
        "get_doc",
        "cloud_get_doc",
        "preview_api",
        "cloud_preview",
        "get_common_specs",
        "cloud_get_common_specs",
    ):
        assert callable(scope.get(expected_key))


def test_mcp_server_hardening_redaction_operator_specs_and_live_urls() -> None:
    from core.cloud_policy import CloudAccessPolicy, evaluate_api_access, resolve_cloud_api
    from core.runtime_context import runtime_is_operator

    cleaned = _redact_preview(
        {
            "preview_url": "https://a.test/?usersig=eJw12345&Credential=AKIDSECRET999/2026",
            "curl_command": "curl -H 'Authorization: TC3-HMAC-SHA256 Credential=AKIDSECRET999/2026/live/tc3_request, Signature=abcdef' https://a.test",
            "headers": {"Authorization": "TC3-HMAC-SHA256 Credential=AKIDSECRET999/2026/live/tc3_request, Signature=xyz987"},
        }
    )
    assert "AKIDSECRET999" not in cleaned["preview_url"]
    assert "AKIDSECRET999" not in cleaned["curl_command"]
    assert "AKIDSECRET999" not in cleaned["headers"]["Authorization"]
    assert "Credential=<redacted>" in cleaned["headers"]["Authorization"]

    drop_meta = resolve_cloud_api("live/DropLiveStream")
    assert drop_meta is not None
    full_pol = CloudAccessPolicy(mode="full", require_high_risk_confirmation=True)
    assert evaluate_api_access(full_pol, "live/DropLiveStream", drop_meta, dry_run=False).allowed is False
    assert evaluate_api_access(full_pol, "live/DropLiveStream", drop_meta, dry_run=True).allowed is True

    fake_client = _FakeCloudClient()
    active_policy = CloudMcpPolicy(enabled=True, mode="readonly", allowed_services=["live"])
    _server, _sync, gateway = build_mcp_server(
        lambda: active_policy,
        enforce_operator_role=True,
        cloud_client_factory=lambda _cfg: fake_client,  # type: ignore[arg-type]
    )

    op_tok = runtime_is_operator.set(False)
    try:
        assert gateway.list_cloud_services()["blocked"] is True
        assert gateway.search_cloud_apis()["blocked"] is True
        assert gateway.get_cloud_api_doc("live/DescribePushBandwidthAndFluxList")["blocked"] is True
        assert gateway.get_cloud_common_specs("live")["blocked"] is True
        assert gateway.list_cloud_environments()["blocked"] is True
        assert gateway.preview_cloud_api("live/DescribePushBandwidthAndFluxList")["blocked"] is True
        assert gateway.invoke_cloud_api("live/DescribePushBandwidthAndFluxList")["blocked"] is True
        assert gateway.generate_live_stream_urls("stream1")["blocked"] is True
    finally:
        runtime_is_operator.reset(op_tok)

    # allowed_services=["live"] blocks im common specs
    im_specs = gateway.get_cloud_common_specs("im")
    assert im_specs["blocked"] is True

    # generate_live_stream_urls validates inputs & expire_seconds bounds
    assert gateway.generate_live_stream_urls("bad stream!")["ok"] is False
    assert gateway.generate_live_stream_urls("stream1", domain="https://evil.com/path")["ok"] is False
    assert gateway.generate_live_stream_urls("stream1", expire_seconds=10)["ok"] is False
    assert gateway.generate_live_stream_urls("stream1", expire_seconds=9999999)["ok"] is False
    ok_urls = gateway.generate_live_stream_urls("stream1", domain="push.example.com", expire_seconds=3600)
    assert ok_urls["ok"] is True

    # enabled=False blocks discovery tools
    active_policy = CloudMcpPolicy(enabled=False, mode="readonly")
    assert gateway.list_cloud_services()["blocked"] is True
    assert gateway.search_cloud_apis()["blocked"] is True
    assert gateway.list_cloud_environments()["blocked"] is True


def test_mounted_mcp_multi_tenant_isolation_and_non_admin_hides_configs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from apis.mcp_server_routes import get_mcp_server_policy, preview_mcp_server_policy
    from core.runtime_context import AuthScope, runtime_auth_scope, runtime_is_admin, runtime_is_operator

    db_file = tmp_path / "mcp_tenants.db"
    monkeypatch.setenv("TC_STUDIO_SQLITE_PATH", str(db_file))
    monkeypatch.setenv("TC_STUDIO_SQLITE_PATH", str(db_file))
    monkeypatch.setenv("TC_STUDIO_AUTH_ENABLED", "false")
    auth.reload_auth_settings()

    import app as app_module

    try:
        t1_pol = CloudMcpPolicy(
            enabled=True,
            mode="readonly",
            allowed_services=["live"],
            allow_apis=["live/DescribePushBandwidthAndFluxList"],
            expose_direct_tools=True,
        )
        t2_pol = CloudMcpPolicy(
            enabled=True,
            mode="readonly",
            allowed_services=["live"],
            allow_apis=[],
            expose_direct_tools=False,
        )
        save_policy_to_store(t1_pol, actor_subject="u1", issuer="https://t1.test", tenant_id="t1", db_path=str(db_file))
        save_policy_to_store(t2_pol, actor_subject="u2", issuer="https://t2.test", tenant_id="t2", db_path=str(db_file))

        # Verify mounted pool maintains separate scoped instances & HTTP isolation
        with TestClient(app_module.app) as client:
            headers = {
                "Accept": "application/json, text/event-stream",
                "Content-Type": "application/json",
            }
            orig_asgi = app_module._mounted_mcp_asgi

            async def _call_for_scope(issuer: str, tenant_id: str):
                tok = runtime_auth_scope.set(AuthScope(issuer=issuer, tenant_id=tenant_id, subject="u"))
                try:
                    return await app_module._mounted_mcp_pool.get_or_create(issuer, tenant_id)
                finally:
                    runtime_auth_scope.reset(tok)

            assert client.portal is not None
            e1 = client.portal.call(_call_for_scope, "https://t1.test", "t1")
            e2 = client.portal.call(_call_for_scope, "https://t2.test", "t2")
            assert e1 is not e2
            tools1 = {t.name for t in e1.server._tool_manager.list_tools()}
            tools2 = {t.name for t in e2.server._tool_manager.list_tools()}
            assert any(name.startswith("tc_") for name in tools1)
            assert not any(name.startswith("tc_") for name in tools2)

        # Non-admin hides client_configs in GET and preview routes
        class _DummyURL:
            def __str__(self) -> str:
                return "http://127.0.0.1:8000"

        class _DummyReq:
            base_url = _DummyURL()

        viewer = auth.CurrentUser(
            subject="viewer",
            roles=frozenset({"viewer"}),
            claims={"iss": "", "tenant_id": ""},
        )
        res_get = get_mcp_server_policy(_DummyReq(), user=viewer)  # type: ignore[arg-type]
        assert res_get["client_configs"] == {}
        res_prev = preview_mcp_server_policy(t1_pol, _DummyReq(), user=viewer)  # type: ignore[arg-type]
        assert res_prev["client_configs"] == {}
    finally:
        monkeypatch.undo()
        auth.reload_auth_settings()


def test_standalone_cli_non_loopback_requires_token_and_bearer_middleware(
    tmp_path: Path,
) -> None:
    from core.mcp_server.__main__ import _wrap_bearer_auth, main as mcp_main

    rc = mcp_main(["--transport", "streamable-http", "--host", "0.0.0.0"])
    assert rc == 2

    async def _ok_app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": [(b"content-length", b"2")]})
        await send({"type": "http.response.body", "body": b"ok"})

    protected = _wrap_bearer_auth(_ok_app, "secret-mcp-token")

    import asyncio

    async def _call(auth_header: str | None) -> int:
        status_out = []
        headers = [] if auth_header is None else [(b"authorization", auth_header.encode("utf-8"))]
        scope = {"type": "http", "method": "GET", "path": "/mcp", "headers": headers}

        async def _recv():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def _send(msg):
            if msg["type"] == "http.response.start":
                status_out.append(msg["status"])

        await protected(scope, _recv, _send)
        return status_out[0]

    assert asyncio.run(_call(None)) == 401
    assert asyncio.run(_call("Bearer wrong")) == 401
    assert asyncio.run(_call("Bearer secret-mcp-token")) == 200
