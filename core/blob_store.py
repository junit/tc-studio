"""Shared binary blob storage backed by PostgreSQL/SQLite for zero-NFS multi-node deployments."""

from __future__ import annotations

from contextlib import suppress
import hashlib
import os
import threading
import time
from typing import Any

from .db_backend import is_postgres_url
from .persistence import database_path, open_database

MAX_SHARED_BLOB_BYTES = 50 * 1024 * 1024  # 50 MiB safety cap

BLOB_STORE_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS shared_blobs (
    blob_uri TEXT PRIMARY KEY,
    content BLOB NOT NULL,
    sha256 TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    content_type TEXT NOT NULL DEFAULT '',
    updated_at REAL NOT NULL
);
"""

_schema_lock = threading.RLock()
_initialized_targets: set[tuple[str, int, int]] = set()


def reset_blob_store_schema_cache() -> None:
    with _schema_lock:
        _initialized_targets.clear()


def _ensure_blob_schema(db_path: str) -> Any:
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
                connection.executescript(BLOB_STORE_SCHEMA_SQL)
                if getattr(connection, "in_transaction", False):
                    connection.commit()
                _initialized_targets.add(stamp)
        return connection
    except BaseException:
        connection.close()
        raise


def is_db_blob_store_enabled(db_path: str | None = None) -> bool:
    """Enable shared DB blobs automatically on PostgreSQL or when TC_STUDIO_BLOB_STORE=db."""
    mode = os.environ.get("TC_STUDIO_BLOB_STORE", "").strip().lower()
    if mode in {"local", "disk", "off", "false", "0"}:
        return False
    if mode in {"db", "database", "shared"}:
        return True
    target = database_path(db_path)
    return is_postgres_url(target)


class SharedBlobStore:
    """Content-verified shared blob store so nodes hydrate missing local artifacts from DB."""

    def __init__(self, db_path: str | None = None) -> None:
        self.db_path = database_path(db_path)

    @property
    def enabled(self) -> bool:
        return is_db_blob_store_enabled(self.db_path)

    def put_bytes(
        self,
        blob_uri: str,
        data: bytes,
        *,
        content_type: str = "",
        sha256: str = "",
    ) -> None:
        clean_uri = str(blob_uri or "").strip()
        if not clean_uri:
            raise ValueError("blob_uri 不能为空")
        if len(data) > MAX_SHARED_BLOB_BYTES:
            raise ValueError(f"共享二进制对象超过 {MAX_SHARED_BLOB_BYTES // (1024 * 1024)} MiB 限制")
        digest = (sha256 or hashlib.sha256(data).hexdigest()).lower()
        now = time.time()
        conn = _ensure_blob_schema(self.db_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                INSERT INTO shared_blobs (blob_uri, content, sha256, size_bytes, content_type, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(blob_uri) DO UPDATE SET
                    content=excluded.content,
                    sha256=excluded.sha256,
                    size_bytes=excluded.size_bytes,
                    content_type=excluded.content_type,
                    updated_at=excluded.updated_at
                """,
                (clean_uri, data, digest, len(data), str(content_type or ""), now),
            )
            if getattr(conn, "in_transaction", False):
                conn.commit()
        except BaseException:
            if getattr(conn, "in_transaction", False):
                conn.rollback()
            raise
        finally:
            conn.close()

    def put_file(
        self,
        blob_uri: str,
        file_path: str,
        *,
        content_type: str = "",
        sha256: str = "",
    ) -> bool:
        if not os.path.isfile(file_path) or os.path.islink(file_path):
            return False
        size = os.path.getsize(file_path)
        if size > MAX_SHARED_BLOB_BYTES:
            return False
        with open(file_path, "rb") as stream:
            data = stream.read(MAX_SHARED_BLOB_BYTES + 1)
        if len(data) > MAX_SHARED_BLOB_BYTES:
            return False
        self.put_bytes(blob_uri, data, content_type=content_type, sha256=sha256)
        return True

    def get_bytes(self, blob_uri: str) -> tuple[bytes, str] | None:
        clean_uri = str(blob_uri or "").strip()
        if not clean_uri:
            return None
        conn = _ensure_blob_schema(self.db_path)
        try:
            row = conn.execute(
                "SELECT content, sha256 FROM shared_blobs WHERE blob_uri = ?",
                (clean_uri,),
            ).fetchone()
            if row is None:
                return None
            return bytes(row["content"] or b""), str(row["sha256"] or "").lower()
        finally:
            conn.close()

    def hydrate_to_path(
        self,
        blob_uri: str,
        target_path: str,
        *,
        expected_sha256: str = "",
    ) -> bool:
        """Materialize a DB-backed blob onto local disk safely if not already present."""
        if os.path.lexists(target_path):
            return os.path.isfile(target_path) and not os.path.islink(target_path)
        loaded = self.get_bytes(blob_uri)
        if loaded is None:
            return False
        data, stored_sha256 = loaded
        actual_sha256 = hashlib.sha256(data).hexdigest().lower()
        if stored_sha256 and actual_sha256 != stored_sha256:
            return False
        clean_expected = str(expected_sha256 or "").strip().lower()
        if clean_expected and actual_sha256 != clean_expected:
            return False

        parent_dir = os.path.dirname(os.path.abspath(target_path))
        os.makedirs(parent_dir, exist_ok=True)
        temp_path = f"{target_path}.{os.getpid()}.{threading.get_ident()}.tmp"
        try:
            fd = os.open(temp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as output:
                output.write(data)
                output.flush()
                os.fsync(output.fileno())
            os.chmod(temp_path, 0o600)
            os.replace(temp_path, target_path)
            return True
        except Exception:
            with suppress(OSError):
                os.remove(temp_path)
            return os.path.isfile(target_path) and not os.path.islink(target_path)

    def delete_blob(self, blob_uri: str) -> bool:
        clean_uri = str(blob_uri or "").strip()
        if not clean_uri:
            return False
        conn = _ensure_blob_schema(self.db_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(
                "DELETE FROM shared_blobs WHERE blob_uri = ?",
                (clean_uri,),
            )
            if getattr(conn, "in_transaction", False):
                conn.commit()
            return int(cur.rowcount or 0) > 0
        except BaseException:
            if getattr(conn, "in_transaction", False):
                conn.rollback()
            raise
        finally:
            conn.close()
