"""Reproductions of the external audit, using synthetic authorization peers."""

import asyncio
import hashlib
from urllib.parse import parse_qs, urlsplit

import anyio
import httpx2
from mcp.shared.auth import OAuthToken
import pytest

from core.extensions.config import McpConfig
from core.extensions.machine_auth import machine_provider
from core.extensions.oauth import AuthorizationRequired, DurableProvider, TokenStorage, complete_authorization
from core.extensions.store import ExtensionConflict
from tests.test_extensions_mcp import authorize, connection, extensions, identity, peer  # noqa: F401


@pytest.mark.asyncio
async def test_refresh_keeps_reviewed_catalog_but_not_prior_invalidation(extensions, identity):
    config = McpConfig(url="https://resource.example/mcp", auth_type="oauth", client_id="audit-client", scopes=["read"])
    asset = extensions.save_mcp(identity, name="refresh-catalog", config=config.model_dump())
    store = extensions.store
    catalog = {"tools": [], "resources": [], "prompts": []}
    store.save_catalog(identity, asset["id"], catalog, version=asset["version"], credential_version=0)
    lease = store.acquire_lease(identity, asset["id"], "oauth")
    storage = TokenStorage(store, extensions.vault, identity, asset["id"], lease_id=lease["lease_id"],
                           expected_version=asset["version"], config=config, on_refresh=lambda _: None)
    try:
        await storage.set_tokens(OAuthToken(access_token="synthetic-access", token_type="Bearer", expires_in=60, scope="read"))
        assert not store.get_catalog(identity, asset["id"])["stale"]
        with store.connection(write=True) as sql:
            sql.execute("UPDATE extension_catalog_revisions SET revision=revision+1 WHERE asset_id=?", (asset["id"],))
        await storage.set_tokens(OAuthToken(access_token="synthetic-access-next", token_type="Bearer", expires_in=60, scope="read"))
        assert store.get_catalog(identity, asset["id"])["stale"]
    finally:
        store.release_lease(identity, asset["id"], "oauth", lease["lease_id"])


@pytest.mark.asyncio
@pytest.mark.parametrize("auth", ["oauth", "client-credentials", "private-key-jwt"])
async def test_preregistered_client_uses_pinned_issuer_without_prm(extensions, identity, auth, monkeypatch):
    monkeypatch.setenv("TC_STUDIO_PUBLIC_URL", "https://studio.example")
    config = McpConfig(url="https://resource.example/mcp", auth_type=auth, client_id="audit-client",
                       oauth_issuer="https://auth.example/as", scopes=["read"],
                       token_endpoint_auth_method="client_secret_post" if auth == "client-credentials" else "none")
    asset = extensions.save_mcp(identity, name=auth, config=config.model_dump())
    values = {"client_secret": "synthetic-client-secret"}
    if auth == "private-key-jwt":
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        values = {"private_key": key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                                  serialization.NoEncryption()).decode()}
    asset = extensions.vault.put(identity, asset["id"], values)
    lease = extensions.store.acquire_lease(identity, asset["id"], "oauth")
    storage = TokenStorage(extensions.store, extensions.vault, identity, asset["id"], lease_id=lease["lease_id"],
                           expected_version=asset["version"], config=config)
    provider = DurableProvider(storage, config, allow_authorization=True) if auth == "oauth" else machine_provider(storage, config)
    sent = []

    async def resolve(_self, _url):
        return "93.184.216.34"

    monkeypatch.setattr("core.extensions.oauth.NetworkPolicy.resolve", resolve)

    def respond(request):
        sent.append(str(request.url))
        if request.url.host == "resource.example":
            return httpx2.Response(401 if request.url.path == "/mcp" else 404,
                                   headers={"WWW-Authenticate": 'Bearer scope="read"'})
        if request.url.path == "/.well-known/oauth-authorization-server/as":
            return httpx2.Response(200, json={"issuer": "https://auth.example/as",
                "authorization_endpoint": "https://auth.example/as/authorize",
                "token_endpoint": "https://auth.example/as/token", "response_types_supported": ["code"]})
        if request.url.path == "/as/token":
            return httpx2.Response(200, json={"access_token": "synthetic-access", "token_type": "Bearer",
                                             "expires_in": 60, "scope": "read"})
        return httpx2.Response(404)

    error = None
    try:
        async with httpx2.AsyncClient(transport=httpx2.MockTransport(respond), auth=provider) as http:
            try:
                await http.get(config.url)
            except Exception as exc:
                error = exc
        assert not any(urlsplit(url).path.endswith("/register") for url in sent), sent
        if auth == "oauth":
            assert isinstance(error, AuthorizationRequired) and error.authorization_url
            assert parse_qs(urlsplit(error.authorization_url).query)["client_id"] == ["audit-client"]
        else:
            assert error is None, type(error).__name__
            assert "https://auth.example/as/token" in sent
    finally:
        extensions.store.release_lease(identity, asset["id"], "oauth", lease["lease_id"])


