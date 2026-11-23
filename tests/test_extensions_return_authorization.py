"""Current authorization must still hold when local MCP results are accepted."""

import asyncio
import threading
import time
from types import SimpleNamespace

import anyio
from pydantic import BaseModel
import pytest
import pytest_asyncio

from core.agent.bot_manager import BotManager
from core.agent.capabilities import load_capability_snapshot, update_capability_policy
from core.agent.commands import command_catalog, load_command, resolve_command
from core.extensions.agent_tools import McpConnectionRun, SkillPackageRun
from core.extensions.bot_tool_scopes import BotToolScopes
from core.extensions.mcp_runtime import definition_digest
from core.extensions.observation_store import McpActivities
from core.extensions.service import ExtensionService
from core.extensions.store import ExtensionConflict, ExtensionPermissionError, ExtensionStore
from core.runtime_context import runtime_agent_invocation, runtime_auth_scope, runtime_is_operator
from tests.test_extensions_mcp import (
    authorize,
    connection,
    extensions as extensions,
    identity as identity,
    peer as peer,
)


@pytest.fixture
def agent_context(extensions, identity, tmp_path, monkeypatch):
    monkeypatch.setattr(ExtensionService, "for_manager", classmethod(lambda cls, manager: extensions))
    auth = runtime_auth_scope.set(identity)
    operator = runtime_is_operator.set(True)
    invocation = runtime_agent_invocation.set(("return-authorization-test", "default_assistant"))
    try:
        manager = BotManager(data_dir=str(tmp_path / "bots"))
        yield SimpleNamespace(
            manager=manager, bot_id="default_assistant", kind="agent", files=None,
            approval_requester=None, tim_client=None, cloud_client=None,
            snapshot=load_capability_snapshot(manager),
        )
    finally:
        runtime_agent_invocation.reset(invocation)
        runtime_is_operator.reset(operator)
        runtime_auth_scope.reset(auth)


class ToolOutput(BaseModel):
    value: str


@pytest_asyncio.fixture
async def mcp_asset(peer, extensions, identity, agent_context):
    base, server, events = peer
    events["boundary_calls"] = 0

    def result():
        events["boundary_calls"] += 1
        if callback := events.get("on_return"):
            callback()
        return "AUTHORIZED_RESULT"

    @server.tool(name="boundary")
    async def tool() -> ToolOutput:
        return ToolOutput(value=result())

    @server.prompt(name="boundary")
    async def prompt() -> str:
        return result()

    @server.resource("synthetic://boundary")
    async def resource() -> str:
        return result()

    asset = connection(extensions, identity, base)
    catalog = await extensions.mcp.discover(identity, asset["id"])
    definition = next(item for item in catalog["tools"] if item["name"] == "boundary")
    assert definition.get("outputSchema")
    digest = definition_digest(definition)
    extensions.store.set_tool_policy(
        identity, asset["id"], "boundary", schema_digest=digest,
        enabled=True, require_approval=False, risk="read",
    )
    extensions.store.replace_bindings(identity, agent_context.bot_id, [asset["id"]])
    return asset, digest


def assert_mcp_clean(service):
    with service.store.connection() as sql:
        assert sql.execute(
            "SELECT count(*) FROM extension_leases "
            "WHERE purpose IN ('mcp-call','mcp-wait','oauth') AND expires_at>?", (time.time(),),
        ).fetchone()[0] == 0
        assert sql.execute(
            "SELECT count(*) FROM extension_jobs WHERE operation='mcp-activity' "
            "AND state IN ('queued','running','reconnecting')",
        ).fetchone()[0] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("revocation", ["tool-policy", "approval-policy", "schema-digest", "bot-tools", "none"])
