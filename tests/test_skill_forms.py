"""ADR-0004 invariants: migration, domain separation and immutable versions."""

import multiprocessing
import json
from pathlib import Path
import sqlite3

import pytest

from core.extensions.bundles import BundleStore
from core.extensions.package_pins import PackageRunPin
from core.extensions.service import ExtensionService
from core.extensions.store import ExtensionConflict, ExtensionPermissionError, ExtensionStore
from core.runtime_context import AuthScope
from core.skill_migrations import migrate_policy


@pytest.mark.parametrize("disabled", [[], ["skills"], ["extensions"], ["skills", "extensions"]])
def test_policy_migration_preserves_every_previous_denial(disabled):
    from core.agent.capabilities import parse_capability_policy, CAPABILITY_CATALOG
    source = {"schema_version": 1, "disabled_ids": disabled}
    result = migrate_policy(source)
    parse_capability_policy(result, CAPABILITY_CATALOG)
    assert source["schema_version"] == 1
    assert set(result["disabled_ids"]) == ({"script_skills"} if "skills" in disabled else set()) | (
        {"skill_packages", "mcp"} if "extensions" in disabled else set()) | (
        {"skill_package_scripts"} if disabled else set())
    assert migrate_policy(result) == result


@pytest.mark.parametrize("value", [
    {"schema_version": 1, "disabled_ids": ["unknown"]},
    {"schema_version": 1, "disabled_ids": ["skills", "skills"]},
    {"schema_version": 3, "disabled_ids": ["skills"], "enabled_ids": ["skills"], "web_read": {}, "extension_network": {"mode": "all_public"}},
])
def test_migration_rejects_uninterpretable_policies(value):
    with pytest.raises(ValueError):
        migrate_policy(value)


def test_cutover_exposes_only_current_tools_capabilities_and_routes():
    from apis.agent import router as agent_router
    from apis.extensions import router as extensions_router
    from core.agent.capabilities import CAPABILITY_CATALOG, parse_capability_policy
    from core.extensions.contracts import validate_schema
    definitions = CAPABILITY_CATALOG.definitions()
    tools = {name for item in definitions for name in item.tool_names}
    assert {"save_script_skill", "list_script_skills", "run_script_skill", "list_skill_packages", "use_skill_package", "list_mcp_connections", "use_mcp_connection"} <= tools
    assert not tools & {"save_skill", "list_skills", "run_skill", "list_extensions", "use_extension"}
    assert not {item.id for item in definitions} & {"skills", "extensions"}
    paths = {route.path for router in (agent_router, extensions_router) for route in router.routes}
    assert not any("/skills" in path or "/legacy/bots/" in path for path in paths)
    assert not any(path.endswith("/market/skill-packages/install") for path in paths)
    with pytest.raises(ValueError): parse_capability_policy({"schema_version": 1, "disabled_ids": []})
    with pytest.raises(ValueError): validate_schema({}, "legacy-description")


def _read_upgraded_script_storage(directory, scopes, channel):
    from core.agent.bot_manager import BotManager
    from core.agent.capabilities import load_capability_snapshot
    from core.runtime_context import runtime_auth_scope, runtime_user_id, runtime_is_operator
    result = []
    for scope in scopes:
        tokens = [(var, var.set(value)) for var, value in (
            (runtime_auth_scope, scope), (runtime_user_id, scope.subject), (runtime_is_operator, True))]
        try:
            manager = BotManager(data_dir=directory)
            current = manager.get_script_skill("default_assistant", "same_name")
            versions = manager.list_script_skill_versions("default_assistant", "same_name")
            restored = manager.rollback_script_skill("default_assistant", "same_name", 1, expected_revision=2)
            snapshot = load_capability_snapshot(manager)
            result.append({"code": current.code, "revision": current.revision, "format": current.schema_format,
                           "versions": [item["revision"] for item in versions], "restored": restored.code,
                           "disabled": sorted(snapshot.disabled_ids)})
        finally:
            for var, token in reversed(tokens): var.reset(token)
    channel.send(result)
    channel.close()


