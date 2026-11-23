"""Host-owned MCP HTTP transport with per-request DNS validation and address pinning."""

from __future__ import annotations

import asyncio
from contextlib import suppress
import ipaddress
import socket
import ssl
from typing import Any, Callable
from urllib.parse import urlsplit

import anyio
import httpx2
from core.network_rules import WebsiteRules, canonical_hostname
from core.network_settings import deployment_network, extension_rules, network_scope, network_store
from core.runtime_context import AuthScope


def origin(url: str) -> tuple[str, str, int]:
    try:
        parsed = urlsplit(url)
        port = parsed.port if parsed.port is not None else (443 if parsed.scheme == "https" else 80)
        host = canonical_hostname(parsed.hostname or "")
    except (ValueError, UnicodeError) as exc:
        raise ValueError("扩展服务 URL 无效") from exc
    if parsed.scheme not in {"https", "http"} or not host or not 1 <= port <= 65535 or parsed.username is not None or parsed.password is not None or parsed.fragment:
        raise ValueError("扩展服务 URL 必须是不含凭据或片段的 HTTP(S) 绝对地址")
    if len(url) > 2048 or any(ord(char) <= 32 or char == "\\" for char in url):
        raise ValueError("扩展服务 URL 无效")
    return parsed.scheme, host, port


class NetworkPolicyError(ValueError):
    """A deliberate denial, separate from malformed upstream data or I/O."""


class WebsitePolicyError(NetworkPolicyError):
    """A scoped website rule denied the request before deployment/DNS checks."""


class NetworkResolutionError(ValueError):
    """A safe DNS failure without resolver or local network details."""


class NetworkPolicy:
    """Private HTTP requires a deployment allowlist; no browser user can grant it."""

    def __init__(self, *, approved_origins: list[str] | None = None, scope: AuthScope | None = None,
                 database_path: str | None = None):
        self._approved = None if approved_origins is None else {origin(value) for value in approved_origins}
        self.scope = scope or network_scope()
        self.store = network_store(database_path)

    @property
    def approved(self):
        if self._approved is not None:
            return self._approved
        return {origin(value) for value in self.deployment()["extension_private_origins"]}

    def deployment(self):
        return deployment_network(self.store)["values"]

    def check_resolved(self, url: str, address: str | None = None):
        key = self.validate_url(url)
        rules = WebsiteRules(mode="all_public") if self._approved is not None else extension_rules(self.scope, self.store)
        if not rules.allows(key[1]):
            raise WebsitePolicyError("目标网站被管理员的扩展网络访问规则拒绝")
        if address is not None:
            self._check_address(address, key, self.approved)
        return key

    @staticmethod
    def _check_address(value, key, approved):
        address = ipaddress.ip_address(value)
        if getattr(address, "ipv4_mapped", None) is not None:
            address = address.ipv4_mapped
        if address.is_unspecified or address.is_multicast or str(address) in {
            "169.254.169.254", "100.100.100.200", "168.63.129.16", "fd00:ec2::254",
        }:
            raise NetworkPolicyError("扩展网络目标不可用")
        if not address.is_global and key not in approved:
            raise NetworkPolicyError("扩展网络禁止访问未经批准的内部地址")
        if address.version == 6 and (address.sixtofour is not None or address.teredo is not None
                                    or address in ipaddress.ip_network("64:ff9b::/96")
                                    or address in ipaddress.ip_network("64:ff9b:1::/48")):
            raise NetworkPolicyError("扩展网络不支持地址转换隧道")

    def validate_url(self, url: str) -> tuple[str, str, int]:
        key = origin(url)
        if key[0] != "https" and key not in self.approved:
            raise NetworkPolicyError("扩展连接默认要求 HTTPS；内部 HTTP 必须由部署管理员批准准确来源")
        return key

    async def resolve(self, url: str) -> tuple[tuple[str, str, int], str]:
        key = self.check_resolved(url)
        try:
            with anyio.fail_after(5):
                records = await anyio.getaddrinfo(key[1], key[2], type=socket.SOCK_STREAM)
        except socket.gaierror:
            raise NetworkResolutionError("扩展域名 DNS 解析失败，请检查部署网络") from None
        addresses = sorted({record[4][0].split("%", 1)[0] for record in records})
        if not addresses or len(addresses) > 32:
            raise ValueError("扩展域名未解析到有效地址")
        approved = self.approved
        for value in addresses:
            self._check_address(value, key, approved)
        return key, addresses[0]


