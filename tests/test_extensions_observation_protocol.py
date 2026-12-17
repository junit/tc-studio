# ruff: noqa: F811 -- pytest resolves imported fixtures by parameter name.
import asyncio
import json
import time
from contextlib import asynccontextmanager

import anyio
import pytest
import pytest_asyncio

pytestmark = pytest.mark.slow
from mcp import types
from mcp.server.mcpserver import Context
from mcp.shared.exceptions import MCPError

from core.extensions.mcp_runtime import definition_digest
from core.extensions.observation import McpObserver
from core.extensions.observation_store import McpActivities
from core.extensions.store import ExtensionConflict, ExtensionPermissionError
from tests.test_extensions_mcp import authorize, connection, extensions, identity, peer  # noqa: F401 -- imported pytest fixtures


@pytest_asyncio.fixture
async def observable(peer):
    base, server, _events = peer
    observed = {"body": "private-resource-v1", "reads": 0, "calls": 0, "sessions": [], "unsubscribed": 0, "listen": 0, "pings": 0}
    observed["close_listen"] = server._lowlevel_server.get_request_handler("subscriptions/listen").handler.close
    observed["server"] = server

    async def subscribed(ctx, _params):
        observed["sessions"].append(ctx.session)
        return types.EmptyResult()

    async def unsubscribed(_ctx, _params):
        observed["unsubscribed"] += 1
        return types.EmptyResult()

    server._lowlevel_server.add_request_handler("resources/subscribe", types.SubscribeRequestParams, subscribed)
    server._lowlevel_server.add_request_handler("resources/unsubscribe", types.UnsubscribeRequestParams, unsubscribed)

    async def observe(ctx, call_next):
        if ctx.method == "subscriptions/listen":
            observed["listen"] += 1
        if ctx.method == "ping":
            observed["pings"] += 1
        resource_progress = ctx.method == "resources/read" and (ctx.params or {}).get("uri") == "synthetic://watched"
        if resource_progress:
            await ctx.session.report_progress(0, 2, "private-resource-progress-message")
            await anyio.sleep(0.3)
        result = await call_next(ctx)
        if resource_progress:
            await ctx.session.report_progress(1, 2, "private-resource-progress-message")
        if ctx.method == "initialize":
            for key in ("tools", "resources", "prompts"):
                result["capabilities"][key]["listChanged"] = True
            result["capabilities"]["resources"]["subscribe"] = True
        return result
    server.middleware.append(observe)

    @server.resource("synthetic://watched")
    async def watched() -> str:
        observed["reads"] += 1
        return observed["body"]

    @server.prompt()
    async def watched_prompt(ctx: Context) -> str:
        await ctx.report_progress(1, 2, "private-prompt-progress-message")
        await anyio.sleep(0.3)
        await ctx.report_progress(2, 2)
        return "private-prompt-body"

    @server.tool()
    async def progressing(value: int, ctx: Context) -> dict:
        observed["calls"] += 1
        await ctx.report_progress(0, 2, "private-tool-progress-message")
        await anyio.sleep(0.5)
        await ctx.report_progress(1, 2, "private-tool-progress-message")
        await anyio.sleep(0.5)
        await ctx.report_progress(2, 2)
        return {"value": value, "body": "private-tool-body"}

    @server.tool()
    async def announce(kind: str, ctx: Context) -> str:
        if kind == "tools":
            await ctx.notify_tools_changed()
        elif kind == "resource":
            await ctx.notify_resource_updated("synthetic://watched")
        elif kind == "resources":
            await ctx.notify_resources_changed()
        else:
            await ctx.notify_prompts_changed()
        return "sent"

    async def emit(kind, mode):
        if mode == "legacy":
            session = observed["sessions"][-1]
            if kind == "tools":
                await session.send_tool_list_changed()
            elif kind == "resource":
                await session.send_resource_updated("synthetic://watched")
            elif kind == "resources":
                await session.send_resource_list_changed()
            else:
                await session.send_prompt_list_changed()
        else:
            await server.call_tool("announce", {"kind": kind})

    return base, observed, emit


async def wait_for(predicate, *, task=None):
    with anyio.fail_after(10):
        while True:
            value = predicate()
            if value:
                return value
            if task and task.done():
                await task
                pytest.fail("owner finished before the expected observable state")
            await anyio.sleep(0.02)


