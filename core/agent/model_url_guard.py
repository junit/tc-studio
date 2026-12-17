"""共享的模型出站地址 SSRF 守卫。

apis/agent.py 的 API 层校验与 core 层（engine / bot_manager）的实际出站请求
都必须经过同一份校验逻辑，避免"仅发现接口校验、执行路径绕过"的缺口。
"""

from __future__ import annotations

import ipaddress
import socket
from urllib.parse import urlparse, urlunparse

import httpx2

from core.agent.providers import OFFICIAL_MODEL_HOSTS, TRUSTED_OFFICIAL_HOSTS
from core.namespace import get_env
from core.network_rules import is_blocked_public_ip

LOCAL_MODEL_ALLOWED_PORTS = {11434, 8080}
LOCAL_MODEL_HOSTS = {"localhost", "127.0.0.1", "::1"}
PRIVATE_MODEL_HOSTS_ENV = "ALLOW_PRIVATE_MODEL_HOSTS"

_OFFICIAL_MODEL_HOSTS = OFFICIAL_MODEL_HOSTS
_TRUSTED_OFFICIAL_HOSTS = TRUSTED_OFFICIAL_HOSTS
_FAKE_IP_NETWORKS = (ipaddress.ip_network("198.18.0.0/15"),)


class UnsafeModelUrlError(ValueError):
    """模型 Base URL 指向被禁止的网络位置时抛出。"""


def _configured_private_model_hosts() -> tuple[set[str], tuple[ipaddress._BaseNetwork, ...]]:
    """读取显式信任的私有模型主机。

    The value is deliberately an exact host/IP (or CIDR) allowlist.  Wildcards
    are not supported because they would turn a typo in an internal DNS name
    into a broad SSRF exception.  The setting is read for every validation so
    deployments and tests can change it without a process restart.
    """
    hosts: set[str] = set()
    networks: list[ipaddress._BaseNetwork] = []
    raw_hosts = get_env(PRIVATE_MODEL_HOSTS_ENV, default="") or ""
    for raw_host in raw_hosts.split(","):
        host = raw_host.strip().lower().rstrip(".")
        if not host:
            continue
        # Environment values are hosts, not URLs.  Permit bracketed IPv6 for
        # consistency with URL notation while rejecting host:port entries.
        if host.startswith("[") and host.endswith("]"):
            host = host[1:-1]
        try:
            if "/" in host:
                networks.append(ipaddress.ip_network(host, strict=False))
            else:
                ipaddress.ip_address(host)
                hosts.add(host)
        except ValueError:
            # A non-IP value is an exact DNS name.  Invalid-looking values are
            # ignored rather than accidentally broadening the exception.
            if ":" not in host and "/" not in host and " " not in host:
                hosts.add(host)
    return hosts, tuple(networks)


def _is_private_network_address(address: ipaddress._BaseAddress) -> bool:
    """Return whether an address is a usable RFC1918/unique-local target."""
    return (
        address.is_private
        and not address.is_loopback
        and not address.is_link_local
        and not address.is_reserved
        and not address.is_multicast
        and not address.is_unspecified
    )


def _is_configured_private_host(host: str, addresses: set[ipaddress._BaseAddress]) -> bool:
    """Check an explicit host/CIDR allowlist without allowing public DNS."""
    configured_hosts, configured_networks = _configured_private_model_hosts()
    host_matches = host in configured_hosts
    if not host_matches:
        try:
            literal = ipaddress.ip_address(host)
        except ValueError:
            literal = None
        host_matches = literal is not None and any(literal in network for network in configured_networks)
    return host_matches and bool(addresses) and all(_is_private_network_address(address) for address in addresses)


def _is_trusted_official_model_host(host: str, addresses: set[ipaddress._BaseAddress]) -> bool:
    """对已知的官方公共模型服务进行安全放行（免配置开箱即用）。

    当宿主机运行 Clash、Surge 等开启 TUN 模式的透明代理时，公网域名常被映射至
    RFC 2544 测量/Fake-IP 保留网段 198.18.0.0/15。
    只要目标域名严格属于内置官方公网服务域名列表，且未被重定向至
    环回（127.0.0.1）或链路本地（169.254.x.x）等高危内网目标，即自动予以信任放行。
    """
    if host not in _TRUSTED_OFFICIAL_HOSTS:
        return False
    if not addresses:
        return False
    for address in addresses:
        if (
            address.is_loopback
            or address.is_link_local
            or address.is_multicast
            or address.is_unspecified
        ):
            return False
        # 允许真正的公网 IP 或 Clash/Surge 常见的 198.18.0.0/15 Fake-IP 保留网段
        is_fake_ip = any(address in net for net in _FAKE_IP_NETWORKS)
        if address.is_private and not is_fake_ip:
            return False
    return True


