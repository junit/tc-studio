"""Tenant-scoped SQLite storage for dynamically imported OpenAPI 3.0 services."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from typing import Any, Literal

from .db_backend import is_postgres_url
from .env_vault import VaultKeyring
from .persistence import database_path, open_database
from .runtime_context import AuthScope, runtime_auth_scope

ALLOWED_AUTH_TYPES = frozenset({"none", "bearer", "api_key", "basic", "headers"})

OPENAPI_STORE_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS openapi_services (
    issuer TEXT NOT NULL DEFAULT '',
    tenant_id TEXT NOT NULL DEFAULT '',
    service_id TEXT NOT NULL,
    name TEXT NOT NULL,
    short_name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    base_url TEXT NOT NULL,
    spec_url TEXT NOT NULL DEFAULT '',
    auth_type TEXT NOT NULL DEFAULT 'none'
        CHECK(auth_type IN ('none', 'bearer', 'api_key', 'basic', 'headers')),
    auth_config_json TEXT NOT NULL DEFAULT '{}',
    secrets_key_id TEXT NOT NULL DEFAULT '',
    secrets_ciphertext BLOB NOT NULL DEFAULT X'',
    spec_hash TEXT NOT NULL DEFAULT '',
    catalog_json TEXT NOT NULL DEFAULT '[]',
    risk_overrides_json TEXT NOT NULL DEFAULT '{}',
    api_count INTEGER NOT NULL DEFAULT 0,
    high_risk_count INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    PRIMARY KEY (issuer, tenant_id, service_id)
);

CREATE INDEX IF NOT EXISTS idx_openapi_services_scope
    ON openapi_services(issuer, tenant_id, updated_at);
"""

_schema_lock = threading.RLock()
_initialized_files: set[tuple[str, int, int]] = set()


def _ensure_openapi_schema(db_path: str) -> Any:
    import os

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
                connection.executescript(OPENAPI_STORE_SCHEMA_SQL)
                _initialized_files.add(stamp)
        return connection
    except BaseException:
        connection.close()
        raise


def validate_header_text(label: str, value: str) -> str:
    text = str(value or "")
    if not text:
        raise ValueError(f"{label} 不能为空")
    if "\0" in text or "\r" in text or "\n" in text:
        raise ValueError(f"{label} 包含非法控制字符")
    if any(not 32 <= ord(ch) < 127 for ch in text):
        raise ValueError(f"{label} 必须仅包含可见 ASCII 字符")
    return text


def _is_masked_secret(value: Any) -> bool:
    if not isinstance(value, str) or not value:
        return False
    return "*" in value or "•" in value or value.startswith("...")