def test_persisted_script_upgrade_preserves_scoped_sources_histories_and_denials(tmp_path):
    from core.agent.bot_manager import BotManager
    from core.network_rules import CAPABILITY_POLICY_KEY
    from core.runtime_context import runtime_auth_scope, runtime_user_id, runtime_is_operator
    scopes = [AuthScope("issuer-a", "tenant-a", "same-owner"), AuthScope("issuer-b", "tenant-b", "same-owner")]
    directory = str(tmp_path / "data")
    BotManager(data_dir=directory)
    for scope in scopes:
        tokens = [(var, var.set(value)) for var, value in (
            (runtime_auth_scope, scope), (runtime_user_id, scope.subject), (runtime_is_operator, True))]
        try:
            manager = BotManager(data_dir=directory)
            for revision in (1, 2):
                manager.save_script_skill("default_assistant", "same_name", "scoped", f"def execute():\n    return '{scope.tenant_id}-{revision}'\n", expected_revision=revision - 1)
            source = Path(manager._script_skills_dir("default_assistant"))
            source.rename(source.with_name("skills"))
        finally:
            for var, token in reversed(tokens): var.reset(token)
    # Reconstruct the pre-cutover facts without using a compatibility API.
    with sqlite3.connect(manager.database_path) as connection:
        connection.execute("DELETE FROM skill_form_migrations")
        for new, old in (("bot_script_skills", "bot_skills"), ("bot_script_skill_versions", "bot_skill_versions")):
            connection.execute(f"UPDATE {new} SET definition_json=json_set(definition_json,'$.schema_format','legacy-description')")
            connection.execute(f"ALTER TABLE {new} RENAME TO {old}")
        for scope in scopes:
            connection.execute("INSERT INTO app_settings(issuer,tenant_id,setting_key,value_json,version,updated_at) VALUES(?,?,?,?,1,1)",
                               (scope.issuer, scope.tenant_id, CAPABILITY_POLICY_KEY, json.dumps({"schema_version": 1, "disabled_ids": ["skills"]})))
    context = multiprocessing.get_context("spawn")
    parent, child = context.Pipe()
    process = context.Process(target=_read_upgraded_script_storage, args=(directory, scopes, child))
    try:
        process.start(); child.close()
        assert parent.poll(30), "upgrade process did not return"
        result = parent.recv()
        process.join(5)
        assert process.exitcode == 0
        for scope, item in zip(scopes, result):
            assert item["revision"] == 2 and item["versions"] == [2, 1]
            assert item["format"] == "description-map"
            assert scope.tenant_id + "-2" in item["code"] and scope.tenant_id + "-1" in item["restored"]
            assert item["disabled"] == ["script_skills", "skill_package_scripts"]
        with sqlite3.connect(manager.database_path) as connection:
            tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            assert not tables & {"bot_skills", "bot_skill_versions"}
            assert connection.execute("SELECT count(*) FROM skill_form_migrations WHERE name='script-contracts-v4'").fetchone()[0] == 1
            assert not connection.execute("PRAGMA foreign_key_check").fetchall()
    finally:
        if process.is_alive(): process.terminate()
        process.join(5); parent.close()