class _BoundedStream(httpx2.AsyncByteStream):
    def __init__(self, source: httpx2.AsyncByteStream, limit: int, guard: Callable[[], None] | None = None):
        self.source, self.limit = source, limit
        self.guard = guard

    async def __aiter__(self):
        total = 0
        pending = None
        iterator = self.source.__aiter__()
        try:
            while True:
                if self.guard is not None:
                    self.guard()
                pending = asyncio.ensure_future(anext(iterator))
                while not pending.done():
                    await asyncio.wait({pending}, timeout=0.5)
                    if self.guard is not None:
                        self.guard()
                try:
                    chunk = pending.result()
                except StopAsyncIteration:
                    break
                finally:
                    if pending.done():
                        pending = None
                total += len(chunk)
                if total > self.limit:
                    raise ValueError("扩展服务响应超过大小限制")
                yield chunk
        finally:
            import anyio
            with anyio.CancelScope(shield=True):
                if pending is not None:
                    pending.cancel()
                    with suppress(asyncio.CancelledError, StopAsyncIteration, Exception):
                        await pending
                with suppress(Exception):
                    await self.source.aclose()

    async def aclose(self):
        await self.source.aclose()


class GuardedTransport(httpx2.AsyncBaseTransport):
    def __init__(self, policy: NetworkPolicy, *, resource_url: str, secret_headers: set[str] | None = None,
                 verify: ssl.SSLContext | bool = True, max_response_bytes: int = 4 * 1024 * 1024,
                 request_guard: Callable[[], None] | None = None):
        self.policy, self.resource_origin = policy, origin(resource_url)
        self.secret_headers = {name.lower() for name in secret_headers or set()}
        self.request_guard = request_guard
        if verify is True:
            deployment = policy.deployment()
            verify = ssl.create_default_context(cafile=deployment["extension_ca_file"] or None)
            certificate, key = deployment["extension_client_cert"], deployment["extension_client_key"]
            if bool(certificate) != bool(key):
                raise ValueError("扩展 mTLS 证书与私钥必须同时配置")
            if certificate:
                verify.load_cert_chain(certificate, key)
        self.verify, self.max_response_bytes = verify, max_response_bytes
        self._transports: dict[tuple[Any, ...], httpx2.AsyncHTTPTransport] = {}

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        key, address = await self.policy.resolve(str(request.url))
        if key != self.resource_origin and any(name in request.headers for name in self.secret_headers):
            raise ValueError("禁止向其他来源转发连接的静态凭据")
        default_port = 443 if key[0] == "https" else 80
        host_header = key[1] if key[2] == default_port else f"{key[1]}:{key[2]}"
        if ":" in key[1]:
            host_header = f"[{key[1]}]" + (f":{key[2]}" if key[2] != default_port else "")
        # A pool belongs to the original origin as well as the pinned address.
        # Two names on the same IP cannot reuse a TLS session with the wrong SNI.
        pool_key = (*key, address)
        if pool_key not in self._transports:
            if len(self._transports) >= 16:
                raise ValueError("扩展连接访问的网络目标过多")
            self._transports[pool_key] = httpx2.AsyncHTTPTransport(
                verify=self.verify, trust_env=False, retries=0, http2=False,
                proxy=self.policy.deployment()["extension_proxy_url"] or None,
                limits=httpx2.Limits(max_connections=4, max_keepalive_connections=2),
            )
        headers = httpx2.Headers(request.headers)
        headers["Host"] = host_header
        headers["Accept-Encoding"] = "identity"
        pinned = httpx2.Request(
            request.method, request.url.copy_with(host=address), headers=headers, stream=request.stream,
            extensions={**request.extensions, "sni_hostname": key[1]},
        )
        if self.request_guard is not None:
            self.request_guard()
        self.policy.check_resolved(str(request.url), address)
        response = await self._transports[pool_key].handle_async_request(pinned)
        if response.headers.get("content-encoding", "identity").lower() != "identity":
            await response.aclose()
            raise ValueError("扩展服务不支持压缩响应；请返回有界未压缩内容")
        response.stream = _BoundedStream(response.stream, self.max_response_bytes,
                                        lambda: self.policy.check_resolved(str(request.url), address))
        return response

    async def aclose(self) -> None:
        transports, self._transports = self._transports, {}
        for transport in transports.values():
            await transport.aclose()
