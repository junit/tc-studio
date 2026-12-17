"""Personal extensions and administrator templates, separated from BOT definitions."""

from __future__ import annotations

from contextlib import contextmanager
import io
import hashlib
import json
import os
import secrets
import sqlite3
import zipfile
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import RedirectResponse, Response
from fastapi.routing import APIRoute
from starlette.concurrency import run_in_threadpool
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from core.auth import CurrentUser, current_user, require_admin, require_operator
from core.agent.bot_manager import bot_manager
from core.extensions.bundles import MAX_ARCHIVE, MAX_EXPANDED, MAX_MEMBER, MAX_MEMBERS
from core.extensions.admission import McpBusy
from core.extensions.maintenance import collect_blobs
from core.extensions.inputs import McpInputs
from core.extensions.observation_store import McpActivities, McpObservations
from core.extensions.mcp_runtime import UpstreamError, definition_digest
from core.extensions.quotas import ExtensionQuotaExceeded
from core.extensions.oauth import AuthorizationRequired, complete_authorization
from core.extensions.config import OAUTH_TYPES
from core.extensions.machine_auth import validate_private_key
from core.extensions.revocation import OAuthRevocations
from core.extensions.secrets import (
    SecretConfigurationError,
    SecretVault,
    validate_credential_entry,
)
from core.extensions.service import ExtensionService
from core.extensions.stdio import StdioTemplate, StdioUnavailable, resolve_stdio
from core.extensions.build_specs import BuildRequest, available as package_builds_available
from core.extensions.builds import PackageBuilds
from core.extensions.store import ExtensionConflict, ExtensionNotFound, ExtensionPermissionError
from core.extensions.sources import SkillSource, parse_source, fetch_source, token_headers
from core.extensions.source_access import source_snapshot
from core.extensions.marketplace import AddMcp, MarketNetworkError, ResolveSkill, discovery_slot, search_skills, search_mcp, resolve_skill, resolve_mcp
from core.extensions.market_install import add_mcp, decorate_mcp, install_known_skill, skill_states
from core.extensions.script_runtime import runtime_catalog
from core.extensions.work_limits import work_slot
from core.extensions.skill_review import check_validation_capability, script_skill_diff, script_skill_target, skill_package_target, review_identity
from core.extensions.validations import SkillValidations

class ExtensionRequest(Request):
    async def body(self) -> bytes:
        # FastAPI reads JSON before Pydantic validation and dependencies. Bound
        # this allocation before decoding, including requests without a length.
        if not hasattr(self, "_body"):
            body = bytearray()
            async for chunk in self.stream():
                if len(body) + len(chunk) > 2 * 1024 * 1024:
                    raise HTTPException(413, detail="扩展 JSON 请求超过 2 MiB 上限", headers={"Cache-Control": "no-store"})
                body.extend(chunk)
            self._body = bytes(body)
        return self._body


class ExtensionRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def bounded(request: Request):
            return await handler(ExtensionRequest(request.scope, request.receive))

        return bounded


async def request_network_context():
    from core.network_settings import network_context
    from core.runtime_context import runtime_auth_scope
    with network_context(runtime_auth_scope.get(), bot_manager.database_path):
        yield


router = APIRouter(prefix="/api/extensions", tags=["extensions"], route_class=ExtensionRoute,
                   dependencies=[Depends(request_network_context)])


def service() -> ExtensionService:
    # Dependency construction runs before route bodies enter errors(). Storage
    # exhaustion must have the same bounded 503 contract at this boundary.
    with errors():
        return ExtensionService.for_manager(bot_manager)


@router.get("/runtimes")
def skill_runtimes(response: Response, user: CurrentUser = Depends(current_user)):
    with errors():
        response.headers["Cache-Control"] = "no-store"
        return runtime_catalog()


@contextmanager
def errors():
    try:
        yield
    except AuthorizationRequired as exc:
        raise HTTPException(428, detail={"code": "authorization_required", "message": str(exc)}) from None
    except ExtensionNotFound as exc:
        raise HTTPException(404, detail=str(exc)) from None
    except ExtensionPermissionError as exc:
        raise HTTPException(403, detail=str(exc)) from None
    except ExtensionQuotaExceeded as exc:
        raise HTTPException(413, detail=str(exc)) from None
    except McpBusy as exc:
        raise HTTPException(exc.status_code, detail={"code": exc.code, "message": str(exc), "retry_after": exc.retry_after},
                            headers={"Retry-After": str(exc.retry_after), "Cache-Control": "no-store"}) from None
    except ExtensionConflict as exc:
        raise HTTPException(409, detail=str(exc)) from None
    except sqlite3.IntegrityError:
        raise HTTPException(409, detail="扩展或安装状态已变更，或存在同名资源；请重新载入") from None
    except sqlite3.OperationalError:
        raise HTTPException(503, detail="扩展存储暂不可用，请稍后重试") from None
    except OSError:
        raise HTTPException(503, detail="扩展文件存储暂不可用，请稍后重试") from None
    except SecretConfigurationError as exc:
        raise HTTPException(503, detail=str(exc)) from None
    except StdioUnavailable as exc:
        detail = {"code": exc.code, "message": str(exc)}
        if exc.recovery_id:
            detail["recovery_id"] = exc.recovery_id
        raise HTTPException(503, detail=detail, headers={"Cache-Control": "no-store"}) from None
    except MarketNetworkError as exc:
        raise HTTPException(502, detail={"code": exc.code, "message": str(exc), "origin": exc.origin},
                            headers={"Cache-Control": "no-store"}) from None
    except UpstreamError as exc:
        raise HTTPException(502, detail=str(exc)) from None
    except ValidationError as exc:
        messages = []
        for error in exc.errors(include_url=False, include_input=False, include_context=False)[:8]:
            field = ".".join(str(part) for part in error["loc"])
            message = error["msg"].removeprefix("Value error, ")
            messages.append(f"{field}: {message}" if field else message)
        raise HTTPException(422, detail="；".join(messages)) from None
    except ValueError as exc:
        messages = {"invalid_validation_cases": "验证用例必须为 1–5 个对象，包含唯一名称、对象入参和有限 JSON 预期值；每例最多 32 KiB、总计 128 KiB"}
        raise HTTPException(422, detail=messages.get(str(exc), str(exc))) from None


class Payload(BaseModel):
    model_config = ConfigDict(extra="forbid")


class McpPayload(Payload):
    name: str = Field(min_length=1, max_length=128)
    config: dict[str, Any]
    visibility: Literal["personal", "shared"] = "personal"
    enabled: bool = True
    expected_version: int | None = Field(default=None, ge=1)


class CollectionPayload(Payload):
    dry_run: bool = True
    grace_hours: int | None = Field(default=None, ge=1, le=8760)
    limit: int = Field(default=100, ge=1, le=1000)


@router.post("/maintenance/collect")
def collect_skill_blobs(payload: CollectionPayload, user: CurrentUser = Depends(current_user),
                        extensions: ExtensionService = Depends(service)):
    with errors():
        if not user.is_admin:
            raise ExtensionPermissionError("只有管理员可以检查或回收技能包文件")
        return collect_blobs(extensions.store, extensions.blobs, **payload.model_dump())


class VersionPayload(Payload):
    version_id: str = Field(min_length=1, max_length=64)
    expected_generation: int = Field(ge=0)
    enabled: bool = True


class CredentialsPayload(Payload):
    values: dict[str, str | None]
    expected_version: int = Field(ge=1)


class BindingsPayload(Payload):
    asset_ids: list[str] = Field(max_length=100)


class PolicyPayload(Payload):
    schema_digest: str = Field(pattern="^[0-9a-f]{64}$")
    enabled: bool
    require_approval: bool = True
    risk: Literal["read", "write", "destructive"] = "write"


class McpSetupPayload(Payload):
    expected_version: int = Field(ge=1, strict=True)
    tools: dict[str, PolicyPayload] = Field(max_length=512)
    bot_id: str | None = Field(default=None, min_length=1, max_length=128)


class CallPayload(Payload):
    arguments: dict[str, Any] = Field(default_factory=dict)
    schema_digest: str = Field(pattern="^[0-9a-f]{64}$")
    # A manual action confirms exactly this request, never future calls.
    confirm: bool = False
    input_run_id: str | None = Field(default=None, min_length=1, max_length=256)


class BotToolScopePayload(Payload):
    expected_generation: int = Field(ge=0, strict=True)
    expected_version: int = Field(ge=1, strict=True)
    mode: Literal["connection", "selected"]
    tools: dict[str, str] = Field(default_factory=dict, max_length=512)


@router.get("/bots/{bot_id}/mcp/{asset_id}/tools")
def get_bot_tool_scope(bot_id: str, asset_id: str, response: Response, user: CurrentUser = Depends(current_user),
                       extensions: ExtensionService = Depends(service)):
    require_bot(bot_id, user)
    with errors():
        from core.extensions.bot_tool_scopes import BotToolScopes
        response.headers["Cache-Control"] = "no-store"
        return BotToolScopes(extensions.store).get(user.auth_scope, bot_id, asset_id)