async def test_active_agent_rechecks_tool_authorization_after_output_validation(
    peer, extensions, identity, agent_context, mcp_asset, monkeypatch, revocation,
):
    import core.extensions.mcp_runtime as runtime

    asset, digest = mcp_asset
    entered, release = threading.Event(), threading.Event()
    original_validate = runtime.validate_arguments

    def validate(*args, **kwargs):
        if kwargs.get("label") == "MCP 工具输出":
            entered.set()
            assert release.wait(5), "output validation was not released"
        return original_validate(*args, **kwargs)

    monkeypatch.setattr(runtime, "validate_arguments", validate)
    run = McpConnectionRun(agent_context)
    assert run.input_context == {"run_id": "return-authorization-test", "bot_id": agent_context.bot_id}
    task = asyncio.create_task(anyio.to_thread.run_sync(lambda: run.use("call-tool", asset["id"], "boundary", {})))
    try:
        assert await anyio.to_thread.run_sync(lambda: entered.wait(5)), "output validation was not reached"
        if revocation == "tool-policy":
            extensions.store.set_tool_policy(
                identity, asset["id"], "boundary", schema_digest=digest,
                enabled=False, require_approval=False, risk="read",
            )
        elif revocation == "approval-policy":
            extensions.store.set_tool_policy(
                identity, asset["id"], "boundary", schema_digest=digest,
                enabled=True, require_approval=True, risk="write",
            )
        elif revocation == "schema-digest":
            peer[1].remove_tool("boundary")

            @peer[1].tool(name="boundary", description="Changed tool definition")
            async def changed() -> ToolOutput:
                return ToolOutput(value="CHANGED_RESULT")

            catalog = await extensions.mcp.discover(identity, asset["id"])
            changed_digest = definition_digest(next(item for item in catalog["tools"] if item["name"] == "boundary"))
            assert changed_digest != digest
            extensions.store.set_tool_policy(
                identity, asset["id"], "boundary", schema_digest=changed_digest,
                enabled=True, require_approval=False, risk="read",
            )
        elif revocation == "bot-tools":
            BotToolScopes(extensions.store).save(
                identity, agent_context.bot_id, asset["id"], expected_generation=0,
                expected_version=asset["version"], mode="selected", tools={},
            )
        release.set()
        if revocation == "none":
            value = await task
            assert value["structuredContent"] == {"value": "AUTHORIZED_RESULT"}
            assert not value["isError"]
        else:
            with pytest.raises((ExtensionConflict, ExtensionPermissionError)):
                await task
        assert peer[2]["boundary_calls"] == 1
        activity, = McpActivities(extensions.store).list(identity, asset_id=asset["id"])
        assert activity["state"] == ("succeeded" if revocation == "none" else "failed")
        assert activity["error_code"] == (None if revocation == "none" else "interrupted")
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        run.close()
        assert_mcp_clean(extensions)


@pytest.mark.asyncio
async def test_tool_return_rechecks_policy_without_input_context(peer, extensions, identity, mcp_asset):
    asset, digest = mcp_asset

    def revoke():
        extensions.store.set_tool_policy(
            identity, asset["id"], "boundary", schema_digest=digest,
            enabled=False, require_approval=False, risk="read",
        )

    peer[2]["on_return"] = revoke
    try:
        with pytest.raises((ExtensionConflict, ExtensionPermissionError)):
            await extensions.mcp.call_tool(identity, asset["id"], "boundary", {}, expected_digest=digest)
        assert peer[2]["boundary_calls"] == 1
    finally:
        assert_mcp_clean(extensions)


def select_prompt(context, name):
    entry = next(item for item in command_catalog(context.manager, context.bot_id) if item.get("prompt_name") == name)
    return resolve_command(context.manager, context.bot_id, "", {
        "id": entry["id"], "version": entry["version"], "arguments": {},
    })


@pytest.mark.asyncio
@pytest.mark.parametrize("action,revocation", [
    ("get-prompt", "unbind"), ("get-prompt", "capability"),
    ("read-resource", "unbind"), ("read-resource", "capability"),
    ("call-tool", "unbind"), ("call-tool", "capability"),
])
async def test_mcp_result_kinds_reject_revoked_binding_or_capability(
    peer, extensions, identity, agent_context, mcp_asset, action, revocation,
):
    asset, _digest = mcp_asset

    def revoke():
        if revocation == "unbind":
            ExtensionStore(extensions.store.path).replace_bindings(identity, agent_context.bot_id, [])
        else:
            auth = runtime_auth_scope.set(identity)
            try:
                current = load_capability_snapshot(agent_context.manager)
                update_capability_policy(
                    agent_context.manager, sorted(current.disabled_ids | {"mcp"}),
                    expected_version=current.version, catalog_version=current.catalog_version,
                )
            finally:
                runtime_auth_scope.reset(auth)

    selected = select_prompt(agent_context, "boundary") if action == "get-prompt" else None
    peer[2]["on_return"] = revoke
    run = McpConnectionRun(agent_context)
    try:
        def invoke():
            if selected:
                return load_command(agent_context, {"mcp": run}, selected)
            name = "synthetic://boundary" if action == "read-resource" else "boundary"
            return run.use(action, asset["id"], name, {})

        with pytest.raises((ExtensionConflict, ExtensionPermissionError)):
            await anyio.to_thread.run_sync(invoke)
        assert peer[2]["boundary_calls"] == 1
    finally:
        run.close()
        assert_mcp_clean(extensions)


