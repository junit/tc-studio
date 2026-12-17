"""智能体定义与生命周期 REST 路由。"""

from __future__ import annotations

import re
import uuid

from fastapi import APIRouter, Depends, HTTPException, Query

from core.agent.bot_manager import BotIdConflict, ResourceQuotaExceeded
from core.auth import CurrentUser, current_user

from . import agent_dependencies
from .agent_dependencies import (
    require_bot_access,
    require_bot_definition_editor,
    require_scoped_admin,
)
from .agent_runtime_routes import _validate_model_override_for_persistence
from .agent_schemas import (
    CreateBotPayload,
    GeneratePreviewPayload,
    TransferBotOwnershipPayload,
    UpdateBotPayload,
)


router = APIRouter()


@router.get("/bots")
def list_bots(user: CurrentUser = Depends(current_user)):
    """获取当前用户可见的智能体实例列表"""
    bots = agent_dependencies.bot_manager.list_bots(user_id=user.subject)
    if not user.is_admin:
        bots = [
            bot
            for bot in bots
            if bot.get("visibility") == "public" or bot.get("owner_id") == user.subject
        ]
    return {"bots": bots}


@router.post("/bots/generate-preview")
def generate_bot_preview(payload: GeneratePreviewPayload):
    """根据智能体名称与目标，智能预生成人设、图标与 ID"""
    profile = agent_dependencies.bot_manager.generate_bot_profile(
        payload.name,
        payload.goal or "",
        service_scope=payload.service_scope,
    )
    return {"success": True, "profile": profile}


@router.post("/bots")
def create_bot(
    payload: CreateBotPayload,
    user: CurrentUser = Depends(current_user),
):
    """新建智能体（支持仅填名称与目标，AI 自动生成人设、ID 与个性化推荐指令）"""
    target_id = payload.id
    target_avatar = payload.avatar
    target_desc = payload.description
    target_prompt = payload.base_prompt
    target_suggested_prompts = payload.suggested_prompts
    requested_scope = (payload.service_scope or "").strip().lower()
    target_service_scope = requested_scope if requested_scope and requested_scope != "auto" else ""

    if not target_id or not target_prompt or not target_avatar or not target_suggested_prompts or not target_service_scope:
        profile = agent_dependencies.bot_manager.generate_bot_profile(
            payload.name,
            payload.goal or "",
            service_scope=payload.service_scope,
        )
        if not target_id:
            target_id = profile["id"]
        if not target_avatar:
            target_avatar = profile["avatar"]
        if not target_desc:
            target_desc = profile["description"]
        if not target_prompt:
            target_prompt = profile["base_prompt"]
        if not target_suggested_prompts:
            target_suggested_prompts = profile.get("suggested_prompts", [])
        if not target_service_scope:
            target_service_scope = profile.get("service_scope") or "all"

    if not target_id or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", str(target_id)):
        raise HTTPException(
            status_code=422,
            detail="智能体 ID 只能包含字母、数字、下划线和连字符，长度为 1-64",
        )

    _validate_model_override_for_persistence(payload.model_override, user)
    requested_id = str(target_id)
    bot = None
    for attempt in range(8):
        if attempt == 0:
            candidate_id = requested_id
        else:
            suffix = uuid.uuid4().hex[:8]
            candidate_id = f"{requested_id[:64 - len(suffix) - 1]}_{suffix}"
        if agent_dependencies.bot_manager.get_bot(candidate_id):
            continue
        try:
            bot = agent_dependencies.bot_manager.create_bot(
                bot_id=candidate_id,
                name=payload.name,
                avatar=target_avatar or "🤖",
                description=target_desc or "",
                base_prompt=target_prompt,
                suggested_prompts=target_suggested_prompts,
                service_scope=target_service_scope or "all",
                model_override=payload.model_override,
                owner_id=None if user.claims.get("mode") == "disabled" else user.subject,
                issuer=user.issuer,
                tenant_id=user.tenant_id,
            )
            break
        except BotIdConflict:
            continue
        except ResourceQuotaExceeded as exc:
            raise HTTPException(status_code=429, detail=str(exc)) from exc
    if bot is None:
        raise HTTPException(status_code=409, detail="智能体 ID 创建冲突，请稍后重试")
    return {"success": True, "bot": _format_bot_response(bot)}


