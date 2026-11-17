"""SQLite facts for extensions; no network or package execution in transactions."""

from __future__ import annotations

from contextlib import contextmanager, nullcontext, suppress
from collections import OrderedDict
import base64
import json
import math
import os
import sqlite3
import threading
import time
from typing import Any, Iterator
import uuid

from core.persistence import database_path, open_database
from core.runtime_context import AuthScope
from .quotas import QuotaPolicy, enforce_quotas, initialize_accounting, offending_usage

_schema_lock = threading.RLock()
_schema_versions = OrderedDict()


class ExtensionNotFound(ValueError):
    pass


class ExtensionConflict(ValueError):
    pass


class ExtensionPermissionError(PermissionError):
    pass


SCHEMA = """
CREATE TABLE IF NOT EXISTS extension_assets (
    id TEXT PRIMARY KEY,
    issuer TEXT NOT NULL, tenant_id TEXT NOT NULL, owner_subject TEXT NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('skill_package','mcp','stdio_template','source')),
    name TEXT NOT NULL, visibility TEXT NOT NULL CHECK(visibility IN ('personal','shared')),
    config_json TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1,
    version INTEGER NOT NULL DEFAULT 1, credential_version INTEGER NOT NULL DEFAULT 0,
    deleted INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL, updated_at REAL NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_extension_asset_name
ON extension_assets(issuer,tenant_id,owner_subject,kind,name) WHERE deleted=0;
CREATE TABLE IF NOT EXISTS extension_versions (
    id TEXT PRIMARY KEY, asset_id TEXT NOT NULL REFERENCES extension_assets(id),
    digest TEXT NOT NULL, manifest_json TEXT NOT NULL, blob_uri TEXT NOT NULL,
    created_at REAL NOT NULL, UNIQUE(asset_id,digest)
);
CREATE TABLE IF NOT EXISTS extension_installs (
    issuer TEXT NOT NULL, tenant_id TEXT NOT NULL, owner_subject TEXT NOT NULL,
    asset_id TEXT NOT NULL REFERENCES extension_assets(id),
    version_id TEXT NOT NULL REFERENCES extension_versions(id),
    enabled INTEGER NOT NULL DEFAULT 1, generation INTEGER NOT NULL DEFAULT 1,
    updated_at REAL NOT NULL,
    PRIMARY KEY(issuer,tenant_id,owner_subject,asset_id)
);
CREATE TABLE IF NOT EXISTS extension_bindings (
    issuer TEXT NOT NULL, tenant_id TEXT NOT NULL, owner_subject TEXT NOT NULL,
    bot_id TEXT NOT NULL, asset_id TEXT NOT NULL REFERENCES extension_assets(id),
    created_at REAL NOT NULL,
    PRIMARY KEY(issuer,tenant_id,owner_subject,bot_id,asset_id)
);
CREATE TABLE IF NOT EXISTS extension_bot_templates (
    issuer TEXT NOT NULL, tenant_id TEXT NOT NULL, bot_id TEXT NOT NULL,
    asset_id TEXT NOT NULL REFERENCES extension_assets(id), created_at REAL NOT NULL,
    PRIMARY KEY(issuer,tenant_id,bot_id,asset_id)
);
CREATE TABLE IF NOT EXISTS extension_secrets (
    issuer TEXT NOT NULL, tenant_id TEXT NOT NULL, owner_subject TEXT NOT NULL,
    asset_id TEXT NOT NULL REFERENCES extension_assets(id), field TEXT NOT NULL,
    key_id TEXT NOT NULL, ciphertext BLOB NOT NULL, updated_at REAL NOT NULL,
    PRIMARY KEY(issuer,tenant_id,owner_subject,asset_id,field)
);
CREATE TABLE IF NOT EXISTS extension_catalogs (
    issuer TEXT NOT NULL, tenant_id TEXT NOT NULL, owner_subject TEXT NOT NULL,
    asset_id TEXT NOT NULL REFERENCES extension_assets(id),
    asset_version INTEGER NOT NULL, credential_version INTEGER NOT NULL,
    value_json TEXT NOT NULL, synced_at REAL NOT NULL,
    PRIMARY KEY(issuer,tenant_id,owner_subject,asset_id)
);
CREATE TABLE IF NOT EXISTS extension_catalog_revisions (
    issuer TEXT NOT NULL, tenant_id TEXT NOT NULL, owner_subject TEXT NOT NULL,
    asset_id TEXT NOT NULL REFERENCES extension_assets(id),
    revision INTEGER NOT NULL DEFAULT 0, acknowledged INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(issuer,tenant_id,owner_subject,asset_id)
);
CREATE TABLE IF NOT EXISTS extension_tool_policies (
    issuer TEXT NOT NULL, tenant_id TEXT NOT NULL, owner_subject TEXT NOT NULL,
    asset_id TEXT NOT NULL REFERENCES extension_assets(id), tool_name TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1, require_approval INTEGER NOT NULL DEFAULT 1,
    risk TEXT NOT NULL DEFAULT 'write' CHECK(risk IN ('read','write','destructive')),
    schema_digest TEXT NOT NULL, updated_at REAL NOT NULL,
    PRIMARY KEY(issuer,tenant_id,owner_subject,asset_id,tool_name)
);
CREATE TABLE IF NOT EXISTS extension_bot_tool_scopes (
    issuer TEXT NOT NULL, tenant_id TEXT NOT NULL, owner_subject TEXT NOT NULL,
    bot_id TEXT NOT NULL, asset_id TEXT NOT NULL REFERENCES extension_assets(id),
    generation INTEGER NOT NULL, tools_json TEXT, updated_at REAL NOT NULL,
    PRIMARY KEY(issuer,tenant_id,owner_subject,bot_id,asset_id)
);
CREATE TABLE IF NOT EXISTS extension_runtime_versions (
    id TEXT PRIMARY KEY, issuer TEXT NOT NULL, tenant_id TEXT NOT NULL, owner_subject TEXT NOT NULL,
    asset_id TEXT NOT NULL REFERENCES extension_assets(id), artifact_id TEXT NOT NULL,
    source_version INTEGER NOT NULL, state TEXT NOT NULL, catalog_json TEXT,
    validated_version INTEGER, validated_credentials INTEGER, validated_at REAL, validation_token TEXT,
    created_at REAL NOT NULL, updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_extension_runtime_versions ON extension_runtime_versions(asset_id,created_at);
CREATE TABLE IF NOT EXISTS extension_build_inputs (
    intent_id TEXT PRIMARY KEY, issuer TEXT NOT NULL, tenant_id TEXT NOT NULL, owner_subject TEXT NOT NULL,
    key_id TEXT NOT NULL, ciphertext BLOB NOT NULL, expires_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS extension_oauth_states (
    state_hash TEXT PRIMARY KEY, issuer TEXT NOT NULL, tenant_id TEXT NOT NULL,
    owner_subject TEXT NOT NULL, asset_id TEXT NOT NULL REFERENCES extension_assets(id),
    asset_version INTEGER NOT NULL, key_id TEXT NOT NULL, ciphertext BLOB NOT NULL,
    expires_at REAL NOT NULL, consumed_at REAL,
    status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','exchanging','authorized','failed'))
);
CREATE TABLE IF NOT EXISTS extension_leases (
    issuer TEXT NOT NULL, tenant_id TEXT NOT NULL, owner_subject TEXT NOT NULL,
    resource TEXT NOT NULL, purpose TEXT NOT NULL, lease_id TEXT NOT NULL,
    generation INTEGER NOT NULL, expires_at REAL NOT NULL,
    PRIMARY KEY(issuer,tenant_id,owner_subject,resource,purpose)
);
CREATE INDEX IF NOT EXISTS idx_extension_mcp_budget_leases ON extension_leases(purpose,expires_at,issuer,tenant_id,owner_subject,resource);
CREATE TABLE IF NOT EXISTS extension_oauth_revocations (
    asset_id TEXT PRIMARY KEY REFERENCES extension_assets(id),
    issuer TEXT NOT NULL, tenant_id TEXT NOT NULL, owner_subject TEXT NOT NULL,
    attempt_id TEXT NOT NULL, state TEXT NOT NULL,
    key_id TEXT NOT NULL, ciphertext BLOB NOT NULL,
    outcomes_json TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
    lease_id TEXT, lease_until REAL, retry_at REAL NOT NULL DEFAULT 0,
    expires_at REAL NOT NULL, updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_extension_revocation_owner ON extension_oauth_revocations(state,lease_until,expires_at);
CREATE TABLE IF NOT EXISTS extension_mcp_health (
    issuer TEXT NOT NULL, tenant_id TEXT NOT NULL, owner_subject TEXT NOT NULL,
    asset_id TEXT NOT NULL REFERENCES extension_assets(id),
    asset_version INTEGER NOT NULL, credential_version INTEGER NOT NULL,
    generation INTEGER NOT NULL DEFAULT 1, failures INTEGER NOT NULL DEFAULT 0,
    retry_at REAL NOT NULL DEFAULT 0, opened_until REAL NOT NULL DEFAULT 0,
    probe_id TEXT, probe_until REAL NOT NULL DEFAULT 0,
    window_start REAL NOT NULL DEFAULT 0, starts INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(issuer,tenant_id,owner_subject,asset_id)
);
CREATE TABLE IF NOT EXISTS extension_jobs (
    id TEXT PRIMARY KEY, issuer TEXT NOT NULL, tenant_id TEXT NOT NULL,
    owner_subject TEXT NOT NULL, asset_id TEXT REFERENCES extension_assets(id),
    operation TEXT NOT NULL, state TEXT NOT NULL, payload_json TEXT NOT NULL,
    result_json TEXT, error_code TEXT, lease_id TEXT, lease_until REAL,
    cancel_requested INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL, updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_extension_jobs_state ON extension_jobs(state,lease_until);
CREATE INDEX IF NOT EXISTS idx_extension_pending_imports
ON extension_jobs(issuer,tenant_id,owner_subject,created_at DESC,id DESC)
WHERE operation='import' AND state IN ('queued','running') AND cancel_requested=0;
CREATE INDEX IF NOT EXISTS idx_extension_observation_owner
ON extension_jobs(operation,issuer,tenant_id,owner_subject,asset_id,created_at DESC);
CREATE INDEX IF NOT EXISTS idx_extension_validation_history
ON extension_jobs(issuer,tenant_id,owner_subject,operation,json_extract(payload_json,'$.resource_key'),created_at DESC,id DESC);
CREATE TABLE IF NOT EXISTS extension_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    issuer TEXT NOT NULL, tenant_id TEXT NOT NULL, owner_subject TEXT NOT NULL,
    asset_id TEXT NOT NULL, action TEXT NOT NULL, created_at REAL NOT NULL,
    asset_kind TEXT, asset_name TEXT
);
CREATE INDEX IF NOT EXISTS idx_extension_audit_history
ON extension_audit(issuer,tenant_id,owner_subject,created_at DESC,id DESC);
"""


