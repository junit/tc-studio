"""Pinned official OAuth extensions and a bounded RFC 8693 enterprise IdP leg.

No ambient application login token, user-supplied Python callback, or cached
ID-JAG is used. Network calls run outside SQLite transactions under the owning
MCP admission and OAuth lease. SDK internals are pinned to mcp 2.3.0.
"""

from __future__ import annotations

import base64
import secrets
import time
from typing import Callable
from urllib.parse import quote

import httpx2
import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from mcp.client.auth.extensions.client_credentials import ClientCredentialsOAuthProvider, PrivateKeyJWTOAuthProvider
from mcp.client.auth.extensions.identity_assertion import IdentityAssertionOAuthProvider
from mcp.client.auth.utils import build_oauth_authorization_server_metadata_discovery_urls, issuers_match
from mcp.shared.auth import OAuthMetadata

from .config import McpConfig
from .network import GuardedTransport, NetworkPolicy, origin
from .oauth import AuthorizationRequired, ConfiguredScopeProvider, DurableProvider, TokenStorage

ID_JAG = "urn:ietf:params:oauth:token-type:id-jag"
TOKEN_EXCHANGE = "urn:ietf:params:oauth:grant-type:token-exchange"


def required(storage: TokenStorage, field: str) -> str:
    storage.check()
    value = storage.vault.get(storage.scope, storage.asset_id, field)
    if not value:
        raise AuthorizationRequired("请先保存此个人连接所需的认证凭据")
    return value


def validate_private_key(value: str, algorithm: str):
    try:
        if len(value.encode()) > 16384:
            raise ValueError
        key = serialization.load_pem_private_key(value.encode(), password=None)
        if algorithm == "RS256" and isinstance(key, rsa.RSAPrivateKey) and 2048 <= key.key_size <= 4096:
            return key
        if algorithm == "ES256" and isinstance(key, ec.EllipticCurvePrivateKey) and isinstance(key.curve, ec.SECP256R1):
            return key
    except (ValueError, TypeError):
        pass
    raise ValueError("私钥必须是未加密 PEM，RS256 使用 2048–4096 位 RSA，ES256 使用 P-256")


def sign_assertion(config: McpConfig, key: str, audience: str) -> str:
    now = int(time.time())
    return jwt.encode(
        {"iss": config.client_id, "sub": config.client_id, "aud": audience,
         "iat": now, "exp": now + 60, "jti": secrets.token_urlsafe(24)},
        validate_private_key(key, config.jwt_algorithm), algorithm=config.jwt_algorithm,
        headers={"kid": config.jwt_key_id} if config.jwt_key_id else None,
    )


def client_authentication(data: dict, client_id: str, secret: str | None, method: str) -> tuple[dict, dict]:
    data = {**data, "client_id": client_id}
    headers = {"Content-Type": "application/x-www-form-urlencoded"}
    if method == "client_secret_basic":
        if not secret:
            raise AuthorizationRequired("缺少 OAuth 客户端密钥")
        encoded = quote(client_id, safe="") + ":" + quote(secret, safe="")
        headers["Authorization"] = "Basic " + base64.b64encode(encoded.encode()).decode()
    elif method == "client_secret_post":
        if not secret:
            raise AuthorizationRequired("缺少 OAuth 客户端密钥")
        data["client_secret"] = secret
    elif method != "none":
        raise ValueError("不支持此客户端认证方法")
    return data, headers


def token_endpoint(metadata: OAuthMetadata, issuer: str, *, policy: NetworkPolicy | None = None) -> str:
    if not issuers_match(str(metadata.issuer), issuer) or not metadata.token_endpoint:
        raise ValueError("授权服务元数据与配置的 issuer 不匹配")
    endpoint = str(metadata.token_endpoint)
    (policy or NetworkPolicy()).validate_url(endpoint)
    if origin(endpoint) != origin(issuer):
        raise ValueError("令牌端点必须与配置的 issuer 同源")
    return endpoint


