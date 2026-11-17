"""Second-pass contract, file-open and compensation regressions."""

# ruff: noqa: F811 -- imported pytest fixtures.
import hashlib
import io
import os
from pathlib import Path
from types import SimpleNamespace
import zipfile

import pytest
from pydantic import ValidationError

from core.extensions.config import McpConfig, McpRoot
from core.extensions.skill_review import script_skill_version
from tests.test_extensions_api import client  # noqa: F401


@pytest.mark.parametrize("field", ["connect_timeout", "call_timeout", "stream_timeout"])
@pytest.mark.parametrize("value", [True, "10", float("inf"), float("nan")])
def test_mcp_timeouts_are_strict_finite_numbers(field, value):
    with pytest.raises(ValidationError):
        McpConfig(url="https://example.org/mcp", **{field: value})


def test_mcp_root_trailing_slash_is_canonical_and_cannot_duplicate():
    assert McpRoot(uri="file:///project/").uri == "file:///project"
    assert McpRoot(uri="file:///").uri == "file:///"
    with pytest.raises(ValidationError, match="不能重复"):
        McpConfig(url="https://example.org/mcp", roots_enabled=True,
                  roots=[{"uri": "file:///project/"}, {"uri": "file:///project"}])


def test_tool_policy_json_uses_boolean_values(client):
    http, actor, _manager, service = client
    scope = actor[0].auth_scope
    asset = service.save_mcp(scope, name="bool policy", config={"url": "https://example.org/mcp"})
    tool = {"name": "read", "inputSchema": {"type": "object"}}
    from core.extensions.mcp_runtime import definition_digest
    service.store.save_catalog(scope, asset["id"], {"tools": [tool]}, version=1, credential_version=0)
    service.store.set_tool_policy(scope, asset["id"], "read", schema_digest=definition_digest(tool),
                                  enabled=True, require_approval=False, risk="read")
    result = http.get(f"/api/extensions/mcp/{asset['id']}/catalog").json()
    policy = result["catalog"]["tools"][0]["policy"]
    assert policy["enabled"] is True and policy["require_approval"] is False


@pytest.mark.parametrize("stage", ["publish", "create_job"])
def test_failed_import_releases_personal_package_reservation_immediately(client, monkeypatch, stage):
    _http, actor, _manager, service = client
    scope = actor[0].auth_scope
    before = service.store.storage_usage(scope)["personal"]["package_bytes"]

    def fail(*_args, **_kwargs):
        raise OSError("fixture publication failure")

    monkeypatch.setattr(service.blobs if stage == "publish" else service.store, stage, fail)
    with pytest.raises(OSError):
        service.create_skill_package(scope, "---\nname: failed-followup\ndescription: fixture\n---\nRead.\n")
    assert service.store.list_assets(scope) == []
    assert service.store.storage_usage(scope)["personal"]["package_bytes"] == before


def test_failure_after_version_commit_keeps_published_asset_and_its_package_charge(client, monkeypatch):
    _http, actor, _manager, service = client
    scope = actor[0].auth_scope

    def fail(*_args, **_kwargs):
        raise OSError("fixture completion failure after publication")

    monkeypatch.setattr(service.store, "finish_job", fail)
    with pytest.raises(OSError):
        service.create_skill_package(scope, "---\nname: committed-followup\ndescription: fixture\n---\nRead.\n")
    assets = service.store.list_assets(scope)
    assert len(assets) == 1
    versions = service.store.list_versions(scope, assets[0]["id"])
    assert len(versions) == 1
    size = sum(value["size"] for value in versions[0]["manifest"]["files"].values())
    assert service.store.storage_usage(scope)["personal"]["package_bytes"] == size


