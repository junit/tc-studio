"""C11: saving personal configuration does not grant extension execution."""

from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
import hashlib
import io
from pathlib import Path
import threading
from types import SimpleNamespace
import zipfile

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from apis import extensions as api
from core.agent.bot_manager import BotManager
from core.agent.capabilities import CapabilityContext, load_capability_snapshot, update_capability_policy
from core.auth import AuthenticationMiddleware, CurrentUser
from core.extensions.agent_tools import SkillPackageRun, McpConnectionRun
from core.extensions.bundles import BundleStore
from core.extensions.mcp_runtime import definition_digest
from core.extensions.oauth import AuthorizationRequired
from core.extensions.service import ExtensionService
from core.extensions.store import ExtensionConflict, ExtensionPermissionError, ExtensionStore
from core.extensions.validations import SkillValidations
from core.runtime_context import runtime_auth_scope, runtime_is_operator, runtime_user_id


@pytest.fixture
def permissions_case(tmp_path, monkeypatch):
    manager = BotManager(data_dir=str(tmp_path / "data"))
    service = ExtensionService(ExtensionStore(manager.metadata_store.path), BundleStore(tmp_path / "blobs"))
    actor = [CurrentUser("alice", frozenset({"operator"}), {"iss": "https://issuer.test", "tenant_id": "a"})]
    monkeypatch.setattr(api, "bot_manager", manager)
    monkeypatch.setattr(ExtensionService, "for_manager", classmethod(lambda cls, _manager: service))
    # Keep current_user, require_operator and middleware context propagation real.
    # Only the external identity verifier is replaced with a synthetic identity.
    monkeypatch.setattr("core.auth.authenticate_request", lambda _request: actor[0])
    app = FastAPI()
    app.include_router(api.router)
    app.add_middleware(AuthenticationMiddleware)

    def forbid_connect(*_args, **_kwargs):
        pytest.fail("permission rejection must happen before any MCP connection")

    monkeypatch.setattr(service.mcp, "connect", forbid_connect)
    with TestClient(app) as http:
        yield SimpleNamespace(http=http, actor=actor, manager=manager, service=service)


@contextmanager
def invocation(case):
    user = case.actor[0]
    tokens = [(runtime_auth_scope, runtime_auth_scope.set(user.auth_scope)),
              (runtime_is_operator, runtime_is_operator.set(user.is_operator)),
              (runtime_user_id, runtime_user_id.set(user.subject))]
    try:
        yield CapabilityContext(bot_id="default_assistant", manager=case.manager, tim_client=None,
                                snapshot=load_capability_snapshot(case.manager))
    finally:
        for variable, token in reversed(tokens):
            variable.reset(token)


def mcp_case(case, *, shared=False):
    scope = case.actor[0].auth_scope
    asset = case.service.save_mcp(scope, name="Permission review", config={"url": "https://example.org/mcp"},
                                  visibility="shared" if shared else "personal", admin=shared)
    tool = {"name": "lookup", "description": "Synthetic tool", "inputSchema": {"type": "object"}}
    case.service.store.save_catalog(scope, asset["id"], {"tools": [tool], "resources": [], "prompts": []},
                                     version=asset["version"], credential_version=0)
    payload = {"expected_version": asset["version"], "bot_id": "default_assistant", "tools": {
        "lookup": {"schema_digest": definition_digest(tool), "enabled": True,
                   "risk": "read", "require_approval": False},
    }}
    return asset, tool, payload


def bind(case, asset_id):
    return case.http.put("/api/extensions/bots/default_assistant/bindings", json={"asset_ids": [asset_id]})


@pytest.mark.parametrize("roles", [frozenset(), frozenset({"viewer"})])
def test_non_operator_can_save_own_binding_but_cannot_grant_or_execute(permissions_case, roles):
    case = permissions_case
    asset, tool, payload = mcp_case(case)
    original = case.actor[0]
    case.actor[0] = CurrentUser(original.subject, roles, original.claims)
    assert bind(case, asset["id"]).status_code == 200
    assert case.http.put(f"/api/extensions/mcp/{asset['id']}/setup", json=payload).status_code == 403
    assert case.http.put("/api/extensions/bots/default_assistant/templates", json={"asset_ids": []}).status_code == 403
    response = case.http.post(f"/api/extensions/mcp/{asset['id']}/tools/lookup/call",
                              json={"schema_digest": definition_digest(tool), "arguments": {}})
    assert response.status_code == 403
    assert case.service.store.tool_policy(original.auth_scope, asset["id"], "lookup") is None
    with invocation(case) as context:
        with pytest.raises(ExtensionPermissionError, match="operator"):
            McpConnectionRun(context).use("call-tool", asset["id"], "lookup", {})


