"""Tests for PostgreSQL dual-backend adapter, SQL translator, quotas, and migration CLI."""

from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import re
import sqlite3

import pytest

from core import config as config_module
from core.db_backend import (
    DbIntegrityError,
    DbRow,
    PostgresConnection,
    is_postgres_url,
    mask_postgres_url,
    normalize_postgres_url,
    split_sql_statements,
    translate_sqlite_sql_to_postgres,
)
from core.env_vault import EnvVaultStore
from core.extensions.quotas import initialize_accounting
from core.extensions.store import ExtensionStore
from core.openapi_store import OpenApiServiceStore
from core.persistence import (
    SCHEMA_SQL,
    SqliteAppSettingsStore,
    SqliteBotMetadataStore,
    database_path,
)
from core.runtime_context import AuthScope
from scripts.migrate_sqlite_to_postgres import (
    discover_sqlite_tables_in_order,
    migrate_sqlite_to_postgres,
)


def test_postgres_url_detection_normalization_and_masking():
    assert is_postgres_url("postgres://user:secret@pg.internal:5432/tim") is True
    assert is_postgres_url("postgresql://user:secret@pg.internal/tim") is True
    assert is_postgres_url("sqlite:///storage/tc_studio.sqlite3") is False
    assert is_postgres_url("/tmp/tc_studio.sqlite3") is False

    assert (
        normalize_postgres_url("postgres://user:secret@pg.internal:5432/tim")
        == "postgresql://user:secret@pg.internal:5432/tim"
    )
    masked = mask_postgres_url("postgres://appuser:topsecret@db.example.com:5432/tcstudio")
    assert "topsecret" not in masked
    assert "postgresql://appuser:***@db.example.com:5432/tcstudio" == masked

    assert database_path("postgresql://u:p@localhost:5432/appdb") == "postgresql://u:p@localhost:5432/appdb"


def test_dialect_translator_preserves_literals_and_translates_constructs():
    # ? inside string literals & comments must NOT become %s; % must double only when escaping
    sql = "SELECT * FROM bots WHERE name = '?' /* keep ? */ AND note = '100%' AND bot_id = ?"
    translated = translate_sqlite_sql_to_postgres(sql, escape_percent=True)
    assert translated == "SELECT * FROM bots WHERE name = '?' /* keep ? */ AND note = '100%%' AND bot_id = %s"

    assert translate_sqlite_sql_to_postgres("BEGIN IMMEDIATE") == "BEGIN"
    assert translate_sqlite_sql_to_postgres("PRAGMA busy_timeout = 5000") == ""
    assert translate_sqlite_sql_to_postgres("PRAGMA journal_mode = WAL") == ""

    ti = translate_sqlite_sql_to_postgres("PRAGMA table_info(batch_tasks)")
    assert "information_schema.columns" in ti
    assert "table_name = 'batch_tasks'" in ti

    sm = translate_sqlite_sql_to_postgres(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='extension_storage_meta'"
    )
    assert "information_schema.tables" in sm
    assert "table_name = 'extension_storage_meta'" in sm

    upsert = translate_sqlite_sql_to_postgres(
        "INSERT OR IGNORE INTO bots(bot_id, issuer) VALUES (?, ?)",
        escape_percent=True,
    )
    assert upsert == "INSERT INTO bots(bot_id, issuer) VALUES (%s, %s) ON CONFLICT DO NOTHING"

    ddl = translate_sqlite_sql_to_postgres(
        """
        CREATE TABLE example (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            blob_data BLOB NOT NULL DEFAULT X'',
            weight REAL NOT NULL DEFAULT 1.5
        )
        """,
        escape_percent=False,
    )
    assert "BIGSERIAL PRIMARY KEY" in ddl
    assert "BYTEA NOT NULL DEFAULT '\\x'::bytea" in ddl
    assert "DOUBLE PRECISION NOT NULL DEFAULT 1.5" in ddl

    stmts = split_sql_statements(
        "CREATE FUNCTION f() RETURNS text AS $$ SELECT 'a;b'; $$ LANGUAGE sql; SELECT 1;"
    )
    assert len(stmts) == 2
    assert "SELECT 'a;b';" in stmts[0]