def _format_bot_response(bot):
    """格式化智能体返回体，包含资产与运行期上下文透视。"""
    data = bot.model_dump()
    data["model_override"] = agent_dependencies.bot_manager.mask_bot_model_override(
        bot.id, data.get("model_override")
    )
    data["permissions"] = {
        "can_edit_definition": agent_dependencies.bot_manager.can_edit_bot_definition(bot),
    }
    data["script_skills"] = [
        skill.model_dump()
        for skill in agent_dependencies.bot_manager.list_script_skills(bot.id)
    ]
    data["memories"] = [
        memory.model_dump()
        for memory in agent_dependencies.bot_manager.list_memories(bot.id)
    ]
    history_page = agent_dependencies.bot_manager.get_history_paged(bot.id, limit=500)
    history = history_page["history"]
    total_history_count = int(history_page["total"])
    data["history_count"] = total_history_count
    data["assembled_prompt"] = agent_dependencies.agent_engine.assemble_system_prompt(bot)
    if not data.get("suggested_prompts"):
        data["suggested_prompts"] = agent_dependencies.bot_manager.infer_suggested_prompts(
            bot.name,
            bot.description,
            bot.base_prompt,
            service_scope=bot.service_scope,
        )

    from core.agent.capabilities import (
        _scope_capability_snapshot_for_bot,
        bot_allowed_services,
        load_capability_snapshot,
        normalize_bot_service_scope,
    )
    from core.registry import registry

    scoped_snapshot = _scope_capability_snapshot_for_bot(
        load_capability_snapshot(agent_dependencies.bot_manager),
        bot,
    )
    norm_scope = normalize_bot_service_scope(bot)
    allowed_svcs = bot_allowed_services(bot)
    is_lite = norm_scope == "none"
    visible_services = (
        []
        if is_lite
        else (registry.get_services_summary(allowed_services=allowed_svcs).get("services") or [])
    )
    data["runtime_profile"] = {
        "mode": "lightweight" if is_lite else ("scoped" if allowed_svcs is not None else "full"),
        "service_scope": norm_scope,
        "uses_sandbox": not is_lite,
        "cloud_enabled": scoped_snapshot.enabled("cloud", "agent"),
        "delegation_enabled": scoped_snapshot.enabled("delegation", "agent"),
        "script_skills_enabled": scoped_snapshot.enabled("script_skills", "agent"),
        "visible_services": [
            {
                "id": str(s.get("id") or ""),
                "name": str(s.get("name") or s.get("id") or ""),
                "short_name": str(s.get("short_name") or s.get("name") or ""),
                "protocol": str(s.get("protocol") or ""),
                "api_count": int(s.get("api_count", 0) or 0),
            }
            for s in visible_services
        ],
        "visible_apis_count": sum(int(s.get("api_count", 0) or 0) for s in visible_services),
    }

    try:
        from core.agent.memory import memory_manager

        llm_config = agent_dependencies.bot_manager.get_llm_config()
        effective_budget = (
            getattr(bot, "context_budget", None)
            or getattr(llm_config, "context_budget", None)
            or 32000
        )
        effective_turns = (
            getattr(bot, "max_context_turns", None)
            or getattr(llm_config, "max_context_turns", None)
            or 25
        )
        saved_state = (
            {}
            if is_lite
            else agent_dependencies.agent_engine._get_sandbox(
                agent_dependencies.agent_engine._sandbox_key(bot.id)
            )
        )
        uploads_dir = agent_dependencies.bot_manager._uploads_dir(bot.id)

        context = memory_manager.build_hierarchical_context(
            bot_id=bot.id,
            bot=bot,
            user_message="[实时全量透视示例：当前会话状态探查]",
            all_history=history,
            saved_state=saved_state,
            attachments=[],
            system_prompt=data["assembled_prompt"],
            manager=agent_dependencies.bot_manager,
            uploads_dir=uploads_dir,
            context_budget=effective_budget,
            max_context_turns=effective_turns,
            capability_snapshot=scoped_snapshot,
            exclude_current_user=False,
            read_only=True,
        )

        preview_sections: list[str] = []
        bg = (getattr(context, "background_summary", "") or "").strip()
        if bg:
            preview_sections.append(bg)
        wm = getattr(context, "working_messages", None) or []
        if wm:
            formatted_wm = "\n\n".join(
                f"{'用户' if item.get('role') == 'user' else '助手'}: {item.get('content', '')}"
                for item in wm
            )
            preview_sections.append(
                f"## 💬 近期高保真交互记录 (Layer 1: Working Memory)\n{formatted_wm}"
            )
        if context.task_prompt:
            preview_sections.append(context.task_prompt)
        assembled_preview = "\n\n".join(preview_sections)

        data["hierarchical_memory"] = {
            "working_memory_turns": context.working_memory_turns,
            "working_memory_chars": context.working_memory_chars,
            "context_budget": effective_budget,
            "max_context_turns": effective_turns,
            "compacted_history_count": context.compacted_history_count,
            "running_summary": context.running_summary,
            "entities_catalog": context.entities_catalog,
            "runtime_variables": context.runtime_variables,
            "total_history_count": total_history_count,
            "assembled_task_prompt": assembled_preview,
            "active_topic_id": getattr(context, "active_topic_id", None),
            "compaction_mode": getattr(context, "compaction_mode", "none"),
            "static_system_prompt_chars": len(data["assembled_prompt"] or ""),
        }
    except Exception as exc:
        agent_dependencies.logger.warning(
            "Failed to build hierarchical memory preview for bot %s: %s",
            bot.id,
            exc,
        )
        data["hierarchical_memory"] = None

    return data


