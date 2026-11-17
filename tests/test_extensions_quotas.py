import base64
from dataclasses import replace
import io
import multiprocessing
import os
import time
import zipfile

import pytest

from core.extensions.bundles import BundleStore, inspect_zip
from core.extensions.maintenance import collect_blobs
from core.extensions.package_accounting import PackageAccounting
from core.extensions.quotas import ExtensionQuotaExceeded, QuotaPolicy
from core.extensions.retention import RetentionPolicy, collect_records
from core.extensions.secrets import SecretVault
from core.extensions.service import ExtensionService
from core.extensions.store import ExtensionStore
from core.runtime_context import AuthScope


ALICE = AuthScope("https://issuer.test", "tenant", "alice")
BOB = AuthScope(ALICE.issuer, ALICE.tenant_id, "bob")


@pytest.fixture
def service(tmp_path):
    return ExtensionService(ExtensionStore(str(tmp_path / "facts.db")), BundleStore(tmp_path / "extension-blobs"))


def package(name="quota-proof", body="Use approved tools."):
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        archive.writestr("SKILL.md", f"---\nname: {name}\ndescription: synthetic\n---\n{body}\n")
    return output.getvalue()


def asset(store, scope=ALICE, name="connection", **kwargs):
    return store.save_asset(scope, kind="mcp", name=name, config={}, **kwargs)


def _compete(path, root, metric, number, ready, start, results):
    store = ExtensionStore(path)
    ready.put(number)
    if not start.wait(15):
        raise RuntimeError("quota race coordination timed out")
    try:
        if metric == "assets":
            asset(store, name=f"candidate-{number}")
        else:
            blobs = BundleStore(root)
            with blobs.locked():
                PackageAccounting(store, blobs).reserve((ALICE.issuer, ALICE.tenant_id, ALICE.subject), str(number) * 64, 4)
        results.put("saved")
    except ExtensionQuotaExceeded:
        results.put("quota")


@pytest.mark.parametrize("metric", ["assets", "package_bytes"])
@pytest.mark.parametrize("kind", ["PERSONAL", "GLOBAL"])
def test_two_processes_cannot_spend_the_same_last_quota(service, monkeypatch, kind, metric):
    maximum = 1 if metric == "assets" else 4
    monkeypatch.setenv(f"TC_STUDIO_EXTENSION_QUOTA_{kind}_{metric.upper()}", str(maximum))
    context = multiprocessing.get_context("spawn")
    ready, results, start = context.Queue(), context.Queue(), context.Event()
    workers = [context.Process(target=_compete, args=(service.store.path, str(service.blobs.root), metric, number, ready, start, results)) for number in (1, 2)]
    for worker in workers:
        worker.start()
    try:
        assert {ready.get(timeout=15), ready.get(timeout=15)} == {1, 2}
        start.set()
        assert sorted([results.get(timeout=15), results.get(timeout=15)]) == ["quota", "saved"]
        for worker in workers:
            worker.join(10)
            assert worker.exitcode == 0
        assert service.store.storage_usage(ALICE, admin=True)["deployment"][metric] == maximum
        assert service.store.storage_usage(ALICE)["personal"][metric] == maximum
    finally:
        start.set()
        for worker in workers:
            if worker.is_alive():
                worker.kill()
            worker.join(5)


def test_usage_separates_full_identity_shared_and_admin_deployment(service):
    store = service.store
    identities = [ALICE, AuthScope("https://other.test", ALICE.tenant_id, ALICE.subject), AuthScope(ALICE.issuer, "other", ALICE.subject)]
    for scope in identities:
        asset(store, scope)
        usage = store.storage_usage(scope)
        assert usage["personal"]["assets"] == 1
        assert set(usage) == {"personal", "limits"}
    asset(store, name="shared", visibility="shared", admin=True)
    report = store.storage_usage(ALICE, admin=True)
    assert report["personal"]["assets"] == report["shared"]["assets"] == 1
    assert report["deployment"]["assets"] == 4
    assert store.storage_usage(identities[1], admin=True)["shared"]["assets"] == 0


def _read_current_ledger(path, ready, start):
    # Core database migrations run once when the HTTP worker starts, before it
    # serves traffic. Exercise repeated product-service creation after that.
    ExtensionStore(path)
    ready.put("initialized")
    if not start.wait(15):
        raise RuntimeError("ledger reader coordination timed out")
    store = ExtensionStore(path)
    ready.put(store.storage_usage(ALICE)["personal"]["assets"])


