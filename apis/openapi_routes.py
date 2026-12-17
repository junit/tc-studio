"""REST routes for OpenAPI 3.0 dynamic service import, sync, risk control, and probing."""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from core.auth import CurrentUser, require_admin, require_operator
from core.openapi_client import OpenApiClient
from core.openapi_importer import (
    build_openapi_catalog,
    fetch_openapi_spec,
    parse_spec_text,
    slugify_service_id,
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


class OpenApiSyncRequest(BaseModel):
    spec_url: str = ""
    spec_content: str = ""
    base_url: str = ""
    name: str = ""


class OpenApiRiskUpdateRequest(BaseModel):
    api_id: str = Field(..., min_length=1)
    access_level: Literal["read", "write", "high_risk"]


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
    _user: CurrentUser = Depends(require_admin),
):
    """Run an SSRF-guarded HTTP connectivity check against the imported OpenAPI service."""
    try:
        res = OpenApiClient().test_connection(service_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    is_ok = res.get("ActionStatus") == "OK"
    return {
        "status": "success" if is_ok else "fail",
        "is_ok": is_ok,
        "cost_ms": res.get("_cost_ms", 0),
        "http_status": res.get("HttpStatus"),
        "message": res.get("ErrorInfo", ""),
        "response": res,
    }
