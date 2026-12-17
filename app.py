"""
腾讯云 IM 可视化管理控制台 - FastAPI 服务
"""

import asyncio
from collections import OrderedDict
import csv
import io
import json
import os
from pathlib import Path
import queue
import re
import sqlite3
import threading
import time
import zipfile
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from typing import Any, Literal

import openpyxl
import anyio
from fastapi import Depends, FastAPI, File, Header, HTTPException, Query, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from mcp.server.transport_security import TransportSecuritySettings
from fastapi.responses import FileResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator, model_validator
from starlette.concurrency import run_in_threadpool

from apis.agent import router as agent_router
from apis.extensions import router as extensions_router
from apis.mcp_server_routes import router as mcp_server_router, set_mcp_policy_refresh_hook
from apis.openapi_routes import router as openapi_router
from core.cloud_policy import redact_cloud_preview
from core.mcp_server.policy import load_policy
from core.mcp_server.server import build_mcp_server
from core.runtime_context import runtime_auth_scope
from core.auth import (
    AuthenticationMiddleware,
    CurrentUser,
    current_user,
    reload_auth_settings,
    require_admin,
    require_operator,
)
from core.cloud_client import UniversalCloudClient
from core.common_specs_syncer import common_specs_manager
from core.config import (
    delete_environment,
    get_environments_payload,
    load_config,
    save_environment,
    switch_environment,
    validate_delay_sec,
)
from core.doc_syncer import doc_sync_manager
from core.live_util import (
    generate_live_play_urls,
    generate_live_push_url,
)
from core.registry import registry
from core.agent.risk import (
    get_configured_high_risk_keywords,
    is_high_risk_api,
    matching_confirmation_paths,
)
from core.task_runner import (
    IdempotencyConflict,
    InvalidIdempotencyKey,
    MAX_EVENTS_PER_TASK,
    batch_request_fingerprint,
    clear_history,
    count_task_results,
    delete_history_item,
    iter_task_results,
    load_history,
    task_result_consistency,
    task_results_path,
    task_runner,
)
from core.persistence import SqliteAuditStore
from core.namespace import get_env, set_default_env
from core.runtime_paths import official_tree_read_paths
from core.sync_task_manager import sync_task_manager
from core.tree_syncer import sync_catalog_from_live_tree
from core.agent.pdf_reports import check_pdf_runtime
from core.agent.model_runtime import check_model_runtime

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(BASE_DIR, "static")

ALLOWED_ORIGINS = [
    origin.strip()
    for origin in (
        get_env(
            "CORS_ALLOWED_ORIGINS",
            default="http://localhost:8000,http://127.0.0.1:8000",
        )
        or ""
    ).split(",")
    if origin.strip()
]

_MAX_MOUNTED_MCP_SCOPES = 64


class _MountedMcpEntry:
    def __init__(self, scope_key: tuple[str, str]) -> None:
        scope_issuer, scope_tenant = scope_key
        self.scope_key = scope_key
        self.server, self.sync, self.gateway = build_mcp_server(
            lambda: load_policy(
                use_store=True,
                issuer=scope_issuer,
                tenant_id=scope_tenant,
            ),
            name="TC Studio Cloud Gateway (Mounted)",
            enforce_operator_role=True,
        )
        # FastAPI CORS/Auth middleware and reverse proxies own host validation for /mcp.
        self.http_app = self.server.streamable_http_app(
            streamable_http_path="/",
            stateless_http=True,
            json_response=True,
            transport_security=TransportSecuritySettings(
                enable_dns_rebinding_protection=False
            ),
        )
        self._stop_event: asyncio.Event | None = None
        self._runner_task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        """Start the Starlette lifespan inside a dedicated task so enter/exit share one task."""
        ready = asyncio.Event()
        stop = asyncio.Event()
        start_error: list[BaseException] = []
        self._stop_event = stop

        async def _runner() -> None:
            try:
                async with self.http_app.router.lifespan_context(self.http_app):
                    ready.set()
                    await stop.wait()
            except BaseException as exc:
                if not ready.is_set():
                    start_error.append(exc)
                    ready.set()

        self._runner_task = asyncio.create_task(_runner())
        await ready.wait()
        if start_error:
            raise start_error[0]

    async def aclose(self) -> None:
        if self._stop_event is not None:
            self._stop_event.set()
        if self._runner_task is not None:
            with suppress(Exception):
                await self._runner_task


class _MountedMcpPool:
    def __init__(self) -> None:
        self._entries: OrderedDict[tuple[str, str], _MountedMcpEntry] = OrderedDict()
        self._entries_lock = threading.Lock()
        self._async_lock: asyncio.Lock | None = None
        self._async_loop: asyncio.AbstractEventLoop | None = None

    def _get_async_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._async_lock is None or self._async_loop is not loop:
            self._async_loop = loop
            self._async_lock = asyncio.Lock()
        return self._async_lock

    async def get_or_create(self, issuer: str, tenant_id: str) -> _MountedMcpEntry:
        key = (str(issuer or ""), str(tenant_id or ""))
        async with self._get_async_lock():
            with self._entries_lock:
                existing = self._entries.get(key)
                if existing is not None:
                    self._entries.move_to_end(key)
                    return existing

            entry = _MountedMcpEntry(key)
            await entry.start()
            evicted: _MountedMcpEntry | None = None
            duplicate: _MountedMcpEntry | None = None
            with self._entries_lock:
                if key in self._entries:
                    duplicate = entry
                    existing = self._entries[key]
                    self._entries.move_to_end(key)
                else:
                    if len(self._entries) >= _MAX_MOUNTED_MCP_SCOPES:
                        _, evicted = self._entries.popitem(last=False)
                    self._entries[key] = entry
                    existing = entry

            if duplicate is not None:
                await duplicate.aclose()
            if evicted is not None:
                await evicted.aclose()
            return existing

    def refresh_scope(self, issuer: str = "", tenant_id: str = "") -> None:
        key = (str(issuer or ""), str(tenant_id or ""))
        with self._entries_lock:
            entry = self._entries.get(key)
        if entry is not None:
            entry.sync()

    async def aclose(self) -> None:
        with self._entries_lock:
            entries = list(self._entries.values())
            self._entries.clear()
        for entry in reversed(entries):
            await entry.aclose()


_mounted_mcp_pool = _MountedMcpPool()


async def _mounted_mcp_asgi(scope: dict[str, Any], receive: Any, send: Any) -> None:
    auth_scope = runtime_auth_scope.get()
    entry = await _mounted_mcp_pool.get_or_create(
        auth_scope.issuer, auth_scope.tenant_id
    )
    if scope.get("type") == "http" and scope.get("path", "") == "":
        scope = {**scope, "path": "/"}
    await entry.http_app(scope, receive, send)


set_mcp_policy_refresh_hook(_mounted_mcp_pool.refresh_scope)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    # Validate actual runtime capabilities with this server's interpreter.
    # Neither check contacts a provider or reads user credentials.
    await run_in_threadpool(check_model_runtime)
    await run_in_threadpool(check_pdf_runtime)
    from core.agent.bot_manager import bot_manager
    from core.agent.durable_approvals import SqliteDurableApprovalStore
    from core.agent.run_state_store import AgentRunStateStore
    from core.db_pubsub import close_all_notification_hubs
    from core.persistence import SqliteSyncJobStore, SqliteTaskStore, cleanup_retention_records
    # Open the SQLite/PostgreSQL store during startup so storage failures stop startup.
    await run_in_threadpool(lambda: bot_manager.metadata_store)
    await run_in_threadpool(
        lambda: (
            SqliteDurableApprovalStore(
                bot_manager.metadata_store.path
            ).reconcile_orphaned_pending_on_startup(),
            SqliteTaskStore(
                bot_manager.metadata_store.path
            ).reconcile_orphaned_on_startup(),
            SqliteSyncJobStore(
                bot_manager.metadata_store.path
            ).reconcile_orphaned_on_startup(),
            bot_manager.metadata_store.reconcile_orphaned_rag_indexing(),
            AgentRunStateStore(
                bot_manager.metadata_store.path
            ).reconcile_stale_runs(),
            AgentRunStateStore(
                bot_manager.metadata_store.path
            ).prune_old_runs(),
            cleanup_retention_records(bot_manager.metadata_store.path),
        )
    )

    async with AsyncExitStack() as stack:
        stack.callback(close_all_notification_hubs)
        stack.push_async_exit(lambda *_exc: _mounted_mcp_pool.aclose())
        await _mounted_mcp_pool.get_or_create("", "")
        docker_enabled = (os.getenv("TC_STUDIO_EXTENSION_DOCKER_ENABLED", "").lower() == "true"
                          or os.getenv("TC_STUDIO_SKILL_DOCKER_ENABLED", "").lower() == "true")
        gc_enabled = os.getenv("TC_STUDIO_EXTENSION_GC_ENABLED", "true").lower() == "true"
        observation_enabled = os.getenv("TC_STUDIO_EXTENSION_OBSERVATION_ENABLED", "true").lower() == "true"
        if docker_enabled or gc_enabled or observation_enabled:
            from core.extensions.bundles import BundleStore
            from core.extensions.maintenance import blob_janitor
            from core.extensions.stdio import container_janitor
            from core.extensions.store import ExtensionStore
            from core.extensions.observation import observation_worker
            from core.extensions.secrets import SecretConfigurationError, SecretVault
            store = ExtensionStore(bot_manager.metadata_store.path)
            try:
                vault = SecretVault(store)
            except SecretConfigurationError:
                vault = None
            async with anyio.create_task_group() as tasks:
                if observation_enabled:
                    tasks.start_soon(observation_worker, store, vault)
                if gc_enabled:
                    tasks.start_soon(blob_janitor, store, BundleStore(Path(store.path).parent / "extension-blobs"))
                if docker_enabled:
                    tasks.start_soon(container_janitor, store)
                    from core.extensions.build_specs import available as builds_available
                    if builds_available():
                        from core.extensions.build_worker import build_worker
                        from core.extensions.build_maintenance import build_cache_janitor
                        tasks.start_soon(build_worker, store)
                        tasks.start_soon(build_cache_janitor, store)
                try:
                    yield
                finally:
                    tasks.cancel_scope.cancel()
        else:
            yield


