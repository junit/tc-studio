"""Deterministic review regressions; fake Docker proves CLI/lifecycle logic only."""

import hashlib
import json
import os
import time
from dataclasses import replace

import pytest

from core.extensions import build_maintenance, build_recipes, build_worker
from core.extensions.build_specs import BuildRequest, PackageBuild
from core.extensions.builds import PackageBuilds
from core.extensions.quotas import ExtensionQuotaExceeded
from core.extensions.retention import collect_records
from core.extensions.store import ExtensionStore
from core.runtime_context import AuthScope

ALICE = AuthScope("review-issuer", "review-tenant", "alice")
BOB = AuthScope("review-issuer", "review-tenant", "bob")
RUNTIME = {"image": "sha256:" + "a" * 64, "command": ["/usr/bin/example"],
           "secret_env_names": [], "network": "none"}


@pytest.fixture
def builds(tmp_path, monkeypatch):
    monkeypatch.setenv("TC_STUDIO_EXTENSION_DOCKER_ENABLED", "true")
    monkeypatch.setattr(PackageBuilds, "check_policy", lambda *_args: None)
    return PackageBuilds(ExtensionStore(tmp_path / "facts.db"))


def request(identifier="example"):
    return BuildRequest(name=identifier, package=PackageBuild(registry_type="npm", identifier=identifier, version="1.0.0"))


def finish(builds):
    job = builds.claim()
    builds.heartbeat(job, "packaging")
    builds.finish(job, RUNTIME, {})
    for pending in builds.pending_publications():
        builds.publish(pending)


def test_failed_collection_rotates_behind_other_expired_builds(builds):
    for identifier in ("first", "second"):
        value = builds.submit(ALICE, request(identifier))
        builds.cancel(ALICE, value["id"])
    now = time.time() + 48 * 3600
    first = builds.reserve_collection(now=now)
    second = builds.reserve_collection(now=now + 121)
    assert second["id"] != first["id"]


@pytest.mark.asyncio
async def test_orphan_image_scan_advances_past_referenced_legacy_images(builds, monkeypatch):
    builds.submit(ALICE, request())
    finish(builds)
    instance = hashlib.sha256(os.path.realpath(builds.store.path).encode()).hexdigest()
    tags = ["tc-studio-mcp-build-" + instance[:12] + ":" + f"{index:032x}" for index in range(40)]
    removed = []

    async def docker(args, **_kwargs):
        if args[:2] == ["image", "ls"]:
            return "\n".join(tags).encode()
        if args[:2] == ["image", "inspect"]:
            return json.dumps([{"Id": RUNTIME["image"] if args[2] != tags[-1] else "sha256:" + "b" * 64,
                                "Config": {"Labels": {"tc-studio.instance": instance, "tc-studio.expires-at": "1"}}}]).encode()
        if args[:2] == ["image", "rm"]:
            removed.append(args[2])

    monkeypatch.setattr(build_maintenance, "docker_command", docker)
    await build_maintenance.collect_build_cache(builds.store)
    await build_maintenance.collect_build_cache(builds.store)
    assert tags[-1] in removed
    assert all(tag == tags[-1] for tag in removed)


@pytest.mark.asyncio
async def test_committed_runtime_image_has_distinct_lifecycle_label(builds, monkeypatch):
    builds.submit(ALICE, request())
    job = builds.claim()
    calls = []

    async def docker(args, **_kwargs):
        calls.append(args)
        return RUNTIME["image"].encode() if args[0] == "commit" else b""

    class Process:
        @property
        def stdout(self):
            async def chunks():
                yield json.dumps({"type": "result", "command": RUNTIME["command"], "version": "1.0.0", "lock": {}}).encode() + b"\n"
            return chunks()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def wait(self):
            return 0

    async def process(*_args, **_kwargs):
        return Process()

    monkeypatch.setattr(build_recipes.shutil, "which", lambda _name: "/synthetic/docker")
    monkeypatch.setattr(build_recipes, "docker_command", docker)
    monkeypatch.setattr(build_recipes.anyio, "open_process", process)
    await build_recipes.build_package(builds.store, builds, job)
    commit = next(args for args in calls if args[0] == "commit")
    assert "LABEL tc-studio.extension=runtime" in commit


def test_terminal_personal_intent_expires_while_another_owner_uses_build(builds):
    first = builds.submit(ALICE, request())
    second = builds.submit(BOB, request())
    finish(builds)
    asset = builds.store.list_assets(ALICE)[0]
    builds.store.delete_asset(ALICE, asset["id"], expected_version=asset["version"])
    before = builds.store.storage_usage(ALICE)["personal"]["records"]
    now = time.time() + 48 * 3600
    collect_records(builds.store, dry_run=False, limit=100, now=now, blob_cutoff=now)
    with builds.store.connection() as sql:
        assert sql.execute("SELECT 1 FROM extension_build_intents WHERE id=?", (first["id"],)).fetchone() is None
        assert sql.execute("SELECT count(*) FROM extension_package_builds").fetchone()[0] == 1
    assert builds.get(BOB, second["id"])["state"] == "installed"
    assert builds.store.storage_usage(ALICE)["personal"]["records"] < before


def test_package_builds_do_not_spend_shared_admin_asset_bucket(builds):
    builds.submit(ALICE, request())
    usage = builds.store.storage_usage(ALICE, admin=True)
    assert usage["personal"]["records"] == 1
    assert usage["shared"]["records"] == 0
    assert usage["deployment"]["records"] >= 2


@pytest.mark.asyncio
async def test_worker_preserves_safe_quota_failure(builds, monkeypatch):
    value = builds.submit(ALICE, request())
    job = builds.claim()

    async def package(*_args):
        raise ExtensionQuotaExceeded("部署元数据容量已达配额，请清理过期数据或联系管理员调整额度")

    monkeypatch.setattr(build_worker, "build_package", package)
    await build_worker.run_build(builds, job)
    assert "配额" in builds.get(ALICE, value["id"])["error"]


def test_shared_deletion_at_exact_global_quota_remains_possible(builds):
    saved = builds.store.save_asset(BOB, kind="mcp", name="shared", config={}, visibility="shared", admin=True)
    usage = builds.store.storage_usage(ALICE, admin=True)["deployment"]
    builds.store.quota_policy = replace(builds.store.quota_policy, global_records=usage["records"], global_metadata_bytes=usage["metadata_bytes"])
    builds.store.delete_asset(ALICE, saved["id"], expected_version=saved["version"], admin=True)
    assert builds.store.list_assets(ALICE) == []