@asynccontextmanager
async def owner_task(observer, scope, job_id):
    owner = observer.observations.claim(scope, job_id)
    assert owner
    task = asyncio.create_task(observer.run(scope, job_id, owner))
    try:
        yield task
    finally:
        observer.observations.stop(scope, observer.observations.store.get_job(scope, job_id)["asset_id"], job_id)
        try:
            await asyncio.wait_for(asyncio.shield(task), 5)
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("external_edit", [False, True])
async def test_listener_oauth_initialization_heartbeat_allows_only_owned_refresh(observable, peer, extensions, identity, monkeypatch, external_edit):
    from core.extensions.oauth import TokenStorage
    base, observed, _emit = observable
    saved = connection(extensions, identity, base, auth=True)
    await authorize(extensions, identity, saved, peer)
    await extensions.mcp.discover(identity, saved["id"])
    raw = json.loads(extensions.vault.get(identity, saved["id"], "oauth.tokens"))
    raw["expires_at"] = time.time() - 10
    extensions.vault.put(identity, saved["id"], {"oauth.tokens": json.dumps(raw)}, invalidate=False)
    refreshed = asyncio.Event()
    original = TokenStorage.set_tokens

    async def delayed(self, tokens):
        await original(self, tokens)
        refreshed.set()
        # Force the heartbeat into the gap between the token commit and the
        # listener's post-initialize baseline bridge.
        await anyio.sleep(3.2)
    monkeypatch.setattr(TokenStorage, "set_tokens", delayed)
    observer = McpObserver(extensions.mcp)
    watch = observer.observations.begin(identity, saved["id"], ["synthetic://watched"])
    async with owner_task(observer, identity, watch["id"]) as task:
        with anyio.fail_after(10):
            await refreshed.wait()
        if external_edit:
            extensions.vault.put(identity, saved["id"], {"synthetic": "replacement"})
            with anyio.fail_after(5):
                await task
            assert observer.observations.view(identity, watch["id"])["state"] == "failed"
            assert observed["listen"] == observed["reads"] == 0
        else:
            initial = await wait_for(lambda: (value if (value := observer.observations.view(identity, watch["id"]))["resource_snapshots"] else None), task=task)
            assert initial["state"] == "running" and observed["listen"] == 1
        asset, config = extensions.mcp.asset(identity, saved["id"])
        assert extensions.mcp.admission.view(identity, asset, config)["failures"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,transport", [("auto", "streamable-http"), ("legacy", "streamable-http"), ("legacy", "sse")])
async def test_tcp_observation_refetch_invalidates_tools_and_cleans_owner(observable, extensions, identity, mode, transport, monkeypatch):
    from mcp.client.session import ClientSession

    base, observed, emit = observable
    connections, unsubscribe_attempts, unsubscribe_outcomes = [], [], []
    connect = extensions.mcp.connect
    unsubscribe = ClientSession.unsubscribe_resource

    @asynccontextmanager
    async def tracked_connection(*args, **kwargs):
        async with connect(*args, **kwargs) as connected:
            connections.append(connected[1])
            yield connected

    async def tracked_unsubscribe(self, uri, **kwargs):
        unsubscribe_attempts.append(uri)
        try:
            result = await unsubscribe(self, uri, **kwargs)
        except BaseException as error:
            unsubscribe_outcomes.append(type(error))
            raise
        unsubscribe_outcomes.append("acknowledged")
        return result

    monkeypatch.setattr(extensions.mcp, "connect", tracked_connection)
    monkeypatch.setattr(ClientSession, "unsubscribe_resource", tracked_unsubscribe)
    saved = connection(extensions, identity, base, mode=mode, transport=transport)
    catalog = await extensions.mcp.discover(identity, saved["id"])
    tool = next(item for item in catalog["tools"] if item["name"] == "write")
    extensions.store.set_tool_policy(identity, saved["id"], "write", schema_digest=definition_digest(tool), enabled=True, require_approval=True, risk="write")
    observer = McpObserver(extensions.mcp)
    watch = observer.observations.begin(identity, saved["id"], ["synthetic://watched"])
    async with owner_task(observer, identity, watch["id"]) as task:
        initial = await wait_for(lambda: (value if (value := observer.observations.view(identity, watch["id"]))["resource_snapshots"] else None), task=task)
        assert initial["protocol"] == ("2025-11-25" if mode == "legacy" else "2026-07-28")
        first = initial["resource_snapshots"][0]["digest"]
        observed["body"] = "private-resource-v2"
        for _ in range(20):
            await emit("resource", mode)
        changed = await wait_for(lambda: (value if (value := observer.observations.view(identity, watch["id"]))["resource_snapshots"][0]["digest"] != first else None), task=task)
        assert changed["event_count"] >= 1 and observed["reads"] >= 2
        assert changed["event_count"] < 20  # identical notifications were coalesced
        assert not extensions.store.get_catalog(identity, saved["id"])["stale"]
        await emit("tools", mode)
        await wait_for(lambda: extensions.store.get_catalog(identity, saved["id"])["stale"], task=task)
        assert not extensions.store.tool_policy(identity, saved["id"], "write")["enabled"]
        with pytest.raises(ExtensionConflict):
            await extensions.mcp.call_tool(identity, saved["id"], "write", {"value": 1}, expected_digest=definition_digest(tool))
        await extensions.mcp.discover(identity, saved["id"])
        assert not extensions.store.tool_policy(identity, saved["id"], "write")["enabled"]
    assert observer.observations.view(identity, watch["id"])["state"] == "cancelled"
    assert connections and all(http.is_closed for http in connections)
    if mode == "legacy":
        assert unsubscribe_attempts == ["synthetic://watched"]
        assert len(unsubscribe_outcomes) == 1
        if unsubscribe_outcomes == ["acknowledged"]:
            assert observed["unsubscribed"] == 1
        else:
            assert issubclass(unsubscribe_outcomes[0], (
                asyncio.CancelledError, TimeoutError, MCPError, anyio.ClosedResourceError, anyio.BrokenResourceError,
            ))
    # Both HTTP and SSE use SDK background writers which can be cancelled
    # before the shielded cleanup RPC. Assert its actual outcome, local close
    # and lease release; remote acknowledgement is best effort on cancellation.
    job = extensions.store.get_job(identity, watch["id"])
    assert "private-resource" not in json.dumps(job)
    with extensions.store.connection() as sql:
        assert sql.execute("SELECT count(*) FROM extension_leases WHERE purpose='mcp-call' AND expires_at>strftime('%s','now')").fetchone()[0] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["auto", "legacy"])