app = FastAPI(title="TC Studio (Nova) - Tencent Cloud Multi-Service Architecture Studio", version="2.0.0", lifespan=lifespan)
app.add_middleware(AuthenticationMiddleware)

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["Content-Disposition"],
)

app.include_router(agent_router)
app.include_router(extensions_router)
app.include_router(mcp_server_router)
app.include_router(openapi_router)
app.mount("/mcp", _mounted_mcp_asgi)

# Both catalog operations rewrite files consumed by the shared registry. Keep
# their file-write/reload critical section serialized even though they have
# separate task types and can be submitted by different operators.
_catalog_sync_lock = threading.Lock()
_audit_store = SqliteAuditStore()


def _write_audit(
    user: CurrentUser | None,
    *,
    action: str,
    resource_type: str,
    resource_id: str | None = None,
    outcome: str = "SUCCESS",
    metadata: dict[str, Any] | None = None,
) -> None:
    """Write a bounded, redacted security event without request secrets."""
    try:
        _audit_store.append(
            action=action,
            resource_type=resource_type,
            resource_id=resource_id,
            outcome=outcome,
            actor_subject=user.subject if isinstance(user, CurrentUser) else "",
            issuer=user.issuer if isinstance(user, CurrentUser) else "",
            tenant_id=user.tenant_id if isinstance(user, CurrentUser) else "",
            metadata=metadata or {},
        )
    except Exception as exc:  # noqa: BLE001 - audit failure must be observable
        print(f"[WARN] audit event write failed: {exc}")


def _safe_csv_cell(value: Any) -> Any:
    """Prevent spreadsheet formula evaluation for user-controlled values."""
    if isinstance(value, str):
        stripped = value.lstrip()
        if stripped and stripped[0] in {"=", "+", "-", "@", "\t", "\r"}:
            return "'" + value
    return value


def require_batch_task(task_id: str, user: CurrentUser = Depends(current_user)):
    task = task_runner.tasks.get(task_id)
    record = None if task is not None else task_runner.get_task_record(task_id)
    if task is None and record is None:
        task = task_runner.get_task(task_id)
    history_match = None
    if task is None and record is None:
        history_match = next((item for item in load_history() if item.get("task_id") == task_id), None)
        if history_match is None:
            raise HTTPException(status_code=404, detail="Task not found")

    if task is not None:
        scoped_record = {
            "issuer": getattr(task, "issuer", ""),
            "tenant_id": getattr(task, "tenant_id", ""),
            "owner_id": getattr(task, "owner_id", None),
        }
    elif record is not None:
        scoped_record = {
            "issuer": record.get("issuer", ""),
            "tenant_id": record.get("tenant_id", ""),
            "owner_id": record.get("owner_subject") or None,
        }
    else:
        scoped_record = history_match or {}
    record_issuer = str(scoped_record.get("issuer") or "")
    record_tenant = str(scoped_record.get("tenant_id") or "")
    if record_issuer != user.issuer or record_tenant != user.tenant_id:
        raise HTTPException(status_code=403, detail="无权访问该批处理任务")
    owner_id = scoped_record.get("owner_id")
    if user.is_admin:
        return task or record or history_match
    if not user.is_operator or not owner_id or owner_id != user.subject:
        raise HTTPException(status_code=403, detail="无权访问该批处理任务")
    return task or record or history_match


@app.get("/api/auth/me")
def get_auth_me(user: CurrentUser = Depends(current_user)):
    return {"subject": user.subject, "roles": sorted(user.roles), "is_admin": user.is_admin, "is_operator": user.is_operator,
            "auth_mode": "local" if user.claims.get("mode") == "disabled" else "oidc"}


@app.get("/healthz")
def healthz():
    """Process liveness endpoint with storage & stateless cluster readiness metadata."""
    from core.blob_store import is_db_blob_store_enabled
    from core.db_backend import is_postgres_url
    from core.persistence import database_path

    db_target = database_path()
    is_pg = is_postgres_url(db_target)
    return {
        "status": "ok",
        "storage_backend": "postgresql" if is_pg else "sqlite",
        "stateless_cluster_ready": is_pg,
        "blob_store_mode": "db" if is_db_blob_store_enabled(db_target) else "local",
    }


# ---------------- 静态资源路由 ----------------
@app.get("/")
def serve_index():
    index_file = os.path.join(STATIC_DIR, "index.html")
    if not os.path.exists(index_file):
        raise HTTPException(status_code=404, detail="index.html not found")
    return FileResponse(index_file)


@app.get("/favicon.ico")
def serve_favicon():
    fav = os.path.join(STATIC_DIR, "favicon.svg")
    if os.path.exists(fav):
        return FileResponse(fav, media_type="image/svg+xml")
    raise HTTPException(status_code=404)


@app.get("/favicon.svg")
def serve_faviconsvg():
    fav = os.path.join(STATIC_DIR, "favicon.svg")
    if os.path.exists(fav):
        return FileResponse(fav, media_type="image/svg+xml")
    raise HTTPException(status_code=404)


# 挂载 Vite 构建输出静态资源目录
assets_dir = os.path.join(STATIC_DIR, "assets")
try:
    os.makedirs(assets_dir, exist_ok=True)
except OSError as exc:
    raise RuntimeError(f"无法创建静态资源目录: {assets_dir}") from exc
app.mount("/assets", StaticFiles(directory=assets_dir), name="assets")


# ---------------- 多环境配置管理与鉴权 ----------------
from core.config import (
    DEFAULT_ADMIN_USER,
    DEFAULT_TC_REGION,
    DEFAULT_TIM_DOMAIN,
)


class EnvironmentItem(BaseModel):
    id: str | None = None
    name: str = "未命名环境"
    tag: str | None = "DEV"
    visibility: Literal["tenant", "personal"] = "tenant"
    remark: str | None = ""
    # 腾讯云 IM 专属配置
    sdkappid: int = 0
    secret_key: str | None = ""
    admin_user: str = DEFAULT_ADMIN_USER
    domain: str = DEFAULT_TIM_DOMAIN
    # 腾讯云 API 3.0 通用凭据 (云直播 / TRTC / VOD / COS 等通用)
    tc_secret_id: str | None = ""
    tc_secret_key: str | None = ""
    tc_region: str | None = DEFAULT_TC_REGION
    tc_endpoint: str | None = "live.tencentcloudapi.com"
    # 云直播 (CSS) 专属配置 (推拉流域名与鉴权防盗链 Key)
    live_push_domain: str | None = ""
    live_play_domain: str | None = ""
    live_push_key: str | None = ""
    live_play_key: str | None = ""
    delay_sec: float = 0.05

    @field_validator("delay_sec", mode="before")
    @classmethod
    def validate_delay(cls, value):
        return validate_delay_sec(value)


class SwitchEnvRequest(BaseModel):
    env_id: str


class TestConnRequest(BaseModel):
    env_id: str | None = None
    service: str | None = None


@app.get("/api/environments")
def api_get_environments(_user=Depends(require_operator)):
    return {"status": "success", "data": get_environments_payload(mask=True)}


