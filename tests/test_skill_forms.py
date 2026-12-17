"""ADR-0004 invariants: domain separation and immutable versions."""

import multiprocessing

import pytest

from core.extensions.bundles import BundleStore
from core.extensions.package_pins import PackageRunPin
from core.extensions.service import ExtensionService
from core.extensions.store import ExtensionConflict, ExtensionPermissionError, ExtensionStore
from core.runtime_context import AuthScope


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
    def route_paths(router):
        for route in router.routes:
            if hasattr(route, "path"):
                yield route.path
            elif hasattr(route, "routes"):
                yield from route_paths(route)

    paths = {
        path
        for router in (agent_router, extensions_router)
        for path in route_paths(router)
    }
    assert not any("/skills" in path or "/legacy/bots/" in path for path in paths)
    assert not any(path.endswith("/market/skill-packages/install") for path in paths)
    with pytest.raises(ValueError): parse_capability_policy({"schema_version": 1, "disabled_ids": []})
    with pytest.raises(ValueError): validate_schema({}, "legacy-description")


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


def test_skill_safe_type_allows_typename_and_blocks_dynamic_class_creation(tmp_path):
    from core.agent.bot_manager import BotManager
    from core.agent.tools import RunScriptSkillTool
    from core.tim_client import TimClient

    mgr = BotManager(data_dir=str(tmp_path / "data"))
    bot = mgr.create_bot("safe_type_bot", "Safe type test bot")
    runner = RunScriptSkillTool(bot.id, mgr, TimClient())

    mgr.save_script_skill(
        bot.id,
        "type_name_only",
        "Check type(tim_client).__name__",
        "def execute(tim_client):\n    return type(tim_client).__name__",
    )
    ok = runner.forward("type_name_only")
    assert ok["success"] is True
    assert ok["result"] == "TimClient"

    mgr.save_script_skill(
        bot.id,
        "type_dynamic_cls",
        "Reject 3-arg type()",
        "def execute():\n    return type('Evil', (), {})",
    )
    blocked = runner.forward("type_dynamic_cls")
    assert blocked["success"] is False
    assert "多参数 type()" in blocked["error"]

    mgr.save_script_skill(
        bot.id,
        "type_no_mro",
        "Ensure type(1) does not expose mro()",
        "def execute():\n    return type(1).mro()",
    )
    no_mro = runner.forward("type_no_mro")
    assert no_mro["success"] is False