def test_warm_worker_ledger_reader_does_not_wait_for_another_process_write_lock(service):
    asset(service.store)
    context = multiprocessing.get_context("spawn")
    ready, start = context.Queue(), context.Event()
    reader = context.Process(target=_read_current_ledger, args=(service.store.path, ready, start))
    reader.start()
    try:
        assert ready.get(timeout=10) == "initialized"
        with service.store.connection(write=True):
            start.set()
            assert ready.get(timeout=10) == 1
            reader.join(5)
            assert reader.exitcode == 0
    finally:
        start.set()
        if reader.is_alive():
            reader.kill()
        reader.join(5)


def test_dedup_charges_global_once_owners_separately_and_observes_grace(service):
    first = service.import_skill_package(ALICE, package())
    second = service.import_skill_package(BOB, package())
    size = sum(entry["size"] for entry in first["version"]["manifest"]["files"].values())
    assert first["version"]["digest"] == second["version"]["digest"]
    assert service.store.storage_usage(ALICE, admin=True)["deployment"]["package_bytes"] == size
    assert service.store.storage_usage(ALICE)["personal"]["package_bytes"] == size
    assert service.store.storage_usage(BOB)["personal"]["package_bytes"] == size
    for scope, result in [(ALICE, first), (BOB, second)]:
        service.store.delete_asset(scope, result["asset"]["id"], expected_version=result["asset"]["version"])
        assert service.store.storage_usage(scope)["personal"]["package_bytes"] == size
        collect_blobs(service.store, service.blobs, dry_run=False, grace_hours=1)
        assert service.store.storage_usage(scope)["personal"]["package_bytes"] == size
        collect_blobs(service.store, service.blobs, dry_run=False, grace_hours=1, now=time.time() + 7200)
        assert service.store.storage_usage(scope)["personal"]["package_bytes"] == 0
        assert service.store.storage_usage(ALICE, admin=True)["deployment"]["package_bytes"] == (size if scope == ALICE else 0)


def test_quota_rejects_before_writing_package_and_does_not_strand_name(service):
    service.store.quota_policy = replace(QuotaPolicy(), personal_package_bytes=1)
    with pytest.raises(ExtensionQuotaExceeded):
        service.import_skill_package(ALICE, package())
    assert service.store.list_assets(ALICE) == []
    assert not list(service.blobs.root.glob("[0-9a-f]" * 64))
    assert not list(service.blobs.root.glob(".stage-*"))
    assert service.store.storage_usage(ALICE)["personal"]["package_bytes"] == 0
    service.store.quota_policy = QuotaPolicy()
    assert service.import_skill_package(ALICE, package())["state"] == "inspected"


def test_metadata_update_rolls_back_and_existing_overquota_data_can_shrink(service):
    store = service.store
    original = asset(store)
    used = store.storage_usage(ALICE)["personal"]["metadata_bytes"]
    store.quota_policy = replace(QuotaPolicy(), personal_metadata_bytes=used + 1)
    with pytest.raises(ExtensionQuotaExceeded):
        store.save_asset(ALICE, kind="mcp", name=original["name"], config={"description": "x" * 4096}, asset_id=original["id"], expected_version=1)
    assert store.get_asset(ALICE, original["id"])["config"] == {}
    store.quota_policy = replace(QuotaPolicy(), personal_metadata_bytes=1)
    store.delete_asset(ALICE, original["id"], expected_version=1)
    assert store.list_assets(ALICE) == []


def test_reserved_secret_slot_allows_refresh_growth_and_key_rotation_at_quota(service):
    store = service.store
    connection = asset(store)
    vault = SecretVault(store, key=b"a" * 32)
    vault.put(ALICE, connection["id"], {"token": "short"})
    used = store.storage_usage(ALICE)["personal"]["metadata_bytes"]
    store.quota_policy = replace(QuotaPolicy(), personal_metadata_bytes=used)
    replacement = "x" * 8192
    vault.put(ALICE, connection["id"], {"token": replacement})
    rotated = SecretVault(store, key=b"b" * 32, previous_keys=[b"a" * 32])
    rotated.rotate(ALICE, connection["id"])
    assert SecretVault(store, key=b"b" * 32).get(ALICE, connection["id"], "token") == replacement
    assert store.storage_usage(ALICE)["personal"]["metadata_bytes"] == used
    with pytest.raises(ExtensionQuotaExceeded):
        rotated.put(ALICE, connection["id"], {"another": "new field needs its own slot"})
    assert rotated.get(ALICE, connection["id"], "another") is None


