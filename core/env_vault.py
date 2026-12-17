"""Tenant-isolated AES-256-GCM encrypted SQLite storage for environment credentials."""

from __future__ import annotations

import base64
from contextlib import suppress
import hashlib
import json
import os
from pathlib import Path
import secrets
import sqlite3
import tempfile
import threading
import time
from typing import Any, Callable, Iterable
import uuid

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .db_backend import is_postgres_url
from .namespace import get_env
from .persistence import DEFAULT_STORAGE_DIR, database_path, open_database
from .runtime_context import AuthScope, runtime_auth_scope

_LOCAL_DEV_ENVIRONMENTS = frozenset({"development", "dev", "local"})
_LOCAL_KEY_FILENAME = ".env_vault.key"
_MAX_PREVIOUS_KEYS = 8
_MAX_SECRET_PAYLOAD_BYTES = 256 * 1024

_schema_lock = threading.RLock()
_initialized_files: set[tuple[str, int, int]] = set()
_local_key_lock = threading.RLock()

ENV_VAULT_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS cloud_environments (
    issuer TEXT NOT NULL DEFAULT '',
    tenant_id TEXT NOT NULL DEFAULT '',
    env_id TEXT NOT NULL,
    visibility TEXT NOT NULL DEFAULT 'tenant' CHECK(visibility IN ('tenant', 'personal')),
    owner_subject TEXT NOT NULL DEFAULT '',
    metadata_json TEXT NOT NULL,
    secrets_key_id TEXT NOT NULL DEFAULT '',
    secrets_ciphertext BLOB NOT NULL DEFAULT X'',
    sort_order INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    PRIMARY KEY (issuer, tenant_id, env_id)
);

CREATE INDEX IF NOT EXISTS idx_cloud_environments_scope
    ON cloud_environments(issuer, tenant_id, visibility, owner_subject, sort_order, created_at);

CREATE TABLE IF NOT EXISTS cloud_environment_active (
    issuer TEXT NOT NULL DEFAULT '',
    tenant_id TEXT NOT NULL DEFAULT '',
    owner_subject TEXT NOT NULL DEFAULT '',
    active_env_id TEXT NOT NULL,
    updated_at REAL NOT NULL,
    PRIMARY KEY (issuer, tenant_id, owner_subject)
);

