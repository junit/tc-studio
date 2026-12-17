"""智能体运行配置、能力策略和模型探测路由。"""

from __future__ import annotations

from typing import Any, Dict, Optional

import requests
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response

from core.agent import model_url_guard
from core.agent.capabilities import (
    CapabilityConflict,
    CapabilityPolicyError,
    describe_capabilities,
    load_capability_snapshot,
    update_capability_policy,
)
from core.agent.constants import (
    BOT_PRESET_TEMPLATES,
    DEFAULT_STREAM_MAX_STEPS,
    DEFAULT_TOPIC_IDLE_TIMEOUT_MINUTES,
    DEFAULT_WORKING_MEMORY_CHAR_BUDGET,
    DEFAULT_WORKING_MEMORY_TURNS,
    HIGH_RISK_API_KEYWORDS,
    SUPPORTED_PROVIDERS,
)
from core.agent.durable_approvals import (
    ApprovalPolicyConfig,
    load_approval_policy,
    save_approval_policy,
)
from core.agent.models import LLMConfig
from core.auth import CurrentUser, current_user, require_admin
from core.network_settings import (
    NetworkConfigurationError,
    NetworkSettingsConflict,
    PrivateOrigins,
    deployment_view,
    save_deployment_network,
)

from . import agent_dependencies
from .agent_schemas import (
    CapabilityPolicyPayload,
    DeploymentNetworkPayload,
    FetchModelsPayload,
    HighRiskKeywordsPayload,
    LLMConfigPayload,
)


router = APIRouter()


@router.get("/capabilities")
def get_capability_catalog(
    response: Response,
    _user: CurrentUser = Depends(require_admin),
):
    try:
        result = describe_capabilities(
            load_capability_snapshot(agent_dependencies.bot_manager)
        )
        result["deployment_network"] = (
            deployment_view(agent_dependencies.bot_manager.settings_store)
            if _user.is_network_admin
            else None
        )
        response.headers["Cache-Control"] = "no-store"
        return result
    except (CapabilityPolicyError, NetworkConfigurationError) as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.put("/capabilities")
def set_capability_policy(
    payload: CapabilityPolicyPayload,
    response: Response,
    user: CurrentUser = Depends(require_admin),
):
    try:
        deployment = (
            deployment_view(agent_dependencies.bot_manager.settings_store)
            if user.is_network_admin
            else None
        )
        snapshot = update_capability_policy(
            agent_dependencies.bot_manager,
            payload.disabled_ids,
            expected_version=payload.expected_version,
            catalog_version=payload.catalog_version,
            enabled_ids=payload.enabled_ids,
            web_read=payload.web_read,
            extension_network=payload.extension_network,
        )
    except CapabilityConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except CapabilityPolicyError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except NetworkConfigurationError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    agent_dependencies._write_agent_audit(
        user,
        action="agent.capabilities.update",
        bot_id="capability_policy",
        metadata={
            "version": snapshot.version,
            "disabled_ids": sorted(snapshot.disabled_ids),
            "enabled_ids": sorted(snapshot.enabled_ids),
            "web_read": snapshot.web_read.model_dump(mode="json"),
            "extension_network": snapshot.extension_network.model_dump(mode="json"),
            "catalog_version": snapshot.catalog_version,
        },
    )
    result = describe_capabilities(snapshot)
    result["deployment_network"] = deployment
    response.headers["Cache-Control"] = "no-store"
    return result


@router.put("/network/deployment")
def update_deployment_network(
    payload: DeploymentNetworkPayload,
    response: Response,
    user: CurrentUser = Depends(require_admin),
):
    if not user.is_network_admin:
        raise HTTPException(
            status_code=403,
            detail="需要部署网络管理员权限；普通管理员不能修改全服务私网例外",
        )
    response.headers["Cache-Control"] = "no-store"
    try:
        policy = PrivateOrigins.model_validate(
            payload.model_dump(exclude={"expected_version"})
        )
        result = save_deployment_network(
            agent_dependencies.bot_manager.settings_store,
            policy,
            expected_version=payload.expected_version,
            updated_by="\0".join((user.issuer, user.tenant_id, user.subject)),
        )
    except NetworkSettingsConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except NetworkConfigurationError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    agent_dependencies._write_agent_audit(
        user,
        action="network.deployment.update",
        bot_id="network_policy",
        metadata={
            "version": result["version"],
            "extension_origin_count": len(policy.extension_private_origins),
            "web_origin_count": len(policy.web_private_origins),
        },
    )
    return result


@router.get("/config")
def get_llm_config(_user=Depends(require_admin)):
    """获取大模型配置（API Key 脱敏）与支持的供应商列表。"""
    return {
        "config": agent_dependencies.bot_manager.get_masked_llm_config(),
        "providers": SUPPORTED_PROVIDERS,
    }


@router.get("/templates")
def list_bot_templates():
    """获取预设智能体角色模板。"""
    return {"success": True, "templates": BOT_PRESET_TEMPLATES}


