import asyncio
import base64
import hashlib
import json
import multiprocessing
import socket
import time
from contextlib import asynccontextmanager
from urllib.parse import parse_qs, urlsplit

import anyio
from fastapi import FastAPI, Request
from mcp.server.mcpserver import MCPServer
from mcp.types import Completion
from mcp.client.auth.exceptions import OAuthFlowError
from pydantic import BaseModel
import pytest
import pytest_asyncio

pytestmark = pytest.mark.slow
from starlette.responses import JSONResponse
import uvicorn

from core.extensions.bundles import BundleStore
from core.extensions.mcp_runtime import definition_digest
from core.extensions.oauth import AuthorizationRequired, complete_authorization
from core.extensions.secrets import SecretVault
from core.extensions.service import ExtensionService
from core.extensions.store import ExtensionConflict, ExtensionPermissionError, ExtensionStore
from core.runtime_context import AuthScope


@pytest_asyncio.fixture
async def peer(monkeypatch):
    existing_tasks = set(asyncio.all_tasks())
    server = MCPServer("tc-synthetic-tests", version="1")
    events = {"writes": 0, "slow_started": 0, "slow_cancelled": 0, "codes": 0, "refreshes": 0, "tokens": {}, "challenge": None, "registrations": 0, "reject_call_response": False, "client_auth": None}

    class WriteOutput(BaseModel):
        value: int

    @server.tool()
    async def write(value: int) -> WriteOutput:
        """Synthetic write that records the number of invocations."""
        events["writes"] += 1
        return WriteOutput(value=value)

    @server.tool()
    async def slow(value: int) -> dict:
        """Synthetic cancellable request."""
        events["slow_started"] += 1
        try:
            await anyio.sleep(3)
        except anyio.get_cancelled_exc_class():
            events["slow_cancelled"] += 1
            raise
        return {"value": value}

    @server.resource("synthetic://report")
    def report() -> str:
        return "synthetic resource"

    @server.resource("synthetic://item/{name}")
    def item(name: str) -> str:
        return "Item " + name

    @server.completion()
    async def complete(ref, argument, context):
        return Completion(values=["Alice"] if argument.value.startswith("Al") else [])

    @server.prompt()
    def greeting(name: str) -> str:
        return "Hello " + name

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen(64)
    base = f"http://127.0.0.1:{sock.getsockname()[1]}"
    monkeypatch.setenv("TC_STUDIO_EXTENSION_PRIVATE_ORIGINS", base)
    monkeypatch.setenv("TC_STUDIO_PUBLIC_URL", "http://127.0.0.1:8080")
    http_app = server.streamable_http_app()

    @asynccontextmanager
    async def lifespan(_app):
        async with http_app.router.lifespan_context(http_app):
            yield

    app = FastAPI(lifespan=lifespan)

    class Protected:
        async def __call__(self, scope, receive, send):
            original_receive, original_send = receive, send
            if scope["type"] == "http":
                headers = dict(scope["headers"])
                token = headers.get(b"authorization", b"").decode().removeprefix("Bearer ")
                if events["tokens"].get(token, 0) <= time.time():
                    await JSONResponse({"error": "authorization_required"}, status_code=401, headers={
                        "WWW-Authenticate": f'Bearer resource_metadata="{base}/.well-known/oauth-protected-resource", scope="tools"',
                    })(scope, receive, send)
                    return
                if events["reject_call_response"] and scope["method"] == "POST":
                    body = b""
                    while True:
                        part = await receive()
                        body += part.get("body", b"")
                        if not part.get("more_body"):
                            break
                    delivered = False

                    async def replay():
                        nonlocal delivered
                        if not delivered:
                            delivered = True
                            return {"type": "http.request", "body": body}
                        return await original_receive()

                    async def reject(message):
                        if message["type"] == "http.response.start":
                            message = {**message, "status": 401}
                        await original_send(message)

                    receive = replay
                    if json.loads(body).get("method") == "tools/call":
                        send = reject
            await http_app(scope, receive, send)

    @app.get("/.well-known/oauth-protected-resource")
    async def prm():
        return {"resource": base + "/protected/mcp", "authorization_servers": [base + "/auth"], "scopes_supported": ["tools"]}

    @app.get("/.well-known/oauth-authorization-server/auth")
    @app.get("/auth/.well-known/oauth-authorization-server")
    async def metadata():
        return {
            "issuer": base + "/auth", "authorization_endpoint": base + "/auth/authorize",
            "token_endpoint": base + "/auth/token", "registration_endpoint": base + "/auth/register",
            "response_types_supported": ["code"], "grant_types_supported": ["authorization_code", "refresh_token"],
            "code_challenge_methods_supported": ["S256"], "token_endpoint_auth_methods_supported": ["none", "client_secret_basic", "client_secret_post"],
            "client_id_metadata_document_supported": True,
        }

    @app.post("/auth/register")
    async def register(request: Request):
        events["registrations"] += 1
        data = await request.json()
        return {**data, "client_id": "synthetic-dynamic-client"}

    @app.post("/auth/token")
    async def token(request: Request):
        data = await request.form()
        if events["client_auth"]:
            method, expected = events["client_auth"]
            if method == "client_secret_basic":
                assert request.headers.get("Authorization") == "Basic " + base64.b64encode(("synthetic-confidential:" + expected).encode()).decode()
            else:
                assert data.get("client_secret") == expected and data.get("client_id") == "synthetic-confidential"
        if data.get("grant_type") == "authorization_code":
            verifier = data.get("code_verifier", "")
            challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
            if data.get("code") != "synthetic-code" or challenge != events["challenge"]:
                return JSONResponse({"error": "invalid_grant"}, status_code=400)
            assert data.get("resource") == base + "/protected/mcp"
            events["codes"] += 1
        elif data.get("grant_type") == "refresh_token" and data.get("refresh_token") == "synthetic-refresh":
            events["refreshes"] += 1
            await anyio.sleep(0.1)
        else:
            return JSONResponse({"error": "invalid_grant"}, status_code=400)
        access = f"synthetic-access-{events['codes']}-{events['refreshes']}"
        events["tokens"][access] = time.time() + 30
        return {"access_token": access, "token_type": "Bearer", "refresh_token": "synthetic-refresh", "expires_in": 30, "scope": "tools"}

    class Capture:
        async def __call__(self, scope, receive, send):
            if scope["type"] == "http":
                events["headers"] = dict(scope["headers"])
            await http_app(scope, receive, send)

    app.mount("/http", Capture())
    app.mount("/protected", Protected())
    app.mount("/sse", server.sse_app())
    runner = uvicorn.Server(uvicorn.Config(app, log_level="critical", access_log=False, timeout_graceful_shutdown=1))
    task = asyncio.create_task(runner.serve(sockets=[sock]))
    try:
        with anyio.fail_after(5):
            while not runner.started:
                await anyio.sleep(0.01)
        yield base, server, events
    finally:
        runner.should_exit = True
        with anyio.fail_after(10):
            await task
        sock.close()
        # sse-starlette's process shutdown watcher outlives individual apps.
        # The synthetic tests create one event loop per test, so reap only the
        # watcher tasks created on this fixture's loop before it is destroyed.
        watchers = [task for task in asyncio.all_tasks() - existing_tasks
                    if getattr(task.get_coro(), "__name__", "") == "_shutdown_watcher"]
        for watcher in watchers:
            watcher.cancel()
        await asyncio.gather(*watchers, return_exceptions=True)