@pytest.mark.asyncio
@pytest.mark.parametrize("auth", ["oauth", "client-credentials"])
@pytest.mark.parametrize("supported", [None, ["read", "write", "admin"]])
async def test_configured_scopes_survive_supported_metadata(extensions, identity, auth, supported, monkeypatch):
    monkeypatch.setenv("TC_STUDIO_PUBLIC_URL", "https://studio.example")
    config = McpConfig(url="https://resource.example/mcp", auth_type=auth, client_id="audit-client",
                       oauth_issuer="https://auth.example/as", scopes=["read"],
                       token_endpoint_auth_method="client_secret_post")
    asset = extensions.save_mcp(identity, name="scopes", config=config.model_dump())
    asset = extensions.vault.put(identity, asset["id"], {"client_secret": "synthetic-client-secret"})
    lease = extensions.store.acquire_lease(identity, asset["id"], "oauth")
    storage = TokenStorage(extensions.store, extensions.vault, identity, asset["id"], lease_id=lease["lease_id"],
                           expected_version=asset["version"], config=config)
    provider = DurableProvider(storage, config, allow_authorization=True) if auth == "oauth" else machine_provider(storage, config)
    requested = []

    async def resolve(_self, _url):
        return "93.184.216.34"

    monkeypatch.setattr("core.extensions.oauth.NetworkPolicy.resolve", resolve)

    def respond(request):
        if request.url.path == "/mcp":
            return httpx2.Response(200 if request.headers.get("Authorization") else 401,
                                   headers={"WWW-Authenticate": "Bearer"})
        if request.url.path == "/.well-known/oauth-protected-resource":
            return httpx2.Response(200, json={"resource": config.url, "authorization_servers": [config.oauth_issuer]})
        if request.url.path == "/.well-known/oauth-authorization-server/as":
            return httpx2.Response(200, json={"issuer": config.oauth_issuer, "token_endpoint": config.oauth_issuer + "/token",
                "authorization_endpoint": config.oauth_issuer + "/authorize", "response_types_supported": ["code"],
                **({"scopes_supported": supported} if supported is not None else {})})
        if request.url.path == "/as/token":
            requested.append(parse_qs(request.content.decode()).get("scope", []))
            return httpx2.Response(200, json={"access_token": "synthetic-access", "token_type": "Bearer",
                                             "expires_in": 60, "scope": "read"})
        return httpx2.Response(404)

    try:
        async with httpx2.AsyncClient(transport=httpx2.MockTransport(respond), auth=provider) as http:
            if auth == "oauth":
                with pytest.raises(AuthorizationRequired) as pending:
                    await http.get(config.url)
                assert parse_qs(urlsplit(pending.value.authorization_url).query).get("scope") == ["read"]
            else:
                assert (await http.get(config.url)).status_code == 200
                assert requested == [["read"]]
    finally:
        extensions.store.release_lease(identity, asset["id"], "oauth", lease["lease_id"])


@pytest.mark.asyncio
async def test_oauth_connections_release_refresh_lease_before_regular_rpc(peer, extensions, identity):
    base, _server, _events = peer
    asset = connection(extensions, identity, base, auth=True)
    await authorize(extensions, identity, asset, peer)
    await extensions.mcp.discover(identity, asset["id"])
    entered = asyncio.Event()

    async def another():
        async with extensions.mcp.connect(identity, asset["id"]) as (client, _http, _storage, _asset, _config):
            assert (await client.list_tools()).tools
            entered.set()

    async with extensions.mcp.connect(identity, asset["id"]) as (client, http, _storage, _asset, _config):
        assert http.auth is None
        other = asyncio.create_task(another())
        try:
            with anyio.fail_after(5):
                await entered.wait()
            assert (await client.list_tools()).tools
            await other
        finally:
            other.cancel()
            await asyncio.gather(other, return_exceptions=True)


@pytest.mark.asyncio
async def test_busy_callback_does_not_consume_state(peer, extensions, identity):
    base, _server, events = peer
    asset = connection(extensions, identity, base, auth=True)
    with pytest.raises(AuthorizationRequired) as pending:
        await extensions.mcp.discover(identity, asset["id"], allow_authorization=True)
    query = parse_qs(urlsplit(pending.value.authorization_url).query)
    events["challenge"] = query["code_challenge"][0]
    lease = extensions.store.acquire_lease(identity, asset["id"], "oauth")
    try:
        with pytest.raises(ExtensionConflict):
            await complete_authorization(extensions.store, extensions.vault, state=query["state"][0],
                                         code="synthetic-code", response_issuer=base + "/auth")
        with extensions.store.connection() as sql:
            row = sql.execute("SELECT consumed_at,status FROM extension_oauth_states WHERE state_hash=?",
                              (hashlib.sha256(query["state"][0].encode()).hexdigest(),)).fetchone()
        assert row["consumed_at"] is None and row["status"] == "pending"
    finally:
        extensions.store.release_lease(identity, asset["id"], "oauth", lease["lease_id"])
