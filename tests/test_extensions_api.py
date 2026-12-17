from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from apis import extensions as api
from core.agent.bot_manager import BotManager
from core.agent.tools import RunScriptSkillTool
from core.auth import AuthenticationMiddleware, CurrentUser, current_user, require_operator
from core.extensions.bundles import BundleStore
from core.extensions.contracts import validate_arguments, validate_schema
from core.extensions.secrets import SecretVault
from core.extensions.service import ExtensionService
from core.extensions.quotas import QuotaPolicy
from core.extensions.store import ExtensionConflict, ExtensionStore
from core.tim_client import TimClient


@pytest.fixture
def client(tmp_path, monkeypatch):
    manager = BotManager(data_dir=str(tmp_path / "data"))
    monkeypatch.setattr(api, "bot_manager", manager)
    store = ExtensionStore(manager.metadata_store.path)
    extensions = ExtensionService(store, BundleStore(tmp_path / "blobs"), SecretVault(store, key=b"m" * 32))
    app = FastAPI()
    app.include_router(api.router)
    actor = [CurrentUser("alice", frozenset({"operator"}), {"iss": "https://issuer.test", "tenant_id": "a"})]
    app.dependency_overrides[current_user] = lambda: actor[0]
    app.dependency_overrides[require_operator] = lambda: actor[0]
    app.dependency_overrides[api.service] = lambda: extensions
    with TestClient(app) as http:
        yield http, actor, manager, extensions


def test_mcp_input_api_full_identity_run_contract_and_private_job_view(client):
    from core.extensions.inputs import McpInputs
    http, actor, _manager, extensions = client
    scope = actor[0].auth_scope
    asset = extensions.save_mcp(scope, name="input test", config={"url": "https://synthetic.example/mcp"})
    inputs = McpInputs(extensions.store, extensions.vault)
    record, owner = inputs.begin(scope, asset["id"], run_id="run-input", bot_id="public",
                                  message="Continue?", schema={"type": "object", "properties": {"ready": {"type": "boolean"}}, "required": ["ready"]})
    assert http.get("/api/extensions/inputs?bot_id=public").json()["requests"][0]["id"] == record["id"]
    assert http.get("/api/extensions/inputs?bot_id=other").json()["requests"] == []
    public = http.get("/api/extensions/jobs/" + record["id"]).json()
    assert "lease_id" not in public and "payload" not in public and "result" not in public
    for claims in [{"iss": "https://other.test", "tenant_id": "a"}, {"iss": "https://issuer.test", "tenant_id": "b"}]:
        actor[0] = CurrentUser("alice", frozenset({"operator"}), claims)
        assert http.get("/api/extensions/inputs").json()["requests"] == []
        assert http.post(f"/api/extensions/inputs/{record['id']}/respond", json={"run_id": "run-input", "action": "cancel"}).status_code == 404
    actor[0] = CurrentUser("alice", frozenset({"operator"}), {"iss": scope.issuer, "tenant_id": scope.tenant_id})
    path = f"/api/extensions/inputs/{record['id']}/respond"
    assert http.post(path, content=b" " * (16 * 1024 + 1), headers={"Content-Type": "application/json"}).status_code == 413
    assert http.get("/api/extensions/inputs").headers["Cache-Control"] == "no-store"
    assert http.post(path, json={"run_id": "wrong-run", "action": "cancel"}).status_code == 404
    assert http.post(path, json={"run_id": "run-input", "action": "accept", "content": {"ready": "true"}}).status_code == 422
    assert http.post(path, json={"run_id": "run-input", "action": "accept", "content": {"ready": False}, "request_state": "injected"}).status_code == 422
    assert http.post(path, json={"run_id": "run-input", "action": "accept", "content": {"ready": False}}).status_code == 200
    assert http.post(path, json={"run_id": "run-input", "action": "accept", "content": {"ready": True}}).status_code == 409
    assert inputs.take(scope, record["id"], owner) == {"action": "accept", "content": {"ready": False}}


def test_extension_storage_failure_in_dependency_returns_safe_503(client, monkeypatch):
    import sqlite3
    http, _actor, _manager, _extensions = client
    http.app.dependency_overrides.pop(api.service)
    def unavailable(_manager):
        raise sqlite3.OperationalError("synthetic-private-database-path: database or disk is full")
    monkeypatch.setattr(api.ExtensionService, "for_manager", unavailable)
    response = http.get("/api/extensions/inputs")
    assert response.status_code == 503
    assert "synthetic-private" not in response.text and "暂不可用" in response.text


def test_capacity_is_personal_and_busy_errors_have_safe_retry_contract(client):
    http, actor, _manager, extensions = client
    original = actor[0]
    scope = original.auth_scope
    saved = extensions.save_mcp(scope, name="capacity", config={"url": "https://example.org/mcp", "max_concurrency": 1,
                                                               "queue_timeout": 0, "failure_threshold": 1})
    asset, config = extensions.mcp.asset(scope, saved["id"])
    admission = extensions.mcp.admission
    ticket = admission.begin(scope, asset, config, duration=20)
    generation = admission.claim(scope, asset, config, ticket, first=True)
    path = f"/api/extensions/mcp/{saved['id']}"
    response = http.post(path + "/test")
    assert response.status_code == 429 and response.headers["Retry-After"] == "1"
    assert response.headers["Cache-Control"] == "no-store" and response.json()["detail"]["code"] == "capacity"
    view = http.get(path + "/capacity")
    assert view.status_code == 200 and view.json()["active"] == 1 and view.headers["Cache-Control"] == "no-store"
    assert not {"global_count", "lease_id", "token", "issuer", "owner_subject"} & view.json().keys()
    admission.finish(scope, asset, config, ticket, generation, outcome="failure")
    response = http.post(path + "/test")
    assert response.status_code == 503 and 1 <= int(response.headers["Retry-After"]) <= 300
    assert response.json()["detail"]["code"] == "circuit_open"
    for claims in ({"iss": scope.issuer, "tenant_id": "other"}, {"iss": "other", "tenant_id": scope.tenant_id}):
        actor[0] = CurrentUser(original.subject, original.roles, claims)
        assert http.get(path + "/capacity").status_code == 404
    actor[0] = original


def test_mcp_budget_settings_reject_bool_strings_and_out_of_range_without_partial_save(client):
    http, actor, _manager, extensions = client
    before = len(extensions.store.list_assets(actor[0].auth_scope))
    ranges = {"max_concurrency": (1, 4), "queue_capacity": (0, 16), "queue_timeout": (0, 30),
              "starts_per_minute": (1, 600), "failure_threshold": (1, 10), "recovery_timeout": (1, 300), "backoff_base": (0.1, 30)}
    for key, (minimum, maximum) in ranges.items():
        for invalid in (True, str(minimum), minimum - 1, maximum + 1):
            response = http.post("/api/extensions/mcp", json={"name": "invalid", "config": {"url": "https://example.org/mcp", key: invalid}})
            assert response.status_code == 422, (key, invalid, response.text)
    assert len(extensions.store.list_assets(actor[0].auth_scope)) == before
    for boundary in (0, 1):
        config = {"url": "https://example.org/mcp", **{key: pair[boundary] for key, pair in ranges.items()}}
        response = http.post("/api/extensions/mcp", json={"name": f"valid boundary {boundary}", "config": config})
        assert response.status_code == 200, response.text
        assert all(response.json()["config"][key] == value for key, value in config.items())


