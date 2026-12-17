"""Pure, shared website rules. These never grant access to private addresses."""

from __future__ import annotations

import ipaddress
import re
from typing import Any, Literal

import httpx2
from pydantic import BaseModel, ConfigDict, field_validator, model_validator

CAPABILITY_POLICY_KEY = "agent.capabilities.v1"

CLOUD_METADATA_IPS: frozenset[str] = frozenset(
    {"169.254.169.254", "100.100.100.200", "168.63.129.16", "fd00:ec2::254"}
)
IPV6_NAT64_NETWORKS: tuple[ipaddress.IPv6Network, ...] = (
    ipaddress.ip_network("64:ff9b::/96"),
    ipaddress.ip_network("64:ff9b:1::/48"),
)


def is_ipv6_transition_address(
    address: ipaddress._BaseAddress,
    *,
    include_ipv4_mapped: bool = True,
) -> bool:
    """Detect IPv6 address-translation/tunnel forms (NAT64, 6to4, Teredo, IPv4-mapped)."""
    if not isinstance(address, ipaddress.IPv6Address):
        return False
    if include_ipv4_mapped and address.ipv4_mapped is not None:
        return True
    return (
        address.sixtofour is not None
        or address.teredo is not None
        or any(address in net for net in IPV6_NAT64_NETWORKS)
    )


def is_cloud_metadata_or_unusable(address: ipaddress._BaseAddress) -> bool:
    """Return True if an address is unspecified, multicast, or a cloud metadata IP."""
    return (
        address.is_unspecified
        or address.is_multicast
        or str(address) in CLOUD_METADATA_IPS
    )


def is_blocked_public_ip(address: ipaddress._BaseAddress) -> bool:
    """Reject non-global, metadata, reserved, or IPv6 transition addresses."""
    return (
        not address.is_global
        or address.is_reserved
        or is_cloud_metadata_or_unusable(address)
        or is_ipv6_transition_address(address, include_ipv4_mapped=True)
    )


def canonical_hostname(value: str) -> str:
    value = value.rstrip(".")
    try:
        return str(ipaddress.ip_address(value))
    except ValueError:
        try:
            # Use the transport's IDNA profile. Python's built-in IDNA codec
            # folds ß to ss, while the HTTP client sends xn--fa-hia for faß.
            return httpx2.URL("https://" + value).raw_host.decode("ascii").lower()
        except (httpx2.InvalidURL, UnicodeError, ValueError) as exc:
            raise ValueError("域名编码无效") from exc


def domain_pattern(value: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip() or len(value) > 255:
        raise ValueError("请输入完整域名或 *.example.com，不填写协议、路径或空白")
    wildcard = value.startswith("*.")
    raw = value[2:] if wildcard else value
    if any(char in raw for char in "/:@?#[]\\%*"):
        raise ValueError("域名不能包含协议、路径或其它通配符")
    try:
        host = canonical_hostname(raw)
    except UnicodeError as exc:
        raise ValueError("域名编码无效") from exc
    if not host or len(host) > 253 or any(
        not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
        for label in host.split(".")
    ):
        raise ValueError("域名格式无效；通配符只能位于开头的 *.")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        raise ValueError("网站规则使用域名，IP 目标需单独批准准确来源")
    return ("*." if wildcard else "") + host


def matches_domain(host: str, pattern: str) -> bool:
    host = canonical_hostname(host)
    return host.endswith(pattern[1:]) if pattern.startswith("*.") else host == pattern


class WebsiteRules(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    mode: Literal["disabled", "allowlist", "all_public"] = "allowlist"
    allowed_domains: tuple[str, ...] = ()
    denied_domains: tuple[str, ...] = ()

    @model_validator(mode="before")
    @classmethod
    def star_mode(cls, value):
        if isinstance(value, dict) and isinstance(value.get("allowed_domains"), (list, tuple)):
            allowed = value["allowed_domains"]
            if "*" in allowed:
                if len(allowed) != 1 or value.get("mode", "all_public") not in {"allowlist", "all_public"}:
                    raise ValueError("* 必须单独使用，表示允许所有公网 HTTPS 网站")
                value = {**value, "mode": "all_public", "allowed_domains": []}
        return value

    @field_validator("allowed_domains", "denied_domains", mode="before")
    @classmethod
    def domains(cls, value):
        if not isinstance(value, (list, tuple)) or len(value) > 64:
            raise ValueError("每份网站列表最多 64 项")
        result = tuple(domain_pattern(item) for item in value)
        if len(set(result)) != len(result):
            raise ValueError("域名不能重复")
        return result

    def allows(self, host: str) -> bool:
        if self.mode == "disabled" or any(matches_domain(host, item) for item in self.denied_domains):
            return False
        return self.mode == "all_public" or any(matches_domain(host, item) for item in self.allowed_domains)

    def configured(self) -> bool:
        return self.mode == "all_public" or (self.mode == "allowlist" and bool(self.allowed_domains))
