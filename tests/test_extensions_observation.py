import json
import multiprocessing
import time

import pytest

from core.extensions.observation_store import McpActivities, McpObservations, OWNER_TTL
from core.extensions.store import ExtensionConflict, ExtensionPermissionError, ExtensionStore
from core.runtime_context import AuthScope


@pytest.fixture
def state(tmp_path):
    store = ExtensionStore(str(tmp_path / "extensions.sqlite3"))
    scope = AuthScope(issuer="issuer-a", tenant_id="tenant-a", subject="alice")
    asset = store.save_asset(scope, kind="mcp", name="synthetic", config={"url": "https://example.org/mcp"})
    catalog = {"tools": [], "resources": [{"uri": "synthetic://report"}], "prompts": []}
    store.save_catalog(scope, asset["id"], catalog, version=1, credential_version=0)
    return store, scope, asset, catalog


def _claim_watch(path, scope, job_id, gate, output):
    observations = McpObservations(ExtensionStore(path))
    gate.wait(10)
    output.put(observations.claim(scope, job_id))


def test_real_process_watch_claim_is_single_owner_and_old_owner_cannot_publish(state):
    store, scope, asset, _ = state
    observations = McpObservations(store)
    watch = observations.begin(scope, asset["id"], [])
    context = multiprocessing.get_context("spawn")
    gate, output = context.Event(), context.Queue()
    processes = [context.Process(target=_claim_watch, args=(store.path, scope, watch["id"], gate, output)) for _ in range(2)]
    for process in processes:
        process.start()
    gate.set()
    owners = [output.get(timeout=15) for _ in processes]
    for process in processes:
        process.join(15)
        assert process.exitcode == 0
    assert sum(owner is not None for owner in owners) == 1
    owner = next(owner for owner in owners if owner)
    with store.connection(write=True) as connection:
        connection.execute("UPDATE extension_jobs SET lease_until=? WHERE id=?", (time.time() - 1, watch["id"]))
    replacement = observations.claim(scope, watch["id"])
    assert replacement and replacement != owner
    with pytest.raises(ExtensionPermissionError):
        observations.record(scope, watch["id"], owner, {"event_count": 99}, invalidate=True)
    assert store.catalog_revision(scope, asset["id"]) == 0
    observations.record(scope, watch["id"], replacement, {"event_count": 1})
    assert observations.view(scope, watch["id"])["event_count"] == 1


def test_watch_identity_capacity_resource_scope_and_exact_stop_generation(state):
    store, scope, asset, _ = state
    observations = McpObservations(store)
    for uris in [["synthetic://unknown"], ["synthetic://report"] * 2, ["x"] * 9]:
        with pytest.raises(ValueError):
            observations.begin(scope, asset["id"], uris)
    first = observations.begin(scope, asset["id"], ["synthetic://report"])
    with pytest.raises(ExtensionConflict):
        observations.begin(scope, asset["id"], [])
    for other in [AuthScope("issuer-b", scope.tenant_id, scope.subject), AuthScope(scope.issuer, "tenant-b", scope.subject), AuthScope(scope.issuer, scope.tenant_id, "bob")]:
        assert observations.candidates()[0][0] == scope
        with pytest.raises(ValueError):
            observations.view(other, first["id"])
    observations.stop(scope, asset["id"], first["id"])
    current = observations.begin(scope, asset["id"], [])
    observations.stop(scope, asset["id"], first["id"])
    assert observations.view(scope, current["id"])["state"] == "queued"
    assert not any("lease" in key or key in {"issuer", "owner_subject", "reservation"} for key in current)


def test_catalog_notice_invalidates_refresh_cas_and_requires_new_tool_review(state):
    store, scope, asset, catalog = state
    from core.extensions.mcp_runtime import definition_digest
    tool = {"name": "read", "inputSchema": {"type": "object"}}
    catalog["tools"] = [tool]
    store.save_catalog(scope, asset["id"], catalog, version=1, credential_version=0)
    store.set_tool_policy(scope, asset["id"], "read", schema_digest=definition_digest(tool), enabled=True, require_approval=False, risk="read")
    observations = McpObservations(store)
    watch = observations.begin(scope, asset["id"], [])
    owner = observations.claim(scope, watch["id"])
    revision = store.catalog_revision(scope, asset["id"])
    observations.record(scope, watch["id"], owner, {"event_count": 1}, invalidate=True, disable_tools=True)
    assert store.get_catalog(scope, asset["id"])["stale"]
    assert store.tool_policy(scope, asset["id"], "read")["enabled"] == 0
    with pytest.raises(ExtensionConflict):
        store.save_catalog(scope, asset["id"], catalog, version=1, credential_version=0, revision=revision)
    with pytest.raises(ExtensionConflict):
        store.set_tool_policy(scope, asset["id"], "read", schema_digest=definition_digest(tool), enabled=True, require_approval=False, risk="read")
    store.save_catalog(scope, asset["id"], catalog, version=1, credential_version=0, revision=revision + 1)
    assert not store.get_catalog(scope, asset["id"])["stale"]
    assert not store.tool_policy(scope, asset["id"], "read")["enabled"]