def test_blob_collection_requires_admin_and_defaults_to_preview(client):
    import os
    http, actor, _manager, extensions = client
    orphan = extensions.blobs.root / ".stage-admin-probe"
    orphan.mkdir()
    os.utime(orphan, (1, 1))
    assert http.post("/api/extensions/maintenance/collect", json={"dry_run": False, "grace_hours": 1}).status_code == 403
    assert orphan.is_dir()
    actor[0] = CurrentUser("alice", frozenset({"admin"}), {"iss": "https://issuer.test", "tenant_id": "a"})
    preview = http.post("/api/extensions/maintenance/collect", json={"grace_hours": 1})
    assert preview.status_code == 200 and preview.json()["removed"] == 0 and orphan.is_dir()
    assert http.post("/api/extensions/maintenance/collect", json={"grace_hours": 0}).status_code == 422
    applied = http.post("/api/extensions/maintenance/collect", json={"dry_run": False, "grace_hours": 1})
    assert applied.status_code == 200 and applied.json()["removed"] == 1 and not orphan.exists()


def test_extension_file_io_errors_do_not_expose_paths_or_lock_form(client, monkeypatch):
    http, _actor, _manager, extensions = client

    def unavailable(*args, **kwargs):
        raise OSError("private filesystem path must not be returned")

    monkeypatch.setattr(extensions, "create_skill_package", unavailable)
    response = http.post("/api/extensions/skill-packages", json={"markdown": "synthetic"})
    assert response.status_code == 503 and "private filesystem" not in response.text


def test_zip_upload_wire_limit_rejects_before_multipart_spooling(client, monkeypatch):
    from starlette.formparsers import MultiPartParser
    http, _actor, _manager, _extensions = client
    parsed = []
    original = MultiPartParser.parse
    async def track(parser):
        parsed.append(True)
        return await original(parser)
    monkeypatch.setattr(MultiPartParser, 'parse', track)
    # A reduced ceiling exercises the real boundary without a giant allocation.
    monkeypatch.setattr(api, 'MAX_ARCHIVE', 32)
    response = http.post('/api/extensions/skill-packages/import', files={'file': ('oversize.zip', b'x' * (1024 * 1024 + 33), 'application/zip')})
    assert response.status_code == 413
    assert parsed == [], 'Reject before the multipart parser can spool to disk'
    response = http.post('/api/extensions/skill-packages/import',
                         content=iter([b'--synthetic\r\n', b'x' * (1024 * 1024 + 33)]),
                         headers={'Content-Type': 'multipart/form-data; boundary=synthetic'})
    assert response.status_code == 413 and parsed == []


def test_extension_json_wire_limit_applies_before_validation_and_mutation(client):
    http, actor, _manager, extensions = client
    payload = b'{"name":"oversize","config":{"description":"' + b'x' * (2 * 1024 * 1024) + b'"}}'
    for body in (payload, iter([payload[:100], payload[100:]])):
        response = http.post('/api/extensions/mcp', content=body, headers={'Content-Type': 'application/json'})
        assert response.status_code == 413
        assert response.headers['cache-control'] == 'no-store'
    assert extensions.store.list_assets(actor[0].auth_scope) == []


def test_job_list_recovers_import_without_install_and_hides_other_identities(client):
    http, actor, _manager, extensions = client
    imported = extensions.create_skill_package(actor[0].auth_scope, "---\nname: recoverable\ndescription: synthetic\n---\nUse approved tools.\n")
    saved, version = imported["asset"], imported["version"]
    job = extensions.store.create_job(actor[0].auth_scope, "import", {
        "digest": version["digest"], "manifest": version["manifest"], "expected_version": saved["version"],
    }, asset_id=saved["id"])
    response = http.get("/api/extensions/jobs?limit=1")
    assert response.status_code == 200
    assert response.json()["next_cursor"]
    listed = response.json()["jobs"][0]
    assert listed["id"] == job["id"] and listed["can_resume"] and listed["can_cancel"]
    assert not ({"payload", "result", "lease_id", "issuer", "owner_subject"} & listed.keys())
    assert http.get("/api/extensions/jobs?cursor=!").status_code == 422
    assert http.get("/api/extensions/jobs?limit=51").status_code == 422
    usage = http.get("/api/extensions/storage").json()
    assert set(usage) == {"personal", "limits"}
    assert usage["personal"]["assets"] == 1
    original = actor[0]
    for claims in ({"iss": "https://issuer.test", "tenant_id": "b"}, {"iss": "https://other.test", "tenant_id": "a"}):
        actor[0] = CurrentUser("alice", frozenset({"admin"}), claims)
        assert http.get("/api/extensions/jobs").json()["jobs"] == []
        assert http.post(f"/api/extensions/jobs/{job['id']}/resume").status_code == 404
        assert http.get("/api/extensions/storage").json()["personal"]["assets"] == 0
    actor[0] = CurrentUser("bob", frozenset({"admin"}), original.claims)
    assert http.get("/api/extensions/jobs").json()["jobs"] == []
    assert http.post(f"/api/extensions/jobs/{job['id']}/cancel").status_code == 404
    actor[0] = original
    resumed = http.post(f"/api/extensions/jobs/{job['id']}/resume")
    assert resumed.status_code == 200 and resumed.json()["state"] == "succeeded"
    assert extensions.public_asset(original.auth_scope, extensions.store.get_asset(original.auth_scope, saved["id"]))["install"] is None
    pending = extensions.store.create_job(original.auth_scope, "import", {"digest": version["digest"], "manifest": version["manifest"]}, asset_id=saved["id"])
    cancelled = http.post(f"/api/extensions/jobs/{pending['id']}/cancel")
    assert cancelled.status_code == 200 and cancelled.json()["cancel_requested"]
    flags = next(value for value in http.get("/api/extensions/jobs").json()["jobs"] if value["id"] == pending["id"])
    assert not flags["can_resume"] and not flags["can_cancel"]