def test_validation_upgrade_preserves_evidence_but_invalidates_old_execution(tmp_path):
    from core.extensions.validations import SkillValidations
    from core.skill_migrations import migrate_validation_targets
    scope = AuthScope("issuer", "tenant", "owner")
    store = ExtensionStore(str(tmp_path / "facts.db"))
    target = {"kind": "script_skill", "bot_id": "agent", "name": "script", "revision": 2, "code_digest": "a" * 64}
    job = SkillValidations(store).begin(scope, target, [{"name": "one", "arguments": {}, "expected": 1}])
    with store.connection(write=True) as connection:
        connection.execute("DELETE FROM extension_storage_meta WHERE key='skill-form-validation-v4'")
        payload = json.loads(connection.execute("SELECT payload_json FROM extension_jobs WHERE id=?", (job["id"],)).fetchone()[0])
        payload["target"]["kind"] = "legacy"
        connection.execute("UPDATE extension_jobs SET payload_json=? WHERE id=?", (json.dumps(payload), job["id"]))
    with store.connection() as connection:
        migrate_validation_targets(connection)
        migrate_validation_targets(connection)
    record = store.get_job(scope, job["id"])
    assert record["state"] == "failed" and record["error_code"] == "contract_migrated"
    assert record["payload"]["prior_target"]["kind"] == "legacy"
    assert record["payload"]["target"] == target
    history = SkillValidations(store).history(scope, target)["records"]
    assert len(history) == 1 and not history[0]["matches_target"]
    assert SkillValidations(store).history(AuthScope("issuer", "other", "owner"), target)["records"] == []


def test_empty_old_package_table_and_children_migrate_without_changing_ids(tmp_path):
    from core.extensions.store import SCHEMA
    path = str(tmp_path / "facts.db")
    service = ExtensionService(ExtensionStore(path), BundleStore(tmp_path / "blobs"), None)
    with service.store.connection() as connection:
        connection.execute("PRAGMA foreign_keys=OFF")
        connection.execute("DROP TABLE extension_assets")
        connection.execute(SCHEMA.split(";")[0].replace("'skill_package'", "'skill'"))
    updated = ExtensionStore(path)
    scope = AuthScope("issuer", "tenant", "owner")
    result = updated.save_asset(scope, kind="skill_package", name="empty-upgrade", config={})
    with updated.connection() as connection:
        assert not connection.execute("PRAGMA foreign_key_check").fetchall()
        assert connection.execute("SELECT id FROM extension_assets").fetchone()[0] == result["id"]


@pytest.fixture
def package(tmp_path):
    scope = AuthScope("issuer", "tenant", "owner")
    service = ExtensionService(ExtensionStore(str(tmp_path / "facts.db")), BundleStore(tmp_path / "blobs"), None)
    markdown = "---\nname: reports\ndescription: Reports\nallowed-tools: cloud_call\n---\nUse references/data.txt.\n"
    result = service.import_files(scope, [("SKILL.md", markdown.encode()), ("references/data.txt", b"fixed data"),
                                          ("scripts/read.py", b"def execute():\n    return read_package_file('references/data.txt')\n")])
    return scope, service, result, markdown


def test_markdown_edit_preserves_files_and_rejects_stale_revision(package):
    scope, service, original, markdown = package
    changed = service.edit_skill_package(scope, original["asset"]["id"], markdown + "\nSecond revision.\n", expected_version=original["asset"]["version"])
    first, second = original["version"], changed["version"]
    assert first["id"] != second["id"] and first["digest"] != second["digest"]
    assert second["manifest"]["files"]["scripts/read.py"] == first["manifest"]["files"]["scripts/read.py"]
    assert second["manifest"]["files"]["references/data.txt"] == first["manifest"]["files"]["references/data.txt"]
    with pytest.raises(ExtensionConflict):
        service.edit_skill_package(scope, original["asset"]["id"], markdown, expected_version=original["asset"]["version"])


