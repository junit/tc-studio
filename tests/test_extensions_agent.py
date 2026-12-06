import io
import time
import zipfile
from types import SimpleNamespace

import anyio
import pytest

from core.extensions.agent_tools import SkillPackageRun, McpConnectionRun, ListSkillPackagesTool, UseSkillPackageTool
from core.extensions.bundles import BundleStore, inspect_zip
from core.extensions.oauth import AuthorizationRequired
from core.extensions.service import ExtensionService
from core.extensions.store import ExtensionConflict, ExtensionPermissionError, ExtensionStore
from core.runtime_context import AuthScope, runtime_auth_scope, runtime_is_operator


@pytest.fixture
def setup(tmp_path, monkeypatch):
    scope = AuthScope("synthetic-issuer", "synthetic-tenant", "alice")
    service = ExtensionService(ExtensionStore(str(tmp_path / "facts.db")), BundleStore(tmp_path / "blobs"), None)
    monkeypatch.setattr(ExtensionService, "for_manager", classmethod(lambda cls, manager: service))
    monkeypatch.setattr("core.agent.capabilities.load_capability_snapshot", lambda _: SimpleNamespace(enabled=lambda *args: True))
    context = SimpleNamespace(manager=object(), bot_id="public-bot", kind="agent", approval_requester=None)
    token = runtime_auth_scope.set(scope)
    operator = runtime_is_operator.set(True)
    try:
        yield scope, service, context
    finally:
        runtime_is_operator.reset(operator)
        runtime_auth_scope.reset(token)


def test_public_template_resumes_only_its_personal_connection_and_revokes(setup):
    scope, service, context = setup
    shared = service.save_mcp(scope, name="shared", visibility="shared", admin=True, config={"url": "https://synthetic.example/mcp"})
    service.store.replace_bot_templates(scope, context.bot_id, [shared["id"]])
    run = McpConnectionRun(context)
    bob = AuthScope(scope.issuer, scope.tenant_id, "bob")
    bob_connection = service.clone_mcp(bob, shared["id"], name="Bob")
    service.store.replace_bindings(bob, context.bot_id, [bob_connection["id"]])
    with pytest.raises(AuthorizationRequired):
        run.personal_mcp(shared["id"])

    def configure(approval):
        assert approval["kind"] == "mcp_oauth"
        personal = service.clone_mcp(scope, shared["id"], name="Alice")
        service.store.replace_bindings(scope, context.bot_id, [personal["id"]])
        return "approve"

    context.approval_requester = configure
    personal_id = run.personal_mcp(shared["id"])
    assert personal_id != bob_connection["id"]
    run.check(personal_id)
    service.store.replace_bot_templates(scope, context.bot_id, [])
    with pytest.raises(ExtensionPermissionError):
        run.check(personal_id)


def test_template_generation_and_definition_are_enforced(setup):
    scope, service, context = setup
    shared = service.save_mcp(scope, name="shared", visibility="shared", admin=True, config={"url": "https://synthetic.example/mcp"})
    personal = service.clone_mcp(scope, shared["id"], name="Alice")
    with pytest.raises(ValueError):
        service.save_mcp(scope, name="Alice", asset_id=personal["id"], expected_version=personal["version"],
                         config={**personal["config"], "url": "https://other.example/mcp"})
    service.save_mcp(scope, name="shared", visibility="shared", admin=True, asset_id=shared["id"], expected_version=shared["version"],
                     enabled=False, config=shared["config"])
    with pytest.raises(ExtensionConflict):
        service.mcp.asset(scope, personal["id"])


def test_agent_sandbox_cannot_inspect_host_extension_clients_or_credentials(setup):
    from smolagents.local_python_executor import LocalPythonExecutor

    run = SkillPackageRun(setup[2])
    tools = {tool.name: tool for tool in (ListSkillPackagesTool(run), UseSkillPackageTool(run))}
    executor = LocalPythonExecutor(additional_authorized_imports=[])
    executor.send_tools(tools)
    for name, tool in tools.items():
        assert not hasattr(tool, "extension_run") and not hasattr(tool, "service")
        with pytest.raises(Exception, match="extension_run"):
            executor(name + ".extension_run.service.vault")