@router.put("/bots/{bot_id}/mcp/{asset_id}/tools")
def save_bot_tool_scope(bot_id: str, asset_id: str, payload: BotToolScopePayload, user: CurrentUser = Depends(require_operator),
                        extensions: ExtensionService = Depends(service)):
    require_bot(bot_id, user)
    with errors():
        from core.extensions.bot_tool_scopes import BotToolScopes
        return BotToolScopes(extensions.store).save(user.auth_scope, bot_id, asset_id, **payload.model_dump())


def require_bot(bot_id: str, user: CurrentUser, *, edit: bool = False):
    bot = bot_manager.get_bot(bot_id)
    if not bot or not bot_manager.can_access_bot(bot, user_id=user.subject, issuer=user.issuer, tenant_id=user.tenant_id, is_admin=user.is_admin):
        raise HTTPException(404, detail="BOT 不存在或无权访问")
    if edit and not bot_manager.can_edit_bot_definition(bot, user_id=user.subject, issuer=user.issuer, tenant_id=user.tenant_id, is_admin=user.is_admin):
        raise HTTPException(403, detail="无权修改此 BOT 的公共配置")
    return bot


def mcp_usage_access(user: CurrentUser):
    from core.agent.capabilities import load_capability_snapshot
    if not user.is_operator:
        return {"allowed": False, "reason": "当前账户没有外部工具调用权限，请联系管理员授权。"}
    if not load_capability_snapshot(bot_manager).enabled("mcp", "agent"):
        return {"allowed": False, "reason": "管理员已关闭 MCP 连接能力，请在模型与能力配置中启用。"}
    return {"allowed": True, "reason": ""}


def require_mcp_enabled(user: CurrentUser = Depends(require_operator)) -> CurrentUser:
    access = mcp_usage_access(user)
    if not access["allowed"]:
        raise HTTPException(403, detail=access["reason"])
    return user


@router.get("")
def list_extensions(response: Response, user: CurrentUser = Depends(current_user), extensions: ExtensionService = Depends(service)):
    with errors():
        response.headers["Cache-Control"] = "no-store"
        return {"assets": extensions.public_assets(user.auth_scope),
                "secrets_available": extensions.vault is not None, "can_manage_templates": user.is_admin,
                "mcp_access": mcp_usage_access(user)}


@router.get("/storage")
def extension_storage(response: Response, user: CurrentUser = Depends(current_user), extensions: ExtensionService = Depends(service)):
    with errors():
        response.headers["Cache-Control"] = "no-store"
        extensions.package_accounting.ensure_accounted()
        return extensions.store.storage_usage(user.auth_scope, admin=user.is_admin)


@router.get("/history")
def extension_history(response: Response, limit: int = Query(default=25, ge=1, le=50), cursor: str | None = Query(default=None, max_length=256),
                      family: Literal["skill_package", "mcp"] | None = None,
                      user: CurrentUser = Depends(current_user), extensions: ExtensionService = Depends(service)):
    with errors():
        response.headers["Cache-Control"] = "no-store"
        return extensions.store.list_history(user.auth_scope, limit=limit, cursor=cursor, family=family)


@router.get("/jobs")
def list_extension_jobs(response: Response, limit: int = Query(default=25, ge=1, le=50), cursor: str | None = Query(default=None, max_length=256),
                        active_only: bool = False,
                        user: CurrentUser = Depends(current_user), extensions: ExtensionService = Depends(service)):
    with errors():
        response.headers["Cache-Control"] = "no-store"
        return extensions.store.list_jobs(user.auth_scope, limit=limit, cursor=cursor, active_only=active_only)


@router.post("/mcp")
def create_mcp(payload: McpPayload, user: CurrentUser = Depends(current_user), extensions: ExtensionService = Depends(service)):
    with errors():
        return extensions.save_mcp(user.auth_scope, **payload.model_dump(), admin=user.is_admin)


@router.get("/mcp/installations")
def package_installations(response: Response, user: CurrentUser = Depends(current_user), extensions: ExtensionService = Depends(service)):
    with errors():
        response.headers["Cache-Control"] = "no-store"
        return {"items": PackageBuilds(extensions.store).list(user.auth_scope), "enabled": package_builds_available()}


@router.post("/mcp/installations", status_code=202)
def install_package(payload: BuildRequest, response: Response, user: CurrentUser = Depends(require_mcp_enabled), extensions: ExtensionService = Depends(service)):
    with errors():
        response.headers["Cache-Control"] = "no-store"
        return {"installation": PackageBuilds(extensions.store).submit(user.auth_scope, payload)}


class ImportPreviewPayload(Payload):
    document: dict[str, Any]


class ImportConnectionPayload(Payload):
    name: str = Field(min_length=1, max_length=128)
    definition: dict[str, Any]


@router.post("/mcp/import/preview")
def preview_mcp_import(payload: ImportPreviewPayload, response: Response, user: CurrentUser = Depends(current_user)):
    with errors():
        from core.extensions.config_import import preview
        from core.extensions.store import encode
        encode(payload.document, limit=128 * 1024)
        response.headers["Cache-Control"] = "no-store"
        return {"entries": preview(payload.document)}


@router.post("/mcp/import", status_code=202)
def import_mcp_connection(payload: ImportConnectionPayload, response: Response, user: CurrentUser = Depends(require_mcp_enabled),
                          extensions: ExtensionService = Depends(service)):
    with errors():
        from core.extensions.config_import import submit
        from core.extensions.store import encode
        encode(payload.definition, limit=128 * 1024)
        response.headers["Cache-Control"] = "no-store"
        return submit(extensions, user.auth_scope, payload.name, payload.definition)


@router.get("/mcp/installations/{intent_id}")
def package_installation(intent_id: str, response: Response, user: CurrentUser = Depends(current_user), extensions: ExtensionService = Depends(service)):
    with errors():
        response.headers["Cache-Control"] = "no-store"
        return PackageBuilds(extensions.store).get(user.auth_scope, intent_id)


@router.post("/mcp/installations/{intent_id}/cancel")
def cancel_package_installation(intent_id: str, user: CurrentUser = Depends(require_operator), extensions: ExtensionService = Depends(service)):
    with errors():
        return PackageBuilds(extensions.store).cancel(user.auth_scope, intent_id)


@router.post("/mcp/installations/{intent_id}/retry", status_code=202)
def retry_package_installation(intent_id: str, user: CurrentUser = Depends(require_mcp_enabled), extensions: ExtensionService = Depends(service)):
    with errors():
        return PackageBuilds(extensions.store).retry(user.auth_scope, intent_id)


@router.put("/mcp/{asset_id}")
def update_mcp(asset_id: str, payload: McpPayload, user: CurrentUser = Depends(current_user), extensions: ExtensionService = Depends(service)):
    with errors():
        return extensions.save_mcp(user.auth_scope, asset_id=asset_id, **payload.model_dump(), admin=user.is_admin)


class PrepareRuntimePayload(BuildRequest):
    expected_version: int = Field(ge=1, strict=True)


class RuntimeActionPayload(Payload):
    expected_version: int = Field(ge=1, strict=True)


@router.get("/mcp/{asset_id}/runtime-versions")
def runtime_versions(asset_id: str, response: Response, user: CurrentUser = Depends(current_user), extensions: ExtensionService = Depends(service)):
    with errors():
        from core.extensions.runtime_versions import RuntimeVersions
        response.headers["Cache-Control"] = "no-store"
        return RuntimeVersions(extensions).list(user.auth_scope, asset_id)


@router.post("/mcp/{asset_id}/runtime-versions", status_code=202)
def prepare_runtime(asset_id: str, payload: PrepareRuntimePayload, user: CurrentUser = Depends(require_mcp_enabled), extensions: ExtensionService = Depends(service)):
    with errors():
        from core.extensions.runtime_versions import RuntimeVersions
        request = BuildRequest(name=payload.name, package=payload.package)
        return {"installation": RuntimeVersions(extensions).prepare(user.auth_scope, asset_id, request, payload.expected_version)}


@router.post("/mcp/{asset_id}/runtime-versions/{version_id}/validate")
async def validate_runtime(asset_id: str, version_id: str, payload: RuntimeActionPayload, user: CurrentUser = Depends(require_mcp_enabled), extensions: ExtensionService = Depends(service)):
    with errors():
        from core.extensions.runtime_versions import RuntimeVersions
        return await RuntimeVersions(extensions).validate(user.auth_scope, asset_id, version_id, payload.expected_version)


@router.post("/mcp/{asset_id}/runtime-versions/{version_id}/activate")
def activate_runtime(asset_id: str, version_id: str, payload: RuntimeActionPayload, user: CurrentUser = Depends(require_mcp_enabled), extensions: ExtensionService = Depends(service)):
    with errors():
        from core.extensions.runtime_versions import RuntimeVersions
        return RuntimeVersions(extensions).activate(user.auth_scope, asset_id, version_id, payload.expected_version)