def test_audit_ring_does_not_block_success_when_payload_quota_is_full(service):
    store = service.store
    connections = [asset(store, scope) for scope in (ALICE, BOB)]
    used = store.storage_usage(ALICE, admin=True)
    store.quota_policy = replace(QuotaPolicy(), personal_audits=2, global_audits=3,
                                 global_metadata_bytes=used["deployment"]["metadata_bytes"],
                                 global_records=used["deployment"]["records"])
    for _ in range(5):
        for scope, connection in zip((ALICE, BOB), connections):
            with store.connection(write=True) as sql:
                store._audit(sql, scope, connection["id"], "mcp.call.success")
    assert store.storage_usage(ALICE, admin=True)["deployment"]["audits"] == 3
    assert all(store.storage_usage(scope)["personal"]["audits"] <= 2 for scope in (ALICE, BOB))


def test_existing_inventory_and_counter_upgrade_are_idempotent_and_root_bound(service, monkeypatch):
    store, blobs = service.store, service.blobs
    manifest, files = inspect_zip(package())
    saved = store.save_asset(ALICE, kind="skill_package", name=manifest["name"], config={})
    digest = blobs.publish(files)
    store.publish_version(ALICE, saved["id"], digest=digest, manifest=manifest, blob_uri="sha256:" + digest, expected_version=1)
    size = sum(map(len, files.values()))
    store.quota_policy = replace(QuotaPolicy(), personal_package_bytes=1)
    accounting = PackageAccounting(store, blobs)
    accounting.ensure_accounted()
    before = store.storage_usage(ALICE, admin=True)
    assert before["personal"]["package_bytes"] == size
    with pytest.raises(ExtensionQuotaExceeded):
        accounting.reserve((ALICE.issuer, ALICE.tenant_id, ALICE.subject), "a" * 64, 1)
    monkeypatch.setenv("TC_STUDIO_EXTENSION_QUOTA_PERSONAL_PACKAGE_BYTES", "1")
    reopened = ExtensionStore(store.path)
    PackageAccounting(reopened, blobs).ensure_accounted()
    assert reopened.storage_usage(ALICE, admin=True) == before
    with reopened.connection(write=True) as sql:
        sql.execute("UPDATE extension_storage_meta SET value='old' WHERE key='accounting-version'")
    rebuilt = ExtensionStore(store.path)
    assert rebuilt.storage_usage(ALICE, admin=True) == before
    with pytest.raises(ValueError, match="目录不匹配"):
        PackageAccounting(rebuilt, BundleStore(blobs.root.parent / "wrong-root")).ensure_accounted()
    current = rebuilt.get_asset(ALICE, saved["id"])
    rebuilt.quota_policy = replace(QuotaPolicy(), personal_package_bytes=1)
    rebuilt.delete_asset(ALICE, saved["id"], expected_version=current["version"])


@pytest.mark.parametrize("manifest", [[], {"files": []}, {"files": {"SKILL.md": {"size": -1}}}, {"files": {"SKILL.md": {"size": True}}}, {"files": {"SKILL.md": {"size": "7"}}}])
def test_corrupt_inventory_manifest_stops_collection_without_deleting(service, manifest):
    store, blobs = service.store, service.blobs
    saved = store.save_asset(ALICE, kind="skill_package", name="corrupt", config={})
    store.publish_version(ALICE, saved["id"], digest="c" * 64, manifest=manifest, blob_uri="sha256:" + "c" * 64, expected_version=1)
    orphan = blobs.root / ".stage-keep"
    orphan.mkdir()
    os.utime(orphan, (1, 1))
    with pytest.raises(ValueError, match="清单损坏"):
        collect_blobs(store, blobs, dry_run=False, grace_hours=1)
    assert orphan.is_dir()


def _reserved_stage(path, root, ready):
    store, blobs = ExtensionStore(path), BundleStore(root)
    with blobs.locked():
        files = {"SKILL.md": b"synthetic reserved content"}
        digest = blobs.fingerprint(files)
        PackageAccounting(store, blobs).reserve((ALICE.issuer, ALICE.tenant_id, ALICE.subject), digest, len(files["SKILL.md"]))
        stage = blobs.root / (".stage-" + digest)
        stage.mkdir()
        (stage / "SKILL.md").write_bytes(b"partial")
        os.utime(stage, (1, 1))
        ready.put(digest)
        while True:
            time.sleep(1)