async def discover_metadata(issuer: str, *, policy: NetworkPolicy | None = None,
                            request_guard: Callable[[], None] | None = None) -> OAuthMetadata:
    effective_policy = policy or NetworkPolicy()
    async with httpx2.AsyncClient(
        transport=GuardedTransport(effective_policy, resource_url=issuer, max_response_bytes=128 * 1024,
                                   request_guard=request_guard),
        trust_env=False, follow_redirects=False, timeout=httpx2.Timeout(10, connect=5),
    ) as http:
        for url in build_oauth_authorization_server_metadata_discovery_urls(issuer, issuer):
            if request_guard:
                request_guard()
            response = await http.get(url)
            if request_guard:
                request_guard()
            if response.status_code == 404:
                continue
            if response.status_code != 200:
                raise ValueError("授权服务元数据读取失败")
            metadata = OAuthMetadata.model_validate_json(await response.aread())
            token_endpoint(metadata, issuer, policy=effective_policy)
            return metadata
    raise ValueError("授权服务未提供有效元数据")


class _DurableMachine(ConfiguredScopeProvider):
    # Reuse the durable discovery/expiry hooks, never the interactive code flow.
    restore_discovery = DurableProvider.restore_discovery
    discovery = DurableProvider.discovery

    def _restore(self, storage, config):
        self.tc_storage, self.tc_config = storage, config
        value = storage._get("oauth.discovery")
        if value:
            self.restore_discovery(value)

    async def _initialize(self):
        await super()._initialize()
        # Fixed client credentials are intentionally not issuer-bound in the
        # SDK's client-info record. The configured issuer is enforced through
        # _expected_issuer and the token-endpoint checks below.
        if self.tc_config.oauth_issuer and not self.context.auth_server_url:
            self.context.auth_server_url = self.tc_config.oauth_issuer
        value = self.tc_storage._get("oauth.tokens")
        self.context.token_expiry_time = value.get("expires_at") if value else None

    def _expected_issuer(self):
        return self.tc_config.oauth_issuer

    async def _handle_token_response(self, response):
        await super()._handle_token_response(response)
        self.tc_storage._put("oauth.discovery", self.discovery())

    def _select_authorization_server(self, advertised):
        if not any(issuers_match(value, self.tc_config.oauth_issuer) for value in advertised):
            raise ValueError("MCP 未声明配置的授权服务器")
        return self.tc_config.oauth_issuer

    def _get_token_endpoint(self):
        self.tc_storage.check()
        if not self.context.oauth_metadata:
            raise ValueError("机器认证需要授权服务元数据")
        policy = NetworkPolicy(scope=self.tc_storage.scope, database_path=self.tc_storage.store.path)
        return token_endpoint(self.context.oauth_metadata, self.tc_config.oauth_issuer, policy=policy)

    async def _perform_authorization(self):
        self._get_token_endpoint()
        selected = set((self.context.client_metadata.scope or "").split())
        configured = set(self.tc_config.scopes)
        advertised = []
        if self.context.protected_resource_metadata and self.context.protected_resource_metadata.scopes_supported is not None:
            advertised.append(set(self.context.protected_resource_metadata.scopes_supported))
        if self.context.oauth_metadata and self.context.oauth_metadata.scopes_supported is not None:
            advertised.append(set(self.context.oauth_metadata.scopes_supported))
        if not selected or any(selected == values for values in advertised):
            selected = configured
        elif selected - configured:
            raise AuthorizationRequired("远端要求额外 scope，请审核并修改连接配置")
        self.context.client_metadata.scope = " ".join(
            value for value in self.tc_config.scopes if value in selected
        ) or None
        request = await super()._perform_authorization()
        return request


class SecretMachineProvider(_DurableMachine, ClientCredentialsOAuthProvider):
    def __init__(self, storage: TokenStorage, config: McpConfig):
        super().__init__(config.url, storage, config.client_id, required(storage, "client_secret"),
                         token_endpoint_auth_method=config.token_endpoint_auth_method,
                         scope=" ".join(config.scopes) or None, issuer=config.oauth_issuer)
        self._restore(storage, config)


class KeyMachineProvider(_DurableMachine, PrivateKeyJWTOAuthProvider):
    def __init__(self, storage: TokenStorage, config: McpConfig):
        key = required(storage, "private_key")
        validate_private_key(key, config.jwt_algorithm)

        async def assertion(audience):
            storage.check()
            return sign_assertion(config, key, audience)

        super().__init__(config.url, storage, config.client_id, assertion,
                         scope=" ".join(config.scopes) or None, issuer=config.oauth_issuer)
        self._restore(storage, config)


