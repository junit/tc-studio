"""Memory, guideline, and script-skill lifecycle routes for agent bots."""

from __future__ import annotations

import json

from fastapi import APIRouter, Depends, HTTPException, Query

from core.agent.bot_manager import ResourceQuotaExceeded
from core.agent.risk import matching_confirmation_paths, resolve_api
from core.agent.tools import RunScriptSkillTool, _validate_skill_ast
from core.auth import CurrentUser, current_user, require_operator
from core.tim_client import TimClient

from . import agent_dependencies
from .agent_dependencies import (
    require_bot_access,
    require_bot_definition_editor,
)
from .agent_schemas import (
    BatchDeleteGuidelinesPayload,
    BatchDeleteMemoriesPayload,
    GuidelineCreatePayload,
    GuidelineReplacePayload,
    MemoryPayload,
    RollbackSkillPayload,
    RunScriptSkillPayload,
    SaveScriptSkillPayload,
)

router = APIRouter()


@router.get(
    "/bots/{bot_id}/memory",
    dependencies=[Depends(require_bot_access)],
)
def list_bot_memories(bot_id: str):
    """获取指定智能体的长期记忆"""
    return {
        "memories": [
            item.model_dump()
            for item in agent_dependencies.bot_manager.list_memories(bot_id)
        ]
    }


@router.post(
    "/bots/{bot_id}/memory",
    dependencies=[Depends(require_bot_access)],
)
def add_or_update_memory(
    bot_id: str,
    payload: MemoryPayload,
):
    """保存或更新长期记忆"""
    try:
        item = agent_dependencies.bot_manager.save_memory(
            bot_id,
            payload.key,
            payload.content,
        )
    except ResourceQuotaExceeded as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    return {"success": True, "memory": item.model_dump()}


@router.delete(
    "/bots/{bot_id}/memory/{key}",
    dependencies=[Depends(require_bot_access)],
)
def delete_memory(bot_id: str, key: str):
    """删除长期记忆"""
    removed = agent_dependencies.bot_manager.delete_memory(bot_id, key)
    return {"success": removed}


@router.post(
    "/bots/{bot_id}/memories/batch-delete",
    dependencies=[Depends(require_bot_access)],
)
def batch_delete_memories(
    bot_id: str,
    payload: BatchDeleteMemoriesPayload,
    user: CurrentUser = Depends(current_user),
):
    """批量删除长期事实记忆"""
    requested = list(dict.fromkeys(str(k).strip() for k in payload.keys if str(k).strip()))
    deleted_keys: list[str] = []
    not_found_keys: list[str] = []
    for k in requested:
        if agent_dependencies.bot_manager.delete_memory(bot_id, k):
            deleted_keys.append(k)
        else:
            not_found_keys.append(k)
    agent_dependencies._write_agent_audit(
        user,
        action="agent.memory.batch_delete",
        bot_id=bot_id,
        metadata={"requested_count": len(requested), "deleted_count": len(deleted_keys)},
    )
    return {
        "success": True,
        "deleted_keys": deleted_keys,
        "deleted_count": len(deleted_keys),
        "not_found_keys": not_found_keys,
    }


@router.get(
    "/bots/{bot_id}/guidelines",
    dependencies=[Depends(require_bot_access)],
)
def list_bot_guidelines(bot_id: str):
    """获取指定智能体的提示词自我强化准则"""
    bot = agent_dependencies.bot_manager.get_bot(bot_id)
    if not bot:
        raise HTTPException(status_code=404, detail="智能体不存在")
    return {"guidelines": [item.model_dump() for item in bot.learned_guidelines]}


@router.post(
    "/bots/{bot_id}/guidelines",
    dependencies=[Depends(require_bot_definition_editor)],
)
def add_guideline(
    bot_id: str,
    payload: GuidelineCreatePayload,
):
    """手动或代添加行为准则"""
    try:
        guideline = agent_dependencies.bot_manager.add_learned_guideline(
            bot_id,
            payload.instruction,
            payload.reason or "",
        )
    except ResourceQuotaExceeded as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if not guideline:
        raise HTTPException(status_code=404, detail="智能体不存在")
    return {"success": True, "guideline": guideline.model_dump()}


