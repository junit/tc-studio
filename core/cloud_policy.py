"""Shared fail-closed cloud API resolution, access classification, and policy helpers.

Intentionally independent from ``smolagents``, ``AgentEngine``, and ``BotManager``
so both the decoupled MCP Server and built-in agent tools enforce the exact same
policy rules, lexical access levels, API resolution, and preview redaction.
"""

from __future__ import annotations

import fnmatch
import re
from dataclasses import dataclass
from typing import Any, Iterable, Literal, Sequence

from pydantic import BaseModel, ConfigDict, Field, field_validator

from core.agent.risk import _action_tokens, api_identities, is_high_risk_api

AccessLevel = Literal["read", "write", "high_risk"]
PolicyMode = Literal["readonly", "standard", "full"]

_READ_VERBS = frozenset(
    {"describe", "get", "query", "search", "check", "fetch", "pull", "list"}
)
_WRITE_VERBS = frozenset(
    {
        "create",
        "add",
        "modify",
        "update",
        "set",
        "send",
        "push",
        "import",
        "batch",
        "delete",
        "del",
        "destroy",
        "remove",
        "clear",
        "clean",
        "drop",
        "forbid",
        "ban",
        "unban",
        "kick",
        "recall",
        "withdraw",
        "close",
        "stop",
        "start",
        "restart",
        "resume",
        "cancel",
        "enable",
        "disable",
        "switch",
        "copy",
        "insert",
        "release",
        "bind",
        "unbind",
        "pin",
        "unpin",
        "mark",
        "change",
        "authenticate",
        "generate",
        "translate",
        "speech",
        "top",
        "multiaccount",
        "setnospeaking",
        "allow",
    }
)
_UNSAFE_TARGET_CHARS = ("%", "?", "#", "@", "\\", " ", "\t", "\r", "\n")
_USERSIG_MASK_RE = re.compile(r"([?&]usersig=)([^&\"'\s\\]+)")
_SIGNATURE_MASK_RE = re.compile(r"(Signature=)([^\"',\s]+)")
_CREDENTIAL_MASK_RE = re.compile(r"(Credential=)([^/\s,\"']+)")
_QUERY_SECRET_MASK_RE = re.compile(
    r"([?&](?:api_key|apikey|token|access_token|secret)=)([^&\"'\s\\]+)",
    re.IGNORECASE,
)
_HEADER_SECRET_LINE_RE = re.compile(
    r'(-H\s*["\']?(?:Authorization|X-API-Key|X-Api-Key|Api-Key)\s*:\s*)([^"\']*)(["\']?)',
    re.IGNORECASE,
)


def _clean_str_list(value: Any, *, lowercase: bool = False) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        items: Iterable[str] = value.split(",")
    elif isinstance(value, (list, tuple, set)):
        items = (str(item) for item in value)
    else:
        raise ValueError("必须提供字符串列表或逗号分隔字符串")
    result: list[str] = []
    seen: set[str] = set()
    for raw in items:
        item = raw.strip()
        if not item:
            continue
        norm = item.lower() if lowercase else item
        key = norm.lower()
        if key in seen:
            continue
        seen.add(key)
        result.append(norm)
    return result


def resolve_cloud_api(target_name: str, service: str | None = None) -> Any | None:
    """Resolve an API from the catalog, including ``service/Action`` qualified forms."""
    clean = str(target_name or "").strip()
    if not clean or ".." in clean or any(ch in clean for ch in _UNSAFE_TARGET_CHARS):
        return None

    from core.registry import registry

    registry.discover()
    svc_hint = str(service or "").strip().lower()

    if svc_hint:
        scoped = registry.get_api(f"{svc_hint}_{clean}")
        if scoped is not None:
            return scoped

    direct = registry.get_api(clean)
    if direct is not None:
        if not svc_hint or str(getattr(direct, "service_type", "") or "").lower() == svc_hint:
            return direct

    if "/" in clean:
        prefix, rest = clean.split("/", 1)
        prefix_lower = prefix.strip().lower()
        rest_clean = rest.strip()
        if prefix_lower and rest_clean:
            registered_services = {
                str(item.get("id", "")).strip().lower()
                for item in registry.list_services()
                if item.get("id")
            }
            if prefix_lower in registered_services:
                prefixed = registry.get_api(f"{prefix_lower}_{rest_clean}")
                if prefixed is not None:
                    return prefixed
                candidate = registry.get_api(rest_clean)
                if (
                    candidate is not None
                    and str(getattr(candidate, "service_type", "") or "").lower() == prefix_lower
                ):
                    return candidate

    return direct


def classify_api_access(target_name: str, api_meta: Any | None = None) -> AccessLevel:
    """Classify a cloud API into read, write, or high_risk using lexical tokens."""
    declared = (
        str(getattr(api_meta, "access_level", "") or "").strip().lower()
        if api_meta is not None
        else ""
    )
    if declared == "high_risk":
        return "high_risk"

    if is_high_risk_api(target_name, api_meta):
        return "high_risk"

    if api_meta is not None:
        if declared in {"read", "write"}:
            return declared  # type: ignore[return-value]
        if getattr(api_meta, "is_read_only", None) is True:
            return "read"

    # Fail closed for unregistered or unresolvable endpoints.
    if api_meta is None:
        return "high_risk"

    toks = _action_tokens(target_name, api_meta)
    if not toks:
        return "write"
    if toks[0] in _READ_VERBS or toks[0].startswith("get"):
        return "read"
    if not any(tok in _WRITE_VERBS for tok in toks) and any(
        tok in _READ_VERBS or tok.startswith("get") for tok in toks
    ):
        return "read"
    return "write"