def test_db_row_protocol_matches_sqlite_row():
    row = DbRow(["task_id", "total", "status"], ["t1", 5, "COMPLETED"])
    assert row[0] == "t1"
    assert row["total"] == 5
    assert row["STATUS"] == "COMPLETED"
    assert list(row) == ["t1", 5, "COMPLETED"]
    assert dict(row) == {"task_id": "t1", "total": 5, "status": "COMPLETED"}
    with pytest.raises(KeyError):
        _ = row["missing_col"]


class _FakePsycopgCursor:
    def __init__(self, inner: sqlite3.Cursor) -> None:
        self._inner = inner

    @property
    def rowcount(self) -> int:
        return self._inner.rowcount

    @property
    def description(self):
        return self._inner.description

    def fetchone(self):
        return self._inner.fetchone()

    def fetchall(self):
        return self._inner.fetchall()

    def executemany(self, sql: str, seq):
        self._inner.executemany(sql, seq)

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False


class _FakePsycopgRawConnection:
    """In-memory fake psycopg connection translating PG-adapted SQL back to SQLite for behavioral parity tests."""

    def __init__(self) -> None:
        self._sqlite = sqlite3.connect(":memory:", isolation_level=None, check_same_thread=False)
        self.executed_sql: list[str] = []

    @staticmethod
    def _untranslate_for_sqlite(sql: str, has_params: bool) -> str:
        out = sql
        if "information_schema.columns" in out and "table_name = '" in out:
            m = re.search(r"table_name\s*=\s*'([^']+)'", out)
            return f"PRAGMA table_info({m.group(1)})" if m else out
        if "information_schema.tables" in out and "table_name = '" in out:
            m = re.search(r"table_name\s*=\s*'([^']+)'", out)
            return f"SELECT 1 FROM sqlite_master WHERE type='table' AND name='{m.group(1)}'" if m else out
        out = out.replace("BIGSERIAL PRIMARY KEY", "INTEGER PRIMARY KEY AUTOINCREMENT")
        out = out.replace("BYTEA NOT NULL DEFAULT '\\x'::bytea", "BLOB NOT NULL DEFAULT X''")
        out = out.replace("BYTEA", "BLOB")
        out = out.replace("DOUBLE PRECISION", "REAL")
        if has_params:
            out = re.sub(r"(?<!%)%s", "?", out)
            out = out.replace("%%", "%")
        return out

    def cursor(self):
        class _CurWrap:
            def __init__(self, outer):
                self._outer = outer

            def __enter__(self):
                return self

            def __exit__(self, *_exc):
                return False

            def executemany(self, sql: str, seq):
                self._outer.executed_sql.append(sql)
                s_sql = self._outer._untranslate_for_sqlite(sql, True)
                self._outer._sqlite.executemany(s_sql, seq)

        return _CurWrap(self)

    def execute(self, sql: str, params=None):
        self.executed_sql.append(sql)
        s_sql = self._untranslate_for_sqlite(sql, params is not None)
        if params is not None:
            return _FakePsycopgCursor(self._sqlite.execute(s_sql, params))
        return _FakePsycopgCursor(self._sqlite.execute(s_sql))

    def commit(self):
        if self._sqlite.in_transaction:
            self._sqlite.execute("COMMIT")

    def rollback(self):
        if self._sqlite.in_transaction:
            self._sqlite.execute("ROLLBACK")

    def close(self):
        pass


