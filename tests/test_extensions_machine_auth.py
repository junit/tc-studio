"""Real TCP MCP/AS/IdP peers; no developer data, cloud credentials or IdP."""

import asyncio
import base64
from contextlib import asynccontextmanager
import json
import multiprocessing
import socket
import time
from urllib.parse import unquote

import anyio
import httpx2
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from fastapi import FastAPI, Request
import jwt
from mcp.server.mcpserver import MCPServer
import pytest
import pytest_asyncio

pytestmark = pytest.mark.slow
from starlette.responses import JSONResponse
import uvicorn

from core.extensions.admission import McpBusy
from core.extensions.bundles import BundleStore
from core.extensions.mcp_runtime import UpstreamError, definition_digest
from core.extensions.oauth import AuthorizationRequired
from core.extensions.revocation import OAuthRevocations
from core.extensions.secrets import SecretVault
from core.extensions.service import ExtensionService
from core.extensions.store import ExtensionConflict, ExtensionStore
from core.runtime_context import AuthScope


@pytest.fixture
def extensions(tmp_path):
    store = ExtensionStore(str(tmp_path / "metadata.sqlite"))
    return ExtensionService(store, BundleStore(tmp_path / "blobs"), SecretVault(store, key=b"p" * 32))


@pytest.fixture
def identity():
    return AuthScope("https://local-issuer.invalid", "team-a", "alice")


