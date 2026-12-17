# ruff: noqa: F811 -- pytest resolves imported fixtures by parameter name.
"""Synthetic TCP ACK boundaries and SQLite cleanup at exact product quotas."""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
import json

import anyio
from mcp import types
from mcp.server.subscriptions import InMemorySubscriptionBus, ListenHandler
import pytest
import pytest_asyncio

pytestmark = pytest.mark.slow

from core.extensions.activity import tracked_activity
from core.extensions.config import McpConfig
from core.extensions.mcp_runtime import McpRuntime, definition_digest
from core.extensions.observation import McpObserver
from core.extensions.observation_store import McpActivities, McpObservations
from core.extensions.quotas import ExtensionQuotaExceeded
from tests.test_extensions_mcp import connection, extensions, identity, peer  # noqa: F401


APPROVED_A = "synthetic://observation-edge/first"
APPROVED_B = "synthetic://observation-edge/second"
SUBSCRIPTION_META = "io.modelcontextprotocol/subscriptionId"


async def wait_for(predicate, task):
    with anyio.fail_after(5):
        while True:
            value = predicate()
            if value:
                return value
            if task.done():
                await task
                pytest.fail("owner ended before the expected state")
            await anyio.sleep(0.01)


@asynccontextmanager
async def running_owner(observer, scope, watch):
    job_id = watch["id"]
    owner = observer.observations.claim(scope, job_id)
    assert owner
    task = asyncio.create_task(observer.run(scope, job_id, owner))
    try:
        yield task
    finally:
        observer.observations.stop(scope, watch["asset_id"], job_id)
        try:
            await asyncio.wait_for(asyncio.shield(task), 5)
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)


@pytest_asyncio.fixture
async def ack_peer(peer):
    base, server, _ = peer
    handler = ListenHandler(InMemorySubscriptionBus())
    control = {"honored": types.SubscriptionFilter(), "context": None, "reads": []}

    async def listen(ctx, params):
        control["context"] = ctx
        # A deliberately constrained/adversarial peer ACK, independent of the
        # client's requested filter. The real SDK still owns the wire stream.
        narrowed = params.model_copy(update={"notifications": control["honored"]})
        return await handler(ctx, narrowed)

    server._lowlevel_server.add_request_handler(
        "subscriptions/listen", types.SubscriptionsListenRequestParams, listen,
    )

    async def capture_reads(ctx, call_next):
        if ctx.method == "resources/read":
            control["reads"].append(str((ctx.params or {})["uri"]))
        return await call_next(ctx)

    server.middleware.append(capture_reads)

    @server.resource(APPROVED_A)
    async def first() -> str:
        return "edge-private-body-first"

    @server.resource(APPROVED_B)
    async def second() -> str:
        return "edge-private-body-second"

    async def notify(uri):
        ctx = control["context"]
        assert ctx is not None
        # Bypass the bus's exact URI match to exercise the product's explicit
        # approved URI boundary, including SDK-accepted subresource notices.
        await ctx.session.send_notification(
            types.ResourceUpdatedNotification(params=types.ResourceUpdatedNotificationParams(
                uri=uri, _meta={SUBSCRIPTION_META: ctx.request_id},
            )),
            related_request_id=ctx.request_id,
        )

    try:
        yield base, control, notify
    finally:
        handler.close()


async def prepare_watch(extensions, identity, base):
    asset = connection(extensions, identity, base)
    await extensions.mcp.discover(identity, asset["id"])
    observer = McpObserver(extensions.mcp)
    watch = observer.observations.begin(identity, asset["id"], [APPROVED_A, APPROVED_B])
    return asset, observer, watch


@pytest.mark.asyncio
@pytest.mark.parametrize("event_uri", [APPROVED_A + "/child", "synthetic://unknown/unapproved"])
async def test_tcp_partial_ack_ignores_outside_uri_and_reads_only_exact_honored_uri(
    ack_peer, extensions, identity, event_uri,
):
    base, control, notify = ack_peer
    control["honored"] = types.SubscriptionFilter(resource_subscriptions=[APPROVED_A])
    asset, observer, watch = await prepare_watch(extensions, identity, base)
    async with running_owner(observer, identity, watch) as task:
        initial = await wait_for(
            lambda: (view if (view := observer.observations.view(identity, watch["id"]))["catalog_snapshot"] else None),
            task,
        )
        assert initial["honored"] == {"resource_subscriptions": [APPROVED_A]}
        assert [item["uri"] for item in initial["resource_snapshots"]] == [APPROVED_A]
        assert control["reads"] == [APPROVED_A]
        await notify(event_uri)
        await anyio.sleep(0.6)
        assert control["reads"] == [APPROVED_A]
        assert observer.observations.view(identity, watch["id"])["event_count"] == 0
        # A permitted notice on the same stream proves that it still receives
        # events; an ignored URI must neither spend budget nor trigger reads.
        await notify(APPROVED_A)
        await wait_for(lambda: len(control["reads"]) >= 2, task)
        assert observer.observations.view(identity, watch["id"])["event_count"] == 1
        assert set(control["reads"]) == {APPROVED_A}
        assert not extensions.store.get_catalog(identity, asset["id"])["stale"]
    assert observer.observations.view(identity, watch["id"])["state"] == "cancelled"
    assert "edge-private-body" not in json.dumps(extensions.store.get_job(identity, watch["id"]))
    with extensions.store.connection() as sql:
        assert sql.execute("SELECT count(*) FROM extension_leases WHERE purpose='mcp-call'").fetchone()[0] == 0


