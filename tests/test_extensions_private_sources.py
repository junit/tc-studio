import hashlib
import io
import zipfile

import httpx2
import pytest

from core.auth import CurrentUser
from core.extensions.source_access import source_snapshot
from core.extensions.sources import ArchiveSource, GitLabSource, SkillSource, fetch_source
from core.extensions.store import ExtensionConflict, ExtensionPermissionError
from tests.test_extensions_api import client as api_client

client = api_client


def package():
    content = b"---\nname: synthetic\ndescription: private source\nlicense: MIT\n---\nInstructions\n"
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        # The pinned archive and HTTP response are built separately. Keep ZIP
        # metadata fixed so crossing a two-second timestamp boundary is harmless.
        archive.writestr(zipfile.ZipInfo("synthetic/SKILL.md"), content)
    return out.getvalue()


def setup_source(client):
    http, actor, _manager, extensions = client
    original = actor[0]
    actor[0] = CurrentUser(original.subject, frozenset({"admin", "operator"}), original.claims)
    config = {"provider": "archive", "url": "https://synthetic.example/private.zip", "sha256": hashlib.sha256(package()).hexdigest(), "license": "MIT", "auth_type": "token"}
    template = http.post("/api/extensions/sources", json={"name": "private", "config": config}).json()
    actor[0] = original
    personal = http.post(f"/api/extensions/sources/{template['id']}/clone", json={"name": "my private", "expected_version": template["version"]}).json()
    assert personal["visibility"] == "personal" and personal["owned"]
    return template, personal


def save_token(http, personal, value="synthetic-private-token"):
    response = http.put(f"/api/extensions/sources/{personal['id']}/credentials", json={"expected_version": personal["version"], "values": {"source.token": value}})
    assert response.status_code == 200, response.text
    assert value is None or value not in response.text
    return response.json()


def test_personal_source_credentials_are_encrypted_scope_bound_and_never_in_shared_config(client):
    http, actor, _manager, extensions = client
    template, personal = setup_source(client)
    updated = save_token(http, personal)
    assert updated["version"] == 2 and updated["credentials"] == {"source.token": {"configured": True}}
    listing = http.get("/api/extensions")
    assert listing.headers["Cache-Control"] == "no-store" and "synthetic-private-token" not in listing.text
    assert extensions.vault.get(actor[0].auth_scope, personal["id"], "source.token") == "synthetic-private-token"
    with extensions.store.connection() as connection:
        row = connection.execute("SELECT ciphertext FROM extension_secrets WHERE asset_id=?", (personal["id"],)).fetchone()
        assert b"synthetic-private-token" not in bytes(row[0])
    original = actor[0]
    for subject, claims in [("bob", original.claims), (original.subject, {**original.claims, "tenant_id": "b"}), (original.subject, {**original.claims, "iss": "https://other.test"})]:
        actor[0] = CurrentUser(subject, frozenset({"admin"}), claims)
        assert http.put(f"/api/extensions/sources/{personal['id']}/credentials", json={"expected_version": 2, "values": {"source.token": None}}).status_code == 404
        assert personal["id"] not in http.get("/api/extensions").text
        assert http.post(f"/api/extensions/sources/{personal['id']}/import").status_code == 404
    actor[0] = original
    assert http.put(f"/api/extensions/sources/{template['id']}/credentials", json={"expected_version": 1, "values": {"source.token": "synthetic"}}).status_code == 403


@pytest.mark.parametrize("value", ["", "contains space", "line\nbreak", "\x00", "中文", "a" * 8193])
def test_private_source_rejects_invalid_header_tokens_without_saving(client, value):
    http, actor, _manager, extensions = client
    _template, personal = setup_source(client)
    response = http.put(f"/api/extensions/sources/{personal['id']}/credentials", json={"expected_version": 1, "values": {"source.token": value}})
    assert response.status_code == 422 and extensions.vault.metadata(extensions.store, actor[0].auth_scope, personal["id"]) == {}


def test_private_source_clone_cas_cannot_rebind_or_send_before_authorization(client, monkeypatch):
    http, actor, _manager, extensions = client
    template, personal = setup_source(client)
    calls = []
    monkeypatch.setattr("core.extensions.sources.GuardedTransport", lambda *a, **k: calls.append(True))
    assert http.post(f"/api/extensions/sources/{template['id']}/clone", json={"name": "wrong", "expected_version": 99}).status_code == 409
    assert http.post(f"/api/extensions/sources/{template['id']}/import").status_code == 403
    assert http.post(f"/api/extensions/sources/{personal['id']}/import").status_code == 403
    changed = {**personal["config"], "url": "https://other.example/private.zip"}
    assert http.put(f"/api/extensions/sources/{personal['id']}", json={"name": "my private", "config": changed, "expected_version": 1}).status_code == 403
    assert not calls
    second = extensions.store.save_asset(actor[0].auth_scope, kind="source", name="other", config={**template["config"], "url": "https://other.example/private.zip"}, visibility="shared", admin=True)
    switched = {**second["config"], "template_id": second["id"], "template_version": second["version"]}
    assert http.put(f"/api/extensions/sources/{personal['id']}", json={"name": "my private", "config": switched, "expected_version": 1}).status_code == 403
    assert extensions.store.get_asset(actor[0].auth_scope, personal["id"])["config"] == personal["config"]


