"""REST routes for OpenAPI 3.0 dynamic service import, sync, risk control, and probing."""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Body, Depends, HTTPException
from pydantic import BaseModel, Field

from core.auth import CurrentUser, require_admin, require_operator
from core.openapi_client import OpenApiClient
from core.openapi_importer import (
    build_openapi_catalog,
    fetch_openapi_spec,
    parse_spec_text,
    slugify_service_id,
    validate_base_url,
)
from core.openapi_store import OpenApiServiceStore
from core.persistence import SqliteAuditStore

router = APIRouter(prefix="/api/openapi", tags=["openapi"])
_audit_store = SqliteAuditStore()


class OpenApiPreviewRequest(BaseModel):
    spec_url: str = ""
    spec_content: str = ""
    service_id: str = ""
    service_name: str = ""
    base_url: str = ""


class OpenApiImportRequest(BaseModel):
    service_id: str = Field(..., min_length=2, max_length=32)
    name: str = ""
    base_url: str = ""
    spec_url: str = ""
    spec_content: str = ""
    auth_type: Literal["none", "bearer", "api_key", "basic", "headers"] = "none"
    auth_config: dict[str, Any] = Field(default_factory=dict)
    auth_secrets: dict[str, Any] = Field(default_factory=dict)
    business_group: str = Field(default="", max_length=32)
    tags: list[str] = Field(default_factory=list)
    env_name: str = Field(default="", max_length=32)
    env_tag: str = Field(default="PROD", max_length=12)


class OpenApiSyncRequest(BaseModel):
    spec_url: str = ""
    spec_content: str = ""
    base_url: str = ""
    name: str = ""


class OpenApiRiskUpdateRequest(BaseModel):
    api_id: str = Field(..., min_length=1)
    access_level: Literal["read", "write", "high_risk"]


class OpenApiMetadataPatchRequest(BaseModel):
    name: str | None = None
    description: str | None = None
    business_group: str | None = Field(default=None, max_length=32)
    tags: list[str] | None = None


class OpenApiEnvironmentUpsertRequest(BaseModel):
    env_id: str = Field(default="", max_length=32)
    name: str = Field(..., min_length=1, max_length=32)
    tag: str = Field(default="PROD", max_length=12)
    base_url: str = Field(..., min_length=1)
    auth_type: Literal["none", "bearer", "api_key", "basic", "headers"] = "none"
    auth_config: dict[str, Any] = Field(default_factory=dict)
    auth_secrets: dict[str, Any] | None = None
    activate: bool = False


class OpenApiTestRequest(BaseModel):
    env_id: str | None = None


def _resolve_doc_and_candidate_id(
    *,
    spec_url: str,
    spec_content: str,
    service_id: str,
    service_name: str,
    user: CurrentUser,
) -> tuple[dict[str, Any], str]:
    raw_text = str(spec_content or "").strip()
    if not raw_text:
        clean_url = str(spec_url or "").strip()
        if not clean_url:
            raise HTTPException(status_code=422, detail="请提供 OpenAPI URL 或上传 JSON/YAML 文档内容")
        raw_text = fetch_openapi_spec(clean_url, scope=user.auth_scope)

    doc = parse_spec_text(raw_text)
    info = doc.get("info") if isinstance(doc.get("info"), dict) else {}
    raw_id = service_id or service_name or str(info.get("title") or "")
    try:
        resolved_id = slugify_service_id(raw_id)
    except ValueError:
        resolved_id = slugify_service_id(f"oa_{raw_id or 'service'}")
    return doc, resolved_id