@pytest.mark.parametrize("reference", ["published", "retained_deleted", "live_import", "other_owner"])
def test_failed_import_compensation_preserves_other_package_references(client, monkeypatch, reference):
    from core.extensions.bundles import inspect_files
    from core.runtime_context import AuthScope
    _http, actor, _manager, service = client
    scope = actor[0].auth_scope
    other = AuthScope(scope.issuer, scope.tenant_id, "other-package-owner")
    content = b"---\nname: shared-digest-followup\ndescription: fixture\n---\nRead.\n"
    entries = [("SKILL.md", content)]
    owner = other if reference == "other_owner" else scope
    if reference == "live_import":
        manifest, files = inspect_files(entries)
        asset = service.store.save_asset(owner, kind="skill_package", name=manifest["name"], config={})
        digest = service.blobs.fingerprint(files)
        service.package_accounting.reserve((owner.issuer, owner.tenant_id, owner.subject), digest, len(content))
        service.blobs.publish(files)
        service.store.create_job(owner, "import", {"digest": digest, "manifest": manifest, "expected_version": 1}, asset_id=asset["id"])
    else:
        installed = service.import_files(owner, entries)
        asset, digest = installed["asset"], installed["version"]["digest"]
        if reference == "retained_deleted":
            service.store.delete_asset(owner, asset["id"], expected_version=asset["version"])

    def fail(*_args, **_kwargs):
        raise OSError("fixture publication failure with existing reference")

    monkeypatch.setattr(service.blobs, "publish", fail)
    arguments = {"asset_id": asset["id"], "expected_version": asset["version"]} if reference in {"published", "live_import"} else {}
    with pytest.raises(OSError):
        service.import_files(scope, entries, **arguments)
    assert service.store.storage_usage(scope)["personal"]["package_bytes"] == (0 if reference == "other_owner" else len(content))
    if reference == "other_owner":
        assert service.store.storage_usage(other)["personal"]["package_bytes"] == len(content)
    assert service.blobs.root.joinpath(digest).is_dir()
    with service.store.connection() as db:
        assert db.execute("SELECT size_bytes FROM extension_blob_objects WHERE object_key=?", (digest,)).fetchone()[0] == len(content)


@pytest.mark.parametrize("kind", ["parent_symlink", "fifo", "ordinary"])
def test_legacy_review_only_opens_regular_unlinked_sources(tmp_path, monkeypatch, kind):
    content = b"def run():\n    return 1\n"
    actual = tmp_path / "actual"
    actual.mkdir()
    path = actual / "code.py"
    if kind == "fifo":
        os.mkfifo(path)
        original = Path.open

        def no_blocking_open(value, *args, **kwargs):
            if value == path:
                pytest.fail("legacy review attempted a blocking FIFO open")
            return original(value, *args, **kwargs)

        monkeypatch.setattr(Path, "open", no_blocking_open)
    else:
        path.write_bytes(content)
        if kind == "parent_symlink":
            link = tmp_path / "linked"
            link.symlink_to(actual, target_is_directory=True)
            path = link / "code.py"
    version = {"revision": 1, "code_sha256": hashlib.sha256(content).hexdigest()}
    manager = SimpleNamespace(list_script_skill_versions=lambda *_: [version], _script_skill_source_path=lambda *_: path)
    if kind == "ordinary":
        assert script_skill_version(manager, "bot", "skill", 1) == (version, content.decode())
    else:
        with pytest.raises(ValueError, match="链接|特殊文件"):
            script_skill_version(manager, "bot", "skill", 1)


def market_fixture(monkeypatch, content):
    from apis import extensions as api
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as archive:
        archive.writestr("SKILL.md", content)

    async def fetch(*_args, **_kwargs):
        return data.getvalue(), {"type": "github"}

    monkeypatch.setattr(api, "fetch_source", fetch)
    return {"source": {"provider": "github", "repository": "org/repo", "commit": "a" * 40,
                       "subdirectory": "skills/followup", "license": "MIT"},
            "instructions_digest": hashlib.sha256(content).hexdigest(),
            "bundle_digest": __import__("core.extensions.bundles", fromlist=["BundleStore"]).BundleStore.fingerprint({"SKILL.md": content})}


