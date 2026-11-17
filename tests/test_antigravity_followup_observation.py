"""Reconnect groups and unrequested notices exercise the observer's real loops."""

# ruff: noqa: F811 -- imported pytest fixtures.
import asyncio

import anyio
from mcp.client.subscriptions import ResourceUpdated, Subscription, SubscriptionLost
import pytest

from core.extensions.mcp_runtime import McpRuntime
from core.extensions.observation import McpObserver, WatchDisconnected
from core.extensions.store import ExtensionConflict
from tests.test_extensions_observation import state  # noqa: F401
from tests.test_extensions_mcp import connection, extensions, identity, peer  # noqa: F401
from tests.test_extensions_observation_protocol import observable, owner_task, wait_for  # noqa: F401


@pytest.mark.asyncio
@pytest.mark.parametrize("mixed", [False, True])
async def test_multiple_nested_peer_errors_reconnect_only_when_all_are_retryable(state, monkeypatch, mixed):
    store, scope, asset, _catalog = state
    observer = McpObserver(McpRuntime(store, None))
    watch = observer.observations.begin(scope, asset["id"], [])
    owner = observer.observations.claim(scope, watch["id"])
    calls = 0

    async def attempt(*_args):
        nonlocal calls
        calls += 1
        if calls == 1:
            second = ExtensionConflict("fixture revocation") if mixed else WatchDisconnected()
            raise ExceptionGroup("fixture", [SubscriptionLost(), ExceptionGroup("nested", [second])])

    monkeypatch.setattr(observer, "_attempt", attempt)
    await observer.run(scope, watch["id"], owner)
    result = observer.observations.view(scope, watch["id"])
    if mixed:
        assert calls == 1 and result["error_code"] == "connection_changed"
    else:
        assert calls == 2 and result["state"] == "succeeded" and result["reconnects"] == 1


@pytest.mark.asyncio
async def test_modern_unsolicited_resource_uri_does_not_spend_notice_budget(observable, extensions, identity, monkeypatch):
    base, observed, _emit = observable
    asset = connection(extensions, identity, base)
    catalog = await extensions.mcp.discover(identity, asset["id"])
    uri = next(value["uri"] for value in catalog["resources"] if value["uri"].endswith("://watched"))
    release, delivered = asyncio.Event(), asyncio.Event()

    async def events(_subscription):
        await release.wait()
        yield ResourceUpdated(uri="review://not-subscribed")
        delivered.set()
        await anyio.sleep_forever()

    monkeypatch.setattr(Subscription, "__aiter__", events)
    observer = McpObserver(extensions.mcp)
    watch = observer.observations.begin(identity, asset["id"], [uri])
    async with owner_task(observer, identity, watch["id"]) as task:
        await wait_for(lambda: observer.observations.view(identity, watch["id"])["resource_snapshots"], task=task)
        reads = observed["reads"]
        release.set()
        await delivered.wait()
        await anyio.sleep(0.6)
        assert observer.observations.view(identity, watch["id"])["event_count"] == 0
        assert observed["reads"] == reads


@pytest.mark.asyncio
async def test_legacy_unsolicited_resource_uri_does_not_spend_notice_budget(observable, extensions, identity):
    base, observed, _emit = observable
    asset = connection(extensions, identity, base, mode="legacy")
    catalog = await extensions.mcp.discover(identity, asset["id"])
    uri = next(value["uri"] for value in catalog["resources"] if value["uri"].endswith("://watched"))
    observer = McpObserver(extensions.mcp)
    watch = observer.observations.begin(identity, asset["id"], [uri])
    async with owner_task(observer, identity, watch["id"]) as task:
        await wait_for(lambda: observer.observations.view(identity, watch["id"])["resource_snapshots"], task=task)
        reads = observed["reads"]
        await observed["sessions"][-1].send_resource_updated("review://not-subscribed")
        await anyio.sleep(0.6)
        assert observer.observations.view(identity, watch["id"])["event_count"] == 0
        assert observed["reads"] == reads