def test_killed_publisher_stage_stays_charged_until_real_collection(service):
    context = multiprocessing.get_context("spawn")
    ready = context.Queue()
    worker = context.Process(target=_reserved_stage, args=(service.store.path, str(service.blobs.root), ready))
    worker.start()
    try:
        digest = ready.get(timeout=15)
        worker.kill()
        worker.join(10)
        assert not worker.is_alive()
        assert service.store.storage_usage(ALICE)["personal"]["package_bytes"] == len(b"synthetic reserved content")
        preview = collect_blobs(service.store, service.blobs, grace_hours=1, now=time.time() + 7200)
        assert preview["removed"] == 0 and (service.blobs.root / (".stage-" + digest)).is_dir()
        collect_blobs(service.store, service.blobs, dry_run=False, grace_hours=1, now=time.time() + 7200)
        assert service.store.storage_usage(ALICE, admin=True)["deployment"]["package_bytes"] == 0
        assert service.store.storage_usage(ALICE)["personal"]["package_bytes"] == 0
    finally:
        if worker.is_alive():
            worker.kill()
        worker.join(5)


def test_reservation_reconciliation_is_bounded_per_batch(service):
    accounting = service.package_accounting
    for number in (1, 2, 3):
        accounting.reserve((ALICE.issuer, ALICE.tenant_id, ALICE.subject), str(number) * 64, 4)
    future = time.time() + 7200
    for remaining in (8, 4, 0):
        report = collect_blobs(service.store, service.blobs, dry_run=False, grace_hours=1, limit=1, now=future)
        assert report["released_reservations"] == 1
        # Removing an object also releases its owners. It consumes this batch's
        # allowance; another object's owner cannot be released on top of it.
        assert report["released_owner_charges"] == 0
        usage = service.store.storage_usage(ALICE, admin=True)
        assert usage["personal"]["package_bytes"] == usage["deployment"]["package_bytes"] == remaining


def test_unreadable_legacy_directory_never_becomes_zero_cost_inventory(service):
    if os.geteuid() == 0:
        pytest.skip("requires a non-root filesystem identity")
    directory = service.blobs.root / ("e" * 64)
    directory.mkdir()
    (directory / "content").write_bytes(b"retained legacy data")
    directory.chmod(0)
    try:
        with pytest.raises(PermissionError):
            service.package_accounting.ensure_accounted()
    finally:
        directory.chmod(0o700)
    service.package_accounting.ensure_accounted()
    assert service.store.storage_usage(ALICE, admin=True)["deployment"]["package_bytes"] == len(b"retained legacy data")


def test_retention_preview_matches_apply_and_keeps_recent_oauth_and_audits(service):
    store = service.store
    saved = asset(store)
    now, old = time.time(), time.time() - 100 * 86400
    vault = SecretVault(store, key=b"r" * 32)
    key, encrypted = vault.seal(ALICE, saved["id"], "oauth.state", "{}")
    with store.connection(write=True) as sql:
        for name, expiry in (("old", old), ("recent", now - 60), ("active", now + 3600)):
            sql.execute(
                "INSERT INTO extension_oauth_states(state_hash,issuer,tenant_id,owner_subject,asset_id,asset_version,key_id,ciphertext,expires_at) VALUES(?,?,?,?,?,1,?,?,?)",
                (name, ALICE.issuer, ALICE.tenant_id, ALICE.subject, saved["id"], key, encrypted, expiry),
            )
        sql.execute("UPDATE extension_audit SET created_at=?", (old,))
        store._audit(sql, ALICE, saved["id"], "recent")
    before = store.storage_usage(ALICE)
    preview = collect_records(store, dry_run=True, limit=10, blob_cutoff=now, now=now)
    assert preview["oauth_states"] == preview["audit"] == 1
    assert store.storage_usage(ALICE) == before
    applied = collect_records(store, dry_run=False, limit=10, blob_cutoff=now, now=now)
    assert applied == preview
    with store.connection() as sql:
        assert {row[0] for row in sql.execute("SELECT state_hash FROM extension_oauth_states")} == {"recent", "active"}
        assert [row[0] for row in sql.execute("SELECT action FROM extension_audit")] == ["recent"]