def test_watch_cancel_and_asset_edit_revoke_owner_and_release_reservation(state):
    store, scope, asset, _ = state
    observations = McpObservations(store)
    watch = observations.begin(scope, asset["id"], [])
    owner = observations.claim(scope, watch["id"])
    observations.record(scope, watch["id"], owner, {"reconnects": 1}, state="reconnecting")
    observations.stop(scope, asset["id"], watch["id"])
    assert observations.view(scope, watch["id"])["state"] == "cancelled"
    with pytest.raises(ExtensionPermissionError):
        observations.check(scope, watch["id"], owner, renew=True)
    new = observations.begin(scope, asset["id"], [])
    observations.stop(scope, asset["id"], new["id"])
    assert store.get_job(scope, new["id"])["result"] is None
    current = observations.begin(scope, asset["id"], [])
    owner = observations.claim(scope, current["id"])
    store.save_asset(scope, asset_id=asset["id"], expected_version=1, kind="mcp", name="new", config=asset["config"])
    with pytest.raises(ExtensionConflict):
        observations.record(scope, current["id"], owner, {}, invalidate=True)


def test_numeric_activity_is_private_monotone_cancelled_and_body_free(state):
    store, scope, asset, _ = state
    activities = McpActivities(store)
    job_id = activities.begin(scope, asset["id"], "tool", "write", {"run_id": "run-a", "bot_id": "public"})
    activities.progress(scope, job_id, 0, 2)
    assert activities.list(scope, bot_id="public")[0]["progress"] == 0
    activities.progress(scope, job_id, 1, 2)
    activities.progress(scope, job_id, 0, 2)
    for value, total in [(True, 2), (float("nan"), 2), (3, 2), (1, float("inf")), (-1, 2)]:
        with pytest.raises(ValueError):
            activities.progress(scope, job_id, value, total)
    assert activities.list(scope, run_id="run-a")[0]["progress"] == 1
    assert activities.list(AuthScope("other", scope.tenant_id, scope.subject), bot_id="public") == []
    assert activities.list(scope, run_id="other") == []
    assert activities.cancel(scope, job_id)["state"] == "cancelled"
    activities.progress(scope, job_id, 2, 2)
    activities.finish(scope, job_id, succeeded=True)
    assert activities.list(scope)[0]["state"] == "cancelled"
    assert activities.list(scope)[0]["progress"] == 1
    job = store.get_job(scope, job_id)
    assert set(job["payload"]) == {"kind", "name", "run_id", "bot_id"}
    assert set(job["result"]) == {"progress", "total"}


def test_lost_activity_is_not_replayed_and_bounded_maintenance_expires_watch(state):
    store, scope, asset, _ = state
    from core.extensions.retention import collect_records
    observations, activities = McpObservations(store), McpActivities(store)
    activity = activities.begin(scope, asset["id"], "resource", "synthetic://report", None)
    watch = observations.begin(scope, asset["id"], [])
    with store.connection(write=True) as connection:
        connection.execute("UPDATE extension_jobs SET lease_until=? WHERE id=?", (time.time() - OWNER_TTL, activity))
        connection.execute("UPDATE extension_jobs SET payload_json=json_set(payload_json,'$.expires_at',?) WHERE id=?", (time.time() - 1, watch["id"]))
    preview = collect_records(store, dry_run=True, limit=1, blob_cutoff=0)
    assert preview["expired_observations"] == 1
    applied = collect_records(store, dry_run=False, limit=1, blob_cutoff=0)
    assert applied["expired_observations"] == 1
    collect_records(store, dry_run=False, limit=1, blob_cutoff=0)
    assert observations.candidates() == []
    for job_id in (activity, watch["id"]):
        job = store.get_job(scope, job_id)
        assert job["state"] == "failed" and job["result"] is None
        assert "reservation" not in json.dumps(job)


@pytest.mark.asyncio
async def test_progress_from_old_leg_and_after_completion_never_overwrites_new_leg(state):
    from core.extensions.activity import tracked_activity
    store, scope, asset, _ = state
    activities = McpActivities(store)
    async with tracked_activity(store, scope, asset["id"], "tool", "test", None) as (open_leg, _check, _status):
        first, close_first = await open_leg()
        await first(1, 2, "private-old-leg")
        initial = activities.list(scope)[0]
        first_leg = store.get_job(scope, initial["id"])["result"]["leg"]
        await close_first()
        # Simulate a callback's DB write already queued in a worker thread.
        activities.progress(scope, initial["id"], 2, 2, first_leg)
        assert activities.list(scope)[0]["progress"] == 1
        second, close_second = await open_leg()
        await second(0, 4, "private-new-leg")
        await first(2, 2)
        current = activities.list(scope)[0]
        assert current["progress"] == 0 and current["total"] == 4
        job = store.get_job(scope, current["id"])
        activities.progress(scope, current["id"], 2, 2, job["result"]["leg"] - 2)
        assert activities.list(scope)[0]["progress"] == 0
        await close_second()
    await second(4, 4)
    assert activities.list(scope)[0]["progress"] == 0
    assert activities.list(scope)[0]["state"] == "succeeded"
