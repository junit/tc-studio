import json
from contextlib import contextmanager
from dataclasses import replace

import pytest

from core.extensions import builds as build_module
from core.extensions import quotas as quota_module
from core.extensions.build_specs import BuildRequest, PackageBuild
from core.extensions.builds import BuildCancelled, PackageBuilds
from core.extensions.quotas import ExtensionQuotaExceeded
from core.extensions.store import ExtensionStore
from core.runtime_context import AuthScope

ALICE = AuthScope("review-issuer", "review-tenant", "alice")
RUNTIME = {
    "image": "sha256:" + "a" * 64,
    "command": ["/usr/local/bin/node", "/opt/server.js"],
    "secret_env_names": [],
    "network": "none",
}


@pytest.fixture
def builds(tmp_path, monkeypatch):
    monkeypatch.setenv("TC_STUDIO_EXTENSION_DOCKER_ENABLED", "true")
    return PackageBuilds(ExtensionStore(str(tmp_path / "facts.db")))


def request(identifier="example"):
    return BuildRequest(name="Reviewed package", package=PackageBuild(
        registry_type="npm", identifier=identifier, version="1.0.0",
    ))


def test_build_intents_spend_personal_record_quota_atomically(builds):
    builds.store.quota_policy = replace(builds.store.quota_policy, personal_records=1)
    first = builds.submit(ALICE, request())
    with pytest.raises(ExtensionQuotaExceeded, match="元数据记录数"):
        builds.submit(ALICE, request("other"))
    assert [item["id"] for item in builds.list(ALICE)] == [first["id"]]
    with builds.store.connection() as connection:
        assert connection.execute("SELECT count(*) FROM extension_package_builds").fetchone()[0] == 1


def test_dependency_lock_spends_metadata_quota_and_rolls_back_on_overflow(builds):
    builds.submit(ALICE, request())
    job = builds.claim()
    usage = builds.store.storage_usage(ALICE, admin=True)["deployment"]
    builds.store.quota_policy = replace(builds.store.quota_policy,
        global_metadata_bytes=usage["metadata_bytes"] + 8)
    with pytest.raises(ExtensionQuotaExceeded, match="元数据容量"):
        builds.save_resolution(job, {"packages": {"name": "x" * 1024}})
    with builds.store.connection() as connection:
        assert connection.execute("SELECT count(*) FROM extension_build_resolutions").fetchone()[0] == 0
    # Failing an existing job must remain possible at the quota boundary.
    builds.fail(job, "容量不足" * 50)
    assert builds.list(ALICE)[0]["state"] == "failed"


def test_new_subject_cannot_bypass_deployment_quota_through_a_shared_build(builds):
    builds.submit(ALICE, request())
    usage = builds.store.storage_usage(ALICE, admin=True)["deployment"]
    builds.store.quota_policy = replace(builds.store.quota_policy,
        global_records=usage["records"])
    other = AuthScope(ALICE.issuer, ALICE.tenant_id, "bob")
    with pytest.raises(ExtensionQuotaExceeded, match="元数据记录数"):
        builds.submit(other, request())
    assert builds.list(other) == []


def test_build_accounting_upgrade_recounts_existing_rows_once(builds, monkeypatch):
    specifications = quota_module._specifications
    build_tables = {"extension_package_builds", "extension_build_intents",
                    "extension_build_resolutions", "extension_build_artifacts"}
    with builds.store.connection(write=True) as connection:
        connection.execute("UPDATE extension_storage_meta SET value='old' WHERE key='accounting-version'")
    # Re-create the real 1.6 ledger: existing build facts had no triggers or
    # counters at all. Upgrading must count these facts, not just a marker.
    with monkeypatch.context() as legacy:
        legacy.setattr(quota_module, "ACCOUNTING_VERSION", "1.6")
        legacy.setattr(quota_module, "_specifications",
                       lambda: [spec for spec in specifications() if spec[0] not in build_tables])
        builds = PackageBuilds(ExtensionStore(builds.store.path))
        intent = builds.submit(ALICE, request())
        job = builds.claim()
        lock = {"packages": {"node_modules/example": {"version": "1.0.0"}}}
        builds.save_resolution(job, lock)
        builds.heartbeat(job, "packaging")
        builds.finish(job, RUNTIME, {"lock": lock})
        # A succeeded build with a queued subscriber is still waiting for
        # publication and must be protected from retention. Make this an
        # orphaned build before exercising collection.
        builds.cancel(ALICE, intent["id"])
        assert builds.store.storage_usage(ALICE, admin=True)["personal"]["records"] == 0
    reopened = ExtensionStore(builds.store.path)
    upgraded = reopened.storage_usage(ALICE, admin=True)
    assert ExtensionStore(builds.store.path).storage_usage(ALICE, admin=True) == upgraded
    assert upgraded["personal"]["records"] == 1
    assert upgraded["deployment"]["metadata_bytes"] > len(json.dumps(lock))
    # Child-delete counters must see their parent scope during collection.
    reserved = PackageBuilds(reopened).reserve_collection(now=10**12)
    PackageBuilds(reopened).collected(reserved)
    remaining = reopened.storage_usage(ALICE, admin=True)
    assert remaining["personal"]["records"] == 0
    assert all(value >= 0 for scope in (remaining["personal"], remaining["deployment"])
               for value in scope.values() if isinstance(value, int))


@pytest.mark.parametrize("operation", ["heartbeat", "finish", "fail"])
def test_owner_expiring_while_waiting_for_writer_cannot_modify_build(builds, monkeypatch, operation):
    builds.submit(ALICE, request())
    job = builds.claim()
    builds.heartbeat(job, "packaging")
    instant = [1000.0]
    with builds.store.connection(write=True) as connection:
        connection.execute("UPDATE extension_package_builds SET lease_until=1010 WHERE id=?", (job["id"],))
    original = builds.store.connection

    @contextmanager
    def after_writer_wait(*, write=False, **kwargs):
        with original(write=write, **kwargs) as connection:
            if write:
                # The lease was valid on entry, but expired while BEGIN
                # IMMEDIATE waited for another writer to release the database.
                instant[0] = 1011.0
            yield connection

    monkeypatch.setattr(build_module.time, "time", lambda: instant[0])
    monkeypatch.setattr(builds.store, "connection", after_writer_wait)
    if operation == "fail":
        builds.fail(job, "late failure")
    else:
        with pytest.raises(BuildCancelled):
            if operation == "heartbeat":
                builds.heartbeat(job)
            else:
                builds.finish(job, RUNTIME, {"lock": {}})
    with original() as connection:
        current = connection.execute("SELECT state,lease_until FROM extension_package_builds WHERE id=?", (job["id"],)).fetchone()
        assert tuple(current) == ("packaging", 1010.0)