def test_version_preview_works_before_install_without_changing_pinned_version(client):
    http, actor, _manager, extensions = client
    scope = actor[0].auth_scope
    first = extensions.create_skill_package(scope, "---\nname: preview\ndescription: synthetic\n---\nFirst version.\n")
    asset, version = first["asset"], first["version"]
    root = f"/api/extensions/skill-packages/{asset['id']}/versions/{version['id']}"
    response = http.get(root + "/resources")
    assert response.status_code == 200 and response.headers["Cache-Control"] == "no-store"
    assert response.json()["preview"] == "text" and "First version" in response.json()["text"]
    assert extensions.public_asset(scope, extensions.store.get_asset(scope, asset["id"]))["install"] is None
    extensions.install(scope, asset["id"], version["id"], expected_generation=0)
    second = extensions.import_files(scope, [("SKILL.md", b"---\nname: preview\ndescription: synthetic\n---\nSecond version.\n")],
                                     asset_id=asset["id"], expected_version=asset["version"])
    second_root = f"/api/extensions/skill-packages/{asset['id']}/versions/{second['version']['id']}"
    assert "Second version" in http.get(second_root + "/resources").json()["text"]
    assert "First version" in http.get(root + "/resources").json()["text"]
    assert extensions.store.get_install(scope, asset["id"])["version_id"] == version["id"]
    unrelated = extensions.create_skill_package(scope, "---\nname: other-preview\ndescription: synthetic\n---\nOther package.\n")
    assert http.get(f"/api/extensions/skill-packages/{unrelated['asset']['id']}/versions/{version['id']}/resources").status_code == 404
    original = actor[0]
    for subject, claims in (("bob", original.claims), ("alice", {"iss": scope.issuer, "tenant_id": "b"}),
                            ("alice", {"iss": "https://other.test", "tenant_id": scope.tenant_id})):
        actor[0] = CurrentUser(subject, frozenset({"admin"}), claims)
        assert http.get(root + "/resources").status_code == 404
        assert http.get(root + "/download", params={"path": "SKILL.md"}).status_code == 404
    actor[0] = original
    extensions.store.delete_asset(scope, asset["id"], expected_version=second["asset"]["version"])
    assert http.get(root + "/resources").status_code == 404


def test_version_resource_preview_is_bounded_path_safe_and_digest_checked(client):
    http, actor, _manager, extensions = client
    imported = extensions.import_files(actor[0].auth_scope, [
        ("SKILL.md", b"---\nname: files-preview\ndescription: synthetic\n---\nRead the files.\n"),
        ("assets/\u4e2d\u6587.svg", b'<svg onload="alert(1)"></svg>'),
        ("assets/binary.bin", b"\x00\xff\x01binary"), ("references/large.txt", b"x" * (256 * 1024 + 1)),
    ])
    version = imported["version"]
    root = f"/api/extensions/skill-packages/{imported['asset']['id']}/versions/{version['id']}"
    for path in ("../config.json", "/etc/passwd", "a/../../SKILL.md", "a\\SKILL.md", "a//SKILL.md", "SKILL.md\x00"):
        assert http.get(root + "/resources", params={"path": path}).status_code == 422
        assert http.get(root + "/download", params={"path": path}).status_code == 422
    assert http.get(root + "/resources", params={"path": "missing.md"}).status_code == 404
    binary = http.get(root + "/resources", params={"path": "assets/binary.bin"}).json()
    assert binary["preview"] == "binary" and binary["text"] is None
    large = http.get(root + "/resources", params={"path": "references/large.txt"}).json()
    assert large["preview"] == "too_large" and large["text"] is None and large["size"] == 256 * 1024 + 1
    svg = http.get(root + "/resources", params={"path": "assets/\u4e2d\u6587.svg"})
    assert svg.headers["Content-Type"] == "application/json" and svg.json()["untrusted_content"]
    attachment = http.get(root + "/download", params={"path": "assets/\u4e2d\u6587.svg"})
    assert attachment.content == b'<svg onload="alert(1)"></svg>'
    assert attachment.headers["Content-Type"] == "application/octet-stream"
    assert attachment.headers["X-Content-Type-Options"] == "nosniff"
    assert "attachment;" in attachment.headers["Content-Disposition"] and "%E4%B8%AD%E6%96%87.svg" in attachment.headers["Content-Disposition"]
    stored = extensions.blobs.root / version["digest"] / "SKILL.md"
    stored.write_bytes(b"changed")
    assert http.get(root + "/resources").status_code == 422
    assert http.get(root + "/download", params={"path": "SKILL.md"}).status_code == 422


def test_deleted_skill_import_history_retains_safe_outcome_and_original_version(client):
    http, actor, _manager, extensions = client
    imported = extensions.create_skill_package(actor[0].auth_scope, "---\nname: history-preview\ndescription: synthetic\n---\nInstructions.\n")
    job_id, asset = imported["job_id"], imported["asset"]
    first = next(job for job in http.get("/api/extensions/jobs").json()["jobs"] if job["id"] == job_id)
    assert first["state"] == "succeeded" and first["asset_status"] == "available"
    assert first["version_id"] == imported["version"]["id"] and first["file_count"] == 1
    assert first["digest"] == imported["version"]["digest"] and first["source_type"] == "files"
    extensions.store.delete_asset(actor[0].auth_scope, asset["id"], expected_version=asset["version"])
    after = next(job for job in http.get("/api/extensions/jobs").json()["jobs"] if job["id"] == job_id)
    assert after["state"] == "succeeded" and after["asset_status"] == "deleted"
    assert after["asset_name"] == "history-preview" and not after["can_resume"] and not after["can_cancel"]
    assert after["version_id"] == first["version_id"] and after["updated_at"] == first["updated_at"]
    assert not {"payload", "result", "lease_id", "issuer", "owner_subject", "blob_uri"} & after.keys()


def test_quota_api_returns_413_and_preserves_editable_data(client):
    from dataclasses import replace

    http, actor, _manager, extensions = client
    extensions.store.quota_policy = replace(QuotaPolicy(), personal_assets=1)
    body = {"name": "last slot", "config": {"url": "https://synthetic.example/mcp"}}
    saved = http.post("/api/extensions/mcp", json=body).json()
    rejected = http.post("/api/extensions/mcp", json={**body, "name": "one too many"})
    assert rejected.status_code == 413 and "配额" in rejected.json()["detail"]
    assert len(http.get("/api/extensions").json()["assets"]) == 1
    used = extensions.store.storage_usage(actor[0].auth_scope)["personal"]["metadata_bytes"]
    extensions.store.quota_policy = replace(extensions.store.quota_policy, personal_metadata_bytes=used)
    update = http.put(f"/api/extensions/mcp/{saved['id']}", json={**body, "expected_version": saved["version"], "config": {**body["config"], "description": "x" * 4096}})
    assert update.status_code == 413
    assert extensions.store.get_asset(actor[0].auth_scope, saved["id"])["version"] == saved["version"]
    assert http.delete(f"/api/extensions/{saved['id']}?expected_version={saved['version']}").status_code == 200


def review_package(http, name="reviewable", code="def execute(value=1):\n    return value + 1\n"):
    response = http.post("/api/extensions/skill-packages/import-files", files=[
        ("files", (f"{name}/SKILL.md", f"---\nname: {name}\ndescription: synthetic review\n---\nUse approved tools.\n")),
        ("files", (f"{name}/scripts/run.py", code)),
        ("files", (f"{name}/assets/data.bin", b"\x00\xff")),
    ])
    assert response.status_code == 200, response.text
    return response.json()