def scope_values(scope: AuthScope) -> tuple[str, str, str]:
    if not isinstance(scope, AuthScope) or not scope.subject:
        raise ExtensionPermissionError("缺少有效的扩展使用身份")
    values = (scope.issuer, scope.tenant_id, scope.subject)
    if any(not isinstance(value, str) or len(value) > 512 or "\0" in value for value in values):
        raise ExtensionPermissionError("扩展使用身份无效")
    return values


def encode(value: Any, limit: int = 256 * 1024) -> str:
    try:
        text = json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    except (ValueError, TypeError, RecursionError, OverflowError) as exc:
        raise ValueError("扩展数据必须是有效 JSON") from exc
    if len(text.encode("utf-8")) > limit:
        raise ValueError("扩展数据超过大小限制")
    return text


class ExtensionStore:
    def __init__(self, path: str | None = None):
        self.path = database_path(path)
        self.quota_policy = QuotaPolicy.from_environment()
        self._quota_ready = False
        with _schema_lock, self.connection() as connection:
            from .quotas import ACCOUNTING_VERSION
            version = connection.execute("PRAGMA schema_version").fetchone()[0]
            stat = os.stat(self.path)
            key = (os.getpid(), self.path, stat.st_dev, stat.st_ino)
            marker = None
            if _schema_versions.get(key) == (version, ACCOUNTING_VERSION):
                marker = connection.execute("SELECT value FROM extension_storage_meta WHERE key='accounting-version'").fetchone()
            if not marker or marker[0] != ACCOUNTING_VERSION:
                connection.executescript(SCHEMA)
                from .build_schema import SCHEMA as BUILD_SCHEMA
                self._migrate_build_intents(connection)
                connection.executescript(BUILD_SCHEMA)
                self._migrate_audit_names(connection)
                initialize_accounting(connection)
                self._migrate_skill_asset_kind(connection)
                from .package_pins import SCHEMA as PACKAGE_PIN_SCHEMA
                connection.executescript(PACKAGE_PIN_SCHEMA)
                from core.skill_migrations import migrate_validation_targets
                migrate_validation_targets(connection)
                version = connection.execute("PRAGMA schema_version").fetchone()[0]
            _schema_versions[key] = (version, ACCOUNTING_VERSION)
            _schema_versions.move_to_end(key)
            while len(_schema_versions) > 256:
                _schema_versions.popitem(last=False)
        self._quota_ready = True

    @staticmethod
    def _migrate_skill_asset_kind(connection: sqlite3.Connection) -> None:
        """Rename the persisted package discriminator once, without changing IDs.

        ``skill`` was the original storage value for Agent Skills packages. It
        is an internal discriminator, but keeping it would make the split
        between script skills and skill packages leak back into APIs and
        policy code. SQLite cannot alter a CHECK constraint in place, so
        rebuild only this table while foreign-key checks are temporarily
        disabled. Child rows keep the same asset IDs.
        """
        schema = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='extension_assets'"
        ).fetchone()
        if not schema or "'skill'" not in schema[0]:
            return
        connection.execute("PRAGMA foreign_keys = OFF")
        try:
            connection.execute("BEGIN IMMEDIATE")
            # Another process may have migrated while this process waited.
            schema = connection.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name='extension_assets'"
            ).fetchone()
            if not schema or "'skill'" not in schema[0]:
                connection.commit()
                return
            definitions = connection.execute(
                "SELECT sql FROM sqlite_master WHERE tbl_name='extension_assets' "
                "AND type IN ('index','trigger') AND sql IS NOT NULL"
            ).fetchall()
            connection.execute("DROP INDEX IF EXISTS idx_extension_asset_name")
            connection.execute(
                """
                CREATE TABLE extension_assets_new (
                    id TEXT PRIMARY KEY,
                    issuer TEXT NOT NULL, tenant_id TEXT NOT NULL, owner_subject TEXT NOT NULL,
                    kind TEXT NOT NULL CHECK(kind IN ('skill_package','mcp','stdio_template','source')),
                    name TEXT NOT NULL, visibility TEXT NOT NULL CHECK(visibility IN ('personal','shared')),
                    config_json TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1,
                    version INTEGER NOT NULL DEFAULT 1, credential_version INTEGER NOT NULL DEFAULT 0,
                    deleted INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL, updated_at REAL NOT NULL
                )
                """
            )
            connection.execute(
                """
                INSERT INTO extension_assets_new(
                    id,issuer,tenant_id,owner_subject,kind,name,visibility,config_json,
                    enabled,version,credential_version,deleted,created_at,updated_at
                )
                SELECT id,issuer,tenant_id,owner_subject,
                       CASE WHEN kind='skill' THEN 'skill_package' ELSE kind END,
                       name,visibility,config_json,enabled,version,credential_version,
                       deleted,created_at,updated_at
                FROM extension_assets
                """
            )
            connection.execute("DROP TABLE extension_assets")
            connection.execute("ALTER TABLE extension_assets_new RENAME TO extension_assets")
            for definition in definitions:
                connection.execute(definition[0])
            connection.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_extension_asset_name "
                               "ON extension_assets(issuer,tenant_id,owner_subject,kind,name) WHERE deleted=0")
            with suppress(sqlite3.OperationalError):
                connection.execute(
                    "UPDATE extension_audit SET asset_kind='skill_package' WHERE asset_kind='skill'"
                )
            if connection.execute("PRAGMA foreign_key_check").fetchone():
                raise ValueError("技能包迁移外键检查失败")
            connection.commit()
        except BaseException:
            with suppress(Exception):
                connection.rollback()
            raise
        finally:
            connection.execute("PRAGMA foreign_keys = ON")

    @staticmethod
    def _migrate_audit_names(connection: sqlite3.Connection) -> None:
        columns = {row[1] for row in connection.execute("PRAGMA table_info(extension_audit)")}
        if {"asset_kind", "asset_name"} <= columns:
            return
        # Concurrent workers may start against the old schema at the same time.
        # Recheck under the writer lock; no network or user payload is involved.
        connection.execute("BEGIN IMMEDIATE")
        try:
            columns = {row[1] for row in connection.execute("PRAGMA table_info(extension_audit)")}
            for column in ("asset_kind", "asset_name"):
                if column not in columns:
                    connection.execute(f"ALTER TABLE extension_audit ADD COLUMN {column} TEXT")
            connection.execute(
                "UPDATE extension_audit SET (asset_kind,asset_name)=(SELECT a.kind,a.name FROM extension_assets a "
                "WHERE a.id=extension_audit.asset_id AND a.issuer=extension_audit.issuer AND a.tenant_id=extension_audit.tenant_id "
                "AND (a.owner_subject=extension_audit.owner_subject OR a.visibility='shared')) WHERE asset_kind IS NULL"
            )
            connection.commit()
        except BaseException:
            connection.rollback()
            raise

    @staticmethod
    def _migrate_build_intents(connection: sqlite3.Connection) -> None:
        """Add target fields used by safe shared-template runtime repair."""
        if not connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='extension_build_intents'"
        ).fetchone():
            return
        columns = {
            row[1]
            for row in connection.execute("PRAGMA table_info(extension_build_intents)")
        }
        required = {
            "intent_kind": "TEXT NOT NULL DEFAULT 'install'",
            "target_asset_id": "TEXT",
            "target_version": "INTEGER",
        }
        missing = [(column, definition) for column, definition in required.items() if column not in columns]
        if not missing:
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_build_template_recovery "
                "ON extension_build_intents(target_asset_id,intent_kind,state)"
            )
            return
        connection.execute("BEGIN IMMEDIATE")
        try:
            columns = {
                row[1]
                for row in connection.execute("PRAGMA table_info(extension_build_intents)")
            }
            for column, definition in missing:
                if column not in columns:
                    connection.execute(
                        f"ALTER TABLE extension_build_intents ADD COLUMN {column} {definition}"
                    )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_build_template_recovery "
                "ON extension_build_intents(target_asset_id,intent_kind,state)"
            )
            connection.commit()
        except BaseException:
            connection.rollback()
            raise

    @contextmanager
    def connection(self, *, write: bool = False, accounting_only: bool = False) -> Iterator[sqlite3.Connection]:
        connection = open_database(self.path)
        try:
            if write:
                connection.execute("BEGIN IMMEDIATE")
            check_quota = write and self._quota_ready and not accounting_only
            before = offending_usage(connection, self.quota_policy) if check_quota else {}
            yield connection
            if write:
                if check_quota:
                    enforce_quotas(connection, self.quota_policy, before)
                connection.commit()
        except BaseException:
            if connection.in_transaction:
                connection.rollback()
            raise
        finally:
            connection.close()

    @staticmethod
    def _asset(row: sqlite3.Row) -> dict[str, Any]:
        result = dict(row)
        result["config"] = json.loads(result.pop("config_json"))
        result["enabled"] = bool(result["enabled"])
        result.pop("deleted", None)
        return result

    @staticmethod
    def _get(connection: sqlite3.Connection, scope: AuthScope, asset_id: str) -> dict[str, Any]:
        issuer, tenant, subject = scope_values(scope)
        row = connection.execute(
            "SELECT * FROM extension_assets WHERE id=? AND issuer=? AND tenant_id=? AND deleted=0 "
            "AND (owner_subject=? OR visibility='shared')",
            (asset_id, issuer, tenant, subject),
        ).fetchone()
        if row is None:
            raise ExtensionNotFound("扩展不存在或无权访问")
        return ExtensionStore._asset(row)

    @staticmethod
    def _editable(scope: AuthScope, asset: dict[str, Any], admin: bool) -> None:
        if asset["visibility"] == "shared":
            if not admin:
                raise ExtensionPermissionError("只有管理员可以修改共享扩展模板")
        elif asset["owner_subject"] != scope.subject:
            raise ExtensionPermissionError("无权修改其他用户的扩展")

    def _audit(self, connection: sqlite3.Connection, scope: AuthScope, asset_id: str, action: str) -> None:
        asset = connection.execute(
            "SELECT kind,name FROM extension_assets WHERE id=? AND issuer=? AND tenant_id=? AND (owner_subject=? OR visibility='shared')",
            (asset_id, *scope_values(scope)),
        ).fetchone()
        connection.execute(
            "INSERT INTO extension_audit(issuer,tenant_id,owner_subject,asset_id,action,created_at,asset_kind,asset_name) "
            "VALUES(?,?,?,?,?,?,?,?)", (*scope_values(scope), asset_id, action, time.time(),
                                      asset["kind"] if asset else None, asset["name"] if asset else None),
        )
        # Audit capacity is independent of user payload capacity. Recording a
        # completed remote write must never fail because a user filled a package.
        for kind, identity, maximum in (("global", ("", "", ""), self.quota_policy.global_audits),
                                        ("owner", scope_values(scope), self.quota_policy.personal_audits)):
            usage = connection.execute(
                "SELECT audits FROM extension_storage_usage WHERE scope_kind=? AND issuer=? AND tenant_id=? AND owner_subject=?",
                (kind, *identity),
            ).fetchone()
            excess = max(0, (usage[0] if usage else 0) - maximum)
            if excess:
                where = "" if kind == "global" else "WHERE issuer=? AND tenant_id=? AND owner_subject=?"
                values = () if kind == "global" else identity
                connection.execute(f"DELETE FROM extension_audit WHERE id IN (SELECT id FROM extension_audit {where} ORDER BY id LIMIT ?)", (*values, excess))

    def get_asset(self, scope: AuthScope, asset_id: str) -> dict[str, Any]:
        with self.connection() as connection:
            return self._get(connection, scope, asset_id)

    def list_assets(self, scope: AuthScope, kind: str | None = None) -> list[dict[str, Any]]:
        issuer, tenant, subject = scope_values(scope)
        with self.connection() as connection:
            rows = connection.execute(
                "SELECT * FROM extension_assets WHERE issuer=? AND tenant_id=? AND deleted=0 "
                "AND (owner_subject=? OR visibility='shared') AND (? IS NULL OR kind=?) "
                "ORDER BY kind,name,id LIMIT 1000", (issuer, tenant, subject, kind, kind),
            ).fetchall()
            return [self._asset(row) for row in rows]

    def save_asset(
        self, scope: AuthScope, *, kind: str, name: str, config: dict[str, Any],
        visibility: str = "personal", enabled: bool = True, asset_id: str | None = None,
        expected_version: int | None = None, admin: bool = False,
    ) -> dict[str, Any]:
        issuer, tenant, subject = scope_values(scope)
        name = name.strip()
        if not name or len(name) > 128 or any(ord(char) < 32 for char in name):
            raise ValueError("扩展名称必须为 1–128 个可见字符")
        if kind not in {"skill_package", "mcp", "stdio_template", "source"}:
            raise ValueError("未知扩展类型")
        if visibility not in {"personal", "shared"} or (visibility == "shared" and not admin):
            raise ExtensionPermissionError("无权创建共享扩展")
        if kind == "stdio_template" and (visibility != "shared" or not admin):
            raise ExtensionPermissionError("执行模板由管理员管理")
        if not isinstance(config, dict):
            raise ValueError("扩展配置必须为对象")
        payload, now = encode(config), time.time()
        try:
            with self.connection(write=True) as connection:
                if kind == "mcp":
                    self.check_mcp_references(connection, scope, config, visibility)
                if kind == "stdio_template" and connection.execute(
                    "SELECT 1 FROM extension_build_artifacts a JOIN extension_package_builds b ON b.id=a.build_id "
                    "WHERE b.state='collecting' AND json_extract(a.runtime_json,'$.image')=? LIMIT 1",
                    (config.get("image"),),
                ).fetchone():
                    raise ExtensionConflict("此运行环境正在回收，请等待回收完成后重新准备镜像")
                if kind == "source":
                    from .sources import parse_source
                    from .source_access import validate_template
                    checked = parse_source(config)
                    if visibility == "personal":
                        validate_template(self, connection, scope, checked)
                    elif checked.template_id:
                        raise ValueError("共享来源不能引用其他模板")
                if asset_id:
                    current = self._get(connection, scope, asset_id)
                    self._editable(scope, current, admin)
                    if current["kind"] != kind or current["visibility"] != visibility:
                        raise ValueError("扩展类型与归属不能通过更新改变")
                    if kind == "source" and visibility == "personal" and parse_source(current["config"]) != checked:
                        raise ExtensionPermissionError("个人来源定义不能改绑；请从当前模板创建新的个人来源并重新授权")
                    if expected_version is None or current["version"] != expected_version:
                        raise ExtensionConflict("配置已变更，请重新载入后保存")
                    connection.execute(
                        "UPDATE extension_assets SET name=?,config_json=?,enabled=?,version=version+1,updated_at=? "
                        "WHERE id=?", (name, payload, int(enabled), now, asset_id),
                    )
                else:
                    if expected_version not in {None, 0}:
                        raise ExtensionConflict("新扩展不能指定已有版本")
                    asset_id = uuid.uuid4().hex
                    connection.execute(
                        "INSERT INTO extension_assets(id,issuer,tenant_id,owner_subject,kind,name,visibility,"
                        "config_json,enabled,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                        (asset_id, issuer, tenant, "" if visibility == "shared" else subject,
                         kind, name, visibility, payload, int(enabled), now, now),
                    )
                self._audit(connection, scope, asset_id, "save")
                return self._get(connection, scope, asset_id)
        except sqlite3.IntegrityError as exc:
            raise ExtensionConflict("当前作用域已有同名扩展") from exc

    def check_mcp_references(self, connection, scope, config, visibility):
        """Fence template/artifact references in the same write as the asset."""
        if config.get("build_artifact_id"):
            from .builds import PackageBuilds
            PackageBuilds.require_runtime(connection, scope, config["build_artifact_id"])
        if config.get("template_id"):
            from .config import McpConfig, PERSONAL_CLIENT_FIELDS
            template = self._get(connection, scope, config["template_id"])
            if (visibility != "personal" or template["kind"] != "mcp" or template["visibility"] != "shared"
                    or not template["enabled"] or template["version"] != config.get("template_version")):
                raise ExtensionConflict("共享模板已变更，请重新创建个人连接")
            original = McpConfig.model_validate(template["config"]).model_dump(mode="json")
            checked = McpConfig.model_validate(config).model_dump(mode="json")
            if any(checked[key] != value for key, value in original.items() if key not in {"template_id", "template_version"} | PERSONAL_CLIENT_FIELDS):
                raise ExtensionConflict("共享模板定义已变更，请重新创建个人连接")
        if config.get("stdio_template_id"):
            template = self._get(connection, scope, config["stdio_template_id"])
            if (template["kind"] != "stdio_template" or template["visibility"] != "shared" or not template["enabled"]
                    or config.get("stdio_template_version", 0) not in {0, template["version"]}):
                raise ExtensionConflict("stdio 模板已变更，请重新选择执行模板")

    def delete_asset(self, scope: AuthScope, asset_id: str, *, expected_version: int, admin: bool = False) -> None:
        # Deletion must remain possible at the quota boundary. The one bounded
        # audit fact may introduce its actor's usage row (+128 bytes); audit
        # counts are independently capped by _audit, and no user data is added.
        with self.connection(write=True, accounting_only=True) as connection:
            asset = self._get(connection, scope, asset_id)
            self._editable(scope, asset, admin)
            if asset["version"] != expected_version:
                raise ExtensionConflict("扩展版本冲突")
            connection.execute(
                "UPDATE extension_assets SET deleted=1,enabled=0,version=version+1,updated_at=? WHERE id=?",
                (time.time(), asset_id),
            )
            for table in ("extension_secrets", "extension_catalogs", "extension_catalog_revisions", "extension_mcp_health", "extension_oauth_revocations", "extension_bindings", "extension_installs", "extension_bot_templates", "extension_tool_policies", "extension_bot_tool_scopes", "extension_runtime_versions"):
                connection.execute(f"DELETE FROM {table} WHERE asset_id=?", (asset_id,))
            connection.execute("DELETE FROM extension_oauth_states WHERE asset_id=?", (asset_id,))
            connection.execute("DELETE FROM extension_leases WHERE resource=?", (asset_id,))
            connection.execute(
                "UPDATE extension_jobs SET state='cancelled',cancel_requested=1,lease_id=NULL,lease_until=NULL,"
                "result_json=CASE WHEN operation IN ('validation','mcp-input','mcp-watch','mcp-activity') THEN NULL ELSE result_json END,updated_at=? "
                ",payload_json=CASE WHEN operation='mcp-input' THEN json_remove(payload_json,'$.prompt_sealed') ELSE payload_json END "
                "WHERE asset_id=? AND state IN ('queued','running','reconnecting')", (time.time(), asset_id),
            )
            self._audit(connection, scope, asset_id, "delete")

    def referenced_blob_digests(self, *, deleted_after: float) -> set[str]:
        """All live versions, recently deleted versions and recoverable imports.

        The caller holds BundleStore.locked until collection finishes. A single
        SQL statement gives one snapshot; an install never creates a new version.
        """
        with self.connection() as connection:
            rows = connection.execute(
                "SELECT v.digest FROM extension_versions v JOIN extension_assets a ON a.id=v.asset_id "
                "WHERE a.deleted=0 OR a.updated_at>=? "
                "UNION SELECT json_extract(j.payload_json,'$.digest') FROM extension_jobs j "
                "JOIN extension_assets a ON a.id=j.asset_id "
                "WHERE a.deleted=0 AND j.operation='import' AND j.state IN ('queued','running') AND j.cancel_requested=0",
                (deleted_after,),
            ).fetchall()
        import re
        if any(not isinstance(row[0], str) or not re.fullmatch(r"[0-9a-f]{64}", row[0]) for row in rows):
            raise ValueError("技能包引用损坏，已停止文件回收")
        return {row[0] for row in rows}

    def replace_bindings(self, scope: AuthScope, bot_id: str, asset_ids: list[str]) -> None:
        """Caller must authorize the BOT; this layer authorizes every extension."""
        if len(asset_ids) > 100 or len(set(asset_ids)) != len(asset_ids):
            raise ValueError("扩展绑定过多或重复")
        with self.connection(write=True) as connection:
            for asset_id in asset_ids:
                asset = self._get(connection, scope, asset_id)
                if not asset["enabled"] or asset["kind"] not in {"skill_package", "mcp"}:
                    raise ValueError("扩展未启用或不能关联智能体")
            values = scope_values(scope)
            previous = {row[0] for row in connection.execute(
                "SELECT asset_id FROM extension_bindings WHERE issuer=? AND tenant_id=? AND owner_subject=? AND bot_id=?",
                (*values, bot_id),
            )}
            connection.execute(
                "DELETE FROM extension_bindings WHERE issuer=? AND tenant_id=? AND owner_subject=? AND bot_id=?",
                (*values, bot_id),
            )
            connection.executemany(
                "INSERT INTO extension_bindings(issuer,tenant_id,owner_subject,bot_id,asset_id,created_at) "
                "VALUES(?,?,?,?,?,?)", [(*values, bot_id, asset_id, time.time()) for asset_id in asset_ids],
            )
            for asset_id in previous ^ set(asset_ids):
                self._audit(connection, scope, asset_id, "bot.bind" if asset_id in asset_ids else "bot.unbind")

    def list_bindings(self, scope: AuthScope, bot_id: str) -> list[dict[str, Any]]:
        with self.connection() as connection:
            rows = connection.execute(
                "SELECT a.* FROM extension_bindings b JOIN extension_assets a ON a.id=b.asset_id "
                "WHERE b.issuer=? AND b.tenant_id=? AND b.owner_subject=? AND b.bot_id=? "
                "AND a.issuer=b.issuer AND a.tenant_id=b.tenant_id AND a.deleted=0 "
                "AND (a.owner_subject=b.owner_subject OR a.visibility='shared') ORDER BY a.kind,a.name",
                (*scope_values(scope), bot_id),
            ).fetchall()
            return [self._asset(row) for row in rows]

    def add_binding(self, scope: AuthScope, bot_id: str, asset_id: str) -> None:
        """Caller must authorize the BOT; concurrent edits to other bindings are kept."""
        values = scope_values(scope)
        with self.connection(write=True) as connection:
            asset = self._get(connection, scope, asset_id)
            if not asset["enabled"] or asset["kind"] not in {"skill_package", "mcp"}:
                raise ValueError("扩展未启用或不能关联智能体")
            previous = {row[0] for row in connection.execute(
                "SELECT asset_id FROM extension_bindings WHERE issuer=? AND tenant_id=? AND owner_subject=? AND bot_id=?",
                (*values, bot_id),
            )}
            if asset_id in previous:
                return
            if len(previous) >= 100:
                raise ValueError("当前智能体的个人扩展关联已达到上限")
            connection.execute(
                "INSERT INTO extension_bindings(issuer,tenant_id,owner_subject,bot_id,asset_id,created_at) VALUES(?,?,?,?,?,?)",
                (*values, bot_id, asset_id, time.time()),
            )
            self._audit(connection, scope, asset_id, "bot.bind")

    def remove_binding(self, scope: AuthScope, bot_id: str, asset_id: str) -> None:
        with self.connection(write=True) as connection:
            self._get(connection, scope, asset_id)
            removed = connection.execute(
                "DELETE FROM extension_bindings WHERE issuer=? AND tenant_id=? AND owner_subject=? AND bot_id=? AND asset_id=?",
                (*scope_values(scope), bot_id, asset_id),
            ).rowcount
            if removed:
                self._audit(connection, scope, asset_id, "bot.unbind")

    def replace_bot_templates(self, scope: AuthScope, bot_id: str, asset_ids: list[str]) -> None:
        """Caller must authorize editing the BOT definition, not only using it."""
        if len(asset_ids) > 100 or len(set(asset_ids)) != len(asset_ids):
            raise ValueError("公共模板绑定过多或重复")
        with self.connection(write=True) as connection:
            for asset_id in asset_ids:
                asset = self._get(connection, scope, asset_id)
                if asset["visibility"] != "shared" or not asset["enabled"] or asset["kind"] not in {"skill_package", "mcp"}:
                    raise ValueError("智能体公共配置只能引用启用的共享模板")
            previous = {row[0] for row in connection.execute(
                "SELECT asset_id FROM extension_bot_templates WHERE issuer=? AND tenant_id=? AND bot_id=?",
                (scope.issuer, scope.tenant_id, bot_id),
            )}
            connection.execute("DELETE FROM extension_bot_templates WHERE issuer=? AND tenant_id=? AND bot_id=?", (scope.issuer, scope.tenant_id, bot_id))
            connection.executemany(
                "INSERT INTO extension_bot_templates(issuer,tenant_id,bot_id,asset_id,created_at) VALUES(?,?,?,?,?)",
                [(scope.issuer, scope.tenant_id, bot_id, asset_id, time.time()) for asset_id in asset_ids],
            )
            for asset_id in previous ^ set(asset_ids):
                self._audit(connection, scope, asset_id, "bot.template.bind" if asset_id in asset_ids else "bot.template.unbind")

    def add_bot_template(self, scope: AuthScope, bot_id: str, asset_id: str) -> None:
        """Caller must authorize editing the BOT definition, not only using it."""
        with self.connection(write=True) as connection:
            asset = self._get(connection, scope, asset_id)
            if asset["visibility"] != "shared" or not asset["enabled"] or asset["kind"] not in {"skill_package", "mcp"}:
                raise ValueError("智能体公共配置只能引用启用的共享模板")
            previous = {row[0] for row in connection.execute(
                "SELECT asset_id FROM extension_bot_templates WHERE issuer=? AND tenant_id=? AND bot_id=?",
                (scope.issuer, scope.tenant_id, bot_id),
            )}
            if asset_id in previous:
                return
            if len(previous) >= 100:
                raise ValueError("公共模板绑定过多或重复")
            connection.execute(
                "INSERT INTO extension_bot_templates(issuer,tenant_id,bot_id,asset_id,created_at) VALUES(?,?,?,?,?)",
                (scope.issuer, scope.tenant_id, bot_id, asset_id, time.time()),
            )
            self._audit(connection, scope, asset_id, "bot.template.bind")

    def remove_bot_template(self, scope: AuthScope, bot_id: str, asset_id: str) -> None:
        with self.connection(write=True) as connection:
            self._get(connection, scope, asset_id)
            removed = connection.execute(
                "DELETE FROM extension_bot_templates WHERE issuer=? AND tenant_id=? AND bot_id=? AND asset_id=?",
                (scope.issuer, scope.tenant_id, bot_id, asset_id),
            ).rowcount
            if removed:
                self._audit(connection, scope, asset_id, "bot.template.unbind")

    def delete_bot_bindings(self, bot_id: str) -> None:
        """Remove all extension associations and tool-scope filters for a deleted bot."""
        if not bot_id:
            return
        with self.connection(write=True) as connection:
            connection.execute("DELETE FROM extension_bindings WHERE bot_id=?", (bot_id,))
            connection.execute("DELETE FROM extension_bot_templates WHERE bot_id=?", (bot_id,))
            connection.execute("DELETE FROM extension_bot_tool_scopes WHERE bot_id=?", (bot_id,))

    def list_bot_templates(self, scope: AuthScope, bot_id: str) -> list[dict[str, Any]]:
        with self.connection() as connection:
            return [self._asset(row) for row in connection.execute(
                "SELECT a.* FROM extension_bot_templates b JOIN extension_assets a ON a.id=b.asset_id "
                "WHERE b.issuer=? AND b.tenant_id=? AND b.bot_id=? AND a.issuer=b.issuer AND a.tenant_id=b.tenant_id "
                "AND a.visibility='shared' AND a.deleted=0 ORDER BY a.kind,a.name", (scope.issuer, scope.tenant_id, bot_id),
            ).fetchall()]

    def acquire_lease(self, scope: AuthScope, resource: str, purpose: str, *, ttl: float = 60) -> dict[str, Any] | None:
        if not 1 <= ttl <= 3600 or not resource or not purpose:
            raise ValueError("租约参数无效")
        lease_id = uuid.uuid4().hex
        values = (*scope_values(scope), resource, purpose)
        with self.connection(write=True) as connection:
            now = time.time()
            row = connection.execute(
                "SELECT * FROM extension_leases WHERE issuer=? AND tenant_id=? AND owner_subject=? "
                "AND resource=? AND purpose=?", values,
            ).fetchone()
            if row and row["expires_at"] > now:
                return None
            generation = int(row["generation"]) + 1 if row else 1
            connection.execute(
                "INSERT INTO extension_leases(issuer,tenant_id,owner_subject,resource,purpose,lease_id,generation,expires_at) "
                "VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(issuer,tenant_id,owner_subject,resource,purpose) "
                "DO UPDATE SET lease_id=excluded.lease_id,generation=excluded.generation,expires_at=excluded.expires_at",
                (*values, lease_id, generation, now + ttl),
            )
            return {"lease_id": lease_id, "generation": generation, "expires_at": now + ttl}

    def release_lease(self, scope: AuthScope, resource: str, purpose: str, lease_id: str) -> bool:
        with self.connection(write=True) as connection:
            result = connection.execute(
                "UPDATE extension_leases SET expires_at=? WHERE issuer=? AND tenant_id=? AND owner_subject=? "
                "AND resource=? AND purpose=? AND lease_id=?",
                (time.time(), *scope_values(scope), resource, purpose, lease_id),
            )
            return result.rowcount == 1

    def renew_lease(self, scope: AuthScope, resource: str, purpose: str, lease_id: str, *, ttl: float = 60) -> bool:
        if not 1 <= ttl <= 3600:
            raise ValueError("租约时限无效")
        with self.connection(write=True) as connection:
            now = time.time()
            result = connection.execute(
                "UPDATE extension_leases SET expires_at=? WHERE issuer=? AND tenant_id=? AND owner_subject=? "
                "AND resource=? AND purpose=? AND lease_id=? AND expires_at>?",
                (now + ttl, *scope_values(scope), resource, purpose, lease_id, now),
            )
            return result.rowcount == 1

    def publish_version(
        self, scope: AuthScope, asset_id: str, *, digest: str, manifest: dict[str, Any],
        blob_uri: str, expected_version: int, admin: bool = False, job: tuple[str, str] | None = None,
    ) -> dict[str, Any]:
        """Publish metadata only after the caller has committed an immutable blob."""
        import re
        if not re.fullmatch(r"[0-9a-f]{64}", digest) or not blob_uri.startswith("sha256:") or blob_uri[7:] != digest:
            raise ValueError("扩展内容摘要或不可变地址无效")
        payload = encode(manifest)
        with self.connection(write=True) as connection:
            asset = self._get(connection, scope, asset_id)
            self._editable(scope, asset, admin)
            if job:
                active = connection.execute(
                    "SELECT result_json FROM extension_jobs WHERE id=? AND lease_id=? AND state='running' AND cancel_requested=0 AND lease_until>? "
                    "AND issuer=? AND tenant_id=? AND owner_subject=? AND asset_id=?",
                    (*job, time.time(), *scope_values(scope), asset_id),
                ).fetchone()
                if active is None:
                    raise ExtensionConflict("导入任务已取消或租约失效")
                result = json.loads(active["result_json"] or "null")
                publication = result.get("publication", {}) if isinstance(result, dict) else {}
                if not isinstance(publication, dict):
                    publication = {}
                if publication.get("digest") == digest:
                    committed = connection.execute(
                        "SELECT * FROM extension_versions WHERE id=? AND asset_id=? AND digest=?",
                        (publication.get("version_id"), asset_id, digest),
                    ).fetchone()
                    if committed is not None:
                        return self._version(committed)
            # Historically corrupt non-object manifests belong to the inventory
            # recovery path; do not turn this source check into AttributeError.
            provenance = manifest.get("source", {}) if isinstance(manifest, dict) else {}
            if not isinstance(provenance, dict):
                raise ValueError("技能来源清单无效")
            if provenance.get("source_asset_id"):
                from .source_access import current_source
                if type(provenance.get("source_version")) is not int:
                    raise ValueError("技能来源版本无效")
                current_source(self, connection, scope, provenance["source_asset_id"], provenance["source_version"])
            if asset["kind"] != "skill_package" or asset["version"] != expected_version:
                raise ExtensionConflict("技能版本已变更")
            existing = connection.execute(
                "SELECT * FROM extension_versions WHERE asset_id=? AND digest=?", (asset_id, digest),
            ).fetchone()
            if existing is not None:
                latest = connection.execute(
                    "SELECT id,created_at FROM extension_versions WHERE asset_id=? ORDER BY created_at DESC,id DESC LIMIT 1",
                    (asset_id,),
                ).fetchone()
                if latest is not None and latest["id"] != existing["id"]:
                    # Republishing historical content (for example an edit
                    # reverted to an earlier SKILL.md) is a new publication:
                    # the immutable row becomes latest again and the asset
                    # revision advances, so later CAS edits start from it.
                    connection.execute(
                        "UPDATE extension_versions SET created_at=? WHERE id=?",
                        (max(time.time(), float(latest["created_at"]) + 1e-6), existing["id"]),
                    )
                    self._advance_published_asset(connection, scope, asset, manifest)
                    existing = connection.execute("SELECT * FROM extension_versions WHERE id=?", (existing["id"],)).fetchone()
                # Identical content to the current latest stays a no-op; a job
                # receipt keeps crash recovery from republishing it again.
                if job:
                    connection.execute("UPDATE extension_jobs SET result_json=? WHERE id=? AND lease_id=?",
                                       (encode({"publication": {"digest": digest, "version_id": existing["id"]}}), *job))
                return self._version(existing)
            if connection.execute("SELECT count(*) FROM extension_versions WHERE asset_id=?", (asset_id,)).fetchone()[0] >= 100:
                raise ValueError("每个技能最多保留 100 个版本，请先归档")
            version_id = uuid.uuid4().hex
            connection.execute(
                "INSERT INTO extension_versions(id,asset_id,digest,manifest_json,blob_uri,created_at) "
                "VALUES(?,?,?,?,?,?)",
                (version_id, asset_id, digest, payload, blob_uri, time.time()),
            )
            row = connection.execute(
                "SELECT * FROM extension_versions WHERE asset_id=? AND digest=?", (asset_id, digest),
            ).fetchone()
            self._advance_published_asset(connection, scope, asset, manifest)
            if job:
                # Exact crash-recovery receipt, committed atomically with the
                # version. A historical digest alone is never such a receipt.
                connection.execute("UPDATE extension_jobs SET result_json=? WHERE id=? AND lease_id=?",
                                   (encode({"publication": {"digest": digest, "version_id": row["id"]}}), *job))
            return self._version(row)

    def _advance_published_asset(self, connection: sqlite3.Connection, scope: AuthScope,
                                 asset: dict[str, Any], manifest: Any) -> None:
        config = dict(asset["config"])
        description = manifest.get("description") if isinstance(manifest, dict) else None
        if isinstance(description, str):
            config["description"] = description
        connection.execute(
            "UPDATE extension_assets SET config_json=?,version=version+1,updated_at=? WHERE id=?",
            (encode(config), time.time(), asset["id"]),
        )
        self._audit(connection, scope, asset["id"], "version.publish")

    @staticmethod
    def _version(row: sqlite3.Row) -> dict[str, Any]:
        result = dict(row)
        result["manifest"] = json.loads(result.pop("manifest_json"))
        return result

    def list_versions(self, scope: AuthScope, asset_id: str) -> list[dict[str, Any]]:
        with self.connection() as connection:
            self._get(connection, scope, asset_id)
            return [self._version(row) for row in connection.execute(
                "SELECT * FROM extension_versions WHERE asset_id=? ORDER BY created_at DESC,id DESC LIMIT 200",
                (asset_id,),
            ).fetchall()]

    def archive_version(self, scope: AuthScope, asset_id: str, version_id: str, *, admin: bool = False) -> dict[str, Any]:
        """Remove one unreferenced historical package version.

        The latest package, installed versions and active validation/import
        jobs remain pinned. Physical blob ownership is released by the normal
        retention scan after this metadata reference is gone.
        """
        with self.connection(write=True, accounting_only=True) as connection:
            asset = self._get(connection, scope, asset_id)
            self._editable(scope, asset, admin)
            row = connection.execute(
                "SELECT * FROM extension_versions WHERE id=? AND asset_id=?", (version_id, asset_id),
            ).fetchone()
            if row is None:
                raise ExtensionNotFound("技能版本不存在")
            latest = connection.execute(
                "SELECT id FROM extension_versions WHERE asset_id=? ORDER BY created_at DESC,id DESC LIMIT 1",
                (asset_id,),
            ).fetchone()
            if latest and latest["id"] == version_id:
                raise ExtensionConflict("不能归档当前技能版本")
            if connection.execute(
                "SELECT 1 FROM extension_installs WHERE asset_id=? AND version_id=? LIMIT 1",
                (asset_id, version_id),
            ).fetchone():
                raise ExtensionConflict("该技能版本仍被安装使用，不能归档")
            connection.execute("DELETE FROM extension_package_run_pins WHERE expires_at<=?", (time.time(),))
            if connection.execute(
                "SELECT 1 FROM extension_package_run_pins WHERE version_id=? LIMIT 1", (version_id,),
            ).fetchone():
                raise ExtensionConflict("该技能包版本仍被在途任务固定，不能归档")
            if connection.execute(
                "SELECT 1 FROM extension_jobs WHERE asset_id=? AND state IN ('queued','running','reconnecting') "
                "AND (json_extract(payload_json,'$.version_id')=? OR json_extract(payload_json,'$.target.version_id')=? "
                "OR json_extract(payload_json,'$.digest')=?) LIMIT 1",
                (asset_id, version_id, version_id, row["digest"]),
            ).fetchone():
                raise ExtensionConflict("该技能版本仍被活动任务固定，不能归档")
            connection.execute("DELETE FROM extension_versions WHERE id=? AND asset_id=?", (version_id, asset_id))
            self._audit(connection, scope, asset_id, "version.archive")
            return {"asset_id": asset_id, "version_id": version_id, "digest": row["digest"]}

    def install_version(
        self, scope: AuthScope, asset_id: str, version_id: str, *, expected_generation: int,
        enabled: bool = True,
    ) -> dict[str, Any]:
        with self.connection(write=True) as connection:
            asset = self._get(connection, scope, asset_id)
            if not asset["enabled"] or asset["kind"] != "skill_package":
                raise ValueError("此扩展不能安装")
            version = connection.execute(
                "SELECT id FROM extension_versions WHERE id=? AND asset_id=?", (version_id, asset_id),
            ).fetchone()
            if version is None:
                raise ExtensionNotFound("技能版本不存在")
            identity = scope_values(scope)
            current = connection.execute(
                "SELECT generation FROM extension_installs WHERE issuer=? AND tenant_id=? AND owner_subject=? AND asset_id=?",
                (*identity, asset_id),
            ).fetchone()
            generation = current["generation"] if current else 0
            if generation != expected_generation:
                raise ExtensionConflict("安装版本已变更，请重新载入")
            connection.execute(
                "INSERT INTO extension_installs(issuer,tenant_id,owner_subject,asset_id,version_id,enabled,generation,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(issuer,tenant_id,owner_subject,asset_id) DO UPDATE SET "
                "version_id=excluded.version_id,enabled=excluded.enabled,generation=excluded.generation,updated_at=excluded.updated_at",
                (*identity, asset_id, version_id, int(enabled), generation + 1, time.time()),
            )
            self._audit(connection, scope, asset_id, "version.install")
        return self.get_install(scope, asset_id)

    def get_install(self, scope: AuthScope, asset_id: str, *, connection=None) -> dict[str, Any]:
        with nullcontext(connection) if connection is not None else self.connection() as connection:
            asset = self._get(connection, scope, asset_id)
            row = connection.execute(
                "SELECT i.*,v.digest,v.manifest_json,v.blob_uri FROM extension_installs i "
                "JOIN extension_versions v ON v.id=i.version_id AND v.asset_id=i.asset_id "
                "WHERE i.issuer=? AND i.tenant_id=? AND i.owner_subject=? AND i.asset_id=?",
                (*scope_values(scope), asset_id),
            ).fetchone()
            if row is None:
                raise ExtensionNotFound("尚未安装此技能")
            result = self._version(row)
            result["enabled"] = bool(result["enabled"]) and asset["enabled"]
            return result

    def uninstall(self, scope: AuthScope, asset_id: str, *, expected_generation: int) -> None:
        with self.connection(write=True) as connection:
            self._get(connection, scope, asset_id)
            identity = scope_values(scope)
            result = connection.execute(
                "DELETE FROM extension_installs WHERE issuer=? AND tenant_id=? AND owner_subject=? AND asset_id=? AND generation=?",
                (*identity, asset_id, expected_generation),
            )
            if not result.rowcount:
                raise ExtensionConflict("安装状态已变更")
            connection.execute(
                "DELETE FROM extension_bindings WHERE issuer=? AND tenant_id=? AND owner_subject=? AND asset_id=?", (*identity, asset_id),
            )
            self._audit(connection, scope, asset_id, "uninstall")

    def catalog_revision(self, scope: AuthScope, asset_id: str) -> int:
        with self.connection() as connection:
            self._get(connection, scope, asset_id)
            row = connection.execute(
                "SELECT revision FROM extension_catalog_revisions WHERE issuer=? AND tenant_id=? AND owner_subject=? AND asset_id=?",
                (*scope_values(scope), asset_id),
            ).fetchone()
            return row[0] if row else 0

    def save_catalog(self, scope: AuthScope, asset_id: str, catalog: dict[str, Any], *, version: int, credential_version: int,
                     revision: int | None = None, connection=None) -> None:
        payload = encode(catalog, limit=2 * 1024 * 1024)
        with nullcontext(connection) if connection is not None else self.connection(write=True) as connection:
            asset = self._get(connection, scope, asset_id)
            if not asset["enabled"] or asset["version"] != version or asset["credential_version"] != credential_version:
                raise ExtensionConflict("连接已变更，丢弃过期目录响应")
            current = connection.execute(
                "SELECT revision FROM extension_catalog_revisions WHERE issuer=? AND tenant_id=? AND owner_subject=? AND asset_id=?",
                (*scope_values(scope), asset_id),
            ).fetchone()
            current_revision = current[0] if current else 0
            if revision is not None and revision != current_revision:
                raise ExtensionConflict("同步期间目录再次变化，请重新同步")
            connection.execute(
                "INSERT INTO extension_catalog_revisions(issuer,tenant_id,owner_subject,asset_id,revision,acknowledged) VALUES(?,?,?,?,?,?) "
                "ON CONFLICT(issuer,tenant_id,owner_subject,asset_id) DO UPDATE SET acknowledged=excluded.acknowledged",
                (*scope_values(scope), asset_id, current_revision, current_revision),
            )
            connection.execute(
                "INSERT INTO extension_catalogs(issuer,tenant_id,owner_subject,asset_id,asset_version,credential_version,value_json,synced_at) "
                "VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(issuer,tenant_id,owner_subject,asset_id) DO UPDATE SET "
                "asset_version=excluded.asset_version,credential_version=excluded.credential_version,value_json=excluded.value_json,synced_at=excluded.synced_at",
                (*scope_values(scope), asset_id, version, credential_version, payload, time.time()),
            )
            self._audit(connection, scope, asset_id, "catalog.sync")

    def get_catalog(self, scope: AuthScope, asset_id: str, *, connection=None) -> dict[str, Any]:
        with nullcontext(connection) if connection is not None else self.connection() as connection:
            asset = self._get(connection, scope, asset_id)
            row = connection.execute(
                "SELECT * FROM extension_catalogs WHERE issuer=? AND tenant_id=? AND owner_subject=? AND asset_id=?",
                (*scope_values(scope), asset_id),
            ).fetchone()
            if row is None:
                return {"stale": True, "catalog": None, "synced_at": None}
            revision = connection.execute(
                "SELECT revision,acknowledged FROM extension_catalog_revisions WHERE issuer=? AND tenant_id=? AND owner_subject=? AND asset_id=?",
                (*scope_values(scope), asset_id),
            ).fetchone()
            return {
                "stale": row["asset_version"] != asset["version"] or row["credential_version"] != asset["credential_version"] or not asset["enabled"]
                         or bool(revision and revision[0] != revision[1]),
                "catalog": json.loads(row["value_json"]), "synced_at": row["synced_at"],
            }

    def tool_policy(self, scope: AuthScope, asset_id: str, tool_name: str) -> dict[str, Any] | None:
        with self.connection() as connection:
            self._get(connection, scope, asset_id)
            row = connection.execute(
                "SELECT * FROM extension_tool_policies WHERE issuer=? AND tenant_id=? AND owner_subject=? AND asset_id=? AND tool_name=?",
                (*scope_values(scope), asset_id, tool_name),
            ).fetchone()
            return self._public_policy(row) if row else None

    @staticmethod
    def _public_policy(row) -> dict:
        result = {key: row[key] for key in ("asset_id", "tool_name", "schema_digest", "enabled", "require_approval", "risk")}
        result.update(enabled=bool(result["enabled"]), require_approval=bool(result["require_approval"]))
        return result

    def tool_policies(self, scope: AuthScope, asset_id: str) -> dict[str, dict]:
        with self.connection() as connection:
            self._get(connection, scope, asset_id)
            rows = connection.execute(
                "SELECT asset_id,tool_name,schema_digest,enabled,require_approval,risk FROM extension_tool_policies "
                "WHERE issuer=? AND tenant_id=? AND owner_subject=? AND asset_id=?",
                (*scope_values(scope), asset_id),
            ).fetchall()
            return {row["tool_name"]: self._public_policy(row) for row in rows}

    def set_tool_policy(
        self, scope: AuthScope, asset_id: str, tool_name: str, *, schema_digest: str,
        enabled: bool, require_approval: bool, risk: str,
    ) -> None:
        self.set_tool_policies(scope, asset_id, {tool_name: {
            "schema_digest": schema_digest, "enabled": enabled, "require_approval": require_approval, "risk": risk,
        }})

    def set_tool_policies(self, scope: AuthScope, asset_id: str, policies: dict[str, dict[str, Any]], *,
                          expected_version: int | None = None, bot_id: str | None = None) -> None:
        """Save a reviewed selection and optionally add one personal binding.

        The API authorizes bot_id before entering here. Validation, policies and
        the binding share one short transaction; unrelated bindings survive.
        """
        import hashlib
        if not isinstance(policies, dict) or len(policies) > 512:
            raise ValueError("工具策略无效")
        for tool_name, policy in policies.items():
            if (not isinstance(tool_name, str) or not 1 <= len(tool_name) <= 256
                    or policy.get("risk") not in {"read", "write", "destructive"}
                    or any(type(policy.get(field)) is not bool for field in ("enabled", "require_approval"))):
                raise ValueError("工具策略无效")
            if policy["risk"] != "read" and not policy["require_approval"]:
                raise ValueError("写入或破坏性工具必须逐次确认")
        with self.connection(write=True) as connection:
            asset = self._get(connection, scope, asset_id)
            if asset["kind"] != "mcp" or not asset["enabled"]:
                raise ExtensionConflict("连接未启用或已变化")
            if expected_version is not None and asset["version"] != expected_version:
                raise ExtensionConflict("连接已变更，请检查当前配置后重试")
            if bot_id is not None and asset["visibility"] != "personal":
                raise ExtensionPermissionError("请先从共享模板创建个人连接")
            row = connection.execute(
                "SELECT * FROM extension_catalogs WHERE issuer=? AND tenant_id=? AND owner_subject=? AND asset_id=?",
                (*scope_values(scope), asset_id),
            ).fetchone()
            if row is None or row["asset_version"] != asset["version"] or row["credential_version"] != asset["credential_version"]:
                raise ExtensionConflict("请先同步当前连接的工具目录")
            revision = connection.execute(
                "SELECT revision,acknowledged FROM extension_catalog_revisions WHERE issuer=? AND tenant_id=? AND owner_subject=? AND asset_id=?",
                (*scope_values(scope), asset_id),
            ).fetchone()
            if revision and revision[0] != revision[1]:
                raise ExtensionConflict("目录变化后必须先重新同步再审核工具")
            tools = json.loads(row["value_json"]).get("tools", [])
            definitions = {tool["name"]: tool for tool in tools}
            previous_policies = {row["tool_name"]: dict(row) for row in connection.execute(
                "SELECT tool_name,enabled,require_approval,risk,schema_digest FROM extension_tool_policies "
                "WHERE issuer=? AND tenant_id=? AND owner_subject=? AND asset_id=?", (*scope_values(scope), asset_id),
            )}
            for tool_name, policy in policies.items():
                definition = definitions.get(tool_name)
                if definition is None or hashlib.sha256(encode(definition).encode()).hexdigest() != policy["schema_digest"]:
                    raise ExtensionConflict("工具定义已变更，请重新检查后授权")
                previous_policy = previous_policies.get(tool_name)
                if previous_policy and all(previous_policy[key] == policy[key] for key in ("enabled", "require_approval", "risk", "schema_digest")):
                    continue
                connection.execute(
                    "INSERT INTO extension_tool_policies(issuer,tenant_id,owner_subject,asset_id,tool_name,enabled,require_approval,risk,schema_digest,updated_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(issuer,tenant_id,owner_subject,asset_id,tool_name) DO UPDATE SET "
                    "enabled=excluded.enabled,require_approval=excluded.require_approval,risk=excluded.risk,schema_digest=excluded.schema_digest,updated_at=excluded.updated_at",
                    (*scope_values(scope), asset_id, tool_name, int(policy["enabled"]), int(policy["require_approval"]), policy["risk"], policy["schema_digest"], time.time()),
                )
                self._audit(connection, scope, asset_id, "tool.policy")
            if bot_id is not None:
                previous = {row[0] for row in connection.execute(
                    "SELECT asset_id FROM extension_bindings WHERE issuer=? AND tenant_id=? AND owner_subject=? AND bot_id=?",
                    (*scope_values(scope), bot_id),
                )}
                if asset_id not in previous:
                    if len(previous) >= 100:
                        raise ValueError("当前智能体的个人扩展关联已达到上限")
                    connection.execute(
                        "INSERT INTO extension_bindings(issuer,tenant_id,owner_subject,bot_id,asset_id,created_at) VALUES(?,?,?,?,?,?)",
                        (*scope_values(scope), bot_id, asset_id, time.time()),
                    )
                    self._audit(connection, scope, asset_id, "bot.bind")

    def create_job(self, scope: AuthScope, operation: str, payload: dict[str, Any], *, asset_id: str | None = None) -> dict[str, Any]:
        if operation not in {"import", "install", "uninstall", "sync"}:
            raise ValueError("未知扩展任务")
        job_id, now, text = uuid.uuid4().hex, time.time(), encode(payload)
        with self.connection(write=True) as connection:
            if asset_id:
                self._get(connection, scope, asset_id)
            connection.execute(
                "INSERT INTO extension_jobs(id,issuer,tenant_id,owner_subject,asset_id,operation,state,payload_json,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,'queued',?,?,?)", (job_id, *scope_values(scope), asset_id, operation, text, now, now),
            )
        return self.get_job(scope, job_id)

    def get_job(self, scope: AuthScope, job_id: str) -> dict[str, Any]:
        with self.connection() as connection:
            row = connection.execute(
                "SELECT * FROM extension_jobs WHERE id=? AND issuer=? AND tenant_id=? AND owner_subject=?",
                (job_id, *scope_values(scope)),
            ).fetchone()
            if row is None:
                raise ExtensionNotFound("扩展任务不存在")
            result = dict(row)
            result["payload"] = json.loads(result.pop("payload_json"))
            result["result"] = json.loads(result.pop("result_json") or "null")
            return result

    @staticmethod
    def public_job(job: dict[str, Any]) -> dict[str, Any]:
        """Safe generic job facts; operation-specific APIs provide richer views."""
        value = {key: job[key] for key in ("id", "asset_id", "operation", "state", "error_code", "cancel_requested", "created_at", "updated_at")}
        result = job.get("result")
        if isinstance(result, dict):
            value["result"] = {key: result[key] for key in ("asset_id", "version_id", "digest") if key in result}
        return value

    def list_jobs(self, scope: AuthScope, *, limit: int = 25, cursor: str | None = None, active_only: bool = False) -> dict[str, Any]:
        if type(limit) is not int or not 1 <= limit <= 50:
            raise ValueError("任务分页大小必须为 1–50")
        values = [*scope_values(scope)]
        after = ""
        if cursor:
            try:
                import re
                if len(cursor) > 256:
                    raise ValueError
                timestamp, job_id = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
                if type(timestamp) not in (float, int) or not math.isfinite(timestamp) or not isinstance(job_id, str) or not re.fullmatch(r"[0-9a-f]{32}", job_id):
                    raise ValueError
            except (ValueError, TypeError, UnicodeError, OverflowError):
                raise ValueError("任务分页游标无效") from None
            after = " AND (j.created_at<? OR (j.created_at=? AND j.id<?))"
            values.extend((timestamp, timestamp, job_id))
        pending = " AND j.state IN ('queued','running') AND j.cancel_requested=0" if active_only else ""
        with self.connection() as connection:
            rows = connection.execute(
                "SELECT j.id,j.asset_id,j.operation,j.state,j.error_code,j.cancel_requested,j.created_at,j.updated_at,j.lease_until,"
                "a.name AS asset_name,a.deleted AS asset_deleted,"
                "json_extract(j.payload_json,'$.manifest.name') AS imported_name,"
                "json_extract(j.payload_json,'$.manifest.source.type') AS source_type,"
                "(SELECT count(*) FROM json_each(j.payload_json,'$.manifest.files')) AS file_count,"
                "json_extract(j.result_json,'$.version_id') AS version_id,"
                "json_extract(j.payload_json,'$.digest') AS digest "
                "FROM extension_jobs j LEFT JOIN extension_assets a ON a.id=j.asset_id "
                "WHERE j.issuer=? AND j.tenant_id=? AND j.owner_subject=? AND j.operation='import'" + pending + after + " ORDER BY j.created_at DESC,j.id DESC LIMIT ?",
                (*values, limit + 1),
            ).fetchall()
        now = time.time()
        jobs = []
        for row in rows[:limit]:
            item = {key: row[key] for key in ("id", "asset_id", "asset_name", "operation", "state", "error_code", "created_at", "updated_at")}
            item["asset_name"] = row["imported_name"] or row["asset_name"]
            item["asset_status"] = "deleted" if row["asset_deleted"] else "available" if row["asset_deleted"] == 0 else "unavailable"
            item.update({key: row[key] for key in ("source_type", "file_count", "version_id", "digest")})
            pending = row["state"] in {"queued", "running"} and not row["cancel_requested"]
            item["can_resume"] = bool(pending and row["operation"] == "import" and row["asset_deleted"] == 0
                                      and (row["state"] == "queued" or (row["lease_until"] or 0) <= now))
            item["can_cancel"] = bool(pending)
            jobs.append(item)
        next_cursor = None
        if len(rows) > limit:
            row = rows[limit - 1]
            next_cursor = base64.urlsafe_b64encode(encode([row["created_at"], row["id"]]).encode()).decode().rstrip("=")
        return {"jobs": jobs, "next_cursor": next_cursor}

    def list_history(self, scope: AuthScope, *, limit: int = 25, cursor: str | None = None,
                     family: str | None = None) -> dict[str, Any]:
        """Personal operation facts and job outcomes, never payloads or remote bodies."""
        import re
        if type(limit) is not int or not 1 <= limit <= 50 or family not in {None, "skill_package", "mcp"}:
            raise ValueError("操作记录分页或类型无效")
        timestamp, record_id = None, None
        if cursor:
            try:
                if len(cursor) > 256:
                    raise ValueError
                timestamp, record_id = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
                if (type(timestamp) not in (float, int) or not math.isfinite(timestamp)
                        or not isinstance(record_id, str) or not re.fullmatch(r"(?:a:[0-9]{20}|j:[0-9a-f]{32})", record_id)):
                    raise ValueError
            except (ValueError, TypeError, UnicodeError, OverflowError):
                raise ValueError("操作记录分页游标无效") from None
        identity = scope_values(scope)
        rows = []
        with self.connection() as connection:
            # Read two bounded indexed pages, then merge at most 102 safe rows.
            # Full identity fences both the event and its optional asset name.
            for table, prefix, fields, kind in (
                ("extension_audit", "a:", "e.action,'recorded' AS state,NULL AS error_code,NULL AS lease_until,NULL AS expires_at", "coalesce(e.asset_kind,a.kind)"),
                ("extension_jobs", "j:", "e.operation AS action,e.state,e.error_code,e.lease_until,json_extract(e.payload_json,'$.expires_at') AS expires_at",
                 "coalesce(a.kind,CASE WHEN e.operation='validation' THEN 'skill_package' WHEN e.operation LIKE 'mcp-%' THEN 'mcp' END)"),
            ):
                key = "'a:'||printf('%020d',e.id)" if prefix == "a:" else "'j:'||e.id"
                asset_name = "coalesce(e.asset_name,a.name)" if prefix == "a:" else "a.name"
                params = [*identity]
                after = ""
                if timestamp is not None:
                    after = f" AND (e.created_at<? OR (e.created_at=? AND {key}<?))"
                    params.extend((timestamp, timestamp, record_id))
                if family:
                    after += f" AND {kind} IN (?,?)"
                    params.extend((family, "source" if family == "skill_package" else "stdio_template"))
                rows.extend(dict(row) for row in connection.execute(
                    f"SELECT {key} AS id,e.asset_id,{asset_name} AS asset_name,{kind} AS asset_kind,a.deleted AS asset_deleted,"
                    f"e.created_at,{fields} FROM {table} e LEFT JOIN extension_assets a ON a.id=e.asset_id "
                    "AND a.issuer=e.issuer AND a.tenant_id=e.tenant_id AND (a.owner_subject=e.owner_subject OR a.visibility='shared') "
                    "WHERE e.issuer=? AND e.tenant_id=? AND e.owner_subject=?" + after +
                    " ORDER BY e.created_at DESC,e.id DESC LIMIT ?", (*params, limit + 1),
                ))
        rows.sort(key=lambda row: (row["created_at"], row["id"]), reverse=True)
        now, records = time.time(), []
        for row in rows[:limit]:
            action = row["action"]
            if action.startswith("tool.call:"):
                action = "tool.call"
            allowed = {"save", "delete", "version.publish", "version.archive", "version.install", "uninstall", "catalog.sync", "tool.policy", "tool.call",
                       "credentials.update", "credentials.rotate", "oauth.authorized", "oauth.revoke.requested", "oauth.disconnected",
                       "bot.bind", "bot.unbind", "bot.template.bind", "bot.template.unbind", "bot.tools", "connection.test",
                       "runtime.prepare", "runtime.repair", "runtime.switch", "runtime.discard",
                       "import", "install", "sync", "validation", "mcp-activity", "mcp-watch", "mcp-input"}
            state = row["state"]
            if state in {"queued", "running", "reconnecting"}:
                deadline = row["expires_at"] if action == "mcp-watch" else row["lease_until"]
                if deadline is not None and deadline <= now:
                    state = "expired" if action == "mcp-input" else "failed" if action in {"mcp-watch", "mcp-activity"} else "interrupted"
            elif state == "failed":
                if action == "mcp-input":
                    state = "declined" if row["error_code"] == "declined" else "expired"
                elif action == "validation" and row["error_code"] == "worker_lost":
                    state = "interrupted"
            records.append({"id": row["id"], "asset_id": row["asset_id"], "asset_name": row["asset_name"],
                            "kind": row["asset_kind"], "asset_status": "deleted" if row["asset_deleted"] else "available" if row["asset_deleted"] == 0 else "unavailable",
                            "action": action if action in allowed else "other", "state": state,
                            "created_at": row["created_at"], "source": "audit" if row["id"].startswith("a:") else "job"})
        next_cursor = None
        if len(rows) > limit:
            last = rows[limit - 1]
            next_cursor = base64.urlsafe_b64encode(encode([last["created_at"], last["id"]]).encode()).decode().rstrip("=")
        from .retention import RetentionPolicy
        policy = RetentionPolicy.from_environment()
        return {"records": records, "next_cursor": next_cursor,
                "retention": {"audit_days": policy.audit_days, "jobs_days": policy.jobs_days,
                              "personal_audits": self.quota_policy.personal_audits}}

    def storage_usage(self, scope: AuthScope, *, admin: bool = False) -> dict[str, Any]:
        def usage(connection, kind, identity):
            row = connection.execute(
                "SELECT assets,records,metadata_bytes,package_bytes,audits FROM extension_storage_usage "
                "WHERE scope_kind=? AND issuer=? AND tenant_id=? AND owner_subject=?", (kind, *identity),
            ).fetchone()
            return dict(row) if row else {key: 0 for key in ("assets", "records", "metadata_bytes", "package_bytes", "audits")}
        with self.connection() as connection:
            result = {"personal": usage(connection, "owner", scope_values(scope)), "limits": {**self.quota_policy.limits("owner"), "audits": self.quota_policy.personal_audits}}
            if admin:
                result["shared"] = usage(connection, "owner", (scope.issuer, scope.tenant_id, ""))
                result["deployment"] = usage(connection, "global", ("", "", ""))
                result["deployment_limits"] = {**self.quota_policy.limits("global"), "audits": self.quota_policy.global_audits}
        return result

    def claim_job(self, scope: AuthScope, job_id: str, *, ttl: float = 60) -> str | None:
        if not 1 <= ttl <= 3600:
            raise ValueError("任务租约时限无效")
        lease_id, now = uuid.uuid4().hex, time.time()
        with self.connection(write=True) as connection:
            result = connection.execute(
                "UPDATE extension_jobs SET state='running',lease_id=?,lease_until=?,updated_at=? WHERE id=? "
                "AND issuer=? AND tenant_id=? AND owner_subject=? AND cancel_requested=0 "
                "AND (state='queued' OR (state='running' AND lease_until<?))",
                (lease_id, now + ttl, now, job_id, *scope_values(scope), now),
            )
            return lease_id if result.rowcount else None

    def finish_job(self, scope: AuthScope, job_id: str, lease_id: str, *, result: Any = None, error_code: str | None = None) -> None:
        text, now = encode(result), time.time()
        with self.connection(write=True) as connection:
            changed = connection.execute(
                "UPDATE extension_jobs SET state=CASE WHEN cancel_requested=1 THEN 'cancelled' ELSE ? END,"
                "result_json=?,error_code=?,lease_until=NULL,updated_at=? WHERE id=? AND issuer=? AND tenant_id=? "
                "AND owner_subject=? AND state='running' AND lease_id=? AND lease_until>?",
                ("failed" if error_code else "succeeded", text, error_code, now, job_id, *scope_values(scope), lease_id, now),
            )
            if not changed.rowcount:
                cancelled = connection.execute(
                    "SELECT 1 FROM extension_jobs WHERE id=? AND issuer=? AND tenant_id=? AND owner_subject=? "
                    "AND state='cancelled' AND lease_id=?", (job_id, *scope_values(scope), lease_id),
                ).fetchone()
                if cancelled:
                    return
                raise ExtensionConflict("任务租约失效，禁止覆盖新任务结果")

    def cancel_job(self, scope: AuthScope, job_id: str) -> None:
        with self.connection(write=True) as connection:
            if not connection.execute(
                "SELECT 1 FROM extension_jobs WHERE id=? AND issuer=? AND tenant_id=? AND owner_subject=?",
                (job_id, *scope_values(scope)),
            ).fetchone():
                raise ExtensionNotFound("扩展任务不存在")
            connection.execute(
                "UPDATE extension_jobs SET cancel_requested=1,state=CASE WHEN state IN ('queued','running','reconnecting') THEN 'cancelled' ELSE state END,"
                "result_json=CASE WHEN operation IN ('validation','mcp-input') AND state IN ('queued','running') THEN NULL "
                "WHEN operation IN ('mcp-watch','mcp-activity') AND json_extract(result_json,'$.reservation') IS NOT NULL THEN NULL ELSE result_json END,updated_at=? "
                ",payload_json=CASE WHEN operation='mcp-input' THEN json_remove(payload_json,'$.prompt_sealed') ELSE payload_json END "
                "WHERE id=? AND issuer=? AND tenant_id=? AND owner_subject=? AND state IN ('queued','running','reconnecting')",
                (time.time(), job_id, *scope_values(scope)),
            )