def test_old_package_kind_upgrade_preserves_versions_installs_bindings_and_accounting(package):
    scope, service, original, markdown = package
    asset_id, installed_id = original["asset"]["id"], original["version"]["id"]
    service.install(scope, asset_id, installed_id, expected_generation=0)
    service.store.replace_bindings(scope, "agent", [asset_id])
    newer = service.edit_skill_package(scope, asset_id, markdown + "\nnew\n", expected_version=original["asset"]["version"])
    before = service.store.storage_usage(scope)["personal"]
    with sqlite3.connect(service.store.path) as connection:
        connection.execute("PRAGMA foreign_keys=OFF")
        schema = connection.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='extension_assets'").fetchone()[0]
        dependents = connection.execute("SELECT sql FROM sqlite_master WHERE tbl_name='extension_assets' AND type IN ('index','trigger') AND sql IS NOT NULL").fetchall()
        connection.execute(schema.replace("CREATE TABLE extension_assets", "CREATE TABLE extension_assets_old").replace("'skill_package'", "'skill'"))
        columns = [row[1] for row in connection.execute("PRAGMA table_info(extension_assets)")]
        selection = ",".join("CASE WHEN kind='skill_package' THEN 'skill' ELSE kind END" if name == "kind" else name for name in columns)
        connection.execute("INSERT INTO extension_assets_old SELECT " + selection + " FROM extension_assets")
        connection.execute("DROP TABLE extension_assets")
        connection.execute("ALTER TABLE extension_assets_old RENAME TO extension_assets")
        for (definition,) in dependents: connection.execute(definition)
    upgraded = ExtensionStore(service.store.path)
    assert upgraded.get_asset(scope, asset_id)["kind"] == "skill_package"
    assert [v["id"] for v in upgraded.list_versions(scope, asset_id)] == [newer["version"]["id"], installed_id]
    assert upgraded.get_install(scope, asset_id)["version_id"] == installed_id
    assert upgraded.list_bindings(scope, "agent") == service.store.list_bindings(scope, "agent")
    assert upgraded.storage_usage(scope)["personal"] == before
    with upgraded.connection() as connection:
        assert not connection.execute("PRAGMA foreign_key_check").fetchall()
        assert "'skill'" not in connection.execute("SELECT sql FROM sqlite_master WHERE name='extension_assets'").fetchone()[0]


def test_shared_copy_requires_admin_and_preserves_personal_asset(package):
    scope, service, original, _ = package
    asset = original["asset"]
    with pytest.raises(ExtensionPermissionError):
        service.share_skill_package(scope, asset["id"], name="reports-shared", expected_version=asset["version"])
    shared = service.share_skill_package(scope, asset["id"], name="reports-shared", expected_version=asset["version"], admin=True)
    assert shared["asset"]["visibility"] == "shared" and shared["asset"]["id"] != asset["id"]
    assert service.store.get_asset(scope, asset["id"])["visibility"] == "personal"
    assert shared["version"]["manifest"]["files"]["scripts/read.py"] == original["version"]["manifest"]["files"]["scripts/read.py"]


def _hold_package_version(path, scope, install, channel):
    pin = PackageRunPin(ExtensionStore(path), scope, {"asset": install})
    try:
        channel.send("pinned")
        channel.recv()
    finally:
        pin.close()
        channel.send("released")
        channel.close()


def test_archive_uses_exact_cross_process_run_pin_instead_of_binding_lock(package):
    scope, service, original, markdown = package
    asset_id, version = original["asset"]["id"], original["version"]
    service.install(scope, asset_id, version["id"], expected_generation=0)
    service.store.replace_bindings(scope, "agent", [asset_id])
    ctx = multiprocessing.get_context("spawn")
    parent, child = ctx.Pipe()
    process = ctx.Process(target=_hold_package_version, args=(service.store.path, scope, {"version_id": version["id"]}, child))
    process.start(); child.close()
    try:
        assert parent.poll(15) and parent.recv() == "pinned"
        newer = service.edit_skill_package(scope, asset_id, markdown + "\nNewer.\n", expected_version=original["asset"]["version"])
        service.install(scope, asset_id, newer["version"]["id"], expected_generation=1)
        with pytest.raises(ExtensionConflict, match="在途任务"):
            service.store.archive_version(scope, asset_id, version["id"])
        parent.send("release")
        assert parent.poll(15) and parent.recv() == "released"
        service.store.archive_version(scope, asset_id, version["id"])
        assert len(service.store.list_bindings(scope, "agent")) == 1
        assert service.store.list_versions(scope, asset_id)[0]["id"] == newer["version"]["id"]
    finally:
        if process.is_alive(): process.terminate()
        process.join(5); parent.close()