@router.post("/preview")
def preview_openapi_spec(
    req: OpenApiPreviewRequest,
    user: CurrentUser = Depends(require_admin),
):
    """Parse an OpenAPI 3.0 spec from URL or text and preview endpoints & risk counts."""
    try:
        doc, candidate_id = _resolve_doc_and_candidate_id(
            spec_url=req.spec_url,
            spec_content=req.spec_content,
            service_id=req.service_id,
            service_name=req.service_name,
            user=user,
        )
        built = build_openapi_catalog(
            doc,
            service_id=candidate_id,
            service_name=req.service_name,
            base_url=req.base_url,
        )
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    endpoints = built["endpoints"]
    preview_items = [
        {
            "api_id": ep["api_id"],
            "name": ep["name"],
            "command": ep["command"],
            "http_method": ep["http_method"],
            "path_template": ep["path_template"],
            "category": ep["category"],
            "access_level": ep["access_level"],
            "is_destructive": ep["is_destructive"],
            "field_count": len(ep.get("fields") or []),
        }
        for ep in endpoints[:100]
    ]
    return {
        "status": "success",
        "data": {
            "service_id": built["service_id"],
            "name": built["name"],
            "short_name": built["short_name"],
            "description": built["description"],
            "base_url": built["base_url"],
            "spec_hash": built["spec_hash"],
            "stats": built["stats"],
            "endpoints": preview_items,
            "truncated": len(endpoints) > 100,
        },
    }


@router.get("/services")
def list_openapi_services(
    include_catalog: bool = False,
    user: CurrentUser = Depends(require_operator),
):
    """List OpenAPI services scoped to the current tenant (secrets never returned)."""
    store = OpenApiServiceStore()
    services = store.list_services(user.auth_scope, include_catalog=include_catalog)
    return {"status": "success", "data": services}


@router.get("/services/{service_id}")
def get_openapi_service(
    service_id: str,
    user: CurrentUser = Depends(require_operator),
):
    """Fetch one OpenAPI service including endpoint risk metadata (no secrets)."""
    store = OpenApiServiceStore()
    svc = store.get_service(
        service_id,
        scope=user.auth_scope,
        include_secrets=False,
        include_catalog=True,
    )
    if svc is None:
        raise HTTPException(status_code=404, detail=f"OpenAPI 服务 '{service_id}' 不存在")
    return {"status": "success", "data": svc}


@router.post("/services")
def import_openapi_service(
    req: OpenApiImportRequest,
    user: CurrentUser = Depends(require_admin),
):
    """Import or update an OpenAPI 3.0 service with encrypted auth credentials."""
    store = OpenApiServiceStore()
    try:
        clean_id = slugify_service_id(req.service_id)
        existing = store.get_service(
            clean_id,
            scope=user.auth_scope,
            include_secrets=False,
            include_catalog=True,
        )
        doc, _ = _resolve_doc_and_candidate_id(
            spec_url=req.spec_url or (existing or {}).get("spec_url", ""),
            spec_content=req.spec_content,
            service_id=clean_id,
            service_name=req.name or (existing or {}).get("name", ""),
            user=user,
        )
        built = build_openapi_catalog(
            doc,
            service_id=clean_id,
            service_name=req.name or (existing or {}).get("name", ""),
            base_url=req.base_url or (existing or {}).get("base_url", ""),
            existing_catalog=(existing or {}).get("catalog"),
            risk_overrides=(existing or {}).get("risk_overrides"),
        )
        saved = store.upsert_service(
            scope=user.auth_scope,
            service_id=built["service_id"],
            name=built["name"],
            short_name=built["short_name"],
            description=built["description"],
            base_url=built["base_url"],
            spec_url=req.spec_url.strip() or (existing or {}).get("spec_url", ""),
            auth_type=req.auth_type,
            auth_config=req.auth_config,
            auth_secrets=req.auth_secrets,
            spec_hash=built["spec_hash"],
            catalog=built["endpoints"],
            risk_overrides=(existing or {}).get("risk_overrides"),
            # 重新导入已有服务时，未显式填写的分组/标签/环境标识不得覆盖已有配置
            # （清空分组/标签请使用 PATCH，环境改名/改标识请使用 environments 接口）
            business_group=req.business_group or None,
            tags=req.tags or None,
            env_name=(req.env_name or None) if existing is None else None,
            env_tag=(req.env_tag or None) if existing is None else None,
        )
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    _audit_store.append(
        action="openapi.service_import",
        resource_type="openapi_service",
        resource_id=saved["service_id"],
        actor_subject=user.subject,
        issuer=user.issuer,
        tenant_id=user.tenant_id,
        metadata={
            "base_url": saved["base_url"],
            "api_count": saved["api_count"],
            "high_risk_count": saved["high_risk_count"],
        },
    )
    return {"status": "success", "data": saved, "stats": built["stats"], "diff": built["diff"]}