@pytest_asyncio.fixture
async def peer(monkeypatch):
    existing_tasks = set(asyncio.all_tasks())
    server = MCPServer("e27-synthetic")
    events = {"grants": [], "tokens": {}, "idp": [], "revokes": [], "writes": 0, "registrations": 0,
              "public_key": None, "issuer_override": None, "endpoint_override": None, "challenge_scope": "tools",
              "revoke_status": 200, "revoke_delay": 0, "reject_write": False, "revoke_supported": True, "grant_delay": 0, "token_started": False,
              "idp_bad_type": False, "idp_refuse": False, "id_jags": [], "used_jags": set(), "revoke_retry_after": "", "resource_path": "/protected/mcp"}
    idp_key = ec.generate_private_key(ec.SECP256R1())

    @server.tool()
    async def write(value: int) -> dict:
        events["writes"] += 1
        return {"value": value}

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen(64)
    base = f"http://127.0.0.1:{sock.getsockname()[1]}"
    monkeypatch.setenv("TC_STUDIO_EXTENSION_PRIVATE_ORIGINS", base)
    http_app = server.streamable_http_app()

    @asynccontextmanager
    async def lifespan(_):
        async with http_app.router.lifespan_context(http_app):
            yield

    app = FastAPI(lifespan=lifespan)

    @app.get("/.well-known/oauth-protected-resource")
    async def resource_metadata():
        return {"resource": base + events["resource_path"], "authorization_servers": [base + "/as"], "scopes_supported": ["tools"]}

    @app.get("/.well-known/oauth-authorization-server/{name}")
    async def metadata(name: str):
        return {"issuer": events["issuer_override"] or base + "/" + name,
                "token_endpoint": events["endpoint_override"] or base + f"/{name}/token",
                "authorization_endpoint": base + f"/{name}/authorize", "response_types_supported": ["code"],
                "grant_types_supported": ["client_credentials", "urn:ietf:params:oauth:grant-type:jwt-bearer"],
                "token_endpoint_auth_methods_supported": ["client_secret_basic", "client_secret_post", "private_key_jwt"],
                **({"revocation_endpoint": base + "/as/revoke"} if events["revoke_supported"] and name == "as" else {})}

    def validate_client(request, data, client, expected):
        if request.headers.get("Authorization", "").startswith("Basic "):
            value = base64.b64decode(request.headers["Authorization"][6:]).decode()
            actual_client, actual_secret = map(unquote, value.split(":", 1))
        else:
            actual_client, actual_secret = data.get("client_id"), data.get("client_secret")
        assert (actual_client, actual_secret) == (client, expected)

    @app.post("/idp/token")
    async def idp_token(request: Request):
        data = dict(await request.form())
        validate_client(request, data, "test-idp-client", "test-idp-secret")
        assert data["subject_token"] == "test-personal-subject-token"
        assert data["grant_type"] == "urn:ietf:params:oauth:grant-type:token-exchange"
        assert data["requested_token_type"] == "urn:ietf:params:oauth:token-type:id-jag"
        assert data["audience"] == base + "/as" and data["resource"] == base + events["resource_path"]
        events["idp"].append(data)
        if events["idp_refuse"]:
            return JSONResponse({"error": "invalid_grant"}, status_code=403)
        now = int(time.time())
        assertion = jwt.encode({"iss": base + "/idp", "sub": "alice", "aud": data["audience"], "resource": data["resource"],
                                "client_id": "test-machine-client", "iat": now, "exp": now + 60, "jti": f"test-id-jag-{len(events['idp'])}"},
                               idp_key, algorithm="ES256", headers={"typ": "oauth-id-jag+jwt"})
        events["id_jags"].append(assertion)
        return {"access_token": assertion, "issued_token_type": "wrong-type" if events["idp_bad_type"] else data["requested_token_type"], "token_type": "N_A", "expires_in": 60}

    @app.post("/as/token")
    async def token(request: Request):
        data = dict(await request.form())
        events["token_started"] = True
        if events["grant_delay"]:
            await anyio.sleep(events["grant_delay"])
        if "client_assertion" in data:
            claims = jwt.decode(data["client_assertion"], events["public_key"], algorithms=[events["algorithm"]], audience=base + "/as",
                                options={"require": ["exp", "iat", "sub", "jti"]})
            assert claims["iss"] == claims["sub"] == "test-machine-client" and claims["exp"] - claims["iat"] == 60
            assert jwt.get_unverified_header(data["client_assertion"])["kid"] == "test-key"
        else:
            validate_client(request, data, "test-machine-client", "test-machine-secret")
        assert data["resource"] == base + events["resource_path"] and data.get("scope") == "tools"
        if data["grant_type"] == "urn:ietf:params:oauth:grant-type:jwt-bearer":
            claims = jwt.decode(data["assertion"], idp_key.public_key(), algorithms=["ES256"], audience=base + "/as", issuer=base + "/idp",
                                options={"require": ["exp", "iat", "sub", "jti"]})
            assert claims["resource"] == base + events["resource_path"] and claims["client_id"] == "test-machine-client"
            assert claims["jti"] not in events["used_jags"]
            events["used_jags"].add(claims["jti"])
            assert "subject_token" not in data and "test-personal-subject-token" not in str(data)
        else:
            assert data["grant_type"] == "client_credentials"
        events["grants"].append(data)
        access = f"test-access-{len(events['grants'])}"
        events["tokens"][access] = True
        return {"access_token": access, "token_type": "Bearer", "expires_in": 60, "scope": "tools"}

    @app.post("/as/register")
    async def register():
        events["registrations"] += 1
        return JSONResponse({}, status_code=500)

    @app.post("/as/revoke")
    async def revoke(request: Request):
        data = dict(await request.form())
        events["revokes"].append(data)
        if events["revoke_delay"]:
            await anyio.sleep(events["revoke_delay"])
        if "client_assertion" in data:
            jwt.decode(data["client_assertion"], events["public_key"], algorithms=[events["algorithm"]], audience=base + "/as")
        else:
            validate_client(request, data, "test-machine-client", "test-machine-secret")
        events["tokens"].pop(data["token"], None)
        return JSONResponse({"private_upstream_message": "must-never-leak"}, status_code=events["revoke_status"].get(data["token_type_hint"], 200) if isinstance(events["revoke_status"], dict) else events["revoke_status"], headers={"Retry-After": events["revoke_retry_after"]})

    class Protected:
        def __init__(self, target=http_app):
            self.target = target

        async def __call__(self, scope, receive, send):
            if scope["type"] != "http":
                return await self.target(scope, receive, send)
            headers = dict(scope["headers"])
            token = headers.get(b"authorization", b"").decode().removeprefix("Bearer ")
            if not events["tokens"].get(token):
                return await JSONResponse({}, status_code=401, headers={"WWW-Authenticate":
                    f'Bearer resource_metadata="{base}/.well-known/oauth-protected-resource", scope="{events["challenge_scope"]}"'})(scope, receive, send)
            if scope["method"] == "POST" and events["reject_write"]:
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
                    return await receive()

                async def reject(message):
                    if message["type"] == "http.response.start":
                        message = {**message, "status": 401}
                    await send(message)

                return await self.target(scope, replay, reject if json.loads(body).get("method") == "tools/call" else send)
            return await self.target(scope, receive, send)

    app.mount("/protected", Protected())
    app.mount("/protected-sse", Protected(server.sse_app()))
    runner = uvicorn.Server(uvicorn.Config(app, log_level="critical", access_log=False, timeout_graceful_shutdown=1))
    task = asyncio.create_task(runner.serve(sockets=[sock]))
    try:
        with anyio.fail_after(5):
            while not runner.started:
                await anyio.sleep(0.01)
        yield base, events
    finally:
        runner.should_exit = True
        with anyio.fail_after(5):
            await task
        sock.close()
        watchers = [watch for watch in asyncio.all_tasks() - existing_tasks
                    if getattr(watch.get_coro(), "__name__", "") == "_shutdown_watcher"]
        for watch in watchers:
            watch.cancel()
        await asyncio.gather(*watchers, return_exceptions=True)


