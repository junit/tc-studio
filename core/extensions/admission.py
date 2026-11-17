"""SQLite admission, bounded waiting and failure recovery for one MCP connection.

No request arguments, credentials, SDK objects or remote error text are stored.
Only the waiting owner can promote its ticket and send the original operation;
there is no background executor or automatic replay.
"""

from __future__ import annotations

from dataclasses import dataclass
import math
import time
import uuid

from core.runtime_context import AuthScope
from .config import McpConfig
from .store import ExtensionConflict, ExtensionPermissionError, ExtensionStore, scope_values

GLOBAL_ACTIVE = 32
PERSONAL_ACTIVE = 4
GLOBAL_WAITING = 64
PERSONAL_WAITING = 8
ACTIVE_TTL = 20


class McpBusy(ExtensionConflict):
    def __init__(self, code: str, retry_after: float = 1):
        self.code = code
        self.retry_after = max(1, min(300, math.ceil(retry_after)))
        self.status_code = 503 if code in {"circuit_open", "backoff", "recovery_probe"} else 429
        messages = {
            "market_rate": "市场搜索频率已达上限，请稍后重试",
            "capacity": "MCP 调用名额已满，请稍后重试",
            "queue_full": "MCP 等待队列已满，请稍后重试",
            "queue_timeout": "MCP 等待名额超时，本次请求尚未发送",
            "rate_limit": "此 MCP 连接的启动频率已达上限",
            "backoff": "MCP 服务暂不可用，正在等待退避期限",
            "circuit_open": "MCP 服务连续失败，已暂时停止新请求",
            "recovery_probe": "此 MCP 连接正在确认服务是否恢复",
        }
        super().__init__(messages[code])


@dataclass
class Ticket:
    resource: str
    token: str
    deadline: float
    duration: float
    remote: bool
    generation: int | None = None
    active_until: float = 0