def test_standard_skill_uses_real_spawned_agent_rpc_without_host_objects(setup):
    from core.agent.constants import AUTHORIZED_IMPORTS
    from core.agent.executor_runtime import KillablePythonExecutor

    scope, service, context = setup
    created = service.create_skill_package(scope, "---\nname: synthetic\ndescription: RPC fixture\n---\nSynthetic instructions\n")
    asset_id = created["asset"]["id"]
    service.install(scope, asset_id, created["version"]["id"], expected_generation=0)
    service.store.replace_bindings(scope, context.bot_id, [asset_id])
    run = SkillPackageRun(context)
    tools = {tool.name: tool for tool in (ListSkillPackagesTool(run), UseSkillPackageTool(run))}
    executor = KillablePythonExecutor(AUTHORIZED_IMPORTS, force_spawn=True, timeout_seconds=5)
    try:
        executor.send_tools(tools)
        result = executor("items = list_skill_packages()\nprint(items['skill_packages'][0]['name'])\n"
                          f"result = use_skill_package(action='activate', package_id='{asset_id}', resource=None, arguments=None)\n"
                          "print(result['text'])")
        assert "synthetic" in result.logs and "Synthetic instructions" in result.logs
        with pytest.raises(Exception, match="extension_run|attribute|属性"):
            executor("use_skill_package.extension_run.service.vault")
    finally:
        executor.close()


def test_standard_python_skill_outputs_share_the_agent_file_session(tmp_path):
    from core.agent.bot_manager import BotManager
    from core.agent.capabilities import CapabilityContext, CapabilitySession
    from core.runtime_context import runtime_user_id
    from core.tim_client import TimClient

    scope = AuthScope("synthetic-issuer", "synthetic-tenant", "alice")
    tokens = [(runtime_auth_scope, runtime_auth_scope.set(scope)), (runtime_user_id, runtime_user_id.set(scope.subject)),
              (runtime_is_operator, runtime_is_operator.set(True))]
    try:
        manager = BotManager(data_dir=str(tmp_path / "data"))
        service = ExtensionService.for_manager(manager)
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w") as archive:
            archive.writestr("SKILL.md", "---\nname: synthetic\ndescription: Python output fixture\n---\nRun scripts/report.py\n")
            archive.writestr("scripts/report.py", "def execute(value=3):\n    save_file('synthetic.txt', 'result ' + str(value), publish=True)\n    return {'value': value}\n")
        created = service.import_skill_package(scope, out.getvalue())
        asset_id = created["asset"]["id"]
        service.install(scope, asset_id, created["version"]["id"], expected_generation=0)
        service.store.replace_bindings(scope, "default_assistant", [asset_id])
        context = CapabilityContext("default_assistant", manager, TimClient())
        with CapabilitySession(context):
            run = SkillPackageRun(context)
            run.use("activate", asset_id, None, None)
            result = run.use("run-script", asset_id, "scripts/report.py", {"value": 7})
            assert result["success"], result
            assert result["result"] == {"value": 7}
            assert len(context.files.files) == 1 and context.files.files[0]["filename"] == "synthetic.txt"
    finally:
        for variable, token in reversed(tokens):
            variable.reset(token)


def test_skill_binary_assets_use_current_run_files_and_disabled_install_revokes(setup):
    scope, service, context = setup
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        archive.writestr("SKILL.md", "---\nname: synthetic\ndescription: assets\n---\nUse assets/template.bin\n")
        archive.writestr("assets/template.bin", b"\x00synthetic\xff")
    imported = service.import_skill_package(scope, out.getvalue())
    asset_id = imported["asset"]["id"]
    service.install(scope, asset_id, imported["version"]["id"], expected_generation=0)
    service.store.replace_bindings(scope, context.bot_id, [asset_id])
    written = []
    context.files = SimpleNamespace(save_file=lambda name, content, publish: written.append((name, content, publish)) or {"filename": name})
    run = SkillPackageRun(context)
    run.use("activate", asset_id, None, None)
    assert run.use("copy-asset", asset_id, "assets/template.bin", None) == {"filename": "template.bin"}
    assert written == [("template.bin", b"\x00synthetic\xff", False)]
    service.install(scope, asset_id, imported["version"]["id"], expected_generation=1, enabled=False)
    with pytest.raises(ExtensionPermissionError):
        run.use("copy-asset", asset_id, "assets/template.bin", None)


