# ruff: noqa: F811 -- imported pytest fixtures are resolved by name.
from dataclasses import replace
import time

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from tests.test_extensions_api import client  # noqa: F401
from core.auth import CurrentUser, require_operator
from core.extensions.config import McpConfig
from core.extensions.retention import collect_records
from core.extensions.revocation import OAuthRevocations
from core.extensions.store import encode


def test_machine_configuration_and_secrets_have_strict_api_contract(client):
    http, actor, _manager, service = client
    common = {"url": "https://synthetic.invalid/mcp", "auth_type": "client-credentials", "oauth_issuer": "https://auth.invalid/as",
              "client_id": "test-client", "token_endpoint_auth_method": "client_secret_post", "scopes": ["tools"]}
    for change in ({"oauth_issuer": ""}, {"client_id": ""}, {"token_endpoint_auth_method": "none"},
                   {"oauth_issuer": "https://auth.invalid/as?wrong=true"}, {"client_metadata_url": "https://auth.invalid/client.json"},
                   {"auth_type": "enterprise"}, {"scopes": ["tools admin"]}, {"scopes": ["tools", "tools"]}, {"scopes": ['bad"scope']}, {"jwt_algorithm": "HS256"}):
        response = http.post("/api/extensions/mcp", json={"name": "invalid", "config": {**common, **change}})
        assert response.status_code == 422, response.text
    saved = http.post("/api/extensions/mcp", json={"name": "machine", "config": common}).json()
    path = f"/api/extensions/mcp/{saved['id']}"
    assert http.post(path + "/oauth/authorize").status_code == 422
    assert http.put(path + "/credentials", json={"expected_version": saved["version"], "values": {"idp.subject_token": "must-be-rejected"}}).status_code == 422
    response = http.put(path + "/credentials", json={"expected_version": saved["version"], "values": {"client_secret": "test-client-secret"}})
    assert response.status_code == 200 and response.json()["credentials"]["client_secret"] == {"configured": True}
    assert "test-client-secret" not in response.text and "test-client-secret" not in http.get("/api/extensions").text
    before = actor[0]
    for claims in ({"iss": before.issuer, "tenant_id": "other"}, {"iss": "other", "tenant_id": before.tenant_id}):
        actor[0] = CurrentUser(before.subject, before.roles, claims)
        assert http.get(path + "/oauth/status").status_code == 404
        assert http.post(path + "/oauth/revoke", json={"expected_version": 2}).status_code == 404
    actor[0] = before
    assert http.post(path + "/oauth/revoke", json={"expected_version": saved["version"]}).status_code == 409
    response = http.delete(path + "/oauth/token?expected_version=" + str(response.json()["version"]))
    assert response.status_code == 200 and response.headers["Cache-Control"] == "no-store"
    assert http.get(path + "/oauth/status").json()["authorized"] is False


def test_private_key_api_rejects_wrong_curve_and_clears_derived_tokens_on_rotation(client):
    http, actor, _manager, service = client
    config = {"url": "https://synthetic.invalid/mcp", "auth_type": "private-key-jwt", "oauth_issuer": "https://auth.invalid/as", "client_id": "test-client", "jwt_algorithm": "ES256"}
    saved = http.post("/api/extensions/mcp", json={"name": "private key", "config": config}).json()
    path = f"/api/extensions/mcp/{saved['id']}"
    def key(curve):
        return ec.generate_private_key(curve).private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode()
    bad = http.put(path + "/credentials", json={"expected_version": saved["version"], "values": {"private_key": key(ec.SECP384R1())}})
    assert bad.status_code == 422 and "PRIVATE KEY" not in bad.text
    service.vault.put(actor[0].auth_scope, saved["id"], {"oauth.tokens": encode({"token": {"access_token": "old"}})}, invalidate=False)
    good = http.put(path + "/credentials", json={"expected_version": saved["version"], "values": {"private_key": key(ec.SECP256R1())}})
    assert good.status_code == 200 and "PRIVATE KEY" not in good.text
    assert service.vault.get(actor[0].auth_scope, saved["id"], "oauth.tokens") is None


def test_legacy_default_upgrade_preserves_credentials_but_issuer_change_erases_them(client):
    _http, actor, _manager, service = client
    scope = actor[0].auth_scope
    config = {"url": "https://synthetic.invalid/mcp", "auth_type": "bearer"}
    saved = service.store.save_asset(scope, kind="mcp", name="legacy", config=config)
    service.vault.put(scope, saved["id"], {"token": "test-legacy-bearer"}, invalidate=False)
    updated = service.save_mcp(scope, asset_id=saved["id"], name="renamed", config=McpConfig.model_validate(config).model_dump(), expected_version=saved["version"])
    assert service.vault.get(scope, saved["id"], "token") == "test-legacy-bearer"
    service.save_mcp(scope, asset_id=saved["id"], name="renamed", config={**updated["config"], "oauth_issuer": "https://fixed.invalid"}, expected_version=updated["version"])
    assert service.vault.get(scope, saved["id"], "token") is None


