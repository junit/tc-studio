# ruff: noqa: F811 -- pytest resolves imported fixtures by parameter name.
"""Isolated regressions for the extension backend review."""

import json
import time
from urllib.parse import parse_qs, urlsplit

import httpx2
import pytest

from core.extensions.build_specs import BuildRequest, PackageBuild
from core.extensions.builds import PackageBuilds
from core.extensions.mcp_runtime import McpRuntime, UpstreamError
from core.extensions.network import NetworkPolicy
from core.extensions.oauth import AuthorizationRequired, complete_authorization
from core.extensions.retention import collect_records
from core.extensions.revocation import OAuthRevocations
from core.extensions.secrets import SecretVault
from core.extensions.store import (
    ExtensionConflict,
    ExtensionNotFound,
    ExtensionPermissionError,
    ExtensionStore,
)
from core.runtime_context import AuthScope
from tests.test_extensions_mcp import extensions, identity, peer  # noqa: F401 -- imported pytest fixtures

ALICE = AuthScope("review-issuer", "review-tenant", "alice")
BOB = AuthScope("review-issuer", "review-tenant", "bob")


def test_retention_detaches_removed_build_intent_without_resurrection(tmp_path, monkeypatch):
    monkeypatch.setenv("TC_STUDIO_EXTENSION_DOCKER_ENABLED", "true")
    store = ExtensionStore(str(tmp_path / "facts.db"))
    builds = PackageBuilds(store)
    request = BuildRequest(
        name="review-runtime", package=PackageBuild(registry_type="npm", identifier="review-runtime", version="1.0.0")
    )
    intent = builds.submit(ALICE, request)
    other = builds.submit(BOB, request)
    job = builds.claim()
    builds.heartbeat(job, "packaging")
    builds.finish(job, {
        "image": "sha256:" + "a" * 64,
        "command": ["/usr/local/bin/node", "/opt/tc-mcp/work/server.js"],
        "secret_env_names": [], "network": "none",
    }, {})
    pending = builds.pending_publications()
    for publication in pending:
        builds.publish(publication)
    asset = store.list_assets(ALICE)[0]
    store.delete_asset(ALICE, asset["id"], expected_version=asset["version"])
    assert builds.get(ALICE, intent["id"])["state"] == "removed"
    future = time.time() + 100 * 86400
    arguments = {"now": future, "blob_cutoff": future - 7 * 86400, "limit": 100}

    preview = collect_records(store, dry_run=True, **arguments)
    assert preview["deleted_assets"] == 1
    with store.connection() as connection:
        assert connection.execute("SELECT asset_id FROM extension_build_intents WHERE id=?", (intent["id"],)).fetchone()[0] == asset["id"]
    applied = collect_records(store, dry_run=False, **arguments)
    assert applied["deleted_assets"] == 1
    assert applied["audit"] > 0
    with store.connection() as connection:
        assert connection.execute("SELECT 1 FROM extension_assets WHERE id=?", (asset["id"],)).fetchone() is None
        row = connection.execute("SELECT asset_id,state FROM extension_build_intents WHERE id=?", (intent["id"],)).fetchone()
        assert row is None
        assert not connection.execute("PRAGMA foreign_key_check").fetchall()
    with pytest.raises(ExtensionNotFound):
        builds.get(ALICE, intent["id"])
    assert builds.get(BOB, other["id"])["state"] == "installed"
    with pytest.raises(ExtensionNotFound):
        builds.runtime(ALICE, asset["config"]["build_artifact_id"])
    # A stale worker or repeated polling must not turn removal into a new add.
    for publication in pending:
        builds.publish(publication)
    assert builds.pending_publications() == []
    assert store.list_assets(ALICE) == []
    assert len(store.list_assets(BOB)) == 1


