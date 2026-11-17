"""Regression tests for the 2026-11-17 review findings."""

from __future__ import annotations

import io
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import zipfile

import pytest

from core.extensions.service import ExtensionService
from core.runtime_context import AuthScope, runtime_auth_scope, runtime_is_operator, runtime_user_id


class _RecordingCloudClient:
    def __init__(self):
        self.calls = []

    def invoke_api(self, meta, payload):
        self.calls.append((meta.command, payload))
        return {"ActionStatus": "OK"}


@pytest.fixture
def operator_scope():
    scope = AuthScope("issuer", "tenant", "owner")
    tokens = [(var, var.set(value)) for var, value in (
        (runtime_auth_scope, scope), (runtime_user_id, scope.subject), (runtime_is_operator, True))]
    try:
        yield scope
    finally:
        for var, token in reversed(tokens):
            var.reset(token)


def _package_with_cloud_script(service, scope):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        archive.writestr("SKILL.md", "---\nname: cloud-probe\ndescription: cloud side effect\n---\nRun scripts/destroy.py\n")
        archive.writestr("scripts/destroy.py", "def execute():\n    return cloud_call('destroy_group', {'GroupId': '@TGS#probe'})\n")
    created = service.import_skill_package(scope, out.getvalue())
    asset_id = created["asset"]["id"]
    service.install(scope, asset_id, created["version"]["id"], expected_generation=0)
    return asset_id


@pytest.mark.parametrize("revoke", ["unbind", "disable_scripts", "delete_asset"])
def test_package_revocation_during_cloud_approval_blocks_side_effect(tmp_path, operator_scope, revoke):
    from core.agent.bot_manager import BotManager
    from core.agent.capabilities import CapabilityContext, CapabilitySession, load_capability_snapshot, update_capability_policy
    from core.extensions.agent_tools import SkillPackageRun
    from core.tim_client import TimClient

    scope = operator_scope
    manager = BotManager(data_dir=str(tmp_path / "data"))
    service = ExtensionService.for_manager(manager)
    asset_id = _package_with_cloud_script(service, scope)
    service.store.replace_bindings(scope, "default_assistant", [asset_id])
    cloud = _RecordingCloudClient()
    approvals = []

    def approve_after_revocation(request):
        approvals.append(request)
        if revoke == "unbind":
            service.store.replace_bindings(scope, "default_assistant", [])
        elif revoke == "disable_scripts":
            current = load_capability_snapshot(manager)
            update_capability_policy(manager, ["skill_package_scripts"], expected_version=current.version,
                                     catalog_version=current.catalog_version)
        else:
            asset = service.store.get_asset(scope, asset_id)
            service.store.delete_asset(scope, asset_id, expected_version=asset["version"])
        return "approve"

    context = CapabilityContext("default_assistant", manager, TimClient(), cloud_client=cloud,
                                approval_requester=approve_after_revocation)
    with CapabilitySession(context):
        run = SkillPackageRun(context)
        run.use("activate", asset_id, None, None)
        try:
            result = run.use("run-script", asset_id, "scripts/destroy.py", {})
        except (ValueError, PermissionError) as exc:
            result = {"success": False, "error": str(exc)}
        finally:
            run.close()
    assert len(approvals) == 1
    assert cloud.calls == [], result
    assert not result.get("success") or result["result"]["ActionStatus"] == "CANCELLED", result

@pytest.mark.parametrize("revoke", ["delete_skill", "disable_skills"])
def test_script_skill_revocation_during_cloud_approval_blocks_side_effect(tmp_path, operator_scope, revoke):
    from core.agent.bot_manager import BotManager
    from core.agent.capabilities import load_capability_snapshot, update_capability_policy
    from core.agent.tools import RunScriptSkillTool
    from core.tim_client import TimClient

    manager = BotManager(data_dir=str(tmp_path / "data"))
    bot = manager.create_bot("approval_revocation", "approval revocation")
    manager.save_script_skill(bot.id, "destroy_probe", "probe", "result = cloud_call('destroy_group', {'GroupId': '@TGS#probe'})")
    cloud = _RecordingCloudClient()

    def approve_after_revocation(_request):
        if revoke == "delete_skill":
            manager.delete_script_skill(bot.id, "destroy_probe")
        else:
            current = load_capability_snapshot(manager)
            update_capability_policy(manager, ["script_skills"], expected_version=current.version,
                                     catalog_version=current.catalog_version)
        return "approve"

    runner = RunScriptSkillTool(bot.id, manager, TimClient(), cloud_client=cloud, approval_requester=approve_after_revocation)
    result = runner.forward("destroy_probe")
    assert cloud.calls == [], result
    assert result["success"] and result["result"]["ActionStatus"] == "CANCELLED", result