@router.put("/mcp/{asset_id}/runtime-versions/{version_id}/credentials")
def candidate_runtime_credentials(asset_id: str, version_id: str, payload: CredentialsPayload, user: CurrentUser = Depends(require_operator), extensions: ExtensionService = Depends(service)):
    with errors():
        from core.extensions.runtime_versions import RuntimeVersions
        return RuntimeVersions(extensions).credentials(user.auth_scope, asset_id, version_id, payload.expected_version, payload.values)


@router.delete("/mcp/{asset_id}/runtime-versions/{version_id}")
def discard_runtime(asset_id: str, version_id: str, expected_version: int = Query(ge=1), user: CurrentUser = Depends(require_operator), extensions: ExtensionService = Depends(service)):
    with errors():
        from core.extensions.runtime_versions import RuntimeVersions
        RuntimeVersions(extensions).discard(user.auth_scope, asset_id, version_id, expected_version)
        return {"discarded": True}


class ClonePayload(Payload):
    name: str = Field(min_length=1, max_length=128)


@router.post("/mcp/{asset_id}/clone")
def clone_mcp(asset_id: str, payload: ClonePayload, user: CurrentUser = Depends(current_user), extensions: ExtensionService = Depends(service)):
    with errors():
        return extensions.clone_mcp(user.auth_scope, asset_id, name=payload.name)


@router.put("/mcp/{asset_id}/credentials")
def credentials(asset_id: str, payload: CredentialsPayload, user: CurrentUser = Depends(current_user), extensions: ExtensionService = Depends(service)):
    with errors():
        # Erasing already stored fields remains possible after their template
        # or declared header was removed; no stale name may be used to add data.
        if payload.values and all(value is None for value in payload.values.values()):
            metadata = SecretVault.metadata(extensions.store, user.auth_scope, asset_id)
            if set(payload.values) <= metadata.keys():
                if not extensions.vault:
                    raise SecretConfigurationError("请配置 TC_STUDIO_EXTENSION_MASTER_KEY 后管理个人凭据")
                updated = extensions.vault.put(user.auth_scope, asset_id, payload.values, expected_version=payload.expected_version)
                return extensions.public_asset(user.auth_scope, updated)
        asset, config = extensions.mcp.asset(user.auth_scope, asset_id)
        allowed = ({"token"} if config.auth_type == "bearer" else {"api_key"} if config.auth_type == "api-key"
                   else {"private_key"} if config.auth_type == "private-key-jwt"
                   else {"client_secret", "idp.client_secret", "idp.subject_token"} if config.auth_type == "enterprise"
                   else {"client_secret"} if config.auth_type in OAUTH_TYPES else set())
        if config.auth_type == "headers":
            allowed |= {"header." + name for name in config.secret_header_names}
        if config.transport == "stdio":
            runtime = resolve_stdio(extensions.store, user.auth_scope, config.stdio_template_id, config.build_artifact_id)
            allowed |= {"env." + name for name in runtime.secret_env_names}
        if not payload.values or set(payload.values) - allowed:
            raise ValueError("此连接不接受提交的凭据字段")
        for field, value in payload.values.items():
            if value is None:
                continue
            validate_credential_entry(field, value)
            if field.endswith("client_secret") and (not value or len(value.encode()) > 8192):
                raise ValueError("OAuth 客户端密钥必须为 1–8192 字节")
            if field == "idp.subject_token" and (not value or len(value.encode()) > 65536):
                raise ValueError("企业 subject token 必须为 1–65536 字节")
            if field == "private_key":
                validate_private_key(value, config.jwt_algorithm)
        if not extensions.vault:
            raise SecretConfigurationError("请配置 TC_STUDIO_EXTENSION_MASTER_KEY 后保存个人凭据")
        values = dict(payload.values)
        if config.auth_type in OAUTH_TYPES:
            # Bootstrap changes cannot reuse tokens issued to old credentials.
            values.update({"oauth.tokens": None, "oauth.client": None, "oauth.discovery": None})
        updated = extensions.vault.put(user.auth_scope, asset_id, values, expected_version=payload.expected_version)
        return extensions.public_asset(user.auth_scope, updated)


@router.get("/mcp/{asset_id}/capacity")
def mcp_capacity(asset_id: str, response: Response, user: CurrentUser = Depends(current_user),
                 extensions: ExtensionService = Depends(service)):
    response.headers["Cache-Control"] = "no-store"
    with errors():
        asset, config = extensions.mcp.asset(user.auth_scope, asset_id)
        if asset["visibility"] != "personal":
            raise ExtensionPermissionError("请先从共享模板创建个人连接")
        return extensions.mcp.admission.view(user.auth_scope, asset, config)


@router.post("/mcp/{asset_id}/test")
async def test_mcp(asset_id: str, user: CurrentUser = Depends(require_mcp_enabled), extensions: ExtensionService = Depends(service)):
    with errors():
        catalog = await extensions.mcp.discover(user.auth_scope, asset_id, persist=False)
        return {"connected": True, "protocol_version": catalog["protocol_version"], "tool_count": len(catalog["tools"])}


@router.get("/mcp/{asset_id}/catalog")
def get_catalog(asset_id: str, user: CurrentUser = Depends(current_user), extensions: ExtensionService = Depends(service)):
    with errors():
        snapshot = extensions.store.get_catalog(user.auth_scope, asset_id)
        if snapshot["catalog"]:
            policies = extensions.store.tool_policies(user.auth_scope, asset_id)
            for tool in snapshot["catalog"].get("tools", []):
                tool["schema_digest"] = definition_digest(tool)
                tool["policy"] = policies.get(tool["name"])
        return snapshot


@router.post("/mcp/{asset_id}/catalog/refresh")
async def refresh_catalog(asset_id: str, user: CurrentUser = Depends(require_mcp_enabled), extensions: ExtensionService = Depends(service)):
    with errors():
        await extensions.mcp.discover(user.auth_scope, asset_id)
        return get_catalog(asset_id, user, extensions)


class ObservationPayload(Payload):
    resource_uris: list[str] = Field(default_factory=list, max_length=8)


class StopObservationPayload(Payload):
    watch_id: str = Field(min_length=32, max_length=32, pattern=r"^[0-9a-f]{32}$")


@router.get("/mcp/{asset_id}/observation")
def observation_status(asset_id: str, user: CurrentUser = Depends(require_operator), extensions: ExtensionService = Depends(service)):
    with errors():
        from core.extensions.store import encode
        value = {"watch": McpObservations(extensions.store).latest(user.auth_scope, asset_id),
                 "activities": McpActivities(extensions.store).list(user.auth_scope, asset_id=asset_id)}
        return Response(encode(value), media_type="application/json", headers={"Cache-Control": "no-store"})


@router.post("/mcp/{asset_id}/observation")
def begin_observation(asset_id: str, payload: ObservationPayload, user: CurrentUser = Depends(require_mcp_enabled), extensions: ExtensionService = Depends(service)):
    with errors():
        if os.getenv("TC_STUDIO_EXTENSION_OBSERVATION_ENABLED", "true").lower() != "true":
            raise HTTPException(503, detail="此部署未启用 MCP 监听")
        extensions.mcp.asset(user.auth_scope, asset_id)
        return {"watch": McpObservations(extensions.store).begin(user.auth_scope, asset_id, payload.resource_uris)}


@router.post("/mcp/{asset_id}/observation/stop")
def stop_observation(asset_id: str, payload: StopObservationPayload, user: CurrentUser = Depends(require_operator), extensions: ExtensionService = Depends(service)):
    with errors():
        return {"watch": McpObservations(extensions.store).stop(user.auth_scope, asset_id, payload.watch_id)}


@router.get("/activities")
def mcp_activities(bot_id: str | None = Query(default=None, max_length=128), asset_id: str | None = Query(default=None, max_length=128),
                   run_id: str | None = Query(default=None, max_length=256), user: CurrentUser = Depends(require_operator),
                   extensions: ExtensionService = Depends(service)):
    with errors():
        from core.extensions.store import encode
        return Response(encode({"activities": McpActivities(extensions.store).list(user.auth_scope, bot_id=bot_id, asset_id=asset_id, run_id=run_id)}),
                        media_type="application/json", headers={"Cache-Control": "no-store"})


@router.post("/activities/{job_id}/cancel")
def cancel_mcp_activity(job_id: str, user: CurrentUser = Depends(require_operator), extensions: ExtensionService = Depends(service)):
    with errors():
        return {"activity": McpActivities(extensions.store).cancel(user.auth_scope, job_id)}


