"""智能体会话、流式运行和人机协同 REST 路由。"""

from __future__ import annotations

import asyncio
import inspect
import json
import time

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response, StreamingResponse
from starlette.concurrency import run_in_threadpool

from core.agent.commands import command_catalog, resolve_command
from core.agent.durable_approvals import SqliteDurableApprovalStore, to_card_view
from core.agent.questions import QuestionValidationError, resolve_question_followup
from core.agent.run_manager import MAX_EVENTS_PER_RUN, AgentRun
from core.agent.run_state_store import RUN_HEARTBEAT_TTL_SECONDS, AgentRunStateStore
from core.auth import CurrentUser, current_user, require_operator
from core.db_pubsub import CHANNEL_RUN_EVENTS, get_notification_hub
from core.extensions.store import (
    ExtensionConflict,
    ExtensionNotFound,
    ExtensionPermissionError,
)

from . import agent_dependencies
from .agent_dependencies import require_bot_access
from .agent_schemas import (
    ApprovalDecisionPayload,
    ChatPayload,
    QuestionResponsePayload,
    TruncateHistoryPayload,
)


router = APIRouter()


def _stream_run_sse(run: AgentRun, request: Request | None = None):
    """为指定 AgentRun 构造线程安全的 SSE 流式响应。"""

    async def sse_event_generator():
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue = asyncio.Queue(
            maxsize=MAX_EVENTS_PER_RUN
        )
        subscriber, snapshot = run.register_subscriber(queue, loop)
        idle_ticks = 0
        try:
            sync_payload = json.dumps({"run": snapshot}, ensure_ascii=False)
            yield f"event: sync\ndata: {sync_payload}\n\n"

            if snapshot.get("status") in ("done", "error", "stopped"):
                event_name = "error" if snapshot.get("status") == "error" else "done"
                yield f"event: {event_name}\ndata: {sync_payload}\n\n"
                return

            terminal_events = {"done", "error", "stopped"}
            terminal_status = {"done", "error", "stopped"}

            def render_event(event_obj: dict) -> tuple[str, str]:
                event_name = event_obj.get("event", "message")
                data = json.dumps(event_obj.get("data", {}), ensure_ascii=False)
                return event_name, f"event: {event_name}\ndata: {data}\n\n"

            while True:
                try:
                    event_obj = await asyncio.wait_for(queue.get(), timeout=0.5)
                    idle_ticks = 0
                except TimeoutError:
                    if request is not None and await request.is_disconnected():
                        return
                    if run.status not in terminal_status:
                        idle_ticks += 1
                        if idle_ticks >= 2:
                            idle_ticks = 0
                            yield ": ping\n\n"
                        continue
                    snapshot = run.resync_subscriber(subscriber)
                    sync_payload = json.dumps({"run": snapshot}, ensure_ascii=False)
                    yield f"event: sync\ndata: {sync_payload}\n\n"
                    event_name = "error" if snapshot["status"] == "error" else "done"
                    yield f"event: {event_name}\ndata: {sync_payload}\n\n"
                    return
                else:
                    if subscriber.needs_sync:
                        snapshot = run.resync_subscriber(subscriber)
                        sync_payload = json.dumps({"run": snapshot}, ensure_ascii=False)
                        yield f"event: sync\ndata: {sync_payload}\n\n"
                        if snapshot["status"] in terminal_status:
                            event_name = "error" if snapshot["status"] == "error" else "done"
                            yield f"event: {event_name}\ndata: {sync_payload}\n\n"
                            return
                        continue
                    event_name, payload = render_event(event_obj)
                    yield payload
                    if event_name in terminal_events:
                        break
        finally:
            run.unregister_subscriber(subscriber)

    return StreamingResponse(
        sse_event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


def _stream_remote_run_sse(
    run_id: str,
    db_path: str,
    request: Request | None = None,
):
    """通过共享数据库事件表 + PG LISTEN/NOTIFY 跨节点中继 SSE 会话流。"""

    async def remote_sse_generator():
        store = AgentRunStateStore(db_path)
        initial = await run_in_threadpool(store.get_run_row, run_id)
        if initial is None:
            return
        snapshot = dict(initial["snapshot"] or {})
        snapshot.setdefault("run_id", initial["run_id"])
        snapshot.setdefault("bot_id", initial["bot_id"])
        raw_snap_seq = snapshot.get("snapshot_seq")
        cursor_seq = int(raw_snap_seq) if raw_snap_seq is not None else int(initial["last_seq"] or 0)
        sync_payload = json.dumps({"run": snapshot}, ensure_ascii=False)
        yield f"event: sync\ndata: {sync_payload}\n\n"

        terminal_status = {"done", "error", "stopped"}
        terminal_events = {"done", "error", "stopped"}
        if initial["status"] in terminal_status:
            event_name = "error" if initial["status"] == "error" else "done"
            yield f"event: {event_name}\ndata: {sync_payload}\n\n"
            return

        loop = asyncio.get_running_loop()
        wake_event = asyncio.Event()

        def _notify_cb(_payload: dict) -> None:
            with_loop = loop
            try:
                with_loop.call_soon_threadsafe(wake_event.set)
            except RuntimeError:
                pass

        unsub = get_notification_hub(db_path).subscribe(
            CHANNEL_RUN_EVENTS,
            run_id,
            _notify_cb,
        )
        idle_ticks = 0
        try:
            while True:
                events = await run_in_threadpool(store.list_events_after, run_id, cursor_seq)
                if events:
                    idle_ticks = 0
                    saw_terminal = False
                    for evt in events:
                        cursor_seq = max(cursor_seq, int(evt["seq"]))
                        ename = str(evt["event"] or "message")
                        edata = json.dumps(evt.get("data") or {}, ensure_ascii=False)
                        yield f"event: {ename}\ndata: {edata}\n\n"
                        if ename in terminal_events:
                            saw_terminal = True
                            break
                    if saw_terminal:
                        break
                    continue

                if request is not None and await request.is_disconnected():
                    return

                row = await run_in_threadpool(store.get_run_row, run_id)
                if row is None:
                    return
                stale = (time.time() - float(row.get("heartbeat_at") or 0.0)) > RUN_HEARTBEAT_TTL_SECONDS
                if row["status"] in terminal_status or stale:
                    tail_events = await run_in_threadpool(store.list_events_after, run_id, cursor_seq)
                    for evt in tail_events:
                        cursor_seq = max(cursor_seq, int(evt["seq"]))
                        ename = str(evt["event"] or "message")
                        edata = json.dumps(evt.get("data") or {}, ensure_ascii=False)
                        yield f"event: {ename}\ndata: {edata}\n\n"
                        if ename in terminal_events:
                            return
                    final_snap = dict(row["snapshot"] or {})
                    if stale and final_snap.get("status") == "running":
                        final_snap["status"] = "error"
                        final_snap["error"] = "执行节点心跳超时，会话已中断"
                    final_payload = json.dumps({"run": final_snap}, ensure_ascii=False)
                    yield f"event: sync\ndata: {final_payload}\n\n"
                    final_evt = "error" if final_snap.get("status") == "error" else "done"
                    yield f"event: {final_evt}\ndata: {final_payload}\n\n"
                    return

                try:
                    await asyncio.wait_for(wake_event.wait(), timeout=0.4)
                    wake_event.clear()
                except TimeoutError:
                    idle_ticks += 1
                    if idle_ticks >= 3:
                        idle_ticks = 0
                        yield ": ping\n\n"
        finally:
            unsub()

    return StreamingResponse(
        remote_sse_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/active-runs")
def list_all_active_runs(user: CurrentUser = Depends(current_user)):
    """查询当前用户活跃运行状态，管理员也只返回自己的运行状态。"""
    return {
        "active_runs": agent_dependencies.agent_run_manager.list_active_runs(
            user.subject,
            user.issuer,
            user.tenant_id,
            is_admin=user.is_admin,
        )
    }


@router.get(
    "/bots/{bot_id}/active-run",
    dependencies=[Depends(require_bot_access)],
)
def get_bot_active_run(
    bot_id: str,
    user: CurrentUser = Depends(current_user),
):
    """查询指定智能体当前是否有正在进行的会话任务。"""
    mgr = agent_dependencies.agent_run_manager
    if hasattr(mgr, "get_active_run_snapshot"):
        snap = mgr.get_active_run_snapshot(
            bot_id,
            user.subject,
            user.issuer,
            user.tenant_id,
        )
        if not snap:
            return {"has_active_run": False, "run": None}
        return {"has_active_run": True, "run": snap}

    run = mgr.get_active_run(
        bot_id,
        user.subject,
        user.issuer,
        user.tenant_id,
    )
    if not run:
        return {"has_active_run": False, "run": None}
    return {"has_active_run": True, "run": run.to_dict()}


def _resolve_chat_command(bot_id, message, selection=None, *, replay=False):
    try:
        return resolve_command(
            agent_dependencies.bot_manager,
            bot_id,
            message,
            selection,
            replay=replay,
        )
    except ExtensionConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except ExtensionNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from None
    except ExtensionPermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from None
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None


@router.get(
    "/bots/{bot_id}/commands",
    dependencies=[Depends(require_bot_access)],
)
def available_chat_commands(bot_id: str, response: Response):
    response.headers["Cache-Control"] = "no-store"
    return {"commands": command_catalog(agent_dependencies.bot_manager, bot_id)}


def _optional_request(request: Request) -> Request:
    return request


def _invoke_stream_run_sse(run: AgentRun, request: Request | Any):
    req = request if isinstance(request, Request) else None
    try:
        sig = inspect.signature(_stream_run_sse)
        if "request" in sig.parameters or any(
            param.kind == inspect.Parameter.VAR_KEYWORD
            for param in sig.parameters.values()
        ):
            return _stream_run_sse(run, request=req)
    except (TypeError, ValueError):
        pass
    return _stream_run_sse(run)


@router.post(
    "/bots/{bot_id}/chat",
    dependencies=[Depends(require_bot_access)],
)
async def chat_with_bot_stream(
    bot_id: str,
    payload: ChatPayload,
    user: CurrentUser = Depends(current_user),
    request: Request = Depends(_optional_request),
):
    """与指定智能体进行流式对话。"""
    bot = agent_dependencies.bot_manager.get_bot(bot_id)
    if not bot:
        raise HTTPException(status_code=404, detail="智能体不存在")

    message = payload.message
    followup = None
    if payload.question_followup and payload.command:
        raise HTTPException(status_code=422, detail="补答使用原提问的命令，不能同时选择其他命令")
    command = None if payload.question_followup else _resolve_chat_command(
        bot_id,
        message,
        payload.command.model_dump() if payload.command else None,
    )

    raw_attachments = []
    for attachment in payload.attachments or []:
        item = attachment.model_dump()
        item["path"] = ""
        item["data_url"] = None
        item["meta"] = None
        raw_attachments.append(item)
    raw_attachments = raw_attachments or None

    def _prepare_and_start_run() -> AgentRun:
        nonlocal message, followup, command
        with agent_dependencies.bot_manager._history_storage_lock(bot_id, user.subject):
            if payload.question_followup:
                if agent_dependencies.agent_run_manager.get_active_run(
                    bot_id,
                    user.subject,
                    user.issuer,
                    user.tenant_id,
                ):
                    raise HTTPException(status_code=409, detail="请等待当前运行结束后补答")
                try:
                    message, followup, recorded_command = resolve_question_followup(
                        agent_dependencies.bot_manager.get_history(
                            bot_id,
                            limit=1,
                            user_id=user.subject,
                        ),
                        payload.question_followup.model_dump(),
                    )
                except QuestionValidationError as exc:
                    raise HTTPException(status_code=422, detail=str(exc)) from None
                except ValueError as exc:
                    raise HTTPException(status_code=409, detail=str(exc)) from None
                command = (
                    _resolve_chat_command(
                        bot_id,
                        message,
                        recorded_command,
                        replay=True,
                    )
                    if recorded_command
                    else None
                )
            return agent_dependencies.agent_run_manager.start_run(
                bot_id=bot_id,
                user_message=message,
                engine=agent_dependencies.agent_engine,
                bot_manager=agent_dependencies.bot_manager,
                client_msg_id=payload.client_msg_id,
                attachments=raw_attachments,
                user_id=user.subject,
                is_admin=user.is_admin,
                is_operator=user.is_operator,
                issuer=user.issuer,
                tenant_id=user.tenant_id,
                **({"command": command} if command else {}),
                **({"question_followup": followup} if followup else {}),
            )

    run = await run_in_threadpool(_prepare_and_start_run)
    return _invoke_stream_run_sse(run, request)


@router.post(
    "/bots/{bot_id}/regenerate",
    dependencies=[Depends(require_bot_access)],
)
async def regenerate_bot_stream(
    bot_id: str,
    user: CurrentUser = Depends(current_user),
    request: Request = Depends(_optional_request),
):
    """重新生成最后一条助手回复。"""
    bot = agent_dependencies.bot_manager.get_bot(bot_id)
    if not bot:
        raise HTTPException(status_code=404, detail="智能体不存在")

    def _prepare_and_regenerate_run() -> AgentRun:
        with agent_dependencies.bot_manager._history_storage_lock(bot_id, user.subject):
            last_user = agent_dependencies.bot_manager.get_last_user_message(
                bot_id,
                user_id=user.subject,
            )
            if not last_user:
                raise HTTPException(status_code=400, detail="当前暂无用户历史消息，无法重新生成")

            recorded_command = last_user.get("metadata", {}).get("command")
            command = (
                _resolve_chat_command(
                    bot_id,
                    last_user.get("content", ""),
                    recorded_command,
                    replay=True,
                )
                if recorded_command
                else None
            )
            agent_dependencies.agent_run_manager.stop_run(
                bot_id,
                user.subject,
                user.issuer,
                user.tenant_id,
            )
            agent_dependencies.bot_manager.pop_last_assistant_message(
                bot_id,
                user_id=user.subject,
            )

            attachments = last_user.get("metadata", {}).get("attachments")
            return agent_dependencies.agent_run_manager.start_run(
                bot_id=bot_id,
                user_message=last_user.get("content", ""),
                engine=agent_dependencies.agent_engine,
                bot_manager=agent_dependencies.bot_manager,
                attachments=attachments,
                skip_user_append=True,
                user_id=user.subject,
                is_admin=user.is_admin,
                is_operator=user.is_operator,
                issuer=user.issuer,
                tenant_id=user.tenant_id,
                **({"command": command} if command else {}),
                **(
                    {"question_followup": last_user["metadata"]["question_followup"]}
                    if last_user.get("metadata", {}).get("question_followup")
                    else {}
                ),
            )

    run = await run_in_threadpool(_prepare_and_regenerate_run)
    return _invoke_stream_run_sse(run, request)


@router.post(
    "/bots/{bot_id}/truncate-history",
    dependencies=[Depends(require_bot_access)],
)
def truncate_bot_history(
    bot_id: str,
    payload: TruncateHistoryPayload,
    user: CurrentUser = Depends(current_user),
):
    """截断会话历史至指定消息 ID。"""
    with agent_dependencies.bot_manager._history_storage_lock(bot_id, user.subject):
        agent_dependencies.agent_run_manager.stop_run(
            bot_id,
            user.subject,
            user.issuer,
            user.tenant_id,
        )
        ok = agent_dependencies.bot_manager.truncate_history(
            bot_id,
            payload.message_id,
            user_id=user.subject,
        )
    if not ok:
        raise HTTPException(status_code=404, detail="未找到指定的消息 ID")
    return {"success": True}


@router.post(
    "/bots/{bot_id}/topics/new",
    dependencies=[Depends(require_bot_access)],
)
def start_new_bot_topic(
    bot_id: str,
    user: CurrentUser = Depends(current_user),
):
    """开启新话题：停止运行中任务、插入话题分界线并隔离短期上下文与沙箱状态。"""
    bot = agent_dependencies.bot_manager.get_bot(bot_id)
    if not bot:
        raise HTTPException(status_code=404, detail="智能体不存在")
    with agent_dependencies.bot_manager._history_storage_lock(bot_id, user.subject):
        agent_dependencies.agent_run_manager.stop_run(
            bot_id,
            user.subject,
            user.issuer,
            user.tenant_id,
        )
        marker = agent_dependencies.bot_manager.start_new_topic(
            bot_id,
            reason="manual",
            user_id=user.subject,
        )
        if hasattr(agent_dependencies.agent_engine, "clear_sandbox"):
            agent_dependencies.agent_engine.clear_sandbox(bot_id, user.subject)
    return {"success": True, "marker": marker}


@router.get(
    "/bots/{bot_id}/chat/stream",
    dependencies=[Depends(require_bot_access)],
)
async def resume_chat_stream(
    bot_id: str,
    user: CurrentUser = Depends(current_user),
    request: Request = Depends(_optional_request),
):
    """断线恢复当前正在进行中的会话流（支持跨节点中继）。"""
    mgr = agent_dependencies.agent_run_manager
    run = mgr.get_active_run(
        bot_id,
        user.subject,
        user.issuer,
        user.tenant_id,
    )
    if run:
        return _invoke_stream_run_sse(run, request)
    remote = (
        mgr.get_remote_active_run_info(
            bot_id,
            user.subject,
            user.issuer,
            user.tenant_id,
        )
        if hasattr(mgr, "get_remote_active_run_info")
        else None
    )
    if remote:
        return _stream_remote_run_sse(remote["run_id"], remote["db_path"], request)
    raise HTTPException(status_code=404, detail="当前无进行中的会话任务")


@router.post(
    "/bots/{bot_id}/stop",
    dependencies=[Depends(require_bot_access)],
)
def stop_bot_chat(
    bot_id: str,
    user: CurrentUser = Depends(current_user),
):
    """中断当前正在执行的会话任务。"""
    stopped = agent_dependencies.agent_run_manager.stop_run(
        bot_id,
        user.subject,
        user.issuer,
        user.tenant_id,
    )
    return {"success": stopped}


@router.get(
    "/bots/{bot_id}/approvals",
    dependencies=[Depends(require_bot_access)],
)
def list_bot_approvals(
    bot_id: str,
    include_resolved: bool = False,
    user: CurrentUser = Depends(current_user),
):
    """列出当前用户在该智能体下的待审批/挂起高危审批单。"""
    db_path = getattr(
        getattr(agent_dependencies.bot_manager, "metadata_store", None), "path", None
    )
    rows = SqliteDurableApprovalStore(db_path).list_for_bot(
        bot_id,
        owner_subject=user.subject,
        issuer=user.issuer,
        tenant_id=user.tenant_id,
        include_resolved=include_resolved,
    )
    return {
        "success": True,
        "approvals": [to_card_view(row) for row in rows],
    }


@router.post(
    "/bots/{bot_id}/approvals/{approval_id}",
    dependencies=[
        Depends(require_bot_access),
        Depends(require_operator),
    ],
)
def resolve_bot_approval(
    bot_id: str,
    approval_id: str,
    payload: ApprovalDecisionPayload,
    user: CurrentUser = Depends(require_operator),
):
    """为高危操作提交人机协同授权决策（支持内存短等原地恢复，以及挂起后持久唤醒续跑）。"""
    ok = agent_dependencies.agent_run_manager.resolve_approval(
        bot_id,
        approval_id,
        payload.decision,
        user.subject,
        user.issuer,
        user.tenant_id,
    )
    if ok:
        return {
            "success": True,
            "approval_id": approval_id,
            "decision": payload.decision,
            "mode": "inline",
        }

    db_path = getattr(
        getattr(agent_dependencies.bot_manager, "metadata_store", None), "path", None
    )
    store = SqliteDurableApprovalStore(db_path)
    outcome, record = store.decide_atomic(
        approval_id,
        bot_id=bot_id,
        owner_subject=user.subject,
        issuer=user.issuer,
        tenant_id=user.tenant_id,
        decision=payload.decision,
    )
    if outcome == "not_found":
        raise HTTPException(status_code=404, detail="未找到对应的待审批高危操作或已超时关闭")
    if outcome == "in_flight":
        raise HTTPException(status_code=409, detail="该高危操作仍在实时执行或状态切换中，请稍候刷新重试")
    if outcome == "forbidden":
        raise HTTPException(status_code=403, detail="仅任务发起人可以审批该高危操作")
    if outcome == "expired":
        raise HTTPException(status_code=410, detail="该审批单已超过有效期，已自动失效")
    if outcome == "already_decided":
        raise HTTPException(status_code=409, detail="该审批单已完成决策，请勿重复提交")

    assert record is not None
    if payload.decision == "reject":
        agent_dependencies._write_agent_audit(
            user,
            action="agent.durable_approval.reject",
            bot_id=bot_id,
            metadata={"approval_id": approval_id, "api_id": record.get("api_id")},
        )
        return {
            "success": True,
            "approval_id": approval_id,
            "decision": "reject",
            "mode": "durable",
            "status": "REJECTED",
        }

    resumed_run = agent_dependencies.agent_run_manager.resume_durable_approval(
        record,
        agent_dependencies.agent_engine,
        agent_dependencies.bot_manager,
        user_id=user.subject,
        is_admin=user.is_admin,
        is_operator=user.is_operator,
        issuer=user.issuer,
        tenant_id=user.tenant_id,
    )
    agent_dependencies._write_agent_audit(
        user,
        action="agent.durable_approval.approve",
        bot_id=bot_id,
        metadata={
            "approval_id": approval_id,
            "api_id": record.get("api_id"),
            "resumed_run_id": resumed_run.run_id,
        },
    )
    return {
        "success": True,
        "approval_id": approval_id,
        "decision": "approve",
        "mode": "durable",
        "status": "APPROVED",
        "resumed_run_id": resumed_run.run_id,
    }


@router.post(
    "/bots/{bot_id}/questions/{question_id}",
    dependencies=[Depends(require_bot_access)],
)
def resolve_bot_question(
    bot_id: str,
    question_id: str,
    payload: QuestionResponsePayload,
    user: CurrentUser = Depends(current_user),
):
    """回答当前对话中的主动提问。"""
    try:
        outcome = agent_dependencies.agent_run_manager.resolve_question(
            bot_id,
            payload.run_id,
            question_id,
            payload.action,
            answers=[item.model_dump() for item in payload.answers],
            text=payload.text,
            user_id=user.subject,
            issuer=user.issuer,
            tenant_id=user.tenant_id,
        )
    except QuestionValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    if outcome == "not_found":
        raise HTTPException(status_code=404, detail="未找到进行中的对话，提问可能已结束")
    if outcome == "forbidden":
        raise HTTPException(status_code=403, detail="只有发起本轮对话的用户可以回答该问题")
    if outcome == "conflict":
        raise HTTPException(status_code=409, detail="该问题已被回答、已超时或已取消")
    return {"success": True, "question_id": question_id, "action": payload.action}


__all__ = [
    "_resolve_chat_command",
    "_stream_run_sse",
    "available_chat_commands",
    "chat_with_bot_stream",
    "get_bot_active_run",
    "list_all_active_runs",
    "regenerate_bot_stream",
    "resolve_bot_approval",
    "resolve_bot_question",
    "resume_chat_stream",
    "stop_bot_chat",
    "truncate_bot_history",
]