def test_retention_without_package_build_initialization(tmp_path):
    store = ExtensionStore(str(tmp_path / "facts.db"))
    asset = store.save_asset(ALICE, kind="mcp", name="ordinary", config={})
    store.delete_asset(ALICE, asset["id"], expected_version=asset["version"])
    future = time.time() + 100 * 86400
    assert collect_records(store, dry_run=False, now=future, blob_cutoff=future - 86400, limit=100)["deleted_assets"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("auth_type", ["bearer", "oauth"])
@pytest.mark.parametrize("transport", ["streamable-http", "sse"])
@pytest.mark.parametrize("change", ["credentials", "disabled"])
async def test_mcp_dns_revocation_prevents_sending_old_credentials(tmp_path, monkeypatch, peer, transport, change, auth_type):
    base_url, _server, _events = peer
    store = ExtensionStore(str(tmp_path / "facts.db"))
    vault = SecretVault(store, key=b"r" * 32)
    runtime = McpRuntime(store, vault)
    asset = store.save_asset(ALICE, kind="mcp", name="revocation", config={
        "url": base_url + ("/sse/sse" if transport == "sse" else "/http/mcp"),
        "transport": transport, "auth_type": auth_type, "call_timeout": 2,
        "mode": "legacy" if transport == "sse" else "auto",
        "client_id": "review-client" if auth_type == "oauth" else "",
    })
    field = "oauth.tokens" if auth_type == "oauth" else "token"
    credential = "review-only-test-token"
    value = json.dumps({"token": {"access_token": credential, "token_type": "Bearer"}, "expires_at": time.time() + 3600}) if auth_type == "oauth" else credential
    asset = vault.put(ALICE, asset["id"], {field: value})
    original_resolve = NetworkPolicy.resolve
    original_send = httpx2.AsyncHTTPTransport.handle_async_request
    revoked, sent = [], []

    async def resolve(policy, url):
        resolved = await original_resolve(policy, url)
        # Commit while the request is in DNS, after its HTTP request hook ran.
        # No timer or watcher race is required to reach the actual send seam.
        if not revoked:
            if change == "credentials":
                vault.put(ALICE, asset["id"], {field: None}, expected_version=asset["version"])
            else:
                store.save_asset(ALICE, kind="mcp", name=asset["name"], config=asset["config"],
                                 enabled=False, asset_id=asset["id"], expected_version=asset["version"])
            revoked.append(True)
        return resolved

    async def send(transport, request):
        if revoked:
            sent.append(bool(request.headers.get("Authorization")))
        return await original_send(transport, request)

    monkeypatch.setattr(NetworkPolicy, "resolve", resolve)
    monkeypatch.setattr(httpx2.AsyncHTTPTransport, "handle_async_request", send)
    failure = None
    try:
        await runtime.discover(ALICE, asset["id"])
    except (ExtensionConflict, ExtensionPermissionError, UpstreamError) as exc:
        failure = exc
    assert revoked
    assert not sent, f"Sent {len(sent)} request(s), {sum(sent)} authenticated, after local revocation committed"
    assert isinstance(failure, (ExtensionConflict, ExtensionPermissionError))


@pytest.mark.asyncio
async def test_oauth_callback_dns_disconnect_prevents_client_secret_exchange(monkeypatch, peer, extensions, identity):
    base_url, _server, events = peer
    saved = extensions.save_mcp(identity, name="callback", config={
        "url": base_url + "/protected/mcp", "auth_type": "oauth", "client_id": "review-client",
        "scopes": ["tools"], "token_endpoint_auth_method": "client_secret_basic", "call_timeout": 2,
    })
    extensions.vault.put(identity, saved["id"], {"client_secret": "review-only-test-token"})
    with pytest.raises(AuthorizationRequired) as pending:
        await extensions.mcp.discover(identity, saved["id"], allow_authorization=True)
    query = parse_qs(urlsplit(pending.value.authorization_url).query)
    events["challenge"] = query["code_challenge"][0]
    original_resolve = NetworkPolicy.resolve
    original_send = httpx2.AsyncHTTPTransport.handle_async_request
    revoked, sent = [], []

    async def resolve(policy, url):
        resolved = await original_resolve(policy, url)
        if not revoked:
            OAuthRevocations(extensions.store, extensions.vault).disconnect(identity, saved["id"])
            revoked.append(True)
        return resolved

    async def send(transport, request):
        if revoked:
            sent.append(bool(request.headers.get("Authorization")))
        return await original_send(transport, request)

    monkeypatch.setattr(NetworkPolicy, "resolve", resolve)
    monkeypatch.setattr(httpx2.AsyncHTTPTransport, "handle_async_request", send)
    with pytest.raises(ExtensionConflict):
        await complete_authorization(extensions.store, extensions.vault, state=query["state"][0],
                                     code="synthetic-code", response_issuer=base_url + "/auth")
    assert revoked
    assert not sent, f"Sent {len(sent)} exchanges, {sum(sent)} authenticated, after disconnect committed"
    assert events["codes"] == 0