def _local_model_allowed_ports() -> set[int]:
    """读取显式配置的本地模型端口白名单，默认不放宽。"""
    raw_ports = get_env("LOCAL_MODEL_ALLOWED_PORTS", default="") or ""
    if not raw_ports.strip():
        return set(LOCAL_MODEL_ALLOWED_PORTS)
    ports: set[int] = set()
    for raw_port in raw_ports.split(","):
        try:
            port = int(raw_port.strip())
        except ValueError:
            continue
        if 1 <= port <= 65535:
            ports.add(port)
    return ports or set(LOCAL_MODEL_ALLOWED_PORTS)


def validate_model_base_url(base_url: str) -> str:
    """允许公网模型端点与 Ollama 本地白名单端口，拒绝 SSRF 目标。"""
    try:
        parsed = urlparse(base_url)
        host = parsed.hostname
        port = parsed.port
    except (TypeError, ValueError) as exc:
        raise UnsafeModelUrlError("Base URL 必须是有效的 http(s) 地址") from exc
    if parsed.scheme not in {"http", "https"} or not host:
        raise UnsafeModelUrlError("Base URL 必须是有效的 http(s) 地址")
    if parsed.username or parsed.password:
        raise UnsafeModelUrlError("Base URL 不得包含账号密码")

    host = host.lower().rstrip(".")
    if host in LOCAL_MODEL_HOSTS:
        # The implicit Ollama port obeys the same allowlist as an explicit one.
        effective_port = 11434 if port is None else port
        allowed = _local_model_allowed_ports()
        if effective_port not in allowed:
            allowed_ports = ", ".join(str(item) for item in sorted(allowed))
            raise UnsafeModelUrlError(
                f"本地模型端口不在允许列表，仅支持：{allowed_ports}；可通过 TC_STUDIO_LOCAL_MODEL_ALLOWED_PORTS 配置"
            )
        if port is None:
            netloc = parsed.hostname
            if ":" in netloc and not netloc.startswith("["):
                netloc = f"[{netloc}]"
            return urlunparse(parsed._replace(netloc=f"{netloc}:11434")).rstrip("/")
        return base_url.rstrip("/")

    try:
        literal_address = ipaddress.ip_address(host)
    except ValueError:
        literal_address = None

    try:
        addresses = {literal_address} if literal_address is not None else {
            ipaddress.ip_address(info[4][0])
            for info in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        }
    except (OSError, ValueError) as exc:
        raise UnsafeModelUrlError("Base URL 域名无法安全解析") from exc

    if _is_configured_private_host(host, addresses):
        return base_url.rstrip("/")

    if _is_trusted_official_model_host(host, addresses):
        return base_url.rstrip("/")

    if not addresses or any(_is_blocked_public_address(address) for address in addresses):
        raise UnsafeModelUrlError("禁止访问内网、环回、链路本地或保留地址")
    return base_url.rstrip("/")


def _is_blocked_public_address(address: ipaddress._BaseAddress) -> bool:
    return is_blocked_public_ip(address)


def create_guarded_httpx_client(*, timeout: Any) -> httpx2.Client:
    """Create a redirect-disabled HTTP client that re-validates the target URL on send."""

    def _validate_outbound_request(request: httpx2.Request) -> None:
        validate_model_base_url(str(request.url))

    return httpx2.Client(
        follow_redirects=False,
        trust_env=False,
        timeout=timeout,
        event_hooks={"request": [_validate_outbound_request]},
    )


def is_local_model_base_url(base_url: str) -> bool:
    host = (urlparse(base_url).hostname or "").lower().rstrip(".")
    configured_hosts, configured_networks = _configured_private_model_hosts()
    if host in configured_hosts or host in LOCAL_MODEL_HOSTS:
        return True
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        return False
    return any(literal in network for network in configured_networks)


def is_official_model_base_url(provider: str, base_url: str) -> bool:
    host = (urlparse(base_url).hostname or "").lower().rstrip(".")
    normalized_provider = (provider or "").strip().lower()
    if normalized_provider == "ollama":
        return False
    return host in _OFFICIAL_MODEL_HOSTS.get(normalized_provider, set())
