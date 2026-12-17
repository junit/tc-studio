"""Incremental extension accounting. Limits apply at product transaction commit."""

from __future__ import annotations

from dataclasses import dataclass, fields
import os
import sqlite3
from typing import Any

from core.db_backend import PostgresConnection


class ExtensionQuotaExceeded(ValueError):
    pass


@dataclass(frozen=True)
class QuotaPolicy:
    personal_assets: int = 200
    global_assets: int = 10000
    personal_records: int = 20000
    global_records: int = 200000
    personal_metadata_bytes: int = 32 * 1024 * 1024
    global_metadata_bytes: int = 256 * 1024 * 1024
    personal_package_bytes: int = 256 * 1024 * 1024
    global_package_bytes: int = 2 * 1024 * 1024 * 1024
    personal_audits: int = 1000
    global_audits: int = 25000

    @classmethod
    def from_environment(cls) -> QuotaPolicy:
        values = {}
        for field in fields(cls):
            name = "TC_STUDIO_EXTENSION_QUOTA_" + field.name.upper()
            try:
                value = int(os.getenv(name, str(field.default)))
            except ValueError:
                raise ValueError(f"{name} 必须是正整数") from None
            if not 1 <= value <= 1024 ** 4:
                raise ValueError(f"{name} 必须在 1–1099511627776 之间")
            values[field.name] = value
        return cls(**values)

    def limits(self, kind: str) -> dict[str, int]:
        prefix = "global" if kind == "global" else "personal"
        return {metric: getattr(self, prefix + "_" + metric) for metric in ("assets", "records", "metadata_bytes", "package_bytes")}


METRICS = ("assets", "records", "metadata_bytes", "package_bytes", "audits")
SCHEMA = """
CREATE TABLE IF NOT EXISTS extension_storage_usage (
    scope_kind TEXT NOT NULL, issuer TEXT NOT NULL, tenant_id TEXT NOT NULL, owner_subject TEXT NOT NULL,
    assets INTEGER NOT NULL DEFAULT 0, records INTEGER NOT NULL DEFAULT 0,
    metadata_bytes INTEGER NOT NULL DEFAULT 0, package_bytes INTEGER NOT NULL DEFAULT 0,
    audits INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(scope_kind,issuer,tenant_id,owner_subject)
);
CREATE TABLE IF NOT EXISTS extension_storage_meta (key TEXT PRIMARY KEY,value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS extension_blob_objects (
    object_key TEXT PRIMARY KEY, size_bytes INTEGER NOT NULL CHECK(size_bytes>=0), created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS extension_blob_owners (
    object_key TEXT NOT NULL REFERENCES extension_blob_objects(object_key) ON DELETE CASCADE,
    issuer TEXT NOT NULL, tenant_id TEXT NOT NULL, owner_subject TEXT NOT NULL,
    size_bytes INTEGER NOT NULL CHECK(size_bytes>=0), created_at REAL NOT NULL,
    PRIMARY KEY(object_key,issuer,tenant_id,owner_subject)
);
CREATE INDEX IF NOT EXISTS idx_extension_audit_scope ON extension_audit(issuer,tenant_id,owner_subject,id);
CREATE INDEX IF NOT EXISTS idx_extension_jobs_owner ON extension_jobs(issuer,tenant_id,owner_subject,created_at DESC,id DESC);
CREATE INDEX IF NOT EXISTS idx_extension_jobs_retention ON extension_jobs(state,updated_at);
CREATE INDEX IF NOT EXISTS idx_extension_versions_digest ON extension_versions(digest);
CREATE INDEX IF NOT EXISTS idx_extension_jobs_import_digest ON extension_jobs(json_extract(payload_json,'$.digest')) WHERE operation='import';
"""

