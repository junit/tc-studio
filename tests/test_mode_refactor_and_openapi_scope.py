"""Regression tests for dual-mode refactoring, live mode switching, and dynamic OpenAPI scoping."""

from __future__ import annotations

import base64
from contextlib import contextmanager
from types import SimpleNamespace

from fastapi.testclient import TestClient
import pytest

from app import app
from core import config as config_module
from core.agent.bot_manager import BotManager
from core.agent.bot_profile import generate_bot_suggested_prompts
from core.agent.capabilities import (
    CapabilityContext,
    CapabilitySession,
    _scope_capability_snapshot_for_bot,
    load_capability_snapshot,
)
from core.agent.durable_approvals import (
    SqliteDurableApprovalStore,
    compute_action_digest,
    execute_approved_cloud_action,
)
from core.agent.engine import AgentEngine
from core.agent.memory_compactor import render_compacted_summary
from core.agent.model_streaming import NativeModelResponse
from core.agent.tools import CreateBotTool
from core.agent.tool_cloud import (
    CloudCallTool,
    CloudGetDocTool,
    CloudSearchApisTool,
    build_sandbox_scope,
)
from core.openapi_importer import build_openapi_catalog, parse_spec_text
from core.openapi_store import OpenApiServiceStore
from core.runtime_context import AuthScope, runtime_auth_scope, runtime_is_operator
from core.tim_client import TimClient


@contextmanager
def _scoped(issuer: str = "", tenant_id: str = "", subject: str = "local"):
    t1 = runtime_auth_scope.set(AuthScope(issuer=issuer, tenant_id=tenant_id, subject=subject))
    t2 = runtime_is_operator.set(True)
    try:
        yield
    finally:
        runtime_is_operator.reset(t2)
        runtime_auth_scope.reset(t1)


def _setup_isolated_db(monkeypatch, tmp_path):
    db_file = tmp_path / "mode_refactor.sqlite3"
    master_key = base64.urlsafe_b64encode(b"z" * 32).decode("ascii")
    monkeypatch.setenv("TC_STUDIO_SQLITE_PATH", str(db_file))
    monkeypatch.setenv("TC_STUDIO_CREDENTIAL_MASTER_KEY", master_key)
    monkeypatch.setenv("TC_STUDIO_ENV_STORE", "vault")
    monkeypatch.setattr(config_module, "CONFIG_PATH", str(tmp_path / "legacy_config.json"))
    return db_file


def _register_openapi_service(
    db_file,
    *,
    service_id: str,
    title: str,
    operation_id: str = "getItem",
    path: str = "/items",
    scope: AuthScope | None = None,
):
    spec = {
        "openapi": "3.0.3",
        "info": {"title": title, "version": "1.0.0"},
        "servers": [{"url": f"https://{service_id}.internal.example.com/api"}],
        "paths": {
            path: {
                "get": {
                    "operationId": operation_id,
                    "summary": f"{title} 查询接口",
                    "parameters": [
                        {
                            "name": "item_id",
                            "in": "query",
                            "required": False,
                            "schema": {"type": "string"},
                        }
                    ],
                }
            }
        },
    }
    built = build_openapi_catalog(parse_spec_text(__import__("json").dumps(spec)), service_id=service_id)
    store = OpenApiServiceStore(str(db_file))
    store.upsert_service(
        scope=scope or AuthScope(),
        service_id=built["service_id"],
        name=built["name"],
        short_name=built["short_name"],
        description=built["description"],
        base_url=built["base_url"],
        auth_type="none",
        auth_config={},
        auth_secrets={},
        spec_hash=built["spec_hash"],
        catalog=built["endpoints"],
    )
    return built