@router.put("/mcp/{asset_id}/setup")
def setup_mcp(asset_id: str, payload: McpSetupPayload, response: Response, user: CurrentUser = Depends(require_operator),
              extensions: ExtensionService = Depends(service)):
    if payload.bot_id is not None:
        require_bot(payload.bot_id, user)
        access = mcp_usage_access(user)
        if not access["allowed"]:
            raise HTTPException(403, detail=access["reason"])
    with errors():
        response.headers["Cache-Control"] = "no-store"
        extensions.store.set_tool_policies(user.auth_scope, asset_id, {name: policy.model_dump() for name, policy in payload.tools.items()},
                                           expected_version=payload.expected_version, bot_id=payload.bot_id)
        return {"saved": True, "catalog": get_catalog(asset_id, user, extensions),
                "bindings": [item["id"] for item in extensions.store.list_bindings(user.auth_scope, payload.bot_id)] if payload.bot_id else None}


@router.put("/mcp/{asset_id}/tools/{name:path}/policy")
def tool_policy(asset_id: str, name: str, payload: PolicyPayload, user: CurrentUser = Depends(require_operator), extensions: ExtensionService = Depends(service)):
    with errors():
        extensions.store.set_tool_policy(user.auth_scope, asset_id, name, **payload.model_dump())
        return {"saved": True}


@router.post("/mcp/{asset_id}/tools/{name:path}/call")
async def call_tool(asset_id: str, name: str, payload: CallPayload, user: CurrentUser = Depends(require_mcp_enabled), extensions: ExtensionService = Depends(service)):
    with errors():
        return await extensions.mcp.call_tool(user.auth_scope, asset_id, name, payload.arguments, expected_digest=payload.schema_digest,
                                              approval_requester=lambda _request: "approve" if payload.confirm else "reject",
                                              input_context={"run_id": payload.input_run_id, "bot_id": ""} if payload.input_run_id else None)


class InputResponsePayload(Payload):
    run_id: str = Field(min_length=1, max_length=256)
    action: Literal["accept", "decline", "cancel"]
    content: dict[str, Any] | None = None


@router.get("/inputs")
def pending_inputs(bot_id: str | None = Query(default=None, max_length=128), run_id: str | None = Query(default=None, max_length=256),
                   user: CurrentUser = Depends(require_operator), extensions: ExtensionService = Depends(service)):
    with errors():
        from core.extensions.store import encode
        return Response(encode({"requests": McpInputs(extensions.store, extensions.vault).pending(user.auth_scope, bot_id=bot_id, run_id=run_id)}),
                        media_type="application/json", headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})


@router.post("/inputs/{input_id}/respond")
async def respond_input(input_id: str, request: Request, user: CurrentUser = Depends(require_operator),
                        extensions: ExtensionService = Depends(service)):
    with errors():
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > 16 * 1024:
                raise HTTPException(413, detail="MCP 输入答复请求超过 16 KiB")
            body.extend(chunk)
        payload = InputResponsePayload.model_validate_json(bytes(body))
        inputs = McpInputs(extensions.store, extensions.vault)
        value = await run_in_threadpool(inputs.respond, user.auth_scope, input_id, **payload.model_dump())
        return Response(json.dumps(value, ensure_ascii=False), media_type="application/json", headers={"Cache-Control": "no-store"})


@router.post("/mcp/{asset_id}/oauth/authorize")
async def authorize_mcp(asset_id: str, request: Request, response: Response, user: CurrentUser = Depends(require_mcp_enabled), extensions: ExtensionService = Depends(service)):
    with errors():
        _asset, config = extensions.mcp.asset(user.auth_scope, asset_id)
        if config.auth_type != "oauth":
            raise ValueError("浏览器授权仅适用于个人 OAuth；机器与企业连接请保存凭据后测试")
        binding_nonce = secrets.token_urlsafe(32)
        try:
            await extensions.mcp.discover(user.auth_scope, asset_id, allow_authorization=True, binding_nonce=binding_nonce)
            return {"authorized": True}
        except AuthorizationRequired as exc:
            if not exc.authorization_url:
                raise
            forwarded_proto = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
            is_https = (
                request.url.scheme == "https"
                or forwarded_proto == "https"
                or os.environ.get("TC_STUDIO_PUBLIC_URL", "").lower().startswith("https://")
            )
            response.set_cookie(
                key="tc_studio_oauth_bind",
                value=binding_nonce,
                max_age=600,
                httponly=True,
                samesite="lax",
                secure=is_https,
                path="/api/extensions/oauth/callback",
            )
            response.headers["Cache-Control"] = "no-store"
            return {"authorized": False, "authorization_url": exc.authorization_url, "attempt": exc.attempt}


class ReadMcpPayload(Payload):
    kind: Literal["resource", "prompt"]
    name: str = Field(min_length=1, max_length=2048)
    arguments: dict[str, str] | None = None
    input_run_id: str | None = Field(default=None, min_length=1, max_length=256)


@router.post("/mcp/{asset_id}/read")
async def read_mcp(asset_id: str, payload: ReadMcpPayload, user: CurrentUser = Depends(require_mcp_enabled), extensions: ExtensionService = Depends(service)):
    with errors():
        return await extensions.mcp.read(user.auth_scope, asset_id, payload.kind, payload.name, payload.arguments,
                                         input_context={"run_id": payload.input_run_id, "bot_id": ""} if payload.input_run_id else None)


class CompleteMcpPayload(Payload):
    kind: Literal["resource-template", "prompt"]
    name: str = Field(min_length=1, max_length=2048)
    argument_name: str = Field(min_length=1, max_length=128)
    value: str = Field(max_length=1024)
    context: dict[str, str] | None = None


@router.post("/mcp/{asset_id}/complete")
async def complete_mcp(asset_id: str, payload: CompleteMcpPayload, user: CurrentUser = Depends(require_mcp_enabled), extensions: ExtensionService = Depends(service)):
    with errors():
        return await extensions.mcp.complete(user.auth_scope, asset_id, **payload.model_dump())


@router.get("/oauth/callback")
async def oauth_callback(request: Request, state: str, code: str | None = None, error: str | None = None, iss: str | None = None,
                         extensions: ExtensionService = Depends(service)):
    # Bind the callback to the initiating browser session cookie in addition to single-use state.
    if not extensions.vault:
        return RedirectResponse("/?extension_oauth=unavailable", status_code=303, headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})
    binding_nonce = request.cookies.get("tc_studio_oauth_bind")
    try:
        await complete_authorization(
            extensions.store,
            extensions.vault,
            state=state,
            code=code,
            error=error,
            response_issuer=iss,
            binding_nonce=binding_nonce,
            require_binding=True,
        )
        redirect = RedirectResponse("/?extension_oauth=success", status_code=303, headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})
    except Exception:
        redirect = RedirectResponse("/?extension_oauth=failed", status_code=303, headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})
    redirect.delete_cookie("tc_studio_oauth_bind", path="/api/extensions/oauth/callback")
    return redirect


@router.get("/mcp/{asset_id}/oauth/status")
def oauth_status(asset_id: str, response: Response, user: CurrentUser = Depends(current_user), extensions: ExtensionService = Depends(service)):
    with errors():
        asset = extensions.store.get_asset(user.auth_scope, asset_id)
        OAuthRevocations._personal(asset, user.auth_scope)
        response.headers["Cache-Control"] = "no-store"
        value = extensions.vault.get(user.auth_scope, asset_id, "oauth.tokens") if extensions.vault else None
        data = json.loads(value) if value else {}
        return {"asset_version": asset["version"], "authorized": bool(data.get("token", {}).get("access_token")), "expires_at": data.get("expires_at"),
                "refresh_available": bool(data.get("token", {}).get("refresh_token")),
                "remote_revocation": OAuthRevocations(extensions.store, extensions.vault).status(user.auth_scope, asset_id)}


@router.delete("/mcp/{asset_id}/oauth/token")
def disconnect_oauth(asset_id: str, expected_version: int | None = Query(default=None, ge=1), user: CurrentUser = Depends(current_user), extensions: ExtensionService = Depends(service)):
    with errors():
        OAuthRevocations(extensions.store, extensions.vault).disconnect(user.auth_scope, asset_id, expected_version=expected_version)
        return Response(json.dumps({"disconnected": True, "remote_revocation": False}), media_type="application/json", headers={"Cache-Control": "no-store"})


class RevokeOAuthPayload(Payload):
    expected_version: int = Field(ge=1, strict=True)


@router.post("/mcp/{asset_id}/oauth/revoke")
async def revoke_oauth(asset_id: str, payload: RevokeOAuthPayload, user: CurrentUser = Depends(require_operator), extensions: ExtensionService = Depends(service)):
    with errors():
        revocations = OAuthRevocations(extensions.store, extensions.vault)
        value = await revocations.revoke(user.auth_scope, asset_id, expected_version=payload.expected_version)
        return Response(json.dumps(value), media_type="application/json", headers={"Cache-Control": "no-store"})


