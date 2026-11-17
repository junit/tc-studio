"""API-facing review reproductions with disposable identity/data only."""

import time

import pytest

from tests.test_extensions_api import client  # noqa: F401
from core.extensions import revocation
from core.extensions.admission import McpBusy
from core.extensions.retention import collect_records
from core.extensions.revocation import OAuthRevocations
from core.extensions.store import ExtensionConflict, encode
from core.extensions.validations import SkillValidations


def oauth_credentials(service, scope, asset_id, token):
    return service.vault.put(scope, asset_id, {
        "oauth.tokens": encode({"token": {"access_token": token}}),
        "oauth.discovery": encode({"oauth_metadata": {"issuer": "https://auth.invalid/", "authorization_endpoint": "https://auth.invalid/authorize",
            "token_endpoint": "https://auth.invalid/token", "revocation_endpoint": "https://auth.invalid/revoke", "response_types_supported": ["code"]}}),
    })


def test_old_revocation_can_be_retried_after_reauthorization(client, monkeypatch):
    http, actor, _manager, service = client
    scope = actor[0].auth_scope
    asset = service.save_mcp(scope, name="revocation retry", config={"url": "https://resource.invalid/mcp", "auth_type": "oauth"})
    oauth_credentials(service, scope, asset["id"], "old-synthetic-token")
    revocations = OAuthRevocations(service.store, service.vault)
    revocations.disconnect(scope, asset["id"], remote=True)
    current = oauth_credentials(service, scope, asset["id"], "new-synthetic-token")
    attempts = []

    async def run(self, identity, asset_id):
        attempts.append(service.vault.get(identity, asset_id, "oauth.tokens"))
        with service.store.connection(write=True) as sql:
            sql.execute("UPDATE extension_oauth_revocations SET state='succeeded',key_id='',ciphertext=X'' WHERE asset_id=?", (asset_id,))
        return self.status(identity, asset_id)

    monkeypatch.setattr(revocation.OAuthRevocations, "run", run)
    response = http.post(f"/api/extensions/mcp/{asset['id']}/oauth/revoke", json={"expected_version": current["version"]})
    assert response.status_code == 200, response.text
    assert len(attempts) == 2 and attempts[0] is not None and attempts[1] is None
    assert response.json()["disconnected"]


def test_busy_remote_revocation_returns_committed_local_result(client, monkeypatch):
    http, actor, _manager, service = client
    scope = actor[0].auth_scope
    asset = service.save_mcp(scope, name="busy revocation", config={"url": "https://resource.invalid/mcp", "auth_type": "oauth"})
    current = oauth_credentials(service, scope, asset["id"], "synthetic-token")

    async def run(*_args):
        raise McpBusy("capacity")

    monkeypatch.setattr(revocation.OAuthRevocations, "run", run)
    response = http.post(f"/api/extensions/mcp/{asset['id']}/oauth/revoke", json={"expected_version": current["version"]})
    assert response.status_code == 200, response.text
    assert response.json()["disconnected"]
    assert response.json()["remote_revocation"]["retry_available"]
    assert service.vault.get(scope, asset["id"], "oauth.tokens") is None


def test_removed_secret_header_cannot_leave_unreachable_ciphertext(client):
    http, actor, _manager, service = client
    scope = actor[0].auth_scope
    asset = service.save_mcp(scope, name="header cleanup", config={"url": "https://resource.invalid/mcp", "auth_type": "headers", "secret_header_names": ["X-Old", "X-Keep"]})
    saved = service.vault.put(scope, asset["id"], {"header.X-Old": "old-synthetic", "header.X-Keep": "keep-synthetic"})
    before = service.store.storage_usage(scope)["personal"]["metadata_bytes"]
    response = http.put(f"/api/extensions/mcp/{asset['id']}", json={"name": asset["name"], "expected_version": saved["version"],
        "config": {**asset["config"], "secret_header_names": ["X-Keep"]}})
    assert response.status_code == 200, response.text
    assert "header.X-Old" not in response.json()["credentials"]
    assert service.store.storage_usage(scope)["personal"]["metadata_bytes"] < before - 120000


def test_expired_validation_reservation_is_released_without_new_validation(client):
    _http, actor, _manager, service = client
    scope = actor[0].auth_scope
    asset = service.store.save_asset(scope, kind="skill_package", name="validation expiry", config={})
    target = {"kind": "skill_package", "asset_id": asset["id"], "version_id": "synthetic", "digest": "a" * 64,
              "script": "scripts/run.py", "code_digest": "b" * 64}
    job = SkillValidations(service.store).begin(scope, target, [{"name": "fixture", "arguments": {}, "expected": 1}])
    before = service.store.storage_usage(scope)["personal"]["metadata_bytes"]
    now = time.time() + 100
    result = collect_records(service.store, dry_run=False, limit=100, now=now, blob_cutoff=now)
    assert result["expired_validations"] == 1
    stored = service.store.get_job(scope, job["id"])
    assert stored["state"] == "failed" and stored["result"] is None
    assert service.store.storage_usage(scope)["personal"]["metadata_bytes"] < before - 32000


