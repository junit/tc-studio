#!/usr/bin/env python3
"""Migrate existing TC Studio SQLite data into PostgreSQL safely and idempotently."""

from __future__ import annotations

import argparse
from collections import defaultdict
import json
from pathlib import Path
import sqlite3
import sys
from typing import Any, Callable

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.db_backend import (
    is_postgres_url,
    mask_postgres_url,
    normalize_postgres_url,
    open_postgres_connection,
)
from core.env_vault import ENV_VAULT_SCHEMA_SQL
from core.extensions.build_schema import SCHEMA as EXTENSION_BUILD_SCHEMA
from core.extensions.package_pins import SCHEMA as EXTENSION_PACKAGE_PIN_SCHEMA
from core.extensions.quotas import initialize_accounting as initialize_quota_accounting
from core.extensions.store import SCHEMA as EXTENSION_STORE_SCHEMA
from core.openapi_store import OPENAPI_STORE_SCHEMA_SQL
from core.persistence import SCHEMA_SQL

# Trigger-maintained summary tables are recomputed by initialize_accounting on PostgreSQL.
SKIP_TABLES = frozenset({"extension_storage_usage", "extension_storage_meta"})
SERIAL_ID_TABLES = ("audit_events", "orchestration_events", "extension_audit")


def _validate_identifier(name: str) -> str:
    if not name or not all(ch.isalnum() or ch == "_" for ch in name):
        raise ValueError(f"非法 SQL 标识符: {name!r}")
    return name


def discover_sqlite_tables_in_order(sqlite_conn: sqlite3.Connection) -> list[str]:
    """Return user tables ordered topologically (parents before FK children)."""
    rows = sqlite_conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
    ).fetchall()
    tables = [str(r[0]) for r in rows if str(r[0]) not in SKIP_TABLES]
    table_set = set(tables)

    parents_of: dict[str, set[str]] = {t: set() for t in tables}
    children_of: dict[str, set[str]] = defaultdict(set)

    for tbl in tables:
        _validate_identifier(tbl)
        fk_rows = sqlite_conn.execute(f'PRAGMA foreign_key_list("{tbl}")').fetchall()
        for fk in fk_rows:
            parent = str(fk[2])
            if parent in table_set and parent != tbl:
                parents_of[tbl].add(parent)
                children_of[parent].add(tbl)

    in_degree = {t: len(parents_of[t]) for t in tables}
    ready = sorted(t for t, deg in in_degree.items() if deg == 0)
    ordered: list[str] = []

    while ready:
        current = ready.pop(0)
        ordered.append(current)
        for child in sorted(children_of.get(current, ())):
            in_degree[child] -= 1
            if in_degree[child] == 0:
                ready.append(child)
                ready.sort()

    for tbl in tables:
        if tbl not in ordered:
            ordered.append(tbl)
    return ordered


def _bootstrap_postgres_schemas(pg_conn: Any) -> None:
    for script in (
        SCHEMA_SQL,
        ENV_VAULT_SCHEMA_SQL,
        OPENAPI_STORE_SCHEMA_SQL,
        EXTENSION_STORE_SCHEMA,
        EXTENSION_BUILD_SCHEMA,
        EXTENSION_PACKAGE_PIN_SCHEMA,
    ):
        pg_conn.executescript(script)
    # Match initialize_database() migration column check
    cols = {row[1] for row in pg_conn.execute("PRAGMA table_info(batch_tasks)").fetchall()}
    if "delay_sec" not in cols:
        pg_conn.execute("ALTER TABLE batch_tasks ADD COLUMN delay_sec REAL")
    pg_conn.commit()


