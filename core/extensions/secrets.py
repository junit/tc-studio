"""Authenticated secret storage with identity-bound ciphertext and key rotation."""

from __future__ import annotations

import base64
from contextlib import nullcontext
import hashlib
import json
import os
import re
import secrets
import time
from typing import Any, Iterable

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from core.runtime_context import AuthScope
from .store import ExtensionConflict, ExtensionPermissionError, ExtensionStore, encode, scope_values


def validate_credential_entry(field: str, value: str) -> None:
    """Validate one credential field consistently across API, import, build and candidate flows."""
    if not isinstance(value, str) or not value:
        raise ValueError("凭据值必须是非空字符串")
    if "\0" in value:
        raise ValueError("凭据值不能包含 NUL 字符")
    if field in {"token", "api_key"} or field.startswith("header."):
        if any(not 32 <= ord(char) < 127 for char in value):
            raise ValueError("请求头凭据必须是可见 ASCII，环境变量不能含 NUL")


class SecretConfigurationError(ValueError):
    pass


def _key(value: str) -> bytes:
    try:
        decoded = base64.b64decode(value.encode("ascii"), altchars=b"-_", validate=True)
    except (ValueError, UnicodeError) as exc:
        raise SecretConfigurationError("扩展主密钥必须是 Base64 编码的 32 字节密钥") from exc
    if len(decoded) != 32:
        raise SecretConfigurationError("扩展主密钥必须是 Base64 编码的 32 字节密钥")
    return decoded


