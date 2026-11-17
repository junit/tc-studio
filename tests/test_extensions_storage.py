import hashlib
import io
import multiprocessing
import time
import zipfile

import pytest

from core.extensions.bundles import BundleStore, inspect_zip, parse_skill
from core.extensions.secrets import SecretConfigurationError, SecretVault
from core.extensions.store import ExtensionConflict, ExtensionNotFound, ExtensionPermissionError, ExtensionStore, encode
from core.runtime_context import AuthScope


@pytest.fixture
def store(tmp_path):
    return ExtensionStore(str(tmp_path / "extensions.db"))


@pytest.fixture
def scope():
    return AuthScope("https://issuer.test", "tenant-a", "alice")


def asset(store, scope, **kwargs):
    return store.save_asset(scope, kind="mcp", name="synthetic", config={}, **kwargs)


def test_full_identity_and_shared_mutation_boundaries(store, scope):
    private = asset(store, scope)
    for other in (AuthScope(scope.issuer, scope.tenant_id, "bob"), AuthScope("other", scope.tenant_id, scope.subject), AuthScope(scope.issuer, "other", scope.subject)):
        assert store.list_assets(other) == []
        with pytest.raises(ExtensionNotFound):
            store.get_asset(other, private["id"])
    with pytest.raises(ExtensionPermissionError):
        asset(store, scope, visibility="shared")
    shared = asset(store, scope, visibility="shared", admin=True)
    bob = AuthScope(scope.issuer, scope.tenant_id, "bob")
    assert store.get_asset(bob, shared["id"])["owner_subject"] == ""
    with pytest.raises(ExtensionPermissionError):
        store.delete_asset(bob, shared["id"], expected_version=1)
    with pytest.raises(ExtensionNotFound):
        store.delete_asset(bob, private["id"], expected_version=1, admin=True)


def test_optimistic_version_and_catalog_fencing(store, scope):
    saved = asset(store, scope)
    store.save_catalog(scope, saved["id"], {"tools": []}, version=1, credential_version=0)
    store.save_asset(scope, kind="mcp", name="synthetic", config={"changed": True}, asset_id=saved["id"], expected_version=1)
    assert store.get_catalog(scope, saved["id"])["stale"]
    with pytest.raises(ExtensionConflict):
        store.save_catalog(scope, saved["id"], {"tools": []}, version=1, credential_version=0)
    with pytest.raises(ExtensionConflict):
        store.save_asset(scope, kind="mcp", name="synthetic", config={}, asset_id=saved["id"], expected_version=1)


def _compete_lease(path, identity, ready, go, result):
    competing = ExtensionStore(path)
    ready.put(True)
    go.wait(10)
    result.put(competing.acquire_lease(AuthScope(*identity), "connection", "refresh"))


def test_two_processes_have_one_refresh_owner_and_generation_fence(store, scope):
    context = multiprocessing.get_context("spawn")
    ready, result, go = context.Queue(), context.Queue(), context.Event()
    children = [context.Process(target=_compete_lease, args=(store.path, (scope.issuer, scope.tenant_id, scope.subject), ready, go, result)) for _ in range(2)]
    for child in children:
        child.start()
    try:
        for _ in children:
            assert ready.get(timeout=20)
        go.set()
        leases = [result.get(timeout=20) for _ in children]
        assert sum(item is not None for item in leases) == 1
        owner = next(item for item in leases if item)
        assert store.release_lease(scope, "connection", "refresh", owner["lease_id"])
        successor = store.acquire_lease(scope, "connection", "refresh")
        assert successor["generation"] > owner["generation"]
        assert not store.renew_lease(scope, "connection", "refresh", owner["lease_id"])
    finally:
        for child in children:
            child.join(10)
            if child.is_alive():
                child.kill()
                child.join()
            assert child.exitcode == 0


def test_authenticated_secrets_identity_binding_and_rotation(store, scope):
    saved = asset(store, scope)
    old = SecretVault(store, key=b"a" * 32)
    updated = old.put(scope, saved["id"], {"token": "synthetic-sensitive-token"}, expected_version=1)
    assert updated["credential_version"] == 1 and updated["version"] == 2
    assert old.metadata(store, scope, saved["id"]) == {"token": {"configured": True}}
    with store.connection() as connection:
        row = connection.execute("SELECT key_id,ciphertext FROM extension_secrets").fetchone()
        assert b"synthetic-sensitive-token" not in row["ciphertext"]
        for new_scope, new_asset, new_field in (
            (AuthScope("other", scope.tenant_id, scope.subject), saved["id"], "token"),
            (scope, "other", "token"), (scope, saved["id"], "client_secret"),
        ):
            with pytest.raises(SecretConfigurationError):
                old.unseal(new_scope, new_asset, new_field, row["key_id"], row["ciphertext"])
    current = SecretVault(store, key=b"b" * 32, previous_keys=[b"a" * 32])
    assert current.get(scope, saved["id"], "token") == "synthetic-sensitive-token"
    assert current.rotate(scope, saved["id"]) == 1
    assert SecretVault(store, key=b"b" * 32).get(scope, saved["id"], "token") == "synthetic-sensitive-token"
    with pytest.raises(SecretConfigurationError):
        old.get(scope, saved["id"], "token")
    with pytest.raises(SecretConfigurationError):
        SecretVault(store)


