"""MCP-specific policy extensions, store persistence, CLI/env loader, and coverage."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

from pydantic import Field, field_validator

from core.cloud_policy import (
    AccessLevel,
    CloudAccessPolicy,
    PolicyDecision,
    PolicyMode,
    _clean_str_list,
    classify_api_access,
    evaluate_api_access,
    resolve_cloud_api,
)

MAX_DIRECT_TOOLS = 20
MCP_POLICY_SETTINGS_KEY = "mcp_server.policy.v1"

_SAFE_IDENT_RE = re.compile(r"[^a-zA-Z0-9_]+")


class CloudMcpPolicy(CloudAccessPolicy):
    """Fail-closed exposure policy for the standalone/mounted TC Cloud MCP Server."""

    expose_direct_tools: bool = False
    env_id: str | None = Field(default=None, max_length=128)
    allowed_env_ids: list[str] = Field(default_factory=list, max_length=64)

    @field_validator("env_id", mode="before")
    @classmethod
    def _clean_env_id(cls, value: Any) -> str | None:
        if value is None:
            return None
        cleaned = str(value).strip()
        return cleaned or None

    @field_validator("allowed_env_ids", mode="before")
    @classmethod
    def _clean_allowed_envs(cls, value: Any) -> list[str]:
        return _clean_str_list(value, lowercase=False)


def direct_tool_name_for_api(api_meta: Any) -> str:
    raw = str(getattr(api_meta, "api_id", "") or getattr(api_meta, "command", "") or "api")
    safe = _SAFE_IDENT_RE.sub("_", raw).strip("_")
    return f"tc_{safe}"


def resolve_direct_tool_apis(policy: CloudMcpPolicy) -> list[Any]:
    """Return APIs eligible to be exposed as individual MCP tools when allowlist is small."""
    if not policy.enabled or not policy.expose_direct_tools or not policy.allow_apis:
        return []
    from core.registry import registry

    registry.discover()
    with registry._lock:
        ordered = list(registry._ordered_apis)
    matched: list[Any] = []
    seen_ids: set[str] = set()
    for api in ordered:
        aid = str(getattr(api, "api_id", "") or "")
        if not aid or aid in seen_ids:
            continue
        decision = evaluate_api_access(policy, aid, api, confirm_high_risk=True)
        if decision.allowed:
            seen_ids.add(aid)
            matched.append(api)
        if len(matched) > MAX_DIRECT_TOOLS:
            return []
    return matched


def summarize_policy_coverage(policy: CloudMcpPolicy) -> dict[str, Any]:
    """Summarize how many catalog APIs and access tiers a policy unlocks."""
    from core.registry import registry

    registry.discover()
    with registry._lock:
        ordered = list(registry._ordered_apis)
    total = 0
    allowed_count = 0
    by_level: dict[str, dict[str, int]] = {
        "read": {"total": 0, "allowed": 0},
        "write": {"total": 0, "allowed": 0},
        "high_risk": {"total": 0, "allowed": 0},
    }
    by_service: dict[str, dict[str, int]] = {}

    for api in ordered:
        total += 1
        st = str(getattr(api, "service_type", "im") or "im").lower()
        svc_bucket = by_service.setdefault(st, {"total": 0, "allowed": 0})
        svc_bucket["total"] += 1

        decision = evaluate_api_access(
            policy,
            str(getattr(api, "api_id", "") or ""),
            api,
            confirm_high_risk=True,
        )
        level_bucket = by_level[decision.access_level]
        level_bucket["total"] += 1
        if decision.allowed:
            allowed_count += 1
            svc_bucket["allowed"] += 1
            level_bucket["allowed"] += 1

    direct_apis = resolve_direct_tool_apis(policy)
    direct_names = [direct_tool_name_for_api(api) for api in direct_apis]
    return {
        "total_apis": total,
        "allowed_apis": allowed_count,
        "blocked_apis": total - allowed_count,
        "by_access_level": by_level,
        "by_service": by_service,
        "direct_tools_eligible": bool(direct_apis),
        "direct_tools_count": len(direct_apis),
        "direct_tool_names": direct_names,
        "max_direct_tools": MAX_DIRECT_TOOLS,
    }


def _parse_bool(raw: str | None) -> bool | None:
    if raw is None or not raw.strip():
        return None
    val = raw.strip().lower()
    if val in {"1", "true", "yes", "on"}:
        return True
    if val in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"无效的布尔值配置: {raw!r}")


def load_policy_from_store(
    db_path: str | None = None,
    *,
    issuer: str = "",
    tenant_id: str = "",
) -> CloudMcpPolicy:
    """Read persisted MCP policy from SqliteAppSettingsStore with safe default fallback."""
    try:
        from core.persistence import SqliteAppSettingsStore

        store = SqliteAppSettingsStore(db_path) if db_path else SqliteAppSettingsStore()
        row = store.get(MCP_POLICY_SETTINGS_KEY, issuer=issuer, tenant_id=tenant_id)
        if row and isinstance(row.get("value"), dict):
            return CloudMcpPolicy.model_validate(row["value"])
    except Exception:
        pass
    return CloudMcpPolicy()


def save_policy_to_store(
    policy: CloudMcpPolicy,
    *,
    actor_subject: str,
    issuer: str = "",
    tenant_id: str = "",
    db_path: str | None = None,
) -> dict[str, Any]:
    """Persist validated MCP policy into SqliteAppSettingsStore."""
    from core.persistence import SqliteAppSettingsStore

    store = SqliteAppSettingsStore(db_path) if db_path else SqliteAppSettingsStore()
    return store.set(
        MCP_POLICY_SETTINGS_KEY,
        policy.model_dump(mode="json"),
        issuer=issuer,
        tenant_id=tenant_id,
        updated_by=actor_subject,
    )


def load_policy(
    *,
    config_path: str | None = None,
    cli_overrides: dict[str, Any] | None = None,
    use_store: bool = True,
    db_path: str | None = None,
    issuer: str = "",
    tenant_id: str = "",
) -> CloudMcpPolicy:
    """Resolve effective CloudMcpPolicy from store -> JSON file -> env vars -> CLI."""
    merged: dict[str, Any] = CloudMcpPolicy().model_dump()
    if use_store:
        merged.update(
            load_policy_from_store(db_path, issuer=issuer, tenant_id=tenant_id).model_dump()
        )

    cfg_file = config_path or os.getenv("TC_STUDIO_MCP_CONFIG", "").strip()
    if cfg_file:
        path = Path(cfg_file)
        if not path.is_file():
            raise FileNotFoundError(f"MCP 策略配置文件不存在: {cfg_file}")
        raw_cfg = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw_cfg, dict):
            raise ValueError("MCP 策略配置文件根节点必须是 JSON 对象")
        merged.update(raw_cfg)

    env_bool_map = {
        "TC_STUDIO_MCP_ENABLED": "enabled",
        "TC_STUDIO_MCP_DRY_RUN": "dry_run_only",
        "TC_STUDIO_MCP_REQUIRE_HIGH_RISK_CONFIRMATION": "require_high_risk_confirmation",
        "TC_STUDIO_MCP_EXPOSE_DIRECT_TOOLS": "expose_direct_tools",
    }
    for env_key, field_name in env_bool_map.items():
        parsed = _parse_bool(os.getenv(env_key))
        if parsed is not None:
            merged[field_name] = parsed

    if (mode_env := os.getenv("TC_STUDIO_MCP_MODE", "").strip().lower()):
        merged["mode"] = mode_env
    if (services_env := os.getenv("TC_STUDIO_MCP_SERVICES")) is not None and services_env.strip():
        merged["allowed_services"] = _clean_str_list(services_env, lowercase=True)
    if (allow_env := os.getenv("TC_STUDIO_MCP_ALLOW_APIS")) is not None and allow_env.strip():
        merged["allow_apis"] = _clean_str_list(allow_env, lowercase=False)
    if (deny_env := os.getenv("TC_STUDIO_MCP_DENY_APIS")) is not None and deny_env.strip():
        merged["deny_apis"] = _clean_str_list(deny_env, lowercase=False)
    if (env_id_env := os.getenv("TC_STUDIO_MCP_ENV_ID", "").strip()):
        merged["env_id"] = env_id_env
    if (allowed_envs_env := os.getenv("TC_STUDIO_MCP_ALLOWED_ENV_IDS")) is not None and allowed_envs_env.strip():
        merged["allowed_env_ids"] = _clean_str_list(allowed_envs_env, lowercase=False)

    if cli_overrides:
        for key, value in cli_overrides.items():
            if value is not None:
                merged[key] = value

    return CloudMcpPolicy.model_validate(merged)


__all__ = [
    "AccessLevel",
    "CloudAccessPolicy",
    "CloudMcpPolicy",
    "MAX_DIRECT_TOOLS",
    "MCP_POLICY_SETTINGS_KEY",
    "PolicyDecision",
    "PolicyMode",
    "classify_api_access",
    "direct_tool_name_for_api",
    "evaluate_api_access",
    "load_policy",
    "load_policy_from_store",
    "resolve_cloud_api",
    "resolve_direct_tool_apis",
    "save_policy_to_store",
    "summarize_policy_coverage",
]