class CreateSkillPayload(Payload):
    markdown: str = Field(max_length=128 * 1024)
    visibility: Literal["personal", "shared"] = "personal"
    files: dict[str, str] = Field(default_factory=dict, max_length=100)


@router.post("/skill-packages")
def create_skill_package(payload: CreateSkillPayload, user: CurrentUser = Depends(current_user), extensions: ExtensionService = Depends(service)):
    with errors():
        return extensions.create_skill_package(user.auth_scope, payload.markdown, visibility=payload.visibility,
                                               admin=user.is_admin, files=[(path, text.encode()) for path, text in payload.files.items()])


class EditSkillPackagePayload(Payload):
    markdown: str = Field(max_length=128 * 1024)
    expected_version: int = Field(ge=1)


@router.put("/skill-packages/{asset_id}/markdown")
def edit_skill_package(asset_id: str, payload: EditSkillPackagePayload, user: CurrentUser = Depends(current_user),
                       extensions: ExtensionService = Depends(service)):
    with errors():
        return extensions.edit_skill_package(user.auth_scope, asset_id, payload.markdown,
                                              expected_version=payload.expected_version, admin=user.is_admin)


class ShareSkillPackagePayload(Payload):
    name: str = Field(min_length=1, max_length=128)
    expected_version: int = Field(ge=1)


@router.post("/skill-packages/{asset_id}/shared-copy")
def share_skill_package(asset_id: str, payload: ShareSkillPackagePayload, user: CurrentUser = Depends(require_admin),
                        extensions: ExtensionService = Depends(service)):
    with errors():
        return extensions.share_skill_package(user.auth_scope, asset_id, name=payload.name,
                                               expected_version=payload.expected_version, admin=user.is_admin)


@router.post("/skill-packages/import", openapi_extra={"requestBody": {"required": True, "content": {"multipart/form-data": {
    "schema": {"type": "object", "required": ["file"], "properties": {"file": {"type": "string", "format": "binary"}}},
}}}})
async def import_skill_package(request: Request, asset_id: str | None = None, expected_version: int | None = None,
                       visibility: Literal["personal", "shared"] = "personal",
                       user: CurrentUser = Depends(current_user), extensions: ExtensionService = Depends(service)):
    from starlette.datastructures import UploadFile
    from starlette.formparsers import MultiPartException, MultiPartParser

    with errors():
        # File(...) would parse and spool the entire request before this route's
        # archive check. Bound the wire first, including chunked uploads.
        maximum = MAX_ARCHIVE + 1024 * 1024
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > maximum:
                raise HTTPException(413, detail="技能 ZIP 上传超过请求大小上限", headers={"Cache-Control": "no-store"})
            body.extend(chunk)

        async def stream():
            yield bytes(body)

        try:
            form = await MultiPartParser(request.headers, stream(), max_files=1, max_fields=0).parse()
        except (MultiPartException, ValueError):
            raise ValueError("技能 ZIP 表单无效，请仅使用 file 字段上传一个 ZIP") from None
        finally:
            del body
        try:
            files = form.multi_items()
            if len(files) != 1 or files[0][0] != "file" or not isinstance(files[0][1], UploadFile):
                raise ValueError("请使用 file 字段上传一个技能 ZIP")
            data = await files[0][1].read(MAX_ARCHIVE + 1)
            if len(data) > MAX_ARCHIVE:
                raise HTTPException(413, detail="技能 ZIP 超过 16 MiB 上限", headers={"Cache-Control": "no-store"})

            def _run_zip_import():
                with work_slot(extensions.store, user.auth_scope, "skill_import", ttl=60, global_limit=8, personal_limit=2):
                    return extensions.import_skill_package(
                        user.auth_scope,
                        data,
                        asset_id=asset_id,
                        expected_version=expected_version,
                        visibility=visibility,
                        admin=user.is_admin,
                    )

            return await run_in_threadpool(_run_zip_import)
        finally:
            await form.close()


@router.post("/skill-packages/import-files")
async def import_skill_files(request: Request, asset_id: str | None = None, expected_version: int | None = None,
                             visibility: Literal["personal", "shared"] = "personal",
                             user: CurrentUser = Depends(current_user), extensions: ExtensionService = Depends(service)):
    from starlette.concurrency import run_in_threadpool
    from starlette.datastructures import UploadFile as StarletteUploadFile
    from starlette.formparsers import MultiPartException, MultiPartParser

    with errors():
        # Bound the wire body before multipart spooling. Per-file read checks
        # alone would allow a giant upload to fill the server's temporary disk.
        maximum = MAX_EXPANDED + 2 * 1024 * 1024
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > maximum:
                raise HTTPException(413, detail="技能多文件上传超过 34 MiB 请求上限", headers={"Cache-Control": "no-store"})
            body.extend(chunk)

        async def stream():
            yield bytes(body)

        try:
            parser = MultiPartParser(request.headers, stream(), max_files=MAX_MEMBERS, max_fields=0)
            form = await parser.parse()
        except (MultiPartException, ValueError):
            raise ValueError("技能多文件表单无效或超过文件数量限制") from None
        finally:
            del body
        try:
            entries, total = [], 0
            for field, file in form.multi_items():
                if field != "files" or not isinstance(file, StarletteUploadFile):
                    raise ValueError("请使用 files 字段上传技能文件")
                content = await file.read(MAX_MEMBER + 1)
                total += len(content)
                if len(content) > MAX_MEMBER or total > MAX_EXPANDED:
                    raise HTTPException(413, detail="技能文件超过单文件 4 MiB 或总计 32 MiB 上限", headers={"Cache-Control": "no-store"})
                entries.append((file.filename or "", content))

            def _run_files_import():
                with work_slot(extensions.store, user.auth_scope, "skill_import", ttl=60, global_limit=8, personal_limit=2):
                    return extensions.import_files(
                        user.auth_scope,
                        entries,
                        asset_id=asset_id,
                        expected_version=expected_version,
                        visibility=visibility,
                        admin=user.is_admin,
                    )

            return await run_in_threadpool(_run_files_import)
        finally:
            await form.close()


@router.get("/skill-packages/{asset_id}/versions")
def skill_versions(asset_id: str, user: CurrentUser = Depends(current_user), extensions: ExtensionService = Depends(service)):
    with errors():
        return {"versions": [{key: data for key, data in value.items() if key != "blob_uri"} for value in extensions.store.list_versions(user.auth_scope, asset_id)]}


@router.delete("/skill-packages/{asset_id}/versions/{version_id}")
def archive_skill_package_version(asset_id: str, version_id: str, user: CurrentUser = Depends(current_user),
                          extensions: ExtensionService = Depends(service)):
    with errors():
        return extensions.store.archive_version(user.auth_scope, asset_id, version_id, admin=user.is_admin)


@router.get("/skill-packages/{asset_id}/versions/diff")
def compare_skill_versions(asset_id: str, before: str, after: str, user: CurrentUser = Depends(current_user),
                           extensions: ExtensionService = Depends(service)):
    from core.extensions.version_diff import compare_versions

    with errors():
        versions = {item["id"]: item for item in extensions.store.list_versions(user.auth_scope, asset_id)}
        if before not in versions or after not in versions:
            raise ExtensionNotFound("技能版本不存在")
        return compare_versions(extensions.blobs, versions[before], versions[after])


class ValidationCasesPayload(Payload):
    cases: list[dict[str, Any]] = Field(min_length=1, max_length=5)


class SkillPackageValidationPayload(ValidationCasesPayload):
    version_id: str = Field(min_length=1, max_length=64)
    script: str = Field(min_length=1, max_length=512)


class ExecuteValidationPayload(ValidationCasesPayload):
    runtime_confirmation: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


class ScriptSkillValidationPayload(ValidationCasesPayload):
    revision: int = Field(ge=1)


@router.post("/skill-packages/{asset_id}/validations")
def begin_skill_package_validation(asset_id: str, payload: SkillPackageValidationPayload, user: CurrentUser = Depends(require_operator),
                            extensions: ExtensionService = Depends(service)):
    with errors(), review_identity(user):
        check_validation_capability(bot_manager, package=True)
        target, _code, _schema, _format = skill_package_target(extensions, user.auth_scope, asset_id, payload.version_id, payload.script)
        return SkillValidations(extensions.store).begin(user.auth_scope, target, payload.cases)


@router.get("/skill-packages/{asset_id}/validations")
def list_skill_package_validations(asset_id: str, version_id: str, script: str, user: CurrentUser = Depends(current_user),
                            extensions: ExtensionService = Depends(service)):
    with errors():
        target, _code, _schema, _format = skill_package_target(extensions, user.auth_scope, asset_id, version_id, script)
        return SkillValidations(extensions.store).history(user.auth_scope, target)


@router.get("/script-skills/bots/{bot_id}/{name}/versions")
def script_skill_review_versions(bot_id: str, name: str, user: CurrentUser = Depends(current_user)):
    require_bot(bot_id, user)
    with errors(), review_identity(user):
        return {"versions": [{key: value for key, value in item.items() if key not in {"code_uri"}}
                             for item in bot_manager.list_script_skill_versions(bot_id, name)]}