class CloudAccessPolicy(BaseModel):
    """Shared fail-closed cloud API policy enforceable by both MCP and Agent tools."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    mode: PolicyMode = "readonly"
    allowed_services: list[str] = Field(default_factory=list, max_length=64)
    allow_apis: list[str] = Field(default_factory=list, max_length=512)
    deny_apis: list[str] = Field(default_factory=list, max_length=512)
    dry_run_only: bool = False
    require_high_risk_confirmation: bool = True

    @field_validator("allowed_services", mode="before")
    @classmethod
    def _clean_services(cls, value: Any) -> list[str]:
        return _clean_str_list(value, lowercase=True)

    @field_validator("allow_apis", "deny_apis", mode="before")
    @classmethod
    def _clean_patterns(cls, value: Any) -> list[str]:
        return _clean_str_list(value, lowercase=False)


@dataclass(frozen=True)
class PolicyDecision:
    allowed: bool
    access_level: AccessLevel
    reason: str
    matched_rule: str
    requires_confirmation: bool = False


def candidate_api_identities(target_name: str, api_meta: Any | None = None) -> list[str]:
    values = list(api_identities(target_name, api_meta))
    if api_meta is not None:
        service_type = str(getattr(api_meta, "service_type", "") or "").strip().lower()
        command = str(getattr(api_meta, "command", "") or "").strip().lower()
        action = str(getattr(api_meta, "action", "") or "").strip().lower()
        if service_type and command:
            values.append(f"{service_type}/{command}")
        if service_type and action and action != command:
            values.append(f"{service_type}/{action}")
    return list(dict.fromkeys(v.strip().lower() for v in values if v and v.strip()))


def _matches_any_pattern(patterns: Sequence[str], identities: Sequence[str]) -> str | None:
    for pattern in patterns:
        pat_lower = pattern.strip().lower()
        if not pat_lower:
            continue
        for ident in identities:
            if fnmatch.fnmatchcase(ident, pat_lower):
                return pattern
    return None


def _resolve_service_type(
    target_name: str, api_meta: Any | None, explicit_service: str | None
) -> str:
    if api_meta is not None:
        st = str(getattr(api_meta, "service_type", "") or "").strip().lower()
        if st:
            return st
    if explicit_service:
        return str(explicit_service).strip().lower()
    raw = (target_name or "").strip().lower()
    if "/" in raw:
        prefix = raw.split("/", 1)[0]
        if prefix.isalpha() and len(prefix) <= 12:
            return prefix
    if raw.startswith("live_") or (target_name and target_name[:1].isupper()):
        return "live"
    return "im"


def evaluate_api_access(
    policy: CloudAccessPolicy,
    target_name: str,
    api_meta: Any | None = None,
    *,
    service: str | None = None,
    confirm_high_risk: bool = False,
    dry_run: bool = False,
) -> PolicyDecision:
    """Evaluate fail-closed access policy for an API call."""
    access_level = classify_api_access(target_name, api_meta)

    if not policy.enabled:
        return PolicyDecision(
            allowed=False,
            access_level=access_level,
            reason="MCP 云调用网关已停用，请在配置中开启 enabled=true。",
            matched_rule="disabled",
        )

    identities = candidate_api_identities(target_name, api_meta)
    deny_match = _matches_any_pattern(policy.deny_apis, identities)
    if deny_match is not None:
        return PolicyDecision(
            allowed=False,
            access_level=access_level,
            reason=f"接口匹配黑名单规则 `{deny_match}`，已拒绝调用。",
            matched_rule=f"deny:{deny_match}",
        )

    service_type = _resolve_service_type(target_name, api_meta, service)
    if policy.allowed_services and service_type not in policy.allowed_services:
        return PolicyDecision(
            allowed=False,
            access_level=access_level,
            reason=f"云服务 `{service_type}` 不在允许服务列表 ({', '.join(policy.allowed_services)}) 内。",
            matched_rule=f"service:{service_type}",
        )

    allow_match = None
    if policy.allow_apis:
        allow_match = _matches_any_pattern(policy.allow_apis, identities)
        if allow_match is None:
            return PolicyDecision(
                allowed=False,
                access_level=access_level,
                reason="接口不在 allow_apis 白名单中，已按 fail-closed 策略拒绝。",
                matched_rule="not_in_allowlist",
            )

    if api_meta is None:
        return PolicyDecision(
            allowed=False,
            access_level=access_level,
            reason="禁止调用未在官方目录注册的未知接口（Fail-Closed）。",
            matched_rule="unregistered",
        )

    if policy.mode == "readonly" and access_level != "read":
        return PolicyDecision(
            allowed=False,
            access_level=access_level,
            reason=f"当前策略为只读模式 (readonly)，禁止执行 `{access_level}` 级别写/高危接口。",
            matched_rule="mode:readonly",
        )

    if policy.mode == "standard" and access_level == "high_risk":
        return PolicyDecision(
            allowed=False,
            access_level=access_level,
            reason="当前策略为标准写模式 (standard)，禁止执行高危破坏性接口；如需放行请切换为 full 模式。",
            matched_rule="mode:standard",
        )

    if (
        access_level == "high_risk"
        and policy.require_high_risk_confirmation
        and not confirm_high_risk
        and not dry_run
    ):
        return PolicyDecision(
            allowed=False,
            access_level=access_level,
            reason=(
                f"接口 `{target_name}` 属于高危破坏性操作。"
                "请先用预览 / dry_run=true 核对影响范围，"
                "确认后传入 confirm_high_risk=true 再次调用。"
            ),
            matched_rule="high_risk_confirmation",
            requires_confirmation=True,
        )

    rule = f"allow:{allow_match}" if allow_match else f"mode:{policy.mode}"
    return PolicyDecision(
        allowed=True,
        access_level=access_level,
        reason="允许调用",
        matched_rule=rule,
    )


def redact_cloud_preview(preview: dict[str, Any]) -> dict[str, Any]:
    """Strip live signatures, credentials, API keys, and UserSig tokens from preview payloads."""
    sanitized = dict(preview)
    for key in ("preview_url", "curl_command"):
        val = sanitized.get(key)
        if isinstance(val, str):
            val = _USERSIG_MASK_RE.sub(r"\1<redacted>", val)
            val = _QUERY_SECRET_MASK_RE.sub(r"\1<redacted>", val)
            val = _SIGNATURE_MASK_RE.sub(r"\1<redacted>", val)
            val = _CREDENTIAL_MASK_RE.sub(r"\1<redacted>", val)
            val = _HEADER_SECRET_LINE_RE.sub(r"\1<redacted>\3", val)
            sanitized[key] = val
    headers = sanitized.get("headers")
    if isinstance(headers, dict):
        clean_headers = dict(headers)
        for h_name in list(clean_headers):
            lower = str(h_name).lower()
            if lower in {"authorization", "x-api-key", "api-key"} or any(
                suffix in lower for suffix in ("token", "secret", "key", "auth")
            ):
                if lower == "authorization" and isinstance(clean_headers[h_name], str):
                    auth = _SIGNATURE_MASK_RE.sub(r"\1<redacted>", clean_headers[h_name])
                    auth = _CREDENTIAL_MASK_RE.sub(r"\1<redacted>", auth)
                    if auth == clean_headers[h_name]:
                        auth = "<redacted>"
                    clean_headers[h_name] = auth
                else:
                    clean_headers[h_name] = "<redacted>"
        sanitized["headers"] = clean_headers
    return sanitized


def query_cloud_common_specs(
    service: str = "live",
    section: str = "summary",
    query: str = "",
    limit: int = 30,
) -> dict[str, Any]:
    """Query synced service common specs (invocation, structs, errors, mappings)."""
    from core.common_specs_syncer import common_specs_manager

    svc = (service or "live").strip().lower()
    specs = common_specs_manager.get_specs(svc, allow_sync=False) or {}
    sec = (section or "summary").strip().lower()
    q = (query or "").strip().lower()
    clamped_limit = max(1, min(int(limit or 30), 100))

    if sec == "summary":
        return {
            "ok": True,
            "service": svc,
            "service_name": specs.get("service_name"),
            "updated_at": specs.get("updated_at"),
            "invocation_keys": list((specs.get("invocation") or {}).keys()),
            "structs_count": len((specs.get("structs") or {}).get("structs") or {}),
            "errors_count": len((specs.get("errors") or {}).get("error_map") or {}),
            "mapping_keys": list((specs.get("mappings") or {}).keys()),
        }

    if sec == "invocation":
        return {"ok": True, "service": svc, "invocation": specs.get("invocation") or {}}

    if sec == "structs":
        structs_map = (specs.get("structs") or {}).get("structs") or {}
        matched = {
            name: fields
            for name, fields in structs_map.items()
            if not q or q in name.lower()
        }
        keys = list(matched.keys())[:clamped_limit]
        return {
            "ok": True,
            "service": svc,
            "total": len(matched),
            "structs": {k: matched[k] for k in keys},
        }

    if sec == "errors":
        err_map = (specs.get("errors") or {}).get("error_map") or {}
        values = list(err_map.values())
        if q:
            values = [
                item
                for item in values
                if q in str(item.get("code", "")).lower()
                or q in str(item.get("desc", "")).lower()
                or q in str(item.get("solution", "")).lower()
            ]
        return {
            "ok": True,
            "service": svc,
            "total": len(values),
            "errors": values[:clamped_limit],
        }

    if sec == "mappings":
        return {"ok": True, "service": svc, "mappings": specs.get("mappings") or {}}

    return {
        "ok": False,
        "error": f"未知 section `{section}`，可选：summary, invocation, structs, errors, mappings",
    }
