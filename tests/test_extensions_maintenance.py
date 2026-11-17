import io
import hashlib
import json
import multiprocessing
import os
import subprocess
import sys
import time
import zipfile

import pytest

from core.extensions.bundles import BundleStore
from core.extensions.maintenance import collect_blobs, configured_grace_hours
from core.extensions.service import ExtensionService
from core.extensions.store import ExtensionConflict, ExtensionStore
from core.runtime_context import AuthScope


@pytest.fixture
def service(tmp_path):
    return ExtensionService(ExtensionStore(str(tmp_path / "facts.db")), BundleStore(tmp_path / "extension-blobs"))


@pytest.fixture
def scope():
    return AuthScope("https://issuer.test", "tenant", "alice")


def skill(service, scope, *, body="Use controlled tools.", asset=None):
    markdown = f"---\nname: collection-proof\ndescription: synthetic\n---\n{body}\n"
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        archive.writestr("SKILL.md", markdown)
    return service.import_skill_package(scope, out.getvalue(),
                                asset_id=asset["id"] if asset else None,
                                expected_version=asset["version"] if asset else None)


def old(path):
    os.utime(path, (1, 1), follow_symlinks=False)


def test_collection_preserves_history_other_identity_and_delete_grace(service, scope):
    first = skill(service, scope)
    second = skill(service, scope, body="Updated instructions.", asset=first["asset"])
    bob = AuthScope(scope.issuer, scope.tenant_id, "bob")
    other = skill(service, bob)
    assert first["version"]["digest"] == other["version"]["digest"]
    for result in (first, second):
        old(service.blobs.root / result["version"]["digest"])
    far_future = time.time() + 86400
    assert collect_blobs(service.store, service.blobs, dry_run=False, grace_hours=1, now=far_future)["removed"] == 0
    service.store.delete_asset(scope, first["asset"]["id"], expected_version=second["asset"]["version"])
    # Retention starts at logical deletion, not the old bundle's filesystem age.
    assert collect_blobs(service.store, service.blobs, dry_run=False, grace_hours=1)["removed"] == 0
    result = collect_blobs(service.store, service.blobs, dry_run=False, grace_hours=1, now=far_future)
    assert [entry["name"] for entry in result["entries"]] == [second["version"]["digest"]]
    assert (service.blobs.root / first["version"]["digest"]).is_dir()
    service.store.delete_asset(bob, other["asset"]["id"], expected_version=other["asset"]["version"])
    assert collect_blobs(service.store, service.blobs, dry_run=False, grace_hours=1, now=far_future)["removed"] == 1


def test_collection_preserves_recoverable_job_until_cancel_or_delete(service, scope):
    asset = service.store.save_asset(scope, kind="skill_package", name="pending", config={})
    content = b"synthetic pending package"
    digest = service.blobs.publish({"SKILL.md": content})
    payload = {"digest": digest, "manifest": {"files": {"SKILL.md": {"size": len(content), "sha256": hashlib.sha256(content).hexdigest()}}}}
    old(service.blobs.root / digest)
    job = service.store.create_job(scope, "import", payload, asset_id=asset["id"])
    future = time.time() + 86400
    assert collect_blobs(service.store, service.blobs, dry_run=False, grace_hours=1, now=future)["removed"] == 0
    service.store.cancel_job(scope, job["id"])
    assert collect_blobs(service.store, service.blobs, dry_run=False, grace_hours=1, now=future)["removed"] == 1
    running = service.store.create_job(scope, "import", payload, asset_id=asset["id"])
    service.store.claim_job(scope, running["id"])
    service.store.delete_asset(scope, asset["id"], expected_version=asset["version"])
    assert service.store.get_job(scope, running["id"])["state"] == "cancelled"


