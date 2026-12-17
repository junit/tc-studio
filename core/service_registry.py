"""Declarative registry of supported Tencent Cloud service descriptors."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal


@dataclass(frozen=True)
class ServiceDescriptor:
    """Declarative metadata for a cloud service supported by TC Studio."""

    id: str
    name: str
    short_name: str
    tag: str
    description: str
    protocol: Literal["rest", "api3", "openapi"] = "api3"
    default_version: str = ""
    doc_url: str = ""
    icon_name: Literal["message", "video", "cloud"] = "cloud"
    badge_color: str = "blue"
    catalog_filename: str = ""
    probe_action: str = ""
    probe_payload: dict[str, Any] = field(default_factory=dict)
    credential_keys: tuple[str, ...] = ("tc_secret_id", "tc_secret_key")
    summary_fields: tuple[tuple[str, str], ...] = ()

    def to_service_dict(self, *, api_count: int | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "id": self.id,
            "name": self.name,
            "short_name": self.short_name,
            "tag": self.tag,
            "description": self.description,
            "protocol": self.protocol,
            "default_version": self.default_version,
            "doc_url": self.doc_url,
            "icon_name": self.icon_name,
            "badge_color": self.badge_color,
        }
        if api_count is not None:
            payload["api_count"] = api_count
        return payload


SERVICE_DESCRIPTORS: tuple[ServiceDescriptor, ...] = (
    ServiceDescriptor(
        id="im",
        name="即时通信 IM",
        short_name="IM",
        tag="TIM",
        description="单聊/群聊/全员推送/会话与资料管理等全量 REST API",
        protocol="rest",
        default_version="",
        doc_url="https://cloud.tencent.com/document/product/269/1520",
        icon_name="message",
        badge_color="blue",
        catalog_filename="tim_full_catalog.json",
        credential_keys=("sdkappid", "secret_key"),
        summary_fields=(
            ("GroupId", "群组 ID"),
            ("GroupIdList", "群组列表"),
            ("Accounts", "目标账号"),
            ("To_Account", "接收账号"),
            ("From_Account", "发送账号"),
            ("UserID", "用户 ID"),
            ("Account", "账号"),
        ),
    ),
    ServiceDescriptor(
        id="live",
        name="云直播 (CSS)",
        short_name="云直播",
        tag="CSS",
        description="流状态查询/在线流管理/禁推流/断流/转码与录制规则/防盗链鉴权",
        protocol="api3",
        default_version="2018-08-01",
        doc_url="https://cloud.tencent.com/document/product/267/20455",
        icon_name="video",
        badge_color="emerald",
        catalog_filename="live_full_catalog.json",
        probe_action="DescribeLiveDomains",
        probe_payload={"PageSize": 10, "PageNum": 1},
        summary_fields=(
            ("StreamName", "直播流"),
            ("DomainName", "域名"),
            ("AppName", "应用名"),
            ("ResumeTime", "解禁时间"),
        ),
    ),
    ServiceDescriptor(
        id="trtc",
        name="实时音视频 (TRTC)",
        short_name="TRTC",
        tag="TRTC",
        description="实时音视频房间管理与通话质量监控接口",
        protocol="api3",
        default_version="2019-07-22",
        doc_url="https://cloud.tencent.com/document/product/647",
        icon_name="video",
        badge_color="blue",
        probe_action="DescribeTrtcRoomId",
    ),
    ServiceDescriptor(
        id="vod",
        name="云点播 (VOD)",
        short_name="云点播",
        tag="VOD",
        description="媒资上传/转码与点播播放管理接口",
        protocol="api3",
        default_version="2018-07-17",
        doc_url="https://cloud.tencent.com/document/product/266",
        icon_name="video",
        badge_color="blue",
        probe_action="DescribeMediaInfos",
    ),
    ServiceDescriptor(
        id="cvm",
        name="云服务器 (CVM)",
        short_name="CVM",
        tag="CVM",
        description="基础算力与可用区探测接口",
        protocol="api3",
        default_version="2017-03-12",
        doc_url="https://cloud.tencent.com/document/product/213",
        icon_name="cloud",
        badge_color="blue",
        probe_action="DescribeZones",
    ),
)

SERVICE_DESCRIPTOR_MAP: dict[str, ServiceDescriptor] = {
    desc.id: desc for desc in SERVICE_DESCRIPTORS
}

_CATALOG_SERVICE_MAP: dict[str, str] = {
    desc.catalog_filename: desc.id
    for desc in SERVICE_DESCRIPTORS
    if desc.catalog_filename
}


def get_service_descriptor(service_id: str | None) -> ServiceDescriptor:
    """Return a registered descriptor or synthesize a uniform API 3.0 fallback descriptor."""
    normalized = (service_id or "").strip().lower() or "im"
    existing = SERVICE_DESCRIPTOR_MAP.get(normalized)
    if existing is not None:
        return existing
    upper = normalized.upper()
    return ServiceDescriptor(
        id=normalized,
        name=f"腾讯云 {upper}",
        short_name=upper,
        tag=upper,
        description=f"腾讯云 {upper} 标准 API 3.0 云产品接口",
        protocol="api3",
        default_version="",
        doc_url=f"https://cloud.tencent.com/document/product/{normalized}",
        icon_name="cloud",
        badge_color="blue",
    )


def service_id_for_catalog_filename(filename: str) -> str:
    """Resolve the canonical service ID from a *_full_catalog.json filename."""
    mapped = _CATALOG_SERVICE_MAP.get(filename)
    if mapped:
        return mapped
    return filename.removesuffix("_full_catalog.json")


def is_rest_protocol(service_id: str | None) -> bool:
    """Return True when the given service uses proprietary REST signing (IM v4)."""
    return get_service_descriptor(service_id).protocol == "rest"


def is_openapi_protocol(service_or_meta: Any) -> bool:
    """Return True when an API metadata object or registered service descriptor uses OpenAPI."""
    if service_or_meta is None:
        return False
    if not isinstance(service_or_meta, str):
        proto = str(getattr(service_or_meta, "protocol", "") or "").strip().lower()
        if proto:
            return proto == "openapi"
        service_id = getattr(service_or_meta, "service_type", None)
    else:
        service_id = service_or_meta
    normalized = str(service_id or "").strip().lower()
    if not normalized:
        return False
    if normalized in SERVICE_DESCRIPTOR_MAP:
        return SERVICE_DESCRIPTOR_MAP[normalized].protocol == "openapi"
    try:
        from core.openapi_store import OpenApiServiceStore

        return OpenApiServiceStore().get_service(normalized, include_catalog=False) is not None
    except Exception:
        return False


def default_version_for_service(service_id: str | None) -> str:
    """Return the default API version declared for a service."""
    return get_service_descriptor(service_id).default_version


def infer_default_service_from_config(cfg: dict[str, Any]) -> str:
    """Infer the default service to test from configured credentials in config."""
    for desc in SERVICE_DESCRIPTORS:
        if desc.credential_keys and all(bool(cfg.get(k)) for k in desc.credential_keys):
            if desc.protocol == "rest" or desc.probe_action:
                return desc.id
    return "im"


def infer_api3_service_from_target(
    target_name: str, explicit_service: str | None = None
) -> tuple[ServiceDescriptor, str] | None:
    """Resolve an unregistered target to an API 3.0 descriptor and clean action name."""
    svc = (explicit_service or "").strip().lower()
    if svc:
        desc = get_service_descriptor(svc)
        if desc.protocol == "api3":
            action = target_name.removeprefix(f"{svc}_")
            return desc, action
        return None

    for desc in SERVICE_DESCRIPTORS:
        if desc.protocol == "api3" and target_name.startswith(f"{desc.id}_"):
            return desc, target_name.removeprefix(f"{desc.id}_")

    if target_name and target_name[0].isupper():
        return get_service_descriptor("live"), target_name
    return None