def test_retention_preserves_recoverable_jobs_and_fences_expired_lease(service):
    store = service.store
    old = time.time() - 100 * 86400
    terminal = store.create_job(ALICE, "install", {})
    job_lease = store.claim_job(ALICE, terminal["id"])
    store.finish_job(ALICE, terminal["id"], job_lease)
    pending = store.create_job(ALICE, "import", {})
    running = store.create_job(ALICE, "import", {})
    store.claim_job(ALICE, running["id"])
    lease = store.acquire_lease(ALICE, "resource", "test")
    with store.connection(write=True) as sql:
        sql.execute("UPDATE extension_jobs SET updated_at=?,lease_until=?", (old, old))
        sql.execute("UPDATE extension_leases SET expires_at=?", (old,))
    preview = collect_records(store, dry_run=True, limit=10, blob_cutoff=time.time(), policy=RetentionPolicy())
    assert preview["jobs"] == 1 and preview["leases"] == 1
    assert store.get_job(ALICE, terminal["id"])
    collect_records(store, dry_run=False, limit=10, blob_cutoff=time.time())
    assert {item["id"] for item in store.list_jobs(ALICE)["jobs"]} == {pending["id"], running["id"]}
    renewed = store.acquire_lease(ALICE, "resource", "test")
    assert renewed["lease_id"] != lease["lease_id"]
    assert not store.renew_lease(ALICE, "resource", "test", lease["lease_id"])
    assert not store.release_lease(ALICE, "resource", "test", lease["lease_id"])


def test_deleted_asset_retention_observes_longer_blob_grace(service):
    result = service.import_skill_package(ALICE, package())
    store = service.store
    store.delete_asset(ALICE, result["asset"]["id"], expected_version=result["asset"]["version"])
    future = time.time() + 40 * 86400
    preview = collect_records(store, dry_run=True, limit=100, blob_cutoff=time.time() - 86400, now=future)
    assert preview["deleted_assets"] == 0
    # The first applied pass removes terminal jobs; a later pass may remove the
    # asset only after the longer blob grace has elapsed.
    collect_records(store, dry_run=False, limit=100, blob_cutoff=time.time() - 86400, now=future)
    preview = collect_records(store, dry_run=True, limit=100, blob_cutoff=time.time() - 86400, now=future)
    assert preview["deleted_assets"] == 0
    applied = collect_records(store, dry_run=False, limit=100, blob_cutoff=future, now=future)
    assert applied["deleted_assets"] == 1


def test_job_keyset_pages_and_flags_never_expose_payload_or_other_identity(service):
    store = service.store
    saved = store.save_asset(ALICE, kind="skill_package", name="jobs", config={})
    jobs = [store.create_job(ALICE, "import", {"private": "not in list"}, asset_id=saved["id"]) for _ in range(5)]
    running_lease = store.claim_job(ALICE, jobs[0]["id"])
    store.claim_job(ALICE, jobs[1]["id"])
    store.cancel_job(ALICE, jobs[2]["id"])
    with store.connection(write=True) as sql:
        sql.execute("UPDATE extension_jobs SET created_at=1000")
        sql.execute("UPDATE extension_jobs SET lease_until=1 WHERE id=?", (jobs[1]["id"],))
    page, found = store.list_jobs(ALICE, limit=2), []
    while True:
        found.extend(page["jobs"])
        if not page["next_cursor"]:
            break
        page = store.list_jobs(ALICE, limit=2, cursor=page["next_cursor"])
    assert len({job["id"] for job in found}) == 5
    assert [job["id"] for job in found] == sorted((job["id"] for job in jobs), reverse=True)
    lookup = {job["id"]: job for job in found}
    assert not lookup[jobs[0]["id"]]["can_resume"] and lookup[jobs[0]["id"]]["can_cancel"]
    assert lookup[jobs[1]["id"]]["can_resume"]
    assert not lookup[jobs[2]["id"]]["can_cancel"]
    assert running_lease not in str(found) and "not in list" not in str(found)
    assert all(not ({"issuer", "tenant_id", "owner_subject", "payload", "lease_id"} & job.keys()) for job in found)
    for scope in (BOB, AuthScope("https://other.test", ALICE.tenant_id, ALICE.subject), AuthScope(ALICE.issuer, "other", ALICE.subject)):
        assert store.list_jobs(scope)["jobs"] == []


@pytest.mark.parametrize("cursor", ["!", "bm90IGpzb24", base64.urlsafe_b64encode(b'[true,"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"]').decode(), base64.urlsafe_b64encode(b'[1,"wrong"]').decode(), base64.urlsafe_b64encode(b'[NaN,"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"]').decode()])
def test_bad_job_cursor_is_controlled_validation_error(service, cursor):
    with pytest.raises(ValueError, match="游标无效"):
        service.store.list_jobs(ALICE, cursor=cursor)