def normalize_auth_payload(
    auth_type: str,
    auth_config: dict[str, Any] | None,
    auth_secrets: dict[str, Any] | None,
    *,
    existing_secrets: dict[str, Any] | None = None,
) -> tuple[str, dict[str, Any], dict[str, Any]]:
    norm_type = str(auth_type or "none").strip().lower()
    if norm_type not in ALLOWED_AUTH_TYPES:
        raise ValueError(f"不支持的鉴权类型: {auth_type}")

    cfg_in = dict(auth_config or {})
    sec_in = dict(auth_secrets or {})
    prev = dict(existing_secrets or {})

    def _pick_secret(key: str, *, require_ascii: bool = True) -> str:
        raw = sec_in.get(key)
        if raw is None or (isinstance(raw, str) and (not raw.strip() or _is_masked_secret(raw))):
            existing = str(prev.get(key) or "")
            return existing
        text = str(raw).strip()
        if "\0" in text or "\r" in text or "\n" in text:
            raise ValueError(f"凭据字段 {key} 包含非法控制字符")
        if require_ascii:
            validate_header_text(f"凭据字段 {key}", text)
        return text

    clean_cfg: dict[str, Any] = {}
    clean_sec: dict[str, Any] = {}

    if norm_type == "none":
        return "none", clean_cfg, clean_sec

    if norm_type == "bearer":
        token = _pick_secret("token")
        if not token:
            raise ValueError("Bearer Token 鉴权需要填写 token")
        clean_sec["token"] = token
        return norm_type, clean_cfg, clean_sec

    if norm_type == "api_key":
        location = str(cfg_in.get("in") or "header").strip().lower()
        if location not in {"header", "query"}:
            raise ValueError("API Key 位置仅支持 'header' 或 'query'")
        param_name = str(cfg_in.get("name") or "X-API-Key").strip()
        validate_header_text("API Key 参数名", param_name)
        api_key = _pick_secret("api_key", require_ascii=(location == "header"))
        if not api_key:
            raise ValueError("API Key 鉴权需要填写 api_key")
        clean_cfg["in"] = location
        clean_cfg["name"] = param_name
        clean_sec["api_key"] = api_key
        return norm_type, clean_cfg, clean_sec

    if norm_type == "basic":
        username = str(cfg_in.get("username") or "").strip()
        if not username:
            raise ValueError("Basic 鉴权需要填写用户名 username")
        if "\0" in username or "\r" in username or "\n" in username or ":" in username:
            raise ValueError("Basic 鉴权用户名不能包含冒号或控制字符")
        password = _pick_secret("password", require_ascii=False)
        if not password:
            raise ValueError("Basic 鉴权需要填写密码 password")
        clean_cfg["username"] = username
        clean_sec["password"] = password
        return norm_type, clean_cfg, clean_sec

    # norm_type == "headers"
    raw_headers = sec_in.get("headers")
    prev_headers = prev.get("headers") if isinstance(prev.get("headers"), dict) else {}
    merged_headers: dict[str, str] = {}
    if isinstance(raw_headers, dict) and raw_headers:
        for h_name, h_val in raw_headers.items():
            clean_name = validate_header_text("自定义请求头名称", str(h_name).strip())
            val_str = str(h_val or "").strip()
            if (not val_str or _is_masked_secret(val_str)) and clean_name in prev_headers:
                merged_headers[clean_name] = str(prev_headers[clean_name])
            elif val_str:
                merged_headers[clean_name] = validate_header_text(
                    f"自定义请求头 {clean_name}", val_str
                )
    elif prev_headers:
        merged_headers = {str(k): str(v) for k, v in prev_headers.items() if str(v)}

    if not merged_headers:
        raise ValueError("自定义请求头鉴权至少需要配置一个请求头键值对")
    clean_sec["headers"] = merged_headers
    return norm_type, clean_cfg, clean_sec