@pytest.mark.parametrize("existing_run", [False, True])
def test_disabled_extensions_preserve_configuration_but_reject_new_and_existing_runs(permissions_case, existing_run):
    case = permissions_case
    asset, _tool, payload = mcp_case(case)
    assert bind(case, asset["id"]).status_code == 200
    with invocation(case) as context:
        run = McpConnectionRun(context) if existing_run else None
        snapshot = load_capability_snapshot(case.manager)
        update_capability_policy(case.manager, ["mcp"], expected_version=snapshot.version,
                                 catalog_version=snapshot.catalog_version)
        assert bind(case, asset["id"]).status_code == 200
        assert case.http.put(f"/api/extensions/mcp/{asset['id']}/setup", json=payload).status_code == 403
        # Setup without a bot_id edits personal policies rather than enabling a run.
        policy_only = {**payload, "bot_id": None}
        response = case.http.put(f"/api/extensions/mcp/{asset['id']}/setup", json=policy_only)
        assert response.status_code == 200, response.text
        run = run or McpConnectionRun(context)
        with pytest.raises(ExtensionPermissionError, match="mcp 能力已停用"):
            run.use("call-tool", asset["id"], "lookup", {})


def test_shared_template_saved_as_personal_binding_still_requires_own_clone(permissions_case):
    case = permissions_case
    asset, _tool, payload = mcp_case(case, shared=True)
    assert bind(case, asset["id"]).status_code == 200
    response = case.http.put(f"/api/extensions/mcp/{asset['id']}/setup", json=payload)
    assert response.status_code == 403 and "个人连接" in response.text
    assert case.service.store.tool_policy(case.actor[0].auth_scope, asset["id"], "lookup") is None
    user = case.actor[0]
    other = CurrentUser("bob", user.roles, user.claims)
    clone = case.service.clone_mcp(other.auth_scope, asset["id"], name="Bob's connection")
    case.service.store.replace_bindings(other.auth_scope, "default_assistant", [clone["id"]])
    with invocation(case) as context:
        with pytest.raises(AuthorizationRequired, match="个人连接"):
            McpConnectionRun(context).use("call-tool", asset["id"], "lookup", {})


@pytest.mark.parametrize("policy_state", ["missing", "disabled", "changed-definition"])
def test_binding_alone_cannot_authorize_tools_through_http_or_agent(permissions_case, policy_state):
    case = permissions_case
    asset, tool, payload = mcp_case(case)
    if policy_state != "missing":
        response = case.http.put(f"/api/extensions/mcp/{asset['id']}/setup", json=payload)
        assert response.status_code == 200, response.text
        if policy_state == "disabled":
            policy = {**payload["tools"]["lookup"], "enabled": False}
            case.service.store.set_tool_policy(case.actor[0].auth_scope, asset["id"], "lookup", **policy)
        else:
            changed = {**tool, "description": "A changed upstream definition"}
            case.service.store.save_catalog(case.actor[0].auth_scope, asset["id"],
                                              {"tools": [changed], "resources": [], "prompts": []},
                                              version=asset["version"], credential_version=0)
    assert bind(case, asset["id"]).status_code == 200
    response = case.http.post(f"/api/extensions/mcp/{asset['id']}/tools/lookup/call",
                              json={"schema_digest": definition_digest(tool), "arguments": {}})
    assert response.status_code == 403 and "未获授权" in response.text
    with invocation(case) as context:
        with pytest.raises(ExtensionPermissionError, match="未获授权"):
            McpConnectionRun(context).use("call-tool", asset["id"], "lookup", {})