OWNER_INSERT = """CREATE TRIGGER quota_usage_owner_insert AFTER INSERT ON extension_storage_usage WHEN NEW.scope_kind='owner' BEGIN
    INSERT INTO extension_storage_usage(scope_kind,issuer,tenant_id,owner_subject,records,metadata_bytes)
    VALUES('global','','','',1,128) ON CONFLICT(scope_kind,issuer,tenant_id,owner_subject)
    DO UPDATE SET records=records+1,metadata_bytes=metadata_bytes+128;
END"""
OWNER_DELETE = """CREATE TRIGGER quota_usage_owner_delete AFTER DELETE ON extension_storage_usage WHEN OLD.scope_kind='owner' BEGIN
    UPDATE extension_storage_usage SET records=records-1,metadata_bytes=metadata_bytes-128 WHERE scope_kind='global';
END"""
ACCOUNTING_VERSION = "1.9"


def _specifications():
    # SQL fragments below are internal constants, never user-supplied identifiers.
    specs = []
    identity = ("{r}.issuer", "{r}.tenant_id", "{r}.owner_subject")
    tables = {
        "extension_assets": ("length(CAST({r}.config_json AS BLOB))+length(CAST({r}.name AS BLOB))", "CASE WHEN {r}.deleted=0 THEN 1 ELSE 0 END"),
        # Reserve the bounded encrypted field's full slot. A refresh/rotation
        # within that slot cannot lose a rotated token at the quota boundary.
        "extension_secrets": ("131100", "0"),
        "extension_catalogs": ("length(CAST({r}.value_json AS BLOB))", "0"),
        "extension_catalog_revisions": ("0", "0"),
        # Fixed numeric state and an optional bounded probe token; failure and
        # rate updates must remain possible at exact metadata quotas.
        "extension_mcp_health": ("256", "0"),
        # Keep bounded watch/activity result slots charged until termination,
        # including after their first snapshot has replaced the placeholder.
        "extension_jobs": ("length(CAST({r}.payload_json AS BLOB))+max(coalesce(length(CAST({r}.result_json AS BLOB)),0),"
                           "CASE WHEN {r}.operation='mcp-watch' AND {r}.state IN ('queued','running','reconnecting') THEN 24576 "
                           "WHEN {r}.operation='mcp-activity' AND {r}.state='running' THEN 2048 ELSE 0 END)", "0"),
        "extension_oauth_states": ("131100", "0"),
        # One record per asset, replacing at least one deleted secret record.
        # The encrypted snapshot is <=120 KiB; outcomes/leases fit this slot.
        "extension_oauth_revocations": ("CASE WHEN length({r}.ciphertext)>0 THEN 131100 ELSE 1024 END", "0"),
        "extension_installs": ("0", "0"),
        "extension_bindings": ("length(CAST({r}.bot_id AS BLOB))", "0"),
        "extension_tool_policies": ("length(CAST({r}.tool_name AS BLOB))", "0"),
        "extension_bot_tool_scopes": ("length(CAST({r}.bot_id AS BLOB))+coalesce(length(CAST({r}.tools_json AS BLOB)),0)", "0"),
        "extension_runtime_versions": ("coalesce(length(CAST({r}.catalog_json AS BLOB)),0)+512", "0"),
        "extension_build_inputs": ("131100", "0"),
        "extension_leases": ("length(CAST({r}.resource AS BLOB))", "0"),
        # Reserve bounded terminal error/asset fields so cancellation, failure
        # and publication can still update existing intents at the quota limit.
        "extension_build_intents": ("length(CAST({r}.name AS BLOB))+1728", "0"),
    }
    for table, (payload, assets) in tables.items():
        specs.append((table, identity, assets, "1", payload + "+128", "0", "0", True, True))
    version_identity = tuple(f"(SELECT {column} FROM extension_assets WHERE id={{r}}.asset_id)" for column in ("issuer", "tenant_id", "owner_subject"))
    specs.extend([
        ("extension_package_builds", ("{r}.issuer", "{r}.tenant_id", "''"), "0", "1",
         "length(CAST({r}.spec_json AS BLOB))+length(CAST({r}.profile_json AS BLOB))+1856", "0", "0", True, False),
        ("extension_versions", version_identity, "0", "1", "length(CAST({r}.manifest_json AS BLOB))+128", "0", "0", True, True),
        ("extension_bot_templates", ("{r}.issuer", "{r}.tenant_id", "''"), "0", "1", "128", "0", "0", True, True),
        ("extension_audit", identity, "0", "0", "0", "0", "1", True, True),
        ("extension_blob_objects", ("''", "''", "''"), "0", "1", "128", "{r}.size_bytes", "0", True, False),
        ("extension_blob_owners", identity, "0", "1", "128", "{r}.size_bytes", "0", True, True),
    ])
    build_identity = tuple(f"(SELECT {column} FROM extension_package_builds WHERE id={{r}}.build_id)"
                           for column in ("issuer", "tenant_id")) + ("''",)
    specs.extend([
        ("extension_build_resolutions", build_identity, "0", "1", "length(CAST({r}.lock_json AS BLOB))+128", "0", "0", True, False),
        ("extension_build_artifacts", build_identity, "0", "1",
         "length(CAST({r}.runtime_json AS BLOB))+length(CAST({r}.manifest_json AS BLOB))+128", "0", "0", True, False),
    ])
    return specs