@router.get("/security/high-risk-keywords")
def get_high_risk_keywords():
    """获取高危破坏性接口安全拦截规则与关键词。"""
    return {
        "success": True,
        "keywords": agent_dependencies.bot_manager.get_high_risk_keywords(),
        "default_keywords": HIGH_RISK_API_KEYWORDS,
    }


@router.post("/security/high-risk-keywords")
def update_high_risk_keywords(
    payload: HighRiskKeywordsPayload,
    user: CurrentUser = Depends(require_admin),
):
    """更新高危破坏性接口拦截关键词。"""
    updated = agent_dependencies.bot_manager.set_high_risk_keywords(
        payload.keywords,
        actor_subject=user.subject,
        issuer=user.issuer,
        tenant_id=user.tenant_id,
    )
    return {"success": True, "keywords": updated}


@router.get("/security/approval-policy")
def get_approval_policy(user: CurrentUser = Depends(current_user)):
    """获取高危审批的短等原地继续时间与持久化有效期全局策略。"""
    db_path = getattr(getattr(agent_dependencies.bot_manager, "metadata_store", None), "path", None)
    policy = load_approval_policy(
        db_path, issuer=user.issuer, tenant_id=user.tenant_id
    )
    return {"success": True, "policy": policy.model_dump(mode="json")}


@router.put("/security/approval-policy")
def update_approval_policy(
    payload: ApprovalPolicyConfig,
    user: CurrentUser = Depends(require_admin),
):
    """更新高危审批全局策略（短等秒数与持久有效期小时数，0 表示永不过期）。"""
    db_path = getattr(getattr(agent_dependencies.bot_manager, "metadata_store", None), "path", None)
    save_approval_policy(
        payload,
        actor_subject=user.subject,
        issuer=user.issuer,
        tenant_id=user.tenant_id,
        db_path=db_path,
    )
    agent_dependencies._write_agent_audit(
        user,
        action="agent.approval_policy.update",
        bot_id="approval_policy",
        metadata=payload.model_dump(mode="json"),
    )
    return {"success": True, "policy": payload.model_dump(mode="json")}


@router.post("/config")
def save_llm_config(
    payload: LLMConfigPayload,
    _user=Depends(require_admin),
):
    """保存大模型连接配置。"""
    existing = agent_dependencies.bot_manager.get_llm_config()
    api_key = payload.api_key.strip() if payload.api_key is not None else ""
    if not api_key and existing.api_key and payload.provider == existing.provider:
        api_key = existing.api_key

    new_config = LLMConfig(
        provider=payload.provider,
        model_name=payload.model_name.strip(),
        base_url=payload.base_url.strip(),
        api_key=api_key,
        temperature=payload.temperature,
        max_steps=(
            payload.max_steps
            if payload.max_steps is not None
            else DEFAULT_STREAM_MAX_STEPS
        ),
        context_budget=(
            payload.context_budget
            if payload.context_budget is not None
            else DEFAULT_WORKING_MEMORY_CHAR_BUDGET
        ),
        max_context_turns=(
            payload.max_context_turns
            if payload.max_context_turns is not None
            else DEFAULT_WORKING_MEMORY_TURNS
        ),
        summary_model_name=(
            payload.summary_model_name.strip()
            if payload.summary_model_name is not None
            else getattr(existing, "summary_model_name", "")
        ),
        topic_idle_timeout_minutes=(
            payload.topic_idle_timeout_minutes
            if payload.topic_idle_timeout_minutes is not None
            else getattr(existing, "topic_idle_timeout_minutes", DEFAULT_TOPIC_IDLE_TIMEOUT_MINUTES)
        ),
    )
    agent_dependencies.bot_manager.save_llm_config(new_config)
    return {
        "success": True,
        "config": agent_dependencies.bot_manager.get_masked_llm_config(),
    }


