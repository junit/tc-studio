"""Bounded cross-worker MCP watches and numeric activities, without remote bodies."""

from __future__ import annotations

import json
import math
import time
import uuid

from core.runtime_context import AuthScope
from .admission import GLOBAL_ACTIVE, GLOBAL_WAITING, PERSONAL_ACTIVE, PERSONAL_WAITING, McpBusy
from .config import OAUTH_TYPES
from .store import ExtensionConflict, ExtensionPermissionError, ExtensionStore, encode, scope_values

WATCH_SECONDS = 900
OWNER_TTL = 20
# begin() allows up to 12 KiB of resource_uris; observation results store both
# honored resource_subscriptions and per-URI resource_snapshots plus metadata.
WATCH_RESERVATION = 32 * 1024
ACTIVE_STATES = {"queued", "running", "reconnecting"}


class McpObservations:
    def __init__(self, store: ExtensionStore):
        self.store = store

    def begin(self, scope: AuthScope, asset_id: str, resource_uris: list[str]) -> dict:
        asset = self.store.get_asset(scope, asset_id)
        if asset["kind"] != "mcp" or asset["visibility"] != "personal" or not asset["enabled"]:
            raise ExtensionPermissionError("请使用已启用的个人 MCP 连接")
        snapshot = self.store.get_catalog(scope, asset_id)
        if snapshot["stale"]:
            raise ExtensionConflict("请先同步目录再启动监听")
        known = {item["uri"] for item in snapshot["catalog"].get("resources", [])}
        if not isinstance(resource_uris, list) or len(resource_uris) > 8 or any(
            not isinstance(uri, str) or not uri or len(uri) > 2048 or uri not in known for uri in resource_uris
        ) or len(set(resource_uris)) != len(resource_uris):
            raise ValueError("最多监听 8 个已同步的资源 URI")
        encode(resource_uris, limit=12 * 1024)
        now, job_id = time.time(), uuid.uuid4().hex
        payload = {"asset_version": asset["version"], "credential_version": asset["credential_version"],
                   "resource_uris": resource_uris, "expires_at": now + WATCH_SECONDS}
        with self.store.connection(write=True) as connection:
            current = self.store._get(connection, scope, asset_id)
            if current["version"] != asset["version"] or current["credential_version"] != asset["credential_version"]:
                raise ExtensionConflict("连接已变更")
            self._expire(connection, now)
            rows = connection.execute(
                "SELECT issuer,tenant_id,owner_subject,asset_id FROM extension_jobs WHERE operation='mcp-watch' "
                "AND state IN ('queued','running','reconnecting')",
            ).fetchall()
            personal = [row for row in rows if tuple(row[:3]) == scope_values(scope)]
            if any(row[3] == asset_id for row in personal):
                raise ExtensionConflict("此连接已有监听，请先停止原监听")
            if len(rows) >= 16 or len(personal) >= 2:
                raise ExtensionConflict("监听名额已满，请先停止其他监听")
            connection.execute(
                "INSERT INTO extension_jobs(id,issuer,tenant_id,owner_subject,asset_id,operation,state,payload_json,result_json,created_at,updated_at) "
                "VALUES(?,?,?,?,?,'mcp-watch','queued',?,?,?,?)",
                (job_id, *scope_values(scope), asset_id, encode(payload), encode({"reservation": " " * WATCH_RESERVATION}), now, now),
            )
        return self.view(scope, job_id)

    @staticmethod
    def _expire(connection, now):
        connection.execute(
            "UPDATE extension_jobs SET state='failed',result_json=NULL,error_code='expired',updated_at=? "
            "WHERE operation='mcp-watch' AND state IN ('queued','running','reconnecting') "
            "AND json_extract(payload_json,'$.expires_at')<=?", (now, now),
        )
        connection.execute(
            "UPDATE extension_jobs SET state='failed',result_json=NULL,error_code='worker_lost',updated_at=? "
            "WHERE operation='mcp-activity' AND state='running' AND lease_until<=?", (now, now),
        )

    def view(self, scope: AuthScope, job_id: str) -> dict:
        job = self.store.get_job(scope, job_id)
        if job["operation"] != "mcp-watch":
            raise ValueError("不是 MCP 监听任务")
        result = job["result"] or {}
        state, error = job["state"], job["error_code"]
        if state in ACTIVE_STATES and job["payload"]["expires_at"] <= time.time():
            state, error = "failed", "expired"
        return {"id": job_id, "asset_id": job["asset_id"], "state": state,
                "created_at": job["created_at"], "updated_at": job["updated_at"],
                "expires_at": job["payload"]["expires_at"], "resource_uris": job["payload"]["resource_uris"],
                "protocol": result.get("protocol"), "honored": result.get("honored"),
                "event_count": result.get("event_count", 0), "reconnects": result.get("reconnects", 0),
                "resource_snapshots": result.get("resource_snapshots", []), "catalog_snapshot": result.get("catalog_snapshot"),
                "catalog_stale": self.store.get_catalog(scope, job["asset_id"])["stale"], "error_code": error}

    def latest(self, scope: AuthScope, asset_id: str) -> dict | None:
        self.store.get_asset(scope, asset_id)
        with self.store.connection() as connection:
            row = connection.execute(
                "SELECT id FROM extension_jobs WHERE issuer=? AND tenant_id=? AND owner_subject=? AND asset_id=? "
                "AND operation='mcp-watch' ORDER BY created_at DESC,id DESC LIMIT 1", (*scope_values(scope), asset_id),
            ).fetchone()
        return self.view(scope, row[0]) if row else None

    def stop(self, scope: AuthScope, asset_id: str, job_id: str) -> dict:
        job = self.store.get_job(scope, job_id)
        if job["operation"] != "mcp-watch" or job["asset_id"] != asset_id:
            raise ExtensionPermissionError("监听不属于此连接")
        self.store.cancel_job(scope, job_id)
        return self.view(scope, job_id)

    def candidates(self) -> list[tuple[AuthScope, str]]:
        now = time.time()
        with self.store.connection(write=True) as connection:
            self._expire(connection, now)
            rows = connection.execute(
                "SELECT issuer,tenant_id,owner_subject,id FROM extension_jobs WHERE operation='mcp-watch' "
                "AND cancel_requested=0 AND (state='queued' OR (state IN ('running','reconnecting') AND lease_until<=?)) "
                "ORDER BY created_at,id LIMIT 16", (now,),
            ).fetchall()
        return [(AuthScope(issuer=row[0], tenant_id=row[1], subject=row[2]), row[3]) for row in rows]

    def claim(self, scope: AuthScope, job_id: str) -> str | None:
        owner = uuid.uuid4().hex
        with self.store.connection(write=True) as connection:
            now = time.time()
            job = connection.execute(
                "SELECT * FROM extension_jobs WHERE id=? AND issuer=? AND tenant_id=? AND owner_subject=? AND operation='mcp-watch'",
                (job_id, *scope_values(scope)),
            ).fetchone()
            if not job or job["cancel_requested"] or json.loads(job["payload_json"])["expires_at"] <= now:
                return None
            changed = connection.execute(
                "UPDATE extension_jobs SET state='running',lease_id=?,lease_until=?,updated_at=? WHERE id=? AND cancel_requested=0 "
                "AND (state='queued' OR (state IN ('running','reconnecting') AND lease_until<=?))",
                (owner, now + OWNER_TTL, now, job_id, now),
            ).rowcount
            return owner if changed else None

    def check(self, scope: AuthScope, job_id: str, owner: str, *, renew: bool = False, credentials: bool = True) -> dict:
        with self.store.connection(write=renew) as connection:
            now = time.time()
            row = connection.execute(
                "SELECT * FROM extension_jobs WHERE id=? AND issuer=? AND tenant_id=? AND owner_subject=? AND operation='mcp-watch'",
                (job_id, *scope_values(scope)),
            ).fetchone()
            if not row or row["lease_id"] != owner or row["lease_until"] <= now or row["cancel_requested"] or row["state"] not in ACTIVE_STATES:
                raise ExtensionPermissionError("监听已停止或 owner 已失效")
            payload = json.loads(row["payload_json"])
            asset = self.store._get(connection, scope, row["asset_id"])
            if payload["expires_at"] <= now:
                raise ExtensionPermissionError("监听已到期")
            if not asset["enabled"] or asset["version"] != payload["asset_version"] or credentials and asset["config"].get("auth_type") not in OAUTH_TYPES and asset["credential_version"] != payload["credential_version"]:
                raise ExtensionConflict("监听期间连接或凭据已变更")
            if renew:
                connection.execute("UPDATE extension_jobs SET lease_until=? WHERE id=? AND lease_id=?", (now + OWNER_TTL, job_id, owner))
            return payload

    def refreshed_credentials(self, scope: AuthScope, job_id: str, owner: str, old_version: int, version: int) -> None:
        # Only the connection's own TokenStorage may advance this baseline.
        with self.store.connection(write=True) as connection:
            job = self.store.get_job(scope, job_id)
            asset = self.store._get(connection, scope, job["asset_id"])
            if job["lease_id"] != owner or job["state"] not in ACTIVE_STATES or job["cancel_requested"] or job["lease_until"] <= time.time():
                raise ExtensionPermissionError("监听 owner 已失效")
            if asset["version"] != job["payload"]["asset_version"] or asset["credential_version"] != version or job["payload"]["credential_version"] != old_version:
                raise ExtensionConflict("监听凭据已被外部修改")
            payload = {**job["payload"], "credential_version": version}
            connection.execute("UPDATE extension_jobs SET payload_json=? WHERE id=? AND lease_id=?", (encode(payload), job_id, owner))

    def record(self, scope: AuthScope, job_id: str, owner: str, result: dict, *, state: str = "running", invalidate: bool = False,
               disable_tools: bool = False) -> None:
        if state not in {"running", "reconnecting"}:
            raise ValueError("监听状态无效")
        text = encode(result, limit=WATCH_RESERVATION)
        # Recheck fencing inside the write transaction; no network in this block.
        with self.store.connection(write=True) as connection:
            row = connection.execute(
                "SELECT * FROM extension_jobs WHERE id=? AND issuer=? AND tenant_id=? AND owner_subject=?",
                (job_id, *scope_values(scope)),
            ).fetchone()
            if not row or row["lease_id"] != owner or row["lease_until"] <= time.time() or row["state"] not in ACTIVE_STATES or row["cancel_requested"]:
                raise ExtensionPermissionError("旧监听不能发布状态")
            payload = json.loads(row["payload_json"])
            asset = self.store._get(connection, scope, row["asset_id"])
            if payload["expires_at"] <= time.time() or not asset["enabled"] or asset["version"] != payload["asset_version"] or asset["config"].get("auth_type") not in OAUTH_TYPES and asset["credential_version"] != payload["credential_version"]:
                raise ExtensionConflict("监听配置已失效")
            connection.execute("UPDATE extension_jobs SET state=?,result_json=?,updated_at=? WHERE id=? AND lease_id=?",
                               (state, text, time.time(), job_id, owner))
            if invalidate:
                connection.execute(
                    "INSERT INTO extension_catalog_revisions(issuer,tenant_id,owner_subject,asset_id,revision,acknowledged) VALUES(?,?,?,?,1,0) "
                    "ON CONFLICT(issuer,tenant_id,owner_subject,asset_id) DO UPDATE SET revision=revision+1",
                    (*scope_values(scope), row["asset_id"]),
                )
                if disable_tools:
                    connection.execute(
                        "UPDATE extension_tool_policies SET enabled=0,updated_at=? WHERE issuer=? AND tenant_id=? AND owner_subject=? AND asset_id=?",
                        (time.time(), *scope_values(scope), row["asset_id"]),
                    )

    def finish(self, scope: AuthScope, job_id: str, owner: str, *, error_code: str | None = None, succeeded: bool = False) -> None:
        with self.store.connection(write=True) as connection:
            connection.execute(
                "UPDATE extension_jobs SET state=CASE WHEN cancel_requested=1 THEN 'cancelled' ELSE ? END,error_code=?,"
                "result_json=CASE WHEN json_extract(result_json,'$.reservation') IS NULL THEN result_json ELSE NULL END,updated_at=? "
                "WHERE id=? AND issuer=? AND tenant_id=? AND owner_subject=? AND lease_id=? AND lease_until>? AND state IN ('running','reconnecting')",
                ("succeeded" if succeeded else "failed", error_code, time.time(), job_id, *scope_values(scope), owner, time.time()),
            )