@router.get("/script-skills/bots/{bot_id}/{name}/versions/diff")
def compare_script_skill_versions(bot_id: str, name: str, before: int = Query(ge=1), after: int = Query(ge=1),
                            user: CurrentUser = Depends(current_user)):
    require_bot(bot_id, user)
    with errors(), review_identity(user):
        return script_skill_diff(bot_manager, bot_id, name, before, after)


@router.post("/script-skills/bots/{bot_id}/{name}/validations")
def begin_script_skill_validation(bot_id: str, name: str, payload: ScriptSkillValidationPayload,
                             user: CurrentUser = Depends(require_operator), extensions: ExtensionService = Depends(service)):
    require_bot(bot_id, user)
    with errors(), review_identity(user):
        check_validation_capability(bot_manager, package=False)
        target, _code, _schema, _format = script_skill_target(bot_manager, bot_id, name, payload.revision)
        return SkillValidations(extensions.store).begin(user.auth_scope, target, payload.cases)


@router.get("/script-skills/bots/{bot_id}/{name}/validations")
def list_script_skill_validations(bot_id: str, name: str, revision: int = Query(ge=1), user: CurrentUser = Depends(current_user),
                             extensions: ExtensionService = Depends(service)):
    require_bot(bot_id, user)
    with errors(), review_identity(user):
        target, _code, _schema, _format = script_skill_target(bot_manager, bot_id, name, revision)
        return SkillValidations(extensions.store).history(user.auth_scope, target)


def resolve_validation_target(target: dict, user: CurrentUser, extensions: ExtensionService):
    if target["kind"] == "skill_package":
        resolved = skill_package_target(extensions, user.auth_scope, target["asset_id"], target["version_id"], target["script"])
    else:
        try:
            require_bot(target["bot_id"], user)
        except HTTPException as exc:
            raise ExtensionPermissionError(str(exc.detail or "BOT 不存在或无权访问")) from None
        resolved = script_skill_target(bot_manager, target["bot_id"], target["name"], target["revision"])
    if resolved[0] != target:
        raise ExtensionConflict("技能版本或契约已经变更")
    return resolved[1:]


@router.post("/validations/{job_id}/execute")
def execute_validation(job_id: str, payload: ExecuteValidationPayload, user: CurrentUser = Depends(require_operator),
                         extensions: ExtensionService = Depends(service)):
    from core.extensions.container_validation import run_validation as run_container_validation

    with errors(), review_identity(user):
        validations = SkillValidations(extensions.store)
        job = validations.job(user.auth_scope, job_id)
        return validations.execute(user.auth_scope, job_id, payload.cases,
                                   resolve=lambda target: resolve_validation_target(target, user, extensions),
                                   check=lambda: check_validation_capability(bot_manager, package=job["payload"]["target"]["kind"] == "skill_package"),
                                   runtime_confirmation=payload.runtime_confirmation,
                                   run_container=lambda version, cases, cancelled, runtime: run_container_validation(
                                       extensions, user.auth_scope, version, job["payload"]["target"]["script"], cases,
                                       runtime=runtime, cancelled=cancelled))


@router.post("/validations/{job_id}/cancel")
def cancel_validation(job_id: str, user: CurrentUser = Depends(current_user), extensions: ExtensionService = Depends(service)):
    with errors():
        return SkillValidations(extensions.store).cancel(user.auth_scope, job_id)


@router.post("/skill-packages/{asset_id}/install")
def install_skill(asset_id: str, payload: VersionPayload, user: CurrentUser = Depends(current_user), extensions: ExtensionService = Depends(service)):
    with errors():
        extensions.install(user.auth_scope, asset_id, **payload.model_dump())
        return extensions.public_asset(user.auth_scope, extensions.store.get_asset(user.auth_scope, asset_id))


@router.delete("/skill-packages/{asset_id}/install")
def uninstall_skill(asset_id: str, expected_generation: int, user: CurrentUser = Depends(current_user), extensions: ExtensionService = Depends(service)):
    with errors():
        extensions.store.uninstall(user.auth_scope, asset_id, expected_generation=expected_generation)
        return {"uninstalled": True}


@router.get("/skill-packages/{asset_id}/resources")
def read_skill_resource(asset_id: str, path: str = "SKILL.md", user: CurrentUser = Depends(current_user), extensions: ExtensionService = Depends(service)):
    with errors():
        return extensions.read_skill_package(user.auth_scope, asset_id, path)


@router.get("/skill-packages/{asset_id}/versions/{version_id}/resources")
def preview_skill_version_resource(asset_id: str, version_id: str, response: Response, path: str = Query(default="SKILL.md", max_length=512),
                                   user: CurrentUser = Depends(current_user), extensions: ExtensionService = Depends(service)):
    with errors():
        response.headers["Cache-Control"] = "no-store"
        return extensions.preview_skill_package_resource(user.auth_scope, asset_id, version_id, path)


@router.get("/skill-packages/{asset_id}/versions/{version_id}/download")
def download_skill_version_resource(asset_id: str, version_id: str, path: str = Query(max_length=512),
                                    user: CurrentUser = Depends(current_user), extensions: ExtensionService = Depends(service)):
    from pathlib import PurePosixPath
    from urllib.parse import quote

    with errors():
        version = extensions.skill_package_version(user.auth_scope, asset_id, version_id)
        content = extensions.blobs.read(version["digest"], version["manifest"], path)
        filename = quote(PurePosixPath(path).name, safe="")
        return Response(content, media_type="application/octet-stream", headers={
            "Content-Disposition": f"attachment; filename=\"skill-resource\"; filename*=UTF-8''{filename}",
            "X-Content-Type-Options": "nosniff", "Cache-Control": "no-store",
        })


@router.get("/skill-packages/{asset_id}/export")
def export_skill(asset_id: str, user: CurrentUser = Depends(current_user), extensions: ExtensionService = Depends(service)):
    from urllib.parse import quote
    import zlib

    with errors():
        install = extensions.store.get_install(user.auth_scope, asset_id)
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for name in install["manifest"]["files"]:
                raw = extensions.blobs.read(install["digest"], install["manifest"], name)
                # Keep exported archives importable under inspect_zip's 100x
                # compression-ratio guard for repetitive plain-text files.
                compressed_size = len(zlib.compress(raw))
                compress_type = (
                    zipfile.ZIP_STORED
                    if len(raw) > max(4096, compressed_size * 90)
                    else zipfile.ZIP_DEFLATED
                )
                archive.writestr(name, raw, compress_type=compress_type)
        filename = quote(install["manifest"]["name"] + ".zip", safe="")
        return Response(out.getvalue(), media_type="application/zip", headers={"Content-Disposition": f'attachment; filename="skill.zip"; filename*=UTF-8\'\'{filename}', "X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"})


@router.get("/skill-packages/{asset_id}/download")
def download_skill_resource(asset_id: str, path: str, user: CurrentUser = Depends(current_user), extensions: ExtensionService = Depends(service)):
    from urllib.parse import quote

    with errors():
        install = extensions.store.get_install(user.auth_scope, asset_id)
        content = extensions.blobs.read(install["digest"], install["manifest"], path)
        filename = quote(path.rsplit("/", 1)[-1], safe="")
        return Response(content, media_type="application/octet-stream", headers={"Content-Disposition": f'attachment; filename="skill-resource"; filename*=UTF-8\'\'{filename}', "X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"})


@router.get("/bots/{bot_id}/bindings")
def get_bindings(bot_id: str, user: CurrentUser = Depends(current_user), extensions: ExtensionService = Depends(service)):
    require_bot(bot_id, user)
    with errors():
        return {"personal": [item["id"] for item in extensions.store.list_bindings(user.auth_scope, bot_id)],
                "templates": [item["id"] for item in extensions.store.list_bot_templates(user.auth_scope, bot_id)]}


@router.put("/bots/{bot_id}/bindings")
def save_bindings(bot_id: str, payload: BindingsPayload, user: CurrentUser = Depends(current_user), extensions: ExtensionService = Depends(service)):
    require_bot(bot_id, user)
    with errors():
        extensions.store.replace_bindings(user.auth_scope, bot_id, payload.asset_ids)
        return {"saved": True}


@router.put("/bots/{bot_id}/templates")
def save_bot_templates(bot_id: str, payload: BindingsPayload, user: CurrentUser = Depends(current_user), extensions: ExtensionService = Depends(service)):
    require_bot(bot_id, user, edit=True)
    with errors():
        extensions.store.replace_bot_templates(user.auth_scope, bot_id, payload.asset_ids)
        return {"saved": True}


def _binding_lists(extensions: ExtensionService, user: CurrentUser, bot_id: str) -> dict[str, Any]:
    return {"saved": True,
            "personal": [item["id"] for item in extensions.store.list_bindings(user.auth_scope, bot_id)],
            "templates": [item["id"] for item in extensions.store.list_bot_templates(user.auth_scope, bot_id)]}