@pytest.mark.parametrize("decision", ["approve", "reject", "runtime-changed", "binding-revoked", "missing"])
def test_container_script_requires_exact_consent_and_current_binding(setup, monkeypatch, decision):
    import json
    from core.extensions.script_runtime import profile_for
    scope, service, context = setup
    profile = {"id": "bash", "label": "Bash", "image": "sha256:" + "a" * 64,
               "command": ["/bin/bash", "--noprofile", "--norc", "{script}"], "suffixes": [".sh"]}
    monkeypatch.setenv("TC_STUDIO_SKILL_DOCKER_ENABLED", "true")
    monkeypatch.setenv("TC_STUDIO_SKILL_RUNTIME_PROFILES", json.dumps([profile]))
    imported = service.import_files(scope, [("SKILL.md", b"---\nname: synthetic\ndescription: runtime\n---\nRun\n"),
                                           ("scripts/report.sh", b"printf '{}'\\n")])
    asset_id = imported["asset"]["id"]
    service.install(scope, asset_id, imported["version"]["id"], expected_generation=0)
    service.store.replace_bindings(scope, context.bot_id, [asset_id])
    context.snapshot = SimpleNamespace(enabled=lambda *args: True)
    written, approvals, executed = [], [], []
    context.files = SimpleNamespace(save_file=lambda name, data, publish: written.append((name, data, publish)) or {"filename": name})
    arguments = {"value": 7}

    def approve(payload):
        approvals.append(payload)
        assert payload["kind"] == "extension_script" and payload["payload"]["arguments"] == {"value": 7}
        arguments["value"] = 999  # Mutation cannot replace the approved payload.
        if decision == "runtime-changed":
            monkeypatch.setenv("TC_STUDIO_SKILL_RUNTIME_PROFILES", json.dumps([{**profile, "timeout": 1}]))
        if decision == "binding-revoked":
            service.store.replace_bindings(scope, context.bot_id, [])
        return "reject" if decision == "reject" else "approve"

    async def execute(_service, _scope, install, script, kwargs, chosen, *, guard):
        guard()
        if profile_for(script).fingerprint() != chosen.fingerprint():
            raise ExtensionConflict("runtime changed")
        executed.append((install["version_id"], script, kwargs))
        return {"success": True, "result": {"value": kwargs["value"]}, "artifacts": [("report.txt", b"synthetic")]}

    context.approval_requester = None if decision == "missing" else approve
    monkeypatch.setattr("core.extensions.script_runtime.execute_script", execute)
    run = SkillPackageRun(context)
    assert run.directory()["skill_packages"][0]["runtime"]["unsupported_script_types"] == []
    assert run.directory()["skill_packages"][0]["runtime"]["container_profiles"][0]["id"] == "bash"
    run.use("activate", asset_id, None, None)
    if decision == "approve":
        result = run.use("run-script", asset_id, "scripts/report.sh", arguments)
        assert result["result"] == {"value": 7} and result["files"] == [{"filename": "report.txt"}]
        assert executed == [(imported["version"]["id"], "scripts/report.sh", {"value": 7})]
        assert written == [("report.txt", b"synthetic", True)]
    else:
        with pytest.raises((ExtensionPermissionError, ExtensionConflict)):
            run.use("run-script", asset_id, "scripts/report.sh", arguments)
        assert not executed and not written


def test_unauthorized_package_update_cannot_write_blob_storage(setup, monkeypatch):
    scope, service, _context = setup
    created = service.create_skill_package(scope, "---\nname: synthetic\ndescription: owner check\n---\nInstructions\n")
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        archive.writestr("SKILL.md", "---\nname: synthetic\ndescription: unauthorized\n---\nInstructions\n")
    def forbidden_write(*args, **kwargs):
        pytest.fail("unauthorized update reached blob publication")
    monkeypatch.setattr(service.blobs, "publish", forbidden_write)
    with pytest.raises(ValueError):
        service.import_skill_package(AuthScope(scope.issuer, scope.tenant_id, "bob"), out.getvalue(), asset_id=created["asset"]["id"], expected_version=created["asset"]["version"])


