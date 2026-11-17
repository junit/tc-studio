from types import SimpleNamespace

import anyio
import pytest

from core.extensions.mcp_runtime import definition_digest
from core.extensions.runtime_versions import RuntimeVersions
from core.extensions.store import ExtensionConflict, ExtensionNotFound
from tests.test_extensions_package_builds import ALICE, BOB, RUNTIME, _complete_locked, _locked_install, builds as build_fixture, request

builds = build_fixture


def case(builds):
    asset, _, _, _ = _locked_install(builds)
    tools = [{"name": "lookup", "inputSchema": {"type": "object"}}]
    builds.store.save_catalog(ALICE, asset["id"], {"tools": tools}, version=1, credential_version=0)
    builds.store.set_tool_policies(ALICE, asset["id"], {"lookup": {
        "enabled": True, "risk": "read", "require_approval": False, "schema_digest": definition_digest(tools[0]),
    }}, bot_id="bot")
    probes = []
    async def discover(scope, asset_id, **kwargs):
        assert builds.store.get_asset(scope, asset_id)["config"]["build_artifact_id"] == probes[-1]["active"]
        assert kwargs["persist"] is False
        return {"tools": tools + [{"name": "new-tool", "inputSchema": {"type": "object"}}]}
    service = SimpleNamespace(store=builds.store, mcp=SimpleNamespace(discover=discover), public_asset=lambda scope, saved: saved)
    versions = RuntimeVersions(service)
    return asset, versions, probes


def candidate(builds, asset, versions):
    pending = versions.prepare(ALICE, asset["id"], request(arguments=["--zone", "Asia/Shanghai"]), asset["version"])
    job = builds.claim()
    _complete_locked(builds, job, {**RUNTIME, "command": ["/app/new"]}, {"test": "fixed"})
    builds.publish(next(item for item in builds.pending_publications() if item["id"] == pending["id"]))
    assert builds.get(ALICE, pending["id"])["state"] == "ready"
    return pending["id"]


def test_prepare_validate_switch_and_rollback_preserve_identity_policy_and_binding(builds):
    asset, versions, probes = case(builds)
    current_artifact = asset["config"]["build_artifact_id"]
    version_id = candidate(builds, asset, versions)
    assert builds.store.get_asset(ALICE, asset["id"]) == asset
    assert len(builds.store.list_assets(ALICE, "mcp")) == 1
    with pytest.raises(ExtensionConflict, match="验证"):
        versions.activate(ALICE, asset["id"], version_id, 1)
    probes.append({"active": current_artifact})
    result = anyio.run(versions.validate, ALICE, asset["id"], version_id, 1)
    assert result["versions"][0]["validated"]
    updated = versions.activate(ALICE, asset["id"], version_id, 1)
    assert updated["id"] == asset["id"] and updated["version"] == 2
    assert updated["config"]["build_artifact_id"] != current_artifact
    assert builds.store.get_catalog(ALICE, asset["id"])["stale"] is False
    assert builds.store.tool_policy(ALICE, asset["id"], "new-tool") is None
    assert builds.store.tool_policy(ALICE, asset["id"], "lookup")["enabled"]
    assert builds.store.list_bindings(ALICE, "bot")[0]["id"] == asset["id"]
    old = next(row for row in versions.list(ALICE, asset["id"])["versions"] if not row["current"])
    probes.append({"active": updated["config"]["build_artifact_id"]})
    anyio.run(versions.validate, ALICE, asset["id"], old["id"], 2)
    rolled = versions.activate(ALICE, asset["id"], old["id"], 2)
    assert rolled["config"]["build_artifact_id"] == current_artifact and rolled["version"] == 3


def test_failed_probe_and_concurrent_edit_never_replace_live_runtime(builds):
    asset, versions, probes = case(builds)
    version_id = candidate(builds, asset, versions)
    async def fail(*args, **kwargs):
        raise ValueError("probe failed")
    versions.service.mcp.discover = fail
    with pytest.raises(ValueError, match="probe failed"):
        anyio.run(versions.validate, ALICE, asset["id"], version_id, 1)
    assert builds.store.get_asset(ALICE, asset["id"]) == asset
    with pytest.raises(ExtensionNotFound):
        versions.list(BOB, asset["id"])
    builds.store.save_asset(ALICE, kind="mcp", name=asset["name"], config=asset["config"], asset_id=asset["id"], expected_version=1)
    with pytest.raises(ExtensionConflict):
        versions.activate(ALICE, asset["id"], version_id, 1)


def test_retained_versions_pin_gc_until_discarded(builds):
    asset, versions, probes = case(builds)
    version_id = candidate(builds, asset, versions)
    import time
    assert builds.reserve_collection(now=time.time() + 48 * 3600) is None
    versions.discard(ALICE, asset["id"], version_id, 1)
    reserved = builds.reserve_collection(now=time.time() + 48 * 3600)
    assert reserved and reserved["artifacts"][0][0]["command"] == ["/app/new"]