@pytest.mark.asyncio
async def test_tcp_tools_only_ack_does_not_read_requested_but_unhonored_resources(ack_peer, extensions, identity):
    base, control, _ = ack_peer
    control["honored"] = types.SubscriptionFilter(tools_list_changed=True)
    _, observer, watch = await prepare_watch(extensions, identity, base)
    async with running_owner(observer, identity, watch) as task:
        value = await wait_for(
            lambda: (view if (view := observer.observations.view(identity, watch["id"]))["catalog_snapshot"] else None),
            task,
        )
        assert value["honored"] == {"tools_list_changed": True}
        assert value["resource_snapshots"] == []
        assert control["reads"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("uris", [[], ["synthetic://unrequested/ack"]])
async def test_tcp_empty_or_outside_ack_fails_before_reads_without_reconnect_or_reservation(
    ack_peer, extensions, identity, uris,
):
    base, control, _ = ack_peer
    control["honored"] = types.SubscriptionFilter(resource_subscriptions=uris or None)
    _, observer, watch = await prepare_watch(extensions, identity, base)
    owner = observer.observations.claim(identity, watch["id"])
    assert owner
    with anyio.fail_after(5):
        await observer.run(identity, watch["id"], owner)
    value = observer.observations.view(identity, watch["id"])
    assert value["state"] == "failed"
    assert value["error_code"] == "unsupported_or_budget"
    assert value["reconnects"] == 0
    assert control["reads"] == []
    assert extensions.store.get_job(identity, watch["id"])["result"] is None
    with extensions.store.connection() as sql:
        assert sql.execute("SELECT count(*) FROM extension_leases WHERE purpose='mcp-call'").fetchone()[0] == 0


@pytest.fixture
def quota_state(extensions, identity):
    store = extensions.store
    asset = store.save_asset(identity, kind="mcp", name="quota-synthetic", config={"url": "https://example.org/mcp"})
    store.save_catalog(identity, asset["id"], {"tools": [], "resources": [], "prompts": []}, version=1, credential_version=0)
    return store, asset


def set_exact_quotas(store, scope):
    usage = store.storage_usage(scope, admin=True)
    store.quota_policy = replace(
        store.quota_policy,
        personal_metadata_bytes=usage["personal"]["metadata_bytes"],
        global_metadata_bytes=usage["deployment"]["metadata_bytes"],
        personal_records=usage["personal"]["records"],
        global_records=usage["deployment"]["records"],
    )
    return usage


@pytest.mark.parametrize("operation", ["finish", "cancel"])
def test_watch_at_exact_quota_can_renew_and_release_initial_reservation(quota_state, identity, operation):
    store, asset = quota_state
    observations = McpObservations(store)
    watch = observations.begin(identity, asset["id"], [])
    owner = observations.claim(identity, watch["id"])
    before = set_exact_quotas(store, identity)
    observations.check(identity, watch["id"], owner, renew=True)
    if operation == "cancel":
        observations.stop(identity, asset["id"], watch["id"])
    else:
        observations.finish(identity, watch["id"], owner, error_code="interrupted")
    job = store.get_job(identity, watch["id"])
    assert job["state"] == ("cancelled" if operation == "cancel" else "failed")
    assert job["result"] is None
    assert store.storage_usage(identity)["personal"]["metadata_bytes"] < before["personal"]["metadata_bytes"]


@pytest.mark.parametrize("operation", ["finish", "cancel"])
def test_activity_at_exact_quota_can_release_initial_reservation(quota_state, identity, operation):
    store, asset = quota_state
    activities = McpActivities(store)
    job_id = activities.begin(identity, asset["id"], "tool", "synthetic", None)
    before = set_exact_quotas(store, identity)
    activities.check(identity, job_id, renew=True)
    if operation == "cancel":
        activities.cancel(identity, job_id)
    else:
        activities.finish(identity, job_id, succeeded=False, error_code="interrupted")
    job = store.get_job(identity, job_id)
    assert job["state"] == ("cancelled" if operation == "cancel" else "failed")
    assert job["result"] is None
    assert store.storage_usage(identity)["personal"]["metadata_bytes"] < before["personal"]["metadata_bytes"]


@pytest.mark.asyncio
async def test_quota_failure_acquiring_rpc_slot_still_finalizes_activity(quota_state, identity):
    store, asset = quota_state
    runtime = McpRuntime(store, None)
    config = McpConfig.model_validate(asset["config"])
    with pytest.raises(ExtensionQuotaExceeded):
        async with tracked_activity(store, identity, asset["id"], "tool", "synthetic", None):
            set_exact_quotas(store, identity)
            async with runtime._slot(identity, asset, config):
                pytest.fail("RPC slot unexpectedly acquired at exact quota")
    activity = McpActivities(store).list(identity)[0]
    assert activity["state"] == "failed"
    assert store.get_job(identity, activity["id"])["result"] is None
    with store.connection() as sql:
        assert sql.execute("SELECT count(*) FROM extension_leases WHERE purpose='mcp-call'").fetchone()[0] == 0


def test_active_watch_reserves_future_result_growth_at_exact_quota(quota_state, identity):
    store, asset = quota_state
    observations = McpObservations(store)
    watch = observations.begin(identity, asset["id"], [])
    owner = observations.claim(identity, watch["id"])
    observations.record(identity, watch["id"], owner, {"event_count": 0})
    set_exact_quotas(store, identity)
    revision = store.catalog_revision(identity, asset["id"])
    observations.record(identity, watch["id"], owner, {"event_count": 10}, invalidate=True, disable_tools=True)
    assert store.catalog_revision(identity, asset["id"]) == revision + 1
    assert store.get_catalog(identity, asset["id"])["stale"]
    observations.finish(identity, watch["id"], owner, error_code="storage_or_contract_error")
    job = store.get_job(identity, watch["id"])
    assert job["state"] == "failed"
    assert job["result"] == {"event_count": 10}
    assert "reservation" not in job["result"]


@pytest.mark.asyncio
async def test_worker_initial_read_error_terminates_only_that_watch(quota_state, identity, monkeypatch):
    import sqlite3
    from core.extensions.observation import observation_worker
    store, asset = quota_state
    observations = McpObservations(store)
    watch = observations.begin(identity, asset["id"], [])
    original = store.get_job
    calls = 0

    def fail_once(scope, job_id):
        nonlocal calls
        if job_id == watch["id"] and calls == 0:
            calls += 1
            raise sqlite3.OperationalError("synthetic initial read failure")
        return original(scope, job_id)

    monkeypatch.setattr(store, "get_job", fail_once)
    with anyio.fail_after(3):
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(observation_worker, store, None)
            while original(identity, watch["id"])["state"] != "failed":
                await anyio.sleep(0.02)
            await anyio.sleep(0.05)
            assert calls == 1
            assert original(identity, watch["id"])["error_code"] == "storage_or_contract_error"
            tasks.cancel_scope.cancel()


def test_active_activity_reserves_numbers_and_closes_leg_at_exact_quota(quota_state, identity):
    store, asset = quota_state
    activities = McpActivities(store)
    job_id = activities.begin(identity, asset["id"], "tool", "synthetic", None)
    activities.open_leg(identity, job_id, 1)
    set_exact_quotas(store, identity)
    activities.progress(identity, job_id, 999, 1000, 1)
    activities.close_leg(identity, job_id, 1)
    activities.progress(identity, job_id, 1000, 1000, 1)
    assert activities.list(identity)[0]["progress"] == 999
    activities.finish(identity, job_id, succeeded=True)
    assert activities.list(identity)[0]["state"] == "succeeded"


@pytest.mark.asyncio
async def test_tcp_tools_notice_at_exact_quota_still_invalidates_catalog_and_policy(ack_peer, extensions, identity, monkeypatch):
    base, control, _ = ack_peer
    control["honored"] = types.SubscriptionFilter(tools_list_changed=True)
    asset, observer, watch = await prepare_watch(extensions, identity, base)
    catalog = extensions.store.get_catalog(identity, asset["id"])["catalog"]
    tool = next(item for item in catalog["tools"] if item["name"] == "write")
    extensions.store.set_tool_policy(identity, asset["id"], "write", schema_digest=definition_digest(tool),
                                     enabled=True, require_approval=True, risk="write")
    original_record = observer.observations.record

    def start_at_nine(scope, job_id, owner, result, **kwargs):
        if not result["event_count"]:
            result["event_count"] = 9
        return original_record(scope, job_id, owner, result, **kwargs)

    monkeypatch.setattr(observer.observations, "record", start_at_nine)
    async with running_owner(observer, identity, watch) as task:
        await wait_for(lambda: observer.observations.view(identity, watch["id"])["catalog_snapshot"], task)
        set_exact_quotas(extensions.store, identity)
        ctx = control["context"]
        await ctx.session.send_notification(
            types.ToolListChangedNotification(params={"_meta": {SUBSCRIPTION_META: ctx.request_id}}),
            related_request_id=ctx.request_id,
        )
        await wait_for(lambda: extensions.store.get_catalog(identity, asset["id"])["stale"], task)
        assert not extensions.store.tool_policy(identity, asset["id"], "write")["enabled"]
        view = observer.observations.view(identity, watch["id"])
        assert view["event_count"] >= 10 and view["state"] == "running"