def connection(extensions, identity, peer, auth="client-credentials", method="client_secret_basic", algorithm="RS256"):
    base, events = peer
    config = {"url": base + "/protected/mcp", "auth_type": auth, "oauth_issuer": base + "/as", "client_id": "test-machine-client",
              "token_endpoint_auth_method": method, "scopes": ["tools"], "call_timeout": 2}
    values = {"client_secret": "test-machine-secret"}
    if auth == "private-key-jwt":
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048) if algorithm == "RS256" else ec.generate_private_key(ec.SECP256R1())
        events["public_key"], events["algorithm"] = key.public_key(), algorithm
        values = {"private_key": key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode()}
        config.update(jwt_algorithm=algorithm, jwt_key_id="test-key")
    if auth == "enterprise":
        config.update(idp_issuer=base + "/idp", idp_client_id="test-idp-client", idp_token_auth_method=method)
        values.update({"idp.client_secret": "test-idp-secret", "idp.subject_token": "test-personal-subject-token"})
    saved = extensions.save_mcp(identity, name=auth + method + algorithm, config=config)
    extensions.vault.put(identity, saved["id"], values, expected_version=saved["version"])
    return extensions.store.get_asset(identity, saved["id"])


@pytest.mark.asyncio
@pytest.mark.parametrize("auth,method,algorithm", [("client-credentials", "client_secret_basic", "RS256"), ("client-credentials", "client_secret_post", "RS256"),
    ("private-key-jwt", "none", "RS256"), ("private-key-jwt", "none", "ES256"), ("enterprise", "client_secret_basic", "RS256"), ("enterprise", "client_secret_post", "RS256")])