@pytest.fixture
def extensions(tmp_path):
    store = ExtensionStore(str(tmp_path / "app.db"))
    return ExtensionService(store, BundleStore(tmp_path / "blobs"), SecretVault(store, key=b"p" * 32))


@pytest.fixture
def identity():
    return AuthScope("issuer-a", "tenant-a", "alice")


def connection(extensions, identity, base, *, mode="auto", transport="streamable-http", auth=False):
    return extensions.save_mcp(identity, name="synthetic", config={
        "url": base + ("/protected/mcp" if auth else "/sse/sse" if transport == "sse" else "/http/mcp"),
        "mode": mode, "transport": transport, "auth_type": "oauth" if auth else "none",
        "client_id": "synthetic-preregistered" if auth else "", "call_timeout": 2,
        "scopes": ["tools"] if auth else [],
    })


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,transport", [("auto", "streamable-http"), ("legacy", "streamable-http"), ("legacy", "sse")])
async def test_real_http_and_sse_discovery_call_resources_prompts(peer, extensions, identity, mode, transport):
    base, _server, events = peer
    saved = connection(extensions, identity, base, mode=mode, transport=transport)
    catalog = await extensions.mcp.discover(identity, saved["id"])
    assert {item["name"] for item in catalog["tools"]} == {"write", "slow"}
    definition = next(item for item in catalog["tools"] if item["name"] == "write")
    digest = definition_digest(definition)
    with pytest.raises(ExtensionPermissionError):
        await extensions.mcp.call_tool(identity, saved["id"], "write", {"value": 5}, expected_digest=digest)
    extensions.store.set_tool_policy(identity, saved["id"], "write", schema_digest=digest, enabled=True, require_approval=True, risk="write")
    with pytest.raises(ExtensionPermissionError):
        await extensions.mcp.call_tool(identity, saved["id"], "write", {"value": 5}, expected_digest=digest)
    value = await extensions.mcp.call_tool(identity, saved["id"], "write", {"value": 5}, expected_digest=digest, approval_requester=lambda _: "approve")
    assert value["structuredContent"] == {"value": 5}
    assert events["writes"] == 1
    resource = await extensions.mcp.read(identity, saved["id"], "resource", "synthetic://report")
    assert resource["contents"][0]["text"] == "synthetic resource"
    prompt = await extensions.mcp.read(identity, saved["id"], "prompt", "greeting", {"name": "Alice"})
    assert "Hello Alice" in str(prompt)
    resource = await extensions.mcp.read(identity, saved["id"], "resource", "synthetic://item/Alice")
    assert resource["contents"][0]["text"] == "Item Alice"
    completion = await extensions.mcp.complete(identity, saved["id"], "resource-template", "synthetic://item/{name}", "name", "Al")
    assert completion["completion"]["values"] == ["Alice"]
    with extensions.store.connection() as db:
        assert db.execute("SELECT count(*) FROM extension_leases WHERE expires_at>?", (time.time(),)).fetchone()[0] == 0