@pytest.mark.asyncio
async def test_mcp_result_kinds_accept_current_authorization(peer, extensions, agent_context, mcp_asset):
    asset, _digest = mcp_asset
    selected = select_prompt(agent_context, "boundary")
    run = McpConnectionRun(agent_context)
    try:
        assert "AUTHORIZED_RESULT" in await anyio.to_thread.run_sync(lambda: load_command(agent_context, {"mcp": run}, selected))
        resource = await anyio.to_thread.run_sync(lambda: run.use("read-resource", asset["id"], "synthetic://boundary", {}))
        assert resource["contents"][0]["text"] == "AUTHORIZED_RESULT"
        tool = await anyio.to_thread.run_sync(lambda: run.use("call-tool", asset["id"], "boundary", {}))
        assert tool["structuredContent"] == {"value": "AUTHORIZED_RESULT"}
        assert not tool["isError"]
        assert peer[2]["boundary_calls"] == 3
    finally:
        run.close()
        assert_mcp_clean(extensions)


@pytest.mark.asyncio
async def test_tool_remote_error_is_finalized_as_failed(peer, extensions, identity, agent_context, mcp_asset):
    asset, _digest = mcp_asset

    def fail():
        raise RuntimeError("synthetic upstream tool failure")

    peer[2]["on_return"] = fail
    run = McpConnectionRun(agent_context)
    try:
        value = await anyio.to_thread.run_sync(lambda: run.use("call-tool", asset["id"], "boundary", {}))
        assert value["isError"]
        activity, = McpActivities(extensions.store).list(identity, asset_id=asset["id"])
        assert activity["state"] == "failed"
        assert activity["error_code"] == "remote_error"
        assert peer[2]["boundary_calls"] == 1
    finally:
        run.close()
        assert_mcp_clean(extensions)


@pytest.mark.asyncio
@pytest.mark.parametrize("response,oauth", [("normal", True), ("error", False), ("oversize", True)])
async def test_selected_prompt_closes_http_clients_and_leases_on_every_return(
    peer, extensions, identity, agent_context, monkeypatch, response, oauth,
):
    import httpx2

    base, server, events = peer

    @server.prompt(name="cleanup")
    async def cleanup() -> str:
        events["cleanup_calls"] = events.get("cleanup_calls", 0) + 1
        if response == "error":
            raise RuntimeError("synthetic upstream failure")
        return "AUTHORIZED_RESULT" if response == "normal" else "x" * (3 * 1024 * 1024)

    asset = connection(extensions, identity, base, auth=oauth)
    if oauth:
        await authorize(extensions, identity, asset, peer)
    await extensions.mcp.discover(identity, asset["id"])
    extensions.store.replace_bindings(identity, agent_context.bot_id, [asset["id"]])
    selected = select_prompt(agent_context, "cleanup")
    clients = []
    original_init = httpx2.AsyncClient.__init__

    def track_client(client, *args, **kwargs):
        original_init(client, *args, **kwargs)
        clients.append(client)

    monkeypatch.setattr(httpx2.AsyncClient, "__init__", track_client)
    run = McpConnectionRun(agent_context)
    try:
        def invoke():
            return load_command(agent_context, {"mcp": run}, selected)

        if response == "normal":
            assert "AUTHORIZED_RESULT" in await anyio.to_thread.run_sync(invoke)
        else:
            with pytest.raises(ValueError):
                await anyio.to_thread.run_sync(invoke)
        assert events["cleanup_calls"] == 1
        activity, = McpActivities(extensions.store).list(identity, asset_id=asset["id"])
        assert activity["state"] == ("succeeded" if response == "normal" else "failed")
        assert activity["error_code"] == (None if response == "normal" else "interrupted")
    finally:
        run.close()
        assert_mcp_clean(extensions)
        assert clients and all(client.is_closed for client in clients)


def install_skill(service, scope, name, *, filename="references/private.txt", body="PINNED_INSTRUCTIONS",
                  expected_generation=0, **kwargs):
    created = service.import_files(scope, [
        ("SKILL.md", f"---\nname: {name}\ndescription: Private instructions\n---\n{body}\n".encode()),
        (filename, b"private package text"),
    ], **kwargs)
    service.install(scope, created["asset"]["id"], created["version"]["id"], expected_generation=expected_generation)
    return created