def test_postgres_connection_executes_stores_and_translates_integrity_error():
    raw = _FakePsycopgRawConnection()
    pg = PostgresConnection("postgresql://test@localhost/db", raw_conn=raw)
    pg.executescript(SCHEMA_SQL)
    cols = {r[1] for r in pg.execute("PRAGMA table_info(batch_tasks)").fetchall()}
    assert "delay_sec" in cols

    # App settings upsert + version check
    pg.execute("BEGIN IMMEDIATE")
    pg.execute(
        """
        INSERT INTO app_settings (setting_key, issuer, tenant_id, value_json, version, updated_at, updated_by)
        VALUES (?, ?, ?, ?, 1, 1.0, 'alice')
        """,
        ("k1", "iss", "t1", '{"ok":true}'),
    )
    pg.commit()
    row = pg.execute(
        "SELECT value_json, version FROM app_settings WHERE setting_key=? AND issuer=? AND tenant_id=?",
        ("k1", "iss", "t1"),
    ).fetchone()
    assert row is not None
    assert row["value_json"] == '{"ok":true}'
    assert int(row["version"]) == 1

    # Duplicate PK raises DbIntegrityError (never leaks sqlite3-specific exception)
    with pytest.raises(DbIntegrityError):
        pg.execute(
            """
            INSERT INTO app_settings (setting_key, issuer, tenant_id, value_json, version, updated_at, updated_by)
            VALUES (?, ?, ?, ?, 1, 1.0, 'alice')
            """,
            ("k1", "iss", "t1", '{"dup":true}'),
        )

    # INSERT OR IGNORE translates to ON CONFLICT DO NOTHING
    pg.execute(
        "INSERT OR IGNORE INTO bots (bot_id, issuer, tenant_id, visibility, definition_json, created_at, updated_at) "
        "VALUES (?, ?, ?, 'private', '{}', 'now', 'now')",
        ("b1", "iss", "t1"),
    )
    pg.execute(
        "INSERT OR IGNORE INTO bots (bot_id, issuer, tenant_id, visibility, definition_json, created_at, updated_at) "
        "VALUES (?, ?, ?, 'private', '{}', 'now', 'now')",
        ("b1", "iss", "t1"),
    )
    bot_count = pg.execute("SELECT COUNT(*) FROM bots WHERE bot_id=?", ("b1",)).fetchone()[0]
    assert bot_count == 1
    assert any("ON CONFLICT DO NOTHING" in sql for sql in raw.executed_sql)
    pg.close()


def test_quotas_pg_path_generates_plpgsql_triggers():
    from core.extensions.store import SCHEMA as EXT_SCHEMA

    recorded: list[str] = []

    class _QuotaFakeRaw:
        def execute(self, sql: str, params=None):
            recorded.append(sql)
            class _Empty:
                rowcount = 0
                description = None
                def fetchone(self):
                    return None
                def fetchall(self):
                    return []
            return _Empty()

        def commit(self):
            pass

        def rollback(self):
            pass

        def close(self):
            pass

    pg = PostgresConnection("postgresql://test@localhost/db", raw_conn=_QuotaFakeRaw())
    pg.executescript(EXT_SCHEMA)
    initialize_accounting(pg)

    joined = "\n".join(recorded)
    assert "RETURNS trigger AS $$" in joined
    assert "LANGUAGE plpgsql" in joined
    assert "EXECUTE FUNCTION quota_extension_assets_owner_fn()" in joined
    assert "octet_length(coalesce(" in joined