@pytest.mark.asyncio
async def test_remote_definition_drift_denies_call(peer, extensions, identity):
    base, server, events = peer
    saved = connection(extensions, identity, base)
    catalog = await extensions.mcp.discover(identity, saved["id"])
    tool = next(item for item in catalog["tools"] if item["name"] == "write")
    digest = definition_digest(tool)
    extensions.store.set_tool_policy(identity, saved["id"], "write", schema_digest=digest, enabled=True, require_approval=True, risk="write")
    server.remove_tool("write")

    def new_write(value: int) -> dict:
        events["writes"] += 1
        return {"value": value}

    server.add_tool(new_write, name="write", description="Changed behavior must be reviewed")
    with pytest.raises(ExtensionConflict):
        await extensions.mcp.call_tool(identity, saved["id"], "write", {"value": 5}, expected_digest=digest, approval_requester=lambda _: "approve")
    assert events["writes"] == 0


@pytest.mark.asyncio
async def test_slash_prompt_uses_real_mcp_runtime_and_honors_stop(peer, extensions, identity, tmp_path, monkeypatch):
    import threading
    from types import SimpleNamespace
    from core.agent.bot_manager import BotManager
    from core.agent.commands import command_catalog, load_command, resolve_command
    from core.extensions.agent_tools import McpConnectionRun
    from core.runtime_context import capability_cancellation, runtime_auth_scope, runtime_is_operator

    base, server, events = peer

    @server.prompt()
    async def slow_prompt(topic: str) -> str:
        events["prompt_started"] = True
        await anyio.sleep(10)
        return topic

    saved = connection(extensions, identity, base)
    await extensions.mcp.discover(identity, saved["id"])
    monkeypatch.setattr(ExtensionService, "for_manager", classmethod(lambda cls, manager: extensions))
    token, operator = runtime_auth_scope.set(identity), runtime_is_operator.set(True)
    try:
        manager = BotManager(data_dir=str(tmp_path / "bots"))
        context = SimpleNamespace(manager=manager, bot_id="default_assistant", kind="agent", approval_requester=None)
        extensions.store.replace_bindings(identity, context.bot_id, [saved["id"]])
        catalog = command_catalog(manager, context.bot_id)
        greeting = next(entry for entry in catalog if entry["prompt_name"] == "greeting")
        selected = resolve_command(manager, context.bot_id, greeting["token"] + ' {"name":"Alice"}')
        run = McpConnectionRun(context)
        try:
            content = await anyio.to_thread.run_sync(lambda: load_command(context, {"mcp": run}, selected))
            assert "Hello Alice" in content
            assert events["writes"] == 0
            slow = next(entry for entry in catalog if entry["prompt_name"] == "slow_prompt")
            selected = resolve_command(manager, context.bot_id, slow["token"] + ' {"topic":"design"}')
            cancelled = threading.Event()

            async def stop_when_started():
                with anyio.fail_after(5):
                    while not events.get("prompt_started"):
                        await anyio.sleep(0.01)
                cancelled.set()

            async with anyio.create_task_group() as tasks:
                tasks.start_soon(stop_when_started)
                with capability_cancellation(cancelled.is_set), pytest.raises(ExtensionPermissionError, match="任务已取消"):
                    with anyio.fail_after(5):
                        await anyio.to_thread.run_sync(lambda: load_command(context, {"mcp": run}, selected))
        finally:
            run.close()
    finally:
        runtime_is_operator.reset(operator)
        runtime_auth_scope.reset(token)


