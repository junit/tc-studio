import io
from types import SimpleNamespace
import zipfile

import pytest

from core.agent.bot_manager import BotManager
from core.agent.engine import AgentEngine
from core.extensions.agent_tools import SkillPackageRun, McpConnectionRun
from core.extensions.bot_tool_scopes import BotToolScopes
from core.extensions.bundles import BundleStore
from core.extensions.mcp_runtime import definition_digest
from core.extensions.service import ExtensionService
from core.extensions.store import ExtensionConflict, ExtensionStore
from core.runtime_context import (
    AuthScope,
    runtime_agent_invocation,
    runtime_auth_scope,
    runtime_is_admin,
    runtime_is_operator,
    runtime_root_bot_id,
    runtime_user_id,
)


@pytest.fixture
def env(tmp_path, monkeypatch):
    scope = AuthScope("synthetic-issuer", "synthetic-tenant", "alice")
    store = ExtensionStore(str(tmp_path / "extensions.db"))
    service = ExtensionService(store, BundleStore(tmp_path / "blobs"), None)
    monkeypatch.setattr(ExtensionService, "for_manager", classmethod(lambda cls, manager: service))
    monkeypatch.setattr(
        "core.agent.capabilities.load_capability_snapshot",
        lambda _: SimpleNamespace(enabled=lambda *args: True, validate_scope=lambda *args: None),
    )
    context = SimpleNamespace(manager=object(), bot_id="bot-a", kind="agent", approval_requester=None, files=None)
    scope_tok = runtime_auth_scope.set(scope)
    op_tok = runtime_is_operator.set(True)
    user_tok = runtime_user_id.set("alice")
    try:
        yield scope, service, context
    finally:
        runtime_user_id.reset(user_tok)
        runtime_is_operator.reset(op_tok)
        runtime_auth_scope.reset(scope_tok)


def test_list_tools_filters_disabled_and_scopes_before_pagination(env):
    scope, service, context = env
    conn = service.save_mcp(scope, name="big-mcp", config={"url": "https://example.org/mcp"})
    service.store.replace_bindings(scope, context.bot_id, [conn["id"]])
    tools = [{"name": f"tool_{i:02d}", "inputSchema": {"type": "object"}} for i in range(40)]
    service.store.save_catalog(
        scope, conn["id"],
        {"protocol_version": "2025-03-26", "server": {"name": "s"}, "tools": tools, "resources": [], "resource_templates": [], "prompts": []},
        version=conn["version"], credential_version=conn["credential_version"],
    )
    # Only tail tools (35..39) are permitted on connection; first 35 are disabled.
    policies = {
        t["name"]: {"schema_digest": definition_digest(t), "enabled": i >= 35, "require_approval": True, "risk": "write"}
        for i, t in enumerate(tools)
    }
    service.store.set_tool_policies(scope, conn["id"], policies, expected_version=conn["version"])
    # Narrow bot scope further to exclude tool_36.
    scoped = {t["name"]: definition_digest(t) for t in tools[35:] if t["name"] != "tool_36"}
    BotToolScopes(service.store).save(
        scope, context.bot_id, conn["id"],
        expected_generation=0, expected_version=conn["version"], mode="selected", tools=scoped,
    )

    run = McpConnectionRun(context)
    page = run.use("list-tools", conn["id"], None, {"offset": 0})
    assert [t["name"] for t in page["tools"]] == ["tool_35", "tool_37", "tool_38", "tool_39"]
    assert page["total"] == 4
    assert page["next_offset"] is None


def test_list_resources_prompts_and_directory_counts(env):
    scope, service, context = env
    conn = service.save_mcp(scope, name="cap-mcp", config={"url": "https://example.org/mcp"})
    service.store.replace_bindings(scope, context.bot_id, [conn["id"]])
    tools = [{"name": "ping", "inputSchema": {"type": "object"}}]
    resources = [{"uri": "mem://doc/1", "name": "doc1"}]
    templates = [{"uriTemplate": "mem://doc/{id}", "name": "doc_tmpl"}]
    prompts = [{"name": "summarize", "description": "Summarize doc"}]
    service.store.save_catalog(
        scope, conn["id"],
        {"protocol_version": "2025-03-26", "server": {"name": "s"}, "tools": tools, "resources": resources, "resource_templates": templates, "prompts": prompts},
        version=conn["version"], credential_version=conn["credential_version"],
    )
    service.store.set_tool_policy(
        scope, conn["id"], "ping",
        schema_digest=definition_digest(tools[0]), enabled=True, require_approval=False, risk="read",
    )

    run = McpConnectionRun(context)
    directory = run.directory()["mcp_connections"]
    assert len(directory) == 1
    assert directory[0]["tool_count"] == 1
    assert directory[0]["resource_count"] == 2
    assert directory[0]["prompt_count"] == 1

    res_page = run.use("list-resources", conn["id"], None, {"offset": 0})
    assert res_page["resources"] == resources
    assert res_page["resource_templates"] == templates
    prompt_page = run.use("list-prompts", conn["id"], None, {"offset": 0})
    assert prompt_page["prompts"] == prompts

    service.save_mcp(scope, asset_id=conn["id"], expected_version=conn["version"], name="cap-mcp-v2", config=conn["config"])
    with pytest.raises(ExtensionConflict):
        run.use("list-resources", conn["id"], None, None)


