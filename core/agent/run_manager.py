# ruff: noqa
"""
Agent 异步执行与流式会话恢复管理器 (AgentRunManager)
支持：
1. 后台解耦执行（断开连接/刷新页面不会终止后台任务）
2. 运行期状态全量快照与持久事件日志 (State Snapshot & Event Buffer)
3. 刷新页面后的无感断线重连与实时流恢复 (Catch-up Replay & Live Resumption)
4. 手动停止与资源清理
"""

import asyncio
import json
import logging
import os
import socket
import threading
import time
import uuid
from collections import deque
from contextlib import contextmanager, nullcontext, suppress
from copy import deepcopy
from typing import Any, Callable, Dict, List, Optional

from .constants import MAX_CACHED_RUNS, RUN_TTL_SECONDS
from .questions import (
    DEFAULT_QUESTION_TIMEOUT_SECONDS,
    MAX_QUESTIONS_PER_RUN,
    QUESTION_ACTIONS,
    QuestionValidationError,
    validate_answers,
    validate_reply_text,
)
from .run_state_store import (
    RUN_HEARTBEAT_INTERVAL_SECONDS,
    AgentRunStateStore,
)
from ..db_pubsub import CHANNEL_RUN_COMMANDS, get_notification_hub
from ..runtime_context import (
    AuthScope,
    runtime_auth_scope,
    runtime_agent_invocation,
    runtime_openapi_env_pins,
    runtime_root_bot_id,
    runtime_is_admin,
    runtime_is_operator,
    runtime_user_id,
)

_CHUNK_EVENTS = frozenset({"chunk", "thought_chunk", "execution_chunk"})

MAX_EVENTS_PER_RUN = 2000


class AgentRunSubscriber:
    """线程安全的异步事件队列订阅者"""
    def __init__(self, queue: asyncio.Queue, loop: asyncio.AbstractEventLoop):
        self.queue = queue
        self.loop = loop
        self.needs_sync = False
        self.generation = 0
        self._lock = threading.Lock()
        self._pending_events: deque[tuple[dict, int]] = deque()
        self._flush_scheduled = False

    def _flush(self):
        with self._lock:
            while self._pending_events:
                event, generation = self._pending_events.popleft()
                self._enqueue(event, generation)
            self._flush_scheduled = False

    def reset_backlog(self):
        """Called synchronously on the consumer loop at the run snapshot boundary."""
        with self._lock:
            self.generation += 1
            self.needs_sync = False
            self._pending_events.clear()
            while True:
                try:
                    self.queue.get_nowait()
                except asyncio.QueueEmpty:
                    break

    def _enqueue(self, event: dict, generation: int):
        if generation != self.generation:
            return
        try:
            self.queue.put_nowait(event)
        except asyncio.QueueFull:
            # A slow client must not be able to grow memory without bound.
            # Its next read replaces dropped deltas with a fresh snapshot.
            self.needs_sync = True

    def put_event(self, event_name: str, data: Dict[str, Any]):
        evt = {"event": event_name, "data": data, "timestamp": time.time()}
        with self._lock:
            # Queue capacity only applies after the event loop runs. Bound
            # the producer backlog too, and schedule a single drain callback.
            if len(self._pending_events) >= (self.queue.maxsize or MAX_EVENTS_PER_RUN):
                self.needs_sync = True
            else:
                self._pending_events.append((evt, self.generation))
            if not self._flush_scheduled:
                self._flush_scheduled = True
                try:
                    self.loop.call_soon_threadsafe(self._flush)
                except Exception:
                    self._flush_scheduled = False
                    self._pending_events.clear()