def test_job_endpoints_and_import_response_expose_only_public_views(client):
    http, actor, _manager, service = client
    scope = actor[0].auth_scope
    created = http.post("/api/extensions/skill-packages", json={"markdown": "---\nname: public-view\ndescription: fixture\n---\nRead only.\n"}).json()
    assert "blob_uri" not in created["version"]
    forbidden = {"issuer", "tenant_id", "owner_subject", "lease_id", "lease_until", "payload", "reservation", "blob_uri"}
    view = http.get("/api/extensions/jobs/" + created["job_id"])
    assert view.status_code == 200 and not forbidden.intersection(view.json())
    version = created["version"]
    pending = service.store.create_job(scope, "import", {"digest": version["digest"], "manifest": version["manifest"],
        "expected_version": created["asset"]["version"]}, asset_id=created["asset"]["id"])
    resumed = http.post(f"/api/extensions/jobs/{pending['id']}/resume")
    assert resumed.status_code == 200 and not forbidden.intersection(resumed.json())


def test_terminal_job_cancel_preserves_outcome_timestamp(client):
    _http, actor, _manager, service = client
    scope = actor[0].auth_scope
    job = service.store.create_job(scope, "import", {})
    lease = service.store.claim_job(scope, job["id"])
    service.store.finish_job(scope, job["id"], lease, result={"ok": True})
    before = service.store.get_job(scope, job["id"])
    service.store.cancel_job(scope, job["id"])
    assert service.store.get_job(scope, job["id"]) == before


@pytest.mark.parametrize("stage", ["publish", "job"])
def test_failed_new_import_does_not_strand_unpublished_asset(client, monkeypatch, stage):
    _http, actor, _manager, service = client

    def failure(*_args, **_kwargs):
        raise OSError("synthetic write failure")

    target, name = (service.blobs, "publish") if stage == "publish" else (service.store, "create_job")
    with monkeypatch.context() as patch:
        patch.setattr(target, name, failure)
        with pytest.raises(OSError):
            service.create_skill_package(actor[0].auth_scope, "---\nname: retry-import\ndescription: fixture\n---\nRead.\n")
    assert service.store.list_assets(actor[0].auth_scope) == []
    assert service.create_skill_package(actor[0].auth_scope, "---\nname: retry-import\ndescription: fixture\n---\nRead.\n")["version"]


def test_skill_versions_update_description_without_empty_revisions_and_archive_safely(client):
    _http, actor, _manager, service = client
    scope = actor[0].auth_scope
    first = service.import_files(scope, [("SKILL.md", b"---\nname: lifecycle\ndescription: old\n---\nold\n")])
    second_files = [("SKILL.md", b"---\nname: lifecycle\ndescription: new\n---\nnew\n")]
    second = service.import_files(scope, second_files, asset_id=first["asset"]["id"],
                                  expected_version=first["asset"]["version"])
    asset = service.store.get_asset(scope, first["asset"]["id"])
    assert asset["config"]["description"] == "new"
    assert asset["version"] == first["asset"]["version"] + 1

    replay = service.import_files(scope, second_files, asset_id=asset["id"], expected_version=asset["version"])
    assert replay["version"]["id"] == second["version"]["id"]
    assert service.store.get_asset(scope, asset["id"])["version"] == asset["version"]

    service.install(scope, asset["id"], first["version"]["id"], expected_generation=0)
    with pytest.raises(ExtensionConflict):
        service.store.archive_version(scope, asset["id"], first["version"]["id"])
    service.store.uninstall(scope, asset["id"], expected_generation=1)
    archived = service.store.archive_version(scope, asset["id"], first["version"]["id"])
    assert archived["version_id"] == first["version"]["id"]
    with pytest.raises(ExtensionConflict):
        service.store.archive_version(scope, asset["id"], second["version"]["id"])


def test_recovering_old_digest_cannot_bypass_current_version(client):
    _http, actor, _manager, service = client
    scope = actor[0].auth_scope
    first = service.create_skill_package(scope, "---\nname: recovery-cas\ndescription: old\n---\nold\n")
    pending = service.store.create_job(scope, "import", {
        "digest": first["version"]["digest"], "manifest": first["version"]["manifest"],
        "expected_version": first["asset"]["version"],
    }, asset_id=first["asset"]["id"])
    service.import_files(scope, [("SKILL.md", b"---\nname: recovery-cas\ndescription: new\n---\nnew\n")],
                         asset_id=first["asset"]["id"], expected_version=first["asset"]["version"])
    with pytest.raises(ExtensionConflict, match="技能版本"):
        service.recover_import(scope, pending["id"])