@router.get(
    "/bots/{bot_id}",
    dependencies=[Depends(require_bot_access)],
)
def get_bot(bot_id: str):
    """获取智能体详情与全量资产统计"""
    bot = agent_dependencies.bot_manager.get_bot(bot_id)
    if not bot:
        raise HTTPException(status_code=404, detail="智能体不存在")
    return {"bot": _format_bot_response(bot)}


@router.post(
    "/bots/{bot_id}/suggested-prompts",
    dependencies=[Depends(require_bot_definition_editor)],
)
def refresh_bot_suggested_prompts(bot_id: str):
    """根据智能体人设，通过大模型动态重新生成推荐指令（换一换）"""
    bot = agent_dependencies.bot_manager.get_bot(bot_id)
    if not bot:
        raise HTTPException(status_code=404, detail="智能体不存在")
    prompts = agent_dependencies.bot_manager.generate_bot_suggested_prompts(
        bot_id,
        force_refresh=True,
    )
    return {"success": True, "suggested_prompts": prompts}


@router.post(
    "/bots/{bot_id}/ownership",
    dependencies=[Depends(require_scoped_admin)],
)
def transfer_bot_ownership(
    bot_id: str,
    payload: TransferBotOwnershipPayload,
    user: CurrentUser = Depends(current_user),
):
    """管理员显式认领或转移历史 ownerless 私有智能体。"""
    bot = agent_dependencies.bot_manager.get_bot(bot_id)
    if not bot:
        raise HTTPException(status_code=404, detail="智能体不存在")
    if bot.visibility == "public":
        raise HTTPException(status_code=400, detail="公共智能体无需设置 owner")
    bot.owner_id = payload.owner_id.strip()
    agent_dependencies.bot_manager.save_bot(bot)
    agent_dependencies._write_agent_audit(
        user,
        action="agent.bot.ownership_transfer",
        bot_id=bot_id,
        metadata={"owner_subject": bot.owner_id},
    )
    return {"success": True, "bot": _format_bot_response(bot)}