def test_failed_revalidation_invalidates_old_success(builds):
    asset, versions, probes = case(builds)
    version_id = candidate(builds, asset, versions)
    probes.append({"active": asset["config"]["build_artifact_id"]})
    anyio.run(versions.validate, ALICE, asset["id"], version_id, 1)
    async def failed(*args, **kwargs):
        raise ValueError("new attempt failed")
    versions.service.mcp.discover = failed
    with pytest.raises(ValueError):
        anyio.run(versions.validate, ALICE, asset["id"], version_id, 1)
    with pytest.raises(ExtensionConflict, match="验证"):
        versions.activate(ALICE, asset["id"], version_id, 1)


def test_new_candidate_credentials_do_not_change_live_version_or_active_secrets(builds):
    from core.extensions.secrets import SecretVault
    asset, versions, probes = case(builds)
    versions.service.vault = vault = SecretVault(builds.store, key=b"s" * 32)
    vault.put(ALICE, asset["id"], {"env.API_KEY": "active-value"}, invalidate=False)
    intent = versions.prepare(ALICE, asset["id"], request(secret_env_names=["API_KEY", "NEW_KEY"]), 1)
    job = builds.claim()
    _complete_locked(builds, job, {**RUNTIME, "secret_env_names": ["API_KEY", "NEW_KEY"]}, {"fixed": "lock"})
    builds.publish(builds.pending_publications()[0])
    state = versions.list(ALICE, asset["id"])
    assert state["versions"][0]["credential_fields"] == ["NEW_KEY"]
    assert state["versions"][0]["missing_credentials"] == ["NEW_KEY"]
    probes.append({"active": asset["config"]["build_artifact_id"]})
    anyio.run(versions.validate, ALICE, asset["id"], intent["id"], 1)
    state = versions.credentials(ALICE, asset["id"], intent["id"], 1, {"env.NEW_KEY": "candidate-value"})
    assert not state["versions"][0]["validated"] and not state["versions"][0]["missing_credentials"]
    assert builds.store.get_asset(ALICE, asset["id"]) == asset
    assert vault.get(ALICE, asset["id"], "env.API_KEY") == "active-value"
    assert vault.get(ALICE, asset["id"], "env.NEW_KEY") == "candidate-value"
    with pytest.raises(ValueError, match="新增"):
        versions.credentials(ALICE, asset["id"], intent["id"], 1, {"env.API_KEY": "cannot-overwrite-active"})


def test_real_runtime_candidate_override_uses_candidate_and_isolates_circuit(builds, monkeypatch):
    from contextlib import asynccontextmanager
    from core.extensions.mcp_runtime import McpRuntime, UpstreamError
    from core.extensions.secrets import SecretVault
    from pydantic import BaseModel
    asset, versions, probes = case(builds)
    version_id = candidate(builds, asset, versions)
    runtime = McpRuntime(builds.store, SecretVault(builds.store, key=b"r" * 32))
    versions.service.mcp = runtime
    observations = []
    fail = [False]
    @asynccontextmanager
    async def stdio(store, vault, scope, asset_id, template_id, **kwargs):
        observations.append(kwargs["artifact_id"])
        yield object()
    class Info(BaseModel):
        name: str = "candidate"
    class Client:
        def __init__(self, *args, **kwargs):
            self.transport = args[0]
            self.server_capabilities = SimpleNamespace(tools=True, resources=False, prompts=False)
            self.protocol_version = "test"
            self.server_info = Info()
        async def __aenter__(self):
            await self.transport.__aenter__()
            if fail[0]:
                raise TimeoutError("unavailable candidate")
            return self
        async def __aexit__(self, *args):
            await self.transport.__aexit__(*args)
        async def list_tools(self, **kwargs):
            return SimpleNamespace(tools=[], next_cursor=None)
    monkeypatch.setattr("core.extensions.mcp_runtime.open_stdio", stdio)
    monkeypatch.setattr("core.extensions.mcp_runtime.Client", Client)
    monkeypatch.setattr("core.extensions.stdio.check_image", lambda *args: None)
    anyio.run(versions.validate, ALICE, asset["id"], version_id, 1)
    assert observations and observations[0] != asset["config"]["build_artifact_id"]
    assert builds.store.get_catalog(ALICE, asset["id"])["catalog"]["tools"][0]["name"] == "lookup"
    fail[0] = True
    for _ in range(4):
        with pytest.raises(UpstreamError):
            anyio.run(versions.validate, ALICE, asset["id"], version_id, 1)
    active, config = runtime.asset(ALICE, asset["id"])
    assert runtime.admission.view(ALICE, active, config)["failures"] == 0
