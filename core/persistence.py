"""统一的本地持久化入口。

当前实现提供 SQLite 适配器。业务模块只应依赖本模块的数据库连接和路径
解析，不应各自创建独立的 SQLite 文件。未来迁移 PostgreSQL 时，替换本模块
的适配器即可，业务层不需要感知连接驱动。
"""

from __future__ import annotations

import os
import json
import hashlib
import sqlite3
import threading
import time
import unicodedata
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Mapping

from .namespace import (
    CANONICAL_DATABASE_FILENAME,
    get_env,
)
from .db_backend import (
    DbIntegrityError,
    PostgresConnection,
    is_postgres_url,
    normalize_postgres_url,
    open_postgres_connection,
)


PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_STORAGE_DIR = PROJECT_ROOT / "storage"
DEFAULT_DATABASE_PATH = DEFAULT_STORAGE_DIR / CANONICAL_DATABASE_FILENAME
DATABASE_URL_ENV = "TC_STUDIO_DATABASE_URL"
SQLITE_PATH_ENV = "TC_STUDIO_SQLITE_PATH"
SQLITE_BUSY_TIMEOUT_MS = 5_000
SQLITE_JOURNAL_MODE_RETRIES = 20
SQLITE_JOURNAL_MODE_RETRY_DELAY_SECONDS = 0.1
BATCH_TASK_LEASE_SECONDS = 60
SYNC_JOB_LEASE_SECONDS = 60
MAX_TASK_EVENTS = 2_000
BATCH_TERMINAL_STATUSES = frozenset({"COMPLETED", "FAILED", "CANCELLED"})
SYNC_TERMINAL_STATUSES = frozenset({"COMPLETED", "FAILED", "CANCELLED", "UNKNOWN"})

_initialization_lock = threading.Lock()
_initialized_paths: dict[str, tuple[int, int, int] | None] = {}


class PersistenceConfigurationError(ValueError):
    """持久化配置无法安全解析。"""


class MetadataQuotaExceeded(ValueError):
    """SQLite 元数据作用域配额已达到上限。"""


def _normalize_guideline_instruction(value: Any) -> str:
    normalized = unicodedata.normalize("NFKC", str(value or ""))
    return " ".join(normalized.split()).casefold()


def database_path(database_url: str | None = None) -> str:
    """Resolve the current database target (SQLite local path or normalized PostgreSQL DSN)."""
    raw = (
        database_url
        if database_url is not None
        else get_env("DATABASE_URL") or get_env("SQLITE_PATH")
    )
    if raw is None or not str(raw).strip():
        return str(DEFAULT_DATABASE_PATH.resolve())

    value = str(raw).strip()
    if is_postgres_url(value):
        return normalize_postgres_url(value)
    if value.startswith("sqlite:///"):
        value = value[len("sqlite:///") :]
    elif "://" in value:
        raise PersistenceConfigurationError(
            "不支持的数据库协议；请使用 SQLite (sqlite:/// 或文件路径) 或 PostgreSQL (postgresql://)"
        )

    path = Path(value).expanduser()
    if not path.is_absolute():
        path = PROJECT_ROOT / path
    return str(path.resolve())


def database_target(database_url: str | None = None) -> str:
    """Alias for database_path emphasizing multi-backend (SQLite / PostgreSQL) targets."""
    return database_path(database_url)


