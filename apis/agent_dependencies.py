"""Shared runtime dependencies and authorization for agent HTTP routes."""

import logging
from typing import Any

from fastapi import Depends, HTTPException

from core.agent.bot_manager import bot_manager
from core.agent.engine import agent_engine as agent_engine
from core.agent.rag_manager import rag_manager as rag_manager
from core.agent.run_manager import agent_run_manager as agent_run_manager
from core.auth import CurrentUser, current_user

logger = logging.getLogger("apis.agent")


def require_bot_access(bot_id: str, user: CurrentUser = Depends(current_user)) -> CurrentUser:
    bot = bot_manager.get_bot(bot_id)
    if not bot:
        raise HTTPException(status_code=404, detail="智能体不存在")
    if not bot_manager.bot_scope_matches(
        bot,
        issuer=user.issuer,
        tenant_id=user.tenant_id,
    ):
        raise HTTPException(status_code=404, detail="智能体不存在")
    if user.is_admin:
        return user
    if bot.visibility == "public":
        return user
    if bot.owner_id and bot.owner_id == user.subject:
        return user
    raise HTTPException(status_code=403, detail="无权访问该智能体")


def require_bot_definition_editor(bot_id: str, user: CurrentUser = Depends(current_user)) -> CurrentUser:
    bot = bot_manager.get_bot(bot_id)
    if not bot:
        raise HTTPException(status_code=404, detail="智能体不存在")
    if not bot_manager.bot_scope_matches(
        bot,
        issuer=user.issuer,
        tenant_id=user.tenant_id,
    ):
        raise HTTPException(status_code=404, detail="智能体不存在")
    if bot_manager.can_edit_bot_definition(
        bot, user_id=user.subject, is_admin=user.is_admin,
        issuer=user.issuer, tenant_id=user.tenant_id,
    ):
        return user
    raise HTTPException(status_code=403, detail="无权修改该智能体定义；全局公共模板不属于租户管理员")


def require_scoped_admin(bot_id: str, user: CurrentUser = Depends(current_user)) -> CurrentUser:
    """Require an administrator who belongs to the BOT's issuer/tenant scope."""
    bot = bot_manager.get_bot(bot_id)
    if not bot:
        raise HTTPException(status_code=404, detail="智能体不存在")
    if not bot_manager.bot_scope_matches(
        bot,
        issuer=user.issuer,
        tenant_id=user.tenant_id,
    ):
        raise HTTPException(status_code=404, detail="智能体不存在")
    if not user.is_admin:
        raise HTTPException(status_code=403, detail="需要管理员权限")
    if not bot_manager.can_edit_bot_definition(
        bot, user_id=user.subject, is_admin=True,
        issuer=user.issuer, tenant_id=user.tenant_id,
    ):
        raise HTTPException(status_code=403, detail="无权管理其他认证范围的智能体定义与旧版状态")
    return user


def _write_agent_audit(
    user: CurrentUser | None,
    *,
    action: str,
    bot_id: str,
    outcome: str = "SUCCESS",
    metadata: dict[str, Any] | None = None,
) -> None:
    """Record bounded file/agent events through the active BOT database."""
    try:
        store = getattr(bot_manager, "audit_store", None)
        if store is None:
            return
        store.append(
            action=action,
            resource_type="agent_bot",
            resource_id=bot_id,
            outcome=outcome,
            actor_subject=user.subject if isinstance(user, CurrentUser) else "",
            issuer=user.issuer if isinstance(user, CurrentUser) else "",
            tenant_id=user.tenant_id if isinstance(user, CurrentUser) else "",
            metadata=metadata or {},
        )
    except Exception as exc:  # noqa: BLE001 - audit failure must be observable
        logger.warning("agent audit event write failed: %s", exc)