def test_recovering_exact_publication_receipt_finishes_without_republishing(client):
    _http, actor, _manager, service = client
    scope = actor[0].auth_scope
    first = service.create_skill_package(scope, "---\nname: recovery-receipt\ndescription: old\n---\nold\n")
    from core.extensions.bundles import inspect_files
    manifest, files = inspect_files([("SKILL.md", b"---\nname: recovery-receipt\ndescription: new\n---\nnew\n")])
    digest = service.blobs.publish(files)
    pending = service.store.create_job(scope, "import", {
        "digest": digest, "manifest": manifest, "expected_version": first["asset"]["version"],
    }, asset_id=first["asset"]["id"])
    lease = service.store.claim_job(scope, pending["id"])
    published = service.store.publish_version(scope, first["asset"]["id"], digest=digest, manifest=manifest,
        blob_uri="sha256:" + digest, expected_version=first["asset"]["version"], job=(pending["id"], lease))
    version_before = service.store.get_asset(scope, first["asset"]["id"])["version"]
    with service.store.connection(write=True) as sql:
        sql.execute("UPDATE extension_jobs SET lease_until=1 WHERE id=?", (pending["id"],))
    recovered = service.recover_import(scope, pending["id"])
    assert recovered["state"] == "succeeded" and recovered["result"]["version_id"] == published["id"]
    assert service.store.get_asset(scope, first["asset"]["id"])["version"] == version_before


def test_http_connection_rejects_unused_stdio_references_and_oversized_upload_is_413(client):
    http, _actor, _manager, _service = client
    for extra in ({"stdio_template_id": "missing"}, {"stdio_template_version": 1}):
        response = http.post("/api/extensions/mcp", json={"name": "invalid-http", "config": {"url": "https://fixture.invalid/mcp", **extra}})
        assert response.status_code == 422
    response = http.post("/api/extensions/skill-packages/import-files", files={"files": ("large", b"x" * (4 * 1024 * 1024 + 1))})
    assert response.status_code == 413


def test_version_capacity_can_be_released_without_deleting_current_or_pinned_version(client):
    http, actor, _manager, service = client
    scope = actor[0].auth_scope
    asset = service.store.save_asset(scope, kind="skill_package", name="version-capacity", config={})
    versions = []
    for index in range(100):
        current = service.store.get_asset(scope, asset["id"])
        versions.append(service.store.publish_version(scope, asset["id"], digest=f"{index:064x}",
            manifest={"description": f"version {index}"}, blob_uri="sha256:" + f"{index:064x}", expected_version=current["version"]))
    current = service.store.get_asset(scope, asset["id"])
    with pytest.raises(ValueError, match="100"):
        service.store.publish_version(scope, asset["id"], digest="f" * 64, manifest={}, blob_uri="sha256:" + "f" * 64,
                                      expected_version=current["version"])
    from core.extensions.package_pins import PackageRunPin
    pin = PackageRunPin(service.store, scope, {asset["id"]: {"version_id": versions[0]["id"]}})
    service.store.replace_bindings(scope, "fixed-agent-run", [asset["id"]])
    assert http.delete(f"/api/extensions/skill-packages/{asset['id']}/versions/{versions[0]['id']}").status_code == 409
    pin.close()
    # The binding may remain; only the exact running version is pinned.
    assert http.delete(f"/api/extensions/skill-packages/{asset['id']}/versions/{versions[0]['id']}").status_code == 200
    assert http.delete(f"/api/extensions/skill-packages/{asset['id']}/versions/{versions[-1]['id']}").status_code == 409
    service.store.publish_version(scope, asset["id"], digest="f" * 64, manifest={}, blob_uri="sha256:" + "f" * 64,
                                  expected_version=current["version"])
    assert len(service.store.list_versions(scope, asset["id"])) == 100


def test_validation_history_hashes_each_profile_once_and_keeps_expiry_state_after_gc(client, monkeypatch):
    import core.extensions.validations as module
    _http, actor, _manager, service = client
    scope = actor[0].auth_scope
    asset = service.store.save_asset(scope, kind="skill_package", name="history-runtime", config={})
    target = {"kind": "skill_package", "asset_id": asset["id"], "version_id": "fixture-version", "script": "scripts/run.py"}
    validations = SkillValidations(service.store)
    for _index in range(3):
        job = validations.begin(scope, target, [{"name": "history", "arguments": {}, "expected": 1}])
        with service.store.connection(write=True) as sql:
            sql.execute("UPDATE extension_jobs SET lease_until=1 WHERE id=?", (job["id"],))
    calls = []
    original = module.runtime_for
    monkeypatch.setattr(module, "runtime_for", lambda value: calls.append(value) or original(value))
    assert len(validations.history(scope, target)["records"]) == 3
    assert len(calls) == 1
    def history_state():
        return next(item["state"] for item in service.store.list_history(scope)["records"] if item["id"] == "j:" + job["id"])
    assert history_state() == "interrupted"
    collect_records(service.store, dry_run=False, limit=100, now=time.time(), blob_cutoff=time.time())
    assert history_state() == "interrupted"


def test_reading_empty_history_never_imports_unreviewed_demo_records(tmp_path, monkeypatch):
    import app as module
    from core.auth import CurrentUser

    (tmp_path / "withdraw_results.json").write_text('[{"status":"OK","err_code":0}]')
    saved = []
    monkeypatch.setattr(module, "BASE_DIR", str(tmp_path))
    monkeypatch.setattr(module, "load_history", lambda: [])
    monkeypatch.setattr(module, "save_history_item", saved.append, raising=False)
    result = module.get_history_list(CurrentUser("fixture-admin", frozenset({"admin"})))
    assert result["data"] == []
    assert saved == []