async def test_one_resource_notice_is_not_multiplied_by_subscription_count(observable, extensions, identity, mode):
    base, observed, emit = observable
    second_uri = "fixture://second-resource"

    @observed["server"].resource(second_uri)
    async def second_resource() -> str:
        return "second fixture resource"

    saved = connection(extensions, identity, base, mode=mode)
    await extensions.mcp.discover(identity, saved["id"])
    observer = McpObserver(extensions.mcp)
    watch = observer.observations.begin(identity, saved["id"], ["synthetic://watched", second_uri])
    async with owner_task(observer, identity, watch["id"]) as task:
        await wait_for(lambda: len(observer.observations.view(identity, watch["id"])["resource_snapshots"]) == 2, task=task)
        await emit("resource", mode)
        view = await wait_for(lambda: (value if (value := observer.observations.view(identity, watch["id"]))["event_count"] else None), task=task)
        assert view["event_count"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["auto", "legacy"])
@pytest.mark.parametrize("kind,name", [("tool", "progressing"), ("resource", "synthetic://watched"), ("prompt", "watched_prompt")])
async def test_tcp_progress_for_all_invocations_has_numeric_private_activity(observable, extensions, identity, mode, kind, name):
    base, observed, _emit = observable
    saved = connection(extensions, identity, base, mode=mode)
    catalog = await extensions.mcp.discover(identity, saved["id"])
    if kind == "tool":
        tool = next(item for item in catalog["tools"] if item["name"] == name)
        extensions.store.set_tool_policy(identity, saved["id"], name, schema_digest=definition_digest(tool), enabled=True, require_approval=False, risk="read")
        call = extensions.mcp.call_tool(identity, saved["id"], name, {"value": 42}, expected_digest=definition_digest(tool), input_context={"run_id": "run-progress", "bot_id": "public"})
    else:
        call = extensions.mcp.read(identity, saved["id"], kind, name, input_context={"run_id": "run-progress", "bot_id": "public"})
    task = asyncio.create_task(call)
    activities = McpActivities(extensions.store)
    try:
        active = await wait_for(lambda: next((item for item in activities.list(identity, bot_id="public") if item["progress"] is not None), None), task=task)
        assert active["total"] == 2
        await task
        final = activities.list(identity, run_id="run-progress")[0]
        assert final["state"] == "succeeded" and final["progress"] >= active["progress"]
        raw = extensions.store.get_job(identity, active["id"])
        assert "private-" not in json.dumps(raw)
        if kind == "tool":
            assert observed["calls"] == 1
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_tcp_cancel_activity_from_second_store_stops_request_without_replay(observable, extensions, identity):
    base, observed, _ = observable
    from core.extensions.store import ExtensionStore
    saved = connection(extensions, identity, base)
    catalog = await extensions.mcp.discover(identity, saved["id"])
    tool = next(item for item in catalog["tools"] if item["name"] == "progressing")
    extensions.store.set_tool_policy(identity, saved["id"], "progressing", schema_digest=definition_digest(tool), enabled=True, require_approval=False, risk="read")
    task = asyncio.create_task(extensions.mcp.call_tool(identity, saved["id"], "progressing", {"value": 1}, expected_digest=definition_digest(tool)))
    activities = McpActivities(ExtensionStore(extensions.store.path))
    try:
        active = await wait_for(lambda: next((item for item in activities.list(identity) if item["progress"] is not None), None), task=task)
        activities.cancel(identity, active["id"])
        with pytest.raises(ExtensionPermissionError):
            await task
        assert activities.list(identity)[0]["state"] == "cancelled"
        assert observed["calls"] == 1
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_tcp_graceful_close_drains_last_notice_before_relisten(observable, extensions, identity):
    base, observed, emit = observable
    saved = connection(extensions, identity, base)
    catalog = await extensions.mcp.discover(identity, saved["id"])
    tool = next(item for item in catalog["tools"] if item["name"] == "write")
    extensions.store.set_tool_policy(identity, saved["id"], "write", schema_digest=definition_digest(tool), enabled=True, require_approval=True, risk="write")
    observer = McpObserver(extensions.mcp)
    watch = observer.observations.begin(identity, saved["id"], [])
    async with owner_task(observer, identity, watch["id"]) as task:
        await wait_for(lambda: observer.observations.view(identity, watch["id"])["catalog_snapshot"], task=task)
        await emit("tools", "auto")
        observed["close_listen"]()
        value = await wait_for(lambda: (value if (value := observer.observations.view(identity, watch["id"]))["reconnects"] >= 1 and value["state"] == "running" else None), task=task)
        assert value["event_count"] >= 1 and value["catalog_stale"]
        assert not extensions.store.tool_policy(identity, saved["id"], "write")["enabled"]
        assert observed["listen"] == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", ["streamable-http", "sse"])