CREATE TABLE IF NOT EXISTS cloud_environment_migrations (
    issuer TEXT NOT NULL DEFAULT '',
    tenant_id TEXT NOT NULL DEFAULT '',
    source_path TEXT NOT NULL,
    migrated_at REAL NOT NULL,
    env_count INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (issuer, tenant_id, source_path)
);
"""


class EnvVaultConfigurationError(ValueError):
    """环境凭据保险箱密钥或加解密配置错误。"""


class EnvVaultPermissionError(PermissionError):
    """无权操作非本人私有环境或跨租户环境凭据。"""


def _is_local_dev_without_auth() -> bool:
    app_env = (get_env("APP_ENV") or "").strip().lower()
    auth_enabled = (get_env("AUTH_ENABLED", default="false") or "false").strip().lower()
    return app_env in _LOCAL_DEV_ENVIRONMENTS and auth_enabled not in {"1", "true", "yes", "on"}


def _decode_master_key(raw: str) -> bytes:
    value = str(raw or "").strip()
    if not value:
        raise EnvVaultConfigurationError("主密钥不能为空")
    normalized = value.replace("-", "+").replace("_", "/")
    try:
        decoded = base64.b64decode(normalized.encode("ascii"), validate=True)
    except (ValueError, UnicodeError) as exc:
        raise EnvVaultConfigurationError("凭据主密钥必须是 Base64 编码的 32 字节密钥") from exc
    if len(decoded) != 32:
        raise EnvVaultConfigurationError("凭据主密钥必须是 Base64 编码的 32 字节密钥")
    return decoded


def _read_or_create_local_key(db_path: str) -> bytes:
    target = database_path(db_path)
    key_dir = DEFAULT_STORAGE_DIR if is_postgres_url(target) else Path(target).resolve().parent
    key_path = key_dir / _LOCAL_KEY_FILENAME
    with _local_key_lock:
        if key_path.exists():
            try:
                content = key_path.read_text(encoding="utf-8").strip()
                if content:
                    return _decode_master_key(content)
            except (OSError, EnvVaultConfigurationError) as exc:
                raise EnvVaultConfigurationError(f"无法读取本地保险箱密钥文件: {key_path}") from exc

        key_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        raw_key = secrets.token_bytes(32)
        encoded = base64.urlsafe_b64encode(raw_key).decode("ascii")
        fd = None
        try:
            fd = os.open(str(key_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            os.write(fd, (encoded + "\n").encode("ascii"))
            os.fsync(fd)
            return raw_key
        except FileExistsError:
            content = key_path.read_text(encoding="utf-8").strip()
            return _decode_master_key(content)
        finally:
            if fd is not None:
                with suppress(OSError):
                    os.close(fd)


class VaultKeyring:
    """Resolve active and historical AES-256-GCM keys and bind ciphertexts to tenant AAD."""

    def __init__(
        self,
        *,
        db_path: str | None = None,
        key: bytes | None = None,
        previous_keys: Iterable[bytes] = (),
    ) -> None:
        resolved_db = database_path(db_path)
        prev_list = list(previous_keys)
        if key is None:
            env_key = (
                os.environ.get("TC_STUDIO_CREDENTIAL_MASTER_KEY", "").strip()
                or os.environ.get("TC_STUDIO_EXTENSION_MASTER_KEY", "").strip()
            )
            if env_key:
                key = _decode_master_key(env_key)
            elif _is_local_dev_without_auth():
                key = _read_or_create_local_key(resolved_db)
            else:
                raise EnvVaultConfigurationError(
                    "生产或认证模式下必须配置 TC_STUDIO_CREDENTIAL_MASTER_KEY 或 TC_STUDIO_EXTENSION_MASTER_KEY"
                )

            raw_prev = (
                os.environ.get("TC_STUDIO_CREDENTIAL_PREVIOUS_KEYS", "").strip()
                or os.environ.get("TC_STUDIO_EXTENSION_PREVIOUS_KEYS", "").strip()
                or "[]"
            )
            try:
                parsed_prev = json.loads(raw_prev)
                if (
                    not isinstance(parsed_prev, list)
                    or len(parsed_prev) > _MAX_PREVIOUS_KEYS
                    or any(not isinstance(item, str) for item in parsed_prev)
                ):
                    raise ValueError
                prev_list = [_decode_master_key(item) for item in parsed_prev]
            except (ValueError, TypeError) as exc:
                raise EnvVaultConfigurationError("凭据历史主密钥配置无效") from exc

        keys = [key, *prev_list]
        if any(not isinstance(item, bytes) or len(item) != 32 for item in keys):
            raise EnvVaultConfigurationError("凭据主密钥必须为 32 字节")
        self.key_id = hashlib.sha256(key).hexdigest()[:16]
        self._keys: dict[str, bytes] = {
            hashlib.sha256(item).hexdigest()[:16]: item for item in keys
        }

    @staticmethod
    def associated_data(
        scope: AuthScope,
        *,
        visibility: str,
        record_kind: str,
        record_id: str,
    ) -> bytes:
        owner_aad = "" if visibility == "tenant" else str(scope.subject or "")
        payload = json.dumps(
            [
                "tc-studio-env-vault-v1",
                str(scope.issuer or ""),
                str(scope.tenant_id or ""),
                owner_aad,
                str(record_kind),
                str(record_id),
            ],
            ensure_ascii=False,
            separators=(",", ":"),
        )
        return payload.encode("utf-8")

    def seal_json(
        self,
        scope: AuthScope,
        *,
        visibility: str,
        record_kind: str,
        record_id: str,
        secret_dict: dict[str, Any],
    ) -> tuple[str, bytes]:
        encoded = json.dumps(
            secret_dict or {},
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
        if len(encoded) > _MAX_SECRET_PAYLOAD_BYTES:
            raise ValueError("凭据密文体过大")
        nonce = secrets.token_bytes(12)
        aad = self.associated_data(
            scope,
            visibility=visibility,
            record_kind=record_kind,
            record_id=record_id,
        )
        ciphertext = AESGCM(self._keys[self.key_id]).encrypt(nonce, encoded, aad)
        return self.key_id, nonce + ciphertext

    def unseal_json(
        self,
        scope: AuthScope,
        *,
        visibility: str,
        record_kind: str,
        record_id: str,
        key_id: str,
        ciphertext: bytes | bytearray | memoryview,
    ) -> dict[str, Any]:
        raw = bytes(ciphertext or b"")
        if not raw:
            return {}
        key = self._keys.get(key_id)
        if key is None:
            raise EnvVaultConfigurationError("缺少解密环境凭据所需的历史主密钥")
        aad = self.associated_data(
            scope,
            visibility=visibility,
            record_kind=record_kind,
            record_id=record_id,
        )
        try:
            plaintext = AESGCM(key).decrypt(raw[:12], raw[12:], aad).decode("utf-8")
            parsed = json.loads(plaintext)
        except (InvalidTag, ValueError, UnicodeError) as exc:
            raise EnvVaultConfigurationError("环境凭据完整性或租户上下文校验失败") from exc
        if not isinstance(parsed, dict):
            raise EnvVaultConfigurationError("解密后的凭据格式无效")
        return parsed


def _ensure_vault_schema(db_path: str) -> Any:
    connection = open_database(db_path)
    try:
        if is_postgres_url(db_path):
            stamp: tuple[str, int, int] = (f"pg::{db_path}", 0, 0)
        else:
            resolved = os.path.abspath(db_path)
            stat = os.stat(resolved)
            stamp = (resolved, stat.st_dev, stat.st_ino)
        with _schema_lock:
            if stamp not in _initialized_files:
                connection.executescript(ENV_VAULT_SCHEMA_SQL)
                _initialized_files.add(stamp)
        return connection
    except BaseException:
        connection.close()
        raise


def _split_env_fields(
    env: dict[str, Any],
    is_sensitive_fn: Callable[[str], bool],
) -> tuple[dict[str, Any], dict[str, Any]]:
    metadata: dict[str, Any] = {}
    secrets_map: dict[str, Any] = {}
    for key, value in env.items():
        if key in {"has_secret", "has_tc_secret", "has_live_push_key", "has_live_play_key"}:
            continue
        if isinstance(key, str) and key.startswith("has_") and is_sensitive_fn(key[4:]):
            continue
        if is_sensitive_fn(key):
            secrets_map[key] = "" if value is None else str(value)
        else:
            metadata[key] = value
    visibility = str(metadata.get("visibility") or "tenant").strip().lower()
    if visibility not in {"tenant", "personal"}:
        visibility = "tenant"
    metadata["visibility"] = visibility
    return metadata, secrets_map


def _normalize_visibility(value: Any) -> str:
    vis = str(value or "tenant").strip().lower()
    if vis not in {"tenant", "personal"}:
        raise ValueError("环境 visibility 必须是 'tenant' 或 'personal'")
    return vis


def _is_local_scope(scope: AuthScope) -> bool:
    return not str(scope.issuer or "").strip() and not str(scope.tenant_id or "").strip()


class EnvVaultStore:
    """Tenant- and visibility-scoped encrypted SQLite store for cloud environments."""

    def __init__(self, db_path: str | None = None) -> None:
        self.db_path = database_path(db_path)

    def _keyring(self) -> VaultKeyring:
        return VaultKeyring(db_path=self.db_path)

    @staticmethod
    def _commit(connection: sqlite3.Connection) -> None:
        if connection.in_transaction:
            connection.execute("COMMIT")

    @staticmethod
    def _rollback(connection: sqlite3.Connection) -> None:
        if connection.in_transaction:
            connection.execute("ROLLBACK")

    def maybe_migrate_legacy_config(
        self,
        scope: AuthScope,
        legacy_config_path: str | None,
        *,
        is_sensitive_fn: Callable[[str], bool],
    ) -> int:
        """One-time, idempotent migration from legacy local config.json into encrypted Vault."""
        if not legacy_config_path or not _is_local_scope(scope):
            return 0
        resolved_source = os.path.abspath(legacy_config_path)
        if not os.path.exists(resolved_source):
            return 0

        connection = _ensure_vault_schema(self.db_path)
        try:
            already = connection.execute(
                "SELECT 1 FROM cloud_environment_migrations WHERE issuer=? AND tenant_id=? AND source_path=?",
                (scope.issuer, scope.tenant_id, resolved_source),
            ).fetchone()
            if already is not None:
                return 0
        finally:
            connection.close()

        try:
            with open(resolved_source, "r", encoding="utf-8") as stream:
                legacy_data = json.load(stream)
        except (OSError, json.JSONDecodeError):
            return 0

        if not isinstance(legacy_data, dict):
            return 0

        environments = legacy_data.get("environments")
        migrated_count = 0
        already_marker = bool(legacy_data.get("_migrated_to_vault"))
        keyring = self._keyring() if (isinstance(environments, list) and environments and not already_marker) else None

        connection = _ensure_vault_schema(self.db_path)
        try:
            connection.execute("BEGIN IMMEDIATE")
            already = connection.execute(
                "SELECT 1 FROM cloud_environment_migrations WHERE issuer=? AND tenant_id=? AND source_path=?",
                (scope.issuer, scope.tenant_id, resolved_source),
            ).fetchone()
            if already is not None:
                self._rollback(connection)
                return 0

            existing_count = connection.execute(
                "SELECT COUNT(*) FROM cloud_environments WHERE issuer=? AND tenant_id=?",
                (scope.issuer, scope.tenant_id),
            ).fetchone()[0]

            now = time.time()
            if (
                existing_count == 0
                and isinstance(environments, list)
                and environments
                and not already_marker
                and keyring is not None
            ):
                for idx, raw_env in enumerate(environments):
                    if not isinstance(raw_env, dict):
                        continue
                    env_id = str(raw_env.get("id") or f"env_{uuid.uuid4().hex[:8]}").strip()
                    env_copy = dict(raw_env)
                    env_copy["id"] = env_id
                    env_copy.setdefault("visibility", "tenant")
                    metadata, secrets_map = _split_env_fields(env_copy, is_sensitive_fn)
                    visibility = metadata["visibility"]
                    key_id, ciphertext = keyring.seal_json(
                        scope,
                        visibility=visibility,
                        record_kind="environment",
                        record_id=env_id,
                        secret_dict=secrets_map,
                    )
                    owner_subject = scope.subject if visibility == "personal" else ""
                    connection.execute(
                        """
                        INSERT INTO cloud_environments (
                            issuer, tenant_id, env_id, visibility, owner_subject,
                            metadata_json, secrets_key_id, secrets_ciphertext,
                            sort_order, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            scope.issuer,
                            scope.tenant_id,
                            env_id,
                            visibility,
                            owner_subject,
                            json.dumps(metadata, ensure_ascii=False),
                            key_id,
                            ciphertext,
                            idx,
                            now,
                            now,
                        ),
                    )
                    migrated_count += 1

                active_id = str(legacy_data.get("active_env_id") or "").strip()
                if not active_id and environments and isinstance(environments[0], dict):
                    active_id = str(environments[0].get("id") or "").strip()
                if active_id:
                    connection.execute(
                        """
                        INSERT INTO cloud_environment_active (
                            issuer, tenant_id, owner_subject, active_env_id, updated_at
                        ) VALUES (?, ?, '', ?, ?)
                        ON CONFLICT(issuer, tenant_id, owner_subject)
                        DO UPDATE SET active_env_id=excluded.active_env_id, updated_at=excluded.updated_at
                        """,
                        (scope.issuer, scope.tenant_id, active_id, now),
                    )

            connection.execute(
                """
                INSERT INTO cloud_environment_migrations (
                    issuer, tenant_id, source_path, migrated_at, env_count
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (scope.issuer, scope.tenant_id, resolved_source, now, migrated_count),
            )
            self._commit(connection)
        except BaseException:
            self._rollback(connection)
            raise
        finally:
            connection.close()

        if migrated_count > 0:
            marker_payload = {
                "_migrated_to_vault": True,
                "migrated_env_count": migrated_count,
                "note": "Environment credentials have been migrated to encrypted SQLite Vault.",
            }
            temp_path = None
            try:
                src_dir = os.path.dirname(resolved_source) or "."
                with tempfile.NamedTemporaryFile(
                    mode="w",
                    encoding="utf-8",
                    dir=src_dir,
                    prefix=f".{os.path.basename(resolved_source)}.",
                    suffix=".tmp",
                    delete=False,
                ) as tmp:
                    temp_path = tmp.name
                    json.dump(marker_payload, tmp, ensure_ascii=False, indent=2)
                    tmp.flush()
                    os.fsync(tmp.fileno())
                os.chmod(temp_path, 0o600)
                os.replace(temp_path, resolved_source)
                temp_path = None
            except OSError:
                if temp_path and os.path.exists(temp_path):
                    with suppress(OSError):
                        os.remove(temp_path)
        return migrated_count

    def _decrypt_row(
        self,
        keyring: VaultKeyring,
        scope: AuthScope,
        row: sqlite3.Row,
    ) -> dict[str, Any]:
        metadata = json.loads(row["metadata_json"])
        if not isinstance(metadata, dict):
            metadata = {}
        visibility = str(row["visibility"] or "tenant")
        owner_subject = str(row["owner_subject"] or "")
        if visibility == "personal" and owner_subject != scope.subject:
            raise EnvVaultPermissionError("无权访问其他用户的个人环境凭据")
        unseal_scope = AuthScope(
            issuer=scope.issuer,
            tenant_id=scope.tenant_id,
            subject=owner_subject if visibility == "personal" else "",
        )
        secrets_map = keyring.unseal_json(
            unseal_scope,
            visibility=visibility,
            record_kind="environment",
            record_id=str(row["env_id"]),
            key_id=str(row["secrets_key_id"] or ""),
            ciphertext=row["secrets_ciphertext"],
        )
        merged = {
            **metadata,
            **secrets_map,
            "id": str(row["env_id"]),
            "visibility": visibility,
        }
        if visibility == "personal":
            merged["owner_subject"] = owner_subject
        return merged

    def load_raw(
        self,
        scope: AuthScope | None = None,
        *,
        legacy_config_path: str | None = None,
        is_sensitive_fn: Callable[[str], bool],
    ) -> dict[str, Any]:
        active_scope = scope or runtime_auth_scope.get()
        self.maybe_migrate_legacy_config(
            active_scope,
            legacy_config_path,
            is_sensitive_fn=is_sensitive_fn,
        )
        connection = _ensure_vault_schema(self.db_path)
        try:
            rows = connection.execute(
                """
                SELECT env_id, visibility, owner_subject, metadata_json, secrets_key_id, secrets_ciphertext
                FROM cloud_environments
                WHERE issuer = ? AND tenant_id = ?
                  AND (visibility = 'tenant' OR owner_subject = ?)
                ORDER BY sort_order ASC, created_at ASC, env_id ASC
                """,
                (active_scope.issuer, active_scope.tenant_id, active_scope.subject),
            ).fetchall()

            personal_active = connection.execute(
                """
                SELECT active_env_id FROM cloud_environment_active
                WHERE issuer = ? AND tenant_id = ? AND owner_subject = ?
                """,
                (active_scope.issuer, active_scope.tenant_id, active_scope.subject),
            ).fetchone()
            tenant_active = connection.execute(
                """
                SELECT active_env_id FROM cloud_environment_active
                WHERE issuer = ? AND tenant_id = ? AND owner_subject = ''
                """,
                (active_scope.issuer, active_scope.tenant_id),
            ).fetchone()

            if not rows:
                fallback_active = (
                    str(personal_active["active_env_id"])
                    if personal_active
                    else (str(tenant_active["active_env_id"]) if tenant_active else "")
                )
                if fallback_active:
                    return {"active_env_id": fallback_active, "environments": []}
                return {}

            keyring = self._keyring()
            environments = [self._decrypt_row(keyring, active_scope, row) for row in rows]
            visible_ids = {env["id"] for env in environments}

            active_env_id = ""
            if personal_active and personal_active["active_env_id"] in visible_ids:
                active_env_id = str(personal_active["active_env_id"])
            elif tenant_active and tenant_active["active_env_id"] in visible_ids:
                active_env_id = str(tenant_active["active_env_id"])
            else:
                active_env_id = environments[0]["id"]

            return {
                "active_env_id": active_env_id,
                "environments": environments,
            }
        finally:
            connection.close()

    def save_all(
        self,
        new_config: dict[str, Any],
        *,
        scope: AuthScope | None = None,
        is_sensitive_fn: Callable[[str], bool],
    ) -> dict[str, Any]:
        active_scope = scope or runtime_auth_scope.get()
        environments = new_config.get("environments", [])
        if not isinstance(environments, list):
            raise ValueError("environments 必须是列表")

        keyring = self._keyring()
        now = time.time()
        connection = _ensure_vault_schema(self.db_path)
        try:
            connection.execute("BEGIN IMMEDIATE")
            existing_rows = connection.execute(
                """
                SELECT env_id, visibility, owner_subject, created_at
                FROM cloud_environments
                WHERE issuer = ? AND tenant_id = ?
                """,
                (active_scope.issuer, active_scope.tenant_id),
            ).fetchall()
            existing_by_id = {str(r["env_id"]): r for r in existing_rows}

            kept_ids: set[str] = set()
            for idx, env in enumerate(environments):
                if not isinstance(env, dict):
                    raise ValueError("环境配置必须是对象")
                env_copy = dict(env)
                env_id = str(env_copy.get("id") or f"env_{uuid.uuid4().hex[:8]}").strip()
                env_copy["id"] = env_id
                visibility = _normalize_visibility(env_copy.get("visibility", "tenant"))
                env_copy["visibility"] = visibility
                existing_row = existing_by_id.get(env_id)
                if existing_row and existing_row["visibility"] == "personal" and existing_row["owner_subject"] != active_scope.subject:
                    raise EnvVaultPermissionError(f"无权覆盖其他用户的个人环境 '{env_id}'")

                metadata, secrets_map = _split_env_fields(env_copy, is_sensitive_fn)
                owner_subject = active_scope.subject if visibility == "personal" else ""
                key_id, ciphertext = keyring.seal_json(
                    active_scope,
                    visibility=visibility,
                    record_kind="environment",
                    record_id=env_id,
                    secret_dict=secrets_map,
                )
                created_at = float(existing_row["created_at"]) if existing_row else now
                connection.execute(
                    """
                    INSERT INTO cloud_environments (
                        issuer, tenant_id, env_id, visibility, owner_subject,
                        metadata_json, secrets_key_id, secrets_ciphertext,
                        sort_order, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(issuer, tenant_id, env_id) DO UPDATE SET
                        visibility=excluded.visibility,
                        owner_subject=excluded.owner_subject,
                        metadata_json=excluded.metadata_json,
                        secrets_key_id=excluded.secrets_key_id,
                        secrets_ciphertext=excluded.secrets_ciphertext,
                        sort_order=excluded.sort_order,
                        updated_at=excluded.updated_at
                    """,
                    (
                        active_scope.issuer,
                        active_scope.tenant_id,
                        env_id,
                        visibility,
                        owner_subject,
                        json.dumps(metadata, ensure_ascii=False),
                        key_id,
                        ciphertext,
                        idx,
                        created_at,
                        now,
                    ),
                )
                kept_ids.add(env_id)

            for env_id, row in existing_by_id.items():
                if env_id in kept_ids:
                    continue
                if row["visibility"] == "personal" and row["owner_subject"] != active_scope.subject:
                    continue
                connection.execute(
                    "DELETE FROM cloud_environments WHERE issuer=? AND tenant_id=? AND env_id=?",
                    (active_scope.issuer, active_scope.tenant_id, env_id),
                )

            active_env_id = str(new_config.get("active_env_id") or "").strip()
            if active_env_id:
                active_row = connection.execute(
                    "SELECT visibility FROM cloud_environments WHERE issuer=? AND tenant_id=? AND env_id=?",
                    (active_scope.issuer, active_scope.tenant_id, active_env_id),
                ).fetchone()
                active_owner = active_scope.subject if (active_row and active_row["visibility"] == "personal") else ""
                if active_owner == "":
                    connection.execute(
                        "DELETE FROM cloud_environment_active WHERE issuer=? AND tenant_id=? AND owner_subject=?",
                        (active_scope.issuer, active_scope.tenant_id, active_scope.subject),
                    )
                connection.execute(
                    """
                    INSERT INTO cloud_environment_active (
                        issuer, tenant_id, owner_subject, active_env_id, updated_at
                    ) VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(issuer, tenant_id, owner_subject)
                    DO UPDATE SET active_env_id=excluded.active_env_id, updated_at=excluded.updated_at
                    """,
                    (active_scope.issuer, active_scope.tenant_id, active_owner, active_env_id, now),
                )
            self._commit(connection)
            return new_config
        except BaseException:
            self._rollback(connection)
            raise
        finally:
            connection.close()

    def save_environment(
        self,
        env_data: dict[str, Any],
        *,
        scope: AuthScope | None = None,
        default_env: dict[str, Any],
        validate_delay_fn: Callable[..., float],
        is_sensitive_fn: Callable[[str], bool],
        is_masked_fn: Callable[[str], bool],
        legacy_config_path: str | None = None,
    ) -> str:
        active_scope = scope or runtime_auth_scope.get()
        self.maybe_migrate_legacy_config(
            active_scope,
            legacy_config_path,
            is_sensitive_fn=is_sensitive_fn,
        )
        keyring = self._keyring()
        payload = dict(env_data)
        now = time.time()
        connection = _ensure_vault_schema(self.db_path)
        try:
            connection.execute("BEGIN IMMEDIATE")
            env_id = str(payload.get("id") or "").strip()
            is_new = not env_id
            if not env_id:
                env_id = f"env_{uuid.uuid4().hex[:8]}"
                payload["id"] = env_id

            existing_row = connection.execute(
                """
                SELECT env_id, visibility, owner_subject, metadata_json, secrets_key_id, secrets_ciphertext, sort_order, created_at
                FROM cloud_environments
                WHERE issuer = ? AND tenant_id = ? AND env_id = ?
                """,
                (active_scope.issuer, active_scope.tenant_id, env_id),
            ).fetchone()

            if existing_row is not None:
                if existing_row["visibility"] == "personal" and existing_row["owner_subject"] != active_scope.subject:
                    raise EnvVaultPermissionError("无权修改其他用户的个人环境")
                existing_env = self._decrypt_row(keyring, active_scope, existing_row)
                payload["delay_sec"] = validate_delay_fn(
                    payload.get("delay_sec", existing_env.get("delay_sec")),
                    default=default_env["delay_sec"],
                )
                visibility = (
                    _normalize_visibility(payload["visibility"])
                    if "visibility" in payload and payload["visibility"] is not None
                    else str(existing_row["visibility"])
                )
                payload["visibility"] = visibility
                all_sec_keys = {
                    k for k in list(existing_env.keys()) + list(payload.keys()) if is_sensitive_fn(k)
                }
                for sec_field in all_sec_keys:
                    submitted_val = str(payload.get(sec_field) or "").strip()
                    if not submitted_val or is_masked_fn(submitted_val):
                        payload[sec_field] = existing_env.get(sec_field, "")
                    else:
                        payload[sec_field] = submitted_val
                merged = {**existing_env, **payload, "id": env_id, "visibility": visibility}
                sort_order = int(existing_row["sort_order"])
                created_at = float(existing_row["created_at"])
            else:
                # Seed default starter env if scope has none so updating or adding preserves defaults.
                existing_count = connection.execute(
                    "SELECT COUNT(*) FROM cloud_environments WHERE issuer=? AND tenant_id=?",
                    (active_scope.issuer, active_scope.tenant_id),
                ).fetchone()[0]
                if existing_count == 0 and env_id == default_env["id"]:
                    base_env = dict(default_env)
                    payload["delay_sec"] = validate_delay_fn(
                        payload.get("delay_sec", base_env.get("delay_sec")),
                        default=default_env["delay_sec"],
                    )
                    visibility = _normalize_visibility(payload.get("visibility", "tenant"))
                    payload["visibility"] = visibility
                    for sec_field in {
                        k for k in list(base_env.keys()) + list(payload.keys()) if is_sensitive_fn(k)
                    }:
                        submitted_val = str(payload.get(sec_field) or "").strip()
                        if not submitted_val or is_masked_fn(submitted_val):
                            payload[sec_field] = base_env.get(sec_field, "")
                        else:
                            payload[sec_field] = submitted_val
                    merged = {**base_env, **payload, "id": env_id, "visibility": visibility}
                    sort_order = 0
                    created_at = now
                else:
                    if existing_count == 0 and env_id != default_env["id"]:
                        default_copy = dict(default_env)
                        default_copy["visibility"] = "tenant"
                        def_meta, def_sec = _split_env_fields(default_copy, is_sensitive_fn)
                        def_kid, def_ct = keyring.seal_json(
                            active_scope,
                            visibility="tenant",
                            record_kind="environment",
                            record_id=str(default_copy["id"]),
                            secret_dict=def_sec,
                        )
                        connection.execute(
                            """
                            INSERT INTO cloud_environments (
                                issuer, tenant_id, env_id, visibility, owner_subject,
                                metadata_json, secrets_key_id, secrets_ciphertext,
                                sort_order, created_at, updated_at
                            ) VALUES (?, ?, ?, 'tenant', '', ?, ?, ?, 0, ?, ?)
                            """,
                            (
                                active_scope.issuer,
                                active_scope.tenant_id,
                                str(default_copy["id"]),
                                json.dumps(def_meta, ensure_ascii=False),
                                def_kid,
                                def_ct,
                                now,
                                now,
                            ),
                        )
                        connection.execute(
                            """
                            INSERT INTO cloud_environment_active (
                                issuer, tenant_id, owner_subject, active_env_id, updated_at
                            ) VALUES (?, ?, '', ?, ?)
                            ON CONFLICT(issuer, tenant_id, owner_subject)
                            DO UPDATE SET active_env_id=excluded.active_env_id, updated_at=excluded.updated_at
                            """,
                            (active_scope.issuer, active_scope.tenant_id, str(default_copy["id"]), now),
                        )

                    payload["delay_sec"] = validate_delay_fn(
                        payload.get("delay_sec"),
                        default=default_env["delay_sec"],
                    )
                    visibility = _normalize_visibility(payload.get("visibility", "tenant"))
                    payload["visibility"] = visibility
                    for key in list(payload.keys()):
                        if is_sensitive_fn(key):
                            submitted_val = str(payload.get(key) or "").strip()
                            if is_masked_fn(submitted_val):
                                payload[key] = ""
                            else:
                                payload[key] = submitted_val
                    merged = {**payload, "id": env_id, "visibility": visibility}
                    max_order = connection.execute(
                        "SELECT COALESCE(MAX(sort_order), -1) FROM cloud_environments WHERE issuer=? AND tenant_id=?",
                        (active_scope.issuer, active_scope.tenant_id),
                    ).fetchone()[0]
                    sort_order = int(max_order) + 1
                    created_at = now

            metadata, secrets_map = _split_env_fields(merged, is_sensitive_fn)
            owner_subject = active_scope.subject if metadata["visibility"] == "personal" else ""
            seal_scope = AuthScope(
                issuer=active_scope.issuer,
                tenant_id=active_scope.tenant_id,
                subject=owner_subject,
            )
            key_id, ciphertext = keyring.seal_json(
                seal_scope,
                visibility=metadata["visibility"],
                record_kind="environment",
                record_id=env_id,
                secret_dict=secrets_map,
            )
            connection.execute(
                """
                INSERT INTO cloud_environments (
                    issuer, tenant_id, env_id, visibility, owner_subject,
                    metadata_json, secrets_key_id, secrets_ciphertext,
                    sort_order, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(issuer, tenant_id, env_id) DO UPDATE SET
                    visibility=excluded.visibility,
                    owner_subject=excluded.owner_subject,
                    metadata_json=excluded.metadata_json,
                    secrets_key_id=excluded.secrets_key_id,
                    secrets_ciphertext=excluded.secrets_ciphertext,
                    updated_at=excluded.updated_at
                """,
                (
                    active_scope.issuer,
                    active_scope.tenant_id,
                    env_id,
                    metadata["visibility"],
                    owner_subject,
                    json.dumps(metadata, ensure_ascii=False),
                    key_id,
                    ciphertext,
                    sort_order,
                    created_at,
                    now,
                ),
            )
            visible_count = connection.execute(
                """
                SELECT COUNT(*) FROM cloud_environments
                WHERE issuer=? AND tenant_id=? AND (visibility='tenant' OR owner_subject=?)
                """,
                (active_scope.issuer, active_scope.tenant_id, active_scope.subject),
            ).fetchone()[0]
            if is_new and visible_count == 1:
                active_owner = active_scope.subject if metadata["visibility"] == "personal" else ""
                connection.execute(
                    """
                    INSERT INTO cloud_environment_active (
                        issuer, tenant_id, owner_subject, active_env_id, updated_at
                    ) VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(issuer, tenant_id, owner_subject)
                    DO UPDATE SET active_env_id=excluded.active_env_id, updated_at=excluded.updated_at
                    """,
                    (active_scope.issuer, active_scope.tenant_id, active_owner, env_id, now),
                )
            self._commit(connection)
            return env_id
        except BaseException:
            self._rollback(connection)
            raise
        finally:
            connection.close()

    def switch_environment(
        self,
        env_id: str,
        *,
        scope: AuthScope | None = None,
        legacy_config_path: str | None = None,
        is_sensitive_fn: Callable[[str], bool],
    ) -> None:
        active_scope = scope or runtime_auth_scope.get()
        self.maybe_migrate_legacy_config(
            active_scope,
            legacy_config_path,
            is_sensitive_fn=is_sensitive_fn,
        )
        now = time.time()
        connection = _ensure_vault_schema(self.db_path)
        try:
            connection.execute("BEGIN IMMEDIATE")
            target = connection.execute(
                """
                SELECT visibility, owner_subject
                FROM cloud_environments
                WHERE issuer = ? AND tenant_id = ? AND env_id = ?
                """,
                (active_scope.issuer, active_scope.tenant_id, env_id),
            ).fetchone()
            if target is None:
                raise ValueError(f"环境 ID {env_id} 不存在")
            if target["visibility"] == "personal" and target["owner_subject"] != active_scope.subject:
                raise EnvVaultPermissionError("无权切换到其他用户的个人环境")

            active_owner = active_scope.subject if target["visibility"] == "personal" else ""
            if active_owner == "" and active_scope.subject:
                connection.execute(
                    "DELETE FROM cloud_environment_active WHERE issuer=? AND tenant_id=? AND owner_subject=?",
                    (active_scope.issuer, active_scope.tenant_id, active_scope.subject),
                )
            connection.execute(
                """
                INSERT INTO cloud_environment_active (
                    issuer, tenant_id, owner_subject, active_env_id, updated_at
                ) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(issuer, tenant_id, owner_subject)
                DO UPDATE SET active_env_id=excluded.active_env_id, updated_at=excluded.updated_at
                """,
                (active_scope.issuer, active_scope.tenant_id, active_owner, env_id, now),
            )
            self._commit(connection)
        except BaseException:
            self._rollback(connection)
            raise
        finally:
            connection.close()

    def delete_environment(
        self,
        env_id: str,
        *,
        scope: AuthScope | None = None,
        legacy_config_path: str | None = None,
        is_sensitive_fn: Callable[[str], bool],
    ) -> None:
        active_scope = scope or runtime_auth_scope.get()
        self.maybe_migrate_legacy_config(
            active_scope,
            legacy_config_path,
            is_sensitive_fn=is_sensitive_fn,
        )
        now = time.time()
        connection = _ensure_vault_schema(self.db_path)
        try:
            connection.execute("BEGIN IMMEDIATE")
            rows = connection.execute(
                """
                SELECT env_id, visibility, owner_subject
                FROM cloud_environments
                WHERE issuer = ? AND tenant_id = ?
                  AND (visibility = 'tenant' OR owner_subject = ?)
                ORDER BY sort_order ASC, created_at ASC, env_id ASC
                """,
                (active_scope.issuer, active_scope.tenant_id, active_scope.subject),
            ).fetchall()
            target = next((r for r in rows if r["env_id"] == env_id), None)
            if target is None:
                # Also check if a personal env of another user exists under that ID
                hidden = connection.execute(
                    "SELECT 1 FROM cloud_environments WHERE issuer=? AND tenant_id=? AND env_id=?",
                    (active_scope.issuer, active_scope.tenant_id, env_id),
                ).fetchone()
                if hidden is not None:
                    raise EnvVaultPermissionError("无权删除其他用户的个人环境")
                raise ValueError(f"环境 ID {env_id} 不存在")
            if len(rows) <= 1:
                raise ValueError("至少需要保留一个环境配置，无法全部删除")

            connection.execute(
                "DELETE FROM cloud_environments WHERE issuer=? AND tenant_id=? AND env_id=?",
                (active_scope.issuer, active_scope.tenant_id, env_id),
            )
            remaining = [r for r in rows if r["env_id"] != env_id]
            fallback_row = next(
                (r for r in remaining if r["visibility"] == "tenant"),
                remaining[0],
            )
            fallback_id = str(fallback_row["env_id"])
            connection.execute(
                """
                UPDATE cloud_environment_active
                SET active_env_id = ?, updated_at = ?
                WHERE issuer = ? AND tenant_id = ? AND active_env_id = ?
                """,
                (fallback_id, now, active_scope.issuer, active_scope.tenant_id, env_id),
            )
            self._commit(connection)
        except BaseException:
            self._rollback(connection)
            raise
        finally:
            connection.close()