def test_directory_import_upgrade_diff_and_identity_are_the_same_publication_chain(client):
    http, actor, _manager, _extensions = client
    created = review_package(http)
    assert created["asset"]["install"] is None
    assert created["version"]["manifest"]["source"]["type"] == "files"
    changed = http.post(f"/api/extensions/skill-packages/import-files?asset_id={created['asset']['id']}&expected_version={created['asset']['version']}", files=[
        ("files", ("SKILL.md", "---\nname: reviewable\ndescription: changed\n---\nUpdated instructions.\n")),
        ("files", ("scripts/run.py", "def execute():\n    return 3\n")),
    ])
    assert changed.status_code == 200, changed.text
    query = f"/api/extensions/skill-packages/{created['asset']['id']}/versions/diff?before={created['version']['id']}&after={changed.json()['version']['id']}"
    diff = http.get(query)
    assert diff.status_code == 200, diff.text
    paths = {item["path"]: item for item in diff.json()["files"]}
    assert paths["scripts/run.py"]["status"] == "modified"
    assert paths["assets/data.bin"]["status"] == "removed"
    actor[0] = CurrentUser("alice", frozenset({"admin"}), {"iss": "https://other.test", "tenant_id": "a"})
    assert http.get(query).status_code == 404


@pytest.mark.parametrize("files,status", [
    ([("files", ("../SKILL.md", b"invalid"))], 422),
    ([("files", ("SKILL.md", b"a")), ("files", ("skill.MD", b"b"))], 422),
    ([("other", ("SKILL.md", b"invalid"))], 422),
    ([("files", ("scripts/tool.py", b"x" * (4 * 1024 * 1024 + 1)))], 413),
])
def test_directory_import_rejects_attacks_before_creating_asset(client, files, status):
    http, _actor, _manager, _extensions = client
    response = http.post("/api/extensions/skill-packages/import-files", files=files)
    assert response.status_code == status, response.text
    assert http.get("/api/extensions").json()["assets"] == []


def test_directory_import_bounds_wire_body_and_multipart_members(client):
    http, _actor, _manager, _extensions = client
    too_many = http.post("/api/extensions/skill-packages/import-files", files=[("files", (f"a/{index}.txt", b"")) for index in range(513)])
    assert too_many.status_code == 422
    wire = http.post("/api/extensions/skill-packages/import-files", content=b"x" * (34 * 1024 * 1024 + 1), headers={"Content-Type": "multipart/form-data; boundary=synthetic"})
    assert wire.status_code == 413
    assert http.get("/api/extensions").json()["assets"] == []


def test_package_validation_records_are_private_digest_bound_and_do_not_install(client):
    from dataclasses import replace

    http, actor, _manager, extensions = client
    created = review_package(http)
    asset, version = created["asset"], created["version"]
    root = f"/api/extensions/skill-packages/{asset['id']}"
    target = {"version_id": version["id"], "script": "scripts/run.py"}
    cases = [{"name": "synthetic-sensitive-value", "arguments": {"value": 41}, "expected": 42}]
    started = http.post(root + "/validations", json={**target, "cases": cases})
    assert started.status_code == 200, started.text
    job = started.json()
    assert job["state"] == "queued" and job["scope"] == "synthetic"
    assert http.post(root + "/validations", json={**target, "cases": cases}).status_code == 409
    execute = f"/api/extensions/validations/{job['id']}/execute"
    assert http.post(execute, json={"cases": [{**cases[0], "expected": 43}]}).status_code == 422
    # Recording the outcome must still work at the metadata boundary. Its
    # bounded slot was reserved before executing any untrusted code.
    used = extensions.store.storage_usage(actor[0].auth_scope)["personal"]["metadata_bytes"]
    extensions.store.quota_policy = replace(extensions.store.quota_policy, personal_metadata_bytes=used)
    result = http.post(execute, json={"cases": cases})
    assert result.status_code == 200, result.text
    assert result.json()["result"]["status"] == "passed"
    assert http.post(execute, json={"cases": cases}).status_code == 409
    history_url = root + "/validations?version_id=" + version["id"] + "&script=scripts/run.py"
    history = http.get(history_url)
    assert history.status_code == 200
    record = history.json()["records"][0]
    assert record["matches_target"] and record["matches_runtime"]
    assert not ({"arguments", "expected", "output", "reservation"} & record.keys())
    stored = extensions.store.get_job(actor[0].auth_scope, job["id"])
    assert "synthetic-sensitive-value" not in str(stored["payload"])
    assert http.get("/api/extensions/jobs").json()["jobs"][0]["operation"] == "import"
    assert all(item["operation"] == "import" for item in http.get("/api/extensions/jobs").json()["jobs"])
    assert extensions.public_asset(actor[0].auth_scope, extensions.store.get_asset(actor[0].auth_scope, asset["id"]))["install"] is None
    actor[0] = CurrentUser("alice", frozenset({"admin"}), {"iss": "https://other.test", "tenant_id": "a"})
    assert http.get(history_url).status_code == 404
    assert http.post(execute, json={"cases": cases}).status_code == 404


def test_validation_cancel_and_delete_prevent_execution(client):
    http, _actor, _manager, _extensions = client
    created = review_package(http)
    target = {"version_id": created["version"]["id"], "script": "scripts/run.py", "cases": [{"name": "case", "arguments": {}, "expected": 2}]}
    root = f"/api/extensions/skill-packages/{created['asset']['id']}"
    job = http.post(root + "/validations", json=target).json()
    assert http.post(f"/api/extensions/validations/{job['id']}/cancel").json()["state"] == "cancelled"
    assert http.post(f"/api/extensions/validations/{job['id']}/execute", json={"cases": target["cases"]}).status_code == 409
    pending = http.post(root + "/validations", json=target).json()
    assert http.delete(f"/api/extensions/{created['asset']['id']}?expected_version={created['asset']['version']}").status_code == 200
    assert http.post(f"/api/extensions/validations/{pending['id']}/execute", json={"cases": target["cases"]}).status_code in {404, 409}


def test_container_validation_api_explicit_consent_private_results_and_disabled_history(client, tmp_path, monkeypatch):
    import json
    from test_extensions_script_runtime import fake_docker, profile

    http, actor, _manager, extensions = client
    monkeypatch.setenv("TC_STUDIO_SKILL_DOCKER_ENABLED", "true")
    monkeypatch.setenv("TC_STUDIO_SKILL_RUNTIME_PROFILES", json.dumps([profile()]))
    created = extensions.import_files(actor[0].auth_scope, [
        ("SKILL.md", b"---\nname: synthetic\ndescription: API checks\n---\nRun\n"),
        ("scripts/run.sh", b"printf '1\\n'\nprintf 'private' > \"$TC_STUDIO_OUTPUT_DIR/private.txt\"\n"),
        ("scripts/unknown.xyz", b"unconfigured"),
    ])
    root = f"/api/extensions/skill-packages/{created['asset']['id']}"
    target = {"version_id": created["version"]["id"], "script": "scripts/run.sh"}
    cases = [{"name": "synthetic", "arguments": {}, "expected": 1}]
    audit = fake_docker(tmp_path, monkeypatch)
    for script in ["scripts/unknown.xyz", "scripts/../../config.json", "references/run.sh"]:
        assert http.post(root + "/validations", json={**target, "script": script, "cases": cases}).status_code == 422
    started = http.post(root + "/validations", json={**target, "cases": cases})
    assert started.status_code == 200, started.text
    job = started.json()
    execute = f"/api/extensions/validations/{job['id']}/execute"
    for payload in ({"cases": cases}, {"cases": cases, "runtime_confirmation": "0" * 64}):
        assert http.post(execute, json=payload).status_code == 403
    assert not audit.exists()
    confirmed = {"cases": cases, "runtime_confirmation": job["confirmation_digest"]}
    assert http.post(execute, json={**confirmed, "runtime_confirmation": True}).status_code == 422
    done = http.post(execute, json=confirmed)
    assert done.status_code == 200, done.text
    assert done.json()["result"]["status"] == "passed"
    assert done.json()["result"]["cases"][0]["artifacts"] == {"count": 1, "bytes": 7}
    assert "private.txt" not in done.text
    assert http.post(execute, json=confirmed).status_code == 409
    assert extensions.public_asset(actor[0].auth_scope, extensions.store.get_asset(actor[0].auth_scope, created["asset"]["id"]))["install"] is None
    history = root + "/validations?version_id=" + target["version_id"] + "&script=" + target["script"]
    monkeypatch.setenv("TC_STUDIO_SKILL_DOCKER_ENABLED", "false")
    result = http.get(history)
    assert result.status_code == 200 and not result.json()["records"][0]["matches_runtime"]
    assert result.json()["records"][0]["result"]["status"] == "passed"
    actor[0] = CurrentUser("alice", frozenset({"operator"}), {"iss": "other", "tenant_id": "a"})
    assert http.get(history).status_code == 404
    assert http.post(execute, json=confirmed).status_code == 404