@pytest.mark.parametrize("disabled", ["install", "asset"])
def test_disabled_skill_download_is_scope_bound_and_does_not_allow_activation(permissions_case, disabled):
    case = permissions_case
    scope = case.actor[0].auth_scope
    imported = case.service.create_skill_package(scope, "---\nname: review-skill\ndescription: Permission review\n---\nRead only.\n")
    asset, version = imported["asset"], imported["version"]
    install = case.service.install(scope, asset["id"], version["id"], expected_generation=0)
    assert bind(case, asset["id"]).status_code == 200
    with invocation(case) as context:
        run = SkillPackageRun(context)
        if disabled == "install":
            case.service.install(scope, asset["id"], version["id"], expected_generation=install["generation"], enabled=False)
        else:
            case.service.store.save_asset(scope, kind="skill_package", name=asset["name"], config=asset["config"],
                                            asset_id=asset["id"], expected_version=asset["version"], enabled=False)
        assert case.http.get(f"/api/extensions/skill-packages/{asset['id']}/resources").status_code == 403
        download = case.http.get(f"/api/extensions/skill-packages/{asset['id']}/download", params={"path": "SKILL.md"})
        assert download.status_code == 200 and b"Read only." in download.content
        exported = case.http.get(f"/api/extensions/skill-packages/{asset['id']}/export")
        assert exported.status_code == 200
        with zipfile.ZipFile(io.BytesIO(exported.content)) as archive:
            assert b"Read only." in archive.read("SKILL.md")
        with pytest.raises(ExtensionPermissionError, match="停用"):
            run.use("activate", asset["id"], None, None)
    original = case.actor[0]
    for changed in [CurrentUser("bob", original.roles, original.claims),
                    CurrentUser(original.subject, original.roles, {**original.claims, "tenant_id": "other"}),
                    CurrentUser(original.subject, original.roles, {**original.claims, "iss": "https://other.test"})]:
        case.actor[0] = changed
        for suffix in ("export", "download?path=SKILL.md"):
            assert case.http.get(f"/api/extensions/skill-packages/{asset['id']}/{suffix}").status_code == 404


def test_same_queued_validation_has_only_one_executor_after_concurrent_preflight(permissions_case, monkeypatch):
    case = permissions_case
    scope = case.actor[0].auth_scope
    asset = case.service.store.save_asset(scope, kind="skill_package", name="Validation claim", config={})
    target = {"kind": "skill_package", "asset_id": asset["id"], "version_id": "review-version", "digest": "a" * 64,
              "script": "scripts/run.py", "code_digest": "b" * 64}
    cases = [{"name": "one", "arguments": {}, "expected": 1}]
    validations = SkillValidations(case.service.store)
    job = validations.begin(scope, target, cases)
    rendezvous = threading.Barrier(2)
    local = threading.local()
    executions = []

    def resolve(_target):
        # Both callers have already observed queued before either may claim.
        # Later revocation checks must not re-enter this rendezvous.
        if not getattr(local, "resolved", False):
            local.resolved = True
            rendezvous.wait(timeout=10)
        return "def execute():\n    return 1\n", {}, "description-map"

    def observe_execution(*_args, **_kwargs):
        executions.append(threading.get_ident())
        return {"status": "passed", "cases": []}

    monkeypatch.setattr("core.extensions.validation_runner.run_validation", observe_execution)

    def attempt():
        independent = SkillValidations(ExtensionStore(case.service.store.path))
        try:
            return independent.execute(scope, job["id"], cases, resolve=resolve, check=lambda: None)["state"]
        except ExtensionConflict:
            return "conflict"

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(attempt) for _ in range(2)]
        assert sorted(future.result(timeout=15) for future in futures) == ["conflict", "succeeded"]
    assert len(executions) == 1
    assert validations.job(scope, job["id"])["state"] == "succeeded"


@pytest.mark.parametrize("reference", ["current", "history-only"])
def test_stale_skill_save_preserves_an_already_referenced_source_digest(permissions_case, reference):
    case = permissions_case
    manager = case.manager
    first_code = "def execute():\n    return 7\n"
    second_code = first_code if reference == "current" else "def execute():\n    return 8\n"
    with invocation(case):
        first = manager.save_script_skill("default_assistant", "digest_review", "First", first_code)
        second = manager.save_script_skill("default_assistant", "digest_review", "Second", second_code,
                                    expected_revision=first.revision)
        digest = hashlib.sha256(first_code.encode()).hexdigest()
        source = Path(manager._script_skills_dir("default_assistant")) / f"s_{digest}.py"
        previous_source = source.read_bytes()
        previous_skill = manager.get_script_skill("default_assistant", "digest_review").model_dump()
        previous_versions = manager.list_script_skill_versions("default_assistant", "digest_review")
        with pytest.raises(ExtensionConflict):
            manager.save_script_skill("default_assistant", "digest_review", "Stale", first_code,
                               expected_revision=first.revision)
        assert source.read_bytes() == previous_source == first_code.encode()
        assert manager.get_script_skill("default_assistant", "digest_review").model_dump() == previous_skill
        assert manager.list_script_skill_versions("default_assistant", "digest_review") == previous_versions
        restored = manager.rollback_script_skill("default_assistant", "digest_review", first.revision,
                                          expected_revision=second.revision)
        assert restored.code == first_code and restored.integrity_status == "verified"