@router.post("/services/{service_id}/sync")
def sync_openapi_service(
    service_id: str,
    req: OpenApiSyncRequest | None = None,
    user: CurrentUser = Depends(require_admin),
):
    """Re-sync an imported OpenAPI service while preserving high-risk policies."""
    store = OpenApiServiceStore()
    existing = store.get_service(
        service_id,
        scope=user.auth_scope,
        include_secrets=False,
        include_catalog=True,
    )
    if existing is None:
        raise HTTPException(status_code=404, detail=f"OpenAPI 服务 '{service_id}' 不存在")

    body = req or OpenApiSyncRequest()
    spec_url = body.spec_url.strip() or existing.get("spec_url", "")
    try:
        doc, _ = _resolve_doc_and_candidate_id(
            spec_url=spec_url,
            spec_content=body.spec_content,
            service_id=existing["service_id"],
            service_name=body.name or existing["name"],
            user=user,
        )
        built = build_openapi_catalog(
            doc,
            service_id=existing["service_id"],
            service_name=body.name or existing["name"],
            base_url=body.base_url or existing["base_url"],
            existing_catalog=existing.get("catalog") or [],
            risk_overrides=existing.get("risk_overrides") or {},
        )
        saved = store.upsert_service(
            scope=user.auth_scope,
            service_id=built["service_id"],
            name=built["name"],
            short_name=built["short_name"],
            description=built["description"],
            base_url=built["base_url"],
            spec_url=spec_url,
            auth_type=existing.get("auth_type", "none"),
            auth_config=existing.get("auth_config") or {},
            auth_secrets=None,
            spec_hash=built["spec_hash"],
            catalog=built["endpoints"],
            risk_overrides=existing.get("risk_overrides") or {},
        )
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    _audit_store.append(
        action="openapi.service_sync",
        resource_type="openapi_service",
        resource_id=saved["service_id"],
        actor_subject=user.subject,
        issuer=user.issuer,
        tenant_id=user.tenant_id,
        metadata=built["diff"],
    )
    return {"status": "success", "data": saved, "stats": built["stats"], "diff": built["diff"]}