@router.put("/bots/{bot_id}/bindings/{asset_id}")
def add_binding(bot_id: str, asset_id: str, user: CurrentUser = Depends(current_user), extensions: ExtensionService = Depends(service)):
    require_bot(bot_id, user)
    with errors():
        extensions.store.add_binding(user.auth_scope, bot_id, asset_id)
        return _binding_lists(extensions, user, bot_id)


@router.delete("/bots/{bot_id}/bindings/{asset_id}")
def remove_binding(bot_id: str, asset_id: str, user: CurrentUser = Depends(current_user), extensions: ExtensionService = Depends(service)):
    require_bot(bot_id, user)
    with errors():
        extensions.store.remove_binding(user.auth_scope, bot_id, asset_id)
        return _binding_lists(extensions, user, bot_id)


@router.put("/bots/{bot_id}/templates/{asset_id}")
def add_bot_template(bot_id: str, asset_id: str, user: CurrentUser = Depends(current_user), extensions: ExtensionService = Depends(service)):
    require_bot(bot_id, user, edit=True)
    with errors():
        extensions.store.add_bot_template(user.auth_scope, bot_id, asset_id)
        return _binding_lists(extensions, user, bot_id)


@router.delete("/bots/{bot_id}/templates/{asset_id}")
def remove_bot_template(bot_id: str, asset_id: str, user: CurrentUser = Depends(current_user), extensions: ExtensionService = Depends(service)):
    require_bot(bot_id, user, edit=True)
    with errors():
        extensions.store.remove_bot_template(user.auth_scope, bot_id, asset_id)
        return _binding_lists(extensions, user, bot_id)


@router.get("/jobs/{job_id}")
def get_job(job_id: str, user: CurrentUser = Depends(current_user), extensions: ExtensionService = Depends(service)):
    with errors():
        job = extensions.store.get_job(user.auth_scope, job_id)
        if job["operation"] == "mcp-input":
            return McpInputs(extensions.store, extensions.vault).public(user.auth_scope, job)
        if job["operation"] == "mcp-watch":
            return McpObservations(extensions.store).view(user.auth_scope, job_id)
        if job["operation"] == "mcp-activity":
            return McpActivities(extensions.store).public(user.auth_scope, job)
        if job["operation"] == "validation":
            from core.extensions.validations import public_record
            return public_record(job)
        return extensions.store.public_job(job)


@router.post("/jobs/{job_id}/resume")
def resume_job(job_id: str, user: CurrentUser = Depends(current_user), extensions: ExtensionService = Depends(service)):
    with errors():
        return extensions.store.public_job(extensions.recover_import(user.auth_scope, job_id, admin=user.is_admin))


@router.post("/jobs/{job_id}/cancel")
def cancel_job(job_id: str, user: CurrentUser = Depends(current_user), extensions: ExtensionService = Depends(service)):
    with errors():
        extensions.store.cancel_job(user.auth_scope, job_id)
        return {"cancel_requested": True}


class TemplatePayload(Payload):
    name: str = Field(min_length=1, max_length=128)
    config: dict[str, Any]
    expected_version: int | None = Field(default=None, ge=1)
    enabled: bool = True


@router.post("/stdio-templates")
def create_stdio_template(payload: TemplatePayload, user: CurrentUser = Depends(current_user), extensions: ExtensionService = Depends(service)):
    with errors():
        config = StdioTemplate.model_validate(payload.config).model_dump(mode="json")
        return extensions.public_asset(user.auth_scope, extensions.store.save_asset(user.auth_scope, kind="stdio_template", name=payload.name, config=config, visibility="shared", admin=user.is_admin, enabled=payload.enabled, expected_version=payload.expected_version))


@router.put("/stdio-templates/{asset_id}")
def update_stdio_template(asset_id: str, payload: TemplatePayload, user: CurrentUser = Depends(current_user), extensions: ExtensionService = Depends(service)):
    with errors():
        config = StdioTemplate.model_validate(payload.config).model_dump(mode="json")
        saved = extensions.store.save_asset(user.auth_scope, kind="stdio_template", name=payload.name, config=config,
                                            visibility="shared", admin=user.is_admin, enabled=payload.enabled,
                                            asset_id=asset_id, expected_version=payload.expected_version)
        return extensions.public_asset(user.auth_scope, saved)


@router.post("/sources")
def create_source(payload: TemplatePayload, user: CurrentUser = Depends(current_user), extensions: ExtensionService = Depends(service)):
    with errors():
        config = parse_source(payload.config).model_dump(mode="json")
        return extensions.public_asset(user.auth_scope, extensions.store.save_asset(user.auth_scope, kind="source", name=payload.name, config=config, visibility="shared", admin=user.is_admin, enabled=payload.enabled, expected_version=payload.expected_version))


@router.put("/sources/{asset_id}")
def update_source(asset_id: str, payload: TemplatePayload, user: CurrentUser = Depends(current_user), extensions: ExtensionService = Depends(service)):
    with errors():
        config = parse_source(payload.config).model_dump(mode="json")
        existing = extensions.store.get_asset(user.auth_scope, asset_id)
        saved = extensions.store.save_asset(user.auth_scope, kind="source", name=payload.name, config=config,
                                            visibility=existing["visibility"], admin=user.is_admin, enabled=payload.enabled,
                                            asset_id=asset_id, expected_version=payload.expected_version)
        return extensions.public_asset(user.auth_scope, saved)


class SourceClonePayload(ClonePayload):
    expected_version: int = Field(ge=1)


@router.post("/sources/{source_id}/clone")
def clone_source(source_id: str, payload: SourceClonePayload, user: CurrentUser = Depends(current_user),
                 extensions: ExtensionService = Depends(service)):
    with errors():
        source = extensions.store.get_asset(user.auth_scope, source_id)
        if source["kind"] != "source" or source["visibility"] != "shared" or not source["enabled"]:
            raise ValueError("只能从启用的共享来源创建个人来源")
        if source["version"] != payload.expected_version:
            raise ExtensionConflict("来源模板已改版")
        config = parse_source({**source["config"], "template_id": source_id, "template_version": source["version"]})
        saved = extensions.store.save_asset(user.auth_scope, kind="source", name=payload.name, config=config.model_dump(mode="json"))
        return extensions.public_asset(user.auth_scope, saved)


@router.put("/sources/{source_id}/credentials")
def source_credentials(source_id: str, payload: CredentialsPayload, response: Response,
                       user: CurrentUser = Depends(current_user), extensions: ExtensionService = Depends(service)):
    response.headers["Cache-Control"] = "no-store"
    with errors():
        source = extensions.store.get_asset(user.auth_scope, source_id)
        config = parse_source(source["config"])
        if source["kind"] != "source" or source["visibility"] != "personal":
            raise ExtensionPermissionError("访问令牌只能保存到自己的个人来源")
        if config.auth_type != "token" or set(payload.values) != {"source.token"}:
            raise ValueError("此来源只接受专用的 source.token 字段")
        value = payload.values["source.token"]
        if value is not None:
            if not value:
                raise ValueError("来源令牌不能为空；清除请提交 null")
            token_headers(config, value)
        if not extensions.vault:
            raise SecretConfigurationError("请配置 TC_STUDIO_EXTENSION_MASTER_KEY 后保存个人凭据")
        # SecretVault checks a new credential's template under its write lock.
        # Clearing remains possible after template revocation.
        updated = extensions.vault.put(user.auth_scope, source_id, payload.values, expected_version=payload.expected_version)
        return extensions.public_asset(user.auth_scope, updated)


@router.post("/sources/{source_id}/import")
async def import_source(source_id: str, asset_id: str | None = Query(default=None, max_length=128),
                        expected_version: int | None = Query(default=None, ge=1),
                        expected_source_version: int | None = Query(default=None, ge=1),
                        user: CurrentUser = Depends(require_operator), extensions: ExtensionService = Depends(service)):
    with errors():
        source, config, token, check_current = source_snapshot(extensions, user.auth_scope, source_id, expected_source_version)
        if asset_id:
            target = extensions.store.get_asset(user.auth_scope, asset_id)
            extensions.store._editable(user.auth_scope, target, user.is_admin)
            if target["kind"] != "skill_package" or target["version"] != expected_version:
                raise ExtensionConflict("目标技能版本已变更")
        elif expected_version is not None:
            raise ExtensionConflict("新技能不能指定已有版本")
        with work_slot(extensions.store, user.auth_scope, "skill-download", ttl=150) as check_slot:
            data, provenance = await fetch_source(config, token=token, check_current=check_current)
            check_current()
            provenance.update(source_asset_id=source_id, source_version=source["version"])
            check_slot()
            return await run_in_threadpool(extensions.import_skill_package, user.auth_scope, data, provenance=provenance,
                                          asset_id=asset_id, expected_version=expected_version, admin=user.is_admin)