def test_container_validation_api_operator_revocation_and_expiration_do_not_execute(client, tmp_path, monkeypatch):
    import json
    import time
    from test_extensions_script_runtime import fake_docker, profile

    http, actor, _manager, extensions = client
    monkeypatch.setenv("TC_STUDIO_SKILL_DOCKER_ENABLED", "true")
    monkeypatch.setenv("TC_STUDIO_SKILL_RUNTIME_PROFILES", json.dumps([profile()]))
    created = extensions.import_files(actor[0].auth_scope, [("SKILL.md", b"---\nname: synthetic\ndescription: API checks\n---\nRun\n"), ("scripts/run.sh", b"printf '1\\n'")])
    path = f"/api/extensions/skill-packages/{created['asset']['id']}/validations"
    payload = {"version_id": created["version"]["id"], "script": "scripts/run.sh", "cases": [{"name": "synthetic", "arguments": {}, "expected": 1}]}
    job = http.post(path, json=payload).json()
    audit = fake_docker(tmp_path, monkeypatch)
    http.app.dependency_overrides.pop(require_operator)
    actor[0] = CurrentUser("alice", frozenset(), actor[0].claims)
    assert http.post(path, json=payload).status_code == 403
    execute = f"/api/extensions/validations/{job['id']}/execute"
    assert http.post(execute, json={"cases": payload["cases"], "runtime_confirmation": job["confirmation_digest"]}).status_code == 403
    actor[0] = CurrentUser("alice", frozenset({"operator"}), actor[0].claims)
    with extensions.store.connection(write=True) as connection:
        connection.execute("UPDATE extension_jobs SET lease_until=? WHERE id=?", (time.time() - 1, job["id"]))
    assert http.post(execute, json={"cases": payload["cases"], "runtime_confirmation": job["confirmation_digest"]}).status_code == 409
    assert not audit.exists()


def test_validation_inflight_cancel_from_another_store_fences_results(client):
    from concurrent.futures import ThreadPoolExecutor
    import time

    http, actor, _manager, extensions = client
    created = review_package(http, code="def execute():\n    while True:\n        pass\n")
    cases = [{"name": "cancel", "arguments": {}, "expected": None}]
    begun = http.post(f"/api/extensions/skill-packages/{created['asset']['id']}/validations", json={
        "version_id": created["version"]["id"], "script": "scripts/run.py", "cases": cases,
    })
    assert begun.status_code == 200, begun.text
    job_id = begun.json()["id"]
    other = ExtensionStore(extensions.store.path)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(http.post, f"/api/extensions/validations/{job_id}/execute", json={"cases": cases})
        deadline = time.monotonic() + 10
        while other.get_job(actor[0].auth_scope, job_id)["state"] != "running":
            assert time.monotonic() < deadline and not future.done()
            time.sleep(0.02)
        other.cancel_job(actor[0].auth_scope, job_id)
        result = future.result(timeout=15)
    assert result.status_code == 200, result.text
    assert result.json()["state"] == "cancelled" and result.json()["result"] is None
    assert other.get_job(actor[0].auth_scope, job_id)["result"] is None


def test_legacy_review_and_validation_obey_public_bot_identity_and_contract(client):
    from core.extensions.skill_review import review_identity

    http, actor, manager, _extensions = client
    # The built-in BOT is public; each actor gets a separate script history.
    bot_id = "default_assistant"
    assert manager.get_bot(bot_id) is not None
    with review_identity(actor[0]):
        manager.save_script_skill(bot_id, "calc", "synthetic", "def execute(value):\n    return value + 1\n", {}, schema_format="description-map")
        saved = manager.save_script_skill(bot_id, "calc", "changed", "def execute(value):\n    return value + 2\n",
                                   {"type": "object", "required": ["value"], "properties": {"value": {"type": "integer"}}}, schema_format="json-schema-2020-12", expected_revision=1)
    root = f"/api/extensions/script-skills/bots/{bot_id}/calc"
    assert len(http.get(root + "/versions").json()["versions"]) == 2
    diff = http.get(root + "/versions/diff?before=1&after=2")
    assert diff.status_code == 200, diff.text
    assert diff.json()["contracts"][1]["schema_format"] == "json-schema-2020-12"
    cases = [{"name": "required", "arguments": {}, "expected": 2}]
    job = http.post(root + "/validations", json={"revision": saved.revision, "cases": cases})
    assert job.status_code == 200, job.text
    result = http.post(f"/api/extensions/validations/{job.json()['id']}/execute", json={"cases": cases})
    assert result.status_code == 200, result.text
    assert result.json()["result"]["cases"][0]["error_code"] == "invalid_arguments"
    actor[0] = CurrentUser("bob", frozenset({"admin"}), actor[0].claims)
    assert http.get(root + "/validations?revision=2").status_code == 404