def test_collection_preview_batch_limit_and_no_symlink_follow(service, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep").write_text("never remove")
    (service.blobs.root / ("a" * 64)).symlink_to(outside, target_is_directory=True)
    unrelated = service.blobs.root / "operator-backup"
    unrelated.mkdir()
    for number in range(2):
        directory = service.blobs.root / f".stage-proof-{number}"
        directory.mkdir()
        (directory / "data").write_bytes(b"1234")
        (directory / "outside").symlink_to(outside, target_is_directory=True)
        old(directory)
    fresh = service.blobs.root / ".stage-fresh"
    fresh.mkdir()
    preview = collect_blobs(service.store, service.blobs, grace_hours=1, limit=1)
    assert preview["candidates"] == 1 and preview["removed"] == 0 and preview["eligible_bytes"] == 4
    assert preview["batch_limit_reached"]
    assert len(list(service.blobs.root.glob(".stage-proof-*"))) == 2
    applied = collect_blobs(service.store, service.blobs, dry_run=False, grace_hours=1, limit=1)
    assert applied["removed"] == 1 and applied["removed_bytes"] == 4
    assert (outside / "keep").read_text() == "never remove"
    assert unrelated.is_dir() and fresh.is_dir()
    assert (service.blobs.root / ("a" * 64)).is_symlink()


def test_corrupt_reference_stops_collection_before_any_deletion(service, scope):
    directory = service.blobs.root / ".stage-orphan"
    directory.mkdir()
    old(directory)
    asset = service.store.save_asset(scope, kind="skill_package", name="bad-reference", config={})
    service.store.create_job(scope, "import", {"digest": "not-a-digest"}, asset_id=asset["id"])
    with pytest.raises(ValueError, match="引用损坏"):
        collect_blobs(service.store, service.blobs, dry_run=False, grace_hours=1)
    assert directory.is_dir()


def _paused_publisher(path, blob_root, ready, release, result):
    service = ExtensionService(ExtensionStore(path), BundleStore(blob_root))
    publish = service.blobs.publish

    def pause(files):
        digest = publish(files)
        old(service.blobs.root / digest)
        ready.put(digest)
        if not release.wait(20):
            raise RuntimeError("publisher coordination timed out")
        return digest

    service.blobs.publish = pause
    try:
        saved = skill(service, AuthScope("https://issuer.test", "tenant", "alice"))
        result.put(saved["version"]["digest"])
    except Exception as exc:
        result.put({"error": str(exc)})
        raise


def test_real_process_collection_cannot_cross_blob_to_sql_publication_gap(service, monkeypatch):
    context = multiprocessing.get_context("spawn")
    ready, result, release = context.Queue(), context.Queue(), context.Event()
    publisher = context.Process(target=_paused_publisher, args=(service.store.path, str(service.blobs.root), ready, release, result))
    publisher.start()
    locked = service.blobs.locked
    monkeypatch.setattr(service.blobs, "locked", lambda: locked(timeout=0.25))
    try:
        digest = ready.get(timeout=20)
        with pytest.raises(ExtensionConflict):
            collect_blobs(service.store, service.blobs, dry_run=False, grace_hours=1)
        assert (service.blobs.root / digest).is_dir()
        release.set()
        assert result.get(timeout=20) == digest
        publisher.join(10)
        assert publisher.exitcode == 0
        assert collect_blobs(service.store, service.blobs, dry_run=False, grace_hours=1)["removed"] == 0
    finally:
        release.set()
        publisher.join(5)
        if publisher.is_alive():
            publisher.kill()
            publisher.join()


def _hold_then_die(root, ready):
    blobs = BundleStore(root)
    with blobs.locked():
        directory = blobs.root / ".stage-crashed"
        directory.mkdir()
        (directory / "partial").write_bytes(b"unfinished")
        old(directory)
        ready.set()
        # Do not kill a process while it owns a multiprocessing.Event condition:
        # that would test a poisoned test semaphore instead of the OS file lock.
        while True:
            time.sleep(1)


def test_real_process_death_releases_lock_and_orphan_stage_is_collectable(service):
    context = multiprocessing.get_context("spawn")
    ready = context.Event()
    publisher = context.Process(target=_hold_then_die, args=(str(service.blobs.root), ready))
    publisher.start()
    try:
        assert ready.wait(20)
        publisher.kill()
        publisher.join(10)
        assert not publisher.is_alive()
        result = collect_blobs(service.store, service.blobs, dry_run=False, grace_hours=1)
        assert result["removed"] == 1 and result["entries"][0]["kind"] == "staging"
    finally:
        if publisher.is_alive():
            publisher.kill()
        publisher.join(5)


def test_collection_cli_defaults_to_preview_and_requires_apply(service):
    directory = service.blobs.root / ".stage-cli"
    directory.mkdir()
    old(directory)
    command = [sys.executable, "-m", "core.extensions.maintenance", "--database", service.store.path, "--grace-hours", "1"]
    preview = subprocess.run(command, capture_output=True, text=True, check=True, timeout=20)
    assert json.loads(preview.stdout)["removed"] == 0 and directory.is_dir()
    applied = subprocess.run([*command, "--apply"], capture_output=True, text=True, check=True, timeout=20)
    assert json.loads(applied.stdout)["removed"] == 1 and not directory.exists()


@pytest.mark.parametrize("hours,limit", [(0, 100), (8761, 100), (True, 1), (1, 0), (1, 1001)])
def test_collection_rejects_unbounded_or_unsafe_policy(service, hours, limit):
    with pytest.raises(ValueError):
        collect_blobs(service.store, service.blobs, grace_hours=hours, limit=limit)


def test_invalid_deployment_retention_is_not_silently_accepted(monkeypatch):
    for value in ("0", "-1", "forever", "8761"):
        monkeypatch.setenv("TC_STUDIO_EXTENSION_GC_GRACE_HOURS", value)
        with pytest.raises(ValueError):
            configured_grace_hours()
