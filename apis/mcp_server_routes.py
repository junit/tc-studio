"""REST routes for configuring the mounted & standalone TC Cloud MCP Server."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Callable

from fastapi import APIRouter, Depends, Request

from core.auth import CurrentUser, current_user, require_admin
from core.persistence import SqliteAuditStore
from core.mcp_server.policy import (
    CloudMcpPolicy,
    evaluate_api_access,
    load_policy_from_store,
    save_policy_to_store,
    summarize_policy_coverage,
)
from core.registry import registry

router = APIRouter(prefix="/api/mcp-server", tags=["mcp-server"])

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
_audit_store = SqliteAuditStore()
_policy_refresh_hook: Callable[..., Any] | None = None


def set_mcp_policy_refresh_hook(hook: Callable[..., Any] | None) -> None:
    """Register callback invoked when persisted MCP policy changes."""
    global _policy_refresh_hook
    _policy_refresh_hook = hook


def build_client_configs(
    policy: CloudMcpPolicy,
    *,
    base_url: str = "http://127.0.0.1:8000",
) -> dict[str, Any]:
    """Generate ready-to-paste client snippets for local agents."""
    args: list[str] = [str(_PROJECT_ROOT / "tc_mcp_server.py"), "--mode", policy.mode]
    if policy.allowed_services:
        args.extend(["--services", ",".join(policy.allowed_services)])
    for pat in policy.allow_apis:
        args.extend(["--allow-api", pat])
    for pat in policy.deny_apis:
        args.extend(["--deny-api", pat])
    if policy.dry_run_only:
        args.append("--dry-run")
    if policy.expose_direct_tools:
        args.append("--expose-direct-tools")
    if not policy.require_high_risk_confirmation:
        args.append("--no-high-risk-confirm")
    if policy.env_id:
        args.extend(["--env-id", policy.env_id])
    if policy.allowed_env_ids:
        args.extend(["--allowed-envs", ",".join(policy.allowed_env_ids)])

    clean_base = base_url.rstrip("/")
    return {
        "stdio": {
            "mcpServers": {
                "tc-cloud": {
                    "command": sys.executable,
                    "args": args,
                    "cwd": str(_PROJECT_ROOT),
                }
            }
        },
        "streamable_http": {
            "mcpServers": {
                "tc-cloud-http": {
                    "type": "streamable-http",
                    "url": f"{clean_base}/mcp",
                }
            }
        },
    }


def _request_base_url(request: Request) -> str:
    return str(request.base_url).rstrip("/")


@router.get("/policy")
def get_mcp_server_policy(
    request: Request,
    user: CurrentUser = Depends(current_user),
):
    """Get effective MCP server policy, coverage stats, and client snippets."""
    policy = load_policy_from_store(issuer=user.issuer, tenant_id=user.tenant_id)
    coverage = summarize_policy_coverage(policy)
    return {
        "status": "success",
        "policy": policy.model_dump(mode="json"),
        "coverage": coverage,
        "client_configs": (
            build_client_configs(policy, base_url=_request_base_url(request))
            if user.is_admin
            else {}
        ),
    }


@router.put("/policy")
def update_mcp_server_policy(
    payload: CloudMcpPolicy,
    request: Request,
    user: CurrentUser = Depends(require_admin),
):
    """Persist updated MCP server policy and sync mounted MCP direct tools."""
    save_policy_to_store(
        payload,
        actor_subject=user.subject,
        issuer=user.issuer,
        tenant_id=user.tenant_id,
    )
    if _policy_refresh_hook is not None:
        try:
            _policy_refresh_hook(user.issuer, user.tenant_id)
        except TypeError:
            _policy_refresh_hook()

    coverage = summarize_policy_coverage(payload)
    try:
        _audit_store.append(
            actor_subject=user.subject,
            issuer=user.issuer,
            tenant_id=user.tenant_id,
            action="mcp_server.policy.update",
            resource_type="mcp_server_policy",
            resource_id="default",
            outcome="SUCCESS",
            metadata={
                "enabled": payload.enabled,
                "mode": payload.mode,
                "allowed_services": payload.allowed_services,
                "allow_count": len(payload.allow_apis),
                "deny_count": len(payload.deny_apis),
                "dry_run_only": payload.dry_run_only,
                "expose_direct_tools": payload.expose_direct_tools,
            },
        )
    except Exception:
        pass

    return {
        "status": "success",
        "policy": payload.model_dump(mode="json"),
        "coverage": coverage,
        "client_configs": build_client_configs(
            payload, base_url=_request_base_url(request)
        ),
    }


@router.post("/policy/preview")
def preview_mcp_server_policy(
    payload: CloudMcpPolicy,
    request: Request,
    user: CurrentUser = Depends(current_user),
):
    """Simulate draft MCP policy coverage and return sample allowed/blocked APIs."""
    registry.discover()
    coverage = summarize_policy_coverage(payload)
    allowed_sample: list[dict[str, str]] = []
    blocked_sample: list[dict[str, str]] = []

    with registry._lock:
        ordered = list(registry._ordered_apis)

    for api in ordered:
        aid = str(getattr(api, "api_id", "") or "")
        decision = evaluate_api_access(payload, aid, api, confirm_high_risk=True)
        entry = {
            "api_id": aid,
            "name": str(getattr(api, "name", "") or aid),
            "service": str(getattr(api, "service_type", "im") or "im"),
            "command": str(getattr(api, "command", "") or aid),
            "access_level": decision.access_level,
            "matched_rule": decision.matched_rule,
        }
        if decision.allowed:
            if len(allowed_sample) < 80:
                allowed_sample.append(entry)
        elif len(blocked_sample) < 80:
            blocked_sample.append(entry)

    return {
        "status": "success",
        "coverage": coverage,
        "allowed_sample": allowed_sample,
        "blocked_sample": blocked_sample,
        "client_configs": (
            build_client_configs(payload, base_url=_request_base_url(request))
            if user.is_admin
            else {}
        ),
    }