@router.put(
    "/bots/{bot_id}/guidelines/{guideline_id}",
    dependencies=[Depends(require_bot_definition_editor)],
)
def replace_guideline(
    bot_id: str,
    guideline_id: str,
    payload: GuidelineReplacePayload,
):
    """替换某条增强准则并校验读取时的旧内容"""
    try:
        guideline = agent_dependencies.bot_manager.replace_learned_guideline(
            bot_id,
            guideline_id,
            payload.instruction,
            payload.reason or "",
            expected_instruction=payload.expected_instruction,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if guideline is None:
        raise HTTPException(status_code=404, detail="行为准则不存在")
    return {"success": True, "guideline": guideline.model_dump()}


@router.delete(
    "/bots/{bot_id}/guidelines/{guideline_id}",
    dependencies=[Depends(require_bot_definition_editor)],
)
def delete_guideline(bot_id: str, guideline_id: str):
    """删除某条增强准则"""
    removed = agent_dependencies.bot_manager.remove_learned_guideline(
        bot_id,
        guideline_id,
    )
    return {"success": removed}


@router.post(
    "/bots/{bot_id}/guidelines/batch-delete",
    dependencies=[Depends(require_bot_definition_editor)],
)
def batch_delete_guidelines(
    bot_id: str,
    payload: BatchDeleteGuidelinesPayload,
    user: CurrentUser = Depends(current_user),
):
    """批量删除行为准则"""
    requested = list(dict.fromkeys(str(g).strip() for g in payload.guideline_ids if str(g).strip()))
    deleted_ids: list[str] = []
    not_found_ids: list[str] = []
    for gid in requested:
        if agent_dependencies.bot_manager.remove_learned_guideline(bot_id, gid):
            deleted_ids.append(gid)
        else:
            not_found_ids.append(gid)
    agent_dependencies._write_agent_audit(
        user,
        action="agent.guideline.batch_delete",
        bot_id=bot_id,
        metadata={"requested_count": len(requested), "deleted_count": len(deleted_ids)},
    )
    return {
        "success": True,
        "deleted_ids": deleted_ids,
        "deleted_count": len(deleted_ids),
        "not_found_ids": not_found_ids,
    }


@router.get(
    "/bots/{bot_id}/script-skills",
    dependencies=[Depends(require_bot_access)],
)
def list_bot_skills(bot_id: str):
    """获取指定智能体沉淀的技能列表"""
    skills = agent_dependencies.bot_manager.list_script_skills(bot_id)
    return {"script_skills": [skill.model_dump() for skill in skills]}


@router.post(
    "/bots/{bot_id}/script-skills",
    dependencies=[Depends(require_bot_access)],
)
def create_or_save_script_skill(
    bot_id: str,
    payload: SaveScriptSkillPayload,
):
    """保存通过静态检查的脚本，保存不代表业务验证通过。"""
    bot = agent_dependencies.bot_manager.get_bot(bot_id)
    if not bot:
        raise HTTPException(status_code=404, detail="智能体不存在")
    try:
        _validate_skill_ast(payload.python_code)
    except (SyntaxError, ValueError) as exc:
        raise HTTPException(
            status_code=400,
            detail=f"技能代码预检失败: {exc}",
        ) from exc
    try:
        skill = agent_dependencies.bot_manager.save_script_skill(
            bot_id=bot_id,
            name=payload.name,
            description=payload.description,
            code=payload.python_code,
            input_schema=payload.input_schema,
            schema_format=payload.schema_format,
            expected_revision=payload.expected_revision,
        )
    except ValueError as exc:
        from core.extensions.store import ExtensionConflict

        raise HTTPException(
            status_code=409 if isinstance(exc, ExtensionConflict) else 422,
            detail=str(exc),
        ) from exc
    return {"success": True, "skill": skill.model_dump()}


@router.get(
    "/bots/{bot_id}/script-skills/{name}",
    dependencies=[Depends(require_bot_access)],
)
def get_bot_skill(bot_id: str, name: str):
    """获取指定技能代码与入参"""
    skill = agent_dependencies.bot_manager.get_script_skill(bot_id, name)
    if not skill:
        raise HTTPException(status_code=404, detail="技能不存在")
    return {"skill": skill.model_dump()}


@router.get(
    "/bots/{bot_id}/script-skills/{name}/versions",
    dependencies=[Depends(require_bot_access)],
)
def list_bot_skill_versions(bot_id: str, name: str):
    return {
        "versions": [
            {
                key: value
                for key, value in version.items()
                if key not in {"code_uri", "code_sha256"}
            }
            for version in agent_dependencies.bot_manager.list_script_skill_versions(
                bot_id,
                name,
            )
        ]
    }


@router.get(
    "/bots/{bot_id}/script-skills/{name}/versions/{revision}",
    dependencies=[Depends(require_bot_access)],
)
def read_script_skill_version(bot_id: str, name: str, revision: int):
    from core.extensions.skill_review import script_skill_version
    from core.extensions.store import ExtensionNotFound

    try:
        with agent_dependencies.bot_manager._history_storage_lock(bot_id):
            version, code = script_skill_version(
                agent_dependencies.bot_manager,
                bot_id,
                name,
                revision,
            )
        metadata = {
            key: value
            for key, value in version.items()
            if key not in {"code_uri", "code_sha256"}
        }
        return {"skill": {**metadata, "code": code}}
    except ExtensionNotFound as exc:
        raise HTTPException(404, detail=str(exc)) from exc
    except (OSError, ValueError) as exc:
        raise HTTPException(422, detail=str(exc)) from exc


@router.post(
    "/bots/{bot_id}/script-skills/{name}/rollback",
    dependencies=[Depends(require_bot_access)],
)
def rollback_bot_skill(
    bot_id: str,
    name: str,
    payload: RollbackSkillPayload,
):
    from core.extensions.store import ExtensionConflict

    try:
        skill = agent_dependencies.bot_manager.rollback_script_skill(
            bot_id,
            name,
            payload.revision,
            payload.expected_revision,
        )
        return {"success": True, "skill": skill.model_dump()}
    except ValueError as exc:
        raise HTTPException(
            status_code=409 if isinstance(exc, ExtensionConflict) else 422,
            detail=str(exc),
        ) from exc


@router.delete(
    "/bots/{bot_id}/script-skills/{name}/versions/{revision}",
    dependencies=[Depends(require_bot_access)],
)
def archive_bot_skill_version(bot_id: str, name: str, revision: int):
    """Explicitly release one historical script version and keep the current one."""
    if revision < 1:
        raise HTTPException(status_code=422, detail="版本必须为正整数")
    try:
        agent_dependencies.bot_manager.archive_script_skill_version(
            bot_id,
            name,
            revision,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"success": True}


@router.get(
    "/bots/{bot_id}/script-skills/{name}/package-draft",
    dependencies=[Depends(require_bot_access)],
)
def script_skill_package_draft(
    bot_id: str,
    name: str,
    revision: int = Query(ge=1),
):
    from core.extensions.bundles import package_name_from
    from core.extensions.skill_review import script_skill_version
    from core.extensions.store import ExtensionNotFound

    try:
        with agent_dependencies.bot_manager._history_storage_lock(bot_id):
            metadata, code = script_skill_version(
                agent_dependencies.bot_manager,
                bot_id,
                name,
                revision,
            )
    except ExtensionNotFound as exc:
        raise HTTPException(404, str(exc)) from None
    except (OSError, ValueError) as exc:
        raise HTTPException(422, str(exc)) from None

    package_name = package_name_from(name)
    markdown = (
        "---\nname: "
        + json.dumps(package_name, ensure_ascii=False)
        + "\ndescription: "
        + json.dumps(
            metadata.get("description") or name,
            ensure_ascii=False,
        )
        + "\n---\n\n# "
        + package_name
        + "\n\n调用 scripts/"
        + name
        + ".py；参数契约如下。\n\n```json\n"
        + json.dumps(
            {
                "schema_format": metadata.get("schema_format"),
                "input_schema": metadata.get("input_schema", {}),
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n```\n\n"
        + "Python 使用平台受控运行时；包内文件通过 read_package_file(path, encoding='utf-8') 读取。\n"
        + "发布前请检查说明、参数和平台工具依赖。\n"
    )
    return {
        "markdown": markdown,
        "files": {"scripts/" + name + ".py": code},
        "source_revision": revision,
        "state": "draft",
    }


@router.post(
    "/bots/{bot_id}/script-skills/{name}/run",
    dependencies=[
        Depends(require_bot_access),
        Depends(require_operator),
    ],
)
def run_bot_skill(
    bot_id: str,
    name: str,
    payload: RunScriptSkillPayload,
    _user=Depends(require_operator),
):
    """手动测试运行某个技能"""
    tim_client = TimClient()
    approved_paths = {
        path.strip().lower()
        for path in payload.approved_high_risk_paths
        if path and path.strip()
    }

    def approve_specific_high_risk_call(approval: dict) -> str:
        if not payload.confirm_high_risk:
            return "reject"
        api_path = str(approval.get("api_path", "")).strip()
        api_meta = resolve_api(api_path)
        accepted = matching_confirmation_paths(api_path, api_meta)
        accepted.update(
            str(item).strip().lower()
            for item in (approval.get("api_paths") or [])
            if str(item).strip()
        )
        accepted.update(
            str(approval.get(key, "")).strip().lower()
            for key in ("api_id", "canonical_action")
            if str(approval.get(key, "")).strip()
        )
        return "approve" if accepted & approved_paths else "reject"

    runner = RunScriptSkillTool(
        bot_id,
        agent_dependencies.bot_manager,
        tim_client,
        approval_requester=approve_specific_high_risk_call,
    )
    return runner.run(
        name,
        payload.kwargs,
        expected_revision=payload.expected_revision,
    )


@router.delete(
    "/bots/{bot_id}/script-skills/{name}",
    dependencies=[Depends(require_bot_access)],
)
def delete_bot_skill(
    bot_id: str,
    name: str,
    expected_revision: int | None = Query(default=None, ge=1),
):
    """删除技能"""
    try:
        removed = agent_dependencies.bot_manager.delete_script_skill(
            bot_id,
            name,
            expected_revision=expected_revision,
        )
    except ValueError as exc:
        from core.extensions.store import ExtensionConflict

        raise HTTPException(
            status_code=409 if isinstance(exc, ExtensionConflict) else 422,
            detail=str(exc),
        ) from exc
    return {"success": removed}