@app.post("/api/environments/switch")
def api_switch_environment(
    req: SwitchEnvRequest,
    user: CurrentUser = Depends(require_admin),
):
    try:
        data = switch_environment(req.env_id)
        _write_audit(
            user,
            action="credential.environment_switch",
            resource_type="environment",
            resource_id=req.env_id,
        )
        return {"status": "success", "data": data}
    except Exception as exc:
        _write_audit(
            user,
            action="credential.environment_switch",
            resource_type="environment",
            resource_id=req.env_id,
            outcome="REJECTED",
            metadata={"reason": str(exc)[:256]},
        )
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/environments/save")
def api_save_environment(
    req: EnvironmentItem,
    user: CurrentUser = Depends(require_admin),
):
    try:
        data = save_environment(req.model_dump())
        saved_env = data.get("saved_env") or {}
        _write_audit(
            user,
            action="credential.environment_save",
            resource_type="environment",
            resource_id=req.id or data.get("saved_id"),
            metadata={"environment_name": req.name},
        )
        return {"status": "success", "data": saved_env, "payload": data}
    except Exception as exc:
        _write_audit(
            user,
            action="credential.environment_save",
            resource_type="environment",
            resource_id=req.id,
            outcome="REJECTED",
            metadata={"reason": str(exc)[:256]},
        )
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.delete("/api/environments/{env_id}")
def api_delete_environment(
    env_id: str,
    user: CurrentUser = Depends(require_admin),
):
    try:
        data = delete_environment(env_id)
        _write_audit(
            user,
            action="credential.environment_delete",
            resource_type="environment",
            resource_id=env_id,
        )
        return {"status": "success", "data": data}
    except Exception as exc:
        _write_audit(
            user,
            action="credential.environment_delete",
            resource_type="environment",
            resource_id=env_id,
            outcome="REJECTED",
            metadata={"reason": str(exc)[:256]},
        )
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/environments/test")
def test_connectivity(req: TestConnRequest | None = None, _user=Depends(require_admin)):
    cfg = load_config()
    env_id = req.env_id if req else None
    if env_id:
        target = next((e for e in cfg["environments"] if e.get("id") == env_id), None)
        if target is None:
            raise HTTPException(status_code=404, detail=f"环境 ID {env_id} 不存在")
    else:
        target = cfg
    client = UniversalCloudClient(config=target)

    from core.service_registry import infer_default_service_from_config

    req_service = (req.service if req and req.service else "").lower()
    if not req_service:
        req_service = infer_default_service_from_config(target)

    try:
        res = client.test_connection(service=req_service)

        is_ok = (res.get("ActionStatus") == "OK" and res.get("ErrorCode") == 0)
        return {
            "status": "success" if is_ok else "fail",
            "is_ok": is_ok,
            "cost_ms": res.get("_cost_ms", 0),
            "service": req_service,
            "response": res
        }
    except Exception as e:
        return {"status": "error", "is_ok": False, "service": req_service, "message": str(e)}


# ---------------- 多服务与 API 注册工作台 ----------------
@app.get("/api/services")
def get_supported_services():
    """获取所有已支持的腾讯云产品服务列表 (IM、云直播等)"""
    return {"status": "success", "data": registry.list_services()}


@app.get("/api/apis")
def get_registered_apis(service: str | None = None):
    keywords = get_configured_high_risk_keywords()
    apis = registry.list_apis(service_type=service)
    for item in apis:
        api_id = str(item.get("api_id") or "")
        api_meta = registry.get_api(api_id)
        item["is_high_risk"] = is_high_risk_api(api_id, api_meta, keywords=keywords)
    return {"status": "success", "data": apis}


class LiveSignUrlRequest(BaseModel):
    domain: str | None = None
    stream_name: str
    key: str | None = None
    expire_seconds: int | None = 86400
    app_name: str | None = "live"
    type: str | None = "both"  # "push", "play", "both"


@app.post("/api/live/sign-url", dependencies=[Depends(require_operator)])
def api_generate_live_url(req: LiveSignUrlRequest):
    """生成腾讯云直播推流与播放防盗链鉴权地址 (txSecret & txTime)"""
    cfg = load_config()
    push_domain = (
        req.domain
        or cfg.get("live_push_domain")
        or get_env("LIVE_DEFAULT_PUSH_DOMAIN", default="push.yourdomain.com")
    )
    play_domain = (
        req.domain
        or cfg.get("live_play_domain")
        or get_env("LIVE_DEFAULT_PLAY_DOMAIN", default="play.yourdomain.com")
    )
    push_key = req.key or cfg.get("live_push_key")
    play_key = req.key or cfg.get("live_play_key")

    push_info = generate_live_push_url(
        domain=push_domain,
        stream_name=req.stream_name,
        key=push_key,
        expire_seconds=req.expire_seconds or 86400,
        app_name=req.app_name or "live"
    )

    play_info = generate_live_play_urls(
        domain=play_domain,
        stream_name=req.stream_name,
        key=play_key,
        expire_seconds=req.expire_seconds or 86400,
        app_name=req.app_name or "live"
    )

    return {
        "status": "success",
        "data": {
            "stream_name": req.stream_name,
            "push": push_info,
            "play": play_info
        }
    }


_USERSIG_PATTERN = re.compile(r'([?&]usersig=)[^&"\s]+')
_TC3_AUTHORIZATION_PATTERN = re.compile(r'(-H\s*"Authorization:\s*)[^"]*(")')
_REDACTED = "<redacted>"


def _redact_preview_credentials(preview_data: dict[str, Any]) -> dict[str, Any]:
    """非管理员 dry-run 输出中抹去可复用的签名凭证（UserSig / TC3 Authorization / OpenAPI Key）。"""
    redacted = redact_cloud_preview(dict(preview_data))
    preview_url = str(redacted.get("preview_url") or "")
    if preview_url:
        redacted["preview_url"] = _USERSIG_PATTERN.sub(rf"\g<1>{_REDACTED}", preview_url)
    curl_command = str(redacted.get("curl_command") or "")
    if curl_command:
        curl_command = _USERSIG_PATTERN.sub(rf"\g<1>{_REDACTED}", curl_command)
        curl_command = _TC3_AUTHORIZATION_PATTERN.sub(rf"\g<1>{_REDACTED}\g<2>", curl_command)
        redacted["curl_command"] = curl_command
    headers = redacted.get("headers")
    if isinstance(headers, dict) and "Authorization" in headers:
        redacted["headers"] = {**headers, "Authorization": _REDACTED}
    return redacted


class ApiInvokeRequest(BaseModel):
    payload: dict[str, Any]
    dry_run: bool | None = False
    confirm_high_risk: bool = False
    approved_high_risk_paths: list[str] = Field(default_factory=list)


@app.post("/api/apis/{api_id}/invoke")
def invoke_single_api(api_id: str, req: ApiInvokeRequest, user: CurrentUser = Depends(require_operator)):
    api_meta = registry.get_api(api_id)
    if not api_meta:
        _write_audit(
            user,
            action="api.invoke",
            resource_type="api",
            resource_id=api_id,
            outcome="REJECTED",
            metadata={"reason": "api_not_registered"},
        )
        raise HTTPException(status_code=404, detail=f"API {api_id} 未注册")

    client = UniversalCloudClient()
    try:
        payload = api_meta.build_payload(req.payload)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=f"入参不合法: {exc}") from exc

    if not req.dry_run and is_high_risk_api(api_id, api_meta, keywords=get_configured_high_risk_keywords()):
        approved = {
            str(path).strip().lower()
            for path in req.approved_high_risk_paths
            if str(path).strip()
        }
        if not req.confirm_high_risk or not (approved & matching_confirmation_paths(api_id, api_meta)):
            _write_audit(
                user,
                action="api.high_risk_confirmation",
                resource_type="api",
                resource_id=api_id,
                outcome="REJECTED",
                metadata={"dry_run": bool(req.dry_run), "reason": "confirmation_missing_or_mismatched"},
            )
            raise HTTPException(
                status_code=428,
                detail="高危接口需要显式二次确认：confirm_high_risk=true 且 approved_high_risk_paths 包含该接口的 canonical ID 或 command",
            )

    try:
        preview_data = client.generate_preview(api_meta, payload)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"接口配置或端点不合法: {exc}") from exc
    credentials_redacted = not user.is_admin
    if credentials_redacted:
        preview_data = _redact_preview_credentials(preview_data)

    # 预览模式：执行入参校验与请求报文结构生成，不发网络请求
    if req.dry_run:
        _write_audit(
            user,
            action="api.invoke",
            resource_type="api",
            resource_id=api_id,
            metadata={"dry_run": True},
        )
        return {
            "status": "success",
            "dry_run": True,
            "api_id": api_id,
            "service_name": api_meta.service_name,
            "service_type": getattr(api_meta, "service_type", "im"),
            "command": api_meta.command,
            "sent_payload": payload,
            "preview_url": preview_data.get("preview_url", ""),
            "curl_command": preview_data.get("curl_command", ""),
            "headers": preview_data.get("headers", {}),
            "credentials_redacted": credentials_redacted,
            "response": {
                "ActionStatus": "OK",
                "ErrorCode": 0,
                "ErrorInfo": "",
                "_dry_run": True,
                "_message": (
                    "【预览模式】未向腾讯云发起真实网络请求。请求入参校验通过，报文结构与签名凭据已成功生成。"
                    if not credentials_redacted
                    else "【预览模式】未向腾讯云发起真实网络请求。入参校验通过；签名凭证已脱敏，完整签名预览需管理员权限。"
                ),
            },
            "cost_ms": 1
        }

    try:
        resp = client.invoke_api(api_meta, payload)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"接口配置或端点不合法: {exc}") from exc
    _write_audit(
        user,
        action="api.invoke",
        resource_type="api",
        resource_id=api_id,
        outcome="SUCCESS" if resp.get("ActionStatus") == "OK" else "FAILED",
        metadata={
            "dry_run": False,
            "error_code": resp.get("ErrorCode"),
        },
    )
    return {
        "status": "success",
        "dry_run": False,
        "api_id": api_id,
        "service_name": api_meta.service_name,
        "service_type": getattr(api_meta, "service_type", "im"),
        "command": api_meta.command,
        "sent_payload": payload,
        "preview_url": preview_data.get("preview_url", ""),
        "curl_command": preview_data.get("curl_command", ""),
        "headers": preview_data.get("headers", {}),
        "credentials_redacted": credentials_redacted,
        "response": resp,
        "cost_ms": resp.get("_cost_ms", 0)
    }