@pytest.mark.asyncio
@pytest.mark.parametrize("auth,field,header", [("bearer", "token", b"authorization"), ("api-key", "api_key", b"x-api-key"), ("headers", "header.X-Synthetic", b"x-synthetic")])
async def test_static_credentials_are_injected_only_by_host(peer, extensions, identity, auth, field, header):
    base, _server, events = peer
    config = {"url": base + "/http/mcp", "auth_type": auth}
    if auth == "headers":
        config["secret_header_names"] = ["X-Synthetic"]
    saved = extensions.save_mcp(identity, name=auth, config=config)
    secret = "synthetic-credential-value"
    extensions.vault.put(identity, saved["id"], {field: secret})
    await extensions.mcp.discover(identity, saved["id"])
    assert events["headers"][header] == (("Bearer " if auth == "bearer" else "") + secret).encode()


@pytest.mark.asyncio
async def test_oauth_pkce_callback_other_store_replay_and_refresh(peer, extensions, identity):
    base, _server, events = peer
    saved = connection(extensions, identity, base, auth=True)
    with pytest.raises(AuthorizationRequired) as pending:
        await extensions.mcp.discover(identity, saved["id"], allow_authorization=True)
    url = pending.value.authorization_url
    assert url.startswith(base + "/auth/authorize?")
    query = parse_qs(urlsplit(url).query)
    assert query["code_challenge_method"] == ["S256"]
    events["challenge"] = query["code_challenge"][0]
    other_store = ExtensionStore(extensions.store.path)
    other_vault = SecretVault(other_store, key=b"p" * 32)
    await complete_authorization(other_store, other_vault, state=query["state"][0], code="synthetic-code", response_issuer=base + "/auth")
    assert events["codes"] == 1
    with pytest.raises(ExtensionConflict):
        await complete_authorization(other_store, other_vault, state=query["state"][0], code="synthetic-code")
    assert events["codes"] == 1
    await extensions.mcp.discover(identity, saved["id"])
    raw = __import__("json").loads(extensions.vault.get(identity, saved["id"], "oauth.tokens"))
    raw["expires_at"] = time.time() - 10
    extensions.vault.put(identity, saved["id"], {"oauth.tokens": __import__("json").dumps(raw)}, invalidate_config=False)
    await extensions.mcp.discover(identity, saved["id"])
    assert events["refreshes"] == 1
    bob = AuthScope(identity.issuer, identity.tenant_id, "bob")
    with pytest.raises(ValueError):
        extensions.store.get_asset(bob, saved["id"])