@pytest.mark.parametrize("admin", [False, True])
def test_administrator_can_update_shared_skill_through_market(client, monkeypatch, admin):
    from core.auth import CurrentUser
    http, actor, _manager, service = client
    actor[0] = CurrentUser(actor[0].subject, frozenset({"operator", "admin"} if admin else {"operator"}), actor[0].claims)
    original = b"---\nname: followup-shared\ndescription: old\n---\nRead.\n"
    first = service.import_files(actor[0].auth_scope, [("SKILL.md", original)], visibility="shared", admin=True)
    payload = market_fixture(monkeypatch, original.replace(b"old", b"new"))
    payload.update(asset_id=first["asset"]["id"], expected_version=first["asset"]["version"])
    response = http.post("/api/extensions/market/skill-packages/import", json=payload)
    assert response.status_code == (200 if admin else 403), response.text
    if admin:
        assert response.json()["asset"]["visibility"] == "shared"


@pytest.mark.parametrize("entry", ["market", "source"])
def test_new_skill_with_expected_version_returns_conflict_before_download(client, monkeypatch, entry):
    from apis import extensions as api
    http, _actor, _manager, _service = client
    content = b"---\nname: followup-new\ndescription: fixture\n---\nRead.\n"
    payload = market_fixture(monkeypatch, content)
    if entry == "market":
        response = http.post("/api/extensions/market/skill-packages/import", json={**payload, "expected_version": 2})
    else:
        monkeypatch.setattr(api, "source_snapshot", lambda *_: ({}, None, None, lambda: None))
        response = http.post("/api/extensions/sources/fixture/import?expected_version=2")
    assert response.status_code == 409, response.text


@pytest.mark.parametrize("operation", ["prompts", "profile"])
def test_bot_generation_exercises_model_path_under_pytest(client, monkeypatch, operation):
    import json
    import smolagents
    _http, _actor, manager, _service = client
    calls = []
    monkeypatch.setattr(manager, "get_llm_config", lambda: SimpleNamespace(
        api_key="fixture-only", provider="custom", model_name="fixture-model", base_url="https://model.example/v1"))
    monkeypatch.setattr("core.agent.model_url_guard.validate_model_base_url", lambda value: value)
    reply = ["测试指令一", "测试指令二", "测试指令三", "测试指令四"]

    class Model:
        def __init__(self, **_kwargs):
            pass

        def __call__(self, messages):
            calls.append(messages)
            value = reply if operation == "prompts" else {"base_prompt": "已验证模型生成的完整职责说明" * 8, "suggested_prompts": reply}
            return SimpleNamespace(content=json.dumps(value))

    monkeypatch.setattr(smolagents, "OpenAIServerModel", Model)
    if operation == "prompts":
        bot = manager.get_bot("default_assistant")
        assert manager.generate_bot_suggested_prompts(bot.id, force_refresh=True) == reply
    else:
        assert manager.generate_bot_profile("测试助手", "读取报告")["suggested_prompts"] == reply
    assert len(calls) == 1


@pytest.mark.parametrize("change", ["explicit_credentials", "disable", "static_generation"])
@pytest.mark.parametrize("phase", ["respond", "take"])
def test_pending_inputs_still_fence_revocation_and_non_oauth_generation(client, change, phase):
    from core.extensions.inputs import McpInputs
    from core.extensions.store import ExtensionConflict
    _http, actor, _manager, service = client
    scope = actor[0].auth_scope
    oauth = change != "static_generation"
    asset = service.save_mcp(scope, name="input fence", config={
        "url": "https://example.org/mcp", "auth_type": "oauth" if oauth else "bearer",
    })
    inputs = McpInputs(service.store, service.vault)
    record, owner = inputs.begin(scope, asset["id"], run_id="input-fence", message="Confirm", schema={
        "type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"],
    })
    if phase == "take":
        inputs.respond(scope, record["id"], run_id="input-fence", action="accept", content={"ok": True})
    if change == "disable":
        service.save_mcp(scope, asset_id=asset["id"], expected_version=asset["version"], name=asset["name"], config=asset["config"], enabled=False)
    else:
        service.vault.put(scope, asset["id"], {"client_secret" if oauth else "token": "explicit-change"}, invalidate_config=oauth)
    assert inputs.pending(scope) == []
    with pytest.raises(ExtensionConflict):
        if phase == "take":
            inputs.take(scope, record["id"], owner)
        else:
            inputs.respond(scope, record["id"], run_id="input-fence", action="accept", content={"ok": True})
