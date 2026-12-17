"""Durable Web OAuth adapter over the pinned official MCP SDK.

SDK OAuth hooks are deliberately contained here. PKCE/state and context are
persisted before returning a URL, so the callback can reach another worker.
The adapted authorization URL construction follows python-sdk v2.3.0 (MIT).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import time
from typing import Any
from urllib.parse import urlencode, urlsplit

import httpx2
from mcp.client.auth import OAuthClientProvider
from mcp.client.auth.oauth2 import PKCEParameters
from mcp.client.auth.utils import extract_field_from_www_auth, extract_scope_from_www_auth, issuers_match, validate_authorization_response_iss
from mcp.shared.auth import (
    OAuthClientInformationFull,
    OAuthClientMetadata,
    OAuthMetadata,
    OAuthToken,
    ProtectedResourceMetadata,
)

from core.runtime_context import AuthScope

from .config import MACHINE_AUTH_TYPES, McpConfig
from .network import GuardedTransport, NetworkPolicy, origin
from .secrets import SecretVault
from .store import ExtensionConflict, ExtensionPermissionError, ExtensionStore, encode, scope_values


class AuthorizationRequired(ValueError):
    def __init__(self, message: str = "此 MCP 连接需要个人授权", *, authorization_url: str | None = None, attempt: str | None = None):
        super().__init__(message)
        self.authorization_url, self.attempt = authorization_url, attempt


def callback_url() -> str:
    value = os.environ.get("TC_STUDIO_PUBLIC_URL", "").rstrip("/")
    if not value:
        raise ValueError("请配置 TC_STUDIO_PUBLIC_URL 后使用 OAuth")
    parsed = urlsplit(value)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment or parsed.path not in {"", "/"}:
        raise ValueError("TC_STUDIO_PUBLIC_URL 必须是不含路径和凭据的站点来源")
    if parsed.scheme != "https" and parsed.hostname not in {"localhost", "127.0.0.1", "::1"}:
        raise ValueError("OAuth 回调仅允许 HTTPS 或本机开发回调")
    return value + "/api/extensions/oauth/callback"


class TokenStorage:
    def __init__(self, store: ExtensionStore, vault: SecretVault, scope: AuthScope, asset_id: str,
                 *, lease_id: str, expected_version: int, config: McpConfig, on_refresh=None):
        self.store, self.vault, self.scope, self.asset_id = store, vault, scope, asset_id
        self.lease_id, self.expected_version, self.config = lease_id, expected_version, config
        self.credential_version = store.get_asset(scope, asset_id)["credential_version"]
        self.on_refresh = on_refresh

    def _get(self, field: str) -> Any:
        raw = self.vault.get(self.scope, self.asset_id, field)
        return json.loads(raw) if raw else None

    def check(self) -> None:
        with self.store.connection() as connection:
            asset = self.store._get(connection, self.scope, self.asset_id)
            active = connection.execute(
                "SELECT 1 FROM extension_leases WHERE issuer=? AND tenant_id=? AND owner_subject=? "
                "AND resource=? AND purpose='oauth' AND lease_id=? AND expires_at>?",
                (*scope_values(self.scope), self.asset_id, self.lease_id, time.time()),
            ).fetchone()
            if not asset["enabled"] or asset["version"] != self.expected_version or active is None:
                raise ExtensionConflict("授权期间连接配置或租约已变更")

    def _put(self, field: str, value: Any) -> None:
        current = self.vault.put(self.scope, self.asset_id, {field: encode(value)}, expected_version=self.expected_version,
                                 invalidate_config=False, lease=("oauth", self.lease_id))
        self.credential_version = current["credential_version"]
        if self.on_refresh:
            self.on_refresh(current)

    async def get_tokens(self) -> OAuthToken | None:
        value = self._get("oauth.tokens")
        if not value:
            return None
        token = dict(value["token"])
        if self.config.auth_type in MACHINE_AUTH_TYPES:
            token.pop("refresh_token", None)
        if value.get("expires_at") is not None:
            token["expires_in"] = max(0, int(value["expires_at"] - time.time()))
        return OAuthToken.model_validate(token)

    async def set_tokens(self, tokens: OAuthToken) -> None:
        self.check()
        if len(tokens.access_token.encode()) > 65536 or tokens.refresh_token and len(tokens.refresh_token.encode()) > 16384:
            raise ValueError("OAuth 令牌超过大小限制")
        current = self._get("oauth.tokens")
        token = tokens.model_dump(mode="json", exclude_none=True)
        # RFC 6749 permits refresh responses without a new refresh token.
        if self.config.auth_type in MACHINE_AUTH_TYPES:
            token.pop("refresh_token", None)
            if not isinstance(tokens.expires_in, int) or tokens.expires_in <= 0:
                raise ValueError("机器与企业令牌必须具有正数有效期")
            if set((tokens.scope or "").split()) - set(self.config.scopes):
                raise ValueError("授权服务器返回的 scope 超出连接配置")
        elif not token.get("refresh_token") and current:
            token["refresh_token"] = current["token"].get("refresh_token")
        self._put("oauth.tokens", {"token": token, "expires_at": time.time() + tokens.expires_in if tokens.expires_in is not None else None})

    async def get_client_info(self) -> OAuthClientInformationFull | None:
        value = self._get("oauth.client")
        if value:
            return OAuthClientInformationFull.model_validate(value)
        if self.config.client_id:
            client_secret = self.vault.get(self.scope, self.asset_id, "client_secret")
            return OAuthClientInformationFull(
                client_id=self.config.client_id, client_secret=client_secret,
                redirect_uris=[callback_url()], token_endpoint_auth_method=self.config.token_endpoint_auth_method,
            )
        return None

    async def set_client_info(self, client_info: OAuthClientInformationFull) -> None:
        if client_info.client_secret and len(client_info.client_secret.encode()) > 8192:
            raise ValueError("OAuth 客户端密钥超过大小限制")
        self._put("oauth.client", client_info.model_dump(mode="json", exclude_none=True))


class ConfiguredScopeProvider:
    """Check the challenge before the SDK conflates it with supported metadata."""

    async def _auth_flow(self, request):
        flow = super()._auth_flow(request)
        try:
            outgoing = await anext(flow)
            while True:
                response = yield outgoing
                if response.status_code == 401 or (
                    response.status_code == 403 and extract_field_from_www_auth(response, "error") == "insufficient_scope"
                ):
                    challenge = extract_scope_from_www_auth(response)
                    if challenge and set(challenge.split()) - set(self.tc_config.scopes):
                        raise AuthorizationRequired("远端要求额外 scope，请审核并修改连接配置")
                outgoing = await flow.asend(response)
        except StopAsyncIteration:
            return
        finally:
            await flow.aclose()


# SDK OAuth request construction is adapted under MIT; see THIRD_PARTY_NOTICES.md.
class DurableProvider(ConfiguredScopeProvider, OAuthClientProvider):
    def __init__(self, storage: TokenStorage, config: McpConfig, *, allow_authorization: bool, binding_nonce: str | None = None):
        self.tc_storage, self.tc_config, self.allow_authorization = storage, config, allow_authorization
        self.binding_nonce = binding_nonce
        super().__init__(
            config.url,
            client_metadata=OAuthClientMetadata(
                redirect_uris=[callback_url()], client_name="TC Studio", scope=" ".join(config.scopes) or None,
                token_endpoint_auth_method=config.token_endpoint_auth_method,
            ),
            storage=storage, client_metadata_url=config.client_metadata_url or None,
        )
        discovery = storage._get("oauth.discovery")
        if discovery:
            self.restore_discovery(discovery)

    def restore_discovery(self, payload: dict[str, Any]) -> None:
        self.context.oauth_metadata = OAuthMetadata.model_validate(payload["oauth_metadata"]) if payload.get("oauth_metadata") else None
        self.context.protected_resource_metadata = ProtectedResourceMetadata.model_validate(payload["protected_resource_metadata"]) if payload.get("protected_resource_metadata") else None
        self.context.protocol_version = payload.get("protocol_version")
        self.context.auth_server_url = payload.get("auth_server_url")

    def _select_authorization_server(self, advertised: list[str]) -> str:
        if self.tc_config.oauth_issuer:
            if not any(issuers_match(value, self.tc_config.oauth_issuer) for value in advertised):
                raise ValueError("MCP 未声明配置的授权服务器")
            return self.tc_config.oauth_issuer
        return super()._select_authorization_server(advertised)

    def _expected_issuer(self) -> str:
        # A configured issuer is the trust anchor for a pre-registered client.
        # The SDK's legacy no-PRM fallback otherwise uses the MCP resource
        # origin, which can incorrectly discard valid fixed credentials.
        return self.tc_config.oauth_issuer or super()._expected_issuer()

    def _get_token_endpoint(self) -> str:
        endpoint = super()._get_token_endpoint()
        issuer = self.tc_config.oauth_issuer or (str(self.context.oauth_metadata.issuer) if self.context.oauth_metadata else self.context.auth_server_url)
        if issuer and origin(endpoint) != origin(issuer):
            raise ValueError("令牌端点必须与授权服务器 issuer 同源")
        if self.tc_config.oauth_issuer and self.context.oauth_metadata and not issuers_match(str(self.context.oauth_metadata.issuer), self.tc_config.oauth_issuer):
            raise ValueError("授权服务器 issuer 与连接配置不匹配")
        self.tc_storage.check()
        return endpoint

    async def _refresh_token(self) -> httpx2.Request:
        self._get_token_endpoint()
        return await super()._refresh_token()

    async def _initialize(self) -> None:
        await super()._initialize()
        if self.tc_config.oauth_issuer and not self.context.auth_server_url:
            # Let the SDK's normal metadata path fetch the configured AS when
            # the resource server does not publish protected-resource metadata.
            self.context.auth_server_url = self.tc_config.oauth_issuer
        # The SDK loads token fields but does not restore its in-memory expiry
        # clock. Always restore the absolute persisted deadline on a new worker.
        value = self.tc_storage._get("oauth.tokens")
        self.context.token_expiry_time = value.get("expires_at") if value else None

    def discovery(self) -> dict[str, Any]:
        context = self.context
        return {
            "oauth_metadata": context.oauth_metadata.model_dump(mode="json", exclude_none=True) if context.oauth_metadata else None,
            "protected_resource_metadata": context.protected_resource_metadata.model_dump(mode="json", exclude_none=True) if context.protected_resource_metadata else None,
            "protocol_version": context.protocol_version, "auth_server_url": context.auth_server_url,
        }

    async def _handle_token_response(self, response: httpx2.Response) -> None:
        await super()._handle_token_response(response)
        self.tc_storage._put("oauth.discovery", self.discovery())

    async def _perform_authorization(self) -> httpx2.Request:
        if not self.allow_authorization:
            raise AuthorizationRequired()
        self._get_token_endpoint()
        context = self.context
        if not context.client_info or not context.client_metadata.redirect_uris:
            raise ValueError("OAuth 客户端尚未注册")
        pkce, state, attempt = PKCEParameters.generate(), secrets.token_urlsafe(32), secrets.token_hex(16)
        endpoint = str(context.oauth_metadata.authorization_endpoint) if context.oauth_metadata else context.get_authorization_base_url(context.server_url) + "/authorize"
        await NetworkPolicy(scope=self.tc_storage.scope, database_path=self.tc_storage.store.path).resolve(endpoint)
        params = {
            "response_type": "code", "client_id": context.client_info.client_id,
            "redirect_uri": str(context.client_metadata.redirect_uris[0]), "state": state,
            "code_challenge": pkce.code_challenge, "code_challenge_method": "S256",
        }
        if context.should_include_resource_param(context.protocol_version):
            params["resource"] = context.get_resource_url()
        requested = self._configured_scope(context.client_metadata.scope)
        context.client_metadata.scope = requested
        if requested:
            params["scope"] = requested
            if "offline_access" in requested.split():
                params["prompt"] = "consent"
        payload = {
            "attempt": attempt, "code_verifier": pkce.code_verifier,
            "client_metadata": context.client_metadata.model_dump(mode="json", exclude_none=True),
            "client_info": context.client_info.model_dump(mode="json", exclude_none=True),
            **self.discovery(),
        }
        if self.binding_nonce:
            payload["binding_hash"] = hashlib.sha256(self.binding_nonce.encode()).hexdigest()
        storage = self.tc_storage
        key_id, encrypted = storage.vault.seal(storage.scope, storage.asset_id, "oauth.state", encode(payload))
        with storage.store.connection(write=True) as connection:
            asset = storage.store._get(connection, storage.scope, storage.asset_id)
            if asset["version"] != storage.expected_version or not asset["enabled"]:
                raise ExtensionConflict("授权期间连接配置已变更")
            # Supersede older attempts, and remove expired PKCE data.
            connection.execute(
                "DELETE FROM extension_oauth_states WHERE expires_at<? OR (issuer=? AND tenant_id=? AND owner_subject=? AND asset_id=?)",
                (time.time(), *scope_values(storage.scope), storage.asset_id),
            )
            connection.execute(
                "INSERT INTO extension_oauth_states(state_hash,issuer,tenant_id,owner_subject,asset_id,asset_version,key_id,ciphertext,expires_at) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (hashlib.sha256(state.encode()).hexdigest(), *scope_values(storage.scope), storage.asset_id,
                 asset["version"], key_id, encrypted, time.time() + 600),
            )
        url = endpoint + ("&" if "?" in endpoint else "?") + urlencode(params)
        raise AuthorizationRequired(authorization_url=url, attempt=attempt)

    def _configured_scope(self, selected: str | None) -> str | None:
        configured = set(self.tc_config.scopes)
        selected_values = set((selected or "").split())
        if not selected_values:
            return " ".join(self.tc_config.scopes) or None
        advertised = []
        if self.context.protected_resource_metadata and self.context.protected_resource_metadata.scopes_supported is not None:
            advertised.append(set(self.context.protected_resource_metadata.scopes_supported))
        if self.context.oauth_metadata and self.context.oauth_metadata.scopes_supported is not None:
            advertised.append(set(self.context.oauth_metadata.scopes_supported))
        # mcp 2.3.0 treats an advertised supported-scope list as the scope to
        # request. It is a capability declaration, not a grant request. Keep
        # the configured least-privilege set in that case.
        if any(selected_values == values for values in advertised):
            return " ".join(self.tc_config.scopes) or None
        if selected_values - configured:
            raise AuthorizationRequired("远端要求额外 scope，请审核并修改连接配置")
        return " ".join(sorted(selected_values, key=self.tc_config.scopes.index)) if selected_values else None


async def complete_authorization(store: ExtensionStore, vault: SecretVault, *, state: str, code: str | None,
                                 response_issuer: str | None = None, error: str | None = None,
                                 binding_nonce: str | None = None, require_binding: bool = False) -> str:
    if not 20 <= len(state) <= 256 or code is not None and len(code) > 8192:
        raise ValueError("OAuth 回调参数无效")
    digest, now = hashlib.sha256(state.encode()).hexdigest(), time.time()
    with store.connection() as connection:
        row = connection.execute("SELECT * FROM extension_oauth_states WHERE state_hash=?", (digest,)).fetchone()
        if row is None or row["consumed_at"] is not None or row["expires_at"] <= now:
            raise ExtensionConflict("授权已过期或已使用，请重新授权")
        scope = AuthScope(row["issuer"], row["tenant_id"], row["owner_subject"])
        asset = store._get(connection, scope, row["asset_id"])
        if not asset["enabled"] or asset["version"] != row["asset_version"]:
            raise ExtensionConflict("授权对应的连接配置已变更")
        record = dict(row)
    payload = json.loads(vault.unseal(scope, asset["id"], "oauth.state", record["key_id"], record["ciphertext"]))
    expected_binding = str(payload.get("binding_hash") or "")
    if require_binding or expected_binding:
        actual_binding = hashlib.sha256(binding_nonce.encode()).hexdigest() if binding_nonce else ""
        if not expected_binding or not hmac.compare_digest(actual_binding, expected_binding):
            raise ExtensionPermissionError("OAuth 会话绑定校验失败，请在发起授权的同一浏览器中重试")
    lease = store.acquire_lease(scope, asset["id"], "oauth", ttl=120)
    if lease is None:
        raise ExtensionConflict("连接正在处理另一项授权，请重新授权")
    exchanging = False
    try:
        with store.connection(write=True) as connection:
            current = connection.execute("SELECT * FROM extension_oauth_states WHERE state_hash=?", (digest,)).fetchone()
            if current is None or current["consumed_at"] is not None or current["expires_at"] <= time.time():
                raise ExtensionConflict("授权已过期或已使用，请重新授权")
            connection.execute(
                "UPDATE extension_oauth_states SET consumed_at=?,status='exchanging' "
                "WHERE state_hash=? AND consumed_at IS NULL AND status='pending'",
                (time.time(), digest),
            )
            if connection.execute("SELECT changes()").fetchone()[0] != 1:
                raise ExtensionConflict("授权已过期或已使用，请重新授权")
        exchanging = True
        if error or not code:
            raise ValueError("授权被取消或授权服务器拒绝请求")
        config = McpConfig.model_validate(asset["config"])
        storage = TokenStorage(store, vault, scope, asset["id"], lease_id=lease["lease_id"], expected_version=asset["version"], config=config)
        provider = DurableProvider(storage, config, allow_authorization=False)
        context = provider.context
        context.client_metadata = OAuthClientMetadata.model_validate(payload["client_metadata"])
        context.client_info = OAuthClientInformationFull.model_validate(payload["client_info"])
        context.oauth_metadata = OAuthMetadata.model_validate(payload["oauth_metadata"]) if payload["oauth_metadata"] else None
        context.protected_resource_metadata = ProtectedResourceMetadata.model_validate(payload["protected_resource_metadata"]) if payload["protected_resource_metadata"] else None
        context.auth_server_url, context.protocol_version = payload["auth_server_url"], payload["protocol_version"]
        validate_authorization_response_iss(response_issuer, context.oauth_metadata)
        request = await provider._exchange_token_authorization_code(code, payload["code_verifier"])
        async with httpx2.AsyncClient(
            transport=GuardedTransport(
                NetworkPolicy(scope=scope, database_path=store.path),
                resource_url=config.url,
                request_guard=storage.check,
            ),
            trust_env=False,
            follow_redirects=False,
            timeout=httpx2.Timeout(30, connect=10),
        ) as http:
            response = await http.send(request)
            await provider._handle_token_response(response)
        with store.connection(write=True) as connection:
            connection.execute("UPDATE extension_oauth_states SET status='authorized',ciphertext=? WHERE state_hash=?", (b"", digest))
            store._audit(connection, scope, asset["id"], "oauth.authorized")
        return asset["id"]
    except BaseException:
        if exchanging:
            with store.connection(write=True) as connection:
                connection.execute("UPDATE extension_oauth_states SET status='failed',ciphertext=? WHERE state_hash=?", (b"", digest))
        raise
    finally:
        store.release_lease(scope, asset["id"], "oauth", lease["lease_id"])