def _pg_initialize_accounting(connection: PostgresConnection) -> None:
    """PostgreSQL equivalent of SQLite quota accounting ledger and triggers."""
    exists = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='extension_storage_meta'"
    ).fetchone()
    if exists:
        version = connection.execute(
            "SELECT value FROM extension_storage_meta WHERE key='accounting-version'"
        ).fetchone()
        if version and version[0] == ACCOUNTING_VERSION:
            return

    connection.execute("BEGIN")
    connection.executescript(SCHEMA)
    for metric in METRICS[:-1]:
        connection.execute(
            f"CREATE INDEX IF NOT EXISTS idx_extension_usage_{metric} ON extension_storage_usage(scope_kind,{metric})"
        )

    connection.execute(
        """
        CREATE OR REPLACE FUNCTION quota_usage_owner_insert_fn() RETURNS trigger AS $$
        BEGIN
          IF NEW.scope_kind = 'owner' THEN
            INSERT INTO extension_storage_usage(scope_kind,issuer,tenant_id,owner_subject,records,metadata_bytes)
            VALUES('global','','','',1,128)
            ON CONFLICT(scope_kind,issuer,tenant_id,owner_subject)
            DO UPDATE SET records=extension_storage_usage.records+1, metadata_bytes=extension_storage_usage.metadata_bytes+128;
          END IF;
          RETURN NULL;
        END;
        $$ LANGUAGE plpgsql
        """
    )
    connection.execute("DROP TRIGGER IF EXISTS quota_usage_owner_insert ON extension_storage_usage")
    connection.execute(
        "CREATE TRIGGER quota_usage_owner_insert AFTER INSERT ON extension_storage_usage "
        "FOR EACH ROW EXECUTE FUNCTION quota_usage_owner_insert_fn()"
    )

    connection.execute(
        """
        CREATE OR REPLACE FUNCTION quota_usage_owner_delete_fn() RETURNS trigger AS $$
        BEGIN
          IF OLD.scope_kind = 'owner' THEN
            UPDATE extension_storage_usage
            SET records=records-1, metadata_bytes=metadata_bytes-128
            WHERE scope_kind='global';
          END IF;
          RETURN NULL;
        END;
        $$ LANGUAGE plpgsql
        """
    )
    connection.execute("DROP TRIGGER IF EXISTS quota_usage_owner_delete ON extension_storage_usage")
    connection.execute(
        "CREATE TRIGGER quota_usage_owner_delete AFTER DELETE ON extension_storage_usage "
        "FOR EACH ROW EXECUTE FUNCTION quota_usage_owner_delete_fn()"
    )

    connection.execute("DELETE FROM extension_storage_usage")

    def _to_pg_expr(expr: str) -> str:
        out = expr.replace("length(CAST(", "octet_length(coalesce(").replace(" AS BLOB))", ", ''))")
        return out

    for table, identity, assets, records, payload, package, audits, use_global, use_owner in _specifications():
        for kind in ("global", "owner"):
            if (kind == "global" and not use_global) or (kind == "owner" and not use_owner):
                continue
            raw_expressions = (
                assets,
                records,
                payload,
                "0" if table == "extension_blob_owners" and kind == "global" else package,
                audits,
            )
            expressions = tuple(_to_pg_expr(expr) for expr in raw_expressions)
            keys = ("''", "''", "''") if kind == "global" else identity

            key_sql = [key.format(r="r") for key in keys]
            counts = [f"coalesce(sum({expression.format(r='r')}),0)" for expression in expressions]
            grouping = " GROUP BY 2,3,4" if kind == "owner" else ""
            connection.execute(
                f"INSERT INTO extension_storage_usage(scope_kind,issuer,tenant_id,owner_subject,{','.join(METRICS)}) "
                f"SELECT '{kind}',{','.join(key_sql+counts)} FROM {table} r{grouping} "
                "ON CONFLICT(scope_kind,issuer,tenant_id,owner_subject) DO UPDATE SET "
                + ",".join(f"{metric}=extension_storage_usage.{metric}+excluded.{metric}" for metric in METRICS)
            )

            def _pg_delta_stmt(row_alias: str, sign: int) -> str:
                vals = [key.format(r=row_alias) for key in keys]
                deltas = [f"({expr.format(r=row_alias)})*({sign})" for expr in expressions]
                return (
                    f"INSERT INTO extension_storage_usage(scope_kind,issuer,tenant_id,owner_subject,{','.join(METRICS)}) "
                    f"VALUES('{kind}',{','.join(vals + deltas)}) "
                    "ON CONFLICT(scope_kind,issuer,tenant_id,owner_subject) DO UPDATE SET "
                    + ", ".join(
                        f"{m}=extension_storage_usage.{m}+excluded.{m}" for m in METRICS
                    )
                    + ";"
                )

            fn_base = f"quota_{table}_{kind}"
            connection.execute(
                f"""
                CREATE OR REPLACE FUNCTION {fn_base}_fn() RETURNS trigger AS $$
                BEGIN
                  IF TG_OP = 'INSERT' THEN
                    {_pg_delta_stmt('NEW', 1)}
                  ELSIF TG_OP = 'DELETE' THEN
                    {_pg_delta_stmt('OLD', -1)}
                  ELSIF TG_OP = 'UPDATE' THEN
                    {_pg_delta_stmt('OLD', -1)}
                    {_pg_delta_stmt('NEW', 1)}
                  END IF;
                  RETURN NULL;
                END;
                $$ LANGUAGE plpgsql
                """
            )
            for op in ("insert", "delete", "update"):
                trg_name = f"{fn_base}_{op}"
                connection.execute(f"DROP TRIGGER IF EXISTS {trg_name} ON {table}")
                connection.execute(
                    f"CREATE TRIGGER {trg_name} AFTER {op.upper()} ON {table} "
                    f"FOR EACH ROW EXECUTE FUNCTION {fn_base}_fn()"
                )

    connection.execute(
        "INSERT INTO extension_storage_meta(key,value) VALUES('accounting-version',?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (ACCOUNTING_VERSION,),
    )
    connection.commit()