def migrate_sqlite_to_postgres(
    sqlite_path: str | Path,
    postgres_dsn: str,
    *,
    dry_run: bool = False,
    truncate_target: bool = False,
    batch_size: int = 250,
    pg_conn_factory: Callable[[str], Any] | None = None,
) -> dict[str, Any]:
    """Migrate all SQLite tables into PostgreSQL and verify row counts."""
    src_path = Path(sqlite_path).expanduser().resolve()
    if not src_path.is_file():
        raise FileNotFoundError(f"SQLite 数据库文件不存在: {src_path}")
    if not is_postgres_url(postgres_dsn):
        raise ValueError("目标 PostgreSQL DSN 必须以 postgresql:// 或 postgres:// 开头")

    norm_dsn = normalize_postgres_url(postgres_dsn)
    sqlite_conn = sqlite3.connect(str(src_path))
    try:
        tables = discover_sqlite_tables_in_order(sqlite_conn)
        table_plan: list[dict[str, Any]] = []
        total_source_rows = 0

        for tbl in tables:
            col_rows = sqlite_conn.execute(f'PRAGMA table_info("{tbl}")').fetchall()
            cols = [_validate_identifier(str(c[1])) for c in col_rows]
            count = int(sqlite_conn.execute(f'SELECT COUNT(*) FROM "{tbl}"').fetchone()[0])
            total_source_rows += count
            table_plan.append({"table": tbl, "columns": cols, "source_rows": count})

        if dry_run:
            return {
                "dry_run": True,
                "source": str(src_path),
                "target": mask_postgres_url(norm_dsn),
                "tables": table_plan,
                "total_source_rows": total_source_rows,
            }

        pg_conn = (
            pg_conn_factory(norm_dsn)
            if pg_conn_factory is not None
            else open_postgres_connection(norm_dsn)
        )
        try:
            _bootstrap_postgres_schemas(pg_conn)

            pg_conn.execute("BEGIN")
            if truncate_target:
                for tbl in reversed(tables):
                    pg_conn.execute(f'DELETE FROM "{tbl}"')

            for item in table_plan:
                tbl = item["table"]
                cols = item["columns"]
                if not cols:
                    item["migrated_rows"] = 0
                    continue
                col_list = ", ".join(f'"{c}"' for c in cols)
                placeholders = ", ".join("?" for _ in cols)
                insert_sql = (
                    f'INSERT INTO "{tbl}" ({col_list}) VALUES ({placeholders}) ON CONFLICT DO NOTHING'
                )
                cursor = sqlite_conn.execute(f'SELECT {col_list} FROM "{tbl}"')
                migrated = 0
                while True:
                    batch = cursor.fetchmany(max(1, int(batch_size)))
                    if not batch:
                        break
                    pg_conn.executemany(insert_sql, [tuple(row) for row in batch])
                    migrated += len(batch)
                item["migrated_rows"] = migrated

            # Reset BIGSERIAL sequences cleanly for tables using auto-increment IDs
            for serial_tbl in SERIAL_ID_TABLES:
                if serial_tbl in tables:
                    pg_conn.execute(
                        f"SELECT setval(pg_get_serial_sequence('{serial_tbl}', 'id'), "
                        f'COALESCE((SELECT MAX(id) FROM "{serial_tbl}"), 1), '
                        f'EXISTS(SELECT 1 FROM "{serial_tbl}"))'
                    )

            pg_conn.commit()
            initialize_quota_accounting(pg_conn)

            mismatches: list[dict[str, Any]] = []
            for item in table_plan:
                tbl = item["table"]
                target_count = int(pg_conn.execute(f'SELECT COUNT(*) FROM "{tbl}"').fetchone()[0])
                item["target_rows"] = target_count
                if target_count < item["source_rows"]:
                    mismatches.append(item)

            return {
                "dry_run": False,
                "source": str(src_path),
                "target": mask_postgres_url(norm_dsn),
                "tables": table_plan,
                "total_source_rows": total_source_rows,
                "verified": len(mismatches) == 0,
                "mismatches": mismatches,
            }
        except Exception:
            if getattr(pg_conn, "in_transaction", False):
                pg_conn.rollback()
            raise
        finally:
            pg_conn.close()
    finally:
        sqlite_conn.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="将 TC Studio 本地 SQLite 数据平滑迁移至 PostgreSQL（幂等、按外键顺序导入并核对行数）",
    )
    parser.add_argument("--sqlite", required=True, help="源 SQLite 数据库文件路径")
    parser.add_argument("--postgres", required=True, help="目标 PostgreSQL 连接串 (postgresql://...)")
    parser.add_argument("--dry-run", action="store_true", help="只检查表顺序与行数，不写入目标库")
    parser.add_argument(
        "--truncate-target",
        action="store_true",
        help="导入前清空目标表已有数据（默认按主键 ON CONFLICT DO NOTHING 幂等跳过）",
    )
    args = parser.parse_args(argv)

    summary = migrate_sqlite_to_postgres(
        args.sqlite,
        args.postgres,
        dry_run=args.dry_run,
        truncate_target=args.truncate_target,
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if summary.get("verified", True) else 1


if __name__ == "__main__":
    raise SystemExit(main())