@pytest.mark.asyncio
async def test_cancellation_releases_slot_and_does_not_replay(peer, extensions, identity):
    base, _server, events = peer
    saved = connection(extensions, identity, base)
    catalog = await extensions.mcp.discover(identity, saved["id"])
    tool = next(item for item in catalog["tools"] if item["name"] == "slow")
    digest = definition_digest(tool)
    extensions.store.set_tool_policy(identity, saved["id"], "slow", schema_digest=digest, enabled=True, require_approval=True, risk="write")
    task = asyncio.create_task(extensions.mcp.call_tool(identity, saved["id"], "slow", {"value": 1}, expected_digest=digest, approval_requester=lambda _: "approve"))
    with anyio.fail_after(5):
        while not events["slow_started"]:
            await anyio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert events["slow_started"] == 1
    with extensions.store.connection() as db:
        assert db.execute("SELECT count(*) FROM extension_leases WHERE expires_at>?", (time.time(),)).fetchone()[0] == 0


async def authorize(extensions, identity, saved, peer):
    base, _server, events = peer
    with pytest.raises(AuthorizationRequired) as pending:
        await extensions.mcp.discover(identity, saved["id"], allow_authorization=True)
    query = parse_qs(urlsplit(pending.value.authorization_url).query)
    events["challenge"] = query["code_challenge"][0]
    await complete_authorization(extensions.store, extensions.vault, state=query["state"][0], code="synthetic-code", response_issuer=base + "/auth")
    return query


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["dcr", "cimd"])
async def test_oauth_registration_modes(peer, extensions, identity, method):
    base, _server, events = peer
    config = {"url": base + "/protected/mcp", "auth_type": "oauth", "scopes": ["tools"], "call_timeout": 2}
    if method == "cimd":
        config["client_metadata_url"] = "https://synthetic.example/oauth-client.json"
    saved = extensions.save_mcp(identity, name=method, config=config)
    query = await authorize(extensions, identity, saved, peer)
    assert query["client_id"] == [config["client_metadata_url"] if method == "cimd" else "synthetic-dynamic-client"]
    assert events["registrations"] == (0 if method == "cimd" else 1)
    await extensions.mcp.discover(identity, saved["id"])
    assert events["codes"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["client_secret_basic", "client_secret_post"])