@pytest.mark.parametrize("route,config", [
    ("sources", {"repository": "example/skills", "commit": "a" * 40, "subdirectory": "skills/sample", "license": "MIT"}),
    ("stdio-templates", {"image": "sha256:" + "a" * 64, "command": ["/usr/bin/python", "/app/server.py"]}),
])
def test_managed_templates_can_update_and_disable_with_admin_cas(client, route, config):
    http, actor, _manager, extensions = client
    body = {"name": "managed", "config": config}
    assert http.post(f"/api/extensions/{route}", json=body).status_code == 403
    actor[0] = CurrentUser("alice", frozenset({"admin"}), {"iss": "https://issuer.test", "tenant_id": "a"})
    # Create must not silently ignore a caller-supplied existing version either.
    assert http.post(f"/api/extensions/{route}", json={**body, "expected_version": 1}).status_code == 409
    saved = http.post(f"/api/extensions/{route}", json=body).json()
    connection = None
    if route == "stdio-templates":
        connection = extensions.save_mcp(actor[0].auth_scope, name="personal stdio", config={"transport": "stdio", "stdio_template_id": saved["id"]})
        extensions.mcp.asset(actor[0].auth_scope, connection["id"])
    update = {**body, "enabled": False, "expected_version": saved["version"]}
    assert http.put(f"/api/extensions/{route}/{saved['id']}", json={**body}).status_code == 409
    changed = http.put(f"/api/extensions/{route}/{saved['id']}", json=update)
    assert changed.status_code == 200 and not changed.json()["enabled"] and changed.json()["version"] == 2
    assert http.put(f"/api/extensions/{route}/{saved['id']}", json=update).status_code == 409
    actor[0] = CurrentUser("alice", frozenset({"operator"}), {"iss": "https://issuer.test", "tenant_id": "a"})
    assert http.put(f"/api/extensions/{route}/{saved['id']}", json={**update, "expected_version": 2}).status_code == 403
    if connection:
        with pytest.raises((ExtensionConflict, ValueError)):
            extensions.mcp.asset(actor[0].auth_scope, connection["id"])


def test_curated_source_changed_during_download_is_not_imported(client, monkeypatch):
    http, actor, _manager, extensions = client
    actor[0] = CurrentUser("alice", frozenset({"admin"}), {"iss": "https://issuer.test", "tenant_id": "a"})
    config = {"repository": "example/skills", "commit": "a" * 40, "subdirectory": "skills/sample", "license": "MIT"}
    source = http.post("/api/extensions/sources", json={"name": "source", "config": config}).json()

    async def changed_during_fetch(_source, **_kwargs):
        extensions.store.save_asset(actor[0].auth_scope, kind="source", name="source", config=config,
                                    visibility="shared", admin=True, asset_id=source["id"], expected_version=1, enabled=False)
        return b"never inspect or import this download", {}

    monkeypatch.setattr(api, "fetch_source", changed_during_fetch)
    response = http.post(f"/api/extensions/sources/{source['id']}/import")
    assert response.status_code == 409
    assert all(asset["kind"] != "skill" for asset in extensions.store.list_assets(actor[0].auth_scope))


def test_source_pin_upgrade_preserves_install_and_checks_current_target_before_network(client, monkeypatch):
    import io
    import zipfile
    http, actor, _manager, extensions = client
    actor[0] = CurrentUser("alice", frozenset({"admin"}), {"iss": "https://issuer.test", "tenant_id": "a"})
    source = http.post("/api/extensions/sources", json={"name": "signed packages", "config": {
        "provider": "archive", "url": "https://synthetic.example/report.zip", "sha256": "a" * 64, "license": "MIT",
    }}).json()
    existing = extensions.create_skill_package(actor[0].auth_scope, "---\nname: synthetic\ndescription: old\n---\nOld instructions\n")
    asset_id = existing["asset"]["id"]
    extensions.install(actor[0].auth_scope, asset_id, existing["version"]["id"], expected_generation=0)
    calls = []

    async def fetch(_source, **_kwargs):
        calls.append(True)
        data = io.BytesIO()
        with zipfile.ZipFile(data, "w") as archive:
            archive.writestr("SKILL.md", "---\nname: synthetic\ndescription: new\n---\nNew instructions\n")
        return data.getvalue(), {"type": "archive", "authentication": "ed25519", "license": "MIT"}

    monkeypatch.setattr(api, "fetch_source", fetch)
    path = f"/api/extensions/sources/{source['id']}/import"
    assert http.post(path + "?expected_source_version=9").status_code == 409
    assert http.post(path + f"?asset_id={asset_id}&expected_version=1").status_code == 409
    assert http.post(path + "?expected_version=2").status_code == 409
    assert not calls
    response = http.post(path + f"?expected_source_version=1&asset_id={asset_id}&expected_version=2")
    assert response.status_code == 200, response.text
    assert response.json()["version"]["manifest"]["source"]["source_asset_id"] == source["id"]
    assert len(extensions.store.list_versions(actor[0].auth_scope, asset_id)) == 2
    assert extensions.store.get_install(actor[0].auth_scope, asset_id)["version_id"] == existing["version"]["id"]
    assert len(calls) == 1
    for claims in [{"iss": "https://other.test", "tenant_id": "a"}, {"iss": "https://issuer.test", "tenant_id": "b"}]:
        actor[0] = CurrentUser("alice", frozenset({"operator"}), claims)
        assert http.post(path).status_code == 404
    assert len(calls) == 1


def test_source_revocation_at_publication_and_recovery_is_fenced_inside_transaction(client, monkeypatch):
    http, actor, _manager, extensions = client
    actor[0] = CurrentUser("alice", frozenset({"admin"}), {"iss": "https://issuer.test", "tenant_id": "a"})
    scope = actor[0].auth_scope
    config = {"provider": "gitlab", "repository": "group/repo", "commit": "a" * 40, "subdirectory": "synthetic", "license": "MIT"}
    source = http.post("/api/extensions/sources", json={"name": "GitLab", "config": config}).json()
    content = b"---\nname: synthetic\ndescription: source\n---\nInstructions\n"
    from core.extensions.bundles import inspect_files
    manifest, files = inspect_files([("SKILL.md", content)])
    manifest["source"] = {"source_asset_id": source["id"], "source_version": 1}
    target = extensions.store.save_asset(scope, kind="skill_package", name="synthetic", config={})
    digest = extensions.blobs.publish(files)
    job = extensions.store.create_job(scope, "import", {"digest": digest, "manifest": manifest, "expected_version": 1}, asset_id=target["id"])
    owner = extensions.store.claim_job(scope, job["id"])
    extensions.store.save_asset(scope, kind="source", name="GitLab", config=config, visibility="shared", admin=True,
                                asset_id=source["id"], expected_version=1, enabled=False)
    with pytest.raises(ExtensionConflict):
        extensions.store.publish_version(scope, target["id"], digest=digest, manifest=manifest,
                                          blob_uri="sha256:" + digest, expected_version=1, job=(job["id"], owner))
    assert not extensions.store.list_versions(scope, target["id"])
    with extensions.store.connection(write=True) as connection:
        connection.execute("UPDATE extension_jobs SET lease_until=0 WHERE id=?", (job["id"],))
    with pytest.raises(ExtensionConflict):
        extensions.recover_import(scope, job["id"])
    assert not extensions.store.list_versions(scope, target["id"])


def test_runtime_catalog_is_read_only_fails_closed_and_exposes_no_image_command_or_credentials(client, monkeypatch):
    import json
    http, _actor, _manager, _extensions = client
    monkeypatch.setenv("TC_STUDIO_SKILL_DOCKER_ENABLED", "true")
    monkeypatch.setenv("TC_STUDIO_SKILL_RUNTIME_PROFILES", json.dumps([{"id": "node", "label": "Node", "image": "sha256:" + "a" * 64,
                      "command": ["/usr/local/bin/node", "{script}"], "suffixes": [".js", ".mjs"]}]))
    response = http.get("/api/extensions/runtimes")
    assert response.status_code == 200 and response.headers["Cache-Control"] == "no-store"
    assert response.json()["profiles"][0]["suffixes"] == [".js", ".mjs"]
    assert "image" not in response.text and "command" not in response.text
    assert http.post("/api/extensions/runtimes", json={}).status_code == 405
    monkeypatch.setenv("TC_STUDIO_SKILL_RUNTIME_PROFILES", "invalid synthetic-private-configuration")
    response = http.get("/api/extensions/runtimes")
    assert response.status_code == 422 and "synthetic-private" not in response.text