def _secure_directory(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(path, 0o700)
    except OSError:
        # Windows and some mounted filesystems do not support chmod. The
        # deployment check must reject insecure mounts where mode enforcement
        # is required; this adapter remains portable for local development.
        pass


def _secure_file(path: Path) -> None:
    try:
        mode = os.stat(path).st_mode & 0o777
        os.chmod(path, mode & 0o600)
    except OSError:
        pass


def _connection(path: str, *, configure_wal: bool = False) -> Any:
    if is_postgres_url(path):
        return open_postgres_connection(path)
    target = Path(path)
    if configure_wal:
        _secure_directory(target.parent)
    connection = sqlite3.connect(
        str(target),
        timeout=SQLITE_BUSY_TIMEOUT_MS / 1000,
        isolation_level=None,
    )
    connection.row_factory = sqlite3.Row
    connection.execute(f"PRAGMA busy_timeout = {SQLITE_BUSY_TIMEOUT_MS}")
    connection.execute("PRAGMA foreign_keys = ON")
    if configure_wal:
        # WAL lets readers continue while a writer commits. It is appropriate for
        # the supported single-host local-disk deployment; PostgreSQL is required
        # when the database file must be shared across hosts.
        journal_mode_error: sqlite3.OperationalError | None = None
        for attempt in range(SQLITE_JOURNAL_MODE_RETRIES):
            try:
                connection.execute("PRAGMA journal_mode = WAL")
                journal_mode_error = None
                break
            except sqlite3.OperationalError as exc:
                message = str(exc).lower()
                if "locked" not in message or attempt == SQLITE_JOURNAL_MODE_RETRIES - 1:
                    raise
                journal_mode_error = exc
                time.sleep(SQLITE_JOURNAL_MODE_RETRY_DELAY_SECONDS)
        if journal_mode_error is not None:
            raise journal_mode_error
    # Task reservations, idempotency rows and audit facts must survive a
    # process or host power loss as far as SQLite can guarantee on the local
    # filesystem.  NORMAL is faster but can lose the newest WAL commits after
    # an OS crash, which can reopen a side-effecting idempotency key.
    connection.execute("PRAGMA synchronous = FULL")
    return connection


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS idempotency_keys (
    issuer TEXT NOT NULL DEFAULT '',
    tenant_id TEXT NOT NULL DEFAULT '',
    owner_subject TEXT NOT NULL DEFAULT '',
    operation_kind TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    task_id TEXT NOT NULL,
    api_id TEXT NOT NULL DEFAULT '',
    total INTEGER NOT NULL DEFAULT 0,
    delay_sec REAL NOT NULL DEFAULT 0,
    dry_run INTEGER NOT NULL DEFAULT 0,
    state TEXT NOT NULL DEFAULT 'RESERVED',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    last_heartbeat REAL,
    started_at REAL,
    finished_at REAL,
    lease_until REAL,
    worker_id TEXT,
    last_error TEXT,
    result_location TEXT,
    PRIMARY KEY (
        issuer,
        tenant_id,
        owner_subject,
        operation_kind,
        idempotency_key
    )
);

CREATE INDEX IF NOT EXISTS idx_idempotency_created_at
    ON idempotency_keys(created_at);

CREATE INDEX IF NOT EXISTS idx_idempotency_task_id
    ON idempotency_keys(task_id);

CREATE TABLE IF NOT EXISTS batch_tasks (
    task_id TEXT PRIMARY KEY,
    issuer TEXT NOT NULL DEFAULT '',
    tenant_id TEXT NOT NULL DEFAULT '',
    owner_subject TEXT NOT NULL DEFAULT '',
    api_id TEXT NOT NULL,
    status TEXT NOT NULL,
    current_index INTEGER NOT NULL DEFAULT 0,
    total INTEGER NOT NULL DEFAULT 0,
    success_count INTEGER NOT NULL DEFAULT 0,
    failed_count INTEGER NOT NULL DEFAULT 0,
    dry_run INTEGER NOT NULL DEFAULT 0,
    request_hash TEXT,
    items_json TEXT,
    environment_id TEXT,
    delay_sec REAL,
    worker_id TEXT,
    lease_until REAL,
    last_heartbeat REAL,
    attempt INTEGER NOT NULL DEFAULT 0,
    error_message TEXT,
    result_location TEXT,
    created_at REAL NOT NULL,
    started_at REAL,
    finished_at REAL,
    updated_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_batch_tasks_owner_created
    ON batch_tasks(owner_subject, created_at);

CREATE INDEX IF NOT EXISTS idx_batch_tasks_status_lease
    ON batch_tasks(status, lease_until);

CREATE INDEX IF NOT EXISTS idx_batch_tasks_updated_at
    ON batch_tasks(updated_at);

CREATE TABLE IF NOT EXISTS task_events (
    task_id TEXT NOT NULL,
    sequence INTEGER NOT NULL,
    event_type TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at REAL NOT NULL,
    PRIMARY KEY (task_id, sequence),
    FOREIGN KEY (task_id) REFERENCES batch_tasks(task_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS batch_task_items (
    task_id TEXT NOT NULL,
    sequence INTEGER NOT NULL,
    status TEXT NOT NULL,
    error_code TEXT,
    result_sha256 TEXT NOT NULL,
    byte_offset INTEGER NOT NULL,
    byte_length INTEGER NOT NULL,
    result_uri TEXT NOT NULL,
    created_at REAL NOT NULL,
    PRIMARY KEY (task_id, sequence)
);

CREATE INDEX IF NOT EXISTS idx_batch_task_items_status
    ON batch_task_items(task_id, status, sequence);

CREATE TABLE IF NOT EXISTS sync_jobs (
    task_id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    issuer TEXT NOT NULL DEFAULT '',
    tenant_id TEXT NOT NULL DEFAULT '',
    owner_subject TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    idempotency_key TEXT,
    worker_id TEXT,
    lease_until REAL,
    last_heartbeat REAL,
    attempt INTEGER NOT NULL DEFAULT 0,
    progress_json TEXT,
    cancel_requested INTEGER NOT NULL DEFAULT 0,
    result_json TEXT,
    error_message TEXT,
    created_at REAL NOT NULL,
    started_at REAL,
    finished_at REAL,
    updated_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_sync_jobs_kind_status
    ON sync_jobs(kind, status, created_at);

CREATE INDEX IF NOT EXISTS idx_sync_jobs_idempotency
    ON sync_jobs(kind, owner_subject, idempotency_key);

CREATE TABLE IF NOT EXISTS batch_task_tombstones (
    task_id TEXT PRIMARY KEY,
    deleted_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS app_settings (
    setting_key TEXT NOT NULL,
    issuer TEXT NOT NULL DEFAULT '',
    tenant_id TEXT NOT NULL DEFAULT '',
    value_json TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 1,
    updated_at REAL NOT NULL,
    updated_by TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (setting_key, issuer, tenant_id)
);

CREATE INDEX IF NOT EXISTS idx_app_settings_scope
    ON app_settings(issuer, tenant_id, updated_at);

CREATE TABLE IF NOT EXISTS web_request_leases (
    lease_id TEXT PRIMARY KEY,
    issuer TEXT NOT NULL,
    tenant_id TEXT NOT NULL,
    owner_subject TEXT NOT NULL,
    expires_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_web_leases_expiry ON web_request_leases(expires_at);
CREATE INDEX IF NOT EXISTS idx_web_leases_scope ON web_request_leases(issuer, tenant_id);

CREATE TABLE IF NOT EXISTS web_request_rates (
    scope_type TEXT NOT NULL,
    issuer TEXT NOT NULL,
    tenant_id TEXT NOT NULL,
    owner_subject TEXT NOT NULL,
    window_start INTEGER NOT NULL,
    request_count INTEGER NOT NULL,
    PRIMARY KEY (scope_type, issuer, tenant_id, owner_subject, window_start)
);
CREATE INDEX IF NOT EXISTS idx_web_rates_window ON web_request_rates(window_start);

CREATE TABLE IF NOT EXISTS audit_events (
    event_id TEXT PRIMARY KEY,
    issuer TEXT NOT NULL DEFAULT '',
    tenant_id TEXT NOT NULL DEFAULT '',
    actor_subject TEXT NOT NULL DEFAULT '',
    action TEXT NOT NULL,
    resource_type TEXT NOT NULL,
    resource_id TEXT,
    outcome TEXT NOT NULL,
    metadata_json TEXT,
    created_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_audit_events_scope_created
    ON audit_events(tenant_id, actor_subject, created_at);

CREATE TABLE IF NOT EXISTS orchestration_events (
    event_id TEXT PRIMARY KEY,
    issuer TEXT NOT NULL DEFAULT '',
    tenant_id TEXT NOT NULL DEFAULT '',
    owner_subject TEXT NOT NULL DEFAULT '',
    caller_bot_id TEXT NOT NULL DEFAULT '',
    target_bot_id TEXT NOT NULL DEFAULT '',
    record_json TEXT NOT NULL,
    created_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_orchestration_events_scope_created
    ON orchestration_events(issuer, tenant_id, owner_subject, created_at);

CREATE INDEX IF NOT EXISTS idx_orchestration_events_edge
    ON orchestration_events(caller_bot_id, target_bot_id, created_at);

CREATE TABLE IF NOT EXISTS bots (
    bot_id TEXT PRIMARY KEY,
    issuer TEXT NOT NULL DEFAULT '',
    tenant_id TEXT NOT NULL DEFAULT '',
    owner_subject TEXT,
    visibility TEXT NOT NULL,
    definition_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS bot_memories (
    bot_id TEXT NOT NULL,
    issuer TEXT NOT NULL DEFAULT '',
    tenant_id TEXT NOT NULL DEFAULT '',
    owner_subject TEXT NOT NULL DEFAULT '',
    memory_key TEXT NOT NULL,
    content TEXT NOT NULL,
    metadata_json TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (
        bot_id, issuer, tenant_id, owner_subject, memory_key
    ),
    FOREIGN KEY (bot_id) REFERENCES bots(bot_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS bot_session_summaries (
    bot_id TEXT NOT NULL,
    issuer TEXT NOT NULL DEFAULT '',
    tenant_id TEXT NOT NULL DEFAULT '',
    owner_subject TEXT NOT NULL DEFAULT '',
    summary_json TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (bot_id, issuer, tenant_id, owner_subject),
    FOREIGN KEY (bot_id) REFERENCES bots(bot_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS bot_guidelines (
    bot_id TEXT NOT NULL,
    issuer TEXT NOT NULL DEFAULT '',
    tenant_id TEXT NOT NULL DEFAULT '',
    owner_subject TEXT NOT NULL DEFAULT '',
    guideline_id TEXT NOT NULL,
    instruction TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (
        bot_id, issuer, tenant_id, owner_subject, guideline_id
    ),
    FOREIGN KEY (bot_id) REFERENCES bots(bot_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS bot_script_skills (
    skill_id TEXT PRIMARY KEY,
    bot_id TEXT NOT NULL,
    issuer TEXT NOT NULL DEFAULT '',
    tenant_id TEXT NOT NULL DEFAULT '',
    owner_subject TEXT NOT NULL DEFAULT '',
    name TEXT NOT NULL,
    version TEXT,
    definition_json TEXT NOT NULL,
    code_uri TEXT,
    code_sha256 TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (bot_id, issuer, tenant_id, owner_subject, name),
    FOREIGN KEY (bot_id) REFERENCES bots(bot_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS bot_script_skill_versions (
    bot_id TEXT NOT NULL, issuer TEXT NOT NULL, tenant_id TEXT NOT NULL,
    owner_subject TEXT NOT NULL, name TEXT NOT NULL, revision INTEGER NOT NULL,
    definition_json TEXT NOT NULL, code_uri TEXT, code_sha256 TEXT, created_at TEXT NOT NULL,
    PRIMARY KEY(bot_id,issuer,tenant_id,owner_subject,name,revision),
    FOREIGN KEY(bot_id) REFERENCES bots(bot_id) ON DELETE CASCADE
);

-- Highest revision a deleted script name reached. A recreated script continues
-- above it, so an editor or debugger holding an old revision cannot match.
CREATE TABLE IF NOT EXISTS bot_script_skill_revision_floors (
    bot_id TEXT NOT NULL, issuer TEXT NOT NULL, tenant_id TEXT NOT NULL,
    owner_subject TEXT NOT NULL, name TEXT NOT NULL, revision INTEGER NOT NULL,
    PRIMARY KEY(bot_id,issuer,tenant_id,owner_subject,name),
    FOREIGN KEY(bot_id) REFERENCES bots(bot_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS conversation_sessions (
    session_id TEXT PRIMARY KEY,
    bot_id TEXT NOT NULL,
    issuer TEXT NOT NULL DEFAULT '',
    tenant_id TEXT NOT NULL DEFAULT '',
    owner_subject TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY (bot_id) REFERENCES bots(bot_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS conversation_messages (
    message_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    sequence INTEGER NOT NULL,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    metadata_json TEXT,
    created_at TEXT NOT NULL,
    UNIQUE (session_id, sequence),
    FOREIGN KEY (session_id) REFERENCES conversation_sessions(session_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_bot_memories_scope
    ON bot_memories(bot_id, issuer, tenant_id, owner_subject, updated_at);

CREATE INDEX IF NOT EXISTS idx_bot_script_skills_scope
    ON bot_script_skills(bot_id, issuer, tenant_id, owner_subject, updated_at);

CREATE INDEX IF NOT EXISTS idx_conversation_messages_session
    ON conversation_messages(session_id, sequence);

CREATE TABLE IF NOT EXISTS bot_files (
    file_id TEXT PRIMARY KEY,
    bot_id TEXT NOT NULL,
    issuer TEXT NOT NULL DEFAULT '',
    tenant_id TEXT NOT NULL DEFAULT '',
    owner_subject TEXT NOT NULL DEFAULT '',
    blob_uri TEXT NOT NULL,
    original_name TEXT NOT NULL,
    stored_name TEXT NOT NULL,
    content_type TEXT,
    size_bytes INTEGER NOT NULL DEFAULT 0,
    sha256 TEXT,
    deleted_at TEXT,
    created_at TEXT NOT NULL,
    FOREIGN KEY (bot_id) REFERENCES bots(bot_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS bot_file_reservations (
    reservation_id TEXT PRIMARY KEY,
    bot_id TEXT NOT NULL,
    issuer TEXT NOT NULL DEFAULT '',
    tenant_id TEXT NOT NULL DEFAULT '',
    owner_subject TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    FOREIGN KEY (bot_id) REFERENCES bots(bot_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_bot_file_reservations_scope
    ON bot_file_reservations(bot_id, issuer, tenant_id, owner_subject, created_at);

CREATE TABLE IF NOT EXISTS rag_documents (
    document_key TEXT PRIMARY KEY,
    document_id TEXT NOT NULL,
    bot_id TEXT NOT NULL,
    issuer TEXT NOT NULL DEFAULT '',
    tenant_id TEXT NOT NULL DEFAULT '',
    owner_subject TEXT NOT NULL DEFAULT '',
    name TEXT NOT NULL,
    blob_uri TEXT,
    status TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 1,
    metadata_json TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (document_id, bot_id, issuer, tenant_id, owner_subject),
    FOREIGN KEY (bot_id) REFERENCES bots(bot_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS rag_chunks (
    document_key TEXT NOT NULL,
    document_id TEXT NOT NULL,
    chunk_index INTEGER NOT NULL,
    content TEXT NOT NULL,
    metadata_json TEXT,
    created_at TEXT NOT NULL,
    PRIMARY KEY (document_key, chunk_index),
    FOREIGN KEY (document_key) REFERENCES rag_documents(document_key) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS durable_approvals (
    approval_id TEXT PRIMARY KEY,
    bot_id TEXT NOT NULL,
    run_id TEXT NOT NULL DEFAULT '',
    issuer TEXT NOT NULL DEFAULT '',
    tenant_id TEXT NOT NULL DEFAULT '',
    owner_subject TEXT NOT NULL DEFAULT 'local',
    kind TEXT NOT NULL DEFAULT 'cloud_api',
    status TEXT NOT NULL DEFAULT 'PENDING',
    api_path TEXT NOT NULL DEFAULT '',
    api_id TEXT NOT NULL DEFAULT '',
    canonical_action TEXT NOT NULL DEFAULT '',
    service TEXT NOT NULL DEFAULT '',
    payload_json TEXT NOT NULL DEFAULT '{}',
    action_digest TEXT NOT NULL DEFAULT '',
    environment_id TEXT NOT NULL DEFAULT '',
    warning TEXT NOT NULL DEFAULT '',
    target_summary TEXT NOT NULL DEFAULT '',
    original_prompt TEXT NOT NULL DEFAULT '',
    context_summary TEXT NOT NULL DEFAULT '',
    decision TEXT,
    decided_by TEXT NOT NULL DEFAULT '',
    decided_at REAL,
    resumed_run_id TEXT,
    execution_result_json TEXT,
    created_at REAL NOT NULL,
    expires_at REAL,
    updated_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_durable_approvals_scope
    ON durable_approvals(bot_id, issuer, tenant_id, owner_subject, status, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_audit_events_issuer_tenant_created
    ON audit_events(issuer, tenant_id, created_at);

CREATE INDEX IF NOT EXISTS idx_audit_events_created_at
    ON audit_events(created_at);

CREATE INDEX IF NOT EXISTS idx_sync_jobs_scope_created
    ON sync_jobs(kind, issuer, tenant_id, owner_subject, created_at);

CREATE INDEX IF NOT EXISTS idx_sync_jobs_status_lease
    ON sync_jobs(status, lease_until);

CREATE INDEX IF NOT EXISTS idx_batch_task_tombstones_deleted_at
    ON batch_task_tombstones(deleted_at);

CREATE INDEX IF NOT EXISTS idx_durable_approvals_status_updated
    ON durable_approvals(status, updated_at);
"""


def _json_load_object(value: str | None) -> dict[str, Any]:
    if not value:
        return {}
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _rag_document_key(
    document_id: str,
    *,
    bot_id: str,
    issuer: str = "",
    tenant_id: str = "",
    owner_subject: str = "",
) -> str:
    """Return the stable internal key for one scoped logical document ID."""
    identity = "\0".join(
        (
            str(bot_id),
            str(issuer or ""),
            str(tenant_id or ""),
            str(owner_subject or ""),
            str(document_id),
        )
    )
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()


def _json_load_value(value: str | None, default: Any = None) -> Any:
    if not value:
        return default
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return default


_AUDIT_SENSITIVE_KEY_PARTS = (
    "secret",
    "password",
    "api_key",
    "usersig",
    "authorization",
    "private_key",
    "access_key",
)
_AUDIT_SENSITIVE_TOKEN_KEYS = frozenset(
    {
        "token",
        "access_token",
        "refresh_token",
        "id_token",
        "bearer_token",
    }
)


def _strip_bot_definition_secrets(value: Any) -> Any:
    """Deep-copy a BOT definition while stripping secret values without truncating text."""
    if isinstance(value, Mapping):
        result: dict[str, Any] = {}
        for raw_key, raw_value in value.items():
            key = str(raw_key)
            if key == "model_override" and isinstance(raw_value, Mapping):
                cleaned_override: dict[str, Any] = {}
                for ov_key, ov_val in raw_value.items():
                    ov_name = str(ov_key)
                    lowered = ov_name.lower().replace("-", "_")
                    if (
                        any(part in lowered for part in _AUDIT_SENSITIVE_KEY_PARTS)
                        or lowered in _AUDIT_SENSITIVE_TOKEN_KEYS
                        or lowered.endswith("_token")
                    ):
                        continue
                    cleaned_override[ov_name] = _strip_bot_definition_secrets(ov_val)
                result[key] = cleaned_override
            else:
                result[key] = _strip_bot_definition_secrets(raw_value)
        return result
    if isinstance(value, (list, tuple)):
        return [_strip_bot_definition_secrets(item) for item in value]
    return value


def _sanitize_audit_metadata(value: Any, *, depth: int = 0) -> Any:
    """Keep audit metadata useful without turning it into a secret sink."""
    if depth > 3:
        return "[truncated]"
    if isinstance(value, Mapping):
        result: dict[str, Any] = {}
        for raw_key, raw_value in list(value.items())[:50]:
            key = str(raw_key)[:128]
            lowered = key.lower().replace("-", "_")
            if (
                any(part in lowered for part in _AUDIT_SENSITIVE_KEY_PARTS)
                or lowered in _AUDIT_SENSITIVE_TOKEN_KEYS
                or lowered.endswith("_token")
            ):
                result[key] = "[redacted]"
            else:
                result[key] = _sanitize_audit_metadata(raw_value, depth=depth + 1)
        return result
    if isinstance(value, (list, tuple, set)):
        return [
            _sanitize_audit_metadata(item, depth=depth + 1)
            for item in list(value)[:50]
        ]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return str(value)[:512]


class WebRequestLimitError(RuntimeError):
    pass


class SqliteWebRequestLimiter:
    """Short transactions only; no connection/lock survives network I/O.

    Limits apply to this database across service processes. The hard global
    ceiling is independent of the tenant's editable policy.
    """

    def __init__(self, path: str):
        self.path = database_path(path)

    def acquire(self, *, issuer: str, tenant_id: str, subject: str, concurrency: int,
                per_minute: int, lifetime: int) -> str:
        import uuid

        now = time.time()
        window = int(now // 60) * 60
        lease = uuid.uuid4().hex
        connection = open_database(self.path)
        try:
            connection.execute("PRAGMA busy_timeout = 2000")
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("DELETE FROM web_request_leases WHERE expires_at <= ?", (now,))
            connection.execute("DELETE FROM web_request_rates WHERE window_start < ?", (window - 60,))
            total = connection.execute("SELECT COUNT(*) FROM web_request_leases").fetchone()[0]
            scoped = connection.execute(
                "SELECT COUNT(*) FROM web_request_leases WHERE issuer = ? AND tenant_id = ?",
                (issuer, tenant_id),
            ).fetchone()[0]
            if total >= 8 or scoped >= concurrency:
                raise WebRequestLimitError("网页读取并发已达上限，请稍后重试")
            scopes = (("global", "", "", "", 240),
                      ("tenant", issuer, tenant_id, "", per_minute),
                      ("user", issuer, tenant_id, subject, per_minute))
            for kind, iss, tenant, owner, limit in scopes:
                key = (kind, iss, tenant, owner, window)
                row = connection.execute(
                    "SELECT request_count FROM web_request_rates WHERE scope_type = ? AND issuer = ? "
                    "AND tenant_id = ? AND owner_subject = ? AND window_start = ?", key,
                ).fetchone()
                if row and row[0] >= limit:
                    raise WebRequestLimitError("网页读取每分钟配额已用完，请稍后重试")
                connection.execute(
                    "INSERT INTO web_request_rates VALUES (?, ?, ?, ?, ?, 1) "
                    "ON CONFLICT(scope_type, issuer, tenant_id, owner_subject, window_start) "
                    "DO UPDATE SET request_count = request_count + 1", key,
                )
            connection.execute("INSERT INTO web_request_leases VALUES (?, ?, ?, ?, ?)",
                               (lease, issuer, tenant_id, subject, now + lifetime + 5))
            connection.commit()
            return lease
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()

    def release(self, lease: str) -> None:
        connection = open_database(self.path)
        try:
            connection.execute(f"PRAGMA busy_timeout = {SQLITE_BUSY_TIMEOUT_MS}")
            connection.execute("DELETE FROM web_request_leases WHERE lease_id = ?", (lease,))
        finally:
            connection.close()


class SqliteAppSettingsStore:
    """事务化的小型应用设置存储。

    这里保存的是非机密、需要被多个进程共同看到的配置事实。密钥、Token
    和私钥仍然必须留在环境变量、受限文件或外部 Secret Store 中。
    """

    _BATCH_TASK_SUMMARY_COLUMNS = (
        "task_id, issuer, tenant_id, owner_subject, api_id, status, "
        "current_index, total, success_count, failed_count, dry_run, "
        "request_hash, environment_id, delay_sec, worker_id, lease_until, "
        "last_heartbeat, attempt, error_message, result_location, "
        "created_at, started_at, finished_at, updated_at"
    )

    def __init__(self, path: str | None = None):
        self.path = database_path(path)

    @staticmethod
    def _scope(
        issuer: str | None,
        tenant_id: str | None,
    ) -> tuple[str, str]:
        return str(issuer or ""), str(tenant_id or "")

    def get(
        self,
        setting_key: str,
        *,
        issuer: str | None = None,
        tenant_id: str | None = None,
    ) -> dict[str, Any] | None:
        issuer_value, tenant_value = self._scope(issuer, tenant_id)
        connection = open_database(self.path)
        try:
            row = connection.execute(
                """
                SELECT setting_key, issuer, tenant_id, value_json, version,
                       updated_at, updated_by
                FROM app_settings
                WHERE setting_key = ? AND issuer = ? AND tenant_id = ?
                """,
                (str(setting_key), issuer_value, tenant_value),
            ).fetchone()
            if row is None:
                return None
            return {
                "setting_key": str(row["setting_key"]),
                "issuer": str(row["issuer"] or ""),
                "tenant_id": str(row["tenant_id"] or ""),
                "value": _json_load_value(row["value_json"]),
                "version": int(row["version"] or 1),
                "updated_at": float(row["updated_at"]),
                "updated_by": str(row["updated_by"] or ""),
            }
        finally:
            connection.close()

    def set(
        self,
        setting_key: str,
        value: Any,
        *,
        issuer: str | None = None,
        tenant_id: str | None = None,
        updated_by: str | None = None,
        expected_version: int | None = None,
    ) -> dict[str, Any]:
        issuer_value, tenant_value = self._scope(issuer, tenant_id)
        encoded = json.dumps(
            value,
            ensure_ascii=False,
            separators=(",", ":"),
            default=str,
        )
        if len(encoded.encode("utf-8")) > 256 * 1024:
            raise ValueError("应用设置不能超过 256 KiB")
        now = time.time()
        connection = open_database(self.path)
        try:
            connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute(
                """
                SELECT version
                FROM app_settings
                WHERE setting_key = ? AND issuer = ? AND tenant_id = ?
                """,
                (str(setting_key), issuer_value, tenant_value),
            ).fetchone()
            current_version = int(existing["version"]) if existing is not None else 0
            if expected_version is not None and current_version != int(expected_version):
                raise ValueError(
                    f"应用设置版本冲突: expected={expected_version}, actual={current_version}"
                )
            next_version = current_version + 1
            connection.execute(
                """
                INSERT INTO app_settings (
                    setting_key, issuer, tenant_id, value_json, version,
                    updated_at, updated_by
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(setting_key, issuer, tenant_id)
                DO UPDATE SET
                    value_json = excluded.value_json,
                    version = excluded.version,
                    updated_at = excluded.updated_at,
                    updated_by = excluded.updated_by
                """,
                (
                    str(setting_key),
                    issuer_value,
                    tenant_value,
                    encoded,
                    next_version,
                    now,
                    str(updated_by or ""),
                ),
            )
            connection.commit()
            return {
                "setting_key": str(setting_key),
                "issuer": issuer_value,
                "tenant_id": tenant_value,
                "value": value,
                "version": next_version,
                "updated_at": now,
                "updated_by": str(updated_by or ""),
            }
        except Exception:
            with _safe_rollback(connection):
                pass
            raise
        finally:
            connection.close()


class SqliteAuditStore:
    """Append-only audit event adapter shared by API and worker boundaries."""

    _BATCH_TASK_SUMMARY_COLUMNS = (
        "task_id, issuer, tenant_id, owner_subject, api_id, status, "
        "current_index, total, success_count, failed_count, dry_run, "
        "request_hash, environment_id, delay_sec, worker_id, lease_until, "
        "last_heartbeat, attempt, error_message, result_location, "
        "created_at, started_at, finished_at, updated_at"
    )

    def __init__(self, path: str | None = None):
        self.path = database_path(path)

    def append(
        self,
        *,
        action: str,
        resource_type: str,
        resource_id: str | None = None,
        outcome: str = "SUCCESS",
        actor_subject: str | None = None,
        issuer: str | None = None,
        tenant_id: str | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> str:
        event_id = uuid.uuid4().hex
        payload = _sanitize_audit_metadata(metadata or {})
        metadata_json = json.dumps(
            payload,
            ensure_ascii=False,
            separators=(",", ":"),
            default=str,
        )
        connection = open_database(self.path)
        try:
            connection.execute(
                """
                INSERT INTO audit_events (
                    event_id, issuer, tenant_id, actor_subject, action,
                    resource_type, resource_id, outcome, metadata_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    event_id,
                    str(issuer or ""),
                    str(tenant_id or ""),
                    str(actor_subject or ""),
                    str(action)[:128],
                    str(resource_type)[:128],
                    None if resource_id is None else str(resource_id)[:256],
                    str(outcome)[:64],
                    metadata_json[:16_384],
                    time.time(),
                ),
            )
            connection.commit()
        finally:
            connection.close()
        return event_id

    def list_recent(
        self,
        *,
        issuer: str | None = None,
        tenant_id: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        connection = open_database(self.path)
        try:
            rows = connection.execute(
                """
                SELECT * FROM audit_events
                WHERE issuer = ? AND tenant_id = ?
                ORDER BY created_at DESC
                LIMIT ?
                """,
                (
                    str(issuer or ""),
                    str(tenant_id or ""),
                    max(1, min(int(limit), 1000)),
                ),
            ).fetchall()
            return [dict(row) for row in rows]
        finally:
            connection.close()


class SqliteOrchestrationStore:
    """SQLite-first store for multi-agent orchestration history.

    New events are inserted transactionally and retained as the latest bounded
    window, so two local processes cannot lose each other's updates.
    """

    MAX_EVENTS = 500
    MAX_RECORD_BYTES = 64 * 1024

    _BATCH_TASK_SUMMARY_COLUMNS = (
        "task_id, issuer, tenant_id, owner_subject, api_id, status, "
        "current_index, total, success_count, failed_count, dry_run, "
        "request_hash, environment_id, delay_sec, worker_id, lease_until, "
        "last_heartbeat, attempt, error_message, result_location, "
        "created_at, started_at, finished_at, updated_at"
    )

    def __init__(self, path: str | None = None):
        self.path = database_path(path)

    @classmethod
    def _clean_record(
        cls,
        record: Mapping[str, Any],
        *,
        owner_subject: str,
    ) -> tuple[dict[str, Any], str]:
        cleaned = _sanitize_audit_metadata(dict(record))
        if not isinstance(cleaned, dict):
            cleaned = {}
        owner = str(owner_subject or cleaned.get("owner_id") or "")
        if owner and not cleaned.get("owner_id"):
            cleaned["owner_id"] = owner
        encoded = json.dumps(
            cleaned,
            ensure_ascii=False,
            separators=(",", ":"),
            default=str,
        )
        if len(encoded.encode("utf-8")) > cls.MAX_RECORD_BYTES:
            cleaned = {
                "caller_bot_id": str(cleaned.get("caller_bot_id") or ""),
                "caller_bot_name": str(cleaned.get("caller_bot_name") or ""),
                "target_bot_id": str(cleaned.get("target_bot_id") or ""),
                "target_bot_name": str(cleaned.get("target_bot_name") or ""),
                "task": str(cleaned.get("task") or "")[:512],
                "status": str(cleaned.get("status") or "")[:64],
                "result_preview": str(cleaned.get("result_preview") or "")[:512],
                "elapsed_seconds": cleaned.get("elapsed_seconds", 0),
                "timestamp": str(cleaned.get("timestamp") or "")[:64],
                "owner_id": owner,
                "_truncated": True,
            }
        return cleaned, owner

    @staticmethod
    def _decode_record(value: Any) -> dict[str, Any]:
        if isinstance(value, dict):
            return value
        try:
            parsed = json.loads(str(value or ""))
        except (TypeError, ValueError):
            return {}
        return parsed if isinstance(parsed, dict) else {}

    def _insert_unlocked(
        self,
        connection: sqlite3.Connection,
        record: Mapping[str, Any],
        *,
        issuer: str,
        tenant_id: str,
        owner_subject: str,
        created_at: float | None = None,
    ) -> str:
        cleaned, owner = self._clean_record(
            record,
            owner_subject=owner_subject,
        )
        event_id = uuid.uuid4().hex
        encoded = json.dumps(
            cleaned,
            ensure_ascii=False,
            separators=(",", ":"),
            default=str,
        )
        caller_bot_id = str(cleaned.get("caller_bot_id") or "")[:256]
        target_bot_id = str(cleaned.get("target_bot_id") or "")[:256]
        connection.execute(
            """
            INSERT INTO orchestration_events (
                event_id, issuer, tenant_id, owner_subject,
                caller_bot_id, target_bot_id, record_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                event_id,
                str(issuer or ""),
                str(tenant_id or ""),
                owner,
                caller_bot_id,
                target_bot_id,
                encoded,
                float(created_at if created_at is not None else time.time()),
            ),
        )
        return event_id

    def _prune_unlocked(self, connection: sqlite3.Connection) -> None:
        connection.execute(
            """
            DELETE FROM orchestration_events
            WHERE rowid NOT IN (
                SELECT rowid
                FROM orchestration_events
                ORDER BY created_at DESC, rowid DESC
                LIMIT ?
            )
            """,
            (self.MAX_EVENTS,),
        )

    def append(
        self,
        record: Mapping[str, Any],
        *,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "",
    ) -> str:
        connection = open_database(self.path)
        try:
            connection.execute("BEGIN IMMEDIATE")
            event_id = self._insert_unlocked(
                connection,
                record,
                issuer=issuer,
                tenant_id=tenant_id,
                owner_subject=owner_subject,
            )
            self._prune_unlocked(connection)
            connection.commit()
            return event_id
        except Exception:
            with _safe_rollback(connection):
                pass
            raise
        finally:
            connection.close()

    def list_recent(
        self,
        *,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str | None = None,
        is_admin: bool = False,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        if not is_admin and not owner_subject:
            return []
        connection = open_database(self.path)
        try:
            bounded_limit = max(1, min(int(limit), self.MAX_EVENTS))
            if is_admin:
                rows = connection.execute(
                    """
                    SELECT record_json
                    FROM orchestration_events
                    WHERE issuer = ? AND tenant_id = ?
                    ORDER BY created_at DESC, rowid DESC
                    LIMIT ?
                    """,
                    (str(issuer or ""), str(tenant_id or ""), bounded_limit),
                ).fetchall()
            else:
                rows = connection.execute(
                    """
                    SELECT record_json
                    FROM orchestration_events
                    WHERE issuer = ? AND tenant_id = ?
                      AND owner_subject = ?
                    ORDER BY created_at DESC, rowid DESC
                    LIMIT ?
                    """,
                    (
                        str(issuer or ""),
                        str(tenant_id or ""),
                        str(owner_subject or ""),
                        bounded_limit,
                    ),
                ).fetchall()
            return [self._decode_record(row["record_json"]) for row in rows]
        finally:
            connection.close()


class SqliteBotMetadataStore:
    """SQLite-first runtime adapter for BOT, conversation and RAG metadata.

    The adapter deliberately keeps large bodies in the local file layer:
    conversation metadata, RAG chunks, ownership facts, status fields and
    integrity references live in SQLite, while uploaded documents and skill
    source code remain addressed through ``blob_uri``/``code_uri``.
    """

    _BATCH_TASK_SUMMARY_COLUMNS = (
        "task_id, issuer, tenant_id, owner_subject, api_id, status, "
        "current_index, total, success_count, failed_count, dry_run, "
        "request_hash, environment_id, delay_sec, worker_id, lease_until, "
        "last_heartbeat, attempt, error_message, result_location, "
        "created_at, started_at, finished_at, updated_at"
    )

    def __init__(self, path: str | None = None):
        self.path = database_path(path)

    def _open(self) -> sqlite3.Connection:
        return open_database(self.path)

    @staticmethod
    def _rag_document_key(
        document_id: str,
        *,
        bot_id: str,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "",
    ) -> str:
        return _rag_document_key(
            document_id,
            bot_id=bot_id,
            issuer=issuer,
            tenant_id=tenant_id,
            owner_subject=owner_subject,
        )

    @staticmethod
    def _scope(
        issuer: str | None = None,
        tenant_id: str | None = None,
        owner_subject: str | None = None,
    ) -> tuple[str, str, str]:
        return (
            str(issuer or ""),
            str(tenant_id or ""),
            str(owner_subject or ""),
        )

    @staticmethod
    def session_id(
        bot_id: str,
        *,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "",
    ) -> str:
        identity = "\0".join(
            (str(bot_id), str(issuer), str(tenant_id), str(owner_subject))
        )
        return hashlib.sha256(identity.encode("utf-8")).hexdigest()

    @staticmethod
    def _encode(value: Any) -> str:
        return json.dumps(
            value,
            ensure_ascii=False,
            separators=(",", ":"),
            default=str,
        )

    @staticmethod
    def _decode_message(row: sqlite3.Row) -> dict[str, Any]:
        message = {
            "id": str(row["message_id"]),
            "role": str(row["role"]),
            "content": str(row["content"]),
            "timestamp": str(row["created_at"]),
        }
        metadata = _json_load_object(row["metadata_json"])
        message["metadata"] = metadata
        return message

    @staticmethod
    def _decode_document(
        row: sqlite3.Row,
        *,
        chunks_count: int | None = None,
    ) -> dict[str, Any]:
        metadata = _json_load_object(row["metadata_json"])
        document = dict(metadata)
        status_str = str(row["status"] or "").upper()
        if status_str == "INDEXING":
            index_status = "indexing"
        elif status_str == "FAILED":
            index_status = "failed"
        else:
            index_status = "ready"
        document["id"] = str(row["document_id"])
        document["name"] = str(row["name"])
        document["enabled"] = status_str == "ENABLED"
        document["index_status"] = index_status
        document["error_message"] = str(metadata.get("error_message") or "")
        document["version"] = int(row["version"] or 1)
        document["created_at"] = str(row["created_at"])
        document["updated_at"] = str(row["updated_at"])
        if row["blob_uri"]:
            document["blob_uri"] = str(row["blob_uri"])
        if chunks_count is not None:
            document["chunks_count"] = int(chunks_count)
        return document

    @staticmethod
    def _decode_chunk(row: sqlite3.Row) -> dict[str, Any]:
        metadata = _json_load_object(row["metadata_json"])
        tokens = metadata.get("tokens")
        if not isinstance(tokens, list):
            tokens = []
        content = str(row["content"])
        title = str(metadata.get("title") or row["name"])
        return {
            "chunk_id": str(
                metadata.get("chunk_id")
                or f"{row['document_id']}_c{row['chunk_index']}"
            ),
            "doc_id": str(row["document_id"]),
            "doc_name": str(metadata.get("doc_name") or row["name"]),
            "index": int(row["chunk_index"]),
            "title": title,
            "content": content,
            "tokens": tokens,
            "token_count": int(metadata.get("token_count") or len(tokens)),
        }

    @staticmethod
    def _decode_guideline(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": str(row["guideline_id"]),
            "instruction": str(row["instruction"]),
            "reason": str(row["reason"] or ""),
            "created_at": str(row["created_at"]),
        }

    def list_guidelines(
        self,
        bot_id: str,
        *,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "",
    ) -> list[dict[str, Any]]:
        connection = self._open()
        try:
            rows = connection.execute(
                """
                SELECT guideline_id, instruction, reason, created_at
                FROM bot_guidelines
                WHERE bot_id = ? AND issuer = ? AND tenant_id = ?
                  AND owner_subject = ?
                ORDER BY created_at ASC, guideline_id ASC
                """,
                (str(bot_id), issuer, tenant_id, owner_subject),
            ).fetchall()
            return self._decode_guidelines(rows)
        finally:
            connection.close()

    @classmethod
    def _decode_guidelines(cls, rows: list[sqlite3.Row]) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        seen: set[str] = set()
        for row in rows:
            instruction_key = _normalize_guideline_instruction(row["instruction"])
            if instruction_key in seen:
                continue
            seen.add(instruction_key)
            result.append(cls._decode_guideline(row))
        return result

    def insert_guideline(
        self,
        *,
        bot_id: str,
        guideline: Mapping[str, Any],
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "",
        max_scope_items: int | None = None,
    ) -> bool:
        guideline_id = str(guideline.get("id") or "").strip()
        instruction = str(guideline.get("instruction") or "").strip()
        if not guideline_id or not instruction:
            raise ValueError("准则 ID 和 instruction 不能为空")
        created_at = str(
            guideline.get("created_at")
            or datetime.now(timezone.utc).isoformat()
        )
        connection = self._open()
        try:
            connection.execute("BEGIN IMMEDIATE")
            existing_rows = connection.execute(
                """
                SELECT guideline_id, instruction
                FROM bot_guidelines
                WHERE bot_id = ? AND issuer = ? AND tenant_id = ?
                  AND owner_subject = ?
                ORDER BY created_at ASC, guideline_id ASC
                """,
                (str(bot_id), issuer, tenant_id, owner_subject),
            ).fetchall()
            instruction_key = _normalize_guideline_instruction(instruction)
            unique_keys: set[str] = set()
            duplicate_ids: list[str] = []
            for row in existing_rows:
                row_key = _normalize_guideline_instruction(row["instruction"])
                if row_key in unique_keys:
                    duplicate_ids.append(str(row["guideline_id"]))
                    continue
                unique_keys.add(row_key)
            if duplicate_ids:
                placeholders = ", ".join("?" for _ in duplicate_ids)
                connection.execute(
                    f"""
                    DELETE FROM bot_guidelines
                    WHERE bot_id = ? AND issuer = ? AND tenant_id = ?
                      AND owner_subject = ? AND guideline_id IN ({placeholders})
                    """,
                    (
                        str(bot_id),
                        issuer,
                        tenant_id,
                        owner_subject,
                        *duplicate_ids,
                    ),
                )
            if instruction_key in unique_keys:
                connection.commit()
                return False
            if max_scope_items is not None and len(unique_keys) >= max_scope_items:
                raise MetadataQuotaExceeded("元数据作用域配额已达到上限")
            cursor = connection.execute(
                """
                INSERT OR IGNORE INTO bot_guidelines (
                    bot_id, issuer, tenant_id, owner_subject, guideline_id,
                    instruction, reason, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(bot_id),
                    issuer,
                    tenant_id,
                    owner_subject,
                    guideline_id,
                    instruction,
                    str(guideline.get("reason") or "").strip(),
                    created_at,
                    created_at,
                ),
            )
            connection.commit()
            return cursor.rowcount > 0
        except Exception:
            with _safe_rollback(connection):
                pass
            raise
        finally:
            connection.close()

    def delete_guideline(
        self,
        bot_id: str,
        guideline_id: str,
        *,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "",
    ) -> bool:
        connection = self._open()
        try:
            cursor = connection.execute(
                """
                DELETE FROM bot_guidelines
                WHERE bot_id = ? AND issuer = ? AND tenant_id = ?
                  AND owner_subject = ? AND guideline_id = ?
                """,
                (
                    str(bot_id),
                    issuer,
                    tenant_id,
                    owner_subject,
                    str(guideline_id),
                ),
            )
            connection.commit()
            return cursor.rowcount > 0
        finally:
            connection.close()

    def update_guideline(
        self,
        bot_id: str,
        guideline_id: str,
        instruction: str,
        reason: str,
        *,
        expected_instruction: str | None = None,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "",
    ) -> bool:
        connection = self._open()
        try:
            connection.execute("BEGIN IMMEDIATE")
            current = connection.execute(
                """
                SELECT instruction, created_at
                FROM bot_guidelines
                WHERE bot_id = ? AND issuer = ? AND tenant_id = ?
                  AND owner_subject = ? AND guideline_id = ?
                """,
                (
                    str(bot_id),
                    issuer,
                    tenant_id,
                    owner_subject,
                    str(guideline_id),
                ),
            ).fetchone()
            if current is None:
                connection.commit()
                return False
            if (
                expected_instruction is not None
                and str(current["instruction"]) != expected_instruction
            ):
                raise ValueError("行为准则已变更，请重新读取后替换")
            target_key = _normalize_guideline_instruction(instruction)
            siblings = connection.execute(
                """
                SELECT instruction
                FROM bot_guidelines
                WHERE bot_id = ? AND issuer = ? AND tenant_id = ?
                  AND owner_subject = ? AND guideline_id <> ?
                """,
                (
                    str(bot_id),
                    issuer,
                    tenant_id,
                    owner_subject,
                    str(guideline_id),
                ),
            ).fetchall()
            if any(
                _normalize_guideline_instruction(row["instruction"]) == target_key
                for row in siblings
            ):
                raise ValueError("当前作用域已存在相同的行为准则")
            cursor = connection.execute(
                """
                UPDATE bot_guidelines
                SET instruction = ?, reason = ?, updated_at = ?
                WHERE bot_id = ? AND issuer = ? AND tenant_id = ?
                  AND owner_subject = ? AND guideline_id = ?
                """,
                (
                    instruction,
                    reason,
                    datetime.now(timezone.utc).isoformat(),
                    str(bot_id),
                    issuer,
                    tenant_id,
                    owner_subject,
                    str(guideline_id),
                ),
            )
            connection.commit()
            return cursor.rowcount > 0
        except Exception:
            with _safe_rollback(connection):
                pass
            raise
        finally:
            connection.close()

    # ------------------------------------------------------------------
    # BOT definitions
    # ------------------------------------------------------------------
    def get_bot(self, bot_id: str) -> dict[str, Any] | None:
        connection = self._open()
        try:
            row = connection.execute(
                "SELECT * FROM bots WHERE bot_id = ?",
                (str(bot_id),),
            ).fetchone()
            if row is None:
                return None
            definition = _json_load_object(row["definition_json"])
            definition["id"] = str(row["bot_id"])
            definition["visibility"] = str(row["visibility"])
            definition["owner_id"] = row["owner_subject"] or None
            definition["issuer"] = str(row["issuer"] or "")
            definition["tenant_id"] = str(row["tenant_id"] or "")
            definition["created_at"] = str(row["created_at"])
            definition["updated_at"] = str(row["updated_at"])
            guideline_owner = "" if row["visibility"] != "public" and row["owner_subject"] == "local" and not row["issuer"] and not row["tenant_id"] else str(row["owner_subject"] or "")
            guideline_rows = connection.execute(
                """
                SELECT guideline_id, instruction, reason, created_at
                FROM bot_guidelines
                WHERE bot_id = ? AND issuer = ? AND tenant_id = ?
                  AND owner_subject = ?
                ORDER BY created_at ASC, guideline_id ASC
                """,
                (
                    str(row["bot_id"]),
                    str(row["issuer"] or ""),
                    str(row["tenant_id"] or ""),
                    guideline_owner,
                ),
            ).fetchall()
            definition["learned_guidelines"] = self._decode_guidelines(guideline_rows)
            return definition
        finally:
            connection.close()

    def list_bots(self) -> list[dict[str, Any]]:
        connection = self._open()
        try:
            rows = connection.execute(
                "SELECT * FROM bots ORDER BY updated_at DESC, bot_id ASC"
            ).fetchall()
            if not rows:
                return []
            bot_ids = sorted({str(row["bot_id"]) for row in rows})
            placeholders = ", ".join("?" for _ in bot_ids)
            guideline_map: dict[tuple[str, str, str, str], list[sqlite3.Row]] = {}
            all_guideline_rows = connection.execute(
                f"""
                SELECT bot_id, issuer, tenant_id, owner_subject,
                       guideline_id, instruction, reason, created_at
                FROM bot_guidelines
                WHERE bot_id IN ({placeholders})
                ORDER BY created_at ASC, guideline_id ASC
                """,
                tuple(bot_ids),
            ).fetchall()
            for g_row in all_guideline_rows:
                g_key = (
                    str(g_row["bot_id"]),
                    str(g_row["issuer"] or ""),
                    str(g_row["tenant_id"] or ""),
                    str(g_row["owner_subject"] or ""),
                )
                guideline_map.setdefault(g_key, []).append(g_row)

            result: list[dict[str, Any]] = []
            for row in rows:
                definition = _json_load_object(row["definition_json"])
                definition["id"] = str(row["bot_id"])
                definition["visibility"] = str(row["visibility"])
                definition["owner_id"] = row["owner_subject"] or None
                definition["issuer"] = str(row["issuer"] or "")
                definition["tenant_id"] = str(row["tenant_id"] or "")
                definition["created_at"] = str(row["created_at"])
                definition["updated_at"] = str(row["updated_at"])
                guideline_owner = (
                    ""
                    if row["visibility"] != "public"
                    and row["owner_subject"] == "local"
                    and not row["issuer"]
                    and not row["tenant_id"]
                    else str(row["owner_subject"] or "")
                )
                g_rows = guideline_map.get(
                    (
                        str(row["bot_id"]),
                        str(row["issuer"] or ""),
                        str(row["tenant_id"] or ""),
                        guideline_owner,
                    ),
                    [],
                )
                definition["learned_guidelines"] = self._decode_guidelines(g_rows)
                result.append(definition)
            return result
        finally:
            connection.close()

    def increment_bot_stats(self, bot_id: str, metrics: Mapping[str, Any]) -> None:
        """Atomically update counters without rewriting a stale BOT definition."""
        connection = self._open()
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT definition_json FROM bots WHERE bot_id = ?",
                (str(bot_id),),
            ).fetchone()
            if row is not None:
                definition = _json_load_object(row["definition_json"])
                stats = definition.get("stats")
                if not isinstance(stats, dict):
                    stats = {}
                stats["total_runs"] = int(stats.get("total_runs") or 0) + 1
                stats["total_tokens"] = int(stats.get("total_tokens") or 0) + max(
                    0, int(metrics.get("total_tokens", 0))
                )
                stats["total_code_executions"] = int(
                    stats.get("total_code_executions") or 0
                ) + max(0, int(metrics.get("code_executions", 0)))
                stats["total_duration_seconds"] = round(
                    float(stats.get("total_duration_seconds") or 0.0)
                    + max(0.0, float(metrics.get("elapsed_seconds", 0.0))),
                    2,
                )
                definition["stats"] = stats
                connection.execute(
                    "UPDATE bots SET definition_json = ?, updated_at = ? WHERE bot_id = ?",
                    (
                        self._encode(definition),
                        datetime.now(timezone.utc).isoformat(),
                        str(bot_id),
                    ),
                )
            connection.commit()
        except Exception:
            with _safe_rollback(connection):
                pass
            raise
        finally:
            connection.close()

    def upsert_bot(self, record: Mapping[str, Any]) -> None:
        now = str(record.get("updated_at") or datetime.now(timezone.utc).isoformat())
        created = str(record.get("created_at") or now)
        definition = dict(_strip_bot_definition_secrets(record.get("definition") or {}))
        # Guidelines are a child table so independent processes can append or
        # remove one row without replacing the complete BOT definition.
        definition.pop("learned_guidelines", None)
        owner_subject = record.get("owner_subject")
        connection = self._open()
        try:
            connection.execute(
                """
                INSERT INTO bots (
                    bot_id, issuer, tenant_id, owner_subject, visibility,
                    definition_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(bot_id) DO UPDATE SET
                    issuer = excluded.issuer,
                    tenant_id = excluded.tenant_id,
                    owner_subject = excluded.owner_subject,
                    visibility = excluded.visibility,
                    definition_json = excluded.definition_json,
                    updated_at = excluded.updated_at
                """,
                (
                    str(record["bot_id"]),
                    str(record.get("issuer") or ""),
                    str(record.get("tenant_id") or ""),
                    owner_subject,
                    str(record.get("visibility") or "private"),
                    self._encode(definition),
                    created,
                    now,
                ),
            )
            connection.commit()
        finally:
            connection.close()

    def insert_bot(
        self,
        record: Mapping[str, Any],
        *,
        max_scope_items: int | None = None,
    ) -> bool:
        """Insert a new BOT without allowing a concurrent creator to overwrite it."""
        now = str(record.get("updated_at") or datetime.now(timezone.utc).isoformat())
        created = str(record.get("created_at") or now)
        definition = dict(_strip_bot_definition_secrets(record.get("definition") or {}))
        definition.pop("learned_guidelines", None)
        owner_subject = record.get("owner_subject")
        connection = self._open()
        try:
            connection.execute("BEGIN IMMEDIATE")
            if max_scope_items is not None:
                scope_owner = str(owner_subject or "")
                count = connection.execute(
                    """
                    SELECT COUNT(*)
                    FROM bots
                    WHERE issuer = ? AND tenant_id = ?
                      AND COALESCE(owner_subject, '') = ?
                      AND visibility <> 'public'
                      AND bot_id <> ?
                    """,
                    (
                        str(record.get("issuer") or ""),
                        str(record.get("tenant_id") or ""),
                        scope_owner,
                        str(record["bot_id"]),
                    ),
                ).fetchone()[0]
                if int(count) >= max_scope_items:
                    raise MetadataQuotaExceeded("BOT 作用域配额已达到上限")
            cursor = connection.execute(
                """
                INSERT OR IGNORE INTO bots (
                    bot_id, issuer, tenant_id, owner_subject, visibility,
                    definition_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(record["bot_id"]),
                    str(record.get("issuer") or ""),
                    str(record.get("tenant_id") or ""),
                    owner_subject,
                    str(record.get("visibility") or "private"),
                    self._encode(definition),
                    created,
                    now,
                ),
            )
            connection.commit()
            return cursor.rowcount > 0
        except Exception:
            with _safe_rollback(connection):
                pass
            raise
        finally:
            connection.close()

    def delete_bot(self, bot_id: str) -> bool:
        connection = self._open()
        try:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                "DELETE FROM bots WHERE bot_id = ?",
                (str(bot_id),),
            )
            connection.commit()
            return cursor.rowcount > 0
        except Exception:
            with _safe_rollback(connection):
                pass
            raise
        finally:
            connection.close()

    # ------------------------------------------------------------------
    # Long-term memory and running summaries
    # ------------------------------------------------------------------
    def list_memories(
        self,
        bot_id: str,
        *,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "",
    ) -> list[dict[str, Any]]:
        connection = self._open()
        try:
            rows = connection.execute(
                """
                SELECT memory_key, content, metadata_json, created_at, updated_at
                FROM bot_memories
                WHERE bot_id = ? AND issuer = ? AND tenant_id = ?
                  AND owner_subject = ?
                ORDER BY updated_at DESC, memory_key ASC
                """,
                (str(bot_id), issuer, tenant_id, owner_subject),
            ).fetchall()
            result: list[dict[str, Any]] = []
            for row in rows:
                metadata = _json_load_object(row["metadata_json"])
                if metadata.get("_deleted") is True:
                    continue
                metadata["key"] = str(row["memory_key"])
                metadata["content"] = str(row["content"])
                metadata["created_at"] = str(row["created_at"])
                metadata["updated_at"] = str(row["updated_at"])
                result.append(metadata)
            return result
        finally:
            connection.close()

    def has_memory_scope(
        self,
        bot_id: str,
        *,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "",
    ) -> bool:
        """Return whether SQLite has ever owned this scope.

        A deleted memory is represented by a tombstone.  Callers need this
        distinction so an old JSON snapshot is not imported again merely
        because the visible memory list is empty.
        """
        connection = self._open()
        try:
            row = connection.execute(
                """
                SELECT 1
                FROM bot_memories
                WHERE bot_id = ? AND issuer = ? AND tenant_id = ?
                  AND owner_subject = ?
                LIMIT 1
                """,
                (str(bot_id), issuer, tenant_id, owner_subject),
            ).fetchone()
            return row is not None
        finally:
            connection.close()

    def upsert_memory(
        self,
        *,
        bot_id: str,
        memory: Mapping[str, Any],
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "",
        max_scope_items: int | None = None,
    ) -> None:
        now = str(
            memory.get("updated_at")
            or memory.get("created_at")
            or datetime.now(timezone.utc).isoformat()
        )
        key = str(memory.get("key") or memory.get("name") or "")
        if not key:
            raise ValueError("memory key cannot be empty")
        content = str(memory.get("content") or "")
        connection = self._open()
        try:
            connection.execute("BEGIN IMMEDIATE")
            if max_scope_items is not None:
                existing_rows = connection.execute(
                    """
                    SELECT memory_key, metadata_json
                    FROM bot_memories
                    WHERE bot_id = ? AND issuer = ? AND tenant_id = ?
                      AND owner_subject = ?
                    """,
                    (str(bot_id), issuer, tenant_id, owner_subject),
                ).fetchall()
                active_keys = {
                    str(row["memory_key"])
                    for row in existing_rows
                    if not _json_load_object(row["metadata_json"]).get("_deleted")
                }
                if key not in active_keys and len(active_keys) >= max_scope_items:
                    raise MetadataQuotaExceeded("记忆作用域配额已达到上限")
            connection.execute(
                """
                INSERT INTO bot_memories (
                    bot_id, issuer, tenant_id, owner_subject, memory_key,
                    content, metadata_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(bot_id, issuer, tenant_id, owner_subject, memory_key)
                DO UPDATE SET
                    content = excluded.content,
                    metadata_json = excluded.metadata_json,
                    updated_at = excluded.updated_at
                """,
                (
                    str(bot_id),
                    issuer,
                    tenant_id,
                    owner_subject,
                    key,
                    content,
                    self._encode(dict(memory)),
                    str(memory.get("created_at") or now),
                    now,
                ),
            )
            connection.commit()
        except Exception:
            with _safe_rollback(connection):
                pass
            raise
        finally:
            connection.close()

    def delete_memory(
        self,
        bot_id: str,
        key: str,
        *,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "",
    ) -> bool:
        connection = self._open()
        try:
            now = datetime.now(timezone.utc).isoformat()
            cursor = connection.execute(
                """
                UPDATE bot_memories
                SET content = '', metadata_json = ?, updated_at = ?
                WHERE bot_id = ? AND issuer = ? AND tenant_id = ?
                  AND owner_subject = ? AND memory_key = ?
                """,
                (
                    self._encode({"_deleted": True, "key": str(key)}),
                    now,
                    str(bot_id),
                    issuer,
                    tenant_id,
                    owner_subject,
                    str(key),
                ),
            )
            connection.commit()
            return cursor.rowcount > 0
        finally:
            connection.close()

    def get_summary(
        self,
        bot_id: str,
        *,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "",
    ) -> dict[str, Any] | None:
        connection = self._open()
        try:
            row = connection.execute(
                """
                SELECT summary_json
                FROM bot_session_summaries
                WHERE bot_id = ? AND issuer = ? AND tenant_id = ?
                  AND owner_subject = ?
                """,
                (str(bot_id), issuer, tenant_id, owner_subject),
            ).fetchone()
            if row is None:
                return None
            return _json_load_object(row["summary_json"])
        finally:
            connection.close()

    def upsert_summary(
        self,
        *,
        bot_id: str,
        summary: Mapping[str, Any],
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "",
    ) -> None:
        now = str(
            summary.get("updated_at")
            or datetime.now(timezone.utc).isoformat()
        )
        connection = self._open()
        try:
            connection.execute(
                """
                INSERT INTO bot_session_summaries (
                    bot_id, issuer, tenant_id, owner_subject,
                    summary_json, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(bot_id, issuer, tenant_id, owner_subject)
                DO UPDATE SET
                    summary_json = excluded.summary_json,
                    updated_at = excluded.updated_at
                """,
                (
                    str(bot_id),
                    issuer,
                    tenant_id,
                    owner_subject,
                    self._encode(dict(summary)),
                    now,
                ),
            )
            connection.commit()
        finally:
            connection.close()

    def clear_summary(
        self,
        bot_id: str,
        *,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "",
    ) -> None:
        # Keep an explicit cleared row so an empty summary is distinguishable
        # from a summary that has never been created.
        self.upsert_summary(
            bot_id=bot_id,
            summary={"summary": "", "_cleared": True},
            issuer=issuer,
            tenant_id=tenant_id,
            owner_subject=owner_subject,
        )

    # ------------------------------------------------------------------
    # Skill metadata; source code stays in the Blob/file layer.
    # ------------------------------------------------------------------
    def list_script_skills(
        self,
        bot_id: str,
        *,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "",
    ) -> list[dict[str, Any]]:
        connection = self._open()
        try:
            rows = connection.execute(
                """
                SELECT *
                FROM bot_script_skills
                WHERE bot_id = ? AND issuer = ? AND tenant_id = ?
                  AND owner_subject = ?
                ORDER BY name ASC
                """,
                (str(bot_id), issuer, tenant_id, owner_subject),
            ).fetchall()
            result: list[dict[str, Any]] = []
            for row in rows:
                metadata = _json_load_object(row["definition_json"])
                metadata.update(
                    {
                        "name": str(row["name"]),
                        "version": row["version"] or "",
                        "code_uri": row["code_uri"],
                        "code_sha256": row["code_sha256"],
                        "created_at": str(row["created_at"]),
                        "updated_at": str(row["updated_at"]),
                    }
                )
                result.append(metadata)
            return result
        finally:
            connection.close()

    def get_script_skill(
        self,
        bot_id: str,
        name: str,
        *,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "",
    ) -> dict[str, Any] | None:
        connection = self._open()
        try:
            row = connection.execute(
                """
                SELECT *
                FROM bot_script_skills
                WHERE bot_id = ? AND issuer = ? AND tenant_id = ?
                  AND owner_subject = ? AND name = ?
                """,
                (str(bot_id), issuer, tenant_id, owner_subject, str(name)),
            ).fetchone()
            if row is None:
                return None
            metadata = _json_load_object(row["definition_json"])
            metadata.update(
                {
                    "name": str(row["name"]),
                    "version": row["version"] or "",
                    "code_uri": row["code_uri"],
                    "code_sha256": row["code_sha256"],
                    "created_at": str(row["created_at"]),
                    "updated_at": str(row["updated_at"]),
                }
            )
            return metadata
        finally:
            connection.close()

    def upsert_script_skill(
        self,
        *,
        bot_id: str,
        skill: Mapping[str, Any],
        code_uri: str | None,
        code_sha256: str | None,
        expected_revision: int | None = None,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "",
    ) -> int:
        name = str(skill.get("name") or "")
        if not name:
            raise ValueError("skill name cannot be empty")
        now = str(
            skill.get("updated_at")
            or skill.get("created_at")
            or datetime.now(timezone.utc).isoformat()
        )
        skill_id = hashlib.sha256(
            f"{bot_id}\0{issuer}\0{tenant_id}\0{owner_subject}\0{name}".encode(
                "utf-8"
            )
        ).hexdigest()
        connection = self._open()
        try:
            connection.execute("BEGIN IMMEDIATE")
            identity = (str(bot_id), issuer, tenant_id, owner_subject, name)
            previous = connection.execute(
                "SELECT * FROM bot_script_skills WHERE bot_id=? AND issuer=? AND tenant_id=? AND owner_subject=? AND name=?",
                identity,
            ).fetchone()
            revision = int(_json_load_object(previous["definition_json"]).get("revision") or 1) if previous else 0
            if expected_revision is not None and revision != expected_revision:
                from core.extensions.store import ExtensionConflict
                raise ExtensionConflict("技能已变更，请重新载入后保存")
            if previous:
                next_revision = revision + 1
            else:
                floor = connection.execute(
                    "SELECT revision FROM bot_script_skill_revision_floors WHERE bot_id=? AND issuer=? AND tenant_id=? AND owner_subject=? AND name=?",
                    identity,
                ).fetchone()
                next_revision = (int(floor[0]) if floor else 0) + 1
            retained = int(connection.execute(
                "SELECT COUNT(*) FROM bot_script_skill_versions WHERE bot_id=? AND issuer=? AND tenant_id=? AND owner_subject=? AND name=?",
                identity,
            ).fetchone()[0])
            if retained >= 100:
                raise ValueError("每个脚本技能最多保留 100 个版本，请先归档")
            if previous:
                connection.execute(
                    "INSERT OR IGNORE INTO bot_script_skill_versions(bot_id,issuer,tenant_id,owner_subject,name,revision,"
                    "definition_json,code_uri,code_sha256,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (*identity, revision, previous["definition_json"], previous["code_uri"], previous["code_sha256"], previous["updated_at"]),
                )
            definition = {**dict(skill), "revision": next_revision}
            connection.execute(
                """
                INSERT INTO bot_script_skills (
                    skill_id, bot_id, issuer, tenant_id, owner_subject,
                    name, version, definition_json, code_uri, code_sha256,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(bot_id, issuer, tenant_id, owner_subject, name)
                DO UPDATE SET
                    version = excluded.version,
                    definition_json = excluded.definition_json,
                    code_uri = excluded.code_uri,
                    code_sha256 = excluded.code_sha256,
                    updated_at = excluded.updated_at
                """,
                (
                    skill_id,
                    str(bot_id),
                    issuer,
                    tenant_id,
                    owner_subject,
                    name,
                    str(skill.get("version") or ""),
                    self._encode(definition),
                    code_uri,
                    code_sha256,
                    str(skill.get("created_at") or now),
                    now,
                ),
            )
            connection.execute(
                "INSERT INTO bot_script_skill_versions(bot_id,issuer,tenant_id,owner_subject,name,revision,"
                "definition_json,code_uri,code_sha256,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (*identity, next_revision, self._encode(definition), code_uri, code_sha256, now),
            )
            connection.commit()
            return next_revision
        finally:
            connection.close()

    def list_script_skill_versions(self, bot_id: str, name: str, *, issuer: str = "", tenant_id: str = "", owner_subject: str = "") -> list[dict[str, Any]]:
        connection = self._open()
        try:
            rows = connection.execute(
                "SELECT * FROM bot_script_skill_versions WHERE bot_id=? AND issuer=? AND tenant_id=? AND owner_subject=? AND name=? ORDER BY revision DESC",
                (str(bot_id), issuer, tenant_id, owner_subject, name),
            ).fetchall()
            if not rows:
                # Pre-versioning scripts already have a current immutable
                # source. Expose that baseline without mutating on a GET.
                row = connection.execute(
                    "SELECT * FROM bot_script_skills WHERE bot_id=? AND issuer=? AND tenant_id=? AND owner_subject=? AND name=?",
                    (str(bot_id), issuer, tenant_id, owner_subject, name),
                ).fetchone()
                if row is not None:
                    definition = _json_load_object(row["definition_json"])
                    return [{**definition, "code_uri": row["code_uri"], "code_sha256": row["code_sha256"],
                             "revision": int(definition.get("revision") or 1)}]
            return [{**_json_load_object(row["definition_json"]), "code_uri": row["code_uri"], "code_sha256": row["code_sha256"], "revision": row["revision"]} for row in rows]
        finally:
            connection.close()

    def archive_script_skill_version(self, bot_id: str, name: str, revision: int, *,
                              issuer: str = "", tenant_id: str = "", owner_subject: str = "") -> str | None:
        connection = self._open()
        identity = (str(bot_id), issuer, tenant_id, owner_subject, name)
        try:
            connection.execute("BEGIN IMMEDIATE")
            current = connection.execute(
                "SELECT definition_json FROM bot_script_skills WHERE bot_id=? AND issuer=? AND tenant_id=? AND owner_subject=? AND name=?",
                identity,
            ).fetchone()
            if current is None:
                raise ValueError("技能不存在")
            if int(_json_load_object(current[0]).get("revision") or 1) == revision:
                raise ValueError("不能归档当前技能版本")
            row = connection.execute(
                "SELECT code_sha256 FROM bot_script_skill_versions WHERE bot_id=? AND issuer=? AND tenant_id=? AND owner_subject=? AND name=? AND revision=?",
                (*identity, revision),
            ).fetchone()
            if row is None:
                raise ValueError("技能历史版本不存在")
            connection.execute(
                "DELETE FROM bot_script_skill_versions WHERE bot_id=? AND issuer=? AND tenant_id=? AND owner_subject=? AND name=? AND revision=?",
                (*identity, revision),
            )
            connection.commit()
            return row[0]
        finally:
            connection.close()

    def delete_script_skill(
        self,
        bot_id: str,
        name: str,
        *,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "",
    ) -> bool:
        connection = self._open()
        identity = (str(bot_id), issuer, tenant_id, owner_subject, str(name))
        try:
            connection.execute("BEGIN IMMEDIATE")
            current = connection.execute(
                "SELECT definition_json FROM bot_script_skills WHERE bot_id=? AND issuer=? AND tenant_id=? AND owner_subject=? AND name=?",
                identity,
            ).fetchone()
            if current is not None:
                retained = connection.execute(
                    "SELECT COALESCE(MAX(revision), 0) FROM bot_script_skill_versions WHERE bot_id=? AND issuer=? AND tenant_id=? AND owner_subject=? AND name=?",
                    identity,
                ).fetchone()[0]
                latest = max(int(_json_load_object(current[0]).get("revision") or 1), int(retained or 0))
                connection.execute(
                    "INSERT INTO bot_script_skill_revision_floors(bot_id,issuer,tenant_id,owner_subject,name,revision) "
                    "VALUES(?,?,?,?,?,?) ON CONFLICT(bot_id,issuer,tenant_id,owner_subject,name) "
                    "DO UPDATE SET revision=MAX(revision, excluded.revision)",
                    (*identity, latest),
                )
            cursor = connection.execute(
                """
                DELETE FROM bot_script_skills
                WHERE bot_id = ? AND issuer = ? AND tenant_id = ?
                  AND owner_subject = ? AND name = ?
                """,
                (str(bot_id), issuer, tenant_id, owner_subject, str(name)),
            )
            connection.execute(
                "DELETE FROM bot_script_skill_versions WHERE bot_id=? AND issuer=? AND tenant_id=? AND owner_subject=? AND name=?",
                (str(bot_id), issuer, tenant_id, owner_subject, str(name)),
            )
            connection.commit()
            return cursor.rowcount > 0
        finally:
            connection.close()

    # ------------------------------------------------------------------
    # Conversation history
    # ------------------------------------------------------------------
    def _ensure_session(
        self,
        connection: sqlite3.Connection,
        *,
        session_id: str,
        bot_id: str,
        issuer: str,
        tenant_id: str,
        owner_subject: str,
        now: str,
    ) -> None:
        connection.execute(
            """
            INSERT INTO conversation_sessions (
                session_id, bot_id, issuer, tenant_id, owner_subject,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(session_id) DO UPDATE SET updated_at = excluded.updated_at
            """,
            (
                session_id,
                str(bot_id),
                issuer,
                tenant_id,
                owner_subject,
                now,
                now,
            ),
        )

    def append_message(
        self,
        *,
        bot_id: str,
        message: Mapping[str, Any],
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "",
    ) -> int:
        session_id = self.session_id(
            bot_id,
            issuer=issuer,
            tenant_id=tenant_id,
            owner_subject=owner_subject,
        )
        now = str(message.get("timestamp") or datetime.now(timezone.utc).isoformat())
        message_id = str(message.get("id") or uuid.uuid4().hex)
        metadata = dict(message.get("metadata") or {})
        metadata.update(
            {
                key: value
                for key, value in message.items()
                if key not in {"id", "role", "content", "timestamp", "metadata"}
            }
        )
        connection = self._open()
        try:
            connection.execute("BEGIN IMMEDIATE")
            self._ensure_session(
                connection,
                session_id=session_id,
                bot_id=bot_id,
                issuer=issuer,
                tenant_id=tenant_id,
                owner_subject=owner_subject,
                now=now,
            )
            row = connection.execute(
                """
                SELECT COALESCE(MAX(sequence), -1) + 1
                FROM conversation_messages
                WHERE session_id = ?
                """,
                (session_id,),
            ).fetchone()
            sequence = int(row[0])
            connection.execute(
                """
                INSERT INTO conversation_messages (
                    message_id, session_id, sequence, role, content,
                    metadata_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    message_id,
                    session_id,
                    sequence,
                    str(message.get("role") or "assistant"),
                    str(message.get("content") or ""),
                    self._encode(metadata),
                    now,
                ),
            )
            connection.commit()
            return sequence
        except Exception:
            with _safe_rollback(connection):
                pass
            raise
        finally:
            connection.close()

    def replace_conversation(
        self,
        *,
        session_id: str,
        bot_id: str,
        messages: list[Mapping[str, Any]],
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "",
    ) -> None:
        now = datetime.now(timezone.utc).isoformat()
        connection = self._open()
        try:
            connection.execute("BEGIN IMMEDIATE")
            self._ensure_session(
                connection,
                session_id=session_id,
                bot_id=bot_id,
                issuer=issuer,
                tenant_id=tenant_id,
                owner_subject=owner_subject,
                now=now,
            )
            connection.execute(
                "DELETE FROM conversation_messages WHERE session_id = ?",
                (session_id,),
            )
            for sequence, message in enumerate(messages):
                message_id = str(
                    message.get("id")
                    or hashlib.sha256(
                        f"{session_id}:{sequence}".encode("utf-8")
                    ).hexdigest()[:32]
                )
                created_at = str(message.get("timestamp") or now)
                metadata = dict(message.get("metadata") or {})
                metadata.update(
                    {
                        key: value
                        for key, value in message.items()
                        if key not in {"id", "role", "content", "timestamp", "metadata"}
                    }
                )
                connection.execute(
                    """
                    INSERT INTO conversation_messages (
                        message_id, session_id, sequence, role, content,
                        metadata_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        message_id,
                        session_id,
                        sequence,
                        str(message.get("role") or "assistant"),
                        str(message.get("content") or ""),
                        self._encode(metadata),
                        created_at,
                    ),
                )
            connection.commit()
        except Exception:
            with _safe_rollback(connection):
                pass
            raise
        finally:
            connection.close()

    def read_conversation(
        self,
        *,
        bot_id: str,
        limit: int,
        before_id: str | None = None,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "",
    ) -> dict[str, Any]:
        session_id = self.session_id(
            bot_id,
            issuer=issuer,
            tenant_id=tenant_id,
            owner_subject=owner_subject,
        )
        page_limit = max(1, min(int(limit), 5000))
        connection = self._open()
        try:
            session_row = connection.execute(
                """
                SELECT 1
                FROM conversation_sessions
                WHERE session_id = ?
                """,
                (session_id,),
            ).fetchone()
            total_row = connection.execute(
                "SELECT COUNT(*) FROM conversation_messages WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            total = int(total_row[0] if total_row is not None else 0)
            if before_id:
                target = connection.execute(
                    """
                    SELECT sequence FROM conversation_messages
                    WHERE session_id = ? AND message_id = ?
                    """,
                    (session_id, str(before_id)),
                ).fetchone()
                if target is None:
                    return {"history": [], "total": total, "has_more": False}
                rows = connection.execute(
                    """
                    SELECT m.*, s.bot_id, s.issuer, s.tenant_id, s.owner_subject
                    FROM conversation_messages m
                    JOIN conversation_sessions s ON s.session_id = m.session_id
                    WHERE m.session_id = ? AND m.sequence < ?
                    ORDER BY m.sequence DESC
                    LIMIT ?
                    """,
                    (session_id, int(target["sequence"]), page_limit),
                ).fetchall()
            else:
                rows = connection.execute(
                    """
                    SELECT m.*, s.bot_id, s.issuer, s.tenant_id, s.owner_subject
                    FROM conversation_messages m
                    JOIN conversation_sessions s ON s.session_id = m.session_id
                    WHERE m.session_id = ?
                    ORDER BY m.sequence DESC
                    LIMIT ?
                    """,
                    (session_id, page_limit),
                ).fetchall()
            messages = [self._decode_message(row) for row in reversed(rows)]
            has_more = bool(rows and int(rows[-1]["sequence"]) > 0)
            return {
                "history": messages,
                "total": total,
                "has_more": has_more,
                "storage_exists": session_row is not None,
            }
        finally:
            connection.close()

    def pop_last_assistant(
        self,
        *,
        bot_id: str,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "",
    ) -> dict[str, Any] | None:
        session_id = self.session_id(
            bot_id,
            issuer=issuer,
            tenant_id=tenant_id,
            owner_subject=owner_subject,
        )
        connection = self._open()
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT *
                FROM conversation_messages
                WHERE session_id = ?
                ORDER BY sequence DESC
                LIMIT 1
                """,
                (session_id,),
            ).fetchone()
            if row is None or str(row["role"]) != "assistant":
                connection.rollback()
                return None
            connection.execute(
                "DELETE FROM conversation_messages WHERE message_id = ?",
                (str(row["message_id"]),),
            )
            connection.commit()
            return self._decode_message(row)
        except Exception:
            with _safe_rollback(connection):
                pass
            raise
        finally:
            connection.close()

    def get_latest_topic_id(
        self,
        bot_id: str,
        *,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "",
    ) -> tuple[int, str]:
        """Return (total_message_count, latest_topic_id) for the conversation session."""
        session_id = self.session_id(
            bot_id,
            issuer=issuer,
            tenant_id=tenant_id,
            owner_subject=owner_subject,
        )
        connection = self._open()
        try:
            count_row = connection.execute(
                "SELECT COUNT(*) FROM conversation_messages WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            total_count = int(count_row[0] or 0) if count_row is not None else 0
            if total_count == 0:
                return 0, ""
            rows = connection.execute(
                """
                SELECT metadata_json
                FROM conversation_messages
                WHERE session_id = ? AND role = 'system'
                ORDER BY sequence DESC
                """,
                (session_id,),
            ).fetchall()
            for row in rows:
                meta = _json_load_value(row["metadata_json"], default={})
                if isinstance(meta, dict) and meta.get("kind") == "topic_boundary":
                    return total_count, str(meta.get("topic_id") or "")
            return total_count, ""
        finally:
            connection.close()

    def truncate_conversation(
        self,
        *,
        bot_id: str,
        message_id: str,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "",
    ) -> bool:
        session_id = self.session_id(
            bot_id,
            issuer=issuer,
            tenant_id=tenant_id,
            owner_subject=owner_subject,
        )
        connection = self._open()
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT sequence
                FROM conversation_messages
                WHERE session_id = ? AND message_id = ?
                """,
                (session_id, str(message_id)),
            ).fetchone()
            if row is None:
                connection.rollback()
                return False
            connection.execute(
                """
                DELETE FROM conversation_messages
                WHERE session_id = ? AND sequence > ?
                """,
                (session_id, int(row["sequence"])),
            )
            connection.commit()
            return True
        except Exception:
            with _safe_rollback(connection):
                pass
            raise
        finally:
            connection.close()

    def clear_conversation(
        self,
        *,
        bot_id: str,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "",
    ) -> None:
        session_id = self.session_id(
            bot_id,
            issuer=issuer,
            tenant_id=tenant_id,
            owner_subject=owner_subject,
        )
        connection = self._open()
        try:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "DELETE FROM conversation_messages WHERE session_id = ?",
                (session_id,),
            )
            connection.execute(
                """
                UPDATE conversation_sessions
                SET updated_at = ?
                WHERE session_id = ?
                """,
                (datetime.now(timezone.utc).isoformat(), session_id),
            )
            connection.commit()
        except Exception:
            with _safe_rollback(connection):
                pass
            raise
        finally:
            connection.close()

    # ------------------------------------------------------------------
    # File metadata and Blob references
    # ------------------------------------------------------------------
    def reserve_file_slot(
        self,
        *,
        reservation_id: str,
        bot_id: str,
        max_files: int,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "",
    ) -> bool:
        """Atomically reserve one file-count slot across local processes."""
        maximum = max(1, int(max_files))
        now = time.time()
        connection = self._open()
        try:
            connection.execute("BEGIN IMMEDIATE")
            # A crashed upload must not consume capacity forever.
            connection.execute(
                "DELETE FROM bot_file_reservations WHERE created_at < ?",
                (now - 60 * 60,),
            )
            row = connection.execute(
                """
                SELECT
                    (SELECT COUNT(*)
                     FROM bot_files
                     WHERE bot_id = ? AND issuer = ? AND tenant_id = ?
                       AND owner_subject = ? AND deleted_at IS NULL)
                    +
                    (SELECT COUNT(*)
                     FROM bot_file_reservations
                     WHERE bot_id = ? AND issuer = ? AND tenant_id = ?
                       AND owner_subject = ?)
                """,
                (
                    str(bot_id),
                    issuer,
                    tenant_id,
                    owner_subject,
                    str(bot_id),
                    issuer,
                    tenant_id,
                    owner_subject,
                ),
            ).fetchone()
            current = int(row[0] if row is not None else 0)
            if current >= maximum:
                connection.rollback()
                return False
            cursor = connection.execute(
                """
                INSERT OR IGNORE INTO bot_file_reservations (
                    reservation_id, bot_id, issuer, tenant_id,
                    owner_subject, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    str(reservation_id),
                    str(bot_id),
                    issuer,
                    tenant_id,
                    owner_subject,
                    now,
                ),
            )
            connection.commit()
            return cursor.rowcount > 0
        except Exception:
            with _safe_rollback(connection):
                pass
            raise
        finally:
            connection.close()

    def release_file_slot(
        self,
        reservation_id: str,
        *,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "",
    ) -> bool:
        connection = self._open()
        try:
            cursor = connection.execute(
                """
                DELETE FROM bot_file_reservations
                WHERE reservation_id = ? AND issuer = ? AND tenant_id = ?
                  AND owner_subject = ?
                """,
                (str(reservation_id), issuer, tenant_id, owner_subject),
            )
            connection.commit()
            return cursor.rowcount > 0
        finally:
            connection.close()

    def upsert_file(self, record: Mapping[str, Any]) -> None:
        now = str(record.get("created_at") or datetime.now(timezone.utc).isoformat())
        connection = self._open()
        try:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """
                INSERT INTO bot_files (
                    file_id, bot_id, issuer, tenant_id, owner_subject,
                    blob_uri, original_name, stored_name, content_type,
                    size_bytes, sha256, deleted_at, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?)
                ON CONFLICT(file_id) DO UPDATE SET
                    blob_uri = excluded.blob_uri,
                    original_name = excluded.original_name,
                    stored_name = excluded.stored_name,
                    content_type = excluded.content_type,
                    size_bytes = excluded.size_bytes,
                    sha256 = excluded.sha256,
                    deleted_at = NULL
                """,
                (
                    str(record["file_id"]),
                    str(record["bot_id"]),
                    str(record.get("issuer") or ""),
                    str(record.get("tenant_id") or ""),
                    str(record.get("owner_subject") or ""),
                    str(record["blob_uri"]),
                    str(record.get("original_name") or ""),
                    str(record["stored_name"]),
                    record.get("content_type"),
                    int(record.get("size_bytes") or 0),
                    record.get("sha256"),
                    now,
                ),
            )
            connection.execute(
                """
                DELETE FROM bot_file_reservations
                WHERE reservation_id = ? AND issuer = ? AND tenant_id = ?
                  AND owner_subject = ?
                """,
                (
                    str(record["file_id"]),
                    str(record.get("issuer") or ""),
                    str(record.get("tenant_id") or ""),
                    str(record.get("owner_subject") or ""),
                ),
            )
            connection.commit()
        except Exception:
            with _safe_rollback(connection):
                pass
            raise
        finally:
            connection.close()

    def list_files(
        self,
        bot_id: str,
        *,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "",
    ) -> list[dict[str, Any]]:
        connection = self._open()
        try:
            rows = connection.execute(
                """
                SELECT *
                FROM bot_files
                WHERE bot_id = ? AND issuer = ? AND tenant_id = ?
                  AND owner_subject = ? AND deleted_at IS NULL
                ORDER BY created_at DESC, stored_name ASC
                """,
                (str(bot_id), issuer, tenant_id, owner_subject),
            ).fetchall()
            return [dict(row) for row in rows]
        finally:
            connection.close()

    def find_file(
        self,
        bot_id: str,
        filename: str,
        *,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "",
    ) -> dict[str, Any] | None:
        connection = self._open()
        try:
            row = connection.execute(
                """
                SELECT *
                FROM bot_files
                WHERE bot_id = ? AND issuer = ? AND tenant_id = ?
                  AND owner_subject = ? AND deleted_at IS NULL
                  AND stored_name = ?
                ORDER BY created_at DESC
                LIMIT 1
                """,
                (
                    str(bot_id),
                    issuer,
                    tenant_id,
                    owner_subject,
                    str(filename),
                ),
            ).fetchone()
            return dict(row) if row is not None else None
        finally:
            connection.close()

    def delete_file(
        self,
        bot_id: str,
        filename: str,
        *,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "",
    ) -> bool:
        record = self.find_file(bot_id, filename, issuer=issuer, tenant_id=tenant_id, owner_subject=owner_subject)
        if record is None:
            return False
        connection = self._open()
        try:
            cursor = connection.execute(
                """
                DELETE FROM bot_files
                WHERE bot_id = ? AND issuer = ? AND tenant_id = ?
                  AND owner_subject = ? AND file_id = ?
                """,
                (
                    str(bot_id),
                    issuer,
                    tenant_id,
                    owner_subject,
                    record["file_id"],
                ),
            )
            connection.commit()
            return cursor.rowcount > 0
        finally:
            connection.close()

    def delete_files_for_scope(
        self,
        bot_id: str,
        *,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "",
    ) -> int:
        connection = self._open()
        try:
            cursor = connection.execute(
                """
                DELETE FROM bot_files
                WHERE bot_id = ? AND issuer = ? AND tenant_id = ?
                  AND owner_subject = ?
                """,
                (str(bot_id), issuer, tenant_id, owner_subject),
            )
            connection.commit()
            return int(cursor.rowcount)
        finally:
            connection.close()

    # ------------------------------------------------------------------
    # RAG documents and chunks
    # ------------------------------------------------------------------
    def list_rag_documents(
        self,
        bot_id: str,
        *,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "",
    ) -> list[dict[str, Any]]:
        connection = self._open()
        try:
            rows = connection.execute(
                """
                SELECT d.*, COUNT(c.chunk_index) AS chunks_count
                FROM rag_documents d
                LEFT JOIN rag_chunks c ON c.document_key = d.document_key
                WHERE d.bot_id = ? AND d.issuer = ? AND d.tenant_id = ?
                  AND d.owner_subject = ?
                GROUP BY d.document_key
                ORDER BY d.created_at DESC, d.document_id DESC
                """,
                (str(bot_id), issuer, tenant_id, owner_subject),
            ).fetchall()
            return [
                self._decode_document(row, chunks_count=int(row["chunks_count"]))
                for row in rows
            ]
        finally:
            connection.close()

    def get_rag_document(
        self,
        bot_id: str,
        document_id: str,
        *,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "",
    ) -> dict[str, Any] | None:
        connection = self._open()
        try:
            row = connection.execute(
                """
                SELECT d.*, COUNT(c.chunk_index) AS chunks_count
                FROM rag_documents d
                LEFT JOIN rag_chunks c ON c.document_key = d.document_key
                WHERE d.document_id = ? AND d.bot_id = ?
                  AND d.issuer = ? AND d.tenant_id = ?
                  AND d.owner_subject = ?
                GROUP BY d.document_key
                """,
                (
                    str(document_id),
                    str(bot_id),
                    issuer,
                    tenant_id,
                    owner_subject,
                ),
            ).fetchone()
            return (
                self._decode_document(row, chunks_count=int(row["chunks_count"]))
                if row is not None
                else None
            )
        finally:
            connection.close()

    def list_rag_chunks(
        self,
        bot_id: str,
        *,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "",
        enabled_only: bool = False,
    ) -> list[dict[str, Any]]:
        connection = self._open()
        try:
            enabled_clause = " AND d.status = 'ENABLED'" if enabled_only else ""
            rows = connection.execute(
                f"""
                SELECT c.*, d.name
                FROM rag_chunks c
                JOIN rag_documents d ON d.document_key = c.document_key
                WHERE d.bot_id = ? AND d.issuer = ? AND d.tenant_id = ?
                  AND d.owner_subject = ?{enabled_clause}
                ORDER BY d.document_id ASC, c.chunk_index ASC
                """,
                (str(bot_id), issuer, tenant_id, owner_subject),
            ).fetchall()
            return [self._decode_chunk(row) for row in rows]
        finally:
            connection.close()

    def replace_rag_document(
        self,
        *,
        bot_id: str,
        document: Mapping[str, Any],
        chunks: list[Mapping[str, Any]],
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "",
        blob_uri: str | None = None,
    ) -> int:
        now = str(
            document.get("updated_at")
            or document.get("created_at")
            or datetime.now(timezone.utc).isoformat()
        )
        created = str(document.get("created_at") or now)
        document_id = str(document["id"])
        document_key = self._rag_document_key(
            document_id,
            bot_id=str(bot_id),
            issuer=issuer,
            tenant_id=tenant_id,
            owner_subject=owner_subject,
        )
        connection = self._open()
        try:
            connection.execute("BEGIN IMMEDIATE")
            # Standalone RagManager instances used by migration/tests may not
            # have a BotManager row yet; create a minimal owner-scoped parent.
            connection.execute(
                """
                INSERT INTO bots (
                    bot_id, issuer, tenant_id, owner_subject, visibility,
                    definition_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, 'private', '{}', ?, ?)
                ON CONFLICT(bot_id) DO NOTHING
                """,
                (
                    str(bot_id),
                    issuer,
                    tenant_id,
                    owner_subject or None,
                    created,
                    now,
                ),
            )
            connection.execute(
                """
                INSERT INTO rag_documents (
                    document_key, document_id, bot_id, issuer, tenant_id,
                    owner_subject, name, blob_uri, status, version,
                    metadata_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(document_id, bot_id, issuer, tenant_id, owner_subject)
                DO UPDATE SET
                    name = excluded.name,
                    blob_uri = excluded.blob_uri,
                    status = excluded.status,
                    version = excluded.version,
                    metadata_json = excluded.metadata_json,
                    updated_at = excluded.updated_at
                """,
                (
                    document_key,
                    document_id,
                    str(bot_id),
                    issuer,
                    tenant_id,
                    owner_subject,
                    str(document.get("name") or document_id),
                    blob_uri,
                    (
                        str(document.get("status")).upper()
                        if str(document.get("status") or "").upper()
                        in {"INDEXING", "FAILED", "ENABLED", "DISABLED"}
                        else ("ENABLED" if document.get("enabled", True) else "DISABLED")
                    ),
                    int(document.get("version") or 1),
                    self._encode(dict(document)),
                    created,
                    now,
                ),
            )
            connection.execute(
                "DELETE FROM rag_chunks WHERE document_key = ?",
                (document_key,),
            )
            used_indexes: set[int] = set()
            next_index = 0
            collisions = 0
            for position, chunk in enumerate(chunks):
                raw_index = chunk.get("index", position)
                try:
                    requested_index = int(raw_index)
                except (TypeError, ValueError):
                    requested_index = position
                chunk_index = requested_index
                if chunk_index < 0 or chunk_index in used_indexes:
                    collisions += 1
                    chunk_index = max(0, next_index)
                    while chunk_index in used_indexes:
                        chunk_index += 1
                used_indexes.add(chunk_index)
                next_index = max(next_index, chunk_index + 1)
                metadata = {
                    key: value
                    for key, value in chunk.items()
                    if key not in {"content", "index"}
                }
                if chunk_index != requested_index:
                    metadata["source_chunk_index"] = raw_index
                connection.execute(
                    """
                    INSERT INTO rag_chunks (
                        document_key, document_id, chunk_index, content,
                        metadata_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        document_key,
                        document_id,
                        chunk_index,
                        str(chunk.get("content") or ""),
                        self._encode(metadata),
                        now,
                    ),
                )
            connection.commit()
            return collisions
        except Exception:
            with _safe_rollback(connection):
                pass
            raise
        finally:
            connection.close()

    def toggle_rag_document(
        self,
        bot_id: str,
        document_id: str,
        enabled: bool | None,
        *,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "",
    ) -> bool:
        connection = self._open()
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT metadata_json, status
                FROM rag_documents
                WHERE document_id = ? AND bot_id = ? AND issuer = ?
                  AND tenant_id = ? AND owner_subject = ?
                """,
                (str(document_id), str(bot_id), issuer, tenant_id, owner_subject),
            ).fetchone()
            if row is None:
                connection.rollback()
                return False
            current_status = str(row["status"] or "").upper()
            if current_status in {"INDEXING", "FAILED"}:
                connection.rollback()
                raise ValueError("文档尚未完成索引，无法切换启用状态")
            current = current_status == "ENABLED"
            next_enabled = (not current) if enabled is None else bool(enabled)
            metadata = _json_load_object(row["metadata_json"])
            metadata["enabled"] = next_enabled
            connection.execute(
                """
                UPDATE rag_documents
                SET status = ?, metadata_json = ?, updated_at = ?
                WHERE document_key = ?
                """,
                (
                    "ENABLED" if next_enabled else "DISABLED",
                    self._encode(metadata),
                    datetime.now(timezone.utc).isoformat(),
                    self._rag_document_key(
                        document_id,
                        bot_id=str(bot_id),
                        issuer=issuer,
                        tenant_id=tenant_id,
                        owner_subject=owner_subject,
                    ),
                ),
            )
            connection.commit()
            return True
        except Exception:
            with _safe_rollback(connection):
                pass
            raise
        finally:
            connection.close()

    def delete_rag_document(
        self,
        bot_id: str,
        document_id: str,
        *,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "",
    ) -> dict[str, Any] | None:
        connection = self._open()
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT d.*, COUNT(c.chunk_index) AS chunks_count
                FROM rag_documents d
                LEFT JOIN rag_chunks c ON c.document_key = d.document_key
                WHERE d.document_id = ? AND d.bot_id = ? AND d.issuer = ?
                  AND d.tenant_id = ? AND d.owner_subject = ?
                GROUP BY d.document_key
                """,
                (str(document_id), str(bot_id), issuer, tenant_id, owner_subject),
            ).fetchone()
            if row is None:
                connection.rollback()
                return None
            document = self._decode_document(row, chunks_count=int(row["chunks_count"]))
            connection.execute(
                "DELETE FROM rag_documents WHERE document_key = ?",
                (
                    self._rag_document_key(
                        document_id,
                        bot_id=str(bot_id),
                        issuer=issuer,
                        tenant_id=tenant_id,
                        owner_subject=owner_subject,
                    ),
                ),
            )
            connection.commit()
            return document
        except Exception:
            with _safe_rollback(connection):
                pass
            raise
        finally:
            connection.close()

    def batch_delete_rag_documents(
        self,
        bot_id: str,
        document_ids: list[str],
        *,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "",
    ) -> list[dict[str, Any]]:
        clean_ids = list(dict.fromkeys(str(item).strip() for item in document_ids if str(item).strip()))
        if not clean_ids:
            return []
        connection = self._open()
        try:
            connection.execute("BEGIN IMMEDIATE")
            placeholders = ",".join("?" for _ in clean_ids)
            rows = connection.execute(
                f"""
                SELECT d.*, COUNT(c.chunk_index) AS chunks_count
                FROM rag_documents d
                LEFT JOIN rag_chunks c ON c.document_key = d.document_key
                WHERE d.bot_id = ? AND d.issuer = ? AND d.tenant_id = ?
                  AND d.owner_subject = ? AND d.document_id IN ({placeholders})
                GROUP BY d.document_key
                """,
                (str(bot_id), issuer, tenant_id, owner_subject, *clean_ids),
            ).fetchall()
            deleted_docs = [
                self._decode_document(row, chunks_count=int(row["chunks_count"]))
                for row in rows
            ]
            if deleted_docs:
                keys = [str(row["document_key"]) for row in rows]
                key_placeholders = ",".join("?" for _ in keys)
                connection.execute(
                    f"DELETE FROM rag_documents WHERE document_key IN ({key_placeholders})",
                    tuple(keys),
                )
            connection.commit()
            return deleted_docs
        except Exception:
            with _safe_rollback(connection):
                pass
            raise
        finally:
            connection.close()

    def reconcile_orphaned_rag_indexing(
        self,
        *,
        min_age_seconds: float | None = None,
    ) -> int:
        """Mark interrupted in-flight INDEXING documents as FAILED on process startup."""
        age_threshold = (
            float(min_age_seconds)
            if min_age_seconds is not None
            else (300.0 if is_postgres_url(self.path) else 0.0)
        )
        connection = self._open()
        try:
            connection.execute("BEGIN IMMEDIATE")
            rows = connection.execute(
                "SELECT document_key, metadata_json, updated_at FROM rag_documents WHERE status = 'INDEXING'"
            ).fetchall()
            if not rows:
                connection.rollback()
                return 0
            now_dt = datetime.now(timezone.utc)
            now = now_dt.isoformat()
            reconciled = 0
            for row in rows:
                if age_threshold > 0:
                    raw_updated = str(row["updated_at"] or "").strip()
                    if raw_updated:
                        try:
                            updated_dt = datetime.fromisoformat(raw_updated.replace("Z", "+00:00"))
                            if updated_dt.tzinfo is None:
                                updated_dt = updated_dt.replace(tzinfo=timezone.utc)
                            if (now_dt - updated_dt).total_seconds() < age_threshold:
                                continue
                        except ValueError:
                            pass
                metadata = _json_load_object(row["metadata_json"])
                metadata["status"] = "FAILED"
                metadata["index_status"] = "failed"
                metadata["enabled"] = False
                metadata["error_message"] = "服务重启导致索引任务中断，请点击重试"
                connection.execute(
                    """
                    UPDATE rag_documents
                    SET status = 'FAILED', metadata_json = ?, updated_at = ?
                    WHERE document_key = ?
                    """,
                    (self._encode(metadata), now, str(row["document_key"])),
                )
                reconciled += 1
            connection.commit()
            return reconciled
        except Exception:
            with _safe_rollback(connection):
                pass
            raise
        finally:
            connection.close()


class SqliteTaskStore:
    """Small persistence adapter for task facts and durable task events.

    The runner still owns the in-process worker object.  This adapter owns the
    cross-process facts that must survive a worker restart: task metadata,
    leases, control state, idempotency state, and replayable events.
    """

    _BATCH_TASK_FIELDS = frozenset(
        {
            "status",
            "current_index",
            "total",
            "success_count",
            "failed_count",
            "worker_id",
            "lease_until",
            "last_heartbeat",
            "attempt",
            "error_message",
            "result_location",
            "started_at",
            "finished_at",
            "updated_at",
        }
    )

    _BATCH_TASK_SUMMARY_COLUMNS = (
        "task_id, issuer, tenant_id, owner_subject, api_id, status, "
        "current_index, total, success_count, failed_count, dry_run, "
        "request_hash, environment_id, delay_sec, worker_id, lease_until, "
        "last_heartbeat, attempt, error_message, result_location, "
        "created_at, started_at, finished_at, updated_at"
    )

    def __init__(self, path: str | None = None):
        self.path = database_path(path)

    def _open(self) -> sqlite3.Connection:
        return open_database(self.path)

    def create_batch_task(self, record: Mapping[str, Any]) -> bool:
        """Insert a durable task reservation.

        ``False`` means another process already inserted the same task id.  The
        task id is generated by the caller and remains the stable public handle.
        """
        now = float(record.get("created_at") or time.time())
        connection = self._open()
        try:
            tombstone = connection.execute(
                """
                SELECT 1
                FROM batch_task_tombstones
                WHERE task_id = ?
                """,
                (str(record["task_id"]),),
            ).fetchone()
            if tombstone is not None:
                return False
            cursor = connection.execute(
                """
                INSERT OR IGNORE INTO batch_tasks (
                    task_id, issuer, tenant_id, owner_subject, api_id, status,
                    current_index, total, success_count, failed_count, dry_run,
                    request_hash, items_json, environment_id, delay_sec,
                    worker_id, lease_until, last_heartbeat, attempt,
                    error_message, result_location, created_at, started_at,
                    finished_at, updated_at
                ) VALUES (
                    ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?, ?
                )
                """,
                (
                    str(record["task_id"]),
                    str(record.get("issuer") or ""),
                    str(record.get("tenant_id") or ""),
                    str(record.get("owner_subject") or ""),
                    str(record["api_id"]),
                    str(record.get("status") or "RESERVED"),
                    int(record.get("current_index") or 0),
                    int(record.get("total") or 0),
                    int(record.get("success_count") or 0),
                    int(record.get("failed_count") or 0),
                    int(bool(record.get("dry_run"))),
                    record.get("request_hash"),
                    record.get("items_json"),
                    record.get("environment_id"),
                    record.get("delay_sec"),
                    record.get("worker_id"),
                    record.get("lease_until"),
                    record.get("last_heartbeat"),
                    int(record.get("attempt") or 0),
                    record.get("error_message"),
                    record.get("result_location"),
                    now,
                    record.get("started_at"),
                    record.get("finished_at"),
                    float(record.get("updated_at") or now),
                ),
            )
            connection.commit()
            return cursor.rowcount > 0
        finally:
            connection.close()

    def is_batch_task_tombstoned(self, task_id: str) -> bool:
        connection = self._open()
        try:
            return (
                connection.execute(
                    """
                    SELECT 1
                    FROM batch_task_tombstones
                    WHERE task_id = ?
                    """,
                    (str(task_id),),
                ).fetchone()
                is not None
            )
        finally:
            connection.close()

    def get_batch_task(
        self,
        task_id: str,
        *,
        reconcile_expired: bool = True,
        include_items: bool = True,
    ) -> dict[str, Any] | None:
        cols = "*" if include_items else self._BATCH_TASK_SUMMARY_COLUMNS
        connection = self._open()
        try:
            if reconcile_expired:
                self._reconcile_expired_locked(connection, task_id, time.time())
            row = connection.execute(
                f"SELECT {cols} FROM batch_tasks WHERE task_id = ?",
                (str(task_id),),
            ).fetchone()
            return dict(row) if row is not None else None
        finally:
            connection.close()

    def _reconcile_expired_locked(
        self,
        connection: sqlite3.Connection,
        task_id: str,
        now: float,
    ) -> bool:
        row = connection.execute(
            """
            SELECT status, lease_until
            FROM batch_tasks
            WHERE task_id = ?
            """,
            (str(task_id),),
        ).fetchone()
        if row is None:
            return False
        lease_until = row["lease_until"]
        if (
            row["status"] not in {"RUNNING", "PAUSED"}
            or lease_until is None
            or float(lease_until) > now
        ):
            return False
        started_tx = not connection.in_transaction
        try:
            if started_tx:
                connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                """
                UPDATE batch_tasks
                SET status = 'UNKNOWN',
                    worker_id = NULL,
                    lease_until = NULL,
                    items_json = NULL,
                    error_message = COALESCE(
                        error_message,
                        'worker lease expired; execution outcome unknown'
                    ),
                    finished_at = COALESCE(finished_at, ?),
                    updated_at = ?
                WHERE task_id = ?
                  AND status IN ('RUNNING', 'PAUSED')
                  AND lease_until IS NOT NULL
                  AND lease_until <= ?
                """,
                (now, now, str(task_id), now),
            )
            if cursor.rowcount > 0:
                connection.execute(
                    """
                    UPDATE idempotency_keys
                    SET state = 'UNKNOWN',
                        worker_id = NULL,
                        lease_until = NULL,
                        last_error = COALESCE(
                            last_error,
                            'worker lease expired; execution outcome unknown'
                        ),
                        finished_at = COALESCE(finished_at, ?),
                        updated_at = ?
                    WHERE task_id = ? AND state IN ('RUNNING', 'PAUSED')
                    """,
                    (now, now, str(task_id)),
                )
            if started_tx:
                connection.commit()
            return cursor.rowcount > 0
        except Exception:
            if started_tx:
                with _safe_rollback(connection):
                    pass
            raise

    def update_batch_task(
        self,
        task_id: str,
        *,
        expected_worker_id: str | None = None,
        **fields: Any,
    ) -> bool:
        unknown = set(fields) - self._BATCH_TASK_FIELDS
        if unknown:
            raise ValueError(f"不允许更新任务字段: {', '.join(sorted(unknown))}")
        if not fields:
            return False
        fields.setdefault("updated_at", time.time())
        assignments = ", ".join(f"{name} = ?" for name in fields)
        values = [fields[name] for name in fields]
        values.append(str(task_id))
        predicate = "task_id = ?"
        if expected_worker_id is not None:
            predicate += " AND worker_id = ?"
            values.append(expected_worker_id)
        connection = self._open()
        try:
            cursor = connection.execute(
                f"UPDATE batch_tasks SET {assignments} WHERE {predicate}",
                tuple(values),
            )
            connection.commit()
            return cursor.rowcount > 0
        finally:
            connection.close()

    def claim_batch_task(
        self,
        task_id: str,
        worker_id: str,
        *,
        lease_seconds: int = BATCH_TASK_LEASE_SECONDS,
    ) -> bool:
        """Atomically claim a reserved or stale task for one worker."""
        now = time.time()
        lease_until = now + max(1, int(lease_seconds))
        connection = self._open()
        try:
            connection.execute("BEGIN IMMEDIATE")
            self._reconcile_expired_locked(connection, task_id, now)
            row = connection.execute(
                """
                SELECT status, worker_id, lease_until, attempt
                FROM batch_tasks
                WHERE task_id = ?
                """,
                (str(task_id),),
            ).fetchone()
            if row is None:
                connection.rollback()
                return False
            status = str(row["status"])
            current_worker = row["worker_id"]
            current_lease = row["lease_until"]
            # UNKNOWN means an external call may have completed before the
            # worker died.  It must be reviewed/reconciled before any retry;
            # automatic re-execution would turn a timeout into a duplicate
            # side effect.
            claimable = status in {"RESERVED", "PENDING"}
            if status == "RUNNING":
                claimable = (
                    current_worker == worker_id
                    or current_lease is None
                    or float(current_lease) <= now
                )
            if not claimable or status in {
                "COMPLETED",
                "FAILED",
                "CANCELLED",
            }:
                connection.rollback()
                return False
            connection.execute(
                """
                UPDATE batch_tasks
                SET status = 'RUNNING',
                    worker_id = ?,
                    lease_until = ?,
                    last_heartbeat = ?,
                    attempt = ?,
                    started_at = COALESCE(started_at, ?),
                    updated_at = ?
                WHERE task_id = ?
                """,
                (
                    worker_id,
                    lease_until,
                    now,
                    int(row["attempt"] or 0) + 1,
                    now,
                    now,
                    str(task_id),
                ),
            )
            connection.execute(
                """
                UPDATE idempotency_keys
                SET state = 'RUNNING',
                    worker_id = ?,
                    lease_until = ?,
                    last_heartbeat = ?,
                    updated_at = ?
                WHERE task_id = ?
                  AND state NOT IN ('COMPLETED', 'FAILED', 'CANCELLED')
                """,
                (worker_id, lease_until, now, now, str(task_id)),
            )
            connection.commit()
            return True
        except Exception:
            with _safe_rollback(connection):
                pass
            raise
        finally:
            connection.close()

    def heartbeat_batch_task(
        self,
        task_id: str,
        worker_id: str,
        *,
        lease_seconds: int = BATCH_TASK_LEASE_SECONDS,
    ) -> bool:
        now = time.time()
        lease_until = now + max(1, int(lease_seconds))
        connection = self._open()
        try:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                """
                UPDATE batch_tasks
                SET lease_until = ?, last_heartbeat = ?, updated_at = ?
                WHERE task_id = ? AND worker_id = ?
                  AND status IN ('RUNNING', 'PAUSED')
                """,
                (lease_until, now, now, str(task_id), worker_id),
            )
            if cursor.rowcount:
                connection.execute(
                    """
                    UPDATE idempotency_keys
                    SET lease_until = ?, last_heartbeat = ?, updated_at = ?
                    WHERE task_id = ? AND worker_id = ?
                    """,
                    (lease_until, now, now, str(task_id), worker_id),
                )
            connection.commit()
            return cursor.rowcount > 0
        finally:
            connection.close()

    def set_task_terminal(
        self,
        task_id: str,
        *,
        status: str,
        worker_id: str | None,
        current_index: int,
        success_count: int,
        failed_count: int,
        error_message: str | None = None,
        result_location: str | None = None,
        started_at: float | None = None,
        finished_at: float | None = None,
    ) -> bool:
        if status not in {"COMPLETED", "FAILED", "CANCELLED", "UNKNOWN"}:
            raise ValueError(f"非法任务终态: {status}")
        now = time.time()
        connection = self._open()
        try:
            connection.execute("BEGIN IMMEDIATE")
            where = "task_id = ?"
            where_values: list[Any] = [str(task_id)]
            if worker_id is not None:
                # A worker may only publish a terminal state while it still
                # owns the active lease. An old worker must not turn a
                # lease-expired UNKNOWN task into COMPLETED.
                where += " AND worker_id = ? AND status IN ('RUNNING', 'PAUSED')"
                where_values.append(worker_id)
            else:
                # This path is used for a task cancelled before its worker
                # thread starts, while the row is still RESERVED/PENDING.
                where += " AND status IN ('RESERVED', 'PENDING')"
            cursor = connection.execute(
                f"""
                UPDATE batch_tasks
                SET status = ?, current_index = ?, success_count = ?,
                    failed_count = ?, error_message = ?, result_location = ?,
                    items_json = NULL,
                    finished_at = COALESCE(finished_at, ?),
                    started_at = COALESCE(started_at, ?),
                    worker_id = NULL, lease_until = NULL,
                    last_heartbeat = ?, updated_at = ?
                WHERE {where}
                """,
                (
                    status,
                    int(current_index),
                    int(success_count),
                    int(failed_count),
                    error_message,
                    result_location,
                    finished_at or now,
                    started_at or finished_at or now,
                    now,
                    now,
                    *where_values,
                ),
            )
            if cursor.rowcount:
                # Update the idempotency ledger only when this worker won the
                # task-row transition. A stale worker must not rewrite the
                # ledger after another process cancelled or quarantined it.
                connection.execute(
                    """
                    UPDATE idempotency_keys
                    SET state = ?, last_error = ?, result_location = ?,
                        worker_id = NULL, lease_until = NULL,
                        updated_at = ?, finished_at = COALESCE(finished_at, ?)
                    WHERE task_id = ?
                      AND state NOT IN ('COMPLETED', 'FAILED', 'CANCELLED')
                    """,
                    (
                        status,
                        error_message,
                        result_location,
                        now,
                        finished_at or now,
                        str(task_id),
                    ),
                )
            connection.commit()
            return cursor.rowcount > 0
        except Exception:
            with _safe_rollback(connection):
                pass
            raise
        finally:
            connection.close()

    def request_control(
        self,
        task_id: str,
        action: str,
        *,
        result_location: str | None = None,
    ) -> dict[str, Any] | None:
        """Persist pause/resume/cancel so a different worker can observe it."""
        now = time.time()
        transitions = {
            "pause": (
                "PAUSED",
                "status IN ('RUNNING')",
            ),
            "resume": (
                "RUNNING",
                "status = 'PAUSED'",
            ),
            "stop": (
                "CANCELLED",
                "status IN ('RESERVED', 'PENDING', 'RUNNING', 'PAUSED', 'UNKNOWN', 'EXPIRED')",
            ),
        }
        if action not in transitions:
            raise ValueError(f"未知任务控制动作: {action}")
        status, predicate = transitions[action]
        connection = self._open()
        try:
            connection.execute("BEGIN IMMEDIATE")
            if action == "stop":
                cursor = connection.execute(
                    f"""
                    UPDATE batch_tasks
                    SET status = ?, worker_id = NULL, lease_until = NULL,
                        items_json = NULL,
                        result_location = COALESCE(result_location, ?),
                        finished_at = COALESCE(finished_at, ?),
                        updated_at = ?
                    WHERE task_id = ? AND {predicate}
                    """,
                    (status, result_location, now, now, str(task_id)),
                )
            else:
                cursor = connection.execute(
                    f"""
                    UPDATE batch_tasks
                    SET status = ?, updated_at = ?
                    WHERE task_id = ? AND {predicate}
                    """,
                    (status, now, str(task_id)),
                )
            if cursor.rowcount:
                if action == "stop":
                    connection.execute(
                        """
                        UPDATE idempotency_keys
                        SET state = 'CANCELLED',
                            worker_id = NULL,
                            lease_until = NULL,
                            result_location = COALESCE(result_location, ?),
                            finished_at = COALESCE(finished_at, ?),
                            updated_at = ?
                        WHERE task_id = ?
                        """,
                        (result_location, now, now, str(task_id)),
                    )
                else:
                    connection.execute(
                        """
                        UPDATE idempotency_keys
                        SET state = ?, updated_at = ?
                        WHERE task_id = ?
                        """,
                        (status, now, str(task_id)),
                    )
            connection.commit()
            row = connection.execute(
                "SELECT * FROM batch_tasks WHERE task_id = ?",
                (str(task_id),),
            ).fetchone()
            return dict(row) if row is not None else None
        except Exception:
            with _safe_rollback(connection):
                pass
            raise
        finally:
            connection.close()

    def attach_result_location(self, task_id: str, result_location: str) -> bool:
        """Attach partial/final result_location on CANCELLED/UNKNOWN tasks and clear items_json."""
        if not result_location:
            return False
        now = time.time()
        connection = self._open()
        try:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                """
                UPDATE batch_tasks
                SET result_location = COALESCE(result_location, ?),
                    items_json = NULL,
                    updated_at = ?
                WHERE task_id = ? AND status IN ('CANCELLED', 'UNKNOWN')
                """,
                (str(result_location), now, str(task_id)),
            )
            if cursor.rowcount:
                connection.execute(
                    """
                    UPDATE idempotency_keys
                    SET result_location = COALESCE(result_location, ?),
                        updated_at = ?
                    WHERE task_id = ?
                    """,
                    (str(result_location), now, str(task_id)),
                )
            connection.commit()
            return cursor.rowcount > 0
        except Exception:
            with _safe_rollback(connection):
                pass
            raise
        finally:
            connection.close()

    def append_task_event(
        self,
        task_id: str,
        event_type: str,
        data: Mapping[str, Any],
        *,
        timestamp: float | None = None,
    ) -> int:
        now = float(timestamp or time.time())
        payload = json.dumps(
            {"data": dict(data), "timestamp": now},
            ensure_ascii=False,
            separators=(",", ":"),
            default=str,
        )
        connection = self._open()
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT COALESCE(MAX(sequence), -1) + 1
                FROM task_events
                WHERE task_id = ?
                """,
                (str(task_id),),
            ).fetchone()
            sequence = int(row[0])
            connection.execute(
                """
                INSERT INTO task_events
                    (task_id, sequence, event_type, payload_json, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (str(task_id), sequence, str(event_type), payload, now),
            )
            minimum_sequence = sequence - MAX_TASK_EVENTS + 1
            if minimum_sequence > 0:
                connection.execute(
                    """
                    DELETE FROM task_events
                    WHERE task_id = ? AND sequence < ?
                    """,
                    (str(task_id), minimum_sequence),
                )
            connection.commit()
            return sequence
        except Exception:
            with _safe_rollback(connection):
                pass
            raise
        finally:
            connection.close()

    def list_task_events(
        self,
        task_id: str,
        *,
        after_sequence: int = -1,
        limit: int = MAX_TASK_EVENTS,
    ) -> list[tuple[int, dict[str, Any]]]:
        connection = self._open()
        try:
            rows = connection.execute(
                """
                SELECT sequence, event_type, payload_json
                FROM task_events
                WHERE task_id = ? AND sequence > ?
                ORDER BY sequence ASC
                LIMIT ?
                """,
                (str(task_id), int(after_sequence), max(1, int(limit))),
            ).fetchall()
        finally:
            connection.close()
        events: list[tuple[int, dict[str, Any]]] = []
        for row in rows:
            payload = _json_load_object(row["payload_json"])
            event = {
                "type": row["event_type"],
                "data": payload.get("data", {}),
                "timestamp": payload.get("timestamp", row["sequence"]),
            }
            events.append((int(row["sequence"]), event))
        return events

    def append_batch_task_item(
        self,
        task_id: str,
        *,
        sequence: int,
        status: str,
        error_code: Any,
        result_sha256: str,
        byte_offset: int,
        byte_length: int,
        result_uri: str,
        created_at: float | None = None,
    ) -> bool:
        """Record the small, queryable index for one JSONL result row.

        The result body remains in the Blob/file layer.  This table stores only
        stable pagination and integrity metadata, so a future PostgreSQL
        adapter can keep the same contract without moving large response
        payloads into the relational database.
        """
        connection = self._open()
        try:
            cursor = connection.execute(
                """
                INSERT OR IGNORE INTO batch_task_items (
                    task_id, sequence, status, error_code, result_sha256,
                    byte_offset, byte_length, result_uri, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(task_id),
                    int(sequence),
                    str(status or "UNKNOWN"),
                    None if error_code is None else str(error_code),
                    str(result_sha256),
                    int(byte_offset),
                    int(byte_length),
                    str(result_uri),
                    float(created_at or time.time()),
                ),
            )
            connection.commit()
            return cursor.rowcount > 0
        finally:
            connection.close()

    def count_batch_task_items(
        self,
        task_id: str,
        *,
        result_uri: str | None = None,
    ) -> int:
        connection = self._open()
        try:
            if result_uri is None:
                row = connection.execute(
                    "SELECT COUNT(*) FROM batch_task_items WHERE task_id = ?",
                    (str(task_id),),
                ).fetchone()
            else:
                row = connection.execute(
                    """
                    SELECT COUNT(*) FROM batch_task_items
                    WHERE task_id = ? AND result_uri = ?
                    """,
                    (str(task_id), str(result_uri)),
                ).fetchone()
            return int(row[0] if row is not None else 0)
        finally:
            connection.close()

    def list_batch_task_items(
        self,
        task_id: str,
        *,
        offset: int = 0,
        limit: int = 1000,
    ) -> list[dict[str, Any]]:
        connection = self._open()
        try:
            rows = connection.execute(
                """
                SELECT task_id, sequence, status, error_code, result_sha256,
                       byte_offset, byte_length, result_uri, created_at
                FROM batch_task_items
                WHERE task_id = ?
                ORDER BY sequence ASC
                LIMIT ? OFFSET ?
                """,
                (str(task_id), max(1, int(limit)), max(0, int(offset))),
            ).fetchall()
            return [dict(row) for row in rows]
        finally:
            connection.close()

    def list_batch_task_ids(self) -> list[str]:
        connection = self._open()
        try:
            rows = connection.execute("SELECT task_id FROM batch_tasks").fetchall()
            return [str(row["task_id"]) for row in rows if row["task_id"]]
        finally:
            connection.close()

    def list_batch_tasks(
        self,
        *,
        owner_subject: str | None = None,
        issuer: str | None = None,
        tenant_id: str | None = None,
        include_all: bool = False,
        include_items: bool = False,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        connection = self._open()
        try:
            predicates: list[str] = []
            values: list[Any] = []
            if issuer is not None:
                predicates.append("issuer = ?")
                values.append(str(issuer))
            if tenant_id is not None:
                predicates.append("tenant_id = ?")
                values.append(str(tenant_id))
            if not include_all:
                predicates.append("owner_subject = ?")
                values.append(str(owner_subject or ""))
            where_sql = f"WHERE {' AND '.join(predicates)}" if predicates else ""
            cols = "*" if include_items else self._BATCH_TASK_SUMMARY_COLUMNS
            values.append(max(1, int(limit)))
            rows = connection.execute(
                f"""
                SELECT {cols} FROM batch_tasks
                {where_sql}
                ORDER BY created_at DESC
                LIMIT ?
                """,
                values,
            ).fetchall()
            return [dict(row) for row in rows]
        finally:
            connection.close()

    def delete_batch_task(self, task_id: str, *, allow_active: bool = False) -> bool:
        connection = self._open()
        try:
            connection.execute("BEGIN IMMEDIATE")
            predicate = "task_id = ?"
            values: tuple[Any, ...] = (str(task_id),)
            if not allow_active:
                predicate += (
                    " AND status IN ('COMPLETED', 'FAILED', 'CANCELLED')"
                )
            cursor = connection.execute(
                f"DELETE FROM batch_tasks WHERE {predicate}",
                values,
            )
            if cursor.rowcount:
                connection.execute(
                    """
                    INSERT INTO batch_task_tombstones(task_id, deleted_at)
                    VALUES (?, ?)
                    ON CONFLICT(task_id) DO UPDATE SET deleted_at = excluded.deleted_at
                    """,
                    (str(task_id), time.time()),
                )
                connection.execute(
                    "DELETE FROM batch_task_items WHERE task_id = ?",
                    (str(task_id),),
                )
            connection.commit()
            return cursor.rowcount > 0
        except Exception:
            with _safe_rollback(connection):
                pass
            raise
        finally:
            connection.close()

    def delete_all_batch_tasks_scoped(
        self,
        *,
        issuer: str | None = None,
        tenant_id: str | None = None,
    ) -> list[str]:
        scoped = issuer is not None or tenant_id is not None
        where_clause = "status IN ('COMPLETED', 'FAILED', 'CANCELLED')"
        params: tuple[Any, ...] = ()
        if scoped:
            where_clause += " AND issuer = ? AND tenant_id = ?"
            params = (str(issuer or ""), str(tenant_id or ""))
        connection = self._open()
        try:
            connection.execute("BEGIN IMMEDIATE")
            rows = connection.execute(
                f"SELECT task_id FROM batch_tasks WHERE {where_clause}",
                params,
            ).fetchall()
            deleted_ids = [str(row["task_id"]) for row in rows if row["task_id"]]
            if not deleted_ids:
                connection.commit()
                return []
            now = time.time()
            placeholders = ",".join("?" for _ in deleted_ids)
            connection.executemany(
                """
                INSERT INTO batch_task_tombstones(task_id, deleted_at) VALUES (?, ?)
                ON CONFLICT(task_id) DO UPDATE SET deleted_at = excluded.deleted_at
                """,
                [(task_id, now) for task_id in deleted_ids],
            )
            connection.execute(
                f"DELETE FROM batch_tasks WHERE task_id IN ({placeholders})",
                tuple(deleted_ids),
            )
            connection.execute(
                f"DELETE FROM batch_task_items WHERE task_id IN ({placeholders})",
                tuple(deleted_ids),
            )
            connection.commit()
            return deleted_ids
        except Exception:
            with _safe_rollback(connection):
                pass
            raise
        finally:
            connection.close()

    def delete_all_batch_tasks(
        self,
        *,
        issuer: str | None = None,
        tenant_id: str | None = None,
    ) -> int:
        return len(
            self.delete_all_batch_tasks_scoped(
                issuer=issuer,
                tenant_id=tenant_id,
            )
        )

    def reconcile_orphaned_on_startup(
        self,
        *,
        reserved_timeout_seconds: int = BATCH_TASK_LEASE_SECONDS,
    ) -> int:
        """Reconcile expired RUNNING/PAUSED tasks and abandoned RESERVED tasks on startup."""
        now = time.time()
        reserved_cutoff = now - max(1, int(reserved_timeout_seconds))
        connection = self._open()
        updated = 0
        try:
            connection.execute("BEGIN IMMEDIATE")
            expired_ids = [
                str(r["task_id"])
                for r in connection.execute(
                    """
                    SELECT task_id FROM batch_tasks
                    WHERE status IN ('RUNNING', 'PAUSED')
                      AND lease_until IS NOT NULL AND lease_until <= ?
                    """,
                    (now,),
                ).fetchall()
            ]
            if expired_ids:
                placeholders = ",".join("?" for _ in expired_ids)
                cur_exp = connection.execute(
                    f"""
                    UPDATE batch_tasks
                    SET status = 'UNKNOWN',
                        worker_id = NULL,
                        lease_until = NULL,
                        items_json = NULL,
                        error_message = COALESCE(
                            error_message,
                            'worker lease expired; execution outcome unknown'
                        ),
                        finished_at = COALESCE(finished_at, ?),
                        updated_at = ?
                    WHERE task_id IN ({placeholders})
                      AND status IN ('RUNNING', 'PAUSED')
                    """,
                    (now, now, *expired_ids),
                )
                updated += int(cur_exp.rowcount or 0)
                connection.execute(
                    f"""
                    UPDATE idempotency_keys
                    SET state = 'UNKNOWN',
                        worker_id = NULL,
                        lease_until = NULL,
                        last_error = COALESCE(
                            last_error,
                            'worker lease expired; execution outcome unknown'
                        ),
                        finished_at = COALESCE(finished_at, ?),
                        updated_at = ?
                    WHERE task_id IN ({placeholders})
                      AND state IN ('RUNNING', 'PAUSED')
                    """,
                    (now, now, *expired_ids),
                )

            stale_reserved_ids = [
                str(r["task_id"])
                for r in connection.execute(
                    """
                    SELECT task_id FROM batch_tasks
                    WHERE status = 'RESERVED' AND created_at <= ?
                    """,
                    (reserved_cutoff,),
                ).fetchall()
            ]
            if stale_reserved_ids:
                placeholders = ",".join("?" for _ in stale_reserved_ids)
                cur_res = connection.execute(
                    f"""
                    UPDATE batch_tasks
                    SET status = 'FAILED',
                        worker_id = NULL,
                        lease_until = NULL,
                        items_json = NULL,
                        error_message = COALESCE(
                            error_message,
                            'reserved batch task expired before worker claim'
                        ),
                        finished_at = COALESCE(finished_at, ?),
                        updated_at = ?
                    WHERE task_id IN ({placeholders})
                      AND status = 'RESERVED'
                    """,
                    (now, now, *stale_reserved_ids),
                )
                updated += int(cur_res.rowcount or 0)
                connection.execute(
                    f"""
                    UPDATE idempotency_keys
                    SET state = 'FAILED',
                        worker_id = NULL,
                        lease_until = NULL,
                        last_error = COALESCE(
                            last_error,
                            'reserved batch task expired before worker claim'
                        ),
                        finished_at = COALESCE(finished_at, ?),
                        updated_at = ?
                    WHERE task_id IN ({placeholders})
                      AND state IN ('RESERVED', 'PENDING')
                    """,
                    (now, now, *stale_reserved_ids),
                )

            connection.commit()
            return updated
        except Exception:
            with _safe_rollback(connection):
                pass
            raise
        finally:
            connection.close()


class SqliteSyncJobStore:
    """Durable status/idempotency adapter for catalog synchronization jobs."""

    _BATCH_TASK_SUMMARY_COLUMNS = (
        "task_id, issuer, tenant_id, owner_subject, api_id, status, "
        "current_index, total, success_count, failed_count, dry_run, "
        "request_hash, environment_id, delay_sec, worker_id, lease_until, "
        "last_heartbeat, attempt, error_message, result_location, "
        "created_at, started_at, finished_at, updated_at"
    )

    def __init__(self, path: str | None = None):
        self.path = database_path(path)

    def _open(self) -> sqlite3.Connection:
        return open_database(self.path)

    @staticmethod
    def _scope_values(
        issuer: str | None,
        tenant_id: str | None,
        owner_subject: str | None,
    ) -> tuple[str, str, str]:
        return (
            str(issuer or ""),
            str(tenant_id or ""),
            str(owner_subject or ""),
        )

    @staticmethod
    def _reconcile_expired_locked(
        connection: sqlite3.Connection,
        *,
        task_id: str | None = None,
        kind: str | None = None,
        now: float,
    ) -> int:
        predicates = [
            "status = 'RUNNING'",
            "lease_until IS NOT NULL",
            "lease_until <= ?",
        ]
        values: list[Any] = [now]
        if task_id is not None:
            predicates.append("task_id = ?")
            values.append(str(task_id))
        if kind is not None:
            predicates.append("kind = ?")
            values.append(str(kind))
        cursor = connection.execute(
            f"""
            UPDATE sync_jobs
            SET status = 'UNKNOWN',
                worker_id = NULL,
                lease_until = NULL,
                error_message = COALESCE(
                    error_message,
                    'worker lease expired; synchronization outcome unknown'
                ),
                finished_at = COALESCE(finished_at, ?),
                updated_at = ?
            WHERE {' AND '.join(predicates)}
            """,
            [now, now, *values],
        )
        return int(cursor.rowcount)

    def reserve(
        self,
        *,
        task_id: str,
        kind: str,
        issuer: str | None = None,
        tenant_id: str | None = None,
        owner_subject: str | None,
        idempotency_key: str | None,
        is_admin: bool,
    ) -> dict[str, Any]:
        issuer_value, tenant_value, owner = self._scope_values(
            issuer,
            tenant_id,
            owner_subject,
        )
        now = time.time()
        connection = self._open()
        try:
            connection.execute("BEGIN IMMEDIATE")
            self._reconcile_expired_locked(connection, kind=kind, now=now)
            if idempotency_key:
                replay = connection.execute(
                    """
                    SELECT * FROM sync_jobs
                    WHERE kind = ? AND issuer = ? AND tenant_id = ?
                      AND owner_subject = ?
                      AND idempotency_key = ?
                    ORDER BY created_at DESC
                    LIMIT 1
                    """,
                    (
                        str(kind),
                        issuer_value,
                        tenant_value,
                        owner,
                        str(idempotency_key),
                    ),
                ).fetchone()
                if replay is not None:
                    pending_recovery_ready = (
                        str(replay["status"]) == "PENDING"
                        and now - float(replay["created_at"] or now)
                        >= SYNC_JOB_LEASE_SECONDS
                    )
                    connection.commit()
                    return {
                        "status": (
                            "recoverable"
                            if pending_recovery_ready
                            else "idempotent_replay"
                        ),
                        "task_id": replay["task_id"],
                        "row": dict(replay),
                    }

            # Reconcile orphaned PENDING rows whose startup thread died before
            # claim() (only after checking same-key idempotent recovery above).
            stale_pending_cutoff = now - SYNC_JOB_LEASE_SECONDS
            connection.execute(
                """
                UPDATE sync_jobs
                SET status = 'UNKNOWN',
                    worker_id = NULL,
                    lease_until = NULL,
                    error_message = COALESCE(
                        error_message,
                        'pending sync job expired before worker claim'
                    ),
                    finished_at = COALESCE(finished_at, ?),
                    updated_at = ?
                WHERE kind = ?
                  AND status = 'PENDING'
                  AND created_at <= ?
                """,
                (now, now, str(kind), stale_pending_cutoff),
            )

            active = connection.execute(
                """
                SELECT * FROM sync_jobs
                WHERE kind = ?
                  AND status NOT IN (
                      'COMPLETED', 'FAILED', 'CANCELLED', 'UNKNOWN'
                  )
                ORDER BY created_at DESC
                LIMIT 1
                """,
                (str(kind),),
            ).fetchone()
            if active is not None:
                connection.commit()
                same_scope = (
                    str(active["issuer"] or "") == issuer_value
                    and str(active["tenant_id"] or "") == tenant_value
                )
                if (
                    not same_scope
                    or (not is_admin and str(active["owner_subject"] or "") != owner)
                ):
                    return {
                        "status": "already_running",
                        "task_id": None,
                        "row": {
                            "kind": str(kind),
                            "status": str(active["status"]),
                        },
                    }
                return {
                    "status": "already_running",
                    "task_id": active["task_id"],
                    "row": dict(active),
                }

            connection.execute(
                """
                INSERT INTO sync_jobs (
                    task_id, kind, issuer, tenant_id, owner_subject, status,
                    idempotency_key, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 'PENDING', ?, ?, ?)
                """,
                (
                    str(task_id),
                    str(kind),
                    issuer_value,
                    tenant_value,
                    owner,
                    idempotency_key,
                    now,
                    now,
                ),
            )
            connection.commit()
            return {
                "status": "started",
                "task_id": str(task_id),
                "row": {
                    "task_id": str(task_id),
                    "kind": str(kind),
                    "issuer": issuer_value,
                    "tenant_id": tenant_value,
                    "owner_subject": owner,
                    "status": "PENDING",
                    "created_at": now,
                    "updated_at": now,
                },
            }
        except Exception:
            with _safe_rollback(connection):
                pass
            raise
        finally:
            connection.close()

    def get(self, task_id: str) -> dict[str, Any] | None:
        connection = self._open()
        try:
            row = connection.execute(
                "SELECT * FROM sync_jobs WHERE task_id = ?",
                (str(task_id),),
            ).fetchone()
            if row is None:
                return None
            now = time.time()
            if (
                str(row["status"]) == "RUNNING"
                and row["lease_until"] is not None
                and float(row["lease_until"]) <= now
            ):
                connection.execute("BEGIN IMMEDIATE")
                self._reconcile_expired_locked(
                    connection,
                    task_id=str(task_id),
                    now=now,
                )
                connection.commit()
                row = connection.execute(
                    "SELECT * FROM sync_jobs WHERE task_id = ?",
                    (str(task_id),),
                ).fetchone()
                return dict(row) if row is not None else None
            return dict(row)
        finally:
            connection.close()

    def latest(
        self,
        kind: str,
        *,
        issuer: str | None = None,
        tenant_id: str | None = None,
        owner_subject: str | None = None,
        include_all: bool = False,
    ) -> dict[str, Any] | None:
        connection = self._open()
        try:
            now = time.time()
            stale = connection.execute(
                """
                SELECT 1 FROM sync_jobs
                WHERE kind = ? AND status = 'RUNNING'
                  AND lease_until IS NOT NULL AND lease_until <= ?
                LIMIT 1
                """,
                (str(kind), now),
            ).fetchone()
            if stale is not None:
                connection.execute("BEGIN IMMEDIATE")
                self._reconcile_expired_locked(
                    connection,
                    kind=str(kind),
                    now=now,
                )
                connection.commit()
            issuer_value, tenant_value, owner = self._scope_values(
                issuer,
                tenant_id,
                owner_subject,
            )
            if include_all:
                row = connection.execute(
                    """
                    SELECT * FROM sync_jobs
                    WHERE kind = ? AND issuer = ? AND tenant_id = ?
                    ORDER BY created_at DESC
                    LIMIT 1
                    """,
                    (str(kind), issuer_value, tenant_value),
                ).fetchone()
            else:
                row = connection.execute(
                    """
                    SELECT * FROM sync_jobs
                    WHERE kind = ? AND issuer = ? AND tenant_id = ?
                      AND owner_subject = ?
                    ORDER BY created_at DESC
                    LIMIT 1
                    """,
                    (str(kind), issuer_value, tenant_value, owner),
                ).fetchone()
            return dict(row) if row is not None else None
        finally:
            connection.close()

    def claim(
        self,
        task_id: str,
        worker_id: str,
        *,
        lease_seconds: int = SYNC_JOB_LEASE_SECONDS,
    ) -> bool:
        now = time.time()
        lease_until = now + max(1, int(lease_seconds))
        connection = self._open()
        try:
            connection.execute("BEGIN IMMEDIATE")
            self._reconcile_expired_locked(
                connection,
                task_id=str(task_id),
                now=now,
            )
            row = connection.execute(
                """
                SELECT status, worker_id, attempt, cancel_requested
                FROM sync_jobs
                WHERE task_id = ?
                """,
                (str(task_id),),
            ).fetchone()
            if row is None or str(row["status"]) != "PENDING":
                connection.rollback()
                return False
            if bool(int(row["cancel_requested"] or 0)):
                connection.execute(
                    """
                    UPDATE sync_jobs
                    SET status = 'CANCELLED',
                        worker_id = NULL,
                        lease_until = NULL,
                        cancel_requested = 1,
                        finished_at = COALESCE(finished_at, ?),
                        updated_at = ?
                    WHERE task_id = ? AND status = 'PENDING'
                    """,
                    (now, now, str(task_id)),
                )
                connection.commit()
                return False
            cursor = connection.execute(
                """
                UPDATE sync_jobs
                SET status = 'RUNNING',
                    worker_id = ?,
                    lease_until = ?,
                    last_heartbeat = ?,
                    attempt = ?,
                    started_at = COALESCE(started_at, ?),
                    updated_at = ?
                WHERE task_id = ? AND status = 'PENDING'
                """,
                (
                    str(worker_id),
                    lease_until,
                    now,
                    int(row["attempt"] or 0) + 1,
                    now,
                    now,
                    str(task_id),
                ),
            )
            connection.commit()
            return cursor.rowcount > 0
        except Exception:
            with _safe_rollback(connection):
                pass
            raise
        finally:
            connection.close()

    def heartbeat(
        self,
        task_id: str,
        worker_id: str,
        *,
        lease_seconds: int = SYNC_JOB_LEASE_SECONDS,
    ) -> bool:
        now = time.time()
        lease_until = now + max(1, int(lease_seconds))
        connection = self._open()
        try:
            cursor = connection.execute(
                """
                UPDATE sync_jobs
                SET lease_until = ?, last_heartbeat = ?, updated_at = ?
                WHERE task_id = ? AND worker_id = ? AND status = 'RUNNING'
                """,
                (lease_until, now, now, str(task_id), str(worker_id)),
            )
            connection.commit()
            return cursor.rowcount > 0
        finally:
            connection.close()

    def update_progress(
        self,
        task_id: str,
        progress: Mapping[str, Any],
        *,
        expected_worker_id: str | None = None,
    ) -> bool:
        """Persist bounded non-terminal progress visible to every process."""

        encoded = json.dumps(
            _sanitize_audit_metadata(progress),
            ensure_ascii=False,
            separators=(",", ":"),
            default=str,
        )
        if len(encoded.encode("utf-8")) > 64 * 1024:
            raise ValueError("同步任务进度不能超过 64 KiB")
        now = time.time()
        connection = self._open()
        try:
            predicate = (
                "task_id = ? AND status NOT IN "
                "('COMPLETED', 'FAILED', 'CANCELLED', 'UNKNOWN')"
            )
            values: list[Any] = [encoded, now, str(task_id)]
            if expected_worker_id is not None:
                predicate += " AND (worker_id = ? OR worker_id IS NULL)"
                values.append(str(expected_worker_id))
            cursor = connection.execute(
                f"""
                UPDATE sync_jobs
                SET progress_json = ?, updated_at = ?
                WHERE {predicate}
                """,
                values,
            )
            connection.commit()
            return cursor.rowcount > 0
        finally:
            connection.close()

    def request_cancel(self, task_id: str) -> dict[str, Any] | None:
        """Set a durable cancellation flag without racing terminal publish."""

        now = time.time()
        connection = self._open()
        try:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """
                UPDATE sync_jobs
                SET status = CASE
                        WHEN status = 'PENDING' THEN 'CANCELLED'
                        ELSE status
                    END,
                    cancel_requested = 1,
                    worker_id = CASE
                        WHEN status = 'PENDING' THEN NULL
                        ELSE worker_id
                    END,
                    lease_until = CASE
                        WHEN status = 'PENDING' THEN NULL
                        ELSE lease_until
                    END,
                    finished_at = CASE
                        WHEN status = 'PENDING' THEN COALESCE(finished_at, ?)
                        ELSE finished_at
                    END,
                    updated_at = ?
                WHERE task_id = ?
                  AND status NOT IN ('COMPLETED', 'FAILED', 'CANCELLED', 'UNKNOWN')
                """,
                (now, now, str(task_id)),
            )
            connection.commit()
            row = connection.execute(
                "SELECT * FROM sync_jobs WHERE task_id = ?",
                (str(task_id),),
            ).fetchone()
            return dict(row) if row is not None else None
        except Exception:
            with _safe_rollback(connection):
                pass
            raise
        finally:
            connection.close()

    def is_cancel_requested(self, task_id: str) -> bool:
        connection = self._open()
        try:
            row = connection.execute(
                """
                SELECT cancel_requested
                FROM sync_jobs
                WHERE task_id = ?
                """,
                (str(task_id),),
            ).fetchone()
            return bool(row and int(row["cancel_requested"] or 0))
        finally:
            connection.close()

    def set_terminal(
        self,
        task_id: str,
        *,
        worker_id: str,
        status: str,
        result_json: str | None = None,
        error_message: str | None = None,
    ) -> bool:
        if status not in {"COMPLETED", "FAILED", "CANCELLED"}:
            raise ValueError(f"非法同步任务终态: {status}")
        now = time.time()
        connection = self._open()
        try:
            cursor = connection.execute(
                """
                UPDATE sync_jobs
                SET status = ?, result_json = ?, error_message = ?,
                    worker_id = NULL, lease_until = NULL,
                    cancel_requested = CASE
                        WHEN ? = 'CANCELLED' THEN 1
                        ELSE cancel_requested
                    END,
                    last_heartbeat = ?, finished_at = COALESCE(finished_at, ?),
                    updated_at = ?
                WHERE task_id = ? AND worker_id = ? AND status = 'RUNNING'
                """,
                (
                    str(status),
                    result_json,
                    error_message,
                    str(status),
                    now,
                    now,
                    now,
                    str(task_id),
                    str(worker_id),
                ),
            )
            connection.commit()
            return cursor.rowcount > 0
        finally:
            connection.close()

    def mark_unknown(
        self,
        task_id: str,
        *,
        worker_id: str | None = None,
        error_message: str | None = None,
    ) -> bool:
        """Quarantine a running job without allowing a stale writer to win."""
        now = time.time()
        connection = self._open()
        try:
            predicate = "task_id = ? AND status = 'RUNNING'"
            values: list[Any] = [str(task_id)]
            if worker_id is not None:
                predicate += " AND worker_id = ?"
                values.append(str(worker_id))
            cursor = connection.execute(
                f"""
                UPDATE sync_jobs
                SET status = 'UNKNOWN',
                    worker_id = NULL,
                    lease_until = NULL,
                    error_message = COALESCE(?, error_message,
                        'synchronization outcome unknown'),
                    finished_at = COALESCE(finished_at, ?),
                    updated_at = ?
                WHERE {predicate}
                """,
                [error_message, now, now, *values],
            )
            connection.commit()
            return cursor.rowcount > 0
        finally:
            connection.close()

    def update(
        self,
        task_id: str,
        *,
        status: str,
        result_json: str | None = None,
        error_message: str | None = None,
        expected_worker_id: str | None = None,
    ) -> bool:
        """Compatibility updater for callers outside SyncTaskManager.

        New workers must use claim/heartbeat/set_terminal so a stale worker
        cannot publish over an expired or remotely cancelled row.
        """
        if status in {"COMPLETED", "FAILED", "CANCELLED"} and expected_worker_id:
            return self.set_terminal(
                task_id,
                worker_id=expected_worker_id,
                status=status,
                result_json=result_json,
                error_message=error_message,
            )
        now = time.time()
        connection = self._open()
        try:
            cursor = connection.execute(
                """
                UPDATE sync_jobs
                SET status = ?, result_json = ?, error_message = ?,
                    started_at = CASE
                        WHEN ? = 'RUNNING' THEN COALESCE(started_at, ?)
                        ELSE started_at
                    END,
                    finished_at = CASE
                        WHEN ? IN ('COMPLETED', 'FAILED', 'CANCELLED')
                        THEN COALESCE(finished_at, ?)
                        ELSE finished_at
                    END,
                    updated_at = ?
                WHERE task_id = ?
                  AND status NOT IN ('COMPLETED', 'FAILED', 'CANCELLED', 'UNKNOWN')
                  AND (? IS NULL OR worker_id = ?)
                """,
                (
                    str(status),
                    result_json,
                    error_message,
                    str(status),
                    now,
                    str(status),
                    now,
                    now,
                    str(task_id),
                    expected_worker_id,
                    expected_worker_id,
                ),
            )
            connection.commit()
            return cursor.rowcount > 0
        finally:
            connection.close()

    def reconcile_orphaned_on_startup(
        self,
        *,
        pending_timeout_seconds: int = SYNC_JOB_LEASE_SECONDS,
    ) -> int:
        """Mark lease-expired RUNNING jobs and abandoned PENDING jobs UNKNOWN on startup."""
        now = time.time()
        pending_cutoff = now - max(1, int(pending_timeout_seconds))
        connection = self._open()
        try:
            connection.execute("BEGIN IMMEDIATE")
            expired_count = self._reconcile_expired_locked(connection, now=now)
            pending_cur = connection.execute(
                """
                UPDATE sync_jobs
                SET status = 'UNKNOWN',
                    worker_id = NULL,
                    lease_until = NULL,
                    error_message = COALESCE(
                        error_message,
                        'pending sync job expired before worker claim'
                    ),
                    finished_at = COALESCE(finished_at, ?),
                    updated_at = ?
                WHERE status = 'PENDING' AND created_at <= ?
                """,
                (now, now, pending_cutoff),
            )
            connection.commit()
            return int(expired_count) + int(pending_cur.rowcount or 0)
        except Exception:
            with _safe_rollback(connection):
                pass
            raise
        finally:
            connection.close()


def cleanup_retention_records(
    path: str | None = None,
    *,
    audit_retention_days: int = 90,
    sync_job_retention_days: int = 30,
    approval_retention_days: int = 90,
    tombstone_retention_days: int = 30,
) -> dict[str, int]:
    """Prune expired terminal metadata/audit rows under bounded retention windows."""
    now = time.time()
    deleted: dict[str, int] = {
        "audit_events": 0,
        "sync_jobs": 0,
        "durable_approvals": 0,
        "batch_task_tombstones": 0,
    }
    connection = open_database(path)
    try:
        connection.execute("BEGIN IMMEDIATE")
        if audit_retention_days > 0:
            cur = connection.execute(
                "DELETE FROM audit_events WHERE created_at < ?",
                (now - int(audit_retention_days) * 86400.0,),
            )
            deleted["audit_events"] = int(cur.rowcount or 0)
        if sync_job_retention_days > 0:
            cur = connection.execute(
                """
                DELETE FROM sync_jobs
                WHERE status IN ('COMPLETED', 'FAILED', 'CANCELLED', 'UNKNOWN')
                  AND updated_at < ?
                """,
                (now - int(sync_job_retention_days) * 86400.0,),
            )
            deleted["sync_jobs"] = int(cur.rowcount or 0)
        if approval_retention_days > 0:
            cur = connection.execute(
                """
                DELETE FROM durable_approvals
                WHERE status IN ('EXECUTED', 'FAILED', 'REJECTED', 'CANCELLED', 'EXPIRED')
                  AND updated_at < ?
                """,
                (now - int(approval_retention_days) * 86400.0,),
            )
            deleted["durable_approvals"] = int(cur.rowcount or 0)
        if tombstone_retention_days > 0:
            cur = connection.execute(
                "DELETE FROM batch_task_tombstones WHERE deleted_at < ?",
                (now - int(tombstone_retention_days) * 86400.0,),
            )
            deleted["batch_task_tombstones"] = int(cur.rowcount or 0)
        connection.commit()
        return deleted
    except Exception:
        with _safe_rollback(connection):
            pass
        raise
    finally:
        connection.close()


def _database_file_identity(path: str) -> tuple[int, int, int] | None:
    try:
        stat = os.stat(path)
    except FileNotFoundError:
        return None
    if stat.st_size < 100:
        return None
    return stat.st_dev, stat.st_ino, getattr(stat, "st_birthtime_ns", 0)


def initialize_database(path: str | None = None) -> str:
    """Create the unified database schema once (SQLite or PostgreSQL)."""
    target_path = database_path(path)
    if is_postgres_url(target_path):
        pg_key = f"pg::{target_path}"
        with _initialization_lock:
            if _initialized_paths.get(pg_key) == (1, 1, 1):
                return target_path
            connection = _connection(target_path, configure_wal=False)
            try:
                connection.executescript(SCHEMA_SQL)
                batch_cols = {
                    row[1]
                    for row in connection.execute("PRAGMA table_info(batch_tasks)").fetchall()
                }
                if "delay_sec" not in batch_cols:
                    connection.execute("ALTER TABLE batch_tasks ADD COLUMN delay_sec REAL")
                connection.commit()
            except Exception:
                with _safe_rollback(connection):
                    pass
                raise
            finally:
                connection.close()
            _initialized_paths[pg_key] = (1, 1, 1)
        return target_path

    with _initialization_lock:
        identity = _database_file_identity(target_path)
        if identity is not None and _initialized_paths.get(target_path) == identity:
            return target_path
        connection = _connection(target_path, configure_wal=True)
        try:
            connection.executescript(SCHEMA_SQL)
            batch_cols = {
                row[1]
                for row in connection.execute("PRAGMA table_info(batch_tasks)").fetchall()
            }
            if "delay_sec" not in batch_cols:
                connection.execute("ALTER TABLE batch_tasks ADD COLUMN delay_sec REAL")
            connection.commit()
            _secure_file(Path(target_path))
            _secure_file(Path(f"{target_path}-wal"))
            _secure_file(Path(f"{target_path}-shm"))
        except Exception:
            with _safe_rollback(connection):
                pass
            raise
        finally:
            connection.close()
        _initialized_paths[target_path] = _database_file_identity(target_path)
    return target_path


@contextmanager
def _safe_rollback(connection: Any) -> Iterator[None]:
    try:
        yield
    finally:
        try:
            connection.rollback()
        except Exception:
            pass


def open_database(path: str | None = None) -> Any:
    """Return a configured connection to the unified database (SQLite or PostgreSQL)."""
    target_path = initialize_database(path)
    return _connection(target_path, configure_wal=False)