async def test_oauth_confidential_client_authentication(peer, extensions, identity, method):
    base, _server, events = peer
    saved = extensions.save_mcp(identity, name=method, config={"url": base + "/protected/mcp", "auth_type": "oauth",
                                "scopes": ["tools"], "client_id": "synthetic-confidential",
                                "token_endpoint_auth_method": method, "call_timeout": 2})
    secret = hashlib.sha256(b"synthetic fixture, not an external credential").hexdigest()
    events["client_auth"] = (method, secret)
    extensions.vault.put(identity, saved["id"], {"client_secret": secret})
    await authorize(extensions, identity, saved, peer)
    await extensions.mcp.discover(identity, saved["id"])
    assert events["codes"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", ["issuer", "expiry", "version"])
async def test_oauth_invalid_callback_never_exchanges_code(peer, extensions, identity, invalid):
    base, _server, events = peer
    saved = connection(extensions, identity, base, auth=True)
    with pytest.raises(AuthorizationRequired) as pending:
        await extensions.mcp.discover(identity, saved["id"], allow_authorization=True)
    query = parse_qs(urlsplit(pending.value.authorization_url).query)
    events["challenge"] = query["code_challenge"][0]
    if invalid == "expiry":
        with extensions.store.connection(write=True) as db:
            db.execute("UPDATE extension_oauth_states SET expires_at=?", (time.time() - 1,))
    elif invalid == "version":
        extensions.save_mcp(identity, asset_id=saved["id"], expected_version=saved["version"], name="changed", config=saved["config"])
    with pytest.raises((ValueError, ExtensionConflict, OAuthFlowError)):
        await complete_authorization(extensions.store, extensions.vault, state=query["state"][0], code="synthetic-code", response_issuer=base + "/wrong" if invalid == "issuer" else base + "/auth")
    assert events["codes"] == 0


def _refresh_worker(path, blobs, values, asset_id, ready, go, result):
    scope = AuthScope(*values)
    store = ExtensionStore(path)
    service = ExtensionService(store, BundleStore(blobs), SecretVault(store, key=b"p" * 32))

    async def run():
        for _ in range(50):
            try:
                await service.mcp.discover(scope, asset_id)
                return True
            except ExtensionConflict:
                await anyio.sleep(0.05)
        return False

    ready.put(True)
    go.wait(15)
    try:
        result.put(anyio.run(run))
    except Exception as exc:
        result.put(type(exc).__name__)


@pytest.mark.asyncio
async def test_two_worker_token_refresh_does_not_rotate_twice(peer, extensions, identity):
    base, _server, events = peer
    saved = connection(extensions, identity, base, auth=True)
    await authorize(extensions, identity, saved, peer)
    raw = json.loads(extensions.vault.get(identity, saved["id"], "oauth.tokens"))
    raw["expires_at"] = time.time() - 10
    extensions.vault.put(identity, saved["id"], {"oauth.tokens": json.dumps(raw)}, invalidate_config=False)

    def compete():
        context = multiprocessing.get_context("spawn")
        ready, result, go = context.Queue(), context.Queue(), context.Event()
        children = [context.Process(target=_refresh_worker, args=(extensions.store.path, str(extensions.blobs.root),
                    (identity.issuer, identity.tenant_id, identity.subject), saved["id"], ready, go, result)) for _ in range(2)]
        for child in children:
            child.start()
        try:
            assert all(ready.get(timeout=20) for _ in children)
            go.set()
            assert [result.get(timeout=20) for _ in children] == [True, True]
        finally:
            for child in children:
                child.join(5)
                if child.is_alive():
                    child.kill()
                    child.join()
                assert child.exitcode == 0

    await anyio.to_thread.run_sync(compete)
    assert events["refreshes"] == 1


@pytest.mark.asyncio
async def test_ambiguous_tool_401_is_never_automatically_replayed(peer, extensions, identity):
    from core.extensions.mcp_runtime import UpstreamError

    base, _server, events = peer
    saved = connection(extensions, identity, base, auth=True)
    await authorize(extensions, identity, saved, peer)
    catalog = await extensions.mcp.discover(identity, saved["id"])
    digest = definition_digest(next(tool for tool in catalog["tools"] if tool["name"] == "write"))
    extensions.store.set_tool_policy(identity, saved["id"], "write", schema_digest=digest, enabled=True, require_approval=True, risk="write")
    events["reject_call_response"] = True
    with pytest.raises(UpstreamError):
        await extensions.mcp.call_tool(identity, saved["id"], "write", {"value": 1}, expected_digest=digest, approval_requester=lambda _: "approve")
    assert events["writes"] == 1 and events["refreshes"] == 0