def test_secret_invalidation_compares_the_committed_config_inside_write_lock(client, monkeypatch):
    _http, actor, _manager, service = client
    scope = actor[0].auth_scope
    saved = service.save_mcp(scope, name="compare under lock", config={"url": "https://old.invalid/mcp", "auth_type": "bearer"})
    read = service.store.get_asset
    raced = False

    def read_then_change(identity, asset_id):
        nonlocal raced
        value = read(identity, asset_id)
        if asset_id == saved["id"] and not raced:
            raced = True
            with service.store.connection(write=True) as sql:
                sql.execute("UPDATE extension_assets SET config_json=?,version=version+1 WHERE id=?",
                            (encode({**value["config"], "url": "https://new.invalid/mcp"}), asset_id))
            service.vault.put(scope, asset_id, {"token": "test-new-target-token"}, invalidate=False)
        return value

    monkeypatch.setattr(service.store, "get_asset", read_then_change)
    # A caller holding the freshly committed version must not compare against
    # a pre-transaction snapshot of the old URL and retain new-target tokens.
    service.save_mcp(scope, name=saved["name"], asset_id=saved["id"], expected_version=saved["version"] + 1, config=saved["config"])
    assert service.vault.get(scope, saved["id"], "token") is None


def test_revocation_at_exact_quota_expires_ciphertext_and_deletes_with_asset(client):
    _http, actor, _manager, service = client
    scope = actor[0].auth_scope
    saved = service.save_mcp(scope, name="bounded revocation", config={"url": "https://synthetic.invalid/mcp", "auth_type": "oauth"})
    service.vault.put(scope, saved["id"], {"oauth.tokens": encode({"token": {"access_token": "test-access"}}),
        "oauth.discovery": encode({"oauth_metadata": {"issuer": "https://auth.invalid/", "authorization_endpoint": "https://auth.invalid/authorize",
                                                   "token_endpoint": "https://auth.invalid/token", "revocation_endpoint": "https://auth.invalid/revoke", "response_types_supported": ["code"]}})})
    usage = service.store.storage_usage(scope)["personal"]
    service.store.quota_policy = replace(service.store.quota_policy, personal_records=usage["records"], personal_metadata_bytes=usage["metadata_bytes"])
    revoke = OAuthRevocations(service.store, service.vault)
    assert revoke.disconnect(scope, saved["id"], remote=True)["state"] == "pending"
    _row, owner = revoke._claim(scope, saved["id"])
    revoke._record(scope, saved["id"], owner, {"access_token": "unknown"}, state="unknown")
    with service.store.connection(write=True) as sql:
        sql.execute("UPDATE extension_oauth_revocations SET expires_at=?", (time.time() - 1,))
    assert revoke.status(scope, saved["id"])["state"] == "expired"
    result = collect_records(service.store, dry_run=False, limit=100, blob_cutoff=time.time())
    assert result["expired_revocations"] == 1
    with service.store.connection() as sql:
        assert sql.execute("SELECT length(ciphertext) FROM extension_oauth_revocations").fetchone()[0] == 0
    current = service.store.get_asset(scope, saved["id"])
    service.store.delete_asset(scope, saved["id"], expected_version=current["version"])
    with service.store.connection() as sql:
        assert sql.execute("SELECT count(*) FROM extension_oauth_revocations").fetchone()[0] == 0


def test_missing_master_key_still_allows_atomic_local_revocation_without_decryption(client):
    http, actor, _manager, service = client
    scope, original_vault = actor[0].auth_scope, service.vault
    for remote in (False, True):
        saved = service.save_mcp(scope, name="missing key " + str(remote), config={"url": "https://synthetic.invalid/mcp", "auth_type": "oauth"})
        original_vault.put(scope, saved["id"], {"oauth.tokens": encode({"token": {"access_token": "test-token"}})}, invalidate=False)
        service.vault = None
        path = f"/api/extensions/mcp/{saved['id']}/oauth/"
        response = http.post(path + "revoke", json={"expected_version": saved["version"]}) if remote else http.delete(path + "token")
        assert response.status_code == 200 and response.json()["disconnected"]
        if remote:
            assert response.json()["remote_revocation"]["state"] == "credentials_unavailable"
        assert original_vault.metadata(service.store, scope, saved["id"]) == {}
        service.vault = original_vault


def test_remote_revocation_requires_operator_but_user_can_remove_own_local_secrets(client):
    http, actor, _manager, service = client
    saved = service.save_mcp(actor[0].auth_scope, name="readonly local disconnect", config={"url": "https://synthetic.invalid/mcp", "auth_type": "oauth"})
    http.app.dependency_overrides.pop(require_operator)
    actor[0] = CurrentUser(actor[0].subject, frozenset(), actor[0].claims)
    path = f"/api/extensions/mcp/{saved['id']}/oauth/"
    assert http.get(path + "status").status_code == 200
    assert http.post(path + "revoke", json={"expected_version": saved["version"]}).status_code == 403
    assert http.post(path + "authorize").status_code == 403
    assert http.delete(path + "token").status_code == 200