def test_lightweight_mode_prompt_tools_and_dormant_sandbox(tmp_path, monkeypatch):
    _setup_isolated_db(monkeypatch, tmp_path)
    manager = BotManager(data_dir=str(tmp_path / "data"))
    engine = AgentEngine(manager=manager)
    bot = manager.create_bot(
        bot_id="bot_chat_lean",
        name="日常闲聊",
        service_scope="none",
        base_prompt="你是日常闲聊助手，风格温和自然。",
    )

    prompt = engine.assemble_system_prompt(bot)
    assert len(prompt) < 1000
    for forbidden in (
        "run_python",
        "cloud_call",
        "im_call",
        "live_call",
        "create_pdf_report",
        "echarts",
        "call_agent",
        "save_script_skill",
        "腾讯云多业务",
    ):
        assert forbidden not in prompt

    snap = _scope_capability_snapshot_for_bot(load_capability_snapshot(manager), bot)
    assert snap.enabled("cloud", "agent") is False
    assert snap.enabled("delegation", "agent") is False
    assert snap.enabled("script_skills", "agent") is False
    assert snap.enabled("pdf", "agent") is False
    assert snap.enabled("charts", "agent") is False
    assert snap.enabled("memory", "agent") is True
    assert snap.enabled("knowledge", "agent") is True

    with CapabilitySession(CapabilityContext(bot.id, manager, TimClient(), snapshot=snap)) as sess:
        tool_names = {t.name for t in sess.tools}
        assert not any(n.startswith("cloud_") for n in tool_names)
        assert not any(n.endswith("_script_skill") for n in tool_names)
        assert "call_agent" not in tool_names
        assert "list_agents" not in tool_names
        desc = sess.prompt_description(include_sandbox_exports=False)
        for forbidden_export in ("OUTPUT_DIR", "save_file", "publish_file", "create_pdf_report"):
            assert forbidden_export not in desc

    # Verify runtime skips KillablePythonExecutor creation in lightweight mode and preserves dormant sandbox vars
    sandbox_key = engine._sandbox_key(bot.id)
    engine._remember_sandbox(sandbox_key, {"cached_report": [1, 2, 3]})

    from core.agent import executor_runtime

    executor_created = {"count": 0}

    def fail_create_executor(*args, **kwargs):
        executor_created["count"] += 1
        raise AssertionError("Lightweight mode must not launch Python executor")

    monkeypatch.setattr(executor_runtime, "_create_code_executor", fail_create_executor)

    class _MockModel:
        _owns_client = False

        def generate_native_stream(self, messages, *, tools=None, tool_choice="auto"):
            tool_names_passed = {(t.get("function") or {}).get("name") for t in (tools or [])}
            assert "run_python" not in tool_names_passed
            yield from [SimpleNamespace(reasoning="", content="你好呀，今天过得怎么样？", tool_calls=None, token_usage=None)]

    monkeypatch.setattr(engine, "create_model", lambda _cfg: _MockModel())
    events = list(engine.run_agent_stream(bot.id, "你好"))
    assert executor_created["count"] == 0
    assert any(evt.get("event") == "done" for evt in events)
    assert engine._get_sandbox(sandbox_key) == {"cached_report": [1, 2, 3]}


def test_live_mode_switching_routes_and_durable_approval_guard(tmp_path, monkeypatch):
    db_file = _setup_isolated_db(monkeypatch, tmp_path)
    _register_openapi_service(db_file, service_id="orders", title="订单内部服务", operation_id="listOrders")

    from apis import agent_dependencies

    client = TestClient(app)
    created = client.post(
        "/api/agent/bots",
        json={"name": "研发助手", "goal": "协助业务排查与日常沟通", "service_scope": "all"},
    )
    assert created.status_code == 200
    bot_data = created.json()["bot"]
    bot_id = bot_data["id"]
    assert bot_data["runtime_profile"]["mode"] == "full"
    assert bot_data["runtime_profile"]["uses_sandbox"] is True
    assert "cloud_call" in bot_data["assembled_prompt"]

    # Switch immediately to lightweight mode (`none`) via PUT
    to_lite = client.put(f"/api/agent/bots/{bot_id}", json={"service_scope": "none"})
    assert to_lite.status_code == 200
    lite_bot = to_lite.json()["bot"]
    assert lite_bot["service_scope"] == "none"
    assert lite_bot["runtime_profile"]["mode"] == "lightweight"
    assert lite_bot["runtime_profile"]["uses_sandbox"] is False
    assert "cloud_call" not in lite_bot["assembled_prompt"]

    # Switch to a specific OpenAPI domain (`orders`) via PUT
    to_orders = client.put(f"/api/agent/bots/{bot_id}", json={"service_scope": "orders"})
    assert to_orders.status_code == 200
    orders_bot = to_orders.json()["bot"]
    assert orders_bot["service_scope"] == "orders"
    assert orders_bot["runtime_profile"]["mode"] == "scoped"
    assert [s["id"] for s in orders_bot["runtime_profile"]["visible_services"]] == ["orders"]
    assert "orders" in orders_bot["assembled_prompt"]
    assert "live_call" not in orders_bot["assembled_prompt"]
    assert "im_call" not in orders_bot["assembled_prompt"]

    # Durable approval safety check when bot switched to incompatible mode (`none` or `orders` for an `im` approval)
    record = {
        "approval_id": "appr_mode_guard_1",
        "kind": "cloud_api",
        "bot_id": bot_id,
        "api_id": "group_open_http_svc/destroy_group",
        "canonical_action": "group_open_http_svc/destroy_group",
        "service": "im",
        "payload": {"GroupId": "@TGS#1"},
        "environment_id": "",
        "action_digest": compute_action_digest(
            api_id="group_open_http_svc/destroy_group",
            canonical_action="group_open_http_svc/destroy_group",
            service="im",
            payload={"GroupId": "@TGS#1"},
            environment_id="",
        ),
    }

    with pytest.raises(PermissionError, match="能力范围限定为"):
        execute_approved_cloud_action(record, bot_manager=agent_dependencies.bot_manager)

    assert client.put(f"/api/agent/bots/{bot_id}", json={"service_scope": "none"}).status_code == 200
    with pytest.raises(PermissionError, match="轻量对话模式"):
        execute_approved_cloud_action(record, bot_manager=agent_dependencies.bot_manager)

    assert client.delete(f"/api/agent/bots/{bot_id}").status_code == 200