@router.put(
    "/bots/{bot_id}",
    dependencies=[Depends(require_bot_definition_editor)],
)
def update_bot(
    bot_id: str,
    payload: UpdateBotPayload,
    user: CurrentUser = Depends(current_user),
):
    """更新智能体设定"""
    bot = agent_dependencies.bot_manager.get_bot(bot_id)
    if not bot:
        raise HTTPException(status_code=404, detail="智能体不存在")

    if bot.readonly_definition:
        if payload.base_prompt is not None and payload.base_prompt != bot.base_prompt:
            raise HTTPException(status_code=400, detail="内置智能体基础设定受系统保护，不可修改")
        if payload.name is not None and payload.name != bot.name:
            raise HTTPException(status_code=400, detail="内置智能体名称受系统保护，不可修改")
        if payload.avatar is not None and payload.avatar != bot.avatar:
            raise HTTPException(status_code=400, detail="内置智能体头像受系统保护，不可修改")
        if payload.description is not None and payload.description != bot.description:
            raise HTTPException(status_code=400, detail="内置智能体描述受系统保护，不可修改")

    if payload.name is not None:
        bot.name = payload.name
    if payload.avatar is not None:
        bot.avatar = payload.avatar
    if payload.description is not None:
        bot.description = payload.description
    if payload.base_prompt is not None:
        bot.base_prompt = payload.base_prompt
    if payload.service_scope is not None and payload.service_scope != "auto":
        if bot.readonly_definition and payload.service_scope != bot.service_scope:
            raise HTTPException(status_code=400, detail="内置智能体能力域受系统保护，不可修改")
        bot.service_scope = payload.service_scope
    if payload.model_override is not None:
        override_to_validate = dict(payload.model_override)
        raw_ov_key = str(override_to_validate.get("api_key") or "").strip()
        if (not raw_ov_key or "..." in raw_ov_key or raw_ov_key == "***") and isinstance(
            bot.model_override, dict
        ):
            existing_base = str(bot.model_override.get("base_url") or "").strip()
            new_base = str(override_to_validate.get("base_url") or "").strip()
            saved_key = agent_dependencies.bot_manager.get_bot_model_api_key(bot_id)
            if saved_key and new_base == existing_base:
                override_to_validate["api_key"] = saved_key
        _validate_model_override_for_persistence(override_to_validate, user)
        bot.model_override = payload.model_override
    agent_dependencies.bot_manager.save_bot(bot)
    return {"success": True, "bot": _format_bot_response(bot)}


@router.delete(
    "/bots/{bot_id}",
    dependencies=[Depends(require_bot_definition_editor)],
)
def delete_bot(bot_id: str):
    """删除智能体并彻底清理相关数据与运行任务"""
    bot = agent_dependencies.bot_manager.get_bot(bot_id)
    if bot and (bot.is_default or bot.readonly_definition):
        raise HTTPException(status_code=400, detail="默认智能体受系统内置保护，无法删除")
    agent_dependencies.agent_run_manager.stop_all_runs(bot_id)
    deleted = agent_dependencies.bot_manager.delete_bot(bot_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="智能体不存在")
    return {"success": True}


@router.get(
    "/bots/{bot_id}/history",
    dependencies=[Depends(require_bot_access)],
)
def get_bot_history(
    bot_id: str,
    limit: int = Query(default=50, ge=1, le=500),
    before_id: str | None = Query(default=None),
    user: CurrentUser = Depends(current_user),
):
    """获取会话历史，支持按 before_id 向上分页。"""
    return agent_dependencies.bot_manager.get_history_paged(
        bot_id,
        limit=limit,
        before_id=before_id,
        user_id=user.subject,
    )


@router.delete(
    "/bots/{bot_id}/history",
    dependencies=[Depends(require_bot_access)],
)
def clear_bot_history(
    bot_id: str,
    delete_files: bool = Query(default=True),
    user: CurrentUser = Depends(current_user),
):
    """清空会话历史并同步清理物理磁盘上的上传附件。"""
    with agent_dependencies.bot_manager._history_storage_lock(bot_id, user.subject):
        agent_dependencies.agent_run_manager.stop_run(
            bot_id,
            user.subject,
            user.issuer,
            user.tenant_id,
        )
        agent_dependencies.bot_manager.clear_history(
            bot_id,
            delete_files=delete_files,
            user_id=user.subject,
        )
    return {"success": True}


__all__ = [
    "_format_bot_response",
    "clear_bot_history",
    "create_bot",
    "delete_bot",
    "generate_bot_preview",
    "get_bot",
    "get_bot_history",
    "list_bots",
    "refresh_bot_suggested_prompts",
    "transfer_bot_ownership",
    "update_bot",
]