class AgentRun:
    """单个智能体执行任务实体"""
    def __init__(
        self,
        run_id: str,
        bot_id: str,
        user_message: str,
        client_msg_id: Optional[str] = None,
        attachments: Optional[List[Dict[str, Any]]] = None,
        skip_user_append: bool = False,
        user_id: str = "local",
        is_admin: bool = True,
        is_operator: bool = True,
        issuer: str = "",
        tenant_id: str = "",
        command: Optional[Dict[str, Any]] = None,
        question_followup: Optional[Dict[str, Any]] = None,
        db_path: Optional[str] = None,
        original_prompt: Optional[str] = None,
    ):
        self.run_id = run_id
        self.bot_id = bot_id
        self.user_message = user_message
        self.original_prompt = str(original_prompt or user_message or "")
        self.attachments = attachments or []
        self.skip_user_append = skip_user_append
        self.command = json.loads(json.dumps(command)) if command else None
        self.question_followup = json.loads(json.dumps(question_followup)) if question_followup else None
        self.db_path = db_path
        self.user_id = user_id
        self.issuer = str(issuer or "")
        self.tenant_id = str(tenant_id or "")
        # Keep a stable key on the run itself. Older callers may still
        # populate ``active_bot_runs`` with the historical bare bot id.
        self.conversation_key = f"{bot_id}:{user_id}"
        self.is_admin = is_admin
        self.is_operator = is_operator
        now_ts = int(time.time() * 1000)
        self.user_msg_id = f"usr-{now_ts}"
        self.assistant_msg_id = client_msg_id or f"ast-{now_ts}"
        self.status = "running"  # running, done, error, stopped
        self.stream_status = "thinking"  # thinking, executing, answering, done, error
        self.start_time = time.time()
        self.end_time: Optional[float] = None

        self.thought = ""
        self.code_blocks: List[Dict[str, Any]] = []
        self.execution_logs: List[Dict[str, Any]] = []
        self.content = ""
        self.message_id: Optional[str] = None
        self.interactions: List[Dict[str, Any]] = []
        self.error: Optional[str] = None
        self.current_step = 1

        self.events: List[Dict[str, Any]] = []
        self.subscribers: List[AgentRunSubscriber] = []
        self._stop_requested = False
        self._execution_terminator: Any | None = None
        self.pending_approval: Optional[Dict[str, Any]] = None
        self._approval_event: Optional[threading.Event] = None
        self._approval_decision: Optional[str] = None
        self._approval_consumed = False
        self.pending_question: Optional[Dict[str, Any]] = None
        self._question_event: Optional[threading.Event] = None
        self._question_response: Optional[Dict[str, Any]] = None
        self._question_consumed = False
        self._questions_closed = False
        self.question_count = 0
        self._event_seq: int = 0
        self._state_store: AgentRunStateStore | None = None
        self._last_snapshot_sync_ts: float = 0.0
        self._commit_lock = threading.Lock()
        self._lock = threading.Lock()

    @contextmanager
    def commit_guard(self):
        """Serialize local persistence with stop; never enclose provider work."""
        with self._commit_lock:
            with self._lock:
                allowed = not self._stop_requested and self.status == "running"
            yield allowed

    def request_stop(self):
        """请求中断执行"""
        from .durable_approvals import SqliteDurableApprovalStore

        terminator = None
        pending_durable_id = ""
        with self._commit_lock, self._lock:
            if self.status != "running":
                return
            self._stop_requested = True
            if self.pending_approval and (
                self.pending_approval.get("durable")
                or self.pending_approval.get("durable_supported")
            ):
                pending_durable_id = str(self.pending_approval.get("approval_id") or "")
            # Close cards and unfinished code in the same critical section
            # as the stop flag. Executor teardown may take time, and a
            # reconnect during that wait must already see a terminal snapshot.
            self._update_internal_state("done", {"status": "stopped"})
            approval_event = self._approval_event
            self._approval_decision = "rejected"
            self._approval_consumed = True
            self.pending_approval = None
            question_event = self._question_event
            self._question_response = None
            self._question_consumed = True
            self.pending_question = None
            terminator = self._execution_terminator
        if pending_durable_id:
            with suppress(Exception):
                SqliteDurableApprovalStore(self.db_path).cancel_pending(
                    pending_durable_id, reason="cancelled"
                )
        if approval_event:
            approval_event.set()
        if question_event:
            question_event.set()
        if terminator:
            with suppress(Exception):
                terminator()
        self.dispatch_event("done", {"status": "stopped"})

    def set_execution_terminator(self, terminator: Any | None) -> None:
        """Register the kill hook for the current process-bound code executor."""
        terminate_now = False
        with self._lock:
            self._execution_terminator = terminator
            terminate_now = self._stop_requested and terminator is not None
        if terminate_now:
            with suppress(Exception):
                terminator()

    def request_approval(self, approval_data: Dict[str, Any]) -> str:
        """挂起当前执行线程，短等后未决议则自动转入 SQLite 持久异步等待。"""
        from .durable_approvals import SqliteDurableApprovalStore, load_approval_policy

        policy = load_approval_policy(
            self.db_path, issuer=self.issuer, tenant_id=self.tenant_id
        )
        explicit_timeout = approval_data.get("timeout_seconds")
        timeout_sec = (
            float(explicit_timeout)
            if explicit_timeout is not None
            else float(policy.inline_wait_seconds)
        )
        durable_supported = bool(
            approval_data.get("durable_supported") and approval_data.get("approval_id")
        )
        event_payload = dict(approval_data)
        event_payload["timeout_seconds"] = timeout_sec
        expires_at: float | None = None

        with self._lock:
            if self._stop_requested or self.status != "running":
                return "rejected"
            if self.pending_approval is not None or self.pending_question is not None:
                return "rejected"
            context_snapshot = (self.content or self.thought or "")[:2000]
            prompt_snapshot = (self.original_prompt or self.user_message or "")[:4096]
            event = threading.Event()
            if durable_supported:
                stored = SqliteDurableApprovalStore(self.db_path).create_pending(
                    approval_id=str(approval_data["approval_id"]),
                    bot_id=self.bot_id,
                    run_id=self.run_id,
                    issuer=self.issuer,
                    tenant_id=self.tenant_id,
                    owner_subject=self.user_id,
                    kind=str(approval_data.get("kind") or "cloud_api"),
                    api_path=str(approval_data.get("api_path") or ""),
                    api_id=str(approval_data.get("api_id") or ""),
                    canonical_action=str(approval_data.get("canonical_action") or ""),
                    service=str(approval_data.get("service") or ""),
                    payload=(
                        approval_data.get("payload")
                        if isinstance(approval_data.get("payload"), dict)
                        else {}
                    ),
                    environment_id=str(approval_data.get("environment_id") or ""),
                    warning=str(approval_data.get("warning") or ""),
                    target_summary=str(approval_data.get("target_summary") or ""),
                    original_prompt=prompt_snapshot,
                    context_summary=context_snapshot,
                    ttl_hours=policy.ttl_hours,
                )
                expires_at = stored.get("expires_at")
                event_payload["durable"] = True
                event_payload["expires_at"] = expires_at
                event_payload["ttl_hours"] = policy.ttl_hours
                event_payload["status"] = "PENDING"
            self.pending_approval = event_payload
            self._approval_decision = None
            self._approval_consumed = False
            self._approval_event = event
            self.stream_status = "waiting_approval"

        # 分发 approval_required 事件给前端
        self.dispatch_event("approval_required", event_payload)

        # 短等窗口内等待即时授权；超时后按 Option 2 转入持久化异步等待
        signaled = event.wait(timeout=timeout_sec)

        with self._lock:
            decision = self._approval_decision
            if self._approval_event is event:
                self.pending_approval = None
                self._approval_consumed = True
                self._approval_event = None
            if self._stop_requested or self.status != "running":
                decision = "rejected"
            elif decision is None:
                # A decision accepted before we reacquire the lock wins over
                # an expired wait, just as it does for question responses.
                if signaled:
                    decision = "rejected"
                elif durable_supported:
                    decision = "suspended"
                else:
                    decision = "timeout"
            if self.status == "running":
                self.stream_status = "executing"

        if durable_supported:
            store = SqliteDurableApprovalStore(self.db_path)
            approval_id = str(approval_data["approval_id"])
            if decision == "suspended":
                store.mark_suspended(approval_id)
            elif decision in {"approve", "reject"}:
                store.mark_inline_resolved(
                    approval_id,
                    decision=decision,
                    decided_by=self.user_id,
                    run_id=self.run_id,
                )
            else:
                store.cancel_pending(approval_id, reason=decision or "cancelled")

        resolved_payload: Dict[str, Any] = {
            "approval_id": approval_data.get("approval_id"),
            "decision": decision,
        }
        if durable_supported:
            resolved_payload["durable"] = True
            resolved_payload["expires_at"] = expires_at
        self.dispatch_event("approval_resolved", resolved_payload)
        return decision

    def resolve_approval(self, approval_id: str, decision: str) -> bool:
        """接收用户在前端提交的决策 (approve 或 reject) 并唤醒工作线程"""
        from .durable_approvals import SqliteDurableApprovalStore

        with self._lock:
            if (
                self._stop_requested
                or self.status != "running"
                or self._approval_consumed
                or not self.pending_approval
                or self.pending_approval.get("approval_id") != approval_id
            ):
                return False
            normalized_decision = decision.lower().strip()
            if normalized_decision not in {"approve", "reject"}:
                return False
            pending_durable = bool(
                self.pending_approval.get("durable")
                or self.pending_approval.get("durable_supported")
            )
            if pending_durable:
                SqliteDurableApprovalStore(self.db_path).mark_inline_resolved(
                    approval_id,
                    decision=normalized_decision,
                    decided_by=self.user_id,
                    run_id=self.run_id,
                )
            self._approval_decision = normalized_decision
            # Consume the pending approval before waking the worker.  A
            # concurrent/replayed request must not overwrite the first
            # decision while the execution thread is reacquiring the lock.
            self._approval_consumed = True
            self.pending_approval = None
            if self._approval_event:
                self._approval_event.set()
            return True

    def request_question(self, question_data: Dict[str, Any]) -> Dict[str, Any]:
        """Block the agent thread until the run initiator answers, skips or replies.

        Returns ``{"status": answered|skipped|replied|timeout|cancelled|unavailable, ...}``.
        """
        timeout_sec = float(question_data.get("timeout_seconds") or DEFAULT_QUESTION_TIMEOUT_SECONDS)
        with self._lock:
            if self._stop_requested or self.status != "running":
                return {"status": "cancelled"}
            if self._questions_closed:
                return {
                    "status": "unavailable",
                    "message": "本轮提问已超时或被跳过，不能重复追问；未回答事项仍待确认，用户在后续新运行补答后可继续访谈。",
                }
            if self.pending_question is not None or self.pending_approval is not None:
                return {"status": "unavailable", "message": "已有待处理的提问或审批，请先处理待办；未回答事项仍待确认，不能据此定案。"}
            if self.question_count >= MAX_QUESTIONS_PER_RUN:
                return {
                    "status": "unavailable",
                    "message": (
                        f"本轮提问次数已达上限（{MAX_QUESTIONS_PER_RUN} 次）。"
                        "未回答事项仍待确认，本次只能汇总事实与带有明确假设的草案，不能据此定案；后续新运行补答后可继续访谈。"
                    ),
                }
            self.question_count += 1
            event = threading.Event()
            now = time.time()
            pending = {
                "question_id": question_data["question_id"],
                "questions": question_data["questions"],
                "timeout_seconds": timeout_sec,
                "asked_at": now,
                "expires_at": now + timeout_sec,
            }
            self.pending_question = pending
            self._question_event = event
            self._question_response = None
            self._question_consumed = False
            self.stream_status = "waiting_input"
            event_payload = self._question_view_unlocked(pending)

        self.dispatch_event("question_required", event_payload)
        event.wait(timeout=timeout_sec)

        with self._lock:
            response = self._question_response
            if self._question_event is event:
                self.pending_question = None
                self._question_consumed = True
                self._question_event = None
            if self._stop_requested:
                response = {"status": "cancelled"}
            elif response is None:
                # An answer accepted just as the wait expired still wins: the
                # browser has already been told the submission succeeded.
                response = {"status": "timeout"}
            if response["status"] in {"timeout", "skipped"}:
                self._questions_closed = True
            if self.status == "running":
                self.stream_status = "executing"

        self.dispatch_event("question_resolved", {
            "question_id": question_data["question_id"],
            "status": response["status"],
            "answers": response.get("answers") or [],
            "text": response.get("text"),
        })
        return response

    def resolve_question(
        self,
        question_id: str,
        action: str,
        *,
        answers: Any = None,
        text: Any = None,
    ) -> bool:
        """Record the first valid answer for the pending question and wake the agent.

        Invalid answers raise ``QuestionValidationError`` without consuming the
        question, so the user can correct them before the deadline.
        """
        normalized_action = str(action or "").strip().lower()
        if normalized_action not in QUESTION_ACTIONS:
            raise QuestionValidationError("action 必须是 answer、skip 或 reply")
        with self._lock:
            pending = self.pending_question
            if self._question_consumed or not pending or pending.get("question_id") != question_id:
                return False
            if normalized_action == "answer":
                response = {"status": "answered", "answers": validate_answers(pending["questions"], answers)}
            elif normalized_action == "reply":
                response = {"status": "replied", "text": validate_reply_text(text)}
            else:
                response = {"status": "skipped"}
            # Consume before waking the worker so a concurrent or replayed
            # submission cannot replace the first accepted answer.
            self._question_response = response
            self._question_consumed = True
            self.pending_question = None
            event = self._question_event
        if event:
            event.set()
        return True

    def _question_view_unlocked(self, pending: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        if not pending:
            return None
        # Browser clocks may differ from the server; send the remaining budget
        # so a reconnecting client renders the same deadline.
        remaining = max(0.0, float(pending["expires_at"]) - time.time())
        return {
            "run_id": self.run_id,
            "question_id": pending["question_id"],
            "questions": pending["questions"],
            "timeout_seconds": pending["timeout_seconds"],
            "remaining_seconds": round(remaining, 1),
        }

    @property
    def is_stopped(self) -> bool:
        return self._stop_requested

    def register_subscriber(self, queue: asyncio.Queue, loop: asyncio.AbstractEventLoop) -> tuple:
        """线程安全注册订阅者并原子获取当前快照，确保无事件漏发与重复"""
        with self._lock:
            sub = AgentRunSubscriber(queue, loop)
            self.subscribers.append(sub)
            snapshot = self._to_dict_unlocked()
        return sub, snapshot

    def unregister_subscriber(self, sub: AgentRunSubscriber):
        with self._lock:
            if sub in self.subscribers:
                self.subscribers.remove(sub)

    def resync_subscriber(self, sub: AgentRunSubscriber) -> Dict[str, Any]:
        """Replace an overflowed reader's backlog at an atomic snapshot boundary."""
        with self._lock:
            sub.reset_backlog()
            # The scheduled drain holds no old payloads after the reset;
            # future dispatches cannot interleave with this snapshot.
            return self._to_dict_unlocked()

    def dispatch_event(self, event_name: str, data: Dict[str, Any]):
        """分发事件给所有活跃订阅者并同步更新内存及共享数据库状态"""
        now_ts = time.time()
        evt = {"event": event_name, "data": data, "timestamp": now_ts}
        seq = 0
        snapshot_for_db: Dict[str, Any] | None = None
        cur_status: str | None = None
        cur_stream_status: str | None = None
        cur_step: int | None = None
        end_time_val: float | None = None
        store = self._state_store

        with self._lock:
            # The worker's stop check and its dispatch are separate calls.
            # Reject late progress at the mutation boundary as well, so it
            # cannot restore executing/answering after stop was acknowledged.
            if self._stop_requested and not (
                event_name in {"question_resolved", "approval_resolved"}
                or (event_name == "done" and data.get("status") == "stopped")
            ):
                return
            # A request can be stopped after reserving its wait slot but
            # before reaching this dispatch. Never publish a new pending
            # interaction on a terminal stream; resolved cleanup may follow.
            if event_name in {"question_required", "approval_required"} and (
                self._stop_requested or self.status != "running"
            ):
                return
            self.events.append(evt)
            if len(self.events) > MAX_EVENTS_PER_RUN:
                del self.events[:-MAX_EVENTS_PER_RUN]
            self._update_internal_state(event_name, data)
            self._event_seq += 1
            seq = self._event_seq
            cur_status = self.status
            cur_stream_status = self.stream_status
            cur_step = self.current_step
            end_time_val = self.end_time
            if store is not None and (
                event_name not in _CHUNK_EVENTS
                or (now_ts - self._last_snapshot_sync_ts) >= 0.25
                or cur_status != "running"
            ):
                snapshot_for_db = self._to_dict_unlocked()
                snapshot_for_db["snapshot_seq"] = seq
                self._last_snapshot_sync_ts = now_ts
            # put_event only schedules a nonblocking queue write. Keep that
            # scheduling in event-log order so a concurrent done cannot reach
            # subscribers before an already accepted required event.
            for sub in self.subscribers:
                sub.put_event(event_name, data)

        if store is not None:
            try:
                store.append_event(
                    self.run_id,
                    seq,
                    event_name,
                    data,
                    snapshot=snapshot_for_db,
                    status=cur_status,
                    stream_status=cur_stream_status,
                    current_step=cur_step,
                )
                if cur_status in ("done", "error", "stopped"):
                    store.mark_terminal(
                        self.run_id,
                        status=cur_status,
                        stream_status=cur_stream_status or "done",
                        snapshot=snapshot_for_db or self.to_dict(),
                        end_time=float(end_time_val or now_ts),
                    )
            except Exception as exc:
                logging.getLogger(__name__).warning(
                    "Persist run event %s/%s failed: %s", self.run_id, event_name, exc
                )

    def _update_internal_state(self, event_name: str, data: Dict[str, Any]):
        if event_name == "question_required":
            question_id = data.get("question_id")
            if question_id and not any(item["question_id"] == question_id for item in self.interactions):
                self.interactions.append({
                    "kind": "question", "question_id": question_id,
                    "questions": deepcopy(data.get("questions", [])),
                    "status": "pending", "answers": [], "text": None,
                })
                del self.interactions[:-MAX_QUESTIONS_PER_RUN]
        elif event_name == "question_resolved":
            for item in self.interactions:
                if item["question_id"] == data.get("question_id"):
                    item.update(status=data.get("status", "closed"),
                                answers=deepcopy(data.get("answers") or []), text=data.get("text"))
                    break
        elif event_name == "thought_chunk":
            delta = data.get("delta", "")
            self.thought += delta
            self.stream_status = "thinking"
        elif event_name == "thought":
            c = data.get("content", "").strip()
            if c:
                self.thought = (self.thought + "\n\n" if self.thought else "") + c
        elif event_name == "code_start":
            self.stream_status = "executing"
            step = data.get("step", 1)
            self.current_step = step
            item = {"step": step, "code": data.get("code", ""), "status": "running"}
            idx = next((i for i, b in enumerate(self.code_blocks) if b.get("step") == step), -1)
            if idx >= 0:
                self.code_blocks[idx] = item
            else:
                self.code_blocks.append(item)
        elif event_name == "execution_chunk":
            step = data.get("step", 1)
            delta = str(data.get("delta") or "")
            if delta:
                idx = next((i for i, l in enumerate(self.execution_logs) if l.get("step") == step), -1)
                if idx >= 0:
                    existing_out = str(self.execution_logs[idx].get("output") or "")
                    self.execution_logs[idx] = {
                        **self.execution_logs[idx],
                        "output": (existing_out + delta)[-16000:],
                        "status": "running",
                    }
                else:
                    self.execution_logs.append(
                        {"step": step, "output": delta[-16000:], "status": "running"}
                    )
        elif event_name == "execution_result":
            step = data.get("step", 1)
            status = "error" if data.get("status") == "error" else "success"
            log_item = {"step": step, "output": data.get("output", ""), "status": status}
            if isinstance(data.get("kind"), str) and data["kind"]:
                log_item["kind"] = data["kind"]
            idx = next((i for i, l in enumerate(self.execution_logs) if l.get("step") == step), -1)
            if idx >= 0:
                self.execution_logs[idx] = log_item
            else:
                self.execution_logs.append(log_item)
            for b in self.code_blocks:
                if b.get("step") == step and b.get("status") == "running":
                    b["status"] = status
        elif event_name == "answer_start":
            self.stream_status = "answering"
            if data.get("reset"):
                self.content = ""
            for b in self.code_blocks:
                if b.get("status") == "running":
                    b["status"] = "success"
        elif event_name == "chunk":
            self.stream_status = "answering"
            self.content += data.get("delta", "")
        elif event_name == "message":
            self.stream_status = "answering"
            self.content = data.get("content", "") or self.content
        elif event_name == "done":
            if isinstance(data.get("message_id"), str):
                self.message_id = data["message_id"]
            terminal_status = data.get("status")
            if terminal_status == "stopped":
                self.status = "stopped"
                self.stream_status = "done"
            elif self.status == "error" or terminal_status == "error":
                self.status = "error"
                self.stream_status = "error"
            else:
                self.status = "done"
                self.stream_status = "done"
            self.end_time = time.time()
            if data.get("attachments"):
                self.attachments = data.get("attachments")
            elif data.get("files"):
                self.attachments = data.get("files")
            for b in self.code_blocks:
                if b.get("status") == "running":
                    b["status"] = "error" if self.status in ("error", "stopped") else "success"
        elif event_name == "error":
            self.status = "error"
            self.stream_status = "error"
            self.end_time = time.time()
            self.error = data.get("error", "未知错误")
            for b in self.code_blocks:
                if b.get("status") == "running":
                    b["status"] = "error"
        if event_name in ("done", "error"):
            for item in self.interactions:
                if item["status"] == "pending":
                    item["status"] = "cancelled" if self.status == "stopped" else "closed"

    def _to_dict_unlocked(self) -> Dict[str, Any]:
        elapsed = (self.end_time or time.time()) - self.start_time
        return {
            "run_id": self.run_id,
            "bot_id": self.bot_id,
            "user_msg_id": self.user_msg_id,
            "assistant_msg_id": self.assistant_msg_id,
            "message_id": self.message_id,
            "user_message": self.user_message,
            "attachments": self.attachments,
            "command": self.command,
            "question_followup": self.question_followup,
            "status": self.status,
            "stream_status": self.stream_status,
            "start_time": self.start_time,
            "elapsed_seconds": round(elapsed, 1),
            "thought": self.thought,
            "code_blocks": [dict(b) for b in self.code_blocks],
            "execution_logs": [dict(l) for l in self.execution_logs],
            "content": self.content,
            "current_step": self.current_step,
            "pending_approval": self.pending_approval,
            "pending_question": self._question_view_unlocked(self.pending_question),
            "interactions": deepcopy(self.interactions),
            "error": self.error
        }

    def to_dict(self) -> Dict[str, Any]:
        """导出当前快照（包含思维链、代码块、执行结果与文本）"""
        with self._lock:
            return self._to_dict_unlocked()


class AgentRunManager:
    """全局会话运行管理器（具备防内存泄漏的自动淘汰机制）"""
    def __init__(
        self,
        max_cached_runs: int = MAX_CACHED_RUNS,
        run_ttl_seconds: int = RUN_TTL_SECONDS,
        db_path: str | None = None,
    ):
        self.runs: Dict[str, AgentRun] = {}
        self.active_bot_runs: Dict[str, str] = {}  # scoped bot/user key -> active run_id
        self.max_cached_runs = max_cached_runs
        self.run_ttl_seconds = run_ttl_seconds
        self._db_path = db_path if isinstance(db_path, str) and db_path.strip() else None
        self.worker_id = f"node-{socket.gethostname()}-{os.getpid()}-{uuid.uuid4().hex[:8]}"
        self._lock = threading.Lock()

    def _state_store(self, db_path: str | None = None) -> AgentRunStateStore | None:
        candidate = db_path
        if not (isinstance(candidate, str) and candidate.strip()):
            candidate = self._db_path
        if not (isinstance(candidate, str) and candidate.strip()):
            meta_store = getattr(self._manager(), "metadata_store", None)
            meta_path = getattr(meta_store, "path", None)
            candidate = meta_path if isinstance(meta_path, str) and meta_path.strip() else None
        if not candidate:
            return None
        return AgentRunStateStore(candidate)

    def _start_remote_control_watcher(self, run: AgentRun) -> Callable[[], None]:
        store = run._state_store
        if store is None:
            return lambda: None

        stop_evt = threading.Event()
        wake_evt = threading.Event()
        unsub = get_notification_hub(store.db_path).subscribe(
            CHANNEL_RUN_COMMANDS,
            run.run_id,
            lambda _payload: wake_evt.set(),
        )

        def _apply_pending() -> None:
            with suppress(Exception):
                commands = store.claim_pending_commands(run.run_id)
                for cmd in commands:
                    ctype = cmd.get("command_type")
                    payload = cmd.get("payload") or {}
                    if ctype == "stop":
                        run.request_stop()
                    elif ctype == "approval_decision":
                        run.resolve_approval(
                            str(cmd.get("target_id") or ""),
                            str(payload.get("decision") or ""),
                        )
                    elif ctype == "question_response":
                        with suppress(QuestionValidationError):
                            run.resolve_question(
                                str(cmd.get("target_id") or ""),
                                str(payload.get("action") or ""),
                                answers=payload.get("answers"),
                                text=payload.get("text"),
                            )

        def _watch_loop() -> None:
            last_hb = time.monotonic()
            try:
                _apply_pending()
                while not stop_evt.is_set() and run.status == "running":
                    wake_evt.wait(timeout=0.35)
                    wake_evt.clear()
                    if stop_evt.is_set() or run.status != "running":
                        break
                    _apply_pending()
                    now_mono = time.monotonic()
                    if now_mono - last_hb >= RUN_HEARTBEAT_INTERVAL_SECONDS:
                        last_hb = now_mono
                        with suppress(Exception):
                            store.touch_heartbeat(run.run_id, snapshot=run.to_dict())
            finally:
                with suppress(Exception):
                    unsub()

        watcher_thread = threading.Thread(
            target=_watch_loop,
            daemon=True,
            name=f"RunWatcher-{run.run_id}",
        )
        watcher_thread.start()

        def _stop() -> None:
            stop_evt.set()
            wake_evt.set()
            with suppress(Exception):
                unsub()
            watcher_thread.join(timeout=1.5)

        return _stop

    def _manager(self):
        manager = getattr(self, "_bot_manager", None)
        if manager is None:
            from .bot_manager import bot_manager as manager
        return manager

    def _run_key(
        self,
        bot_id: str,
        user_id: str | None = None,
        issuer: str | None = None,
        tenant_id: str | None = None,
    ) -> str:
        active_scope = runtime_auth_scope.get()
        effective_user = user_id or active_scope.subject or runtime_user_id.get()
        effective_issuer = active_scope.issuer if issuer is None else str(issuer or "")
        effective_tenant = active_scope.tenant_id if tenant_id is None else str(tenant_id or "")
        manager = self._manager()
        bot = manager.get_bot(bot_id) if hasattr(manager, "get_bot") else None
        if (bot and bot.visibility == "private"
                and (bot.issuer, bot.tenant_id) == (effective_issuer, effective_tenant)):
            effective_user = str(bot.owner_id or "")
        if not effective_issuer and not effective_tenant:
            # Preserve the old key for local mode and existing integrations.
            return f"{bot_id}:{effective_user}"
        import hashlib

        identity = "\0".join(
            (str(bot_id), effective_issuer, effective_tenant, effective_user)
        )
        return f"{bot_id}:scope:{hashlib.sha256(identity.encode('utf-8')).hexdigest()[:24]}"

    def _evict_stale_runs_unlocked(self):
        now = time.time()
        active_run_ids = set(self.active_bot_runs.values())

        # 1. 淘汰已完成且已超过 TTL (默认 1 小时) 的 Run
        to_delete = []
        for run_id, run in self.runs.items():
            if run_id in active_run_ids or run.status == "running":
                continue
            if run.end_time and (now - run.end_time) > self.run_ttl_seconds:
                to_delete.append(run_id)

        for rid in to_delete:
            self.runs.pop(rid, None)

        # 2. 如果非活跃完成任务总数仍然超出上限，按创建时间淘汰最老的非活跃 Run
        if len(self.runs) > self.max_cached_runs:
            finished_runs = [
                (rid, r.start_time)
                for rid, r in self.runs.items()
                if rid not in active_run_ids and r.status != "running"
            ]
            finished_runs.sort(key=lambda x: x[1])
            excess_count = len(self.runs) - self.max_cached_runs
            for rid, _ in finished_runs[:excess_count]:
                self.runs.pop(rid, None)

    def get_active_run(
        self,
        bot_id: str,
        user_id: str | None = None,
        issuer: str | None = None,
        tenant_id: str | None = None,
    ) -> Optional[AgentRun]:
        with self._lock:
            run_id = self.active_bot_runs.get(
                self._run_key(bot_id, user_id, issuer, tenant_id)
            )
            if not run_id:
                return None
            run = self.runs.get(run_id)
            if run and run.status == "running":
                return run
            return None

    def list_active_runs(
        self,
        user_id: str | None = None,
        issuer: str | None = None,
        tenant_id: str | None = None,
        is_admin: bool | None = None,
    ) -> Dict[str, Dict[str, Any]]:
        """获取所有当前正在运行中的智能体任务快照简述"""
        result = {}
        active_scope = runtime_auth_scope.get()
        effective_issuer = active_scope.issuer if issuer is None else str(issuer or "")
        effective_tenant = active_scope.tenant_id if tenant_id is None else str(tenant_id or "")
        manager = self._manager()

        def can_view(bot_id: str) -> bool:
            # The run key folds every same-tenant caller of a private BOT into
            # its owner, so a matching key alone does not prove access.
            bot = manager.get_bot(bot_id) if hasattr(manager, "get_bot") else None
            return bool(bot) and manager.can_access_bot(
                bot, user_id=user_id, is_admin=is_admin, issuer=effective_issuer, tenant_id=effective_tenant,
            )

        with self._lock:
            for _run_key, run_id in list(self.active_bot_runs.items()):
                run = self.runs.get(run_id)
                requested_key = self._run_key(run.bot_id, user_id, effective_issuer, effective_tenant) if run else None
                key_matches = (
                    requested_key == _run_key
                    or (
                        run is not None
                        and not hasattr(run, "_scoped_conversation_key")
                        and _run_key == run.bot_id
                    )
                )
                if (
                    run
                    and run.status == "running"
                    and (user_id is None or key_matches)
                    and run.issuer == effective_issuer
                    and run.tenant_id == effective_tenant
                    and (user_id is None or can_view(run.bot_id))
                ):
                    elapsed = (run.end_time or time.time()) - run.start_time
                    result[run.bot_id] = {
                        "run_id": run.run_id,
                        "bot_id": run.bot_id,
                        "status": run.status,
                        "stream_status": run.stream_status,
                        "start_time": run.start_time,
                        "elapsed_seconds": round(elapsed, 1),
                        "current_step": run.current_step,
                        "user_message": run.user_message[:60] if run.user_message else "",
                    }

        store = self._state_store()
        if store is not None:
            with suppress(Exception):
                remote_rows = store.list_active_run_rows(
                    issuer=effective_issuer,
                    tenant_id=effective_tenant,
                )
                for row in remote_rows:
                    bot_id = row["bot_id"]
                    if bot_id in result:
                        continue
                    if user_id is not None:
                        expected_key = self._run_key(bot_id, user_id, effective_issuer, effective_tenant)
                        if row["run_key"] != expected_key and row["run_key"] != bot_id:
                            continue
                        if not can_view(bot_id):
                            continue
                    elapsed = (row.get("end_time") or time.time()) - row["start_time"]
                    result[bot_id] = {
                        "run_id": row["run_id"],
                        "bot_id": bot_id,
                        "status": row["status"],
                        "stream_status": row["stream_status"],
                        "start_time": row["start_time"],
                        "elapsed_seconds": round(elapsed, 1),
                        "current_step": row["current_step"],
                        "user_message": row["user_message"][:60] if row["user_message"] else "",
                    }
        return result

    def get_active_run_snapshot(
        self,
        bot_id: str,
        user_id: str | None = None,
        issuer: str | None = None,
        tenant_id: str | None = None,
    ) -> Optional[Dict[str, Any]]:
        """获取指定智能体在任意节点上运行的最新快照。"""
        local = self.get_active_run(bot_id, user_id, issuer, tenant_id)
        if local is not None:
            return local.to_dict()
        store = self._state_store()
        if store is None:
            return None
        active_scope = runtime_auth_scope.get()
        effective_issuer = active_scope.issuer if issuer is None else str(issuer or "")
        effective_tenant = active_scope.tenant_id if tenant_id is None else str(tenant_id or "")
        run_key = self._run_key(bot_id, user_id, effective_issuer, effective_tenant)
        row = store.get_active_run_row(
            run_key,
            issuer=effective_issuer,
            tenant_id=effective_tenant,
        )
        if row is None:
            return None
        snap = dict(row["snapshot"] or {})
        snap.setdefault("run_id", row["run_id"])
        snap.setdefault("bot_id", row["bot_id"])
        snap["last_seq"] = row["last_seq"]
        return snap

    def get_remote_active_run_info(
        self,
        bot_id: str,
        user_id: str | None = None,
        issuer: str | None = None,
        tenant_id: str | None = None,
    ) -> Optional[Dict[str, Any]]:
        """获取跨节点正在运行的远程会话元数据（供 SSE 中继拉流）。"""
        store = self._state_store()
        if store is None:
            return None
        active_scope = runtime_auth_scope.get()
        effective_issuer = active_scope.issuer if issuer is None else str(issuer or "")
        effective_tenant = active_scope.tenant_id if tenant_id is None else str(tenant_id or "")
        run_key = self._run_key(bot_id, user_id, effective_issuer, effective_tenant)
        row = store.get_active_run_row(
            run_key,
            issuer=effective_issuer,
            tenant_id=effective_tenant,
        )
        if row is None:
            return None
        return {
            "run_id": row["run_id"],
            "bot_id": row["bot_id"],
            "db_path": store.db_path,
            "last_seq": row["last_seq"],
            "snapshot": row["snapshot"],
        }

    def resolve_approval(
        self,
        bot_id: str,
        approval_id: str,
        decision: str,
        user_id: str | None = None,
        issuer: str | None = None,
        tenant_id: str | None = None,
    ) -> bool:
        """为指定智能体当前的挂起操作提交决策；仅运行发起人可以审批。"""
        run = self.get_active_run(bot_id, user_id, issuer, tenant_id)
        if run:
            if user_id is not None and (run.user_id, run.issuer, run.tenant_id) != (
                str(user_id or ""), str(issuer or ""), str(tenant_id or ""),
            ):
                return False
            return run.resolve_approval(approval_id, decision)

        store = self._state_store()
        if store is None:
            return False
        active_scope = runtime_auth_scope.get()
        effective_issuer = active_scope.issuer if issuer is None else str(issuer or "")
        effective_tenant = active_scope.tenant_id if tenant_id is None else str(tenant_id or "")
        run_key = self._run_key(bot_id, user_id, effective_issuer, effective_tenant)
        row = store.get_active_run_row(
            run_key,
            issuer=effective_issuer,
            tenant_id=effective_tenant,
        )
        if row is None:
            return False
        if user_id is not None and (row["user_id"], row["issuer"], row["tenant_id"]) != (
            str(user_id or ""), str(issuer or ""), str(tenant_id or ""),
        ):
            return False
        pending = (row["snapshot"] or {}).get("pending_approval")
        if not isinstance(pending, dict) or pending.get("approval_id") != approval_id:
            return False
        normalized = str(decision or "").strip().lower()
        if normalized not in {"approve", "reject"}:
            return False
        if pending.get("durable") or pending.get("durable_supported"):
            from .durable_approvals import SqliteDurableApprovalStore

            SqliteDurableApprovalStore(store.db_path).mark_inline_resolved(
                approval_id,
                decision=normalized,
                decided_by=str(row["user_id"] or ""),
                run_id=row["run_id"],
            )
        store.enqueue_command(
            run_id=row["run_id"],
            bot_id=bot_id,
            issuer=row["issuer"],
            tenant_id=row["tenant_id"],
            user_id=row["user_id"],
            command_type="approval_decision",
            target_id=approval_id,
            payload={"decision": normalized},
        )
        return True

    def resolve_question(
        self,
        bot_id: str,
        run_id: str,
        question_id: str,
        action: str,
        *,
        answers: Any = None,
        text: Any = None,
        user_id: str | None = None,
        issuer: str | None = None,
        tenant_id: str | None = None,
    ) -> str:
        """Submit the initiator's answer: resolved, not_found, forbidden or conflict."""
        run = self.get_active_run(bot_id, user_id, issuer, tenant_id)
        if run is not None and run.run_id == run_id:
            # Private BOT runs are keyed by owner, so a shared key does not prove
            # this caller started the run.  Only the initiator may answer.
            if (run.user_id, run.issuer, run.tenant_id) != (
                str(user_id or ""), str(issuer or ""), str(tenant_id or ""),
            ):
                return "forbidden"
            if run.resolve_question(question_id, action, answers=answers, text=text):
                return "resolved"
            return "conflict"

        store = self._state_store()
        if store is None:
            return "not_found"
        row = store.get_run_row(run_id)
        if row is None or row["status"] != "running" or row["bot_id"] != bot_id:
            return "not_found"
        if (row["user_id"], row["issuer"], row["tenant_id"]) != (
            str(user_id or ""), str(issuer or ""), str(tenant_id or ""),
        ):
            return "forbidden"
        pending = (row["snapshot"] or {}).get("pending_question")
        if not isinstance(pending, dict) or pending.get("question_id") != question_id:
            return "conflict"
        normalized_action = str(action or "").strip().lower()
        if normalized_action not in QUESTION_ACTIONS:
            raise QuestionValidationError("action 必须是 answer、skip 或 reply")
        if normalized_action == "answer":
            validate_answers(pending.get("questions") or [], answers)
        elif normalized_action == "reply":
            validate_reply_text(text)

        store.enqueue_command(
            run_id=run_id,
            bot_id=bot_id,
            issuer=row["issuer"],
            tenant_id=row["tenant_id"],
            user_id=row["user_id"],
            command_type="question_response",
            target_id=question_id,
            payload={"action": normalized_action, "answers": answers, "text": text},
        )
        return "resolved"

    def stop_run(
        self,
        bot_id: str,
        user_id: str | None = None,
        issuer: str | None = None,
        tenant_id: str | None = None,
    ) -> bool:
        """停止指定智能体的当前任务（支持跨节点投递停止指令）"""
        run = self.get_active_run(bot_id, user_id, issuer, tenant_id)
        if run:
            run.request_stop()
            with self._lock:
                run_key = self._run_key(bot_id, user_id, issuer, tenant_id)
                if self.active_bot_runs.get(run_key) == run.run_id:
                    self.active_bot_runs.pop(run_key, None)
            return True

        store = self._state_store()
        if store is None:
            return False
        active_scope = runtime_auth_scope.get()
        effective_issuer = active_scope.issuer if issuer is None else str(issuer or "")
        effective_tenant = active_scope.tenant_id if tenant_id is None else str(tenant_id or "")
        run_key = self._run_key(bot_id, user_id, effective_issuer, effective_tenant)
        row = store.get_active_run_row(
            run_key,
            issuer=effective_issuer,
            tenant_id=effective_tenant,
        )
        if row is None:
            return False
        store.enqueue_command(
            run_id=row["run_id"],
            bot_id=bot_id,
            issuer=row["issuer"],
            tenant_id=row["tenant_id"],
            user_id=row["user_id"],
            command_type="stop",
        )
        return True

    def stop_all_runs(self, bot_id: str) -> int:
        """Stop every active run for a BOT before its definition is deleted."""
        runs_to_stop: list[AgentRun] = []
        stopped_ids: set[str] = set()
        with self._lock:
            active_run_ids = {
                run_id
                for key, run_id in self.active_bot_runs.items()
                if str(key).startswith(f"{bot_id}:")
            }
            for run_id in active_run_ids:
                run = self.runs.get(run_id)
                if run and run.status == "running":
                    runs_to_stop.append(run)
                    stopped_ids.add(run.run_id)
            for key, run_id in list(self.active_bot_runs.items()):
                if run_id in active_run_ids:
                    self.active_bot_runs.pop(key, None)
        for run in runs_to_stop:
            run.request_stop()

        remote_stopped = 0
        store = self._state_store()
        if store is not None:
            with suppress(Exception):
                for row in store.list_active_run_ids_for_bot(bot_id):
                    if row["run_id"] in stopped_ids:
                        continue
                    store.enqueue_command(
                        run_id=row["run_id"],
                        bot_id=bot_id,
                        issuer=row["issuer"],
                        tenant_id=row["tenant_id"],
                        user_id=row["user_id"],
                        command_type="stop",
                    )
                    remote_stopped += 1
        return len(runs_to_stop) + remote_stopped

    def start_run(
        self,
        bot_id: str,
        user_message: str,
        engine,
        bot_manager,
        client_msg_id: Optional[str] = None,
        attachments: Optional[List[Dict[str, Any]]] = None,
        skip_user_append: bool = False,
        user_id: str = "local",
        is_admin: bool = True,
        is_operator: bool = True,
        issuer: str = "",
        tenant_id: str = "",
        command: Optional[Dict[str, Any]] = None,
        question_followup: Optional[Dict[str, Any]] = None,
    ) -> AgentRun:
        """启动新的后台执行任务（若已有运行中的任务先中止旧任务）"""
        self._bot_manager = bot_manager
        guard = bot_manager._history_storage_lock(bot_id, user_id) if hasattr(bot_manager, "_history_storage_lock") else nullcontext()
        old_run_to_stop: Optional[AgentRun] = None
        with guard, self._lock:
            self._evict_stale_runs_unlocked()
            old_run_id = self.active_bot_runs.get(
                self._run_key(bot_id, user_id, issuer, tenant_id)
            )
            if old_run_id and old_run_id in self.runs:
                old_run = self.runs[old_run_id]
                if old_run.status == "running":
                    old_run_to_stop = old_run

            raw_db_path = getattr(getattr(bot_manager, "metadata_store", None), "path", None)
            db_path = raw_db_path if isinstance(raw_db_path, str) and raw_db_path.strip() else self._db_path
            store = self._state_store(db_path)
            run_id = f"run_{bot_id}_{uuid.uuid4().hex}"
            run = AgentRun(
                run_id,
                bot_id,
                user_message,
                client_msg_id=client_msg_id,
                attachments=attachments,
                skip_user_append=skip_user_append,
                user_id=user_id,
                is_admin=is_admin,
                is_operator=is_operator,
                issuer=issuer,
                tenant_id=tenant_id,
                command=command,
                question_followup=question_followup,
                db_path=db_path,
            )
            run._state_store = store
            self.runs[run_id] = run
            run.conversation_key = self._run_key(bot_id, user_id, issuer, tenant_id)
            run._scoped_conversation_key = True
            self.active_bot_runs[run.conversation_key] = run_id

        if old_run_to_stop is not None:
            old_run_to_stop.request_stop()
        elif store is not None:
            with suppress(Exception):
                remote_prev = store.get_active_run_row(
                    run.conversation_key,
                    issuer=str(issuer or ""),
                    tenant_id=str(tenant_id or ""),
                )
                if remote_prev is not None and remote_prev["run_id"] != run.run_id:
                    store.enqueue_command(
                        run_id=remote_prev["run_id"],
                        bot_id=bot_id,
                        issuer=remote_prev["issuer"],
                        tenant_id=remote_prev["tenant_id"],
                        user_id=remote_prev["user_id"],
                        command_type="stop",
                    )

        if store is not None:
            with suppress(Exception):
                init_snap = run.to_dict()
                init_snap["snapshot_seq"] = 0
                store.register_run(
                    run_id=run.run_id,
                    bot_id=run.bot_id,
                    run_key=run.conversation_key,
                    issuer=run.issuer,
                    tenant_id=run.tenant_id,
                    user_id=run.user_id,
                    worker_id=self.worker_id,
                    user_message=run.user_message,
                    snapshot=init_snap,
                    start_time=run.start_time,
                )

        worker = threading.Thread(
            target=self._execute_run_worker,
            args=(run, engine, bot_manager),
            daemon=True,
            name=f"Worker-{run_id}"
        )
        worker.start()
        return run

    def resume_durable_approval(
        self,
        record: Dict[str, Any],
        engine,
        bot_manager,
        *,
        user_id: str = "local",
        is_admin: bool = True,
        is_operator: bool = True,
        issuer: str = "",
        tenant_id: str = "",
        cloud_client_factory=None,
    ) -> AgentRun:
        """Deterministically execute an approved action and resume the assistant asynchronously."""
        bot_id = str(record["bot_id"])
        summary_label = str(record.get("api_id") or record.get("api_path") or "云接口")
        prompt_summary = f"已批准挂起操作 {summary_label}（{record['approval_id']}），正在自动执行并续跑。"
        self._bot_manager = bot_manager
        guard = (
            bot_manager._history_storage_lock(bot_id, user_id)
            if hasattr(bot_manager, "_history_storage_lock")
            else nullcontext()
        )
        old_run_to_stop: Optional[AgentRun] = None
        raw_db_path = getattr(getattr(bot_manager, "metadata_store", None), "path", None)
        db_path = raw_db_path if isinstance(raw_db_path, str) and raw_db_path.strip() else self._db_path
        store = self._state_store(db_path)
        with guard, self._lock:
            self._evict_stale_runs_unlocked()
            old_run_id = self.active_bot_runs.get(
                self._run_key(bot_id, user_id, issuer, tenant_id)
            )
            if old_run_id and old_run_id in self.runs:
                old_run = self.runs[old_run_id]
                if old_run.status == "running":
                    old_run_to_stop = old_run

            run_id = f"run_{bot_id}_{uuid.uuid4().hex}"
            run = AgentRun(
                run_id,
                bot_id,
                prompt_summary,
                skip_user_append=True,
                user_id=user_id,
                is_admin=is_admin,
                is_operator=is_operator,
                issuer=issuer,
                tenant_id=tenant_id,
                db_path=db_path,
                original_prompt=str(record.get("original_prompt") or ""),
            )
            run._state_store = store
            self.runs[run_id] = run
            run.conversation_key = self._run_key(bot_id, user_id, issuer, tenant_id)
            run._scoped_conversation_key = True
            self.active_bot_runs[run.conversation_key] = run_id

        if old_run_to_stop is not None:
            old_run_to_stop.request_stop()
        elif store is not None:
            with suppress(Exception):
                remote_prev = store.get_active_run_row(
                    run.conversation_key,
                    issuer=str(issuer or ""),
                    tenant_id=str(tenant_id or ""),
                )
                if remote_prev is not None and remote_prev["run_id"] != run.run_id:
                    store.enqueue_command(
                        run_id=remote_prev["run_id"],
                        bot_id=bot_id,
                        issuer=remote_prev["issuer"],
                        tenant_id=remote_prev["tenant_id"],
                        user_id=remote_prev["user_id"],
                        command_type="stop",
                    )

        if store is not None:
            with suppress(Exception):
                init_snap = run.to_dict()
                init_snap["snapshot_seq"] = 0
                store.register_run(
                    run_id=run.run_id,
                    bot_id=run.bot_id,
                    run_key=run.conversation_key,
                    issuer=run.issuer,
                    tenant_id=run.tenant_id,
                    user_id=run.user_id,
                    worker_id=self.worker_id,
                    user_message=run.user_message,
                    snapshot=init_snap,
                    start_time=run.start_time,
                )

        worker = threading.Thread(
            target=self._execute_resumed_approval_worker,
            args=(run, engine, bot_manager, dict(record), cloud_client_factory),
            daemon=True,
            name=f"ResumeWorker-{run_id}",
        )
        worker.start()
        return run

    def _execute_resumed_approval_worker(
        self,
        run: AgentRun,
        engine,
        bot_manager,
        record: Dict[str, Any],
        cloud_client_factory=None,
    ):
        """Run deterministic approved cloud call first, then wake engine to continue."""
        from .durable_approvals import (
            SqliteDurableApprovalStore,
            execute_approved_cloud_action,
        )

        token = runtime_user_id.set(run.user_id)
        scope_token = runtime_auth_scope.set(
            AuthScope(
                issuer=run.issuer,
                tenant_id=run.tenant_id,
                subject=run.user_id,
            )
        )
        admin_token = runtime_is_admin.set(run.is_admin)
        operator_token = runtime_is_operator.set(run.is_operator)
        invocation_token = runtime_agent_invocation.set((run.run_id, run.bot_id))
        root_bot_token = runtime_root_bot_id.set(run.bot_id)
        pins_snapshot: dict[str, str] = {}
        with suppress(Exception):
            from ..openapi_store import OpenApiServiceStore

            pins_snapshot = OpenApiServiceStore().snapshot_active_env_pins(runtime_auth_scope.get())
        rec_svc = str(record.get("service") or "").strip().lower()
        rec_env = str(record.get("environment_id") or "").strip()
        if rec_svc and rec_env:
            pins_snapshot[rec_svc] = rec_env
        openapi_pins_token = runtime_openapi_env_pins.set(pins_snapshot or None)
        stream_gen = None
        store = SqliteDurableApprovalStore(run.db_path)
        stop_watcher = self._start_remote_control_watcher(run)
        try:
            if run.is_stopped:
                store.mark_execution_result(
                    record["approval_id"],
                    status="CANCELLED",
                    execution_result={"ok": False, "error": "任务已被人工中止，未执行该已批准动作"},
                    resumed_run_id=run.run_id,
                )
                return
            run.dispatch_event("status", {"status": "executing", "step": 1})
            try:
                exec_res = execute_approved_cloud_action(
                    record,
                    cloud_client_factory=cloud_client_factory,
                    db_path=run.db_path,
                    bot_manager=bot_manager,
                )
                store.mark_execution_result(
                    record["approval_id"],
                    status="EXECUTED" if exec_res.get("ok") else "FAILED",
                    execution_result=exec_res,
                    resumed_run_id=run.run_id,
                )
            except Exception as exc:
                exec_res = {"ok": False, "error": str(exc)}
                store.mark_execution_result(
                    record["approval_id"],
                    status="FAILED",
                    execution_result=exec_res,
                    resumed_run_id=run.run_id,
                )

            if engine is None:
                run.dispatch_event(
                    "message",
                    {"content": f"已完成批准动作执行：{json.dumps(exec_res, ensure_ascii=False, default=str)}"},
                )
                run.dispatch_event("done", {"status": "done"})
                return

            exec_json = json.dumps(exec_res, ensure_ascii=False, default=str)[:12000]
            continuation_prompt = (
                f"【异步高危审批已获授权并完成确定性执行】\n"
                f"- 审批单 ID：{record['approval_id']}\n"
                f"- 原始任务目标：{record.get('original_prompt') or '执行高危云接口操作'}\n"
                f"- 已执行接口：{record.get('api_id') or record.get('api_path')}（环境：{record.get('environment_id') or '默认环境'}）\n"
                f"- 挂起前摘要：{record.get('context_summary') or '无'}\n"
                f"- 真实执行结果 JSON：\n{exec_json}\n\n"
                "请基于以上真实执行结果向用户清晰总结已完成的操作结果与影响，若原任务还有后续只读核查步骤请继续完成；切勿重复调用同一已执行的高危写接口。"
            )
            stream_gen = engine.run_agent_stream(
                run.bot_id,
                continuation_prompt,
                skip_user_append=True,
                stop_checker=lambda: run.is_stopped,
                approval_requester=run.request_approval,
                question_requester=run.request_question,
                execution_controller=run.set_execution_terminator,
                commit_guard=run.commit_guard,
            )
            for event_obj in stream_gen:
                if run.is_stopped:
                    break
                evt_name = event_obj.get("event", "message")
                run.dispatch_event(evt_name, event_obj.get("data", {}))
                if evt_name in ("done", "error"):
                    break
        except Exception as e:
            if not run.is_stopped:
                run.dispatch_event("error", {"error": str(e)})
                run.dispatch_event("done", {"status": "error"})
        finally:
            close_stream = getattr(stream_gen, "close", None)
            if close_stream:
                try:
                    close_stream()
                except Exception:
                    logging.getLogger(__name__).exception(
                        "Resumed approval cleanup failed for %s", run.run_id
                    )
            runtime_openapi_env_pins.reset(openapi_pins_token)
            runtime_root_bot_id.reset(root_bot_token)
            runtime_agent_invocation.reset(invocation_token)
            runtime_is_admin.reset(admin_token)
            runtime_is_operator.reset(operator_token)
            runtime_user_id.reset(token)
            runtime_auth_scope.reset(scope_token)
            with run._lock:
                needs_done = run.status == "running"
            if needs_done:
                run.dispatch_event("done", {"status": "done"})
            stop_watcher()
            with self._lock:
                run_key = run.conversation_key
                if self.active_bot_runs.get(run_key) == run.run_id:
                    self.active_bot_runs.pop(run_key, None)
                self._evict_stale_runs_unlocked()

    def _execute_run_worker(self, run: AgentRun, engine, bot_manager):
        """后台独立工作线程：执行 agent_engine 并持续分发事件"""
        token = runtime_user_id.set(run.user_id)
        scope_token = runtime_auth_scope.set(
            AuthScope(
                issuer=run.issuer,
                tenant_id=run.tenant_id,
                subject=run.user_id,
            )
        )
        admin_token = runtime_is_admin.set(run.is_admin)
        operator_token = runtime_is_operator.set(run.is_operator)
        invocation_token = runtime_agent_invocation.set((run.run_id, run.bot_id))
        root_bot_token = runtime_root_bot_id.set(run.bot_id)
        pins_snapshot: dict[str, str] = {}
        with suppress(Exception):
            from ..openapi_store import OpenApiServiceStore

            pins_snapshot = OpenApiServiceStore().snapshot_active_env_pins(runtime_auth_scope.get())
        openapi_pins_token = runtime_openapi_env_pins.set(pins_snapshot or None)
        stream_gen = None
        stop_watcher = self._start_remote_control_watcher(run)
        try:
            stream_gen = engine.run_agent_stream(
                run.bot_id, run.user_message, attachments=run.attachments,
                skip_user_append=run.skip_user_append,
                stop_checker=lambda: run.is_stopped,
                approval_requester=run.request_approval,
                question_requester=run.request_question,
                execution_controller=run.set_execution_terminator,
                commit_guard=run.commit_guard,
                **({"command": run.command} if run.command else {}),
                **({"question_followup": run.question_followup} if run.question_followup else {}),
            )
            for event_obj in stream_gen:
                if run.is_stopped:
                    break
                evt_name = event_obj.get("event", "message")
                run.dispatch_event(evt_name, event_obj.get("data", {}))
                if evt_name in ("done", "error"):
                    break
        except Exception as e:
            if not run.is_stopped:
                run.dispatch_event("error", {"error": str(e)})
                run.dispatch_event("done", {"status": "error"})
        finally:
            close_stream = getattr(stream_gen, "close", None)
            if close_stream:
                try:
                    close_stream()
                except Exception:
                    logging.getLogger(__name__).exception("Agent stream cleanup failed for %s", run.run_id)
            runtime_openapi_env_pins.reset(openapi_pins_token)
            runtime_root_bot_id.reset(root_bot_token)
            runtime_agent_invocation.reset(invocation_token)
            runtime_is_admin.reset(admin_token)
            runtime_is_operator.reset(operator_token)
            runtime_user_id.reset(token)
            runtime_auth_scope.reset(scope_token)
            with run._lock:
                needs_done = run.status == "running"
            if needs_done:
                run.dispatch_event("done", {"status": "done"})
            stop_watcher()
            with self._lock:
                run_key = run.conversation_key
                if self.active_bot_runs.get(run_key) == run.run_id:
                    self.active_bot_runs.pop(run_key, None)
                self._evict_stale_runs_unlocked()


# 单例实例
agent_run_manager = AgentRunManager()