def test_openapi_hyphen_service_id_and_service_disambiguation(tmp_path, monkeypatch):
    db_file = _setup_isolated_db(monkeypatch, tmp_path)
    _register_openapi_service(
        db_file,
        service_id="order-center",
        title="订单中心",
        operation_id="get_item",
        path="/orders/item",
    )
    _register_openapi_service(
        db_file,
        service_id="billing-center",
        title="计费中心",
        operation_id="get_item",
        path="/billing/item",
    )

    with _scoped():
        # Bug #1 regression: hyphenated service_id must not raise ValueError; binds safe `_call` alias targeting raw service_id
        recorded_calls = []

        class _FakeClient:
            def invoke_api(self, api_meta, payload):
                recorded_calls.append((api_meta.service_type, api_meta.command, dict(payload)))
                return {"ok": True, "service": api_meta.service_type, "command": api_meta.command}

        caller = CloudCallTool(cloud_client=_FakeClient())
        scope = build_sandbox_scope(caller_tool=caller)
        assert "order_center_call" in scope
        assert "billing_center_call" in scope

        res_order = scope["order_center_call"]("get_item", {"item_id": "O1"})
        assert res_order["service"] == "order-center"

        # Bug #2 regression: CloudCallTool.forward must pass explicit `service` when disambiguating identical operationIds
        res_billing = caller.forward("get_item", {"item_id": "B1"}, service="billing-center")
        assert res_billing["service"] == "billing-center"
        assert recorded_calls[-1] == ("billing-center", "get_item", {"item_id": "B1"})

        # Scoped search / doc / call enforcement for a single OpenAPI domain
        search_tool = CloudSearchApisTool(allowed_services=("order-center",))
        hits = search_tool.forward("", service="all")
        assert hits and all(item["service"] == "order-center" for item in hits)
        assert all(item["protocol"] == "openapi" for item in hits)

        doc_tool = CloudGetDocTool(allowed_services=("order-center",))
        assert doc_tool.forward("get_item")["service"] == "order-center"
        assert "能力范围仅限" in doc_tool.forward("openim/sendmsg")["error"]

        scoped_caller = CloudCallTool(cloud_client=_FakeClient(), allowed_services=("order-center",))
        blocked = scoped_caller.forward("openim/sendmsg", {"To_Account": "u1"})
        assert blocked["ActionStatus"] == "CANCELLED"
        assert blocked["ErrorCode"] == -997
        assert "能力范围仅限" in blocked["ErrorInfo"]

        # Create/update API routes accept hyphenated service_scope
        client = TestClient(app)
        resp = client.post(
            "/api/agent/bots",
            json={"name": "订单中心专员", "goal": "查订单状态", "service_scope": "order-center"},
        )
        assert resp.status_code == 200
        created_bot = resp.json()["bot"]
        assert created_bot["service_scope"] == "order-center"
        assert "order_center_call" in created_bot["assembled_prompt"]
        assert client.delete(f"/api/agent/bots/{created_bot['id']}").status_code == 200


def test_create_bot_tool_suggested_prompts_and_lightweight_summary(tmp_path, monkeypatch):
    db_file = _setup_isolated_db(monkeypatch, tmp_path)
    _register_openapi_service(db_file, service_id="crm_api", title="CRM 服务", operation_id="getCustomer")

    manager = BotManager(data_dir=str(tmp_path / "data"))
    create_tool = CreateBotTool(manager)

    with _scoped():
        res_chat = create_tool.forward(name="日常闲聊", goal="陪我聊天解闷")
        assert res_chat["success"] is True
        assert res_chat["bot"]["service_scope"] == "none"
        assert manager.get_bot(res_chat["bot"]["id"]).service_scope == "none"

        res_crm = create_tool.forward(
            name="CRM 专员",
            goal="查询客户信息",
            service_scope="crm_api",
        )
        assert res_crm["success"] is True
        assert res_crm["bot"]["service_scope"] == "crm_api"
        assert manager.get_bot(res_crm["bot"]["id"]).service_scope == "crm_api"

    # generate_bot_suggested_prompts fallback must honor bot.service_scope even without casual keywords in name
    writer_bot = manager.create_bot(
        bot_id="bot_copywriter",
        name="文案搭档",
        description="帮我打磨日常文章和周报",
        service_scope="none",
        base_prompt="你是文案写作伙伴。",
    )
    prompts = generate_bot_suggested_prompts(manager, writer_bot.id, force_refresh=True)
    assert prompts
    assert all("腾讯云" not in p and "API" not in p for p in prompts)

    # render_compacted_summary(lightweight=True) avoids ops jargon like "涉案群组" / "核心接口"
    rendered = render_compacted_summary(
        {
            "goals": ["周末去哪里散步"],
            "decisions": ["偏好安静的公园路线"],
            "completed_actions": ["推荐了三个森林公园"],
            "open_items": ["确认出发时间"],
            "key_entities": {"groups": ["@TGS#1"], "apis": ["openim/sendmsg"], "identifiers": ["梧桐山"]},
        },
        total_compacted=12,
        lightweight=True,
    )
    assert "涉案群组" not in rendered
    assert "核心接口" not in rendered
    assert "核心话题与目标" in rendered
    assert "梧桐山" in rendered