class EnterpriseProvider(IdentityAssertionOAuthProvider):
    def __init__(self, storage: TokenStorage, config: McpConfig):
        self.tc_storage, self.tc_config = storage, config
        super().__init__(config.url, storage, config.client_id, required(storage, "client_secret"),
                         config.oauth_issuer, self._id_jag, scope=" ".join(config.scopes) or None,
                         token_endpoint_auth_method=config.token_endpoint_auth_method)

    async def _id_jag(self, audience, resource):
        config, storage = self.tc_config, self.tc_storage
        policy = NetworkPolicy(scope=storage.scope, database_path=storage.store.path)
        metadata = await discover_metadata(config.idp_issuer, policy=policy, request_guard=storage.check)
        data, headers = client_authentication(
            {"grant_type": TOKEN_EXCHANGE, "subject_token": required(storage, "idp.subject_token"),
             "subject_token_type": config.subject_token_type, "requested_token_type": ID_JAG,
             "audience": audience, "resource": resource, **({"scope": " ".join(config.scopes)} if config.scopes else {})},
            config.idp_client_id, required(storage, "idp.client_secret"), config.idp_token_auth_method,
        )
        async with httpx2.AsyncClient(
            transport=GuardedTransport(policy, resource_url=config.idp_issuer, max_response_bytes=128 * 1024,
                                       request_guard=storage.check),
            trust_env=False, follow_redirects=False, timeout=httpx2.Timeout(10, connect=5),
        ) as http:
            storage.check()
            response = await http.post(token_endpoint(metadata, config.idp_issuer, policy=policy), data=data, headers=headers)
            storage.check()
            if response.status_code != 200:
                raise AuthorizationRequired("企业 IdP 拒绝授权，请检查个人凭据或联系管理员")
            value = response.json()
        if not isinstance(value, dict) or value.get("issued_token_type") != ID_JAG or not isinstance(value.get("access_token"), str) or len(value["access_token"]) > 65536:
            raise ValueError("企业 IdP 未返回有效 ID-JAG")
        # Fresh assertion goes directly to the pinned AS, never to disk or a log.
        return value["access_token"]

    def _build_token_request(self, scope, assertion):
        self.tc_storage.check()
        if set((scope or "").split()) - set(self.tc_config.scopes):
            raise AuthorizationRequired("远端要求额外 scope，请审核并修改连接配置")
        return super()._build_token_request(" ".join(self.tc_config.scopes) or None, assertion)

    async def _auth_flow(self, request):
        if not self._initialized:
            stored = self.tc_storage._get("oauth.tokens")
            self._tokens = await self.tc_storage.get_tokens() if stored else None
            self._expiry = stored.get("expires_at") if stored else None
            # The SDK's relative expires_in clock would turn an expired token
            # into a briefly valid one. Restore the absolute deadline once and
            # mark initialization complete before delegating to its flow.
            self._initialized = True
        if self._token_endpoint is None:
            saved = self.tc_storage._get("oauth.discovery")
            policy = NetworkPolicy(scope=self.tc_storage.scope, database_path=self.tc_storage.store.path)
            metadata = OAuthMetadata.model_validate(saved["oauth_metadata"]) if saved and saved.get("oauth_metadata") else await discover_metadata(
                self.tc_config.oauth_issuer,
                policy=policy,
                request_guard=self.tc_storage.check,
            )
            self._token_endpoint = token_endpoint(metadata, self.tc_config.oauth_issuer, policy=policy)
            # The SDK's URL model canonicalizes a root issuer with a slash.
            # JWT audiences use the metadata issuer's exact spelling.
            self._issuer = str(metadata.issuer)
            if not saved:
                self.tc_storage._put("oauth.discovery", {"oauth_metadata": metadata.model_dump(mode="json", exclude_none=True)})
        flow = super()._auth_flow(request)
        response = None
        try:
            while True:
                outgoing = await flow.asend(response)
                response = yield outgoing
        except StopAsyncIteration:
            return
        finally:
            await flow.aclose()


def machine_provider(storage: TokenStorage, config: McpConfig):
    return {"client-credentials": SecretMachineProvider, "private-key-jwt": KeyMachineProvider,
            "enterprise": EnterpriseProvider}[config.auth_type](storage, config)