def test_secret_omission_delete_shared_and_stale_refresh(store, scope):
    saved = asset(store, scope)
    vault = SecretVault(store, key=b"a" * 32)
    vault.put(scope, saved["id"], {"token": "a", "api_key": "b"})
    vault.put(scope, saved["id"], {"token": None})
    assert vault.get(scope, saved["id"], "token") is None
    assert vault.get(scope, saved["id"], "api_key") == "b"
    lease = store.acquire_lease(scope, saved["id"], "refresh")
    store.release_lease(scope, saved["id"], "refresh", lease["lease_id"])
    with pytest.raises(ExtensionConflict):
        vault.put(scope, saved["id"], {"token": "stale"}, lease=("refresh", lease["lease_id"]))
    assert vault.get(scope, saved["id"], "token") is None
    shared = asset(store, scope, visibility="shared", admin=True)
    with pytest.raises(ExtensionPermissionError):
        vault.put(scope, shared["id"], {"token": "no"})


def package(files=None):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, value in (files or {"example/SKILL.md": b"---\nname: example\ndescription: synthetic skill\n---\nUse the controlled Python tools.\n"}).items():
            archive.writestr(name, value)
    return out.getvalue()


@pytest.mark.parametrize("name", ["../outside", "/outside", "a/../../outside", "a\\outside", "C:/outside"])
def test_archive_traversal_is_rejected(name):
    with pytest.raises(ValueError):
        inspect_zip(package({name: b"bad"}))


def test_archive_links_collisions_bombs_and_frontmatter():
    for files in ({"SKILL.md": b"bad"}, {"a": b"x" * (1024 * 1024)}, {"SKILL.md": b"x", "skill.md": b"y"}):
        with pytest.raises(ValueError):
            inspect_zip(package(files))
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        link = zipfile.ZipInfo("link")
        link.create_system = 3
        link.external_attr = (0o120777 << 16)
        archive.writestr(link, "../../outside")
    with pytest.raises(ValueError):
        inspect_zip(out.getvalue())
    for header in ("name: example\nname: duplicate\ndescription: a", "name: &x example\ndescription: *x", "name: Upper\ndescription: a"):
        with pytest.raises(ValueError):
            parse_skill(("---\n" + header + "\n---\ninstructions").encode())


def test_immutable_publication_install_rollback_and_resource_integrity(store, scope, tmp_path):
    manifest, files = inspect_zip(package())
    blobs = BundleStore(tmp_path / "blobs")
    digest = blobs.publish(files)
    assert blobs.publish(files) == digest
    saved = store.save_asset(scope, kind="skill_package", name="example", config={})
    version = store.publish_version(scope, saved["id"], digest=digest, manifest=manifest, blob_uri=f"sha256:{digest}", expected_version=1)
    install = store.install_version(scope, saved["id"], version["id"], expected_generation=0)
    assert blobs.read(digest, manifest, "SKILL.md") == files["SKILL.md"]
    assert install["generation"] == 1
    with pytest.raises(ExtensionConflict):
        store.install_version(scope, saved["id"], version["id"], expected_generation=0)
    store.replace_bindings(scope, "public-bot", [saved["id"]])
    bob = AuthScope(scope.issuer, scope.tenant_id, "bob")
    assert store.list_bindings(bob, "public-bot") == []
    (blobs.root / digest / "SKILL.md").write_bytes(b"tampered")
    with pytest.raises(ValueError):
        blobs.read(digest, manifest, "SKILL.md")
    store.uninstall(scope, saved["id"], expected_generation=1)
    assert store.list_bindings(scope, "public-bot") == []


def test_job_crash_reclaim_stale_result_and_cancellation(store, scope):
    job = store.create_job(scope, "install", {})
    lease = store.claim_job(scope, job["id"])
    assert store.claim_job(scope, job["id"]) is None
    with store.connection(write=True) as connection:
        connection.execute("UPDATE extension_jobs SET lease_until=? WHERE id=?", (time.time() - 10, job["id"]))
    successor = store.claim_job(scope, job["id"])
    with pytest.raises(ExtensionConflict):
        store.finish_job(scope, job["id"], lease)
    store.cancel_job(scope, job["id"])
    store.finish_job(scope, job["id"], successor)
    assert store.get_job(scope, job["id"])["state"] == "cancelled"


def test_tool_definition_change_does_not_preserve_authorization(store, scope):
    saved = asset(store, scope)
    tool = {"name": "synthetic.write", "inputSchema": {"type": "object"}}
    digest = hashlib.sha256(encode(tool).encode()).hexdigest()
    store.save_catalog(scope, saved["id"], {"tools": [tool]}, version=1, credential_version=0)
    with pytest.raises(ValueError):
        store.set_tool_policy(scope, saved["id"], tool["name"], schema_digest=digest, enabled=True, require_approval=False, risk="write")
    store.set_tool_policy(scope, saved["id"], tool["name"], schema_digest=digest, enabled=True, require_approval=True, risk="write")
    changed = {**tool, "description": "new behavior"}
    store.save_catalog(scope, saved["id"], {"tools": [changed]}, version=1, credential_version=0)
    with pytest.raises(ExtensionConflict):
        store.set_tool_policy(scope, saved["id"], tool["name"], schema_digest=digest, enabled=True, require_approval=True, risk="write")