def test_expired_version_pin_cannot_resume_or_block_cleanup(package):
    scope, service, original, markdown = package
    pin = PackageRunPin(service.store, scope, {"asset": {"version_id": original["version"]["id"]}})
    try:
        with service.store.connection(write=True) as connection:
            connection.execute("UPDATE extension_package_run_pins SET expires_at=0 WHERE run_id=?", (pin.run_id,))
        with pytest.raises(ExtensionConflict): pin.check()
        service.edit_skill_package(scope, original["asset"]["id"], markdown + "\nnew\n", expected_version=original["asset"]["version"])
        service.store.archive_version(scope, original["asset"]["id"], original["version"]["id"])
        with pytest.raises(ExtensionConflict): pin.check()
    finally: pin.close()


def test_package_python_is_independent_reads_only_pinned_files_and_observes_revocation(tmp_path):
    from core.agent.bot_manager import BotManager
    from core.agent.capabilities import CapabilityContext, CapabilitySession, load_capability_snapshot, update_capability_policy
    from core.runtime_context import runtime_auth_scope, runtime_is_operator, runtime_user_id
    from core.tim_client import TimClient
    scope = AuthScope("issuer", "tenant", "owner")
    tokens = [(var, var.set(value)) for var, value in (
        (runtime_auth_scope, scope), (runtime_user_id, scope.subject), (runtime_is_operator, True))]
    try:
        manager = BotManager(data_dir=str(tmp_path / "data"))
        snapshot = load_capability_snapshot(manager)
        update_capability_policy(manager, ["script_skills"], expected_version=snapshot.version, catalog_version=snapshot.catalog_version)
        service = ExtensionService.for_manager(manager)
        created = service.import_files(scope, [("SKILL.md", b"---\nname: fixed-files\ndescription: read package\n---\nRead\n"),
                                               ("references/value.txt", b"version one"),
                                               ("scripts/read.py", b"def execute(path='references/value.txt'):\n    return read_package_file(path)\n")])
        asset_id = created["asset"]["id"]
        service.install(scope, asset_id, created["version"]["id"], expected_generation=0)
        mcp = service.save_mcp(scope, name="connection", config={"url": "https://example.org/mcp"})
        service.store.replace_bindings(scope, "default_assistant", [asset_id, mcp["id"]])
        with CapabilitySession(CapabilityContext("default_assistant", manager, TimClient())) as session:
            tools = {tool.name: tool for tool in session.tools}
            assert "run_script_skill" not in tools and "use_skill_package" in tools
            files = tools["list_skill_packages"].forward()["skill_packages"][0]["files"]
            assert files == ["SKILL.md", "references/value.txt", "scripts/read.py"]
            assert not tools["use_skill_package"].forward("list-tools", mcp["id"])["success"]
            assert not tools["use_mcp_connection"].forward("activate", asset_id)["success"]
            activate = tools["use_skill_package"].forward("activate", asset_id)
            assert activate["files"] == files
            result = tools["use_skill_package"].forward("run-script", asset_id, "scripts/read.py", {})
            assert result["success"] and result["result"] == "version one", result
            escaped = tools["use_skill_package"].forward("run-script", asset_id, "scripts/read.py", {"path": "../outside.txt"})
            assert not escaped["success"]
            current = load_capability_snapshot(manager)
            update_capability_policy(manager, ["script_skills", "skill_package_scripts"], expected_version=current.version, catalog_version=current.catalog_version)
            assert not tools["use_skill_package"].forward("run-script", asset_id, "scripts/read.py", {})["success"]
        with service.store.connection() as connection:
            assert connection.execute("SELECT count(*) FROM extension_package_run_pins").fetchone()[0] == 0
    finally:
        for var, token in reversed(tokens): var.reset(token)