@pytest.mark.parametrize("revocation", ["unbind", "install-disable", "uninstall", "asset-disable"])
def test_skill_directory_omits_revoked_install_but_keeps_authorized_skill(
    extensions, identity, agent_context, revocation,
):
    created = install_skill(extensions, identity, "revoked")
    control = install_skill(extensions, identity, "control")
    asset_id, control_id = created["asset"]["id"], control["asset"]["id"]
    extensions.store.replace_bindings(identity, agent_context.bot_id, [asset_id, control_id])
    run = SkillPackageRun(agent_context)
    try:
        assert {item["id"] for item in run.directory()["skill_packages"]} == {asset_id, control_id}
        if revocation == "unbind":
            extensions.store.replace_bindings(identity, agent_context.bot_id, [control_id])
        elif revocation == "install-disable":
            extensions.install(identity, asset_id, created["version"]["id"], expected_generation=1, enabled=False)
        elif revocation == "asset-disable":
            asset = extensions.store.get_asset(identity, asset_id)
            extensions.store.save_asset(
                identity, kind=asset["kind"], name=asset["name"], config=asset["config"], enabled=False,
                asset_id=asset_id, expected_version=asset["version"],
            )
            assert asset_id in {item["id"] for item in extensions.store.list_bindings(identity, agent_context.bot_id)}
        else:
            extensions.store.uninstall(identity, asset_id, expected_generation=1)
        remaining = run.directory()["skill_packages"]
        assert [item["id"] for item in remaining] == [control_id]
        assert remaining[0]["enabled"]
        with pytest.raises(ExtensionPermissionError):
            run.use("activate", asset_id, None, None)
    finally:
        run.close()


def test_skill_directory_keeps_run_version_when_current_install_is_upgraded(extensions, identity, agent_context):
    created = install_skill(extensions, identity, "pinned")
    asset_id, version_id = created["asset"]["id"], created["version"]["id"]
    extensions.store.replace_bindings(identity, agent_context.bot_id, [asset_id])
    run = SkillPackageRun(agent_context)
    try:
        install_skill(
            extensions, identity, "pinned", filename="references/new.txt", body="NEW_INSTRUCTIONS",
            asset_id=asset_id, expected_version=created["asset"]["version"], expected_generation=1,
        )
        item, = run.directory()["skill_packages"]
        assert item["version_id"] == version_id
        assert item["files"] == ["SKILL.md", "references/private.txt"]
        assert "PINNED_INSTRUCTIONS" in str(run.use("activate", asset_id, None, None))
        with pytest.raises(ExtensionConflict, match="任务固定"):
            extensions.store.archive_version(identity, asset_id, version_id)
    finally:
        run.close()
    extensions.store.archive_version(identity, asset_id, version_id)


@pytest.mark.parametrize("revocation", ["unbind", "asset-disable", "version-change"])
def test_mcp_directory_omits_revoked_connection_without_replacing_run_snapshot(
    extensions, identity, agent_context, revocation,
):
    asset = extensions.save_mcp(identity, name="revoked", config={"url": "https://fixture.invalid/mcp"})
    control = extensions.save_mcp(identity, name="control", config={"url": "https://fixture.invalid/control"})
    asset_id, control_id = asset["id"], control["id"]
    extensions.store.replace_bindings(identity, agent_context.bot_id, [asset_id, control_id])
    run = McpConnectionRun(agent_context)
    try:
        assert {item["id"] for item in run.directory()["mcp_connections"]} == {asset_id, control_id}
        if revocation == "unbind":
            extensions.store.replace_bindings(identity, agent_context.bot_id, [control_id])
        else:
            extensions.save_mcp(
                identity, name=asset["name"], config={**asset["config"], **(
                    {"url": "https://fixture.invalid/changed"} if revocation == "version-change" else {}
                )}, enabled=revocation != "asset-disable", asset_id=asset_id, expected_version=asset["version"],
            )
        remaining = run.directory()["mcp_connections"]
        assert [item["id"] for item in remaining] == [control_id]
        assert remaining[0]["enabled"]
        assert run.assets[asset_id]["version"] == asset["version"]
        assert run.assets[asset_id]["config"] == asset["config"]
        with pytest.raises((ExtensionPermissionError, ExtensionConflict)):
            run.use("list-tools", asset_id, None, None)
    finally:
        run.close()
