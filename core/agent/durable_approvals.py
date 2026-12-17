"""Durable SQLite-backed human-in-the-loop approvals with Option 2 hybrid suspend & resume."""

from __future__ import annotations

from contextlib import suppress
import hashlib
import json
import time
from typing import Any, Callable

from pydantic import BaseModel, ConfigDict, Field

from core.cloud_policy import CloudAccessPolicy, evaluate_api_access, resolve_cloud_api
from core.db_backend import is_postgres_url
from core.namespace import get_env
from core.runtime_context import openapi_env_pins
from core.persistence import (
    SqliteAppSettingsStore,
    SqliteAuditStore,
    _json_load_value,
    database_path,
    open_database,
)

DEFAULT_INLINE_WAIT_SECONDS = 60
MIN_INLINE_WAIT_SECONDS = 5
MAX_INLINE_WAIT_SECONDS = 300
DEFAULT_APPROVAL_TTL_HOURS = 168  # 7 days
MAX_APPROVAL_TTL_HOURS = 8760   # 365 days; 0 = never expire
APPROVAL_POLICY_SETTINGS_KEY = "agent.approval_policy.v1"

_ACTIVE_STATUSES = ("PENDING", "SUSPENDED")


class ApprovalPolicyConfig(BaseModel):
    """Global high-risk approval inline-wait & durable retention settings."""

    model_config = ConfigDict(extra="forbid")

    inline_wait_seconds: int = Field(
        default=DEFAULT_INLINE_WAIT_SECONDS,
        ge=MIN_INLINE_WAIT_SECONDS,
        le=MAX_INLINE_WAIT_SECONDS,
    )
    ttl_hours: int = Field(
        default=DEFAULT_APPROVAL_TTL_HOURS,
        ge=0,
        le=MAX_APPROVAL_TTL_HOURS,
    )


def _env_int(name: str) -> int | None:
    raw = get_env(name)
    if raw is None or not str(raw).strip():
        return None
    try:
        return int(str(raw).strip())
    except ValueError:
        return None


def load_approval_policy(
    db_path: str | None = None,
    *,
    issuer: str = "",
    tenant_id: str = "",
) -> ApprovalPolicyConfig:
    """Resolve global approval policy from SQLite settings store -> env -> defaults."""
    merged: dict[str, Any] = {}
    env_inline = _env_int("TC_STUDIO_APPROVAL_INLINE_WAIT_SECONDS")
    if env_inline is not None:
        merged["inline_wait_seconds"] = env_inline
    env_ttl = _env_int("TC_STUDIO_APPROVAL_TTL_HOURS")
    if env_ttl is not None:
        merged["ttl_hours"] = env_ttl

    try:
        store = SqliteAppSettingsStore(db_path) if db_path else SqliteAppSettingsStore()
        row = store.get(APPROVAL_POLICY_SETTINGS_KEY, issuer=issuer, tenant_id=tenant_id)
        if not row and (issuer or tenant_id):
            row = store.get(APPROVAL_POLICY_SETTINGS_KEY, issuer="", tenant_id="")
        if row and isinstance(row.get("value"), dict):
            merged.update(row["value"])
    except Exception:
        pass

    return ApprovalPolicyConfig.model_validate(merged)


def save_approval_policy(
    policy: ApprovalPolicyConfig,
    *,
    actor_subject: str,
    issuer: str = "",
    tenant_id: str = "",
    db_path: str | None = None,
) -> dict[str, Any]:
    """Persist global approval wait & TTL policy."""
    store = SqliteAppSettingsStore(db_path) if db_path else SqliteAppSettingsStore()
    return store.set(
        APPROVAL_POLICY_SETTINGS_KEY,
        policy.model_dump(mode="json"),
        issuer=issuer,
        tenant_id=tenant_id,
        updated_by=actor_subject,
    )


