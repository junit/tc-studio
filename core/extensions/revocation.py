"""Explicit RFC 7009 revocation, after atomic local credential invalidation.

Only an explicit user action sends a request. A short-lived encrypted snapshot
lets another worker retry a provider's idempotent revoke operation, never the
MCP operation. Failed/ambiguous outcomes do not restore credentials.
"""

from __future__ import annotations

import json
import secrets
import time

import anyio
import httpx2
from mcp.client.auth.utils import issuers_match
from mcp.shared.auth import OAuthMetadata

from .admission import McpBusy
from .config import McpConfig, OAUTH_TYPES
from .machine_auth import client_authentication, sign_assertion
from .mcp_failures import retry_seconds
from .network import GuardedTransport, NetworkPolicy, origin
from .secrets import SecretVault
from .store import ExtensionConflict, ExtensionPermissionError, ExtensionStore, encode, scope_values


class OAuthRevocations:
    def __init__(self, store: ExtensionStore, vault: SecretVault | None):
        self.store, self.vault = store, vault

    @staticmethod
    def _personal(asset, scope):
        if asset["kind"] != "mcp" or asset["visibility"] != "personal" or asset["owner_subject"] != scope.subject:
            raise ExtensionPermissionError("只能断开自己的 MCP 个人连接")
        if asset["config"].get("auth_type") not in OAUTH_TYPES:
            raise ValueError("此连接不使用 OAuth 认证")

    @staticmethod
    def _public(row):
        if row is None:
            return None
        state = row["state"]
        if row["ciphertext"] and row["expires_at"] <= time.time():
            state = "expired"
        elif state == "running" and (row["lease_until"] or 0) <= time.time():
            state = "unknown"
        retry = bool(row["ciphertext"] and state in {"pending", "unknown", "partial", "failed"})
        delay = max(0, max(row["retry_at"], row["updated_at"] + min(32, 2 ** min(row["attempts"], 5))) - time.time()) if retry and row["attempts"] else 0
        return {"state": state, "outcomes": json.loads(row["outcomes_json"]), "attempts": row["attempts"],
                "updated_at": row["updated_at"], "retry_available": retry, "retry_after": int(delay + 0.999)}

    def status(self, scope, asset_id):
        with self.store.connection() as connection:
            self._personal(self.store._get(connection, scope, asset_id), scope)
            return self._public(connection.execute("SELECT * FROM extension_oauth_revocations WHERE asset_id=?", (asset_id,)).fetchone())

    async def revoke(self, scope, asset_id, *, expected_version):
        """Retry an old snapshot before revoking a newly authorized connection."""
        asset = self.store.get_asset(scope, asset_id)
        self._personal(asset, scope)
        if asset["version"] != expected_version:
            raise ExtensionConflict("连接已变更，请重新载入后断开授权")

        async def attempt():
            try:
                return await self.run(scope, asset_id)
            except McpBusy as exc:
                # The local disconnect may already be committed. Return that
                # fact and the pending remote state instead of a misleading
                # retry of the old optimistic version via HTTP 429.
                value = self.status(scope, asset_id)
                if value:
                    value["retry_after"] = max(value.get("retry_after", 0), exc.retry_after)
                return value

        previous = self.status(scope, asset_id)
        if previous and previous["state"] in {"pending", "running", "partial", "failed", "unknown"}:
            previous = await attempt()
            if previous and previous["state"] in {"pending", "running", "partial", "failed", "unknown"}:
                return {"disconnected": not bool(SecretVault.metadata(self.store, scope, asset_id)),
                        "remote_revocation": previous, "asset_version": self.store.get_asset(scope, asset_id)["version"]}
        value = self.disconnect(scope, asset_id, remote=True, expected_version=expected_version)
        if value["state"] in {"pending", "running", "partial", "failed", "unknown"}:
            value = await attempt()
        return {"disconnected": True, "remote_revocation": value,
                "asset_version": self.store.get_asset(scope, asset_id)["version"]}

    def _snapshot(self, asset, values):
        config = McpConfig.model_validate(asset["config"])
        token = json.loads(values.get("oauth.tokens") or "{}").get("token", {})
        tokens = {field: token[field] for field in ("refresh_token", "access_token") if token.get(field)}
        if not tokens:
            return None, "no_tokens"
        discovery = json.loads(values.get("oauth.discovery") or "{}")
        raw_metadata = discovery.get("oauth_metadata")
        if not raw_metadata:
            return None, "unsupported"
        metadata = OAuthMetadata.model_validate(raw_metadata)
        expected_issuer = config.oauth_issuer or str(metadata.issuer)
        issuer = str(metadata.issuer)
        endpoint = str(metadata.revocation_endpoint) if metadata.revocation_endpoint else ""
        if not endpoint:
            return None, "unsupported"
        if not issuers_match(issuer, expected_issuer) or origin(endpoint) != origin(issuer):
            return None, "unsafe_endpoint"
        NetworkPolicy().validate_url(endpoint)
        client = json.loads(values.get("oauth.client") or "{}")
        method = "private_key_jwt" if config.auth_type == "private-key-jwt" else (client.get("token_endpoint_auth_method") or config.token_endpoint_auth_method)
        supported = metadata.revocation_endpoint_auth_methods_supported
        if supported is not None and method not in supported:
            return None, "unsupported_auth"
        public_config = {key: asset["config"].get(key, default) for key, default in {
            "url": "", "oauth_issuer": issuer, "client_id": "", "jwt_algorithm": "RS256", "jwt_key_id": "",
        }.items()}
        public_config["oauth_issuer"] = issuer
        public_config["client_id"] = client.get("client_id") or config.client_id or config.client_metadata_url
        payload = {"tokens": tokens, "endpoint": endpoint, "method": method, "config": public_config,
                   "client_secret": client.get("client_secret") or values.get("client_secret"), "private_key": values.get("private_key")}
        return encode(payload, limit=120 * 1024), "pending"

    def disconnect(self, scope, asset_id, *, remote=False, expected_version=None):
        with self.store.connection(write=True) as connection:
            now = time.time()
            asset = self.store._get(connection, scope, asset_id)
            self._personal(asset, scope)
            if expected_version is not None and expected_version != asset["version"]:
                raise ExtensionConflict("连接已变更，请重新载入后断开授权")
            previous = connection.execute("SELECT * FROM extension_oauth_revocations WHERE asset_id=?", (asset_id,)).fetchone()
            rows = connection.execute("SELECT field,key_id,ciphertext FROM extension_secrets WHERE asset_id=?", (asset_id,)).fetchall()
            if remote and previous is not None:
                if not rows:
                    return self._public(previous)
                if previous["ciphertext"] and previous["expires_at"] > now:
                    raise ExtensionConflict("上一项远端撤销尚未完成，请先重试撤销或只清除本地授权")
            payload, state = None, "no_tokens"
            if remote and rows:
                try:
                    if not self.vault:
                        raise ValueError("解密不可用")
                    values = {row["field"]: self.vault.unseal(scope, asset_id, row["field"], row["key_id"], row["ciphertext"]) for row in rows}
                    payload, state = self._snapshot(asset, values)
                except (ValueError, KeyError, TypeError):
                    # Even damaged/oversized legacy credentials must remain
                    # locally revocable. Never return their exception contents.
                    payload, state = None, "credentials_unavailable"
            connection.execute("DELETE FROM extension_secrets WHERE asset_id=?", (asset_id,))
            connection.execute("DELETE FROM extension_oauth_states WHERE asset_id=?", (asset_id,))
            connection.execute("DELETE FROM extension_leases WHERE resource=? AND purpose='oauth'", (asset_id,))
            connection.execute("UPDATE extension_assets SET version=version+1,credential_version=?,updated_at=? WHERE id=?", (asset["credential_version"] + 1, now, asset_id))
            connection.execute("DELETE FROM extension_oauth_revocations WHERE asset_id=?", (asset_id,))
            if remote and rows:
                key_id, ciphertext = self.vault.seal(scope, asset_id, "oauth.revocation", payload) if payload else ("", b"")
                connection.execute(
                    "INSERT INTO extension_oauth_revocations(asset_id,issuer,tenant_id,owner_subject,attempt_id,state,key_id,ciphertext,outcomes_json,expires_at,updated_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (asset_id, *scope_values(scope), secrets.token_hex(16), state, key_id, ciphertext, "{}", now + 86400, now),
                )
            self.store._audit(connection, scope, asset_id, "oauth.revoke.requested" if remote else "oauth.disconnected")
            row = connection.execute("SELECT * FROM extension_oauth_revocations WHERE asset_id=?", (asset_id,)).fetchone()
            return self._public(row) or {"state": state if remote else "local_only", "outcomes": {}, "attempts": 0, "retry_available": False}

    def _claim(self, scope, asset_id):
        with self.store.connection(write=True) as connection:
            now = time.time()
            self._personal(self.store._get(connection, scope, asset_id), scope)
            row = connection.execute("SELECT * FROM extension_oauth_revocations WHERE asset_id=?", (asset_id,)).fetchone()
            if row is None or not row["ciphertext"]:
                return None
            if row["expires_at"] <= now:
                connection.execute("UPDATE extension_oauth_revocations SET state='expired',key_id='',ciphertext=X'',lease_id=NULL,lease_until=NULL WHERE asset_id=?", (asset_id,))
                return None
            if row["state"] == "running" and (row["lease_until"] or 0) > now:
                raise McpBusy("capacity")
            retry_at = max(row["retry_at"], row["updated_at"] + min(32, 2 ** min(row["attempts"], 5))) if row["attempts"] else 0
            if retry_at > now:
                raise McpBusy("rate_limit", retry_at - now)
            active = connection.execute(
                "SELECT issuer,tenant_id,owner_subject FROM extension_oauth_revocations WHERE state='running' AND lease_until>?", (now,),
            ).fetchall()
            if len(active) >= 16 or sum(tuple(item) == scope_values(scope) for item in active) >= 2:
                raise McpBusy("capacity")
            owner = secrets.token_hex(16)
            connection.execute("UPDATE extension_oauth_revocations SET state='running',lease_id=?,lease_until=?,attempts=attempts+1,updated_at=? WHERE asset_id=?",
                               (owner, now + 45, now, asset_id))
            return dict(row), owner

    def _record(self, scope, asset_id, owner, outcomes, *, state="running", erase=False, retry_after=0):
        with self.store.connection(write=True) as connection:
            row = connection.execute("SELECT * FROM extension_oauth_revocations WHERE asset_id=?", (asset_id,)).fetchone()
            if row is None or row["lease_id"] != owner or (row["lease_until"] or 0) <= time.time() or tuple(row[key] for key in ("issuer", "tenant_id", "owner_subject")) != scope_values(scope):
                raise ExtensionConflict("远端撤销租约已失效")
            connection.execute(
                "UPDATE extension_oauth_revocations SET outcomes_json=?,state=?,ciphertext=CASE WHEN ? THEN X'' ELSE ciphertext END,"
                "key_id=CASE WHEN ? THEN '' ELSE key_id END,lease_id=CASE WHEN ? THEN NULL ELSE lease_id END,"
                "lease_until=CASE WHEN ? THEN NULL ELSE lease_until END,retry_at=max(retry_at,?),updated_at=? WHERE asset_id=?",
                (encode(outcomes, limit=1024), state, erase, erase, state != "running", state != "running", time.time() + min(300, max(0, retry_after)), time.time(), asset_id),
            )

    async def run(self, scope, asset_id):
        claimed = self._claim(scope, asset_id)
        if claimed is None:
            return self.status(scope, asset_id)
        row, owner = claimed
        outcomes = json.loads(row["outcomes_json"])
        current_token = None
        try:
            payload = json.loads(self.vault.unseal(scope, asset_id, "oauth.revocation", row["key_id"], row["ciphertext"]))
            config = McpConfig.model_validate(payload["config"])
            endpoint = payload["endpoint"]
            if origin(endpoint) != origin(config.oauth_issuer):
                raise ValueError("撤销端点必须与原授权服务器同源")
            with anyio.fail_after(30):
                async with httpx2.AsyncClient(
                    transport=GuardedTransport(NetworkPolicy(scope=scope, database_path=self.store.path), resource_url=endpoint, max_response_bytes=16384),
                    trust_env=False, follow_redirects=False, timeout=httpx2.Timeout(10, connect=5),
                ) as http:
                    for kind, token in payload["tokens"].items():
                        if outcomes.get(kind) == "succeeded":
                            continue
                        current_token = kind
                        # Recheck ownership immediately before each network send.
                        self._record(scope, asset_id, owner, outcomes)
                        data = {"token": token, "token_type_hint": kind}
                        if payload["method"] == "private_key_jwt":
                            data.update(client_id=config.client_id,
                                        client_assertion_type="urn:ietf:params:oauth:client-assertion-type:jwt-bearer",
                                        client_assertion=sign_assertion(config, payload["private_key"], config.oauth_issuer))
                            headers = {"Content-Type": "application/x-www-form-urlencoded"}
                        else:
                            data, headers = client_authentication(data, config.client_id, payload.get("client_secret"), payload["method"])
                        response = await http.post(endpoint, data=data, headers=headers)
                        outcomes[kind] = "succeeded" if response.status_code == 200 else "failed"
                        retry_after = retry_seconds(response.headers.get("Retry-After", "")) if response.status_code != 200 else 0
                        self._record(scope, asset_id, owner, outcomes, retry_after=retry_after)
                        current_token = None
                        if response.status_code in {429, 503} or retry_after:
                            break
            complete = all(outcomes.get(kind) == "succeeded" for kind in payload["tokens"])
            state = "succeeded" if complete else "partial" if "succeeded" in outcomes.values() else "failed"
            self._record(scope, asset_id, owner, outcomes, state=state, erase=complete)
        except BaseException as exc:
            if current_token:
                outcomes[current_token] = "unknown"
            # No network retry on cancellation, timeout, redirect, or 5xx.
            # RFC 7009 is idempotent, so the user may explicitly retry later.
            state = "partial" if "succeeded" in outcomes.values() else "unknown"
            try:
                self._record(scope, asset_id, owner, outcomes, state=state)
            except ExtensionConflict:
                pass
            if not isinstance(exc, Exception):
                raise
        return self.status(scope, asset_id)