@pytest.mark.asyncio
async def test_oauth_error_reaches_resume_handler_without_taskgroup_wrapping(setup):
    scope, service, context = setup
    saved = service.save_mcp(scope, name="personal", config={"url": "https://synthetic.example/mcp"})
    service.store.replace_bindings(scope, context.bot_id, [saved["id"]])
    run = McpConnectionRun(context)

    async def require_auth():
        raise AuthorizationRequired()

    with pytest.raises(AuthorizationRequired):
        await run._cancelable_call(require_auth, saved["id"])


def test_resource_authorization_pause_resumes_only_after_explicit_confirmation(setup, monkeypatch):
    scope, service, context = setup
    saved = service.save_mcp(scope, name="personal", config={"url": "https://synthetic.example/mcp"})
    service.store.replace_bindings(scope, context.bot_id, [saved["id"]])
    attempts, approvals = [], []

    async def read(*args, **kwargs):
        attempts.append(True)
        if not approvals:
            raise AuthorizationRequired()
        return {"contents": [{"text": "synthetic resource"}]}

    def approve(payload):
        approvals.append(payload)
        return "approve"

    monkeypatch.setattr(service.mcp, "read", read)
    context.approval_requester = approve
    run = McpConnectionRun(context)
    assert run.use("read-resource", saved["id"], "synthetic://resource", None)["contents"][0]["text"] == "synthetic resource"
    assert len(attempts) == 2 and len(approvals) == 1 and approvals[0]["kind"] == "mcp_oauth"


@pytest.mark.asyncio
async def test_inflight_call_cancelled_when_bot_binding_removed_from_other_store(setup):
    scope, service, context = setup
    saved = service.save_mcp(scope, name="personal", config={"url": "https://synthetic.example/mcp"})
    service.store.replace_bindings(scope, context.bot_id, [saved["id"]])
    run = McpConnectionRun(context)
    started, cancelled = anyio.Event(), anyio.Event()

    async def operation():
        started.set()
        try:
            await anyio.sleep_forever()
        finally:
            cancelled.set()

    async def revoke():
        await started.wait()
        ExtensionStore(service.store.path).replace_bindings(scope, context.bot_id, [])

    with anyio.fail_after(3):
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(revoke)
            with pytest.raises(ExtensionPermissionError):
                await run._cancelable_call(operation, saved["id"])
    assert cancelled.is_set()


def test_import_recovery_after_publication_and_cancel_fences_stale_worker(setup):
    scope, service, _context = setup
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as output:
        output.writestr("SKILL.md", "---\nname: synthetic\ndescription: recovery\n---\nInstructions\n")
    manifest, files = inspect_zip(archive.getvalue())
    digest = service.blobs.publish(files)
    asset = service.store.save_asset(scope, kind="skill_package", name="synthetic", config={})
    payload = {"digest": digest, "manifest": manifest, "expected_version": asset["version"]}
    job = service.store.create_job(scope, "import", payload, asset_id=asset["id"])
    lease = service.store.claim_job(scope, job["id"])
    version = service.store.publish_version(scope, asset["id"], digest=digest, manifest=manifest, blob_uri="sha256:" + digest,
                                             expected_version=asset["version"], job=(job["id"], lease))
    # Model a process crash between metadata commit and completion commit.
    with service.store.connection(write=True) as db:
        db.execute("UPDATE extension_jobs SET lease_until=? WHERE id=?", (time.time() - 10, job["id"]))
    recovered = service.recover_import(scope, job["id"])
    assert recovered["state"] == "succeeded" and recovered["result"]["version_id"] == version["id"]
    assert len(service.store.list_versions(scope, asset["id"])) == 1
    cancelled = service.store.create_job(scope, "import", payload, asset_id=asset["id"])
    stale = service.store.claim_job(scope, cancelled["id"])
    service.store.cancel_job(scope, cancelled["id"])
    with pytest.raises(ExtensionConflict):
        service.store.publish_version(scope, asset["id"], digest=digest, manifest=manifest, blob_uri="sha256:" + digest,
                                      expected_version=2, job=(cancelled["id"], stale))
    assert service.recover_import(scope, cancelled["id"])["state"] == "cancelled"