# ---------------- 官方结构化文档与异步批量同步 ----------------
class BatchSyncRequest(BaseModel):
    force: bool = False
    api_ids: list[str] | None = None
    mode: str | None = "auto"  # 'auto' | 'html' | 'api'
    service: str | None = None  # 'im' | 'live' | 'all'


@app.get("/api/docs/summary")
def get_docs_summary(
    service: str | None = Query(None),
    user: CurrentUser = Depends(current_user),
):
    user = _sync_request_user(user)
    apis_list = registry.list_apis()
    if service and service != "all":
        apis_list = [a for a in apis_list if (a.get("service_type") or "im") == service]
    try:
        summary = doc_sync_manager.get_summary(
            apis_list,
            owner_id=user.subject,
            issuer=user.issuer,
            tenant_id=user.tenant_id,
            is_admin=user.is_admin,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    return {"status": "success", "data": summary}


@app.get("/api/docs/sync/status", dependencies=[Depends(require_operator)])
def get_docs_sync_status(user: CurrentUser = Depends(current_user)):
    user = _sync_request_user(user)
    try:
        status = doc_sync_manager.get_status(
            owner_id=user.subject,
            issuer=user.issuer,
            tenant_id=user.tenant_id,
            is_admin=user.is_admin,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    return {"status": "success", "data": status}


@app.post("/api/docs/sync/batch", dependencies=[Depends(require_operator)])
def start_batch_docs_sync(
    req: BatchSyncRequest = BatchSyncRequest(),
    user: CurrentUser = Depends(current_user),
):
    user = _sync_request_user(user)
    all_apis = registry.list_apis()
    if req.api_ids:
        target_set = set(req.api_ids)
        target_apis = [a for a in all_apis if a.get("api_id") in target_set]
    elif req.service and req.service != "all":
        target_apis = [a for a in all_apis if (a.get("service_type") or "im") == req.service]
    else:
        target_apis = all_apis

    try:
        res = doc_sync_manager.start_batch_sync(
            target_apis,
            force=req.force,
            mode=req.mode or "auto",
            owner_id=user.subject,
            issuer=user.issuer,
            tenant_id=user.tenant_id,
            is_admin=user.is_admin,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    return {"status": "success", "data": res}


@app.post("/api/docs/sync/cancel", dependencies=[Depends(require_operator)])
def cancel_batch_docs_sync(user: CurrentUser = Depends(current_user)):
    user = _sync_request_user(user)
    try:
        res = doc_sync_manager.cancel_batch_sync(
            owner_id=user.subject,
            issuer=user.issuer,
            tenant_id=user.tenant_id,
            is_admin=user.is_admin,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    return {"status": "success", "data": res}


def _sync_task_response(result: dict[str, Any]) -> dict[str, Any]:
    """Keep the existing top-level success envelope while exposing a task handle."""
    return {
        "status": "success",
        "task_id": result.get("task_id"),
        "data": result,
    }


def _sync_request_user(user: CurrentUser) -> CurrentUser:
    """Keep direct Python callers usable while HTTP requests are dependency-gated."""
    if isinstance(user, CurrentUser):
        return user
    return CurrentUser("local", frozenset({"operator"}))


def _run_live_catalog_sync() -> dict[str, Any]:
    """Run the blocking live catalog operation in the worker thread."""
    with _catalog_sync_lock:
        from scripts.sync_live_catalog import sync_all_live_apis

        catalog = sync_all_live_apis()
        registry.reload()
        return {"count": len(catalog)}


def _run_docs_tree_sync() -> dict[str, Any]:
    """Run IM tree file writes and registry reload as one critical section."""
    with _catalog_sync_lock:
        return sync_catalog_from_live_tree()


@app.post("/api/docs/tree/sync", status_code=202, dependencies=[Depends(require_operator)])
def sync_official_tree(
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    user: CurrentUser = Depends(current_user),
):
    """Start an asynchronous official IM directory tree synchronization."""
    user = _sync_request_user(user)
    if not isinstance(idempotency_key, str):
        idempotency_key = None
    result = sync_task_manager.start(
        "docs_tree",
        _run_docs_tree_sync,
        owner_id=user.subject,
        issuer=user.issuer,
        tenant_id=user.tenant_id,
        is_admin=user.is_admin,
        idempotency_key=idempotency_key,
    )
    _write_audit(
        user,
        action="sync.docs_tree.start",
        resource_type="sync_job",
        resource_id=result.get("task_id"),
        metadata={"status": result.get("status")},
    )
    return _sync_task_response(result)


@app.get("/api/docs/tree/sync/status", dependencies=[Depends(require_operator)])
def get_official_tree_sync_status(
    task_id: str | None = Query(default=None),
    user: CurrentUser = Depends(current_user),
):
    user = _sync_request_user(user)
    if not isinstance(task_id, str):
        task_id = None
    try:
        status = sync_task_manager.get_status(
            "docs_tree",
            task_id,
            owner_id=user.subject,
            issuer=user.issuer,
            tenant_id=user.tenant_id,
            is_admin=user.is_admin,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    if task_id and status.get("task_id") is None:
        raise HTTPException(status_code=404, detail="目录树同步任务不存在")
    return {"status": "success", "data": status}


@app.post("/api/live/catalog/sync", status_code=202, dependencies=[Depends(require_operator)])
def sync_official_live_catalog(
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    user: CurrentUser = Depends(current_user),
):
    """Start an asynchronous Tencent CSS full API catalog synchronization."""
    user = _sync_request_user(user)
    if not isinstance(idempotency_key, str):
        idempotency_key = None
    result = sync_task_manager.start(
        "live_catalog",
        _run_live_catalog_sync,
        owner_id=user.subject,
        issuer=user.issuer,
        tenant_id=user.tenant_id,
        is_admin=user.is_admin,
        idempotency_key=idempotency_key,
    )
    _write_audit(
        user,
        action="sync.live_catalog.start",
        resource_type="sync_job",
        resource_id=result.get("task_id"),
        metadata={"status": result.get("status")},
    )
    return _sync_task_response(result)


@app.get("/api/live/catalog/sync/status", dependencies=[Depends(require_operator)])
def get_official_live_catalog_sync_status(
    task_id: str | None = Query(default=None),
    user: CurrentUser = Depends(current_user),
):
    user = _sync_request_user(user)
    if not isinstance(task_id, str):
        task_id = None
    try:
        status = sync_task_manager.get_status(
            "live_catalog",
            task_id,
            owner_id=user.subject,
            issuer=user.issuer,
            tenant_id=user.tenant_id,
            is_admin=user.is_admin,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    if task_id and status.get("task_id") is None:
        raise HTTPException(status_code=404, detail="云直播目录同步任务不存在")
    return {"status": "success", "data": status}


@app.get("/api/docs/tree/raw")
def get_raw_official_tree():
    for snapshot in official_tree_read_paths():
        snapshot_path = str(snapshot)
        if not os.path.exists(snapshot_path):
            continue
        try:
            with open(snapshot_path, encoding="utf-8") as f:
                return {"status": "success", "data": json.load(f)}
        except (OSError, json.JSONDecodeError) as exc:
            print(f"[WARN] 忽略损坏的官方目录树快照 {snapshot_path}: {exc}")
    raise HTTPException(
        status_code=503,
        detail="官方目录树快照尚未就绪，请先通过 POST /api/docs/tree/sync 触发同步",
    )


@app.get("/api/docs/{api_id}")
def get_api_doc(api_id: str):
    api = registry.get_api(api_id)
    if not api:
        api = registry.get_api(f"tim_{api_id}")
    if not api:
        raise HTTPException(status_code=404, detail=f"API {api_id} 未找到")

    doc = doc_sync_manager.get_doc_for_api(api.to_metadata())
    return {"status": "success", "data": doc}


@app.post("/api/docs/sync/{api_id}", dependencies=[Depends(require_operator)])
def sync_single_api_doc(api_id: str, mode: str = Query("auto")):
    api = registry.get_api(api_id)
    if not api:
        api = registry.get_api(f"tim_{api_id}")
    if not api:
        raise HTTPException(status_code=404, detail=f"API {api_id} 未找到")

    meta = api.to_metadata()
    doc_id = meta.get("doc_id")
    if not doc_id:
        raise HTTPException(status_code=400, detail="该接口未配置官方文档 ID")

    try:
        doc = doc_sync_manager.sync_single(
            doc_id,
            api_id=meta.get("api_id", api_id),
            doc_url=meta.get("doc_url", ""),
            mode=mode
        )
        return {"status": "success", "data": doc}
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"同步官方文档失败: {exc!s}") from exc


# ---------------- 腾讯云 API 3.0 公共规范与数据结构 ----------------
_SUPPORTED_COMMON_SPECS_SERVICES = frozenset({"live"})


def _normalize_common_specs_service(service: str) -> str:
    normalized = str(service or "live").strip().lower()
    if normalized not in _SUPPORTED_COMMON_SPECS_SERVICES:
        raise HTTPException(
            status_code=400,
            detail=f"不支持的公共规范服务 '{service}'，当前仅支持：{', '.join(sorted(_SUPPORTED_COMMON_SPECS_SERVICES))}",
        )
    return normalized


@app.get("/api/common-specs")
def get_common_specs(service: str = Query("live"), category: str | None = Query(None)):
    normalized_service = _normalize_common_specs_service(service)
    specs = common_specs_manager.get_specs(service=normalized_service, allow_sync=False)
    if not specs:
        raise HTTPException(
            status_code=503,
            detail=f"服务 '{normalized_service}' 公共规范尚未同步，请由操作员执行同步",
        )
    if category:
        if category in specs:
            return {"status": "success", "data": specs[category]}
        elif category in specs.get("invocation", {}):
            return {"status": "success", "data": specs["invocation"][category]}
        raise HTTPException(status_code=404, detail=f"Category '{category}' 未在公共规范中找到")
    return {"status": "success", "data": specs}


@app.get("/api/common-specs/error-lookup")
def lookup_common_error(code: str = Query(..., description="错误码，如 FailedOperation.StreamNotExist")):
    err = common_specs_manager.lookup_error(code)
    if not err:
        return {"status": "not_found", "message": f"未在官方错误码库中找到 {code}", "data": None}
    return {"status": "success", "data": err}


def _run_common_specs_sync(service: str) -> dict[str, Any]:
    """Run blocking official common-specs synchronization inside sync_task_manager."""
    specs = common_specs_manager.sync_all(service=service)
    return {
        "service": service,
        "updated_at": specs.get("updated_at"),
        "total_docs": specs.get("total_docs"),
        "structs_count": specs.get("structs", {}).get("total_count", 0),
        "errors_count": specs.get("errors", {}).get("total_count", 0),
        "countries_count": specs.get("mappings", {}).get("countries_count", 0),
    }


@app.post("/api/common-specs/sync", status_code=202, dependencies=[Depends(require_operator)])
def sync_common_specs(
    service: str = Query("live"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    user: CurrentUser = Depends(current_user),
):
    """Start asynchronous synchronization of service common specs."""
    normalized_service = _normalize_common_specs_service(service)
    user = _sync_request_user(user)
    if not isinstance(idempotency_key, str):
        idempotency_key = None
    result = sync_task_manager.start(
        f"common_specs:{normalized_service}",
        lambda svc=normalized_service: _run_common_specs_sync(svc),
        owner_id=user.subject,
        issuer=user.issuer,
        tenant_id=user.tenant_id,
        is_admin=user.is_admin,
        idempotency_key=idempotency_key,
    )
    _write_audit(
        user,
        action="sync.common_specs.start",
        resource_type="sync_job",
        resource_id=result.get("task_id"),
        metadata={"service": normalized_service, "status": result.get("status")},
    )
    return _sync_task_response(result)


@app.get("/api/common-specs/sync/status", dependencies=[Depends(require_operator)])
def get_common_specs_sync_status(
    service: str = Query("live"),
    task_id: str | None = Query(default=None),
    user: CurrentUser = Depends(current_user),
):
    """Poll asynchronous common-specs sync task status."""
    normalized_service = _normalize_common_specs_service(service)
    user = _sync_request_user(user)
    if not isinstance(task_id, str):
        task_id = None
    try:
        status = sync_task_manager.get_status(
            f"common_specs:{normalized_service}",
            task_id,
            owner_id=user.subject,
            issuer=user.issuer,
            tenant_id=user.tenant_id,
            is_admin=user.is_admin,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    if task_id and status.get("task_id") is None:
        raise HTTPException(status_code=404, detail="公共规范同步任务不存在")
    return {"status": "success", "data": status}


from core.agent.file_parser import (
    MAX_OFFICE_ZIP_MEMBERS as MAX_SPREADSHEET_ZIP_MEMBERS,
    MAX_SPREADSHEET_EXPANDED_BYTES,
    validate_zip_archive,
)

MAX_BATCH_UPLOAD_BYTES = 10 * 1024 * 1024
MAX_BATCH_INPUT_BYTES = 32 * 1024 * 1024
MAX_SPREADSHEET_ROWS = 100_000
MAX_SPREADSHEET_COLUMNS = 200


def _validate_xlsx_archive(content: bytes) -> None:
    """Delegate Excel ZIP bomb validation to the shared core archive validator."""
    validate_zip_archive(
        content,
        max_expanded_bytes=MAX_SPREADSHEET_EXPANDED_BYTES,
        max_members=MAX_SPREADSHEET_ZIP_MEMBERS,
    )

def _spreadsheet_cell(value: Any) -> Any:
    """保留 Excel 已识别的数字和布尔值；其余类型仍按字符串传递。"""
    if value is None:
        return ""
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if value.is_integer() else value
    return str(value)


def _parse_batch_upload(filename: str, content: bytes) -> tuple[list[dict], str | None]:
    rows: list[dict] = []
    if filename.endswith(".xls"):
        return [], "不支持旧版 .xls 格式，请另存为 .xlsx 后重新上传"
    if filename.endswith(".xlsx"):
        try:
            _validate_xlsx_archive(content)
            wb = openpyxl.load_workbook(io.BytesIO(content), read_only=True)
            try:
                sheet = wb.active
                if sheet is None:
                    return [], "Excel 工作表为空"
                row_iter = sheet.iter_rows(values_only=True)
                header_row = next(row_iter, None)
                if not header_row:
                    return [], "Excel 文件为空"
                header = [str(c or "").strip() for c in header_row[:MAX_SPREADSHEET_COLUMNS]]
                for row_index, row in enumerate(row_iter, start=1):
                    if row_index > MAX_SPREADSHEET_ROWS:
                        return [], "Excel 行数超过限制"
                    if any(row):
                        rows.append({
                            header[index]: _spreadsheet_cell(value)
                            for index, value in enumerate(row[:MAX_SPREADSHEET_COLUMNS])
                            if index < len(header) and header[index]
                        })
            finally:
                wb.close()
        except (OSError, ValueError, zipfile.BadZipFile, KeyError) as exc:
            return [], str(exc)
    elif filename.endswith(".csv"):
        text = content.decode("utf-8-sig", errors="ignore")
        reader = csv.DictReader(io.StringIO(text), restval="")
        for row_index, row in enumerate(reader, start=1):
            if row_index > MAX_SPREADSHEET_ROWS:
                return [], "CSV 行数超过限制"
            rows.append({
                str(k).strip(): ("" if v is None else str(v).strip())
                for k, v in row.items()
                if k is not None and str(k).strip()
            })
    elif filename.endswith(".json"):
        try:
            data = json.loads(content.decode("utf-8", errors="ignore"))
        except json.JSONDecodeError as exc:
            return [], f"JSON 格式无效: {exc.msg}"
        if not isinstance(data, list):
            return [], "JSON 必须为对象数组格式"
        if len(data) > MAX_SPREADSHEET_ROWS:
            return [], "JSON 行数超过限制"
        if not all(isinstance(row, dict) for row in data):
            return [], "JSON 必须为对象数组，每个元素必须为 JSON 对象"
        rows = data
    else:
        return [], "仅支持 .xlsx, .csv, .json 格式文件"
    return rows, None


# ---------------- 批处理任务 ----------------
@app.post("/api/batch/upload", dependencies=[Depends(require_operator)])
async def upload_batch_file(file: UploadFile = File(...)):
    raw_filename = file.filename or ""
    filename = raw_filename.lower()
    if not filename:
        raise HTTPException(status_code=400, detail="上传文件名不能为空")
    raw_content = await file.read(MAX_BATCH_UPLOAD_BYTES + 1)
    if len(raw_content) > MAX_BATCH_UPLOAD_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"批处理文件超过 {MAX_BATCH_UPLOAD_BYTES // (1024 * 1024)} MiB 限制",
        )
    rows, error_message = await run_in_threadpool(_parse_batch_upload, filename, raw_content)
    if error_message:
        return {"status": "fail", "message": error_message}

    return {
        "status": "success",
        "filename": raw_filename,
        "total_rows": len(rows),
        "columns": list(rows[0].keys()) if rows else [],
        "preview": rows[:10],
        "rows": rows
    }


@app.get("/api/batch/presets")
def get_batch_presets(service: str | None = None):
    """获取常用运维场景预设清单，支持按 service 过滤"""
    from core.batch_presets import BATCH_PRESETS
    if service:
        filtered = [p for p in BATCH_PRESETS if p.get("service_type", "im") == service]
        return {"status": "success", "data": filtered}
    return {"status": "success", "data": BATCH_PRESETS}


@app.get("/api/batch/presets/{preset_id}/csv")
def download_preset_csv(preset_id: str):
    """直接下载该预设的标准 CSV 模板（含 UTF-8 BOM，Excel 双击无乱码）"""
    from core.batch_presets import BATCH_PRESETS
    preset = next((p for p in BATCH_PRESETS if p["id"] == preset_id), None)
    if not preset:
        raise HTTPException(status_code=404, detail="预设模版未找到")

    output = io.StringIO()
    output.write('\ufeff')
    writer = csv.DictWriter(output, fieldnames=preset["columns"])
    writer.writeheader()
    for row in preset["sample_rows"]:
        writer.writerow({col: row.get(col, "") for col in preset["columns"]})

    csv_data = output.getvalue()
    return Response(
        content=csv_data.encode("utf-8"),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{preset["filename"]}"'}
    )


@app.get("/api/batch/guidance/{api_id}")
def get_batch_guidance_api(api_id: str):
    """获取指定 API 的批量调用安全建议、QPS 限速规则与风控提示"""
    from core.batch_presets import get_api_batch_guidance
    data = get_api_batch_guidance(api_id)
    return {"status": "success", "data": data}


class CreateBatchRequest(BaseModel):
    api_id: str
    # Keep task/result persistence and CSV exports bounded even when callers
    # bypass the spreadsheet upload endpoint and submit JSON directly.
    items: list[dict] = Field(..., max_length=MAX_SPREADSHEET_ROWS)
    delay_sec: float | None = 0.05
    dry_run: bool | None = False
    confirm_high_risk: bool = False
    approved_high_risk_paths: list[str] = Field(default_factory=list)

    @field_validator("delay_sec", mode="before")
    @classmethod
    def validate_delay(cls, value):
        if value is None:
            return None
        return validate_delay_sec(value)

    @model_validator(mode="after")
    def bound_input_size(self):
        total = 0
        for item in self.items:
            total += len(json.dumps(item, ensure_ascii=False, separators=(",", ":"), default=str).encode("utf-8"))
            if total > MAX_BATCH_INPUT_BYTES:
                raise ValueError("批处理请求体超过 32 MiB 安全上限")
        return self


@app.post("/api/batch/create", dependencies=[Depends(require_operator)])
def create_batch_task(
    req: CreateBatchRequest,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    user: CurrentUser = Depends(current_user),
):
    if not req.items:
        raise HTTPException(status_code=400, detail="任务列表不能为空")
    delay_sec = req.delay_sec if req.delay_sec is not None else 0.05
    api_meta = registry.get_api(req.api_id)
    if not api_meta:
        _write_audit(
            user,
            action="batch.create",
            resource_type="batch_task",
            outcome="REJECTED",
            metadata={"api_id": req.api_id, "reason": "api_not_registered"},
        )
        raise HTTPException(status_code=404, detail=f"API {req.api_id} 未注册")
    if not req.dry_run and is_high_risk_api(req.api_id, api_meta, keywords=get_configured_high_risk_keywords()):
        approved = {
            str(path).strip().lower()
            for path in req.approved_high_risk_paths
            if str(path).strip()
        }
        if not req.confirm_high_risk or not (approved & matching_confirmation_paths(req.api_id, api_meta)):
            _write_audit(
                user,
                action="batch.high_risk_confirmation",
                resource_type="api",
                resource_id=req.api_id,
                outcome="REJECTED",
                metadata={
                    "item_count": len(req.items),
                    "dry_run": bool(req.dry_run),
                    "reason": "confirmation_missing_or_mismatched",
                },
            )
            raise HTTPException(
                status_code=428,
                detail="批量高危接口需要显式二次确认：confirm_high_risk=true 且 approved_high_risk_paths 包含该接口的 canonical ID 或 command",
            )
    from core.batch_presets import get_api_batch_guidance
    min_delay = float(get_api_batch_guidance(req.api_id).get("min_delay") or 0.0)
    if delay_sec < min_delay:
        raise HTTPException(status_code=422, detail=f"该接口最小执行间隔为 {min_delay:g} 秒")
    allow_high_risk = bool(req.confirm_high_risk and not req.dry_run)
    request_fingerprint = batch_request_fingerprint(
        req.api_id,
        req.items,
        delay_sec,
        bool(req.dry_run),
        allow_high_risk,
        approved_high_risk_paths=req.approved_high_risk_paths,
    )
    try:
        task = task_runner.create_task(
            req.api_id,
            req.items,
            delay_sec=delay_sec,
            dry_run=bool(req.dry_run),
            owner_id=user.subject,
            issuer=user.issuer,
            tenant_id=user.tenant_id,
            allow_high_risk=allow_high_risk,
            idempotency_key=idempotency_key,
            request_fingerprint=request_fingerprint,
        )
        # A same-key retry may be recovering a RESERVED task left by a worker
        # crash before its first thread was started.  Let the runner claim
        # that durable reservation atomically; active/terminal replays remain
        # no-ops.
        if not task_runner.start_task(task.task_id, recover_reserved=True):
            raise HTTPException(status_code=409, detail="批处理任务已启动或已终止")
    except IdempotencyConflict as exc:
        _write_audit(
            user,
            action="batch.idempotency_conflict",
            resource_type="batch_task",
            outcome="REJECTED",
            metadata={"api_id": req.api_id, "reason": "request_fingerprint_mismatch"},
        )
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except InvalidIdempotencyKey as exc:
        _write_audit(
            user,
            action="batch.create",
            resource_type="batch_task",
            outcome="REJECTED",
            metadata={"api_id": req.api_id, "reason": "invalid_idempotency_key"},
        )
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except ValueError as exc:
        _write_audit(
            user,
            action="batch.create",
            resource_type="batch_task",
            outcome="REJECTED",
            metadata={"api_id": req.api_id, "reason": str(exc)[:256]},
        )
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    except (sqlite3.Error, OSError) as exc:
        _write_audit(
            user,
            action="batch.create",
            resource_type="batch_task",
            outcome="FAILED",
            metadata={
                "api_id": req.api_id,
                "reason": "local_persistence_unavailable",
                "error_type": type(exc).__name__,
            },
        )
        raise HTTPException(
            status_code=503,
            detail="本地任务持久化暂不可用，请检查 SQLite 权限、磁盘空间和本地文件系统",
        ) from exc
    _write_audit(
        user,
        action="batch.create",
        resource_type="batch_task",
        resource_id=task.task_id,
        metadata={
            "api_id": task.api_id,
            "item_count": task.total,
            "dry_run": bool(req.dry_run),
            "idempotent_replay": bool(task.idempotent_replay),
            "high_risk_confirmed": bool(allow_high_risk),
        },
    )
    return {
        "status": "success",
        "task_id": task.task_id,
        "total": task.total,
        "api_id": task.api_id,
        "dry_run": req.dry_run or False,
        "idempotent_replay": bool(task.idempotent_replay),
    }


@app.get("/api/batch/{task_id}", dependencies=[Depends(require_batch_task)])
def get_batch_task_status(task_id: str):
    record = task_runner.get_task_record(task_id)
    if record is not None:
        return {
            "status": "success",
            "data": {
                "task_id": record["task_id"],
                "api_id": record["api_id"],
                "owner_id": record.get("owner_subject") or None,
                "status": record["status"],
                "current": int(record.get("current_index") or 0),
                "total": int(record.get("total") or 0),
                "success": int(record.get("success_count") or 0),
                "failed": int(record.get("failed_count") or 0),
                "error": record.get("error_message"),
                "created_at": record.get("created_at"),
                "started_at": record.get("started_at"),
                "finished_at": record.get("finished_at"),
                "updated_at": record.get("updated_at"),
            },
        }
    task = task_runner.get_task(task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="Task not found")
    return {
        "status": "success",
        "data": {
            "task_id": task.task_id,
            "api_id": task.api_id,
            "owner_id": task.owner_id,
            "status": task.status,
            "current": task.current,
            "total": task.total,
            "success": task.success,
            "failed": task.failed,
            "error": None,
            "created_at": task.start_time,
            "started_at": task.start_time,
            "finished_at": task.end_time,
            "updated_at": task.end_time or task.start_time,
        },
    }


@app.get("/api/batch/{task_id}/events", dependencies=[Depends(require_batch_task)])
def stream_batch_events(task_id: str):
    task = task_runner.get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")

    if getattr(task, "persistent", False):
        async def persistent_event_generator():
            last_sequence = -1
            terminal_status = {"COMPLETED", "CANCELLED", "FAILED", "UNKNOWN"}
            terminal_events = {"complete", "error"}
            while True:
                events = await run_in_threadpool(
                    task_runner.list_task_events,
                    task_id,
                    after_sequence=last_sequence,
                )
                if events:
                    for sequence, evt in events:
                        last_sequence = sequence
                        yield f"data: {json.dumps(evt, ensure_ascii=False)}\n\n"
                        if evt.get("type") in terminal_events:
                            return
                    if len(events) >= MAX_EVENTS_PER_TASK:
                        continue

                record = await run_in_threadpool(task_runner.get_task_record, task_id)
                if record is None:
                    return
                status_text = str(record.get("status") or "")
                if status_text in terminal_status:
                    # A terminal row without an event can happen if a worker
                    # died between the two commits. Drain any late event first,
                    # then synthesize one terminal frame so EventSource closes cleanly.
                    trailing = await run_in_threadpool(
                        task_runner.list_task_events,
                        task_id,
                        after_sequence=last_sequence,
                    )
                    if trailing:
                        continue
                    synthetic_event = (
                        {
                            "type": "error",
                            "data": {
                                "message": record.get("error_message") or "批量任务未能完成",
                                "status": status_text,
                            },
                            "timestamp": time.time(),
                        }
                        if status_text in {"FAILED", "UNKNOWN"}
                        else {
                            "type": "complete",
                            "data": {
                                "status": status_text,
                                "total": int(record.get("total") or 0),
                                "success": int(record.get("success_count") or 0),
                                "failed": int(record.get("failed_count") or 0),
                            },
                            "timestamp": time.time(),
                        }
                    )
                    yield f"data: {json.dumps(synthetic_event, ensure_ascii=False)}\n\n"
                    return
                if not events:
                    yield ": keep-alive\n\n"
                await anyio.sleep(1.0)

        return StreamingResponse(
            persistent_event_generator(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    sub_queue, history_events = task.register_subscriber()

    def event_generator():
        try:
            # 1. 先重放历史已发生事件，保证重连与刷新绝不丢失事件
            has_finished = False
            for evt in history_events:
                yield f"data: {json.dumps(evt, ensure_ascii=False)}\n\n"
                if evt.get("type") in ("complete", "error"):
                    has_finished = True
                    break
            if has_finished:
                return

            # 2. 持续等待新事件。终态不能截断队列里尚未发出的事件。
            terminal_status = {"COMPLETED", "CANCELLED", "FAILED", "UNKNOWN"}
            terminal_events = {"complete", "error"}
            while True:
                try:
                    evt = sub_queue.get(timeout=1.0)
                except queue.Empty:
                    if task.status not in terminal_status:
                        yield ": keep-alive\n\n"
                        continue
                    while True:
                        try:
                            evt = sub_queue.get_nowait()
                        except queue.Empty:
                            return
                        yield f"data: {json.dumps(evt, ensure_ascii=False)}\n\n"
                        if evt.get("type") in terminal_events:
                            return
                else:
                    yield f"data: {json.dumps(evt, ensure_ascii=False)}\n\n"
                    if evt.get("type") in terminal_events:
                        break
        finally:
            task.unregister_subscriber(sub_queue)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no"
        }
    )


@app.post("/api/batch/{task_id}/pause", dependencies=[Depends(require_batch_task)])
def pause_task(
    task_id: str,
    user: CurrentUser = Depends(current_user),
):
    task = task_runner.get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    if getattr(task, "persistent", False):
        record = task_runner.control_task(task_id, "pause")
        if record is None:
            raise HTTPException(status_code=404, detail="Task not found")
        _write_audit(
            user,
            action="batch.pause",
            resource_type="batch_task",
            resource_id=task_id,
            metadata={"task_status": record.get("status")},
        )
        return {"status": "success", "task_status": record["status"]}
    task.pause()
    _write_audit(
        user,
        action="batch.pause",
        resource_type="batch_task",
        resource_id=task_id,
        metadata={"task_status": task.status},
    )
    return {"status": "success", "task_status": task.status}


@app.post("/api/batch/{task_id}/resume", dependencies=[Depends(require_batch_task)])
def resume_task(
    task_id: str,
    user: CurrentUser = Depends(current_user),
):
    task = task_runner.get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    if getattr(task, "persistent", False):
        record = task_runner.control_task(task_id, "resume")
        if record is None:
            raise HTTPException(status_code=404, detail="Task not found")
        _write_audit(
            user,
            action="batch.resume",
            resource_type="batch_task",
            resource_id=task_id,
            metadata={"task_status": record.get("status")},
        )
        return {"status": "success", "task_status": record["status"]}
    task.resume()
    _write_audit(
        user,
        action="batch.resume",
        resource_type="batch_task",
        resource_id=task_id,
        metadata={"task_status": task.status},
    )
    return {"status": "success", "task_status": task.status}


@app.post("/api/batch/{task_id}/stop", dependencies=[Depends(require_batch_task)])
def stop_task(
    task_id: str,
    user: CurrentUser = Depends(current_user),
):
    task = task_runner.get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    if getattr(task, "persistent", False):
        record = task_runner.control_task(task_id, "stop")
        if record is None:
            raise HTTPException(status_code=404, detail="Task not found")
        _write_audit(
            user,
            action="batch.stop",
            resource_type="batch_task",
            resource_id=task_id,
            metadata={"task_status": record.get("status")},
        )
        return {"status": "success", "task_status": record["status"]}
    task.stop()
    _write_audit(
        user,
        action="batch.stop",
        resource_type="batch_task",
        resource_id=task_id,
        metadata={"task_status": task.status},
    )
    return {"status": "success", "task_status": task.status}


@app.get("/api/batch/{task_id}/export/csv", dependencies=[Depends(require_batch_task)])
def export_csv(task_id: str, only_failed: bool = False):
    task = task_runner.get_task(task_id)
    result_source = None
    result_count = 0
    consistency = task_result_consistency(task_id)
    if consistency["indexed_count"] and not consistency["file_exists"]:
        raise HTTPException(
            status_code=409,
            detail="批处理结果文件已丢失，数据库索引仍存在，拒绝伪造空结果",
        )
    if not consistency["consistent"]:
        raise HTTPException(
            status_code=409,
            detail="批处理结果文件与数据库索引不一致，请先执行恢复或人工核对",
        )
    if os.path.isfile(task_results_path(task_id)):
        result_source = lambda: iter_task_results(task_id)
        result_count = count_task_results(task_id)
    elif task and task.results:
        result_source = lambda: iter(task.results)
        result_count = len(task.results)
    else:
        # 尝试从 history 中查询
        history = load_history()
        match = next((h for h in history if h.get("task_id") == task_id), None)
        if not match:
            raise HTTPException(status_code=404, detail="Task results not found")
        path = match.get("results_path")
        if path and os.path.isfile(path):
            result_source = lambda: iter_task_results(task_id)
            result_count = int(match.get("result_count") or count_task_results(task_id))
        elif match.get("results"):
            result_source = lambda: iter(match["results"])
            result_count = len(match["results"])
        else:
            raise HTTPException(status_code=404, detail="Task results not found")

    if result_count > MAX_SPREADSHEET_ROWS:
        raise HTTPException(
            status_code=413,
            detail=f"批处理导出行数超过 {MAX_SPREADSHEET_ROWS} 条安全上限",
        )

    def include_result(row: dict) -> bool:
        return not only_failed or row.get("_status") != "OK" or row.get("_err_code") != 0

    filename_suffix = "failed_items" if only_failed else "results"

    def csv_stream():
        # Keep only one encoded CSV row in memory at a time.  The task/history
        # result list is already materialized by the batch runner, but this
        # avoids a second full-size output copy for the HTTP response.
        yield b"\xef\xbb\xbf"
        if result_count == 0:
            return
        original_fields = []
        seen_fields = set()
        has_rows = False
        for row in result_source():
            if include_result(row):
                has_rows = True
                for key in row:
                    if key not in seen_fields:
                        seen_fields.add(key)
                        original_fields.append(key)
        if not has_rows:
            return
        field_map = [(field, _safe_csv_cell(str(field))) for field in original_fields]
        fieldnames = [safe for _, safe in field_map]
        class _CSVRowSink:
            def __init__(self):
                self.parts: list[str] = []

            def write(self, value: str) -> int:
                self.parts.append(value)
                return len(value)

            def reset(self) -> None:
                self.parts.clear()

            def to_bytes(self) -> bytes:
                return "".join(self.parts).encode("utf-8")

        output = _CSVRowSink()
        writer = csv.DictWriter(output, fieldnames=fieldnames, extrasaction="ignore")

        writer.writeheader()
        yield output.to_bytes()
        for row in result_source():
            if not include_result(row):
                continue
            output.reset()
            writer.writerow(
                {
                    safe_field: _safe_csv_cell(row.get(original_field, ""))
                    for original_field, safe_field in field_map
                }
            )
            yield output.to_bytes()

    return StreamingResponse(
        csv_stream(),
        media_type="text/csv",
        headers={"Content-Disposition": f"attachment; filename=batch_{task_id}_{filename_suffix}.csv"}
    )


# ---------------- 历史归档 ----------------
@app.get("/api/history", dependencies=[Depends(require_operator)])
def get_history_list(user: CurrentUser = Depends(current_user)):
    try:
        all_history = load_history(
            issuer=user.issuer,
            tenant_id=user.tenant_id,
            owner_subject=None if user.is_admin else user.subject,
            include_all=user.is_admin,
        )
    except TypeError:
        all_history = load_history()
    scoped_history = [
        item
        for item in all_history
        if str(item.get("issuer") or "") == user.issuer
        and str(item.get("tenant_id") or "") == user.tenant_id
    ]
    history = (
        scoped_history
        if user.is_admin
        else [
            item
            for item in scoped_history
            if item.get("owner_id") == user.subject
        ]
    )
    # 列表仅返回摘要，不带 results 大数据
    summary_list = []
    for h in history:
        item = dict(h)
        if "results" in item:
            item["result_count"] = len(item["results"])
            del item["results"]
        elif item.get("results_path"):
            item.setdefault("result_count", count_task_results(str(item["task_id"])))
        # The storage path is an internal implementation detail and must not
        # be exposed to operators through the history API.
        item.pop("results_path", None)
        summary_list.append(item)
    return {"status": "success", "data": summary_list}


@app.get("/api/history/{task_id}", dependencies=[Depends(require_batch_task)])
def get_history_detail(
    task_id: str,
    offset: int = Query(default=0, ge=0, description="结果行起始偏移"),
    limit: int = Query(default=1000, ge=1, le=5000, description="单页结果行数"),
):
    match = None
    record = task_runner.get_task_record(task_id)
    if record is not None:
        match = {
            "task_id": record["task_id"],
            "api_id": record["api_id"],
            "owner_id": record.get("owner_subject") or None,
            "status": record["status"],
            "total": int(record.get("total") or 0),
            "success": int(record.get("success_count") or 0),
            "failed": int(record.get("failed_count") or 0),
            "result_count": int(record.get("success_count") or 0)
            + int(record.get("failed_count") or 0),
            "results_path": record.get("result_location"),
        }
    else:
        history = load_history()
        match = next((h for h in history if h.get("task_id") == task_id), None)
    if not match:
        raise HTTPException(status_code=404, detail="History record not found")
    # Keep the file backed format for now, but do not send an entire large
    # result array in one response.  Clients can request subsequent pages with
    # offset/limit; the default still covers ordinary task history usage.
    data = dict(match)
    results = match.get("results")
    results_path = match.get("results_path")
    consistency = task_result_consistency(task_id)
    if consistency["indexed_count"] and not consistency["file_exists"]:
        raise HTTPException(
            status_code=409,
            detail="批处理结果文件已丢失，数据库索引仍存在，拒绝伪造空结果",
        )
    if not consistency["consistent"]:
        raise HTTPException(
            status_code=409,
            detail="批处理结果文件与数据库索引不一致，请先执行恢复或人工核对",
        )
    if results_path and os.path.isfile(results_path):
        total = int(match.get("result_count") or count_task_results(task_id))
        page = list(iter_task_results(task_id, offset=offset, limit=limit))
        data["results"] = page
        data["result_offset"] = offset
        data["result_limit"] = limit
        data["result_total"] = total
        data["result_has_more"] = offset + len(page) < total
    elif isinstance(results, list):
        total = len(results)
        page = results[offset:offset + limit]
        data["results"] = page
        data["result_offset"] = offset
        data["result_limit"] = limit
        data["result_total"] = total
        data["result_has_more"] = offset + len(page) < total
    data.pop("results_path", None)
    return {"status": "success", "data": data}


class BatchDeleteHistoryRequest(BaseModel):
    task_ids: list[str] = Field(..., min_length=1, max_length=100)


@app.post("/api/history/batch-delete")
def batch_delete_history(
    req: BatchDeleteHistoryRequest,
    user: CurrentUser = Depends(require_operator),
):
    requested = list(dict.fromkeys(str(tid).strip() for tid in req.task_ids if str(tid).strip()))
    history_items = {
        str(item.get("task_id")): item
        for item in load_history(issuer=user.issuer, tenant_id=user.tenant_id)
        if item.get("task_id")
    }
    deleted_ids: list[str] = []
    skipped_active_ids: list[str] = []
    not_found_ids: list[str] = []

    for tid in requested:
        task = task_runner.tasks.get(tid)
        record = None if task is not None else task_runner.get_task_record(tid)
        if task is None and record is None:
            task = task_runner.get_task(tid)
        history_match = history_items.get(tid) if (task is None and record is None) else None

        if task is None and record is None and history_match is None:
            not_found_ids.append(tid)
            continue

        if task is not None:
            record_issuer = str(getattr(task, "issuer", "") or "")
            record_tenant = str(getattr(task, "tenant_id", "") or "")
            owner_id = getattr(task, "owner_id", None)
        elif record is not None:
            record_issuer = str(record.get("issuer") or "")
            record_tenant = str(record.get("tenant_id") or "")
            owner_id = record.get("owner_subject") or None
        else:
            record_issuer = str((history_match or {}).get("issuer") or "")
            record_tenant = str((history_match or {}).get("tenant_id") or "")
            owner_id = (history_match or {}).get("owner_id")

        if record_issuer != user.issuer or record_tenant != user.tenant_id:
            not_found_ids.append(tid)
            continue
        if not user.is_admin and (not owner_id or owner_id != user.subject):
            not_found_ids.append(tid)
            continue

        durable_record = record if record is not None else task_runner.get_task_record(tid)
        if durable_record is not None and str(durable_record.get("status")) not in {
            "COMPLETED",
            "FAILED",
            "CANCELLED",
        }:
            skipped_active_ids.append(tid)
            continue
        if task is not None and str(getattr(task, "status", "")) not in {
            "COMPLETED",
            "FAILED",
            "CANCELLED",
        }:
            skipped_active_ids.append(tid)
            continue

        if delete_history_item(tid):
            deleted_ids.append(tid)
        else:
            not_found_ids.append(tid)

    _write_audit(
        user,
        action="history.batch_delete",
        resource_type="batch_history",
        metadata={
            "requested_count": len(requested),
            "deleted_count": len(deleted_ids),
            "skipped_active_count": len(skipped_active_ids),
        },
    )
    return {
        "status": "success",
        "deleted_ids": deleted_ids,
        "deleted_count": len(deleted_ids),
        "skipped_active_ids": skipped_active_ids,
        "not_found_ids": not_found_ids,
    }


@app.delete("/api/history/{task_id}", dependencies=[Depends(require_batch_task)])
def delete_single_history(
    task_id: str,
    user: CurrentUser = Depends(current_user),
):
    durable_record = task_runner.get_task_record(task_id)
    if durable_record is not None and str(durable_record.get("status")) not in {
        "COMPLETED",
        "FAILED",
        "CANCELLED",
    }:
        raise HTTPException(
            status_code=409,
            detail="运行中、暂停中或结果未知的任务不能删除，请先终止并完成核对",
        )
    success = delete_history_item(task_id)
    if not success:
        raise HTTPException(status_code=404, detail="History record not found")
    _write_audit(
        user,
        action="history.delete",
        resource_type="batch_task",
        resource_id=task_id,
    )
    return {"status": "success", "message": f"Task {task_id} deleted"}


@app.delete("/api/history", dependencies=[Depends(require_admin)])
def delete_all_history(user: CurrentUser = Depends(current_user)):
    if not clear_history(issuer=user.issuer, tenant_id=user.tenant_id):
        raise HTTPException(status_code=503, detail="历史清理暂时失败，请稍后重试")
    _write_audit(
        user,
        action="history.clear",
        resource_type="batch_history",
    )
    return {
        "status": "success",
        "message": "已清理终态历史记录，运行中、暂停中和结果未知的任务已保留",
    }


if __name__ == "__main__":
    import uvicorn

    # ``AuthSettings`` is initialized when this module is imported, before
    # uvicorn starts the server.  A direct local ``python3 app.py`` launch
    # therefore needs an explicit development opt-in before reloading the
    # settings.
    set_default_env("APP_ENV", "development")
    set_default_env("AUTH_ENABLED", "false")
    reload_auth_settings()

    host = get_env("HOST", default="127.0.0.1") or "127.0.0.1"
    port = int(get_env("PORT", default="8000") or "8000")

    print("\n" + "=" * 60)
    print("🚀 TC Studio (Nova) - 腾讯云多业务云架构控制台启动中...")
    print(f"👉 请在浏览器打开: http://{host}:{port}")
    print("=" * 60 + "\n")
    uvicorn.run("app:app", host=host, port=port, reload=True)