class SecretVault:
    def __init__(self, store: ExtensionStore, *, key: bytes | None = None, previous_keys: Iterable[bytes] = ()):
        self.store = store
        if key is None:
            value = os.environ.get("TC_STUDIO_EXTENSION_MASTER_KEY", "")
            if not value:
                raise SecretConfigurationError("尚未配置 TC_STUDIO_EXTENSION_MASTER_KEY")
            key = _key(value)
            previous = os.environ.get("TC_STUDIO_EXTENSION_PREVIOUS_KEYS", "[]")
            try:
                old = json.loads(previous)
                if not isinstance(old, list) or len(old) > 8 or any(not isinstance(item, str) for item in old):
                    raise ValueError
                previous_keys = [_key(item) for item in old]
            except (ValueError, TypeError) as exc:
                raise SecretConfigurationError("扩展历史主密钥配置无效") from exc
        keys = [key, *previous_keys]
        if any(not isinstance(item, bytes) or len(item) != 32 for item in keys):
            raise SecretConfigurationError("扩展主密钥必须为 32 字节")
        self.key_id = hashlib.sha256(key).hexdigest()[:16]
        self._keys = {hashlib.sha256(item).hexdigest()[:16]: item for item in keys}

    @staticmethod
    def associated(scope: AuthScope, asset_id: str, field: str) -> bytes:
        return encode(["tc-studio-extension-v1", *scope_values(scope), asset_id, field]).encode("utf-8")

    def seal(self, scope: AuthScope, asset_id: str, field: str, plaintext: str) -> tuple[str, bytes]:
        data = plaintext.encode("utf-8")
        if len(data) > 128 * 1024:
            raise ValueError("扩展密钥数据过大")
        nonce = secrets.token_bytes(12)
        ciphertext = AESGCM(self._keys[self.key_id]).encrypt(nonce, data, self.associated(scope, asset_id, field))
        return self.key_id, nonce + ciphertext

    def unseal(self, scope: AuthScope, asset_id: str, field: str, key_id: str, ciphertext: bytes) -> str:
        key = self._keys.get(key_id)
        if key is None:
            raise SecretConfigurationError("缺少解密所需的历史主密钥")
        try:
            data = bytes(ciphertext)
            return AESGCM(key).decrypt(data[:12], data[12:], self.associated(scope, asset_id, field)).decode("utf-8")
        except (InvalidTag, ValueError, UnicodeError) as exc:
            raise SecretConfigurationError("扩展密钥完整性检查失败") from exc

    def put(
        self, scope: AuthScope, asset_id: str, values: dict[str, str | None], *,
        expected_version: int | None = None, invalidate: bool = True,
        invalidate_config: bool = True,
        lease: tuple[str, str] | None = None,
        connection=None,
    ) -> dict[str, Any]:
        """Omitted fields survive; null deletes. A refresh write may require a live lease."""
        if not isinstance(values, dict) or len(values) > 32:
            raise ValueError("密钥字段无效")
        sealed = {}
        for field, value in values.items():
            if not isinstance(field, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_.-]{0,79}", field):
                raise ValueError("密钥字段名无效")
            if value is not None and (not isinstance(value, str) or len(value.encode("utf-8")) > 128 * 1024):
                raise ValueError("密钥必须是受限字符串或 null")
            sealed[field] = self.seal(scope, asset_id, field, value) if value is not None else None
        identity = scope_values(scope)
        with nullcontext(connection) if connection is not None else self.store.connection(write=True) as connection:
            now = time.time()
            asset = self.store._get(connection, scope, asset_id)
            if asset["visibility"] != "personal" or asset["owner_subject"] != scope.subject:
                raise ExtensionPermissionError("共享模板不能保存个人密钥，请先创建个人连接")
            if expected_version is not None and asset["version"] != expected_version:
                raise ExtensionConflict("密钥对应的配置已变更")
            if asset["kind"] == "source" and any(value is not None for value in values.values()):
                from .source_access import current_source
                current_source(self.store, connection, scope, asset_id, expected_version)
            if lease:
                purpose, lease_id = lease
                active = connection.execute(
                    "SELECT 1 FROM extension_leases WHERE issuer=? AND tenant_id=? AND owner_subject=? "
                    "AND resource=? AND purpose=? AND lease_id=? AND expires_at>?",
                    (*identity, asset_id, purpose, lease_id, now),
                ).fetchone()
                if active is None:
                    raise ExtensionConflict("密钥刷新租约已失效")
            for field, value in sealed.items():
                if value is None:
                    connection.execute(
                        "DELETE FROM extension_secrets WHERE issuer=? AND tenant_id=? AND owner_subject=? AND asset_id=? AND field=?",
                        (*identity, asset_id, field),
                    )
                else:
                    key_id, ciphertext = value
                    connection.execute(
                        "INSERT INTO extension_secrets(issuer,tenant_id,owner_subject,asset_id,field,key_id,ciphertext,updated_at) "
                        "VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(issuer,tenant_id,owner_subject,asset_id,field) "
                        "DO UPDATE SET key_id=excluded.key_id,ciphertext=excluded.ciphertext,updated_at=excluded.updated_at",
                        (*identity, asset_id, field, key_id, ciphertext, now),
                    )
            if invalidate:
                connection.execute(
                    "UPDATE extension_assets SET credential_version=?,version=version+?,updated_at=? WHERE id=?",
                    (asset["credential_version"] + 1, int(invalidate_config), now, asset_id),
                )
                if not invalidate_config:
                    # OAuth token/client/discovery rotation changes the
                    # credential generation, but it does not change the
                    # remote MCP definitions that the user already reviewed.
                    # Advance the catalog's credential baseline in the same
                    # transaction so a refresh cannot strand a usable
                    # directory in the stale state.
                    connection.execute(
                        "UPDATE extension_catalogs SET credential_version=? "
                        "WHERE issuer=? AND tenant_id=? AND owner_subject=? AND asset_id=? "
                        "AND credential_version=? AND asset_version=?",
                        (asset["credential_version"] + 1, *identity, asset_id,
                         asset["credential_version"], asset["version"]),
                    )
            self.store._audit(connection, scope, asset_id, "credentials.update")
            return self.store._get(connection, scope, asset_id)

    def get(self, scope: AuthScope, asset_id: str, field: str) -> str | None:
        with self.store.connection() as connection:
            asset = self.store._get(connection, scope, asset_id)
            if asset["owner_subject"] != scope.subject or asset["visibility"] != "personal":
                raise ExtensionPermissionError("无权读取共享模板的个人密钥")
            row = connection.execute(
                "SELECT key_id,ciphertext FROM extension_secrets WHERE issuer=? AND tenant_id=? AND owner_subject=? "
                "AND asset_id=? AND field=?", (*scope_values(scope), asset_id, field),
            ).fetchone()
            return None if row is None else self.unseal(scope, asset_id, field, row["key_id"], row["ciphertext"])

    @staticmethod
    def metadata(store: ExtensionStore, scope: AuthScope, asset_id: str, *, connection=None) -> dict[str, dict[str, bool]]:
        with nullcontext(connection) if connection is not None else store.connection() as connection:
            asset = store._get(connection, scope, asset_id)
            if asset["owner_subject"] != scope.subject or asset["visibility"] != "personal":
                return {}
            rows = connection.execute(
                "SELECT field FROM extension_secrets WHERE issuer=? AND tenant_id=? AND owner_subject=? AND asset_id=?",
                (*scope_values(scope), asset_id),
            ).fetchall()
            return {row["field"]: {"configured": True} for row in rows}

    def rotate(self, scope: AuthScope, asset_id: str) -> int:
        """Re-encrypt only accessible personal secrets, atomically, without exposing values."""
        count = 0
        with self.store.connection(write=True) as connection:
            asset = self.store._get(connection, scope, asset_id)
            if asset["owner_subject"] != scope.subject or asset["visibility"] != "personal":
                raise ExtensionPermissionError("无权轮换此扩展的个人密钥")
            rows = connection.execute(
                "SELECT field,key_id,ciphertext FROM extension_secrets WHERE issuer=? AND tenant_id=? AND owner_subject=? AND asset_id=?",
                (*scope_values(scope), asset_id),
            ).fetchall()
            for row in rows:
                if row["key_id"] == self.key_id:
                    continue
                value = self.unseal(scope, asset_id, row["field"], row["key_id"], row["ciphertext"])
                key_id, ciphertext = self.seal(scope, asset_id, row["field"], value)
                connection.execute(
                    "UPDATE extension_secrets SET key_id=?,ciphertext=?,updated_at=? WHERE issuer=? AND tenant_id=? "
                    "AND owner_subject=? AND asset_id=? AND field=?",
                    (key_id, ciphertext, time.time(), *scope_values(scope), asset_id, row["field"]),
                )
                count += 1
            if count:
                self.store._audit(connection, scope, asset_id, "credentials.rotate")
        return count