@pytest.mark.parametrize("change", ["token", "template", "personal", "delete"])
def test_private_source_revocation_during_fetch_discards_response_and_prevents_install(client, monkeypatch, change):
    http, actor, _manager, extensions = client
    template, personal = setup_source(client)
    personal = save_token(http, personal)
    requests = []

    async def handle(request):
        requests.append(request)
        assert request.headers["Authorization"] == "Bearer synthetic-private-token"
        scope = actor[0].auth_scope
        if change == "token":
            extensions.vault.put(scope, personal["id"], {"source.token": None}, expected_version=personal["version"])
        elif change == "delete":
            extensions.store.delete_asset(scope, personal["id"], expected_version=personal["version"])
        else:
            source = template if change == "template" else personal
            extensions.store.save_asset(scope, kind="source", name=source["name"], config=source["config"], visibility=source["visibility"], admin=True,
                                        enabled=False, asset_id=source["id"], expected_version=source["version"])
        return httpx2.Response(200, content=package())

    monkeypatch.setattr("core.extensions.sources.GuardedTransport", lambda *a, **k: httpx2.MockTransport(handle))
    response = http.post(f"/api/extensions/sources/{personal['id']}/import?expected_source_version={personal['version']}")
    assert response.status_code in {404, 409} and len(requests) == 1
    assert not extensions.store.list_assets(actor[0].auth_scope, "skill")
    with extensions.store.connection() as connection:
        assert connection.execute("SELECT count(*) FROM extension_leases WHERE purpose='skill-download'").fetchone()[0] == 0


def test_private_source_publish_and_recovery_recheck_template_under_transaction(client):
    from core.extensions.bundles import inspect_zip
    http, actor, _manager, extensions = client
    template, personal = setup_source(client)
    personal = save_token(http, personal)
    scope = actor[0].auth_scope
    manifest, files = inspect_zip(package())
    manifest["source"] = {"source_asset_id": personal["id"], "source_version": personal["version"]}
    target = extensions.store.save_asset(scope, kind="skill_package", name="synthetic", config={})
    digest = extensions.blobs.publish(files)
    job = extensions.store.create_job(scope, "import", {"manifest": manifest, "digest": digest, "expected_version": 1}, asset_id=target["id"])
    owner = extensions.store.claim_job(scope, job["id"])
    extensions.store.save_asset(scope, kind="source", name=template["name"], config=template["config"], visibility="shared", admin=True, enabled=False,
                                asset_id=template["id"], expected_version=1)
    with pytest.raises(ExtensionConflict):
        extensions.store.publish_version(scope, target["id"], digest=digest, blob_uri="sha256:" + digest, manifest=manifest, expected_version=1, job=(job["id"], owner))
    with extensions.store.connection(write=True) as connection:
        connection.execute("UPDATE extension_jobs SET lease_until=0 WHERE id=?", (job["id"],))
    with pytest.raises(ExtensionConflict):
        extensions.recover_import(scope, job["id"])
    assert not extensions.store.list_versions(scope, target["id"])
    # A revoked template must not trap users' credentials in storage.
    assert save_token(http, personal, None)["credentials"] == {}


def test_private_source_success_preserves_private_metadata_and_explicit_install(client, monkeypatch):
    http, actor, _manager, extensions = client
    _template, personal = setup_source(client)
    personal = save_token(http, personal)
    seen = []
    async def handle(request):
        seen.append(request)
        assert request.headers["Authorization"] == "Bearer synthetic-private-token"
        return httpx2.Response(200, content=package())
    monkeypatch.setattr("core.extensions.sources.GuardedTransport", lambda *a, **k: httpx2.MockTransport(handle))
    response = http.post(f"/api/extensions/sources/{personal['id']}/import?expected_source_version={personal['version']}")
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["asset"]["install"] is None and result["asset"]["owned"]
    assert result["version"]["manifest"]["source"]["source_asset_id"] == personal["id"]
    assert "synthetic-private-token" not in response.text and len(seen) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["github", "gitlab", "archive"])
async def test_private_adapter_headers_are_provider_specific_and_redirects_never_leak(monkeypatch, provider):
    source_token = "synthetic-token"
    source = {"github": lambda: SkillSource(repository="org/repo", commit="a" * 40, subdirectory="synthetic", license="MIT", auth_type="token"),
              "gitlab": lambda: GitLabSource(repository="org/repo", commit="a" * 40, subdirectory="synthetic", license="MIT", auth_type="token"),
              "archive": lambda: ArchiveSource(url="https://synthetic.example/private.zip", sha256="a" * 64, license="MIT", auth_type="token")}[provider]()
    requests = []
    async def handle(request):
        requests.append(request)
        assert request.headers.get("PRIVATE-TOKEN") == (source_token if provider == "gitlab" else None)
        assert request.headers.get("Authorization") == (None if provider == "gitlab" else "Bearer " + source_token)
        return httpx2.Response(302, headers={"Location": "https://attacker.invalid/steal"})
    monkeypatch.setattr("core.extensions.sources.GuardedTransport", lambda *a, **k: httpx2.MockTransport(handle))
    with pytest.raises(ValueError):
        await fetch_source(source, token=source_token)
    assert len(requests) == 1 and requests[0].url.host != "attacker.invalid"


def test_source_snapshot_catches_rotation_between_asset_and_vault_read(client, monkeypatch):
    http, actor, _manager, extensions = client
    _template, personal = setup_source(client)
    personal = save_token(http, personal)
    original = extensions.vault.get
    def rotated(scope, asset_id, field):
        value = original(scope, asset_id, field)
        extensions.vault.put(scope, asset_id, {field: None}, expected_version=personal["version"])
        return value
    monkeypatch.setattr(extensions.vault, "get", rotated)
    with pytest.raises(ExtensionConflict):
        source_snapshot(extensions, actor[0].auth_scope, personal["id"])
    with pytest.raises(ExtensionPermissionError):
        extensions.store.save_asset(actor[0].auth_scope, kind="source", name="unmanaged", config={k: v for k, v in personal["config"].items() if k not in {"template_id", "template_version"}})