def test_migration_script_topological_order_dry_run_and_fake_pg_copy(tmp_path, monkeypatch):
    sqlite_file = tmp_path / "source.sqlite3"
    monkeypatch.setenv("TC_STUDIO_SQLITE_PATH", str(sqlite_file))
    monkeypatch.setenv("TC_STUDIO_SQLITE_PATH", str(sqlite_file))
    monkeypatch.setenv("TC_STUDIO_CREDENTIAL_MASTER_KEY", base64.urlsafe_b64encode(b"p" * 32).decode("ascii"))
    monkeypatch.setattr(config_module, "CONFIG_PATH", str(tmp_path / "missing_config.json"))

    # Seed data across multiple tables including FK parent/children, EnvVault, and OpenAPI
    ExtensionStore(str(sqlite_file))
    settings = SqliteAppSettingsStore(str(sqlite_file))
    settings.set("ui.theme", {"mode": "dark"}, issuer="https://idp", tenant_id="t1", updated_by="alice")

    bot_meta = SqliteBotMetadataStore(str(sqlite_file))
    bot_meta.upsert_bot(
        {
            "bot_id": "bot_pg_1",
            "issuer": "https://idp",
            "tenant_id": "t1",
            "owner_subject": "alice",
            "visibility": "private",
            "definition": {"name": "PG Bot"},
        }
    )
    bot_meta.replace_rag_document(
        bot_id="bot_pg_1",
        issuer="https://idp",
        tenant_id="t1",
        owner_subject="alice",
        document={"id": "doc_1", "name": "kb.txt", "enabled": True},
        chunks=[{"index": 0, "title": "Intro", "content": "chunk content", "tokens": ["chunk"]}],
    )

    scope = AuthScope(issuer="https://idp", tenant_id="t1", subject="alice")
    vault = EnvVaultStore(str(sqlite_file))
    vault.save_environment(
        {"id": "env_pg", "name": "PG Env", "secret_key": "top-secret"},
        scope=scope,
        default_env=config_module.DEFAULT_ENV,
        validate_delay_fn=config_module.validate_delay_sec,
        is_sensitive_fn=config_module.is_field_sensitive,
        is_masked_fn=config_module.is_secret_masked,
    )
    oa = OpenApiServiceStore(str(sqlite_file))
    oa.upsert_service(
        scope=scope,
        service_id="orders",
        name="Orders",
        short_name="Orders",
        description="Orders API",
        base_url="https://orders.example.com",
        spec_hash="abc",
        catalog=[{"api_id": "orders_list", "name": "List", "command": "list", "access_level": "read"}],
    )

    # Verify FK topological order puts parents before children
    with sqlite3.connect(str(sqlite_file)) as sconn:
        ordered = discover_sqlite_tables_in_order(sconn)
        assert ordered.index("bots") < ordered.index("rag_documents") < ordered.index("rag_chunks")
        assert ordered.index("batch_tasks") < ordered.index("task_events")
        assert ordered.index("extension_assets") < ordered.index("extension_versions")

    dry = migrate_sqlite_to_postgres(
        sqlite_file,
        "postgresql://miguser:secretpass@pg.internal:5432/tc",
        dry_run=True,
    )
    assert dry["dry_run"] is True
    assert "secretpass" not in dry["target"]
    assert dry["total_source_rows"] >= 5

    # Run full migration against our fake psycopg driver (ignoring PG-specific PL/pgSQL/setval calls)
    class _MigFakeRaw(_FakePsycopgRawConnection):
        def execute(self, sql: str, params=None):
            upper = sql.upper()
            if any(
                marker in upper
                for marker in (
                    "PG_GET_SERIAL_SEQUENCE",
                    "CREATE OR REPLACE FUNCTION",
                    "EXECUTE FUNCTION",
                    "DROP TRIGGER IF EXISTS",
                    "EXTENSION_STORAGE_USAGE",
                    "EXTENSION_STORAGE_META",
                )
            ):
                self.executed_sql.append(sql)
                return _FakePsycopgCursor(self._sqlite.execute("SELECT 1"))
            return super().execute(sql, params)

    fake_raw = _MigFakeRaw()
    summary = migrate_sqlite_to_postgres(
        sqlite_file,
        "postgresql://miguser:secretpass@pg.internal:5432/tc",
        dry_run=False,
        pg_conn_factory=lambda dsn: PostgresConnection(dsn, raw_conn=fake_raw),
    )
    assert summary["verified"] is True
    assert summary["mismatches"] == []
    by_table = {row["table"]: row for row in summary["tables"]}
    assert by_table["rag_chunks"]["target_rows"] == 1
    assert by_table["cloud_environments"]["target_rows"] == 2
    assert by_table["openapi_services"]["target_rows"] == 1


def test_optional_live_postgres_roundtrip(tmp_path):
    """Run live PostgreSQL smoke test when TC_STUDIO_TEST_POSTGRES_URL is supplied."""
    dsn = os.environ.get("TC_STUDIO_TEST_POSTGRES_URL", "").strip()
    if not dsn:
        pytest.skip("TC_STUDIO_TEST_POSTGRES_URL 未配置，跳过真实 PostgreSQL 冒烟测试")

    store = SqliteAppSettingsStore(dsn)
    saved = store.set(
        "pg.live.smoke",
        {"ok": True},
        issuer="https://pg.smoke",
        tenant_id="tenant-pg",
        updated_by="smoke-tester",
    )
    assert saved["version"] >= 1
    loaded = store.get("pg.live.smoke", issuer="https://pg.smoke", tenant_id="tenant-pg")
    assert loaded is not None and loaded["value"] == {"ok": True}
