"""Refresh generation must not revoke a sibling's frozen authorization."""

# ruff: noqa: F811 -- imported pytest fixtures.
import asyncio
import json
import time

import anyio
import httpx2
import pytest

pytestmark = pytest.mark.slow

from core.extensions.mcp_runtime import definition_digest
from core.extensions.observation import McpObserver
from core.extensions.config import McpConfig
from core.extensions.machine_auth import machine_provider
from core.extensions.oauth import AuthorizationRequired, DurableProvider, TokenStorage
from core.extensions.store import ExtensionConflict, ExtensionPermissionError
from tests.test_extensions_mcp import authorize, connection, extensions, identity, peer  # noqa: F401
from tests.test_extensions_observation_protocol import observable, owner_task, wait_for  # noqa: F401
from tests.test_extensions_input_protocol import (  # noqa: F401
    interactive, prepare, invocation, pending, answer, assert_clean,
)


async def refresh_in_sibling(service, scope, asset_id):
    stored = json.loads(service.vault.get(scope, asset_id, "oauth.tokens"))
    stored["expires_at"] = time.time() - 10
    service.vault.put(scope, asset_id, {"oauth.tokens": json.dumps(stored)}, invalidate=False)
    await service.mcp.discover(scope, asset_id)


@pytest.mark.asyncio
async def test_frozen_connection_accepts_sibling_refresh(peer, extensions, identity):
    base, _server, events = peer
    asset = connection(extensions, identity, base, auth=True)
    await authorize(extensions, identity, asset, peer)
    async with extensions.mcp.connect(identity, asset["id"]) as (client, _http, _storage, _asset, _config):
        await refresh_in_sibling(extensions, identity, asset["id"])
        assert (await client.list_tools()).tools
    assert events["refreshes"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["tool", "resource", "prompt"])
async def test_active_rpc_survives_sibling_refresh(peer, extensions, identity, kind):
    base, server, events = peer
    entered, release = asyncio.Event(), asyncio.Event()
    target_method = {"tool": "tools/call", "resource": "resources/read", "prompt": "prompts/get"}[kind]

    async def hold(ctx, call_next):
        if ctx.method == target_method:
            entered.set()
            await release.wait()
        return await call_next(ctx)

    server.middleware.append(hold)
    asset = connection(extensions, identity, base, auth=True)
    await authorize(extensions, identity, asset, peer)
    catalog = await extensions.mcp.discover(identity, asset["id"])
    if kind == "tool":
        tool = next(value for value in catalog["tools"] if value["name"] == "write")
        digest = definition_digest(tool)
        extensions.store.set_tool_policy(identity, asset["id"], "write", schema_digest=digest,
                                         enabled=True, require_approval=True, risk="write")
        operation = extensions.mcp.call_tool(identity, asset["id"], "write", {"value": 4}, expected_digest=digest,
                                             approval_requester=lambda _: "approve")
    else:
        operation = extensions.mcp.read(identity, asset["id"], kind,
                                       catalog["resources"][0]["uri"] if kind == "resource" else "greeting",
                                       None if kind == "resource" else {"name": "Alice"})
    task = asyncio.create_task(operation)
    try:
        with anyio.fail_after(5):
            await entered.wait()
        await refresh_in_sibling(extensions, identity, asset["id"])
        await anyio.sleep(0.4)  # Exercise the real 250ms revocation watcher.
        release.set()
        assert await task
        assert events["refreshes"] == 1
    finally:
        release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_listener_survives_sibling_refresh(observable, peer, extensions, identity):
    base, observed, _emit = observable
    asset = connection(extensions, identity, base, auth=True)
    await authorize(extensions, identity, asset, peer)
    catalog = await extensions.mcp.discover(identity, asset["id"])
    uri = next(value["uri"] for value in catalog["resources"] if value["uri"].endswith("://watched"))
    observer = McpObserver(extensions.mcp)
    watch = observer.observations.begin(identity, asset["id"], [uri])
    async with owner_task(observer, identity, watch["id"]) as task:
        await wait_for(lambda: observer.observations.view(identity, watch["id"])["resource_snapshots"], task=task)
        await refresh_in_sibling(extensions, identity, asset["id"])
        await anyio.sleep(0.5)
        assert not task.done(), observer.observations.view(identity, watch["id"])
        assert observer.observations.view(identity, watch["id"])["state"] == "running"
        assert observed["listen"] == 1