@router.post("/config/test")
def test_llm_connection(_user=Depends(require_admin)):
    """测试当前大模型连通性。"""
    config = agent_dependencies.bot_manager.get_llm_config()
    model = None
    try:
        model = agent_dependencies.agent_engine.create_model(config)
        response = model([{"role": "user", "content": "Ping"}])
        text = str(response) if hasattr(response, "__str__") else "OK"
        return {
            "success": True,
            "message": "大模型连接成功！",
            "response": text[:100],
        }
    except Exception as exc:
        return {"success": False, "error": f"连接失败: {exc}"}
    finally:
        if model is not None and getattr(model, "_owns_client", False):
            client = getattr(model, "client", None)
            close_fn = getattr(client, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:
                    pass


def _validate_model_base_url(base_url: str) -> str:
    """校验模型出站地址并转换为 HTTP 异常。"""
    try:
        return model_url_guard.validate_model_base_url(base_url)
    except model_url_guard.UnsafeModelUrlError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


def _is_local_model_base_url(base_url: str) -> bool:
    return model_url_guard.is_local_model_base_url(base_url)


def _is_official_model_base_url(provider: str, base_url: str) -> bool:
    return model_url_guard.is_official_model_base_url(provider, base_url)


def _validate_model_override_for_persistence(
    model_override: Optional[Dict[str, Any]],
    user: CurrentUser,
) -> Optional[Dict[str, Any]]:
    """持久化智能体前校验自定义模型地址和 API Key。"""
    if not model_override:
        return model_override
    base_url = str(model_override.get("base_url") or "").strip()
    if not base_url:
        return model_override
    _validate_model_base_url(base_url)
    provider = str(
        model_override.get("provider")
        or agent_dependencies.bot_manager.get_llm_config().provider
        or ""
    ).lower()
    trusted_target = _is_local_model_base_url(base_url) or _is_official_model_base_url(
        provider,
        base_url,
    )
    if not user.is_admin and not trusted_target:
        api_key = str(model_override.get("api_key") or "").strip()
        if not api_key or "..." in api_key:
            raise HTTPException(
                status_code=403,
                detail="普通用户使用自定义模型地址时必须在智能体模型配置中提供自己的 API Key",
            )
    return model_override


@router.post("/models")
@router.get("/models")
def fetch_available_models(
    payload: Optional[FetchModelsPayload] = None,
    user: CurrentUser = Depends(current_user),
):
    """探测模型提供商的可用模型列表。"""
    config = agent_dependencies.bot_manager.get_llm_config()
    provider = (payload.provider if payload and payload.provider else config.provider) or "deepseek"

    if payload and payload.base_url is not None:
        base_url = payload.base_url.strip()
    else:
        base_url = (config.base_url or "").strip()

    requested_key = payload.api_key.strip() if payload and payload.api_key is not None else ""
    has_user_key = bool(requested_key and "..." not in requested_key)
    config_provider = str(getattr(config, "provider", "") or "").strip().lower()
    effective_provider = str(provider or "").strip().lower()
    config_base_url = str(getattr(config, "base_url", "") or "").strip().rstrip("/")
    requested_base_url = base_url.rstrip("/")
    if has_user_key:
        api_key = requested_key
    elif (
        effective_provider == config_provider
        and (
            not payload
            or payload.base_url is None
            or requested_base_url == config_base_url
        )
    ):
        api_key = config.api_key
    else:
        api_key = ""

    from core.agent.providers import get_provider_spec, model_discovery_urls

    spec = get_provider_spec(provider)
    preset_models = list(spec.models) if spec else []

    is_official_target = not base_url or _is_official_model_base_url(provider, base_url)
    is_official_or_local = is_official_target or _is_local_model_base_url(base_url)
    if not user.is_admin and base_url and not is_official_or_local and not has_user_key:
        return {
            "success": True,
            "models": preset_models,
            "source": "preset",
            "message": "普通用户探测自定义地址必须提供自己的 API Key，已返回推荐模型列表",
        }

    if not base_url:
        return {
            "success": True,
            "models": preset_models,
            "source": "preset",
            "message": "Base URL 为空，返回该提供商默认推荐模型列表",
        }

    normalized_base = _validate_model_base_url(base_url)
    candidates = model_discovery_urls(provider, normalized_base)

    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    found_models = []
    last_error = None

    for url in candidates:
        try:
            response = requests.get(
                url,
                headers=headers,
                timeout=(3, 6),
                allow_redirects=False,
            )
            if response.status_code == 200:
                data = response.json()
                items = []
                if isinstance(data, dict):
                    if isinstance(data.get("data"), list):
                        items = data["data"]
                    elif isinstance(data.get("models"), list):
                        items = data["models"]
                elif isinstance(data, list):
                    items = data

                for item in items:
                    if isinstance(item, dict):
                        model_id = item.get("id") or item.get("name") or item.get("model")
                        if model_id and isinstance(model_id, str):
                            found_models.append(model_id)
                    elif isinstance(item, str):
                        found_models.append(item)
                if found_models:
                    break
            else:
                last_error = f"HTTP {response.status_code}: {response.text[:100]}"
        except Exception as exc:
            last_error = str(exc)

    if found_models:
        seen = set()
        deduped = []
        for model in found_models:
            if model not in seen:
                seen.add(model)
                deduped.append(model)
        return {
            "success": True,
            "models": deduped,
            "source": "remote",
            "message": f"成功从远程探测到 {len(deduped)} 个可用模型",
        }

    return {
        "success": False,
        "models": preset_models,
        "source": "fallback",
        "error": last_error or "未探测到模型列表",
        "message": f"远程探测未响应（{last_error or '接口无返回'}），已呈现官方推荐常用模型",
    }


__all__ = [
    "_is_local_model_base_url",
    "_is_official_model_base_url",
    "_validate_model_base_url",
    "_validate_model_override_for_persistence",
    "fetch_available_models",
    "get_capability_catalog",
    "get_high_risk_keywords",
    "get_llm_config",
    "list_bot_templates",
    "save_llm_config",
    "set_capability_policy",
    "test_llm_connection",
    "update_deployment_network",
    "update_high_risk_keywords",
]