async def test_tcp_legacy_periodic_snapshot_detects_persistent_change_without_notification(observable, extensions, identity, monkeypatch, transport):
    from core.extensions import observation as module
    monkeypatch.setattr(module, "LEGACY_PING_SECONDS", 0.3)
    monkeypatch.setattr(module, "LEGACY_SNAPSHOT_SECONDS", 0.6)
    base, observed, _emit = observable
    saved = connection(extensions, identity, base, mode="legacy", transport=transport)
    catalog = await extensions.mcp.discover(identity, saved["id"])
    tool = next(item for item in catalog["tools"] if item["name"] == "write")
    extensions.store.set_tool_policy(identity, saved["id"], "write", schema_digest=definition_digest(tool), enabled=True, require_approval=True, risk="write")
    observer = McpObserver(extensions.mcp)
    watch = observer.observations.begin(identity, saved["id"], [])
    async with owner_task(observer, identity, watch["id"]) as task:
        await wait_for(lambda: observer.observations.view(identity, watch["id"])["catalog_snapshot"], task=task)
        @observed["server"].tool()
        def newly_added() -> str:
            return "not explicitly notified"
        await wait_for(lambda: extensions.store.get_catalog(identity, saved["id"])["stale"], task=task)
        assert not extensions.store.tool_policy(identity, saved["id"], "write")["enabled"]
        assert observed["pings"] >= 1
        assert observer.observations.view(identity, watch["id"])["event_count"] == 0


@pytest.mark.asyncio
async def test_tcp_unsupported_watch_preserves_domain_error_and_never_reconnects(observable, extensions, identity):
    base, observed, _emit = observable
    async def no_changes(ctx, call_next):
        value = await call_next(ctx)
        if ctx.method == "initialize":
            for kind in ("tools", "resources", "prompts"):
                value["capabilities"][kind]["listChanged"] = False
        return value
    # Run after the fixture's capability decorator on the response path.
    observed["server"].middleware.insert(0, no_changes)
    saved = connection(extensions, identity, base, mode="legacy")
    await extensions.mcp.discover(identity, saved["id"])
    observer = McpObserver(extensions.mcp)
    watch = observer.observations.begin(identity, saved["id"], [])
    owner = observer.observations.claim(identity, watch["id"])
    with anyio.fail_after(5):
        await observer.run(identity, watch["id"], owner)
    final = observer.observations.view(identity, watch["id"])
    assert final["state"] == "failed" and final["error_code"] == "unsupported_or_budget"
    assert final["reconnects"] == 0