def test_mcp_credentials_redacted_issuer_isolation_and_url_update(client):
    http, actor, _manager, extensions = client
    create = http.post("/api/extensions/mcp", json={"name": "remote", "config": {"url": "https://example.test/mcp", "auth_type": "bearer"}})
    assert create.status_code == 200, create.text
    saved = create.json()
    updated = http.put(f"/api/extensions/mcp/{saved['id']}/credentials", json={"expected_version": saved["version"], "values": {"token": "synthetic-credential"}})
    assert updated.status_code == 200, updated.text
    assert "synthetic-credential" not in http.get("/api/extensions").text
    assert updated.json()["credentials"] == {"token": {"configured": True}}
    actor[0] = CurrentUser("alice", frozenset({"admin"}), {"iss": "https://other.test", "tenant_id": "a"})
    assert http.get("/api/extensions").json()["assets"] == []
    assert http.get(f"/api/extensions/mcp/{saved['id']}/catalog").status_code == 404
    actor[0] = CurrentUser("alice", frozenset({"operator"}), {"iss": "https://issuer.test", "tenant_id": "a"})
    changed = http.put(f"/api/extensions/mcp/{saved['id']}", json={"name": "remote", "expected_version": updated.json()["version"], "config": {"url": "https://other.example.test/mcp", "auth_type": "bearer"}})
    assert changed.status_code == 200, changed.text
    assert extensions.vault.get(actor[0].auth_scope, saved["id"], "token") is None


def test_plaintext_in_public_config_and_unapproved_shared_template_rejected(client):
    http, _actor, _manager, _extensions = client
    for config in ({"url": "https://example.test", "token": "synthetic"}, {"url": "https://user:pass@example.test/mcp"}, {"url": "http://127.0.0.1:1"}):
        response = http.post("/api/extensions/mcp", json={"name": "bad", "config": config})
        assert response.status_code == 422
        assert "input_value" not in response.text and "errors.pydantic.dev" not in response.text
        if "token" in config:
            assert config["token"] not in response.text
    assert http.post("/api/extensions/mcp", json={"name": "shared", "visibility": "shared", "config": {"url": "https://example.test/mcp"}}).status_code == 403


def test_namespaced_tool_names_keep_exact_identity_in_management_routes(client, monkeypatch):
    from core.extensions.mcp_runtime import definition_digest

    http, actor, _manager, extensions = client
    saved = extensions.save_mcp(actor[0].auth_scope, name="remote", config={"url": "https://synthetic.example/mcp"})
    definition = {"name": "namespace/lookup", "inputSchema": {"type": "object"}}
    digest = definition_digest(definition)
    extensions.store.save_catalog(actor[0].auth_scope, saved["id"], {"tools": [definition]}, version=saved["version"], credential_version=0)
    policy = http.put(f"/api/extensions/mcp/{saved['id']}/tools/namespace%2Flookup/policy", json={"schema_digest": digest, "enabled": True, "risk": "read", "require_approval": False})
    assert policy.status_code == 200, policy.text
    async def call(scope, asset_id, name, arguments, **kwargs):
        assert name == definition["name"] and kwargs["expected_digest"] == digest
        return {"received_exact_name": True}
    monkeypatch.setattr(extensions.mcp, "call_tool", call)
    response = http.post(f"/api/extensions/mcp/{saved['id']}/tools/namespace%2Flookup/call", json={"schema_digest": digest, "arguments": {}})
    assert response.status_code == 200 and response.json()["received_exact_name"]


def test_standard_skill_inspection_install_binding_and_attachment(client):
    http, _actor, _manager, _extensions = client
    created = http.post("/api/extensions/skill-packages", json={"markdown": "---\nname: sample\ndescription: synthetic\n---\nUse only controlled tools.\n"})
    assert created.status_code == 200, created.text
    value = created.json()
    asset_id, version_id = value["asset"]["id"], value["version"]["id"]
    assert value["state"] == "inspected"
    assert value["asset"]["install"] is None
    assert http.get(f"/api/extensions/skill-packages/{asset_id}/resources").status_code == 404
    installed = http.post(f"/api/extensions/skill-packages/{asset_id}/install", json={"version_id": version_id, "expected_generation": 0})
    assert installed.status_code == 200, installed.text
    linked = http.put("/api/extensions/bots/default_assistant/bindings", json={"asset_ids": [asset_id]})
    assert linked.status_code == 200, linked.text
    assert http.get("/api/extensions/bots/default_assistant/bindings").json()["personal"] == [asset_id]
    assert "controlled" in http.get(f"/api/extensions/skill-packages/{asset_id}/resources").json()["text"]
    assert http.get(f"/api/extensions/skill-packages/{asset_id}/resources?path=../../config.json").status_code == 422
    response = http.get(f"/api/extensions/skill-packages/{asset_id}/download?path=SKILL.md")
    assert response.headers["content-disposition"].startswith("attachment")
    assert response.headers["x-content-type-options"] == "nosniff"
    assert http.post(f"/api/extensions/skill-packages/{asset_id}/install", json={"version_id": version_id, "expected_generation": 0}).status_code == 409


def test_legacy_skill_version_rollback_strong_contract_and_validation_semantics(tmp_path):
    manager = BotManager(data_dir=str(tmp_path / "data"))
    bot_id = "default_assistant"
    first = manager.save_script_skill(bot_id, "sample", "v1", "def execute(value):\n    return value\n", {"value": "description"})
    assert first.validation_status == "not_run" and first.integrity_status == "verified"
    schema = {"type": "object", "properties": {"value": {"type": "integer"}}, "required": ["value"], "additionalProperties": False}
    second = manager.save_script_skill(bot_id, "sample", "v2", "def execute(value):\n    return value + 1\n", schema,
                                schema_format="json-schema-2020-12", expected_revision=1)
    assert second.revision == 2
    runner = RunScriptSkillTool(bot_id, manager, TimClient())
    assert runner.forward("sample", {"value": "bad"})["error_code"] == "invalid_arguments"
    with pytest.raises(ExtensionConflict):
        manager.save_script_skill(bot_id, "sample", "stale", "def execute():\n    return 1\n", expected_revision=1)
    assert {item["revision"] for item in manager.list_script_skill_versions(bot_id, "sample")} == {1, 2}
    third = manager.rollback_script_skill(bot_id, "sample", 1, expected_revision=2)
    assert third.revision == 3 and third.code == first.code and third.schema_format == "description-map"