@pytest.mark.asyncio
async def test_valid_cached_token_does_not_lock_entire_initialize(peer, extensions, identity, monkeypatch):
    from core.extensions import mcp_runtime
    base, _server, _events = peer
    asset = connection(extensions, identity, base, auth=True)
    await authorize(extensions, identity, asset, peer)
    entered, both, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    count = 0

    enter = mcp_runtime.Client.__aenter__

    async def hold(client):
        nonlocal count
        count += 1
        entered.set()
        if count == 2:
            both.set()
        await release.wait()
        return await enter(client)

    monkeypatch.setattr(mcp_runtime.Client, "__aenter__", hold)

    async def connect_once():
        async with extensions.mcp.connect(identity, asset["id"]):
            return True

    first = asyncio.create_task(connect_once())
    second = None
    try:
        with anyio.fail_after(5):
            await entered.wait()
        second = asyncio.create_task(connect_once())
        with anyio.move_on_after(2):
            await both.wait()
        assert both.is_set(), "a cached token held the OAuth mutex throughout MCP initialize"
    finally:
        release.set()
        outcomes = await asyncio.gather(*[value for value in (first, second) if value], return_exceptions=True)
    assert outcomes == [True, True], [type(value).__name__ for value in outcomes]


@pytest.mark.asyncio
@pytest.mark.parametrize("auth", ["oauth", "client-credentials"])
@pytest.mark.parametrize("status", [401, 403])
async def test_explicit_scope_challenge_is_not_metadata_default(extensions, identity, monkeypatch, auth, status):
    monkeypatch.setenv("TC_STUDIO_PUBLIC_URL", "https://studio.example")
    config = McpConfig(url="https://resource.example/mcp", auth_type=auth, client_id="review-client",
                       oauth_issuer="https://auth.example", scopes=["read"], token_endpoint_auth_method="client_secret_post")
    asset = extensions.save_mcp(identity, name="challenge", config=config.model_dump())
    asset = extensions.vault.put(identity, asset["id"], {"client_secret": "fixture-only"})
    lease = extensions.store.acquire_lease(identity, asset["id"], "oauth")
    storage = TokenStorage(extensions.store, extensions.vault, identity, asset["id"], lease_id=lease["lease_id"],
                           expected_version=asset["version"], config=config)
    provider = DurableProvider(storage, config, allow_authorization=True) if auth == "oauth" else machine_provider(storage, config)
    requested = []

    async def resolve(*_args):
        return "93.184.216.34"

    monkeypatch.setattr("core.extensions.oauth.NetworkPolicy.resolve", resolve)

    def respond(request):
        requested.append(request.url.path)
        if request.url.host == "resource.example" and request.url.path == "/mcp":
            return httpx2.Response(status, headers={"WWW-Authenticate": 'Bearer error="insufficient_scope", scope="read write"'})
        if request.url.path == "/.well-known/oauth-protected-resource":
            return httpx2.Response(200, json={"resource": config.url, "authorization_servers": [config.oauth_issuer],
                                             "scopes_supported": ["read", "write"]})
        if request.url.path == "/.well-known/oauth-authorization-server":
            return httpx2.Response(200, json={"issuer": config.oauth_issuer, "token_endpoint": config.oauth_issuer + "/token",
                "authorization_endpoint": config.oauth_issuer + "/authorize", "response_types_supported": ["code"],
                "scopes_supported": ["read", "write"]})
        if request.url.path == "/token":
            return httpx2.Response(200, json={"access_token": "fixture-only", "token_type": "Bearer", "expires_in": 60, "scope": "read"})
        return httpx2.Response(404)

    try:
        async with httpx2.AsyncClient(transport=httpx2.MockTransport(respond), auth=provider) as http:
            with pytest.raises(AuthorizationRequired, match="额外 scope") as caught:
                await http.get(config.url)
        assert caught.value.authorization_url is None
        assert "/token" not in requested
    finally:
        extensions.store.release_lease(identity, asset["id"], "oauth", lease["lease_id"])


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["explicit_credentials", "disable", "static_generation"])
async def test_active_rpc_still_stops_on_explicit_revocation_or_static_generation(peer, extensions, identity, change):
    base, server, _events = peer
    entered, release = asyncio.Event(), asyncio.Event()
    oauth = change != "static_generation"
    if oauth:
        asset = connection(extensions, identity, base, auth=True)
        await authorize(extensions, identity, asset, peer)
    else:
        asset = extensions.save_mcp(identity, name="static fence", config={"url": base + "/http/mcp", "auth_type": "bearer"})
        extensions.vault.put(identity, asset["id"], {"token": "static-initial"})
    catalog = await extensions.mcp.discover(identity, asset["id"])

    async def hold(ctx, call_next):
        if ctx.method == "resources/read":
            entered.set()
            await release.wait()
        return await call_next(ctx)

    server.middleware.append(hold)
    task = asyncio.create_task(extensions.mcp.read(identity, asset["id"], "resource", catalog["resources"][0]["uri"]))
    try:
        with anyio.fail_after(5):
            await entered.wait()
        current = extensions.store.get_asset(identity, asset["id"])
        if change == "disable":
            extensions.save_mcp(identity, asset_id=asset["id"], expected_version=current["version"],
                                name=current["name"], config=current["config"], enabled=False)
        else:
            extensions.vault.put(identity, asset["id"],
                                 {"client_secret" if oauth else "token": "explicit-replacement"},
                                 invalidate_config=oauth)
        with anyio.fail_after(5), pytest.raises((ExtensionConflict, ExtensionPermissionError)):
            await task
    finally:
        release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_frozen_oauth_listener_still_stops_after_manual_credential_edit(observable, peer, extensions, identity):
    base, _observed, _emit = observable
    asset = connection(extensions, identity, base, auth=True)
    await authorize(extensions, identity, asset, peer)
    catalog = await extensions.mcp.discover(identity, asset["id"])
    uri = next(value["uri"] for value in catalog["resources"] if value["uri"].endswith("://watched"))
    observer = McpObserver(extensions.mcp)
    watch = observer.observations.begin(identity, asset["id"], [uri])
    async with owner_task(observer, identity, watch["id"]) as task:
        await wait_for(lambda: observer.observations.view(identity, watch["id"])["resource_snapshots"], task=task)
        extensions.vault.put(identity, asset["id"], {"client_secret": "manual-replacement"})
        with anyio.fail_after(5):
            await task
        result = observer.observations.view(identity, watch["id"])
        assert result["state"] == "failed" and result["error_code"] == "connection_changed"


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["auto", "legacy"])
async def test_pending_input_survives_sibling_refresh_and_resumes_once(interactive, extensions, identity, peer, mode):
    _base, _server, observed = interactive
    asset, digest, responder = await prepare(interactive, extensions, identity, mode, "streamable-http", auth=True, peer=peer)
    async with invocation(extensions, identity, asset, digest) as task:
        request = await pending(responder, identity, task)
        await refresh_in_sibling(extensions, identity, asset["id"])
        await anyio.sleep(0.4)
        assert not task.done()
        await answer(responder, identity, request, "accept")
        with anyio.fail_after(8):
            result = await task
        assert result["structuredContent"]["confirmed"] is True
    assert observed["effects"] == 1
    assert len(observed["calls"]) == (1 if mode == "legacy" else 2)
    assert_clean(extensions)