class OpenApiServiceStore:
    """Tenant-scoped SQLite store + AES-256-GCM encrypted auth credentials for OpenAPI services."""

    def __init__(self, db_path: str | None = None) -> None:
        self.db_path = database_path(db_path)

    def _keyring(self) -> VaultKeyring:
        return VaultKeyring(db_path=self.db_path)

    @staticmethod
    def _tenant_scope(scope: AuthScope | None) -> AuthScope:
        active = scope or runtime_auth_scope.get()
        return AuthScope(issuer=active.issuer, tenant_id=active.tenant_id, subject="")

    @staticmethod
    def _commit(connection: sqlite3.Connection) -> None:
        if connection.in_transaction:
            connection.execute("COMMIT")

    @staticmethod
    def _rollback(connection: sqlite3.Connection) -> None:
        if connection.in_transaction:
            connection.execute("ROLLBACK")

    def scope_version_stamp(self, scope: AuthScope | None = None) -> tuple[str, str, str, int, float]:
        t_scope = self._tenant_scope(scope)
        connection = _ensure_openapi_schema(self.db_path)
        try:
            row = connection.execute(
                """
                SELECT COUNT(*) AS cnt, COALESCE(MAX(updated_at), 0.0) AS max_ts
                FROM openapi_services
                WHERE issuer = ? AND tenant_id = ?
                """,
                (t_scope.issuer, t_scope.tenant_id),
            ).fetchone()
            return (
                self.db_path,
                t_scope.issuer,
                t_scope.tenant_id,
                int(row["cnt"] or 0),
                float(row["max_ts"] or 0.0),
            )
        finally:
            connection.close()

    def _row_to_dict(
        self,
        row: sqlite3.Row,
        t_scope: AuthScope,
        *,
        include_secrets: bool = False,
        include_catalog: bool = True,
    ) -> dict[str, Any]:
        auth_config = json.loads(row["auth_config_json"] or "{}")
        risk_overrides = json.loads(row["risk_overrides_json"] or "{}")
        catalog = json.loads(row["catalog_json"] or "[]") if include_catalog else []
        secrets_blob = bytes(row["secrets_ciphertext"] or b"")
        has_credentials = bool(secrets_blob) and str(row["auth_type"]) != "none"

        out: dict[str, Any] = {
            "service_id": str(row["service_id"]),
            "name": str(row["name"]),
            "short_name": str(row["short_name"]),
            "description": str(row["description"] or ""),
            "base_url": str(row["base_url"]),
            "spec_url": str(row["spec_url"] or ""),
            "auth_type": str(row["auth_type"] or "none"),
            "auth_config": auth_config if isinstance(auth_config, dict) else {},
            "has_credentials": has_credentials,
            "spec_hash": str(row["spec_hash"] or ""),
            "risk_overrides": risk_overrides if isinstance(risk_overrides, dict) else {},
            "api_count": int(row["api_count"] or 0),
            "high_risk_count": int(row["high_risk_count"] or 0),
            "created_at": float(row["created_at"] or 0.0),
            "updated_at": float(row["updated_at"] or 0.0),
        }
        if include_catalog:
            out["catalog"] = catalog if isinstance(catalog, list) else []
        if include_secrets:
            if secrets_blob:
                keyring = self._keyring()
                out["auth_secrets"] = keyring.unseal_json(
                    t_scope,
                    visibility="tenant",
                    record_kind="openapi_service",
                    record_id=str(row["service_id"]),
                    key_id=str(row["secrets_key_id"] or ""),
                    ciphertext=secrets_blob,
                )
            else:
                out["auth_secrets"] = {}
        return out

    def list_services(
        self,
        scope: AuthScope | None = None,
        *,
        include_catalog: bool = False,
    ) -> list[dict[str, Any]]:
        t_scope = self._tenant_scope(scope)
        connection = _ensure_openapi_schema(self.db_path)
        try:
            rows = connection.execute(
                """
                SELECT *
                FROM openapi_services
                WHERE issuer = ? AND tenant_id = ?
                ORDER BY created_at ASC, service_id ASC
                """,
                (t_scope.issuer, t_scope.tenant_id),
            ).fetchall()
            return [
                self._row_to_dict(row, t_scope, include_secrets=False, include_catalog=include_catalog)
                for row in rows
            ]
        finally:
            connection.close()

    def get_service(
        self,
        service_id: str,
        *,
        scope: AuthScope | None = None,
        include_secrets: bool = False,
        include_catalog: bool = True,
    ) -> dict[str, Any] | None:
        t_scope = self._tenant_scope(scope)
        clean_id = str(service_id or "").strip().lower()
        if not clean_id:
            return None
        connection = _ensure_openapi_schema(self.db_path)
        try:
            row = connection.execute(
                """
                SELECT * FROM openapi_services
                WHERE issuer = ? AND tenant_id = ? AND service_id = ?
                """,
                (t_scope.issuer, t_scope.tenant_id, clean_id),
            ).fetchone()
            if row is None:
                return None
            return self._row_to_dict(
                row,
                t_scope,
                include_secrets=include_secrets,
                include_catalog=include_catalog,
            )
        finally:
            connection.close()

    def upsert_service(
        self,
        *,
        scope: AuthScope | None = None,
        service_id: str,
        name: str,
        short_name: str,
        description: str,
        base_url: str,
        spec_url: str = "",
        auth_type: str = "none",
        auth_config: dict[str, Any] | None = None,
        auth_secrets: dict[str, Any] | None = None,
        spec_hash: str,
        catalog: list[dict[str, Any]],
        risk_overrides: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        t_scope = self._tenant_scope(scope)
        clean_id = str(service_id or "").strip().lower()
        now = time.time()
        keyring = self._keyring()
        connection = _ensure_openapi_schema(self.db_path)
        try:
            connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute(
                """
                SELECT * FROM openapi_services
                WHERE issuer = ? AND tenant_id = ? AND service_id = ?
                """,
                (t_scope.issuer, t_scope.tenant_id, clean_id),
            ).fetchone()

            existing_secrets: dict[str, Any] = {}
            created_at = now
            merged_overrides: dict[str, str] = {}
            if existing is not None:
                created_at = float(existing["created_at"] or now)
                old_overrides = json.loads(existing["risk_overrides_json"] or "{}")
                if isinstance(old_overrides, dict):
                    merged_overrides.update(old_overrides)
                if existing["secrets_ciphertext"]:
                    existing_secrets = keyring.unseal_json(
                        t_scope,
                        visibility="tenant",
                        record_kind="openapi_service",
                        record_id=clean_id,
                        key_id=str(existing["secrets_key_id"] or ""),
                        ciphertext=existing["secrets_ciphertext"],
                    )

            if risk_overrides:
                merged_overrides.update(risk_overrides)

            norm_auth, clean_cfg, clean_sec = normalize_auth_payload(
                auth_type,
                auth_config,
                auth_secrets,
                existing_secrets=existing_secrets,
            )

            if norm_auth != "none" and clean_sec:
                key_id, ciphertext = keyring.seal_json(
                    t_scope,
                    visibility="tenant",
                    record_kind="openapi_service",
                    record_id=clean_id,
                    secret_dict=clean_sec,
                )
            else:
                key_id, ciphertext = "", b""

            high_risk_count = sum(
                1
                for item in catalog
                if item.get("is_destructive") is True
                or str(item.get("risk_level") or "").lower() in {"high", "high_risk", "destructive"}
                or str(item.get("access_level") or "").lower() == "high_risk"
            )

            connection.execute(
                """
                INSERT INTO openapi_services (
                    issuer, tenant_id, service_id, name, short_name, description,
                    base_url, spec_url, auth_type, auth_config_json,
                    secrets_key_id, secrets_ciphertext, spec_hash,
                    catalog_json, risk_overrides_json, api_count, high_risk_count,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(issuer, tenant_id, service_id) DO UPDATE SET
                    name=excluded.name,
                    short_name=excluded.short_name,
                    description=excluded.description,
                    base_url=excluded.base_url,
                    spec_url=excluded.spec_url,
                    auth_type=excluded.auth_type,
                    auth_config_json=excluded.auth_config_json,
                    secrets_key_id=excluded.secrets_key_id,
                    secrets_ciphertext=excluded.secrets_ciphertext,
                    spec_hash=excluded.spec_hash,
                    catalog_json=excluded.catalog_json,
                    risk_overrides_json=excluded.risk_overrides_json,
                    api_count=excluded.api_count,
                    high_risk_count=excluded.high_risk_count,
                    updated_at=excluded.updated_at
                """,
                (
                    t_scope.issuer,
                    t_scope.tenant_id,
                    clean_id,
                    name,
                    short_name,
                    description,
                    base_url,
                    spec_url,
                    norm_auth,
                    json.dumps(clean_cfg, ensure_ascii=False),
                    key_id,
                    ciphertext,
                    spec_hash,
                    json.dumps(catalog, ensure_ascii=False),
                    json.dumps(merged_overrides, ensure_ascii=False),
                    len(catalog),
                    high_risk_count,
                    created_at,
                    now,
                ),
            )
            saved = connection.execute(
                "SELECT * FROM openapi_services WHERE issuer=? AND tenant_id=? AND service_id=?",
                (t_scope.issuer, t_scope.tenant_id, clean_id),
            ).fetchone()
            self._commit(connection)
            assert saved is not None
            return self._row_to_dict(saved, t_scope, include_secrets=False, include_catalog=True)
        except BaseException:
            self._rollback(connection)
            raise
        finally:
            connection.close()

    def update_risk_override(
        self,
        service_id: str,
        api_id: str,
        access_level: Literal["read", "write", "high_risk"],
        *,
        scope: AuthScope | None = None,
    ) -> dict[str, Any]:
        if access_level not in {"read", "write", "high_risk"}:
            raise ValueError("access_level 必须是 'read', 'write' 或 'high_risk'")
        t_scope = self._tenant_scope(scope)
        clean_service = str(service_id or "").strip().lower()
        clean_api = str(api_id or "").strip()
        now = time.time()
        connection = _ensure_openapi_schema(self.db_path)
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM openapi_services WHERE issuer=? AND tenant_id=? AND service_id=?",
                (t_scope.issuer, t_scope.tenant_id, clean_service),
            ).fetchone()
            if row is None:
                raise ValueError(f"OpenAPI 服务 '{service_id}' 不存在")

            catalog = json.loads(row["catalog_json"] or "[]")
            overrides = json.loads(row["risk_overrides_json"] or "{}")
            matched = False
            for item in catalog:
                if str(item.get("api_id") or "") == clean_api:
                    matched = True
                    item["access_level"] = access_level
                    if access_level == "high_risk":
                        item["risk_level"] = "high"
                        item["is_destructive"] = True
                    elif access_level == "write":
                        item["risk_level"] = "medium"
                        item["is_destructive"] = False
                    else:
                        item["risk_level"] = "low"
                        item["is_destructive"] = False
                    break
            if not matched:
                raise ValueError(f"接口 '{api_id}' 不属于服务 '{service_id}'")

            overrides[clean_api] = access_level
            high_risk_count = sum(
                1
                for item in catalog
                if item.get("is_destructive") is True
                or str(item.get("risk_level") or "").lower() in {"high", "high_risk", "destructive"}
                or str(item.get("access_level") or "").lower() == "high_risk"
            )
            connection.execute(
                """
                UPDATE openapi_services
                SET catalog_json=?, risk_overrides_json=?, high_risk_count=?, updated_at=?
                WHERE issuer=? AND tenant_id=? AND service_id=?
                """,
                (
                    json.dumps(catalog, ensure_ascii=False),
                    json.dumps(overrides, ensure_ascii=False),
                    high_risk_count,
                    now,
                    t_scope.issuer,
                    t_scope.tenant_id,
                    clean_service,
                ),
            )
            updated = connection.execute(
                "SELECT * FROM openapi_services WHERE issuer=? AND tenant_id=? AND service_id=?",
                (t_scope.issuer, t_scope.tenant_id, clean_service),
            ).fetchone()
            self._commit(connection)
            assert updated is not None
            return self._row_to_dict(updated, t_scope, include_secrets=False, include_catalog=True)
        except BaseException:
            self._rollback(connection)
            raise
        finally:
            connection.close()

    def delete_service(self, service_id: str, *, scope: AuthScope | None = None) -> bool:
        t_scope = self._tenant_scope(scope)
        clean_id = str(service_id or "").strip().lower()
        connection = _ensure_openapi_schema(self.db_path)
        try:
            connection.execute("BEGIN IMMEDIATE")
            cur = connection.execute(
                "DELETE FROM openapi_services WHERE issuer=? AND tenant_id=? AND service_id=?",
                (t_scope.issuer, t_scope.tenant_id, clean_id),
            )
            deleted = cur.rowcount > 0
            self._commit(connection)
            return deleted
        except BaseException:
            self._rollback(connection)
            raise
        finally:
            connection.close()