def test_delegated_extension_run_inherits_root_bot_id(env):
    scope, service, _ = env
    child_ctx = SimpleNamespace(manager=object(), bot_id="child_bot", kind="delegate", approval_requester=None, files=None)
    conn = service.save_mcp(scope, name="child-mcp", config={"url": "https://example.org/mcp"})
    service.store.replace_bindings(scope, "child_bot", [conn["id"]])

    inv_tok = runtime_agent_invocation.set(("run-root-1", "child_bot"))
    root_tok = runtime_root_bot_id.set("parent_bot")
    try:
        run = McpConnectionRun(child_ctx)
        assert run.input_context == {"run_id": "run-root-1", "bot_id": "parent_bot"}
        run.check(conn["id"])
    finally:
        runtime_root_bot_id.reset(root_tok)
        runtime_agent_invocation.reset(inv_tok)


def test_assemble_system_prompt_includes_user_scoped_extensions(tmp_path, monkeypatch):
    manager = BotManager(data_dir=str(tmp_path / "bots"))
    engine = AgentEngine(manager=manager)
    service = ExtensionService.for_manager(manager)
    monkeypatch.setattr("core.agent.capabilities.load_capability_snapshot", lambda _: SimpleNamespace(enabled=lambda *args: True, validate_scope=lambda *args: None))

    alice = AuthScope("iss", "ten", "alice")
    bob = AuthScope("iss", "ten", "bob")
    bot = manager.get_bot("default_assistant")

    t1 = runtime_auth_scope.set(alice)
    u1 = runtime_user_id.set("alice")
    a1 = runtime_is_admin.set(True)
    try:
        conn = service.save_mcp(alice, name="Alice GitHub MCP", config={"url": "https://example.org/mcp", "description": "Issue tracker"})
        tools = [{"name": "search_issues", "inputSchema": {"type": "object"}}]
        service.store.save_catalog(
            alice, conn["id"],
            {"protocol_version": "2025-03-26", "server": {"name": "s"}, "tools": tools, "resources": [{"uri": "issue://1"}], "resource_templates": [], "prompts": [{"name": "triage"}]},
            version=conn["version"], credential_version=conn["credential_version"],
        )
        service.store.set_tool_policy(alice, conn["id"], "search_issues", schema_digest=definition_digest(tools[0]), enabled=True, require_approval=False, risk="read")
        created_skill = service.create_skill_package(alice, "---\nname: incident-playbook\ndescription: Handle outage\n---\nSteps\n")
        service.install(alice, created_skill["asset"]["id"], created_skill["version"]["id"], expected_generation=0)
        service.store.replace_bindings(alice, bot.id, [conn["id"], created_skill["asset"]["id"]])

        alice_prompt = engine.assemble_system_prompt(bot)
        assert "已挂载扩展与外部能力" in alice_prompt
        assert "Alice GitHub MCP" in alice_prompt
        assert "已就绪：1 工具, 1 资源, 1 提示" in alice_prompt
        assert "incident-playbook" in alice_prompt
    finally:
        runtime_is_admin.reset(a1)
        runtime_user_id.reset(u1)
        runtime_auth_scope.reset(t1)

    t2 = runtime_auth_scope.set(bob)
    u2 = runtime_user_id.set("bob")
    try:
        bob_prompt = engine.assemble_system_prompt(bot)
        assert "Alice GitHub MCP" not in bob_prompt
        assert "incident-playbook" not in bob_prompt
    finally:
        runtime_user_id.reset(u2)
        runtime_auth_scope.reset(t2)