@router.get("/market/skill-packages")
async def market_skills(response: Response, q: str = Query(min_length=2, max_length=100),
                        user: CurrentUser = Depends(require_operator), extensions: ExtensionService = Depends(service)):
    response.headers["Cache-Control"] = "no-store"
    with errors(), discovery_slot(extensions.store, user.auth_scope) as check:
        result = await search_skills(q)
        check()
        states = await run_in_threadpool(skill_states, extensions, user.auth_scope)
        for item in result["items"]:
            item["installation"] = states.get((item["repository"].casefold(), item["skill"]))
        return result


@router.get("/market/mcp")
async def market_mcp(response: Response, q: str = Query(min_length=2, max_length=100),
                     cursor: str | None = Query(default=None, min_length=1, max_length=1024),
                     user: CurrentUser = Depends(require_operator), extensions: ExtensionService = Depends(service)):
    response.headers["Cache-Control"] = "no-store"
    with errors(), discovery_slot(extensions.store, user.auth_scope) as check:
        result = await search_mcp(q, cursor)
        check()
        assets = await run_in_threadpool(extensions.store.list_assets, user.auth_scope)
        for item in result["items"]:
            await run_in_threadpool(decorate_mcp, extensions, user.auth_scope, item, can_admin=user.is_admin, assets=assets)
        return result


@router.post("/market/mcp/add")
async def market_add_mcp(payload: AddMcp, response: Response, user: CurrentUser = Depends(require_mcp_enabled),
                         extensions: ExtensionService = Depends(service)):
    response.headers["Cache-Control"] = "no-store"
    with errors(), work_slot(extensions.store, user.auth_scope, "market-mcp-add", ttl=40,
                             personal_limit=4, resource=payload.name) as check:
        # The browser supplies a reference, never executable commands or a URL.
        with discovery_slot(extensions.store, user.auth_scope, personal_limit=4):
            item = await resolve_mcp(payload)
        await run_in_threadpool(decorate_mcp, extensions, user.auth_scope, item)
        option = next(value for value in item["options"] if value["id"] == payload.option_id)
        if option.get("automatic_build") and not option.get("asset_id"):
            check()
            request = BuildRequest(name=" ".join(item["title"].split())[:128] or item["name"][:128], package=option["build_spec"])
            installation = await run_in_threadpool(PackageBuilds(extensions.store).submit, user.auth_scope, request)
            response.status_code = 202
            return {"installation": installation}
        config = option.get("config", {})
        target = hashlib.sha256(json.dumps([option["transport"], config.get("stdio_template_id") if option["transport"] == "stdio"
                                           else config.get("url")], separators=(",", ":")).encode()).hexdigest()
        # Different Registry entries can point to the same personal endpoint.
        # Serialize that target across local workers, after all network I/O.
        with work_slot(extensions.store, user.auth_scope, "market-mcp-target", ttl=40,
                       personal_limit=4, resource=target) as check_target:
            await run_in_threadpool(decorate_mcp, extensions, user.auth_scope, item)
            check()
            check_target()
            return await run_in_threadpool(add_mcp, extensions, user.auth_scope, item, payload.option_id)


@router.post("/market/skill-packages/resolve")
async def market_resolve(payload: ResolveSkill, response: Response, user: CurrentUser = Depends(require_operator),
                         extensions: ExtensionService = Depends(service)):
    response.headers["Cache-Control"] = "no-store"
    with errors(), work_slot(extensions.store, user.auth_scope, "market-skill-preview", ttl=160,
                             personal_limit=4, resource=f"{payload.repository.casefold()}/{payload.skill}") as check:
        with discovery_slot(extensions.store, user.auth_scope, personal_limit=4):
            result = await resolve_skill(payload)
        source = SkillSource.model_validate(result["source"])
        if (source.repository or "").casefold() != payload.repository.casefold():
            raise ExtensionConflict("解析来源与请求的技能包不一致")
        with work_slot(extensions.store, user.auth_scope, "skill-download", ttl=150, personal_limit=4) as download_check:
            data, _provenance = await fetch_source(source)
            from core.extensions.bundles import inspect_zip
            manifest, files = await run_in_threadpool(inspect_zip, data)
            if manifest["name"] != payload.skill:
                raise ExtensionConflict("技能包名称与请求的市场条目不一致")
            if hashlib.sha256(files["SKILL.md"]).hexdigest() != result["instructions_digest"]:
                raise ExtensionConflict("技能包指令与固定仓库版本不一致")
            result.update(markdown=files["SKILL.md"].decode("utf-8-sig"), files=sorted(files),
                          runtime=manifest["runtime"], allowed_tools=manifest["frontmatter"].get("allowed-tools"),
                          bundle_digest=extensions.blobs.fingerprint(files))
            download_check()
            check()
            return result


class MarketSkillPayload(Payload):
    source: SkillSource
    instructions_digest: str = Field(pattern="^[0-9a-f]{64}$")
    bundle_digest: str = Field(pattern="^[0-9a-f]{64}$")
    install: bool = False
    asset_id: str | None = Field(default=None, max_length=128)
    expected_version: int | None = Field(default=None, ge=1)


@router.post("/market/skill-packages/import")
async def market_import(payload: MarketSkillPayload, response: Response, user: CurrentUser = Depends(require_operator),
                        extensions: ExtensionService = Depends(service)):
    response.headers["Cache-Control"] = "no-store"
    with errors():
        if payload.source.auth_type != "none" or payload.source.template_id:
            raise ValueError("市场导入只读取公开固定版本，私有令牌请使用个人来源")
        if payload.asset_id:
            target = extensions.store.get_asset(user.auth_scope, payload.asset_id)
            extensions.store._editable(user.auth_scope, target, user.is_admin)
            if target["kind"] != "skill_package" or target["version"] != payload.expected_version:
                raise ExtensionConflict("目标技能已改版")
        elif payload.expected_version is not None:
            raise ExtensionConflict("新技能不能指定已有版本")
        with work_slot(extensions.store, user.auth_scope, "skill-download", ttl=150, personal_limit=4,
                       resource=f"{(payload.source.repository or '').casefold()}/{payload.source.subdirectory}/{payload.source.commit}") as check:
            if not payload.asset_id:
                # Retry the exact reviewed immutable publication after a lost
                # HTTP response, without creating another asset or overwriting
                # an unrelated package with the same display name.
                def find_existing_market_import():
                    for asset in extensions.store.list_assets(user.auth_scope, "skill_package"):
                        if asset["visibility"] != "personal" or not asset.get("owned", asset["owner_subject"] == user.subject):
                            continue
                        for version in extensions.store.list_versions(user.auth_scope, asset["id"]):
                            source = version["manifest"].get("source", {})
                            if (version["digest"] == payload.bundle_digest
                                    and version["manifest"]["files"]["SKILL.md"]["sha256"] == payload.instructions_digest
                                    and source.get("import_channel") == "market"
                                    and source.get("repository") == payload.source.repository
                                    and source.get("subdirectory", "") == payload.source.subdirectory
                                    and source.get("commit") == payload.source.commit):
                                public_version = {key: value for key, value in version.items() if key != "blob_uri"}
                                value = {"asset": extensions.public_asset(user.auth_scope, asset), "version": public_version, "state": "inspected"}
                                if payload.install:
                                    value.update(install_known_skill(extensions, user.auth_scope, {"asset_id": asset["id"], "version_id": version["id"]}))
                                return value
                    return None

                existing = await run_in_threadpool(find_existing_market_import)
                if existing is not None:
                    return existing
            data, provenance = await fetch_source(payload.source)
            from core.extensions.bundles import inspect_zip
            _manifest, files = await run_in_threadpool(inspect_zip, data)
            if (hashlib.sha256(files["SKILL.md"]).hexdigest() != payload.instructions_digest
                    or extensions.blobs.fingerprint(files) != payload.bundle_digest):
                raise ExtensionConflict("下载的技能指令与预览不一致，请重新解析固定版本")
            provenance.update(type="github", import_channel="market", repository=payload.source.repository,
                              subdirectory=payload.source.subdirectory, commit=payload.source.commit)
            check()
            value = await run_in_threadpool(extensions.import_skill_package, user.auth_scope, data, provenance=provenance,
                                           asset_id=payload.asset_id, expected_version=payload.expected_version, admin=user.is_admin)
            if payload.install:
                value.update(await run_in_threadpool(install_known_skill, extensions, user.auth_scope,
                                                     {"asset_id": value["asset"]["id"], "version_id": value["version"]["id"]}))
            return value


@router.delete("/{asset_id}")
def delete_extension(asset_id: str, expected_version: int, user: CurrentUser = Depends(current_user), extensions: ExtensionService = Depends(service)):
    with errors():
        extensions.store.delete_asset(user.auth_scope, asset_id, expected_version=expected_version, admin=user.is_admin)
        return {"deleted": True}