class McpActivities:
    def __init__(self, store: ExtensionStore):
        self.store = store

    def begin(self, scope: AuthScope, asset_id: str, kind: str, name: str, context: dict | None) -> str:
        if kind not in {"tool", "resource", "prompt"} or not isinstance(name, str) or len(name) > 2048:
            raise ValueError("调用活动无效")
        context = context or {}
        run_id, bot_id = context.get("run_id", ""), context.get("bot_id", "")
        if not isinstance(run_id, str) or len(run_id) > 256 or not isinstance(bot_id, str) or len(bot_id) > 128:
            raise ValueError("调用上下文无效")
        now, job_id = time.time(), uuid.uuid4().hex
        payload = encode({"kind": kind, "name": name, "run_id": run_id, "bot_id": bot_id})
        with self.store.connection(write=True) as connection:
            asset = self.store._get(connection, scope, asset_id)
            if asset["visibility"] != "personal" or not asset["enabled"]:
                raise ExtensionPermissionError("调用需要个人连接")
            McpObservations._expire(connection, now)
            active = connection.execute("SELECT count(*) FROM extension_jobs WHERE operation='mcp-activity' AND state='running'").fetchone()[0]
            personal = connection.execute(
                "SELECT count(*) FROM extension_jobs WHERE operation='mcp-activity' AND state='running' AND issuer=? AND tenant_id=? AND owner_subject=?",
                scope_values(scope),
            ).fetchone()[0]
            # Activity records cover both executing and waiting invocations.
            # Capping these at active slots would reject before admission can
            # queue a tool/resource/prompt when all active slots are occupied.
            # Actual SDK/CPU work still needs its own admission lease.
            if active >= GLOBAL_ACTIVE + GLOBAL_WAITING or personal >= PERSONAL_ACTIVE + PERSONAL_WAITING:
                raise McpBusy("queue_full")
            connection.execute(
                "INSERT INTO extension_jobs(id,issuer,tenant_id,owner_subject,asset_id,operation,state,payload_json,result_json,lease_id,lease_until,created_at,updated_at) "
                "VALUES(?,?,?,?,?,'mcp-activity','running',?,?,?,?,?,?)",
                (job_id, *scope_values(scope), asset_id, payload, encode({"reservation": " " * 2048}), job_id, now + OWNER_TTL, now, now),
            )
        return job_id

    def check(self, scope: AuthScope, job_id: str, *, renew: bool = False) -> None:
        with self.store.connection(write=renew) as connection:
            row = connection.execute(
                "SELECT state,cancel_requested,lease_until FROM extension_jobs WHERE id=? AND issuer=? AND tenant_id=? AND owner_subject=? AND operation='mcp-activity'",
                (job_id, *scope_values(scope)),
            ).fetchone()
            if not row or row[0] != "running" or row[1] or row[2] <= time.time():
                raise ExtensionPermissionError("MCP 活动已取消或失效")
            if renew:
                connection.execute("UPDATE extension_jobs SET lease_until=? WHERE id=?", (time.time() + OWNER_TTL, job_id))

    def open_leg(self, scope: AuthScope, job_id: str, leg: int) -> None:
        with self.store.connection(write=True) as connection:
            changed = connection.execute(
                "UPDATE extension_jobs SET result_json=?,updated_at=? WHERE id=? AND issuer=? AND tenant_id=? AND owner_subject=? "
                "AND operation='mcp-activity' AND state='running' AND cancel_requested=0 AND lease_until>?",
                (encode({"leg": leg, "progress": None, "total": None}), time.time(), job_id, *scope_values(scope), time.time()),
            ).rowcount
            if not changed:
                raise ExtensionPermissionError("调用活动已终结")

    def progress(self, scope: AuthScope, job_id: str, progress: float, total: float | None, leg: int | None = None) -> None:
        if any(type(value) not in {int, float} or not math.isfinite(value) or not 0 <= value <= 1e15 for value in [progress, *([] if total is None else [total])]):
            raise ValueError("进度必须为有界有限数值")
        if total is not None and progress > total:
            raise ValueError("进度不能大于总量")
        with self.store.connection(write=True) as connection:
            row = connection.execute(
                "SELECT state,cancel_requested,lease_until,result_json FROM extension_jobs WHERE id=? AND issuer=? AND tenant_id=? AND owner_subject=? AND operation='mcp-activity'",
                (job_id, *scope_values(scope)),
            ).fetchone()
            if not row or row[0] != "running" or row[1] or row[2] <= time.time():
                return
            previous = json.loads(row[3] or "{}")
            if leg is not None and previous.get("leg") != leg:
                return
            if previous.get("progress") is not None and progress < previous["progress"]:
                return
            connection.execute("UPDATE extension_jobs SET result_json=?,updated_at=? WHERE id=?",
                               (encode({"progress": progress, "total": total, **({"leg": leg} if leg is not None else {})}), time.time(), job_id))

    def close_leg(self, scope: AuthScope, job_id: str, leg: int) -> None:
        # Keep the last displayed numbers, but reject callbacks queued before
        # RPC completion while the invocation waits for user input.
        with self.store.connection(write=True) as connection:
            connection.execute(
                "UPDATE extension_jobs SET result_json=json_remove(result_json,'$.leg') "
                "WHERE id=? AND issuer=? AND tenant_id=? AND owner_subject=? AND operation='mcp-activity' "
                "AND state='running' AND json_extract(result_json,'$.leg')=?",
                (job_id, *scope_values(scope), leg),
            )

    def finish(self, scope: AuthScope, job_id: str, *, succeeded: bool, error_code: str | None = None) -> None:
        with self.store.connection(write=True) as connection:
            connection.execute(
                "UPDATE extension_jobs SET state=CASE WHEN cancel_requested=1 THEN 'cancelled' WHEN lease_until<=? THEN 'failed' ELSE ? END,"
                "error_code=CASE WHEN lease_until<=? THEN 'worker_lost' ELSE ? END,"
                "result_json=CASE WHEN json_extract(result_json,'$.reservation') IS NULL THEN result_json ELSE NULL END,updated_at=? "
                "WHERE id=? AND issuer=? AND tenant_id=? AND owner_subject=? AND operation='mcp-activity' AND state='running'",
                (time.time(), "succeeded" if succeeded else "failed", time.time(), error_code, time.time(), job_id, *scope_values(scope)),
            )

    def public(self, scope: AuthScope, job: dict) -> dict:
        if job["operation"] != "mcp-activity":
            raise ValueError("不是 MCP 调用活动")
        payload, result = job["payload"], job["result"] or {}
        asset = self.store.get_asset(scope, job["asset_id"])
        state, error = job["state"], job["error_code"]
        if state == "running" and job["lease_until"] <= time.time():
            state, error = "failed", "worker_lost"
        return {"id": job["id"], "asset_id": job["asset_id"], "asset_name": asset["name"],
                **{key: payload[key] for key in ("kind", "name", "bot_id", "run_id")},
                "state": state, "progress": result.get("progress"), "total": result.get("total"),
                "created_at": job["created_at"], "updated_at": job["updated_at"], "error_code": error}

    def list(self, scope: AuthScope, *, bot_id: str | None = None, asset_id: str | None = None, run_id: str | None = None) -> list[dict]:
        terms, arguments = [], list(scope_values(scope))
        for field, value, maximum in [("bot_id", bot_id, 128), ("asset_id", asset_id, 128), ("run_id", run_id, 256)]:
            if value is not None:
                if not isinstance(value, str) or len(value) > maximum:
                    raise ValueError("调用活动过滤条件无效")
                terms.append(f"{'asset_id' if field == 'asset_id' else 'json_extract(payload_json,' + repr('$.' + field) + ')'}=?")
                arguments.append(value)
        with self.store.connection() as connection:
            rows = connection.execute(
                "SELECT j.id FROM extension_jobs j JOIN extension_assets a ON a.id=j.asset_id AND a.deleted=0 WHERE j.issuer=? AND j.tenant_id=? AND j.owner_subject=? "
                "AND operation='mcp-activity'" + (" AND " + " AND ".join(terms) if terms else "") +
                " ORDER BY (j.state='running') DESC,j.created_at DESC,j.id DESC LIMIT 20", arguments,
            ).fetchall()
        return [self.public(scope, self.store.get_job(scope, row[0])) for row in rows]

    def cancel(self, scope: AuthScope, job_id: str) -> dict:
        job = self.store.get_job(scope, job_id)
        if job["operation"] != "mcp-activity":
            raise ValueError("不是 MCP 调用活动")
        self.store.cancel_job(scope, job_id)
        return self.public(scope, self.store.get_job(scope, job_id))