def test_delete_bot_cleans_extension_bindings_and_tool_scopes(tmp_path):
    manager = BotManager(data_dir=str(tmp_path / "bots"))
    bot = manager.create_bot("Disposable Bot", "temp bot", "You are temporary")
    service = ExtensionService.for_manager(manager)
    scope = AuthScope("iss", "ten", "alice")
    conn = service.save_mcp(scope, name="c1", config={"url": "https://example.org/mcp"})
    tmpl = service.save_mcp(scope, name="t1", visibility="shared", admin=True, config={"url": "https://shared.example.org/mcp"})
    tool = {"name": "read", "inputSchema": {"type": "object"}}
    service.store.save_catalog(scope, conn["id"], {"protocol_version": "2025-03-26", "server": {"name": "s"}, "tools": [tool], "resources": [], "resource_templates": [], "prompts": []}, version=conn["version"], credential_version=conn["credential_version"])
    service.store.set_tool_policy(scope, conn["id"], "read", schema_digest=definition_digest(tool), enabled=True, require_approval=False, risk="read")
    service.store.replace_bindings(scope, bot.id, [conn["id"]])
    service.store.replace_bot_templates(scope, bot.id, [tmpl["id"]])
    BotToolScopes(service.store).save(scope, bot.id, conn["id"], expected_generation=0, expected_version=conn["version"], mode="selected", tools={"read": definition_digest(tool)})

    assert manager.delete_bot(bot.id) is True
    with service.store.connection() as db:
        for table in ("extension_bindings", "extension_bot_templates", "extension_bot_tool_scopes"):
            assert db.execute(f"SELECT count(*) FROM {table} WHERE bot_id=?", (bot.id,)).fetchone()[0] == 0


def test_list_history_preserves_runtime_and_bot_tools_actions(env):
    scope, service, _ = env
    conn = service.save_mcp(scope, name="hist-mcp", config={"url": "https://example.org/mcp"})
    expected = ["bot.tools", "runtime.prepare", "runtime.repair", "runtime.switch", "runtime.discard"]
    with service.store.connection(write=True) as db:
        for act in expected:
            service.store._audit(db, scope, conn["id"], act)
    actions = {item["action"] for item in service.store.list_history(scope, limit=25)["records"]}
    assert set(expected) <= actions


@pytest.mark.asyncio
async def test_interaction_deadline_preserves_longer_call_timeout(env, monkeypatch):
    from contextlib import asynccontextmanager, contextmanager
    from core.extensions import mcp_runtime as mod

    scope, service, _ = env
    conn = service.save_mcp(
        scope, name="slow-mcp",
        config={"url": "https://example.org/mcp", "connect_timeout": 15.0, "call_timeout": 240.0},
    )
    tool = {"name": "long_op", "inputSchema": {"type": "object"}}
    digest = definition_digest(tool)
    service.store.save_catalog(
        scope, conn["id"],
        {"protocol_version": "2025-03-26", "server": {"name": "s"}, "tools": [tool], "resources": [], "resource_templates": [], "prompts": []},
        version=conn["version"], credential_version=conn["credential_version"],
    )
    service.store.set_tool_policy(scope, conn["id"], "long_op", schema_digest=digest, enabled=True, require_approval=False, risk="read")

    deadlines, read_timeouts = [], []

    class FakeResult:
        def model_dump(self, **kwargs):
            return {"content": [{"type": "text", "text": "ok"}], "isError": False}

    class FakeSession:
        async def call_tool(self, name, arguments, *, read_timeout_seconds=None, **kwargs):
            read_timeouts.append(read_timeout_seconds)
            return FakeResult()

    class FakeClient:
        session = FakeSession()

        async def list_tools(self, cursor=None):
            class Item:
                def model_dump(self, **kwargs):
                    return tool
            return SimpleNamespace(tools=[Item()], next_cursor=None)

    @asynccontextmanager
    async def fake_connect(*args, **kwargs):
        yield FakeClient(), None, None, conn, mod.McpConfig.model_validate(conn["config"])

    @contextmanager
    def fake_deadline(seconds):
        deadlines.append(seconds)
        yield

    monkeypatch.setattr(service.mcp, "connect", fake_connect)
    monkeypatch.setattr(mod, "remote_deadline", fake_deadline)
    monkeypatch.setattr(mod.McpInteraction, "drive", lambda self, op: op(None, None))

    res = await service.mcp.call_tool(
        scope, conn["id"], "long_op", {}, expected_digest=digest,
        input_context={"run_id": "run-1", "bot_id": "bot-1"},
    )
    assert res["content"][0]["text"] == "ok"
    assert deadlines == [255.0]
    assert read_timeouts == [240.0]