def compute_action_digest(
    *,
    api_id: str,
    canonical_action: str,
    service: str,
    payload: dict[str, Any] | None,
    environment_id: str,
) -> str:
    """Return canonical SHA-256 hex digest pinning the exact approved action & payload."""
    canonical = json.dumps(
        {
            "api_id": str(api_id or ""),
            "canonical_action": str(canonical_action or ""),
            "service": str(service or ""),
            "payload": payload or {},
            "environment_id": str(environment_id or ""),
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _row_to_record(row: Any) -> dict[str, Any]:
    payload_val = _json_load_value(row["payload_json"], default={})
    exec_val = (
        _json_load_value(row["execution_result_json"], default=None)
        if row["execution_result_json"] is not None
        else None
    )
    return {
        "approval_id": str(row["approval_id"]),
        "bot_id": str(row["bot_id"]),
        "run_id": str(row["run_id"] or ""),
        "issuer": str(row["issuer"] or ""),
        "tenant_id": str(row["tenant_id"] or ""),
        "owner_subject": str(row["owner_subject"] or "local"),
        "kind": str(row["kind"] or "cloud_api"),
        "status": str(row["status"] or "PENDING"),
        "api_path": str(row["api_path"] or ""),
        "api_id": str(row["api_id"] or ""),
        "canonical_action": str(row["canonical_action"] or ""),
        "service": str(row["service"] or ""),
        "payload": payload_val if isinstance(payload_val, dict) else {},
        "action_digest": str(row["action_digest"] or ""),
        "environment_id": str(row["environment_id"] or ""),
        "warning": str(row["warning"] or ""),
        "target_summary": str(row["target_summary"] or ""),
        "original_prompt": str(row["original_prompt"] or ""),
        "context_summary": str(row["context_summary"] or ""),
        "decision": row["decision"],
        "decided_by": str(row["decided_by"] or ""),
        "decided_at": float(row["decided_at"]) if row["decided_at"] is not None else None,
        "resumed_run_id": row["resumed_run_id"],
        "execution_result": exec_val,
        "created_at": float(row["created_at"]),
        "expires_at": float(row["expires_at"]) if row["expires_at"] is not None else None,
        "updated_at": float(row["updated_at"]),
    }


def _record_decision_from_status(status: str) -> str | None:
    if status == "SUSPENDED":
        return "suspended"
    if status in {"APPROVED", "EXECUTED"}:
        return "approve"
    if status == "FAILED":
        return "failed"
    if status in {"REJECTED", "CANCELLED"}:
        return "reject"
    if status == "EXPIRED":
        return "expired"
    return None


def to_card_view(record: dict[str, Any]) -> dict[str, Any]:
    """Serialize a durable approval record into frontend ConsentGateCard shape."""
    return {
        "approval_id": record["approval_id"],
        "bot_id": record["bot_id"],
        "run_id": record["run_id"],
        "kind": record["kind"],
        "status": record["status"],
        "api_path": record["api_path"],
        "api_id": record["api_id"],
        "canonical_action": record["canonical_action"],
        "service": record["service"],
        "payload": record["payload"],
        "warning": record["warning"],
        "target_summary": record["target_summary"],
        "environment_id": record["environment_id"],
        "original_prompt": record.get("original_prompt") or "",
        "durable": True,
        "created_at": record["created_at"],
        "decided_at": record.get("decided_at"),
        "expires_at": record["expires_at"],
        "decision": _record_decision_from_status(record["status"]),
        "resumed_run_id": record.get("resumed_run_id"),
        "execution_result": record.get("execution_result"),
    }


class SqliteDurableApprovalStore:
    """Transactional SQLite store for suspendable/resumable high-risk approvals."""

    def __init__(self, path: str | None = None) -> None:
        self.path = database_path(path)

    def create_pending(
        self,
        *,
        approval_id: str,
        bot_id: str,
        run_id: str,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "local",
        kind: str = "cloud_api",
        api_path: str = "",
        api_id: str = "",
        canonical_action: str = "",
        service: str = "",
        payload: dict[str, Any] | None = None,
        environment_id: str = "",
        warning: str = "",
        target_summary: str = "",
        original_prompt: str = "",
        context_summary: str = "",
        ttl_hours: int = DEFAULT_APPROVAL_TTL_HOURS,
        expires_at: float | None = None,
    ) -> dict[str, Any]:
        now = time.time()
        effective_expires = expires_at
        if effective_expires is None and int(ttl_hours) > 0:
            effective_expires = now + int(ttl_hours) * 3600.0
        clean_payload = dict(payload or {})
        digest = compute_action_digest(
            api_id=api_id or api_path,
            canonical_action=canonical_action or api_id or api_path,
            service=service,
            payload=clean_payload,
            environment_id=environment_id,
        )
        payload_json = json.dumps(clean_payload, ensure_ascii=False, default=str)[:65_536]
        connection = open_database(self.path)
        try:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """
                INSERT INTO durable_approvals (
                    approval_id, bot_id, run_id, issuer, tenant_id, owner_subject,
                    kind, status, api_path, api_id, canonical_action, service,
                    payload_json, action_digest, environment_id, warning,
                    target_summary, original_prompt, context_summary,
                    created_at, expires_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'PENDING', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(approval_id),
                    str(bot_id),
                    str(run_id or ""),
                    str(issuer or ""),
                    str(tenant_id or ""),
                    str(owner_subject or "local"),
                    str(kind or "cloud_api"),
                    str(api_path or ""),
                    str(api_id or ""),
                    str(canonical_action or ""),
                    str(service or ""),
                    payload_json,
                    digest,
                    str(environment_id or ""),
                    str(warning or "")[:1024],
                    str(target_summary or "")[:1024],
                    str(original_prompt or "")[:4096],
                    str(context_summary or "")[:8192],
                    now,
                    effective_expires,
                    now,
                ),
            )
            row = connection.execute(
                "SELECT * FROM durable_approvals WHERE approval_id = ?",
                (str(approval_id),),
            ).fetchone()
            connection.commit()
            return _row_to_record(row)
        finally:
            connection.close()

    def get(self, approval_id: str) -> dict[str, Any] | None:
        connection = open_database(self.path)
        try:
            row = connection.execute(
                "SELECT * FROM durable_approvals WHERE approval_id = ?",
                (str(approval_id),),
            ).fetchone()
            return _row_to_record(row) if row is not None else None
        finally:
            connection.close()

    def mark_suspended(self, approval_id: str) -> bool:
        now = time.time()
        connection = open_database(self.path)
        try:
            connection.execute("BEGIN IMMEDIATE")
            cur = connection.execute(
                """
                UPDATE durable_approvals
                SET status = 'SUSPENDED', decision = 'suspended', updated_at = ?
                WHERE approval_id = ? AND status = 'PENDING'
                """,
                (now, str(approval_id)),
            )
            connection.commit()
            return cur.rowcount > 0
        finally:
            connection.close()

    def mark_inline_resolved(
        self,
        approval_id: str,
        *,
        decision: str,
        decided_by: str,
        run_id: str | None = None,
    ) -> bool:
        normalized = str(decision or "").strip().lower()
        target_status = "APPROVED" if normalized == "approve" else "REJECTED"
        now = time.time()
        connection = open_database(self.path)
        try:
            connection.execute("BEGIN IMMEDIATE")
            cur = connection.execute(
                """
                UPDATE durable_approvals
                SET status = ?, decision = ?, decided_by = ?, decided_at = ?,
                    resumed_run_id = COALESCE(?, resumed_run_id),
                    execution_result_json = COALESCE(execution_result_json, '{"mode":"inline"}'),
                    updated_at = ?
                WHERE approval_id = ? AND status IN ('PENDING', 'SUSPENDED')
                """,
                (
                    target_status,
                    normalized,
                    str(decided_by or ""),
                    now,
                    run_id,
                    now,
                    str(approval_id),
                ),
            )
            connection.commit()
            return cur.rowcount > 0
        finally:
            connection.close()

    def cancel_pending(
        self,
        approval_id: str,
        *,
        reason: str = "cancelled",
    ) -> bool:
        """Cancel a still-pending or suspended approval without clobbering decided ones."""
        now = time.time()
        connection = open_database(self.path)
        try:
            connection.execute("BEGIN IMMEDIATE")
            cur = connection.execute(
                """
                UPDATE durable_approvals
                SET status = 'CANCELLED', decision = ?, updated_at = ?
                WHERE approval_id = ? AND status IN ('PENDING', 'SUSPENDED')
                """,
                (str(reason or "cancelled"), now, str(approval_id)),
            )
            connection.commit()
            return cur.rowcount > 0
        finally:
            connection.close()

    def cancel_for_bot(
        self,
        bot_id: str,
        *,
        owner_subject: str | None = None,
        issuer: str | None = None,
        tenant_id: str | None = None,
        reason: str = "cancelled",
    ) -> int:
        """Cancel active pending/suspended approvals for a bot (optionally scoped to owner)."""
        now = time.time()
        connection = open_database(self.path)
        try:
            connection.execute("BEGIN IMMEDIATE")
            if owner_subject is not None:
                cur = connection.execute(
                    """
                    UPDATE durable_approvals
                    SET status = 'CANCELLED', decision = ?, updated_at = ?
                    WHERE bot_id = ? AND issuer = ? AND tenant_id = ? AND owner_subject = ?
                      AND status IN ('PENDING', 'SUSPENDED')
                    """,
                    (
                        str(reason or "cancelled"),
                        now,
                        str(bot_id),
                        str(issuer or ""),
                        str(tenant_id or ""),
                        str(owner_subject),
                    ),
                )
            else:
                cur = connection.execute(
                    """
                    UPDATE durable_approvals
                    SET status = 'CANCELLED', decision = ?, updated_at = ?
                    WHERE bot_id = ? AND status IN ('PENDING', 'SUSPENDED')
                    """,
                    (str(reason or "cancelled"), now, str(bot_id)),
                )
            connection.commit()
            return int(cur.rowcount or 0)
        finally:
            connection.close()

    def decide_atomic(
        self,
        approval_id: str,
        *,
        bot_id: str,
        owner_subject: str,
        issuer: str = "",
        tenant_id: str = "",
        decision: str,
        allow_pending: bool = False,
    ) -> tuple[str, dict[str, Any] | None]:
        """Atomically transition a SUSPENDED (or optionally PENDING) approval under BEGIN IMMEDIATE."""
        normalized = str(decision or "").strip().lower()
        if normalized not in {"approve", "reject"}:
            raise ValueError("decision 必须是 approve 或 reject")
        now = time.time()
        connection = open_database(self.path)
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM durable_approvals WHERE approval_id = ? AND bot_id = ?",
                (str(approval_id), str(bot_id)),
            ).fetchone()
            if row is None:
                connection.commit()
                return "not_found", None
            rec = _row_to_record(row)
            if (rec["owner_subject"], rec["issuer"], rec["tenant_id"]) != (
                str(owner_subject or ""),
                str(issuer or ""),
                str(tenant_id or ""),
            ):
                connection.commit()
                return "forbidden", rec
            if rec["status"] not in _ACTIVE_STATUSES:
                connection.commit()
                if rec["status"] == "EXPIRED":
                    return "expired", rec
                return "already_decided", rec
            if rec["expires_at"] is not None and now > float(rec["expires_at"]):
                connection.execute(
                    """
                    UPDATE durable_approvals
                    SET status = 'EXPIRED', decision = 'expired', updated_at = ?
                    WHERE approval_id = ? AND status IN ('PENDING', 'SUSPENDED')
                    """,
                    (now, str(approval_id)),
                )
                updated_row = connection.execute(
                    "SELECT * FROM durable_approvals WHERE approval_id = ?",
                    (str(approval_id),),
                ).fetchone()
                connection.commit()
                return "expired", _row_to_record(updated_row)
            if not allow_pending and rec["status"] == "PENDING":
                connection.commit()
                return "in_flight", rec

            target_status = "APPROVED" if normalized == "approve" else "REJECTED"
            cur = connection.execute(
                """
                UPDATE durable_approvals
                SET status = ?, decision = ?, decided_by = ?, decided_at = ?, updated_at = ?
                WHERE approval_id = ? AND status IN ('PENDING', 'SUSPENDED')
                """,
                (
                    target_status,
                    normalized,
                    str(owner_subject or ""),
                    now,
                    now,
                    str(approval_id),
                ),
            )
            if cur.rowcount == 0:
                updated_row = connection.execute(
                    "SELECT * FROM durable_approvals WHERE approval_id = ?",
                    (str(approval_id),),
                ).fetchone()
                connection.commit()
                return "already_decided", _row_to_record(updated_row)
            updated_row = connection.execute(
                "SELECT * FROM durable_approvals WHERE approval_id = ?",
                (str(approval_id),),
            ).fetchone()
            connection.commit()
            return "decided", _row_to_record(updated_row)
        finally:
            connection.close()

    def mark_execution_result(
        self,
        approval_id: str,
        *,
        status: str,
        execution_result: Any = None,
        resumed_run_id: str | None = None,
    ) -> None:
        now = time.time()
        encoded = (
            json.dumps(execution_result, ensure_ascii=False, default=str)[:65_536]
            if execution_result is not None
            else None
        )
        connection = open_database(self.path)
        try:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """
                UPDATE durable_approvals
                SET status = ?, execution_result_json = ?, resumed_run_id = COALESCE(?, resumed_run_id), updated_at = ?
                WHERE approval_id = ?
                """,
                (str(status), encoded, resumed_run_id, now, str(approval_id)),
            )
            connection.commit()
        finally:
            connection.close()

    def list_for_bot(
        self,
        bot_id: str,
        *,
        owner_subject: str,
        issuer: str = "",
        tenant_id: str = "",
        include_resolved: bool = False,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        now = time.time()
        clamped_limit = max(1, min(int(limit), 200))
        connection = open_database(self.path)
        try:
            stale = connection.execute(
                """
                SELECT 1 FROM durable_approvals
                WHERE bot_id = ? AND issuer = ? AND tenant_id = ? AND owner_subject = ?
                  AND status IN ('PENDING', 'SUSPENDED')
                  AND expires_at IS NOT NULL AND expires_at < ?
                LIMIT 1
                """,
                (
                    str(bot_id),
                    str(issuer or ""),
                    str(tenant_id or ""),
                    str(owner_subject or ""),
                    now,
                ),
            ).fetchone()
            if stale is not None:
                connection.execute("BEGIN IMMEDIATE")
                connection.execute(
                    """
                    UPDATE durable_approvals
                    SET status = 'EXPIRED', decision = 'expired', updated_at = ?
                    WHERE bot_id = ? AND issuer = ? AND tenant_id = ? AND owner_subject = ?
                      AND status IN ('PENDING', 'SUSPENDED')
                      AND expires_at IS NOT NULL AND expires_at < ?
                    """,
                    (
                        now,
                        str(bot_id),
                        str(issuer or ""),
                        str(tenant_id or ""),
                        str(owner_subject or ""),
                        now,
                    ),
                )
                connection.commit()
            if include_resolved:
                rows = connection.execute(
                    """
                    SELECT * FROM durable_approvals
                    WHERE bot_id = ? AND issuer = ? AND tenant_id = ? AND owner_subject = ?
                    ORDER BY created_at DESC LIMIT ?
                    """,
                    (
                        str(bot_id),
                        str(issuer or ""),
                        str(tenant_id or ""),
                        str(owner_subject or ""),
                        clamped_limit,
                    ),
                ).fetchall()
            else:
                rows = connection.execute(
                    """
                    SELECT * FROM durable_approvals
                    WHERE bot_id = ? AND issuer = ? AND tenant_id = ? AND owner_subject = ?
                      AND status IN ('PENDING', 'SUSPENDED')
                    ORDER BY created_at DESC LIMIT ?
                    """,
                    (
                        str(bot_id),
                        str(issuer or ""),
                        str(tenant_id or ""),
                        str(owner_subject or ""),
                        clamped_limit,
                    ),
                ).fetchall()
            return [_row_to_record(r) for r in rows]
        finally:
            connection.close()

    def reconcile_orphaned_pending_on_startup(
        self,
        *,
        stale_seconds: float | None = None,
    ) -> int:
        """Promote abandoned PENDING approvals and mark crashed in-flight APPROVED rows."""
        now = time.time()
        age_threshold = (
            float(stale_seconds)
            if stale_seconds is not None
            else (600.0 if is_postgres_url(self.path) else 0.0)
        )
        stale_cutoff = now - max(0.0, age_threshold)
        interrupted_json = json.dumps(
            {
                "ok": False,
                "error": "服务重启导致已批准但未完成记录的动作中断，请核查后按需重新发起",
            },
            ensure_ascii=False,
        )
        connection = open_database(self.path)
        try:
            connection.execute("BEGIN IMMEDIATE")
            exp_cur = connection.execute(
                """
                UPDATE durable_approvals
                SET status = 'EXPIRED', decision = 'expired', updated_at = ?
                WHERE status IN ('PENDING', 'SUSPENDED')
                  AND expires_at IS NOT NULL AND expires_at < ?
                """,
                (now, now),
            )
            if age_threshold > 0:
                susp_cur = connection.execute(
                    """
                    UPDATE durable_approvals
                    SET status = 'SUSPENDED', decision = 'suspended', updated_at = ?
                    WHERE status = 'PENDING' AND updated_at <= ?
                    """,
                    (now, stale_cutoff),
                )
                orphan_approved_cur = connection.execute(
                    """
                    UPDATE durable_approvals
                    SET status = 'FAILED', execution_result_json = ?, updated_at = ?
                    WHERE status = 'APPROVED' AND execution_result_json IS NULL AND updated_at <= ?
                    """,
                    (interrupted_json, now, stale_cutoff),
                )
            else:
                susp_cur = connection.execute(
                    """
                    UPDATE durable_approvals
                    SET status = 'SUSPENDED', decision = 'suspended', updated_at = ?
                    WHERE status = 'PENDING'
                    """,
                    (now,),
                )
                orphan_approved_cur = connection.execute(
                    """
                    UPDATE durable_approvals
                    SET status = 'FAILED', execution_result_json = ?, updated_at = ?
                    WHERE status = 'APPROVED' AND execution_result_json IS NULL
                    """,
                    (interrupted_json, now),
                )
            connection.commit()
            return (
                int(exp_cur.rowcount or 0)
                + int(susp_cur.rowcount or 0)
                + int(orphan_approved_cur.rowcount or 0)
            )
        finally:
            connection.close()


def execute_approved_cloud_action(
    record: dict[str, Any],
    *,
    cloud_client_factory: Callable[[dict[str, Any] | None], Any] | None = None,
    db_path: str | None = None,
    bot_manager: Any | None = None,
    cloud_policy: CloudAccessPolicy | Any | None = None,
) -> dict[str, Any]:
    """Deterministically verify action digest, capabilities & policy before execution."""
    if record.get("kind") != "cloud_api":
        raise ValueError(f"不支持自动续跑的非云调用审批类型: {record.get('kind')!r}")

    if bot_manager is not None:
        bot = None
        if hasattr(bot_manager, "get_bot"):
            bot = bot_manager.get_bot(str(record.get("bot_id") or ""))
            if hasattr(bot_manager, "list_bots") and bot is None:
                raise ValueError("对应的智能体已不存在，无法执行审批动作")
        if hasattr(bot_manager, "settings_store"):
            from .capabilities import (
                _scope_capability_snapshot_for_bot,
                bot_allowed_services,
                load_capability_snapshot,
            )

            snapshot = load_capability_snapshot(bot_manager)
            scoped_snapshot = (
                _scope_capability_snapshot_for_bot(snapshot, bot)
                if bot is not None
                else snapshot
            )
            if not scoped_snapshot.enabled("cloud", "agent"):
                raise PermissionError(
                    "当前智能体处于轻量对话模式或云 API 能力已停用，请先切回业务模式后再批准执行"
                )
            if bot is not None:
                allowed = bot_allowed_services(bot)
                if allowed is not None:
                    record_svc = str(record.get("service") or "").strip().lower()
                    if record_svc and record_svc not in allowed:
                        raise PermissionError(
                            f"当前智能体能力范围限定为 {list(allowed)}，无法执行 '{record_svc}' 服务的挂起审批；请先切回对应模式或全量模式"
                        )

    payload = record.get("payload") if isinstance(record.get("payload"), dict) else {}
    env_id = str(record.get("environment_id") or "")
    expected_digest = compute_action_digest(
        api_id=str(record.get("api_id") or record.get("api_path") or ""),
        canonical_action=str(
            record.get("canonical_action")
            or record.get("api_id")
            or record.get("api_path")
            or ""
        ),
        service=str(record.get("service") or ""),
        payload=payload,
        environment_id=env_id,
    )
    if expected_digest != str(record.get("action_digest") or ""):
        raise ValueError("审批单参数摘要校验失败（疑似篡改），已按 fail-closed 拒绝执行")

    target = str(record.get("api_id") or record.get("canonical_action") or record.get("api_path") or "")
    api_meta = resolve_cloud_api(target, service=str(record.get("service") or "") or None)
    if api_meta is None:
        raise ValueError(f"审批单对应的接口 `{target}` 未在官方目录中注册，无法确定性执行")

    if cloud_policy is not None:
        active_policy = (
            cloud_policy
            if isinstance(cloud_policy, CloudAccessPolicy)
            else CloudAccessPolicy.model_validate(cloud_policy)
        )
        policy_decision = evaluate_api_access(
            active_policy,
            target,
            api_meta,
            service=str(record.get("service") or "") or None,
            confirm_high_risk=True,
        )
        if not policy_decision.allowed:
            raise PermissionError(policy_decision.reason)

    from core.config import load_config, load_config_for_env
    from core.cloud_client import UniversalCloudClient

    is_openapi = getattr(api_meta, "protocol", "") == "openapi"
    # OpenAPI 的环境归属独立存储在 openapi_services 中，由 openapi_env_pins +
    # OpenApiServiceStore 做 fail-closed 校验，不查腾讯云全局环境配置。
    cfg = load_config() if is_openapi else load_config_for_env(env_id or None)
    client = (
        cloud_client_factory(cfg)
        if cloud_client_factory is not None
        else UniversalCloudClient(config=cfg)
    )
    built_payload = api_meta.build_payload(payload)
    oa_service_id = str(getattr(api_meta, "service_type", None) or record.get("service") or "").strip().lower()
    pin_map = {oa_service_id: env_id} if is_openapi and env_id and oa_service_id else None
    try:
        with openapi_env_pins(pin_map):
            result = client.invoke_api(api_meta, built_payload)
        with suppress(Exception):
            SqliteAuditStore(db_path).append(
                action="agent.durable_approval.execute",
                resource_type="cloud_api",
                resource_id=getattr(api_meta, "api_id", target),
                outcome="SUCCESS",
                actor_subject=str(record.get("owner_subject") or ""),
                issuer=str(record.get("issuer") or ""),
                tenant_id=str(record.get("tenant_id") or ""),
                metadata={
                    "approval_id": record.get("approval_id"),
                    "bot_id": record.get("bot_id"),
                    "service": getattr(api_meta, "service_type", record.get("service") or ""),
                    "environment_id": env_id or None,
                },
            )
        return {"ok": True, "api_id": getattr(api_meta, "api_id", target), "result": result}
    except Exception as exc:
        with suppress(Exception):
            SqliteAuditStore(db_path).append(
                action="agent.durable_approval.execute",
                resource_type="cloud_api",
                resource_id=getattr(api_meta, "api_id", target),
                outcome="ERROR",
                actor_subject=str(record.get("owner_subject") or ""),
                issuer=str(record.get("issuer") or ""),
                tenant_id=str(record.get("tenant_id") or ""),
                metadata={
                    "approval_id": record.get("approval_id"),
                    "bot_id": record.get("bot_id"),
                    "error": str(exc)[:300],
                },
            )
        return {"ok": False, "api_id": getattr(api_meta, "api_id", target), "error": str(exc)}