async def test_real_machine_grants_cache_expiry_and_remote_revoke(peer, extensions, identity, auth, method, algorithm):
    _base, events = peer
    saved = connection(extensions, identity, peer, auth, method, algorithm)
    await extensions.mcp.discover(identity, saved["id"])
    await extensions.mcp.discover(identity, saved["id"])
    assert len(events["grants"]) == 1 and events["registrations"] == 0
    stored = json.loads(extensions.vault.get(identity, saved["id"], "oauth.tokens"))
    stored["expires_at"] = time.time() - 60
    extensions.vault.put(identity, saved["id"], {"oauth.tokens": json.dumps(stored)}, invalidate_config=False)
    await extensions.mcp.discover(identity, saved["id"])
    assert len(events["grants"]) == 2
    if auth == "private-key-jwt":
        assert events["grants"][0]["client_assertion"] != events["grants"][1]["client_assertion"]
    if auth == "enterprise":
        assert len(events["idp"]) == 2
        assert len(events["used_jags"]) == 2
        plaintexts = [extensions.vault.get(identity, saved["id"], field) for field in SecretVault.metadata(extensions.store, identity, saved["id"])]
        assert not any(assertion in str(plaintexts) for assertion in events["id_jags"])
    revocations = OAuthRevocations(extensions.store, extensions.vault)
    current = extensions.store.get_asset(identity, saved["id"])
    assert revocations.disconnect(identity, saved["id"], remote=True, expected_version=current["version"])["state"] == "pending"
    assert not SecretVault.metadata(extensions.store, identity, saved["id"])
    result = await revocations.run(identity, saved["id"])
    assert result["state"] == "succeeded" and result["outcomes"] == {"access_token": "succeeded"}
    assert "must-never-leak" not in str(result)
    assert len(events["revokes"]) == 1
    assert not revocations.disconnect(identity, saved["id"], remote=True)["retry_available"]
    await revocations.run(identity, saved["id"])
    assert len(events["revokes"]) == 1
    with pytest.raises(AuthorizationRequired):
        await extensions.mcp.discover(identity, saved["id"])


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", ["issuer", "endpoint", "scope"])
async def test_untrusted_authority_endpoint_and_scope_never_receive_machine_secret(peer, extensions, identity, bad):
    base, events = peer
    saved = connection(extensions, identity, peer)
    if bad == "issuer":
        events["issuer_override"] = base + "/other"
    elif bad == "endpoint":
        events["endpoint_override"] = "https://other.invalid/steal"
    else:
        events["challenge_scope"] = "tools admin"
    with pytest.raises((UpstreamError, AuthorizationRequired)):
        await extensions.mcp.discover(identity, saved["id"])
    assert events["grants"] == [] and events["registrations"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("auth", ["client-credentials", "private-key-jwt", "enterprise"])
async def test_real_machine_write_effect_then_401_is_not_replayed(peer, extensions, identity, auth):
    _base, events = peer
    saved = connection(extensions, identity, peer, auth)
    catalog = await extensions.mcp.discover(identity, saved["id"])
    digest = definition_digest(catalog["tools"][0])
    extensions.store.set_tool_policy(identity, saved["id"], "write", schema_digest=digest, enabled=True, require_approval=True, risk="write")
    events["reject_write"] = True
    with pytest.raises(UpstreamError):
        await extensions.mcp.call_tool(identity, saved["id"], "write", {"value": 1}, expected_digest=digest, approval_requester=lambda _: "approve")
    assert events["writes"] == 1 and len(events["grants"]) == 1


@pytest.mark.asyncio
async def test_remote_failure_keeps_local_revoked_and_explicit_retry_uses_original_identity(peer, extensions, identity):
    _base, events = peer
    saved = connection(extensions, identity, peer)
    await extensions.mcp.discover(identity, saved["id"])
    revoke = OAuthRevocations(extensions.store, extensions.vault)
    revoke.disconnect(identity, saved["id"], remote=True)
    events["revoke_status"] = 503
    assert (await revoke.run(identity, saved["id"]))["state"] == "failed"
    assert len(events["revokes"]) == 1 and not SecretVault.metadata(extensions.store, identity, saved["id"])
    with pytest.raises(McpBusy):
        await revoke.run(identity, saved["id"])
    with pytest.raises(ValueError):
        revoke.status(AuthScope(identity.issuer, "other", identity.subject), saved["id"])
    with extensions.store.connection(write=True) as sql:
        sql.execute("UPDATE extension_oauth_revocations SET updated_at=updated_at-60")
    events["revoke_status"] = 200
    other = ExtensionStore(extensions.store.path)
    assert (await OAuthRevocations(other, SecretVault(other, key=b"p" * 32)).run(identity, saved["id"]))["state"] == "succeeded"
    assert len(events["revokes"]) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("refresh_first", [False, True])
async def test_revocation_honors_bounded_provider_retry_after_without_replaying(peer, extensions, identity, refresh_first):
    _base, events = peer
    saved = connection(extensions, identity, peer)
    await extensions.mcp.discover(identity, saved["id"])
    if refresh_first:
        stored = json.loads(extensions.vault.get(identity, saved["id"], "oauth.tokens"))
        stored["token"]["refresh_token"] = "test-refresh"
        extensions.vault.put(identity, saved["id"], {"oauth.tokens": json.dumps(stored)}, invalidate_config=False)
    revoke = OAuthRevocations(extensions.store, extensions.vault)
    revoke.disconnect(identity, saved["id"], remote=True)
    events["revoke_status"], events["revoke_retry_after"] = 429, "900"
    result = await revoke.run(identity, saved["id"])
    assert result["state"] == "failed" and 290 <= result["retry_after"] <= 300
    with pytest.raises(McpBusy) as busy:
        await revoke.run(identity, saved["id"])
    assert 290 <= busy.value.retry_after <= 300 and len(events["revokes"]) == 1
    assert events["revokes"][0]["token_type_hint"] == ("refresh_token" if refresh_first else "access_token")


@pytest.mark.asyncio
async def test_missing_revoke_endpoint_clears_bootstrap_without_guessing_remote_url(peer, extensions, identity):
    _base, events = peer
    events["revoke_supported"] = False
    saved = connection(extensions, identity, peer, "enterprise")
    await extensions.mcp.discover(identity, saved["id"])
    revoke = OAuthRevocations(extensions.store, extensions.vault)
    assert revoke.disconnect(identity, saved["id"], remote=True)["state"] == "unsupported"
    assert (await revoke.run(identity, saved["id"]))["state"] == "unsupported"
    assert not SecretVault.metadata(extensions.store, identity, saved["id"]) and not events["revokes"]


@pytest.mark.asyncio
async def test_cancellation_retains_unknown_remote_outcome_without_reenabling_credentials(peer, extensions, identity):
    _base, events = peer
    saved = connection(extensions, identity, peer)
    await extensions.mcp.discover(identity, saved["id"])
    revoke = OAuthRevocations(extensions.store, extensions.vault)
    revoke.disconnect(identity, saved["id"], remote=True)
    events["revoke_delay"] = 0.5
    task = asyncio.create_task(revoke.run(identity, saved["id"]))
    with anyio.fail_after(3):
        while not events["revokes"]:
            await anyio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert revoke.status(identity, saved["id"])["state"] == "unknown"
    assert not SecretVault.metadata(extensions.store, identity, saved["id"])
    assert len(events["revokes"]) == 1


def _claim_worker(path, values, asset_id, ready, go, results):
    store = ExtensionStore(path)
    revoke = OAuthRevocations(store, SecretVault(store, key=b"p" * 32))
    ready.put(True)
    go.wait(5)
    try:
        results.put(bool(revoke._claim(AuthScope(*values), asset_id)))
    except McpBusy:
        results.put(False)


@pytest.mark.asyncio
async def test_two_processes_have_one_revocation_owner(peer, extensions, identity):
    saved = connection(extensions, identity, peer)
    await extensions.mcp.discover(identity, saved["id"])
    revoke = OAuthRevocations(extensions.store, extensions.vault)
    revoke.disconnect(identity, saved["id"], remote=True)

    def compete():
        ctx = multiprocessing.get_context("spawn")
        ready, results, go = ctx.Queue(), ctx.Queue(), ctx.Event()
        workers = [ctx.Process(target=_claim_worker, args=(extensions.store.path, (identity.issuer, identity.tenant_id, identity.subject), saved["id"], ready, go, results)) for _ in range(2)]
        try:
            for worker in workers:
                worker.start()
            for _ in workers:
                assert ready.get(timeout=10)
            go.set()
            actual = [results.get(timeout=10) for _ in workers]
            for worker in workers:
                worker.join(10)
                assert worker.exitcode == 0
            return actual
        finally:
            for worker in workers:
                if worker.is_alive():
                    worker.kill()
                    worker.join(3)
            ready.close()
            results.close()
    assert sum(await anyio.to_thread.run_sync(compete)) == 1


@pytest.mark.asyncio
async def test_revocation_during_token_exchange_fences_late_secret_write(peer, extensions, identity):
    _base, events = peer
    saved = connection(extensions, identity, peer)
    events["grant_delay"] = 0.3
    task = asyncio.create_task(extensions.mcp.discover(identity, saved["id"]))
    with anyio.fail_after(3):
        while not events["token_started"]:
            await anyio.sleep(0.01)
    OAuthRevocations(extensions.store, extensions.vault).disconnect(identity, saved["id"])
    with pytest.raises(ExtensionConflict):
        await task
    assert not SecretVault.metadata(extensions.store, identity, saved["id"])


@pytest.mark.asyncio
async def test_partial_revocation_skips_already_accepted_refresh_token_on_retry(peer, extensions, identity):
    _base, events = peer
    saved = connection(extensions, identity, peer)
    await extensions.mcp.discover(identity, saved["id"])
    value = json.loads(extensions.vault.get(identity, saved["id"], "oauth.tokens"))
    value["token"]["refresh_token"] = "test-refresh-token"
    extensions.vault.put(identity, saved["id"], {"oauth.tokens": json.dumps(value)}, invalidate_config=False)
    revoke = OAuthRevocations(extensions.store, extensions.vault)
    revoke.disconnect(identity, saved["id"], remote=True)
    events["revoke_status"] = {"access_token": 503}
    assert (await revoke.run(identity, saved["id"]))["state"] == "partial"
    assert len(events["revokes"]) == 2
    with extensions.store.connection(write=True) as sql:
        sql.execute("UPDATE extension_oauth_revocations SET updated_at=updated_at-60")
    events["revoke_status"] = 200
    assert (await revoke.run(identity, saved["id"]))["state"] == "succeeded"
    assert [item["token_type_hint"] for item in events["revokes"]] == ["refresh_token", "access_token", "access_token"]


@pytest.mark.asyncio
@pytest.mark.parametrize("auth", ["client-credentials", "private-key-jwt", "enterprise"])
async def test_two_real_http_workers_share_machine_acquisition_and_remote_revocation(peer, extensions, identity, auth):
    from tests.test_extensions_observation_workers import _http_worker

    _base, events = peer
    saved = connection(extensions, identity, peer, auth)
    ctx = multiprocessing.get_context("spawn")
    processes, clients, calls = [], [], []
    try:
        for _ in range(2):
            listener = socket.socket()
            listener.bind(("127.0.0.1", 0))
            listener.listen(32)
            port = listener.getsockname()[1]
            process = ctx.Process(target=_http_worker, args=(extensions.store.path, str(extensions.blobs.root), identity, listener))
            process.start()
            listener.close()
            processes.append(process)
            clients.append(httpx2.AsyncClient(base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=15))
        for http in clients:
            with anyio.fail_after(15):
                while True:
                    try:
                        if (await http.get("/_test/owners")).status_code == 200:
                            break
                    except httpx2.HTTPError:
                        pass
                    await anyio.sleep(0.05)
        path = f"/api/extensions/mcp/{saved['id']}"
        events["grant_delay"] = 0.2
        responses = await asyncio.gather(*(http.post(path + "/test") for http in clients))
        assert any(response.status_code == 200 for response in responses)
        assert all(response.status_code in {200, 409} for response in responses)
        assert (await clients[1].post(path + "/test")).status_code == 200
        assert len(events["grants"]) == 1
        if auth == "enterprise":
            assert len(events["idp"]) == 1
        status = await clients[1].get(path + "/oauth/status")
        assert status.json()["authorized"] and status.headers["Cache-Control"] == "no-store"
        stored = json.loads(extensions.vault.get(identity, saved["id"], "oauth.tokens"))
        stored["expires_at"] = time.time() - 10
        extensions.vault.put(identity, saved["id"], {"oauth.tokens": json.dumps(stored)}, invalidate_config=False)
        responses = await asyncio.gather(*(http.post(path + "/test") for http in clients))
        assert any(response.status_code == 200 for response in responses)
        assert all(response.status_code in {200, 409} for response in responses)
        assert len(events["grants"]) == 2
        if auth == "enterprise":
            assert len(events["used_jags"]) == 2
        events["revoke_delay"] = 0.3
        calls.append(asyncio.create_task(clients[0].post(path + "/oauth/revoke", json={"expected_version": saved["version"]})))
        with anyio.fail_after(5):
            while not events["revokes"]:
                await anyio.sleep(0.01)
        during = (await clients[1].get(path + "/oauth/status")).json()
        assert not during["authorized"] and during["remote_revocation"]["state"] == "running"
        duplicate = await clients[1].post(path + "/oauth/revoke", json={"expected_version": during["asset_version"]})
        assert duplicate.status_code == 200
        assert duplicate.json()["disconnected"]
        assert duplicate.json()["remote_revocation"]["state"] == "running"
        response = await calls[0]
        assert response.status_code == 200 and response.json()["remote_revocation"]["state"] == "succeeded"
        assert (await clients[1].get(path + "/oauth/status")).json()["remote_revocation"]["state"] == "succeeded"
        assert (await clients[1].post(path + "/test")).status_code == 428
        assert len(events["revokes"]) == 1 and len(events["grants"]) == 2
    finally:
        for call in calls:
            call.cancel()
        await asyncio.gather(*calls, return_exceptions=True)
        for http in clients:
            await http.aclose()
        for process in processes:
            if process.is_alive():
                process.terminate()
            await anyio.to_thread.run_sync(process.join, 5)
            if process.is_alive():
                process.kill()
                await anyio.to_thread.run_sync(process.join, 3)
            process.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", ["idp_type", "idp_denied", "as_endpoint"])
async def test_enterprise_does_not_forward_login_token_or_accept_wrong_idp_grant(peer, extensions, identity, bad):
    _base, events = peer
    saved = connection(extensions, identity, peer, "enterprise")
    events["idp_bad_type"] = bad == "idp_type"
    events["idp_refuse"] = bad == "idp_denied"
    if bad == "as_endpoint":
        events["endpoint_override"] = "https://untrusted.invalid/steal"
    with pytest.raises((UpstreamError, AuthorizationRequired)):
        await extensions.mcp.discover(identity, saved["id"])
    assert not events["grants"]
    assert len(events["idp"]) == (0 if bad == "as_endpoint" else 1)
    assert extensions.vault.get(identity, saved["id"], "oauth.tokens") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("auth", ["client-credentials", "private-key-jwt", "enterprise"])
async def test_machine_listener_uses_frozen_token_after_releasing_refresh_lease(peer, extensions, identity, auth):
    saved = connection(extensions, identity, peer, auth)
    async with extensions.mcp.connect(identity, saved["id"], lifetime=1) as (client, http, storage, _asset, _config):
        assert http.auth is None and (await client.list_tools()).tools
        with extensions.store.connection() as sql:
            assert sql.execute("SELECT count(*) FROM extension_leases WHERE resource=? AND purpose='oauth' AND expires_at>?", (saved["id"], time.time())).fetchone()[0] == 0
        other = ExtensionStore(extensions.store.path)
        lease = other.acquire_lease(identity, saved["id"], "oauth")
        assert lease is not None
        other.release_lease(identity, saved["id"], "oauth", lease["lease_id"])
        assert storage.credential_version == extensions.store.get_asset(identity, saved["id"])["credential_version"]


@pytest.mark.asyncio
@pytest.mark.parametrize("auth", ["client-credentials", "private-key-jwt", "enterprise"])
@pytest.mark.parametrize("transport", ["streamable-http", "sse"])
async def test_machine_auth_legacy_http_and_sse_discover_and_call(peer, extensions, identity, auth, transport):
    base, events = peer
    events["resource_path"] = "/protected-sse/sse" if transport == "sse" else "/protected/mcp"
    saved = connection(extensions, identity, peer, auth)
    values = {field: extensions.vault.get(identity, saved["id"], field) for field in SecretVault.metadata(extensions.store, identity, saved["id"])}
    saved = extensions.save_mcp(identity, name=saved["name"], asset_id=saved["id"], expected_version=saved["version"],
                                config={**saved["config"], "url": base + events["resource_path"], "transport": transport, "mode": "legacy"})
    # Endpoint changes erase bootstrap; its owner explicitly provides the
    # synthetic credentials again for this newly configured target.
    extensions.vault.put(identity, saved["id"], values, expected_version=saved["version"])
    catalog = await extensions.mcp.discover(identity, saved["id"])
    digest = definition_digest(catalog["tools"][0])
    extensions.store.set_tool_policy(identity, saved["id"], "write", schema_digest=digest, enabled=True, require_approval=True, risk="write")
    result = await extensions.mcp.call_tool(identity, saved["id"], "write", {"value": 1}, expected_digest=digest, approval_requester=lambda _: "approve")
    assert not result.get("isError") and events["writes"] == 1 and len(events["grants"]) == 1
