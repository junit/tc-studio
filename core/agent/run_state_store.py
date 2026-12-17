"""Database-backed distributed state, event log, and control-command store for AgentRuns."""

from __future__ import annotations

from contextlib import suppress
import json
import os
import threading
import time
from typing import Any

from ..db_backend import is_postgres_url
from ..db_pubsub import (
    CHANNEL_RUN_COMMANDS,
    CHANNEL_RUN_EVENTS,
    publish_notification,
)
from ..persistence import database_path, open_database

RUN_HEARTBEAT_INTERVAL_SECONDS = 5.0
RUN_HEARTBEAT_TTL_SECONDS = 45.0
MAX_DB_EVENTS_PER_RUN = 4000

RUN_STATE_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS agent_runs (
    run_id TEXT PRIMARY KEY,
    bot_id TEXT NOT NULL,
    run_key TEXT NOT NULL,
    issuer TEXT NOT NULL DEFAULT '',
    tenant_id TEXT NOT NULL DEFAULT '',
    user_id TEXT NOT NULL DEFAULT 'local',
    worker_id TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'running',
    stream_status TEXT NOT NULL DEFAULT 'thinking',
    current_step INTEGER NOT NULL DEFAULT 1,
    user_message TEXT NOT NULL DEFAULT '',
    snapshot_json TEXT NOT NULL DEFAULT '{}',
    last_seq INTEGER NOT NULL DEFAULT 0,
    start_time REAL NOT NULL,
    end_time REAL,
    heartbeat_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_agent_runs_scope_status
    ON agent_runs(issuer, tenant_id, status, updated_at);

CREATE INDEX IF NOT EXISTS idx_agent_runs_key_status
    ON agent_runs(run_key, status, heartbeat_at);

CREATE TABLE IF NOT EXISTS agent_run_events (
    run_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    event_name TEXT NOT NULL,
    data_json TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL,
    PRIMARY KEY (run_id, seq)
);

CREATE INDEX IF NOT EXISTS idx_agent_run_events_created
    ON agent_run_events(created_at);

CREATE TABLE IF NOT EXISTS agent_run_commands (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    bot_id TEXT NOT NULL,
    issuer TEXT NOT NULL DEFAULT '',
    tenant_id TEXT NOT NULL DEFAULT '',
    user_id TEXT NOT NULL DEFAULT '',
    command_type TEXT NOT NULL,
    target_id TEXT NOT NULL DEFAULT '',
    payload_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'pending',
    created_at REAL NOT NULL,
    applied_at REAL
);

CREATE INDEX IF NOT EXISTS idx_agent_run_commands_pending
    ON agent_run_commands(run_id, status, id);
"""

_schema_lock = threading.RLock()
_initialized_targets: set[tuple[str, int, int]] = set()


def reset_run_state_schema_cache() -> None:
    with _schema_lock:
        _initialized_targets.clear()


def _ensure_run_state_schema(db_path: str) -> Any:
    connection = open_database(db_path)
    try:
        if is_postgres_url(db_path):
            stamp: tuple[str, int, int] = (f"pg::{db_path}", 0, 0)
        else:
            resolved = os.path.abspath(db_path)
            stat = os.stat(resolved)
            stamp = (resolved, stat.st_dev, stat.st_ino)
        with _schema_lock:
            if stamp not in _initialized_targets:
                connection.executescript(RUN_STATE_SCHEMA_SQL)
                if getattr(connection, "in_transaction", False):
                    connection.commit()
                _initialized_targets.add(stamp)
        return connection
    except BaseException:
        connection.close()
        raise


def _decode_row(row: Any) -> dict[str, Any]:
    raw_snap = str(row["snapshot_json"] or "{}")
    try:
        snapshot = json.loads(raw_snap)
    except json.JSONDecodeError:
        snapshot = {}
    if not isinstance(snapshot, dict):
        snapshot = {}
    return {
        "run_id": str(row["run_id"]),
        "bot_id": str(row["bot_id"]),
        "run_key": str(row["run_key"]),
        "issuer": str(row["issuer"] or ""),
        "tenant_id": str(row["tenant_id"] or ""),
        "user_id": str(row["user_id"] or "local"),
        "worker_id": str(row["worker_id"] or ""),
        "status": str(row["status"] or "running"),
        "stream_status": str(row["stream_status"] or "thinking"),
        "current_step": int(row["current_step"] or 1),
        "user_message": str(row["user_message"] or ""),
        "snapshot": snapshot,
        "last_seq": int(row["last_seq"] or 0),
        "start_time": float(row["start_time"] or 0.0),
        "end_time": float(row["end_time"]) if row["end_time"] is not None else None,
        "heartbeat_at": float(row["heartbeat_at"] or 0.0),
        "updated_at": float(row["updated_at"] or 0.0),
    }


class AgentRunStateStore:
    """Durable multi-node run snapshot, event tail, and command queue backed by SQLite or PostgreSQL."""

    def __init__(self, db_path: str | None = None) -> None:
        self.db_path = database_path(db_path)

    @staticmethod
    def _commit(conn: Any) -> None:
        if getattr(conn, "in_transaction", False):
            conn.commit()

    @staticmethod
    def _rollback(conn: Any) -> None:
        if getattr(conn, "in_transaction", False):
            conn.rollback()

    def register_run(
        self,
        *,
        run_id: str,
        bot_id: str,
        run_key: str,
        issuer: str,
        tenant_id: str,
        user_id: str,
        worker_id: str,
        user_message: str,
        snapshot: dict[str, Any],
        start_time: float,
    ) -> None:
        now = time.time()
        conn = _ensure_run_state_schema(self.db_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                INSERT INTO agent_runs (
                    run_id, bot_id, run_key, issuer, tenant_id, user_id, worker_id,
                    status, stream_status, current_step, user_message, snapshot_json,
                    last_seq, start_time, end_time, heartbeat_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(run_id) DO UPDATE SET
                    worker_id=excluded.worker_id,
                    status=excluded.status,
                    stream_status=excluded.stream_status,
                    current_step=excluded.current_step,
                    snapshot_json=excluded.snapshot_json,
                    heartbeat_at=excluded.heartbeat_at,
                    updated_at=excluded.updated_at
                """,
                (
                    run_id,
                    bot_id,
                    run_key,
                    str(issuer or ""),
                    str(tenant_id or ""),
                    str(user_id or "local"),
                    worker_id,
                    str(snapshot.get("status") or "running"),
                    str(snapshot.get("stream_status") or "thinking"),
                    int(snapshot.get("current_step") or 1),
                    str(user_message or "")[:2000],
                    json.dumps(snapshot, ensure_ascii=False),
                    0,
                    float(start_time),
                    None,
                    now,
                    now,
                ),
            )
            self._commit(conn)
        except BaseException:
            self._rollback(conn)
            raise
        finally:
            conn.close()

    def append_event(
        self,
        run_id: str,
        seq: int,
        event_name: str,
        data: dict[str, Any],
        *,
        snapshot: dict[str, Any] | None = None,
        status: str | None = None,
        stream_status: str | None = None,
        current_step: int | None = None,
    ) -> None:
        now = time.time()
        conn = _ensure_run_state_schema(self.db_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                INSERT OR IGNORE INTO agent_run_events (run_id, seq, event_name, data_json, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (run_id, int(seq), str(event_name), json.dumps(data, ensure_ascii=False), now),
            )
            if snapshot is not None:
                conn.execute(
                    """
                    UPDATE agent_runs
                    SET last_seq = CASE WHEN last_seq < ? THEN ? ELSE last_seq END,
                        snapshot_json = ?,
                        status = COALESCE(?, status),
                        stream_status = COALESCE(?, stream_status),
                        current_step = COALESCE(?, current_step),
                        heartbeat_at = ?,
                        updated_at = ?
                    WHERE run_id = ?
                    """,
                    (
                        int(seq),
                        int(seq),
                        json.dumps(snapshot, ensure_ascii=False),
                        status,
                        stream_status,
                        current_step,
                        now,
                        now,
                        run_id,
                    ),
                )
            else:
                conn.execute(
                    """
                    UPDATE agent_runs
                    SET last_seq = CASE WHEN last_seq < ? THEN ? ELSE last_seq END,
                        status = COALESCE(?, status),
                        stream_status = COALESCE(?, stream_status),
                        current_step = COALESCE(?, current_step),
                        heartbeat_at = ?,
                        updated_at = ?
                    WHERE run_id = ?
                    """,
                    (
                        int(seq),
                        int(seq),
                        status,
                        stream_status,
                        current_step,
                        now,
                        now,
                        run_id,
                    ),
                )
            self._commit(conn)
        except BaseException:
            self._rollback(conn)
            raise
        finally:
            conn.close()

        publish_notification(
            self.db_path,
            CHANNEL_RUN_EVENTS,
            {
                "run_id": run_id,
                "seq": int(seq),
                "event": event_name,
            },
        )

    def touch_heartbeat(
        self,
        run_id: str,
        *,
        snapshot: dict[str, Any] | None = None,
    ) -> None:
        now = time.time()
        conn = _ensure_run_state_schema(self.db_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            if snapshot is not None:
                conn.execute(
                    """
                    UPDATE agent_runs
                    SET heartbeat_at = ?, updated_at = ?, snapshot_json = ?,
                        stream_status = COALESCE(?, stream_status),
                        current_step = COALESCE(?, current_step)
                    WHERE run_id = ? AND status = 'running'
                    """,
                    (
                        now,
                        now,
                        json.dumps(snapshot, ensure_ascii=False),
                        snapshot.get("stream_status"),
                        snapshot.get("current_step"),
                        run_id,
                    ),
                )
            else:
                conn.execute(
                    """
                    UPDATE agent_runs
                    SET heartbeat_at = ?, updated_at = ?
                    WHERE run_id = ? AND status = 'running'
                    """,
                    (now, now, run_id),
                )
            self._commit(conn)
        except BaseException:
            self._rollback(conn)
            raise
        finally:
            conn.close()

    def mark_terminal(
        self,
        run_id: str,
        *,
        status: str,
        stream_status: str,
        snapshot: dict[str, Any],
        end_time: float,
    ) -> None:
        now = time.time()
        conn = _ensure_run_state_schema(self.db_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                UPDATE agent_runs
                SET status = ?, stream_status = ?, snapshot_json = ?,
                    end_time = ?, heartbeat_at = ?, updated_at = ?
                WHERE run_id = ?
                """,
                (
                    status,
                    stream_status,
                    json.dumps(snapshot, ensure_ascii=False),
                    float(end_time),
                    now,
                    now,
                    run_id,
                ),
            )
            self._commit(conn)
        except BaseException:
            self._rollback(conn)
            raise
        finally:
            conn.close()

        publish_notification(
            self.db_path,
            CHANNEL_RUN_EVENTS,
            {
                "run_id": run_id,
                "terminal": True,
                "status": status,
            },
        )

    def get_run_row(self, run_id: str) -> dict[str, Any] | None:
        conn = _ensure_run_state_schema(self.db_path)
        try:
            row = conn.execute(
                "SELECT * FROM agent_runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            return _decode_row(row) if row is not None else None
        finally:
            conn.close()

    def get_active_run_row(
        self,
        run_key: str,
        *,
        issuer: str = "",
        tenant_id: str = "",
        stale_seconds: float = RUN_HEARTBEAT_TTL_SECONDS,
    ) -> dict[str, Any] | None:
        cutoff = time.time() - max(1.0, float(stale_seconds))
        conn = _ensure_run_state_schema(self.db_path)
        try:
            row = conn.execute(
                """
                SELECT * FROM agent_runs
                WHERE run_key = ?
                  AND issuer = ?
                  AND tenant_id = ?
                  AND status = 'running'
                  AND heartbeat_at >= ?
                ORDER BY updated_at DESC, start_time DESC
                LIMIT 1
                """,
                (run_key, str(issuer or ""), str(tenant_id or ""), cutoff),
            ).fetchone()
            return _decode_row(row) if row is not None else None
        finally:
            conn.close()

    def list_active_run_rows(
        self,
        *,
        issuer: str = "",
        tenant_id: str = "",
        stale_seconds: float = RUN_HEARTBEAT_TTL_SECONDS,
    ) -> list[dict[str, Any]]:
        cutoff = time.time() - max(1.0, float(stale_seconds))
        conn = _ensure_run_state_schema(self.db_path)
        try:
            rows = conn.execute(
                """
                SELECT * FROM agent_runs
                WHERE issuer = ?
                  AND tenant_id = ?
                  AND status = 'running'
                  AND heartbeat_at >= ?
                ORDER BY start_time DESC
                """,
                (str(issuer or ""), str(tenant_id or ""), cutoff),
            ).fetchall()
            return [_decode_row(r) for r in rows]
        finally:
            conn.close()

    def list_active_run_ids_for_bot(
        self,
        bot_id: str,
        *,
        stale_seconds: float = RUN_HEARTBEAT_TTL_SECONDS,
    ) -> list[dict[str, Any]]:
        cutoff = time.time() - max(1.0, float(stale_seconds))
        conn = _ensure_run_state_schema(self.db_path)
        try:
            rows = conn.execute(
                """
                SELECT * FROM agent_runs
                WHERE bot_id = ?
                  AND status = 'running'
                  AND heartbeat_at >= ?
                """,
                (bot_id, cutoff),
            ).fetchall()
            return [_decode_row(r) for r in rows]
        finally:
            conn.close()

    def list_events_after(
        self,
        run_id: str,
        after_seq: int = 0,
        *,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        conn = _ensure_run_state_schema(self.db_path)
        try:
            rows = conn.execute(
                """
                SELECT seq, event_name, data_json, created_at
                FROM agent_run_events
                WHERE run_id = ? AND seq > ?
                ORDER BY seq ASC
                LIMIT ?
                """,
                (run_id, int(after_seq), max(1, min(int(limit), MAX_DB_EVENTS_PER_RUN))),
            ).fetchall()
            events: list[dict[str, Any]] = []
            for row in rows:
                try:
                    payload = json.loads(str(row["data_json"] or "{}"))
                except json.JSONDecodeError:
                    payload = {}
                events.append({
                    "seq": int(row["seq"]),
                    "event": str(row["event_name"]),
                    "data": payload if isinstance(payload, dict) else {},
                    "timestamp": float(row["created_at"] or 0.0),
                })
            return events
        finally:
            conn.close()

    def enqueue_command(
        self,
        *,
        run_id: str,
        bot_id: str,
        issuer: str = "",
        tenant_id: str = "",
        user_id: str = "",
        command_type: str,
        target_id: str = "",
        payload: dict[str, Any] | None = None,
    ) -> int:
        now = time.time()
        conn = _ensure_run_state_schema(self.db_path)
        cmd_id = 0
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                INSERT INTO agent_run_commands (
                    run_id, bot_id, issuer, tenant_id, user_id,
                    command_type, target_id, payload_json, status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)
                """,
                (
                    run_id,
                    bot_id,
                    str(issuer or ""),
                    str(tenant_id or ""),
                    str(user_id or ""),
                    str(command_type),
                    str(target_id or ""),
                    json.dumps(payload or {}, ensure_ascii=False),
                    now,
                ),
            )
            row = conn.execute(
                "SELECT id FROM agent_run_commands WHERE run_id = ? ORDER BY id DESC LIMIT 1",
                (run_id,),
            ).fetchone()
            if row is not None:
                cmd_id = int(row["id"])
            self._commit(conn)
        except BaseException:
            self._rollback(conn)
            raise
        finally:
            conn.close()

        publish_notification(
            self.db_path,
            CHANNEL_RUN_COMMANDS,
            {
                "run_id": run_id,
                "cmd": command_type,
                "target_id": target_id,
                "id": cmd_id,
            },
        )
        return cmd_id

    def claim_pending_commands(self, run_id: str) -> list[dict[str, Any]]:
        now = time.time()
        conn = _ensure_run_state_schema(self.db_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(
                """
                SELECT id, command_type, target_id, payload_json, user_id, created_at
                FROM agent_run_commands
                WHERE run_id = ? AND status = 'pending'
                ORDER BY id ASC
                """,
                (run_id,),
            ).fetchall()
            if not rows:
                self._rollback(conn)
                return []
            ids = [int(r["id"]) for r in rows]
            placeholders = ",".join("?" for _ in ids)
            conn.execute(
                f"UPDATE agent_run_commands SET status = 'applied', applied_at = ? WHERE id IN ({placeholders})",
                [now, *ids],
            )
            self._commit(conn)
            claimed: list[dict[str, Any]] = []
            for r in rows:
                try:
                    payload = json.loads(str(r["payload_json"] or "{}"))
                except json.JSONDecodeError:
                    payload = {}
                claimed.append({
                    "id": int(r["id"]),
                    "command_type": str(r["command_type"]),
                    "target_id": str(r["target_id"] or ""),
                    "payload": payload if isinstance(payload, dict) else {},
                    "user_id": str(r["user_id"] or ""),
                    "created_at": float(r["created_at"] or 0.0),
                })
            return claimed
        except BaseException:
            self._rollback(conn)
            raise
        finally:
            conn.close()

    def reconcile_stale_runs(
        self,
        *,
        stale_seconds: float = RUN_HEARTBEAT_TTL_SECONDS,
    ) -> int:
        now = time.time()
        cutoff = now - max(1.0, float(stale_seconds))
        conn = _ensure_run_state_schema(self.db_path)
        updated = 0
        try:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(
                """
                SELECT run_id, snapshot_json FROM agent_runs
                WHERE status = 'running' AND heartbeat_at < ?
                """,
                (cutoff,),
            ).fetchall()
            for row in rows:
                rid = str(row["run_id"])
                try:
                    snap = json.loads(str(row["snapshot_json"] or "{}"))
                except json.JSONDecodeError:
                    snap = {}
                if not isinstance(snap, dict):
                    snap = {}
                snap["status"] = "error"
                snap["stream_status"] = "error"
                snap["error"] = "执行节点失联，任务已中断"
                snap["end_time"] = now
                cur = conn.execute(
                    """
                    UPDATE agent_runs
                    SET status = 'error', stream_status = 'error',
                        snapshot_json = ?, end_time = ?, updated_at = ?
                    WHERE run_id = ? AND status = 'running'
                    """,
                    (json.dumps(snap, ensure_ascii=False), now, now, rid),
                )
                if cur.rowcount > 0:
                    updated += 1
            self._commit(conn)
        except BaseException:
            self._rollback(conn)
            raise
        finally:
            conn.close()
        return updated

    def prune_old_runs(self, *, ttl_seconds: float = 3600.0) -> int:
        cutoff = time.time() - max(60.0, float(ttl_seconds))
        conn = _ensure_run_state_schema(self.db_path)
        deleted = 0
        try:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(
                """
                SELECT run_id FROM agent_runs
                WHERE status != 'running' AND updated_at < ?
                LIMIT 200
                """,
                (cutoff,),
            ).fetchall()
            run_ids = [str(r["run_id"]) for r in rows]
            if run_ids:
                placeholders = ",".join("?" for _ in run_ids)
                conn.execute(
                    f"DELETE FROM agent_run_events WHERE run_id IN ({placeholders})",
                    run_ids,
                )
                conn.execute(
                    f"DELETE FROM agent_run_commands WHERE run_id IN ({placeholders})",
                    run_ids,
                )
                cur = conn.execute(
                    f"DELETE FROM agent_runs WHERE run_id IN ({placeholders})",
                    run_ids,
                )
                deleted = cur.rowcount
            self._commit(conn)
            return deleted
        except BaseException:
            with suppress(Exception):
                self._rollback(conn)
            raise
        finally:
            conn.close()