class McpAdmission:
    def __init__(self, store: ExtensionStore):
        self.store = store

    @staticmethod
    def _prefix(asset_id):
        return "call." + asset_id + "."

    def _current(self, sql, scope, asset, *, credentials=True):
        current = self.store._get(sql, scope, asset["id"])
        if (not current["enabled"] or current["visibility"] != "personal" or current["kind"] != "mcp"
                or current["version"] != asset["version"] or credentials and current["credential_version"] != asset["credential_version"]):
            raise ExtensionConflict("等待期间 MCP 连接或凭据已变更")

    @staticmethod
    def _purge(sql, now):
        sql.execute(
            "DELETE FROM extension_leases WHERE rowid IN (SELECT rowid FROM extension_leases "
            "WHERE purpose IN ('mcp-wait','mcp-call') AND expires_at<=? ORDER BY expires_at LIMIT 128)", (now,),
        )

    def _health(self, sql, scope, asset, *, create):
        values = (*scope_values(scope), asset["id"])
        row = sql.execute("SELECT * FROM extension_mcp_health WHERE issuer=? AND tenant_id=? AND owner_subject=? AND asset_id=?", values).fetchone()
        matches = row and row["asset_version"] == asset["version"] and row["credential_version"] == asset["credential_version"]
        if matches:
            return row
        if not create:
            return None
        sql.execute(
            "INSERT INTO extension_mcp_health(issuer,tenant_id,owner_subject,asset_id,asset_version,credential_version) "
            "VALUES(?,?,?,?,?,?) ON CONFLICT(issuer,tenant_id,owner_subject,asset_id) DO UPDATE SET "
            "asset_version=excluded.asset_version,credential_version=excluded.credential_version,generation=generation+1,"
            "failures=0,retry_at=0,opened_until=0,probe_id=NULL,probe_until=0,window_start=0,starts=0",
            (*values, asset["version"], asset["credential_version"]),
        )
        return sql.execute("SELECT * FROM extension_mcp_health WHERE issuer=? AND tenant_id=? AND owner_subject=? AND asset_id=?", values).fetchone()

    @staticmethod
    def _gate(health, now, config):
        if health["opened_until"] > now:
            raise McpBusy("circuit_open", health["opened_until"] - now)
        if health["probe_id"] and health["probe_until"] > now:
            raise McpBusy("recovery_probe", health["probe_until"] - now)
        if health["retry_at"] > now:
            raise McpBusy("backoff", health["retry_at"] - now)
        if now < health["window_start"] + 60 and health["starts"] >= config.starts_per_minute:
            raise McpBusy("rate_limit", health["window_start"] + 60 - now)

    def _counts(self, sql, scope, asset_id, purpose, now):
        identity = scope_values(scope)
        prefix = self._prefix(asset_id)
        total = sql.execute("SELECT count(*) FROM extension_leases WHERE purpose=? AND expires_at>?", (purpose, now)).fetchone()[0]
        personal = sql.execute(
            "SELECT count(*) FROM extension_leases WHERE purpose=? AND expires_at>? AND issuer=? AND tenant_id=? AND owner_subject=?",
            (purpose, now, *identity),
        ).fetchone()[0]
        connection = sql.execute(
            "SELECT count(*) FROM extension_leases WHERE purpose=? AND expires_at>? AND issuer=? AND tenant_id=? AND owner_subject=? "
            "AND (substr(resource,1,?)=? OR length(resource)=37)",
            (purpose, now, *identity, len(prefix), prefix),
        ).fetchone()[0]
        # Legacy call.<uuid> leases conservatively count against each connection
        # of that identity during a rolling upgrade, never against more users.
        return total, personal, connection

    @staticmethod
    def _grant_health(sql, scope, asset, ticket, health, now):
        if not health:
            return 0
        probe = bool(health["opened_until"])
        sql.execute(
            "UPDATE extension_mcp_health SET starts=CASE WHEN window_start+60<=? THEN 1 ELSE starts+1 END,"
            "window_start=CASE WHEN window_start+60<=? THEN ? ELSE window_start END,"
            "probe_id=?,probe_until=? WHERE issuer=? AND tenant_id=? AND owner_subject=? AND asset_id=?",
            (now, now, now, ticket.token if probe else None, now + min(ACTIVE_TTL, ticket.duration) if probe else 0, *scope_values(scope), asset["id"]),
        )
        return health["generation"]

    def begin(self, scope: AuthScope, asset: dict, config: McpConfig, *, duration: float, remote: bool = True) -> Ticket:
        if not math.isfinite(duration) or not 1 <= duration <= 1800:
            raise ValueError("MCP 名额期限无效")
        with self.store.connection(write=True) as sql:
            # BEGIN IMMEDIATE may itself wait for a writer. Never renew/admit
            # using a timestamp captured before that wait.
            now = time.time()
            ticket = Ticket(self._prefix(asset["id"]) + uuid.uuid4().hex, uuid.uuid4().hex, now + config.queue_timeout, duration, remote)
            self._current(sql, scope, asset)
            self._purge(sql, now)
            health = self._health(sql, scope, asset, create=True) if remote else None
            if health:
                self._gate(health, now, config)
            total, personal, own = self._counts(sql, scope, asset["id"], "mcp-call", now)
            waiting = self._counts(sql, scope, asset["id"], "mcp-wait", now)
            immediate = total < GLOBAL_ACTIVE and personal < PERSONAL_ACTIVE and own < config.max_concurrency and not waiting[2]
            if not immediate:
                if config.queue_timeout == 0 or config.queue_capacity == 0:
                    raise McpBusy("capacity")
                if waiting[0] >= GLOBAL_WAITING or waiting[1] >= PERSONAL_WAITING or waiting[2] >= config.queue_capacity:
                    raise McpBusy("queue_full")
            # Immediate grants are atomic with capacity checks. A provisional
            # waiter would incorrectly consume the last queue slot while its
            # owner is on the way to claim an otherwise free active slot.
            generation = self._grant_health(sql, scope, asset, ticket, health, now) if immediate else None
            sql.execute(
                "INSERT INTO extension_leases(issuer,tenant_id,owner_subject,resource,purpose,lease_id,generation,expires_at) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (*scope_values(scope), ticket.resource, "mcp-call" if immediate else "mcp-wait", ticket.token,
                 generation or 0, now + min(ACTIVE_TTL, ticket.duration) if immediate else ticket.deadline),
            )
        return Ticket(ticket.resource, ticket.token, ticket.deadline, ticket.duration, remote, generation, now + ticket.duration if immediate else 0)

    def claim(self, scope: AuthScope, asset: dict, config: McpConfig, ticket: Ticket, *, first: bool = False) -> int | None:
        if ticket.generation is not None:
            self.check(scope, asset, ticket)
            return ticket.generation
        identity = scope_values(scope)
        with self.store.connection(write=True) as sql:
            now = time.time()
            self._current(sql, scope, asset)
            row = sql.execute(
                "SELECT rowid,* FROM extension_leases WHERE issuer=? AND tenant_id=? AND owner_subject=? AND resource=? "
                "AND purpose='mcp-wait' AND lease_id=?", (*identity, ticket.resource, ticket.token),
            ).fetchone()
            if not row or row["expires_at"] <= now:
                raise McpBusy("queue_timeout")
            if now >= ticket.deadline and not first:
                raise McpBusy("queue_timeout")
            health = self._health(sql, scope, asset, create=True) if ticket.remote else None
            if health:
                self._gate(health, now, config)
            total, personal, own = self._counts(sql, scope, asset["id"], "mcp-call", now)
            prefix = self._prefix(asset["id"])
            older = sql.execute(
                "SELECT 1 FROM extension_leases WHERE issuer=? AND tenant_id=? AND owner_subject=? AND purpose='mcp-wait' "
                "AND expires_at>? AND rowid<? AND substr(resource,1,?)=? LIMIT 1",
                (*identity, now, row["rowid"], len(prefix), prefix),
            ).fetchone()
            if total >= GLOBAL_ACTIVE or personal >= PERSONAL_ACTIVE or own >= config.max_concurrency or older:
                if now >= ticket.deadline:
                    raise McpBusy("queue_timeout")
                return None
            generation = self._grant_health(sql, scope, asset, ticket, health, now)
            sql.execute(
                "UPDATE extension_leases SET purpose='mcp-call',generation=?,expires_at=? WHERE rowid=? AND lease_id=?",
                (generation, now + min(ACTIVE_TTL, ticket.duration), row["rowid"], ticket.token),
            )
        # Publish local ownership only after the transaction has committed.
        ticket.generation = generation
        ticket.active_until = now + ticket.duration
        return generation

    def check(self, scope, asset, ticket, *, credentials=True, renew=False):
        identity = scope_values(scope)
        with self.store.connection(write=renew) as sql:
            now = time.time()
            self._current(sql, scope, asset, credentials=credentials)
            if not sql.execute(
                "SELECT 1 FROM extension_leases WHERE issuer=? AND tenant_id=? AND owner_subject=? AND resource=? "
                "AND purpose='mcp-call' AND lease_id=? AND expires_at>?",
                (*identity, ticket.resource, ticket.token, now),
            ).fetchone():
                raise ExtensionPermissionError("MCP 调用名额已失效")
            if renew:
                expires = min(ticket.active_until, now + ACTIVE_TTL)
                if expires <= now:
                    raise ExtensionPermissionError("MCP 调用名额已到期")
                sql.execute(
                    "UPDATE extension_leases SET expires_at=? WHERE issuer=? AND tenant_id=? AND owner_subject=? "
                    "AND resource=? AND purpose='mcp-call' AND lease_id=?", (expires, *identity, ticket.resource, ticket.token),
                )
                sql.execute(
                    "UPDATE extension_mcp_health SET probe_until=? WHERE issuer=? AND tenant_id=? AND owner_subject=? "
                    "AND asset_id=? AND probe_id=?", (expires, *identity, asset["id"], ticket.token),
                )

    def refreshed(self, scope, asset, ticket, current, oauth_lease):
        """Bridge only this live OAuth owner's write; never reset circuit/rate state."""
        identity = scope_values(scope)
        if current["version"] != asset["version"] or current["credential_version"] != asset["credential_version"] + 1:
            raise ExtensionConflict("MCP 授权刷新版本已失效")
        with self.store.connection(write=True) as sql:
            now = time.time()
            self._current(sql, scope, current)
            for resource, purpose, token in ((ticket.resource, "mcp-call", ticket.token), (asset["id"], "oauth", oauth_lease)):
                if not sql.execute(
                    "SELECT 1 FROM extension_leases WHERE issuer=? AND tenant_id=? AND owner_subject=? "
                    "AND resource=? AND purpose=? AND lease_id=? AND expires_at>?",
                    (*identity, resource, purpose, token, now),
                ).fetchone():
                    raise ExtensionConflict("MCP 授权刷新租约已失效")
            sql.execute(
                "UPDATE extension_mcp_health SET credential_version=? WHERE issuer=? AND tenant_id=? AND owner_subject=? "
                "AND asset_id=? AND asset_version=? AND credential_version=?",
                (current["credential_version"], *identity, asset["id"], asset["version"], asset["credential_version"]),
            )
        asset["credential_version"] = current["credential_version"]

    def finish(self, scope, asset, config, ticket, generation, *, outcome=None, retry_after=0):
        identity = scope_values(scope)
        with self.store.connection(write=True) as sql:
            now = time.time()
            lease = sql.execute(
                "SELECT purpose,expires_at FROM extension_leases WHERE issuer=? AND tenant_id=? AND owner_subject=? "
                "AND resource=? AND lease_id=? AND purpose IN ('mcp-call','mcp-wait')",
                (*identity, ticket.resource, ticket.token),
            ).fetchone()
            sql.execute(
                "DELETE FROM extension_leases WHERE issuer=? AND tenant_id=? AND owner_subject=? AND resource=? "
                "AND lease_id=? AND purpose IN ('mcp-call','mcp-wait')", (*identity, ticket.resource, ticket.token),
            )
            health = self._health(sql, scope, asset, create=False) if ticket.remote else None
            if (not lease or lease[0] != "mcp-call" or lease[1] <= now or not health
                    or health["generation"] != generation):
                return
            # An in-flight request from before opening cannot close a later
            # circuit; only the explicitly admitted recovery probe may do so.
            is_probe = health["probe_id"] == ticket.token
            if health["opened_until"] and not is_probe:
                return
            if outcome == "failure":
                failures = min(32, health["failures"] + 1)
                backoff = min(300, max(retry_after, config.backoff_base * 2 ** min(failures - 1, 12)))
                opened = now + max(config.recovery_timeout, backoff) if failures >= config.failure_threshold else 0
                sql.execute(
                    "UPDATE extension_mcp_health SET failures=?,retry_at=?,opened_until=?,generation=generation+?,probe_id=NULL,probe_until=0 "
                    "WHERE issuer=? AND tenant_id=? AND owner_subject=? AND asset_id=?",
                    (failures, now + backoff, opened, int(bool(opened)), *identity, asset["id"]),
                )
            elif outcome == "success":
                sql.execute(
                    "UPDATE extension_mcp_health SET failures=0,retry_at=0,opened_until=0,probe_id=NULL,probe_until=0,generation=generation+? "
                    "WHERE issuer=? AND tenant_id=? AND owner_subject=? AND asset_id=?", (int(is_probe), *identity, asset["id"]),
                )
            elif is_probe:
                sql.execute(
                    "UPDATE extension_mcp_health SET probe_id=NULL,probe_until=0 WHERE issuer=? AND tenant_id=? AND owner_subject=? AND asset_id=?",
                    (*identity, asset["id"]),
                )

    def view(self, scope, asset, config):
        with self.store.connection() as sql:
            now = time.time()
            self._current(sql, scope, asset)
            health = self._health(sql, scope, asset, create=False)
            active = self._counts(sql, scope, asset["id"], "mcp-call", now)
            waiting = self._counts(sql, scope, asset["id"], "mcp-wait", now)
        state, retry = "ready", 0
        if health:
            if health["opened_until"] > now:
                state, retry = "open", health["opened_until"] - now
            elif health["probe_id"] and health["probe_until"] > now:
                state, retry = "probing", health["probe_until"] - now
            elif health["retry_at"] > now:
                state, retry = "backoff", health["retry_at"] - now
            elif now < health["window_start"] + 60 and health["starts"] >= config.starts_per_minute:
                state, retry = "rate_limited", health["window_start"] + 60 - now
            elif health["opened_until"]:
                state = "recovery_ready"
        return {"asset_id": asset["id"], "asset_version": asset["version"],
                "state": state, "failures": health["failures"] if health else 0, "retry_after": max(0, min(300, math.ceil(retry))),
                "active": active[2], "waiting": waiting[2], "personal_active": active[1], "personal_waiting": waiting[1],
                "limits": {"global_active": GLOBAL_ACTIVE, "personal_active": PERSONAL_ACTIVE, "global_waiting": GLOBAL_WAITING,
                           "personal_waiting": PERSONAL_WAITING, **{key: getattr(config, key) for key in (
                               "max_concurrency", "queue_capacity", "queue_timeout", "starts_per_minute", "failure_threshold", "recovery_timeout", "backoff_base")}}}
