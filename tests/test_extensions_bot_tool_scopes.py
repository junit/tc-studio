from types import SimpleNamespace

import pytest

from core.extensions.agent_tools import SkillPackageRun, McpConnectionRun
from core.extensions.bot_tool_scopes import BotToolScopes
from core.extensions.mcp_runtime import definition_digest
from core.extensions.store import ExtensionConflict, ExtensionPermissionError
from tests.test_extensions_agent import setup as agent_setup
from tests.test_extensions_setup import client as api_client, setup_case

setup = agent_setup
client = api_client


def reviewed(service, scope, bot_id):
    asset = service.save_mcp(scope, name="Scoped", config={"url": "https://example.org/mcp"})
    tools = [{"name": name, "inputSchema": {"type": "object"}} for name in ("read", "write")]
    service.store.save_catalog(scope, asset["id"], {"tools": tools}, version=1, credential_version=0)
    service.store.set_tool_policies(scope, asset["id"], {tool["name"]: {
        "schema_digest": definition_digest(tool), "enabled": True, "risk": "write", "require_approval": True,
    } for tool in tools}, bot_id=bot_id)
    return asset, {tool["name"]: definition_digest(tool) for tool in tools}


def test_agent_scope_narrows_one_agent_and_guards_actual_invocation(setup, monkeypatch):
    scope, service, context = setup
    asset, digests = reviewed(service, scope, context.bot_id)
    scopes = BotToolScopes(service.store)
    chosen = scopes.save(scope, context.bot_id, asset["id"], expected_generation=0, expected_version=1,
                         mode="selected", tools={"read": digests["read"]})
    assert chosen["effective"] == ["read"]
    run = McpConnectionRun(context)
    assert [tool["name"] for tool in run.use("list-tools", asset["id"], None, {})["tools"]] == ["read"]
    invoked = []
    async def call(*args, **kwargs):
        invoked.append(args[2])
        kwargs["guard"]()
        # A revocation after approval/dispatch must also fail the runtime guard.
        scopes.save(scope, context.bot_id, asset["id"], expected_generation=chosen["generation"], expected_version=1,
                    mode="selected", tools={})
        kwargs["guard"]()
    monkeypatch.setattr(service.mcp, "call_tool", call)
    with pytest.raises(ExtensionPermissionError, match="当前智能体"):
        run.use("call-tool", asset["id"], "write", {})
    assert not invoked
    with pytest.raises(ExtensionPermissionError, match="当前智能体"):
        run.use("call-tool", asset["id"], "read", {})
    assert invoked == ["read"]
    other = SimpleNamespace(**{**vars(context), "bot_id": "second-bot"})
    service.store.replace_bindings(scope, other.bot_id, [asset["id"]])
    assert len(McpConnectionRun(other).use("list-tools", asset["id"], None, {})["tools"]) == 2
    assert service.store.tool_policy(scope, asset["id"], "write")["require_approval"]


def test_scope_cas_schema_and_connection_permission_boundaries(setup):
    scope, service, context = setup
    asset, digests = reviewed(service, scope, context.bot_id)
    scopes = BotToolScopes(service.store)
    scopes.save(scope, context.bot_id, asset["id"], expected_generation=0, expected_version=1, mode="selected", tools={})
    with pytest.raises(ExtensionConflict):
        scopes.save(scope, context.bot_id, asset["id"], expected_generation=0, expected_version=1, mode="connection", tools={})
    with pytest.raises(ExtensionConflict):
        scopes.save(scope, context.bot_id, asset["id"], expected_generation=1, expected_version=1, mode="selected", tools={"write": "0" * 64})
    service.store.set_tool_policy(scope, asset["id"], "write", enabled=False, risk="write", require_approval=True, schema_digest=digests["write"])
    with pytest.raises(ExtensionConflict):
        scopes.save(scope, context.bot_id, asset["id"], expected_generation=1, expected_version=1, mode="selected", tools={"write": digests["write"]})
    assert scopes.get(scope, context.bot_id, asset["id"])["effective"] == []
    scopes.save(scope, context.bot_id, asset["id"], expected_generation=1, expected_version=1, mode="connection", tools={})
    assert scopes.get(scope, context.bot_id, asset["id"])["effective"] == ["read"]


def test_scope_api_requires_binding_identity_and_valid_bot(client):
    http, actor, manager, service, asset, payload = setup_case(client)
    path = f"/api/extensions/bots/default_assistant/mcp/{asset['id']}/tools"
    assert http.get(path).status_code == 403
    assert http.put(f"/api/extensions/mcp/{asset['id']}/setup", json=payload).status_code == 200
    current = http.get(path)
    assert current.status_code == 200 and current.headers["cache-control"] == "no-store"
    result = http.put(path, json={"expected_generation": 0, "expected_version": 1, "mode": "selected", "tools": {}})
    assert result.status_code == 200 and result.json()["effective"] == []
    assert http.get(path.replace("default_assistant", "missing")).status_code == 404
    assert http.put(path, json={"expected_generation": 0, "expected_version": 1, "mode": "connection", "tools": {}}).status_code == 409