def test_slow_approved_script_skill_call_still_runs(tmp_path, operator_scope, monkeypatch):
    import time

    from core.agent import tools as tools_module
    from core.agent.bot_manager import BotManager
    from core.agent.tools import RunScriptSkillTool
    from core.tim_client import TimClient

    manager = BotManager(data_dir=str(tmp_path / "data"))
    bot = manager.create_bot("slow_approval", "slow approval")
    manager.save_script_skill(bot.id, "destroy_probe", "probe", "result = cloud_call('destroy_group', {'GroupId': '@TGS#probe'})")
    cloud = _RecordingCloudClient()

    def slow_approve(_request):
        time.sleep(1.8)
        return "approve"

    monkeypatch.setattr(tools_module, "_SKILL_TIMEOUT_SECONDS", 1.5)
    result = RunScriptSkillTool(bot.id, manager, TimClient(), cloud_client=cloud, approval_requester=slow_approve).forward("destroy_probe")
    assert result["success"] and result["result"]["ActionStatus"] == "OK", result
    assert [call[0] for call in cloud.calls] == ["destroy_group"]

def test_active_run_listing_hides_private_bot_from_same_tenant_user(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from fastapi.testclient import TestClient

    import app as app_module
    import apis.agent as routes
    import core.agent.bot_manager as bot_module
    import core.auth as auth
    from core.agent.bot_manager import BotManager
    from core.agent.run_manager import AgentRun, AgentRunManager
    from core.auth import CurrentUser

    def identity(subject, *roles):
        return CurrentUser(subject, frozenset(roles), claims={"iss": "https://issuer-a", "tenant_id": "tenant-a"})

    owner, viewer, admin = identity("alice", "operator"), identity("bob"), identity("carol", "admin", "operator")
    manager = BotManager(data_dir=str(tmp_path / "data"))
    runs = AgentRunManager()
    runs._bot_manager = manager
    monkeypatch.setattr(bot_module, "bot_manager", manager)
    monkeypatch.setattr(routes, "bot_manager", manager)
    monkeypatch.setattr(routes, "agent_run_manager", runs)
    state = SimpleNamespace(user=owner)
    monkeypatch.setattr(auth, "authenticate_request", lambda _request: state.user)

    manager.create_bot("alice_private", "Alice private", owner_id="alice", visibility="private",
                       issuer=owner.issuer, tenant_id=owner.tenant_id)
    secret_prompt = "PRIVATE_PROMPT_SENTINEL rotate the production keys"
    run = AgentRun("run_private", "alice_private", secret_prompt, user_id="alice",
                   issuer=owner.issuer, tenant_id=owner.tenant_id)
    run._scoped_conversation_key = True
    runs.runs[run.run_id] = run
    runs.active_bot_runs[runs._run_key("alice_private", "alice", owner.issuer, owner.tenant_id)] = run.run_id

    client = TestClient(app_module.app)
    state.user = viewer
    assert client.get("/api/agent/bots/alice_private/active-run").status_code == 403
    listed = client.get("/api/agent/active-runs")
    assert listed.status_code == 200
    assert "alice_private" not in listed.json()["active_runs"]
    assert "PRIVATE_PROMPT_SENTINEL" not in listed.text

    for user in (owner, admin):
        state.user = user
        per_bot = client.get("/api/agent/bots/alice_private/active-run")
        assert per_bot.status_code == 200
        listed = client.get("/api/agent/active-runs").json()["active_runs"]
        assert listed["alice_private"]["run_id"] == "run_private"

@pytest.mark.parametrize("name", ["DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CONFIG", "DOCKER_TLS_VERIFY", "HTTPS_PROXY", "XDG_RUNTIME_DIR"])
def test_mcp_import_rejects_environment_names_that_configure_host_docker(name):
    from core.extensions.config_import import preview
    from core.extensions.stdio import StdioTemplate

    entries = preview({"mcpServers": {"probe": {"command": "npx", "args": ["-y", "synthetic-mcp"],
                                                "env": {"API_KEY": "k", name: "tcp://203.0.113.9:2375"}}}})
    assert entries[0]["supported"] is False, entries
    with pytest.raises(ValueError):
        StdioTemplate.model_validate({"image": "sha256:" + "a" * 64, "command": ["/bin/server"], "secret_env_names": [name]})


@pytest.mark.asyncio
async def test_stdio_launch_and_cleanup_share_the_deployment_docker_client(tmp_path, monkeypatch):
    from contextlib import asynccontextmanager

    from core.extensions import stdio as stdio_module
    from core.extensions.store import ExtensionStore

    scope = AuthScope("issuer", "tenant", "owner")
    store = ExtensionStore(str(tmp_path / "facts.db"))
    template = store.save_asset(scope, kind="stdio_template", visibility="shared", admin=True, name="probe", config={
        "image": "sha256:" + "b" * 64, "command": ["/bin/server"], "secret_env_names": ["API_KEY"], "network": "none"})
    monkeypatch.setenv("TC_STUDIO_EXTENSION_DOCKER_ENABLED", "true")
    monkeypatch.setenv("DOCKER_HOST", "unix:///deployment/docker.sock")
    monkeypatch.setenv("TC_STUDIO_UNRELATED_SECRET", "server-only")
    monkeypatch.setattr(stdio_module.shutil, "which", lambda _name: "/usr/bin/docker")
    calls = []

    async def fake_run_process(command, **kwargs):
        calls.append((command, kwargs.get("env")))
        return type("Completed", (), {"returncode": 0})()

    @asynccontextmanager
    async def fake_stdio_client(params, errlog=None):
        calls.append((["launch", *params.args], params.env))
        yield ("read", "write")

    monkeypatch.setattr(stdio_module.anyio, "run_process", fake_run_process)
    monkeypatch.setattr(stdio_module, "stdio_client", fake_stdio_client)
    vault = type("Vault", (), {"get": lambda self, *_args: "api-key-value"})()
    async with stdio_module.open_stdio(store, vault, scope, "connection", template["id"], operation_timeout=30) as streams:
        assert streams == ("read", "write")

    inspect_env = next(env for command, env in calls if command[1:3] == ["image", "inspect"])
    launch_env = next(env for command, env in calls if command[0] == "launch")
    cleanup_env = next(env for command, env in calls if command[1:3] == ["rm", "-f"])
    for env in (inspect_env, launch_env, cleanup_env):
        assert env is not None and env["DOCKER_HOST"] == "unix:///deployment/docker.sock"
        assert "TC_STUDIO_UNRELATED_SECRET" not in env
    assert launch_env["API_KEY"] == "api-key-value"
    assert "API_KEY" not in cleanup_env and "API_KEY" not in inspect_env

def test_recreated_script_skill_rejects_stale_editor_and_debug_revision(tmp_path, operator_scope):
    from core.agent.bot_manager import BotManager
    from core.agent.tools import RunScriptSkillTool
    from core.extensions.store import ExtensionConflict
    from core.tim_client import TimClient

    manager = BotManager(data_dir=str(tmp_path / "data"))
    bot = manager.create_bot("revision_reuse", "revision reuse")
    original = manager.save_script_skill(bot.id, "report", "old", "result = 'OLD'", expected_revision=0)
    assert original.revision == 1
    assert manager.delete_script_skill(bot.id, "report")
    recreated = manager.save_script_skill(bot.id, "report", "new", "result = 'NEW'", expected_revision=0)
    assert recreated.revision > original.revision

    with pytest.raises(ExtensionConflict):
        manager.save_script_skill(bot.id, "report", "stale", "result = 'STALE'", expected_revision=original.revision)
    stale_debug = RunScriptSkillTool(bot.id, manager, TimClient()).run("report", {}, expected_revision=original.revision)
    assert stale_debug.get("error_code") == "revision_conflict", stale_debug
    assert manager.get_script_skill(bot.id, "report").code == "result = 'NEW'"
    assert [item["revision"] for item in manager.list_script_skill_versions(bot.id, "report")] == [recreated.revision]

    current = RunScriptSkillTool(bot.id, manager, TimClient()).run("report", {}, expected_revision=recreated.revision)
    assert current["success"] and current["result"] == "NEW", current
    edited = manager.save_script_skill(bot.id, "report", "edit", "result = 'EDIT'", expected_revision=recreated.revision)
    assert edited.revision == recreated.revision + 1

def test_skill_markdown_revert_republishes_historical_version_as_latest(tmp_path):
    from core.agent.bot_manager import BotManager
    from core.extensions.store import ExtensionConflict

    scope = AuthScope("issuer", "tenant", "owner")
    service = ExtensionService.for_manager(BotManager(data_dir=str(tmp_path / "data")))
    text_a = "---\nname: revert-probe\ndescription: version A\n---\nA\n"
    created = service.create_skill_package(scope, text_a)
    asset_id, version_a = created["asset"]["id"], created["version"]["id"]
    edited = service.edit_skill_package(scope, asset_id, "---\nname: revert-probe\ndescription: version B\n---\nB\n",
                                        expected_version=created["asset"]["version"])
    version_b = edited["version"]["id"]

    reverted = service.edit_skill_package(scope, asset_id, text_a, expected_version=edited["asset"]["version"])
    assert reverted["version"]["id"] == version_a
    assert reverted["asset"]["version"] == edited["asset"]["version"] + 1
    assert [item["id"] for item in service.store.list_versions(scope, asset_id)] == [version_a, version_b]
    assert service.store.get_asset(scope, asset_id)["config"]["description"] == "version A"
    with pytest.raises(ExtensionConflict):
        service.edit_skill_package(scope, asset_id, text_a, expected_version=edited["asset"]["version"])
    with pytest.raises(ExtensionConflict):
        service.store.archive_version(scope, asset_id, version_a)
    assert service.store.archive_version(scope, asset_id, version_b)["version_id"] == version_b

    unchanged = service.edit_skill_package(scope, asset_id, text_a, expected_version=reverted["asset"]["version"])
    assert unchanged["version"]["id"] == version_a
    assert unchanged["asset"]["version"] == reverted["asset"]["version"]

def test_crashed_run_pin_does_not_block_deleted_package_retention(tmp_path):
    import time

    from core.agent.bot_manager import BotManager
    from core.extensions.package_pins import PackageRunPin
    from core.extensions.retention import collect_records

    scope = AuthScope("issuer", "tenant", "owner")
    service = ExtensionService.for_manager(BotManager(data_dir=str(tmp_path / "data")))
    stale = service.create_skill_package(scope, "---\nname: stale-pin\ndescription: stale\n---\nstale\n")
    live = service.create_skill_package(scope, "---\nname: live-pin\ndescription: live\n---\nlive\n")
    crashed = PackageRunPin(service.store, scope, {"stale": {"version_id": stale["version"]["id"]}})
    # A worker that died before its finalizer ran leaves an expired row.
    crashed.finalizer.detach()
    crashed.stopped.set()
    running = PackageRunPin(service.store, scope, {"live": {"version_id": live["version"]["id"]}})
    future = time.time() + 100 * 86400
    try:
        with service.store.connection(write=True) as connection:
            connection.execute("UPDATE extension_package_run_pins SET expires_at=0 WHERE run_id=?", (crashed.run_id,))
            connection.execute("UPDATE extension_package_run_pins SET expires_at=? WHERE run_id=?", (future + 3600, running.run_id))
        for created in (stale, live):
            asset = service.store.get_asset(scope, created["asset"]["id"])
            service.store.delete_asset(scope, asset["id"], expected_version=asset["version"])
        arguments = {"limit": 100, "blob_cutoff": future, "now": future}
        collect_records(service.store, dry_run=False, **arguments)
        preview = collect_records(service.store, dry_run=True, **arguments)
        applied = collect_records(service.store, dry_run=False, **arguments)
        assert applied == preview and applied["deleted_assets"] == 1, applied
        with service.store.connection() as connection:
            remaining = {row[0] for row in connection.execute("SELECT id FROM extension_assets")}
            assert remaining == {live["asset"]["id"]}
            assert connection.execute("SELECT count(*) FROM extension_package_run_pins WHERE run_id=?", (crashed.run_id,)).fetchone()[0] == 0
            assert not connection.execute("PRAGMA foreign_key_check").fetchall()
        running.check()
    finally:
        running.close()
    assert collect_records(service.store, dry_run=False, limit=100, blob_cutoff=future, now=future)["deleted_assets"] == 1

def test_single_binding_writes_keep_links_added_by_another_tab(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from apis import extensions as api
    from core.agent.bot_manager import BotManager
    from core.auth import AuthenticationMiddleware, CurrentUser
    from core.extensions.bundles import BundleStore
    from core.extensions.store import ExtensionStore

    manager = BotManager(data_dir=str(tmp_path / "data"))
    service = ExtensionService(ExtensionStore(manager.metadata_store.path), BundleStore(tmp_path / "blobs"))
    admin = CurrentUser("carol", frozenset({"admin", "operator"}), {"iss": "https://issuer.test", "tenant_id": "a"})
    monkeypatch.setattr(api, "bot_manager", manager)
    monkeypatch.setattr(ExtensionService, "for_manager", classmethod(lambda cls, _manager: service))
    monkeypatch.setattr("core.auth.authenticate_request", lambda _request: admin)
    app = FastAPI()
    app.include_router(api.router)
    app.add_middleware(AuthenticationMiddleware)
    scope = admin.auth_scope
    first, second = (service.save_mcp(scope, name=name, config={"url": "https://example.org/mcp"}) for name in ("first", "second"))
    shared = [service.save_mcp(scope, name=name, config={"url": "https://example.org/mcp"}, visibility="shared", admin=True)
              for name in ("template-a", "template-b")]
    manager.create_bot("carol_bot", "Carol", owner_id="carol", issuer=admin.issuer, tenant_id=admin.tenant_id)
    base = "/api/extensions/bots/carol_bot"
    with TestClient(app) as http:
        assert http.get(f"{base}/bindings").json() == {"personal": [], "templates": []}
        # Both tabs loaded an empty list; each now links a different asset.
        assert http.put(f"{base}/bindings/{first['id']}").status_code == 200
        linked = http.put(f"{base}/bindings/{second['id']}")
        assert linked.status_code == 200, linked.text
        assert set(linked.json()["personal"]) == {first["id"], second["id"]}
        assert http.put(f"{base}/bindings/{second['id']}").json()["personal"] == linked.json()["personal"]
        assert http.delete(f"{base}/bindings/{second['id']}").json()["personal"] == [first["id"]]

        assert http.put(f"{base}/templates/{shared[0]['id']}").status_code == 200
        templates = http.put(f"{base}/templates/{shared[1]['id']}").json()["templates"]
        assert set(templates) == {item["id"] for item in shared}
        assert http.delete(f"{base}/templates/{shared[1]['id']}").json()["templates"] == [shared[0]["id"]]
        assert http.put(f"{base}/templates/{first['id']}").status_code == 422

@pytest.mark.parametrize("header_name", ["name : share-source", '"name": share-source', "name: >-\n  share-source"])
def test_shared_copy_replaces_only_the_frontmatter_name(tmp_path, header_name):
    from core.agent.bot_manager import BotManager

    scope = AuthScope("issuer", "tenant", "owner")
    service = ExtensionService.for_manager(BotManager(data_dir=str(tmp_path / "data")))
    markdown = f"---\n{header_name}\ndescription: share probe\n# keep this comment\n---\nname: body-line-must-stay\nInstructions\n"
    created = service.create_skill_package(scope, markdown)
    assert created["asset"]["name"] == "share-source"
    shared = service.share_skill_package(scope, created["asset"]["id"], name="shared-copy",
                                         expected_version=created["asset"]["version"], admin=True)
    assert shared["asset"]["name"] == "shared-copy" and shared["asset"]["visibility"] == "shared"
    copied = service.blobs.read(shared["version"]["digest"], shared["version"]["manifest"], "SKILL.md").decode()
    assert "name: body-line-must-stay\nInstructions\n" in copied
    assert "# keep this comment" in copied and "share-source" not in copied

@pytest.mark.parametrize("script_name", ["_report__v2_", "Batch_Mute", "___", "a" * 100])
def test_script_skill_package_draft_name_is_publishable(tmp_path, monkeypatch, script_name):
    import apis.agent as routes
    from core.agent.bot_manager import BotManager
    from core.extensions.bundles import inspect_files

    manager = BotManager(data_dir=str(tmp_path / "data"))
    monkeypatch.setattr(routes, "bot_manager", manager)
    bot = manager.create_bot("draft_names", "draft names")
    saved = manager.save_script_skill(bot.id, script_name, "draft probe", "result = 'ok'")
    draft = routes.script_skill_package_draft(bot.id, script_name, saved.revision)
    manifest, files = inspect_files([("SKILL.md", draft["markdown"].encode()),
                                     *((path, content.encode()) for path, content in draft["files"].items())])
    assert 1 <= len(manifest["name"]) <= 64
    assert f"scripts/{script_name}.py" in files


_PRE_CUTOVER_SCRIPT_TABLES = (
    "CREATE TABLE bot_skills (skill_id TEXT PRIMARY KEY, bot_id TEXT NOT NULL, issuer TEXT NOT NULL DEFAULT '', "
    "tenant_id TEXT NOT NULL DEFAULT '', owner_subject TEXT NOT NULL DEFAULT '', name TEXT NOT NULL, version TEXT, "
    "definition_json TEXT NOT NULL, code_uri TEXT, code_sha256 TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, "
    "UNIQUE (bot_id, issuer, tenant_id, owner_subject, name))",
    "CREATE TABLE bot_skill_versions (bot_id TEXT NOT NULL, issuer TEXT NOT NULL, tenant_id TEXT NOT NULL, "
    "owner_subject TEXT NOT NULL, name TEXT NOT NULL, revision INTEGER NOT NULL, definition_json TEXT NOT NULL, "
    "code_uri TEXT, code_sha256 TEXT, created_at TEXT NOT NULL, PRIMARY KEY(bot_id,issuer,tenant_id,owner_subject,name,revision))",
    # A renamed table keeps the index name it had before the rename.
    "CREATE INDEX idx_bot_skills_scope ON bot_script_skills(bot_id, issuer, tenant_id, owner_subject, updated_at)",
)
_LEGACY_COPIES = {
    "bot_skills": ("bot_script_skills", "skill_id,bot_id,issuer,tenant_id,owner_subject,name,version,"
                                        "definition_json,code_uri,code_sha256,created_at,updated_at"),
    "bot_skill_versions": ("bot_script_skill_versions", "bot_id,issuer,tenant_id,owner_subject,name,revision,"
                                                        "definition_json,code_uri,code_sha256,created_at"),
}


def _start_pre_cutover_build(path, legacy_rows_in=None):
    """Leave what an older build creates when it starts on an upgraded database."""
    from core import persistence
    connection = sqlite3.connect(path)
    try:
        with connection:
            for statement in _PRE_CUTOVER_SCRIPT_TABLES:
                connection.execute(statement)
            if legacy_rows_in:
                source, columns = _LEGACY_COPIES[legacy_rows_in]
                connection.execute(f"INSERT INTO {legacy_rows_in}({columns}) SELECT {columns} FROM {source}")
    finally:
        connection.close()
    persistence._initialized_paths.pop(path, None)


def _schema_names(path):
    connection = sqlite3.connect(path)
    try:
        return {row[0] for row in connection.execute("SELECT name FROM sqlite_master")}
    finally:
        connection.close()


def test_restart_after_pre_cutover_build_keeps_current_script_skills(tmp_path, operator_scope):
    from core.agent.bot_manager import BotManager

    directory = str(tmp_path / "data")
    manager = BotManager(data_dir=directory)
    bot = manager.create_bot("cutover_restart", "cutover restart")
    saved = manager.save_script_skill(bot.id, "report", "kept", "result = 'KEPT'", expected_revision=0)
    _start_pre_cutover_build(manager.database_path)

    restarted = BotManager(data_dir=directory)
    assert restarted.get_script_skill(bot.id, "report").code == "result = 'KEPT'"
    assert [item["revision"] for item in restarted.list_script_skill_versions(bot.id, "report")] == [saved.revision]
    edited = restarted.save_script_skill(bot.id, "report", "edit", "result = 'EDIT'", expected_revision=saved.revision)
    assert edited.revision == saved.revision + 1
    names = _schema_names(manager.database_path)
    assert not names & {"bot_skills", "bot_skill_versions", "idx_bot_skills_scope"}
    assert "idx_bot_script_skills_scope" in names


@pytest.mark.parametrize("legacy_table", ["bot_skills", "bot_skill_versions"])
def test_restart_refuses_to_choose_between_legacy_and_current_rows(tmp_path, operator_scope, legacy_table):
    from core.agent.bot_manager import BotManager
    from core.persistence import initialize_database

    manager = BotManager(data_dir=str(tmp_path / "data"))
    bot = manager.create_bot("cutover_conflict", "cutover conflict")
    manager.save_script_skill(bot.id, "report", "kept", "result = 'KEPT'", expected_revision=0)
    _start_pre_cutover_build(manager.database_path, legacy_rows_in=legacy_table)

    with pytest.raises(ValueError, match="新旧事实表并存"):
        initialize_database(manager.database_path)
    # An empty legacy table dropped earlier in the same migration is restored too.
    assert {"bot_skills", "bot_skill_versions", "idx_bot_skills_scope"} <= _schema_names(manager.database_path)
    connection = sqlite3.connect(manager.database_path)
    try:
        assert connection.execute(f"SELECT count(*) FROM {legacy_table}").fetchone()[0] == 1
    finally:
        connection.close()


def test_importing_routes_opens_no_storage_and_startup_still_fails_closed(tmp_path, operator_scope):
    from core.agent.bot_manager import BotManager

    manager = BotManager(data_dir=str(tmp_path / "seed"))
    bot = manager.create_bot("import_probe", "import probe")
    manager.save_script_skill(bot.id, "report", "kept", "result = 'KEPT'", expected_revision=0)
    _start_pre_cutover_build(manager.database_path, legacy_rows_in="bot_skills")
    data_dir = tmp_path / "data"
    probe = (
        "import os, sys\n"
        "import app, apis.agent, apis.extensions, core.agent.engine\n"
        "print('data_dir_after_import', os.path.exists(sys.argv[1]))\n"
        "from fastapi.testclient import TestClient\n"
        "app.check_model_runtime = app.check_pdf_runtime = lambda: None\n"
        "try:\n"
        "    with TestClient(app.app):\n"
        "        print('served')\n"
        "except ValueError as error:\n"
        "    print('refused', error)\n"
    )
    root = Path(__file__).parents[1]
    result = subprocess.run(
        [sys.executable, "-c", probe, str(data_dir)],
        cwd=str(root),
        env={**os.environ, "PYTHONPATH": str(root), "TC_STUDIO_DATABASE_URL": f"sqlite:///{manager.database_path}",
             "TC_STUDIO_DATA_DIR": str(data_dir), "TC_STUDIO_STORAGE_DIR": str(tmp_path / "storage"),
             "TC_STUDIO_EXTENSION_DOCKER_ENABLED": "false", "TC_STUDIO_SKILL_DOCKER_ENABLED": "false"},
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    lines = result.stdout.splitlines()
    assert "data_dir_after_import False" in lines
    assert any(line.startswith("refused") and "新旧事实表并存" in line for line in lines), result.stdout
    assert "bot_skills" in _schema_names(manager.database_path)