def test_schema_local_refs_only_and_recursive_patterns_cannot_hang():
    with pytest.raises(ValueError):
        validate_schema({"type": "object", "$defs": {"remote": {"$ref": "https://example.test/schema"}}}, "json-schema-2020-12")
    assert validate_arguments({"value": "description"}, "description-map", {"other": "anything"}) is None
    with pytest.raises(ValueError):
        validate_arguments({"type": "object", "properties": {"value": {"type": "string", "pattern": "^(a+)+$"}}}, "json-schema-2020-12", {"value": "a" * 80 + "!"})


@pytest.mark.asyncio
async def test_only_exact_oauth_callback_skips_login_and_access_logs_redact_query(monkeypatch):
    import core.auth as auth
    observed = []

    async def inner(scope, receive, send):
        observed.append(scope["query_string"])
        await send({"type": "http.response.start", "status": 204, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    def deny(_request):
        from fastapi import HTTPException
        raise HTTPException(401, "login required")

    monkeypatch.setattr(auth, "authenticate_request", deny)
    middleware = AuthenticationMiddleware(inner)
    messages = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        messages.append(message)

    def make_scope(path, method="GET"):
        return {"type": "http", "http_version": "1.1", "scheme": "http", "method": method, "path": path, "query_string": b"code=synthetic&state=synthetic-state", "headers": [], "server": ("localhost", 80), "client": ("127.0.0.1", 1)}

    scope = make_scope("/api/extensions/oauth/callback")
    await middleware(scope, receive, send)
    assert observed == [b"code=synthetic&state=synthetic-state"]
    assert scope["query_string"] == b""
    for path, method in (("/api/extensions/oauth/callback/", "GET"), ("/api/extensions/oauth/callback", "POST"), ("/api/extensions", "GET")):
        await middleware(make_scope(path, method), receive, send)
        assert messages[-2]["status"] == 401


def test_oauth_callback_requires_browser_binding_cookie(client, monkeypatch):
    from urllib.parse import parse_qs, urlsplit
    from core.extensions.oauth import AuthorizationRequired

    http, actor, _manager, extensions = client
    scope = actor[0].auth_scope
    asset = extensions.save_mcp(
        scope,
        name="oauth csrf test",
        config={"url": "https://mcp.example.com/mcp", "auth_type": "oauth"},
    )
    state_value = "s" * 32

    async def fake_discover(_scope, _asset_id, *, allow_authorization=False, binding_nonce=None, **_kwargs):
        assert allow_authorization is True
        assert binding_nonce
        import hashlib, json, time
        from core.extensions.store import scope_values

        payload = {
            "attempt": "a1",
            "code_verifier": "v1",
            "client_metadata": {"redirect_uris": ["http://localhost:8000/api/extensions/oauth/callback"]},
            "client_info": {"client_id": "cid"},
            "oauth_metadata": None,
            "protected_resource_metadata": None,
            "protocol_version": None,
            "auth_server_url": "https://auth.example.com",
            "binding_hash": hashlib.sha256(binding_nonce.encode()).hexdigest(),
        }
        key_id, ciphertext = extensions.vault.seal(scope, asset["id"], "oauth.state", json.dumps(payload))
        with extensions.store.connection(write=True) as conn:
            conn.execute(
                "INSERT INTO extension_oauth_states(state_hash,issuer,tenant_id,owner_subject,asset_id,asset_version,key_id,ciphertext,expires_at) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (hashlib.sha256(state_value.encode()).hexdigest(), *scope_values(scope), asset["id"], asset["version"], key_id, ciphertext, time.time() + 600),
            )
        raise AuthorizationRequired(authorization_url=f"https://auth.example.com/authorize?state={state_value}", attempt="a1")

    monkeypatch.setattr(extensions.mcp, "discover", fake_discover)
    auth_resp = http.post(f"/api/extensions/mcp/{asset['id']}/oauth/authorize")
    assert auth_resp.status_code == 200
    assert "tc_studio_oauth_bind" in auth_resp.cookies
    cookie_val = auth_resp.cookies["tc_studio_oauth_bind"]
    parsed_state = parse_qs(urlsplit(auth_resp.json()["authorization_url"]).query)["state"][0]

    # Victim / cross-browser request without matching cookie must fail and must NOT consume state.
    http.cookies.clear()
    csrf_resp = http.get(
        f"/api/extensions/oauth/callback?state={parsed_state}&code=victim-code",
        follow_redirects=False,
    )
    assert csrf_resp.status_code == 303
    assert csrf_resp.headers["location"].endswith("extension_oauth=failed")
    with extensions.store.connection() as conn:
        row = conn.execute("SELECT consumed_at FROM extension_oauth_states").fetchone()
        assert row["consumed_at"] is None

    # Legitimate browser with matching cookie reaches token exchange (mock complete_authorization).
    seen = {}

    async def fake_complete(_store, _vault, **kwargs):
        seen.update(kwargs)
        return asset["id"]

    monkeypatch.setattr(api, "complete_authorization", fake_complete)
    http.cookies.set("tc_studio_oauth_bind", cookie_val)
    try:
        ok_resp = http.get(
            f"/api/extensions/oauth/callback?state={parsed_state}&code=legit-code",
            follow_redirects=False,
        )
    finally:
        http.cookies.clear()
    assert ok_resp.status_code == 303
    assert ok_resp.headers["location"].endswith("extension_oauth=success")
    assert seen["binding_nonce"] == cookie_val
    assert seen["require_binding"] is True


def test_disabled_mcp_capability_blocks_direct_mcp_routes_and_zip_preflight_bounds(client):
    import struct
    from core.agent.capabilities import CAPABILITY_CATALOG, update_capability_policy
    from core.extensions.bundles import inspect_zip

    http, actor, manager, extensions = client
    scope = actor[0].auth_scope
    asset = extensions.save_mcp(scope, name="cap test", config={"url": "https://mcp.example.com/mcp"})

    # Disable mcp capability for the tenant.
    from core.runtime_context import runtime_auth_scope

    token = runtime_auth_scope.set(scope)
    try:
        update_capability_policy(
            manager,
            ["mcp"],
            expected_version=0,
            catalog_version=CAPABILITY_CATALOG.version,
        )
        assert http.post(f"/api/extensions/mcp/{asset['id']}/test").status_code == 403
        assert http.post(
            f"/api/extensions/mcp/{asset['id']}/tools/ping/call",
            json={"arguments": {}, "schema_digest": "d"},
        ).status_code == 403
        assert http.post(
            f"/api/extensions/mcp/{asset['id']}/read",
            json={"kind": "resource", "name": "res://a"},
        ).status_code == 403
        assert http.post(f"/api/extensions/mcp/{asset['id']}/oauth/authorize").status_code == 403
        assert http.post(
            "/api/extensions/mcp/installations",
            json={"name": "pkg", "package": {"ecosystem": "npm", "name": "demo", "version": "1.0.0"}},
        ).status_code == 403
    finally:
        runtime_auth_scope.reset(token)

    # ZIP central directory preflight rejects > 512 entries before ZipFile instantiation.
    eocd = struct.pack("<4s4H2IH", b"PK\x05\x06", 0, 0, 600, 600, 0, 0, 0)
    with pytest.raises(ValueError, match="512"):
        inspect_zip(eocd)