@router.patch("/services/{service_id}/risk")
def update_openapi_endpoint_risk(
    service_id: str,
    req: OpenApiRiskUpdateRequest,
    user: CurrentUser = Depends(require_admin),
):
    """Persist an admin risk override for one OpenAPI endpoint."""
    store = OpenApiServiceStore()
    try:
        updated = store.update_risk_override(
            service_id,
            req.api_id,
            req.access_level,
            scope=user.auth_scope,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    _audit_store.append(
        action="openapi.risk_override",
        resource_type="openapi_service",
        resource_id=service_id,
        actor_subject=user.subject,
        issuer=user.issuer,
        tenant_id=user.tenant_id,
        metadata={"api_id": req.api_id, "access_level": req.access_level},
    )
    return {"status": "success", "data": updated}


@router.patch("/services/{service_id}")
def update_openapi_service_metadata(
    service_id: str,
    req: OpenApiMetadataPatchRequest,
    user: CurrentUser = Depends(require_admin),
):
    """Update business grouping, tags, name, or description of an OpenAPI service."""
    store = OpenApiServiceStore()
    try:
        updated = store.update_service_metadata(
            service_id,
            name=req.name,
            description=req.description,
            business_group=req.business_group,
            tags=req.tags,
            scope=user.auth_scope,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    _audit_store.append(
        action="openapi_service_metadata_updated",
        resource_type="openapi_service",
        resource_id=updated["service_id"],
        actor_subject=user.subject,
        issuer=user.issuer,
        tenant_id=user.tenant_id,
        metadata={
            "business_group": updated.get("business_group", ""),
            "tags": updated.get("tags", []),
        },
    )
    return {"status": "success", "data": updated}


@router.post("/services/{service_id}/environments")
def upsert_openapi_service_environment(
    service_id: str,
    req: OpenApiEnvironmentUpsertRequest,
    user: CurrentUser = Depends(require_admin),
):
    """Create or update one environment (base_url + encrypted credentials) on an OpenAPI service."""
    store = OpenApiServiceStore()
    try:
        clean_base_url = validate_base_url(req.base_url)
        updated = store.upsert_environment(
            service_id,
            env_id=req.env_id or None,
            name=req.name,
            tag=req.tag,
            base_url=clean_base_url,
            auth_type=req.auth_type,
            auth_config=req.auth_config,
            auth_secrets=req.auth_secrets,
            activate=req.activate,
            scope=user.auth_scope,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    _audit_store.append(
        action="openapi_env_upserted",
        resource_type="openapi_service",
        resource_id=updated["service_id"],
        actor_subject=user.subject,
        issuer=user.issuer,
        tenant_id=user.tenant_id,
        metadata={
            "env_id": req.env_id or req.tag.lower(),
            "base_url": clean_base_url,
            "activate": req.activate,
        },
    )
    return {"status": "success", "data": updated}


@router.post("/services/{service_id}/environments/{env_id}/activate")
def activate_openapi_service_environment(
    service_id: str,
    env_id: str,
    user: CurrentUser = Depends(require_admin),
):
    """Switch the active runtime environment for an OpenAPI service."""
    store = OpenApiServiceStore()
    try:
        updated = store.switch_environment(service_id, env_id, scope=user.auth_scope)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    _audit_store.append(
        action="openapi_env_activated",
        resource_type="openapi_service",
        resource_id=updated["service_id"],
        actor_subject=user.subject,
        issuer=user.issuer,
        tenant_id=user.tenant_id,
        metadata={
            "active_env_id": updated.get("active_env_id", ""),
            "base_url": updated.get("base_url", ""),
        },
    )
    return {"status": "success", "data": updated}


@router.delete("/services/{service_id}/environments/{env_id}")
def delete_openapi_service_environment(
    service_id: str,
    env_id: str,
    user: CurrentUser = Depends(require_admin),
):
    """Delete one non-last environment from an OpenAPI service."""
    store = OpenApiServiceStore()
    try:
        updated = store.delete_environment(service_id, env_id, scope=user.auth_scope)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    _audit_store.append(
        action="openapi_env_deleted",
        resource_type="openapi_service",
        resource_id=updated["service_id"],
        actor_subject=user.subject,
        issuer=user.issuer,
        tenant_id=user.tenant_id,
        metadata={"deleted_env_id": env_id, "active_env_id": updated.get("active_env_id", "")},
    )
    return {"status": "success", "data": updated}


@router.delete("/services/{service_id}")
def delete_openapi_service(
    service_id: str,
    user: CurrentUser = Depends(require_admin),
):
    """Delete an OpenAPI service and its encrypted credentials for this tenant."""
    store = OpenApiServiceStore()
    if not store.delete_service(service_id, scope=user.auth_scope):
        raise HTTPException(status_code=404, detail=f"OpenAPI 服务 '{service_id}' 不存在")
    _audit_store.append(
        action="openapi.service_delete",
        resource_type="openapi_service",
        resource_id=service_id,
        actor_subject=user.subject,
        issuer=user.issuer,
        tenant_id=user.tenant_id,
    )
    return {"status": "success", "deleted_id": service_id}


@router.post("/services/{service_id}/test")
def test_openapi_service(
    service_id: str,
    req: OpenApiTestRequest | None = Body(default=None),
    _user: CurrentUser = Depends(require_admin),
):
    """Run an SSRF-guarded HTTP connectivity check against the active or specified environment."""
    target_env_id = req.env_id if req is not None else None
    try:
        res = OpenApiClient().test_connection(service_id, env_id=target_env_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    is_ok = res.get("ActionStatus") == "OK"
    return {
        "status": "success" if is_ok else "fail",
        "is_ok": is_ok,
        "cost_ms": res.get("_cost_ms", 0),
        "http_status": res.get("HttpStatus"),
        "env_id": res.get("env_id"),
        "env_name": res.get("env_name"),
        "message": res.get("ErrorInfo", ""),
        "response": res,
    }