def initialize_accounting(connection: Any) -> None:
    """Backfill SQL counters once, serialized with every worker's schema setup."""
    if isinstance(connection, PostgresConnection):
        _pg_initialize_accounting(connection)
        return
    if connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='extension_storage_meta'").fetchone():
        version = connection.execute("SELECT value FROM extension_storage_meta WHERE key='accounting-version'").fetchone()
        if version and version[0] == ACCOUNTING_VERSION:
            # Product services may be constructed on GET requests. A current
            # ledger must not acquire a write lock or rewrite its marker then.
            return
    connection.executescript("BEGIN IMMEDIATE;\n" + SCHEMA)
    for metric in METRICS[:-1]:
        connection.execute(f"CREATE INDEX IF NOT EXISTS idx_extension_usage_{metric} ON extension_storage_usage(scope_kind,{metric})")
    version = connection.execute("SELECT value FROM extension_storage_meta WHERE key='accounting-version'").fetchone()
    initialized = version and version[0] == ACCOUNTING_VERSION
    if not initialized:
        # Only generated accounting triggers are replaced. Source facts and blob
        # reservations remain intact; re-counting upgrades old deployments too.
        names = [row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='trigger' AND name LIKE 'quota_%'")]
        for name in names:
            if not all(character.isalnum() or character == "_" for character in name):
                raise ValueError("扩展计数触发器名称无效")
            connection.execute(f"DROP TRIGGER {name}")
        connection.execute("DELETE FROM extension_storage_usage")
        connection.execute(OWNER_INSERT)
        connection.execute(OWNER_DELETE)
    for table, identity, assets, records, payload, package, audits, use_global, use_owner in _specifications():
        for kind in ("global", "owner"):
            if (kind == "global" and not use_global) or (kind == "owner" and not use_owner):
                continue
            expressions = (assets, records, payload, "0" if table == "extension_blob_owners" and kind == "global" else package, audits)
            keys = ("''", "''", "''") if kind == "global" else identity

            def insert(row, sign):
                values = [expression.format(r=row) for expression in keys]
                counts = [f"({expression.format(r=row)})*({sign})" for expression in expressions]
                return (f"INSERT INTO extension_storage_usage(scope_kind,issuer,tenant_id,owner_subject,{','.join(METRICS)}) "
                        f"VALUES('{kind}',{','.join(values+counts)}) ON CONFLICT(scope_kind,issuer,tenant_id,owner_subject) DO UPDATE SET "
                        + ",".join(f"{metric}={metric}+excluded.{metric}" for metric in METRICS) + ";")

            if not initialized:
                key_sql = [key.format(r="r") for key in keys]
                counts = [f"coalesce(sum({expression.format(r='r')}),0)" for expression in expressions]
                grouping = " GROUP BY 2,3,4" if kind == "owner" else ""
                connection.execute(
                    f"INSERT INTO extension_storage_usage(scope_kind,issuer,tenant_id,owner_subject,{','.join(METRICS)}) "
                    f"SELECT '{kind}',{','.join(key_sql+counts)} FROM {table} r WHERE 1{grouping} "
                    "ON CONFLICT(scope_kind,issuer,tenant_id,owner_subject) DO UPDATE SET "
                    + ",".join(f"{metric}={metric}+excluded.{metric}" for metric in METRICS),
                )
            for operation, body in (("INSERT", insert("NEW", 1)), ("DELETE", insert("OLD", -1)),
                                    ("UPDATE", insert("OLD", -1) + insert("NEW", 1))):
                connection.execute(f"CREATE TRIGGER IF NOT EXISTS quota_{table}_{kind}_{operation.lower()} AFTER {operation} ON {table} BEGIN {body} END")
    connection.execute("INSERT INTO extension_storage_meta(key,value) VALUES('accounting-version',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (ACCOUNTING_VERSION,))
    connection.commit()


def offending_usage(connection: sqlite3.Connection, policy: QuotaPolicy) -> dict[tuple, dict]:
    result = {}
    for kind in ("global", "owner"):
        for metric, maximum in policy.limits(kind).items():
            for row in connection.execute(f"SELECT * FROM extension_storage_usage WHERE scope_kind=? AND {metric}>?", (kind, maximum)):
                value = dict(row)
                result[(kind, row["issuer"], row["tenant_id"], row["owner_subject"])] = value
    return result


def enforce_quotas(connection: sqlite3.Connection, policy: QuotaPolicy, before: dict) -> None:
    for key, value in offending_usage(connection, policy).items():
        for metric, maximum in policy.limits(key[0]).items():
            if value[metric] > maximum and value[metric] > before.get(key, {}).get(metric, 0):
                label = "部署" if key[0] == "global" else "个人或共享作用域"
                names = {"assets": "扩展数量", "records": "元数据记录数", "metadata_bytes": "元数据容量", "package_bytes": "技能包容量"}
                raise ExtensionQuotaExceeded(f"{label}{names[metric]}已达配额，请清理过期数据或联系管理员调整额度")
