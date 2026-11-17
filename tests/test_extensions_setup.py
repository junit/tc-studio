"""The ordinary MCP setup path is one explicit, atomic user operation."""

import pytest

from core.auth import CurrentUser
from core.extensions.mcp_runtime import definition_digest
from tests.test_extensions_api import client as api_client

client = api_client


def setup_case(client):
    http, actor, manager, service = client
    scope = actor[0].auth_scope
    saved = service.save_mcp(scope, name="Reports", config={"url": "https://example.org/mcp"})
    tools = [{"name": name, "description": name, "inputSchema": {"type": "object"}} for name in ("lookup", "write")]
    service.store.save_catalog(scope, saved["id"], {"tools": tools, "resources": [], "prompts": []}, version=1, credential_version=0)
    return http, actor, manager, service, saved, {
        "expected_version": saved["version"], "bot_id": "default_assistant",
        "tools": {tool["name"]: {"schema_digest": definition_digest(tool), "enabled": True, "risk": "write", "require_approval": True} for tool in tools},
    }


def test_mcp_setup_atomically_saves_tools_and_personal_binding_without_changing_public_config(client):
    http, actor, manager, service, asset, payload = setup_case(client)
    scope = actor[0].auth_scope
    other = service.save_mcp(scope, name="Existing", config={"url": "https://example.net/mcp"})
    service.store.replace_bindings(scope, "default_assistant", [other["id"]])
    before = manager.get_bot("default_assistant").model_dump()
    path = f"/api/extensions/mcp/{asset['id']}/setup"
    audit_count = None
    for _ in range(2):
        result = http.put(path, json=payload)
        assert result.status_code == 200, result.text
        assert set(result.json()["bindings"]) == {asset["id"], other["id"]}
        with service.store.connection() as connection:
            count = connection.execute("SELECT count(*) FROM extension_audit WHERE asset_id=?", (asset["id"],)).fetchone()[0]
        if audit_count is not None:
            assert count == audit_count, "A repeated selection must not create duplicate policy or binding audit records"
        audit_count = count
    assert service.store.tool_policy(scope, asset["id"], "lookup")["require_approval"]
    assert manager.get_bot("default_assistant").model_dump() == before
    assert not service.store.list_bot_templates(scope, "default_assistant")


@pytest.mark.parametrize("failure", ["digest", "version", "approval", "bot", "identity", "catalog-stale"])
def test_failed_mcp_setup_cannot_partially_grant_tools_or_bind(client, failure):
    http, actor, _manager, service, asset, payload = setup_case(client)
    original = actor[0]
    scope = original.auth_scope
    if failure == "digest":
        payload["tools"]["write"]["schema_digest"] = "0" * 64
    elif failure == "version":
        payload["expected_version"] += 1
    elif failure == "approval":
        payload["tools"]["write"]["require_approval"] = False
    elif failure == "bot":
        payload["bot_id"] = "missing-bot"
    elif failure == "identity":
        actor[0] = CurrentUser("alice", original.roles, {**original.claims, "tenant_id": "other"})
    else:
        updated = service.save_mcp(scope, asset_id=asset["id"], name=asset["name"], expected_version=asset["version"],
                                   config={**asset["config"], "description": "Changed after discovery"})
        payload["expected_version"] = updated["version"]
    result = http.put(f"/api/extensions/mcp/{asset['id']}/setup", json=payload)
    expected = {"digest": 409, "version": 409, "approval": 422, "bot": 404, "identity": 404, "catalog-stale": 409}
    assert result.status_code == expected[failure], result.text
    assert service.store.tool_policy(scope, asset["id"], "lookup") is None
    assert not service.store.list_bindings(scope, "default_assistant")


def test_mcp_setup_never_enables_unselected_tools(client):
    http, actor, _manager, service, asset, payload = setup_case(client)
    payload["tools"]["write"]["enabled"] = False
    result = http.put(f"/api/extensions/mcp/{asset['id']}/setup", json=payload)
    assert result.status_code == 200, result.text
    assert not service.store.tool_policy(actor[0].auth_scope, asset["id"], "write")["enabled"]


def test_mcp_stop_use_removes_only_this_users_binding_and_keeps_the_connection(client):
    http, actor, _manager, service, asset, payload = setup_case(client)
    scope = actor[0].auth_scope
    assert http.put(f"/api/extensions/mcp/{asset['id']}/setup", json=payload).status_code == 200
    for _ in range(2):
        assert http.delete(f"/api/extensions/bots/default_assistant/bindings/{asset['id']}").status_code == 200
    assert not service.store.list_bindings(scope, "default_assistant")
    assert service.store.get_asset(scope, asset["id"])["enabled"]
    assert service.store.tool_policy(scope, asset["id"], "lookup")["enabled"]


@pytest.mark.parametrize("failure,expected", [("private", "部署级私网例外"), ("website", "访问范围"), ("dns", "DNS")])
def test_mcp_network_denial_remains_actionable_through_sdk_exception_groups(client, monkeypatch, failure, expected):
    from core.extensions.network import NetworkPolicy, NetworkPolicyError, WebsitePolicyError, NetworkResolutionError
    http, _actor, _manager, _service, asset, _payload = setup_case(client)
    async def denied(*_args, **_kwargs):
        kind = {"private": NetworkPolicyError, "website": WebsitePolicyError, "dns": NetworkResolutionError}[failure]
        raise kind("private diagnostic credential=synthetic")
    monkeypatch.setattr(NetworkPolicy, "resolve", denied)
    result = http.post(f"/api/extensions/mcp/{asset['id']}/test")
    assert result.status_code == 502, result.text
    assert expected in result.json()["detail"], result.text
    assert "synthetic" not in result.text and "private diagnostic" not in result.text
