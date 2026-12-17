"""Tenant-scoped SQLite storage for dynamically imported OpenAPI 3.0 services."""

from __future__ import annotations

import base64
import json
import re
import sqlite3
import threading
import time
from typing import Any, Literal, Sequence

from .db_backend import is_postgres_url
from .env_vault import VaultKeyring
from .persistence import database_path, open_database
from .runtime_context import AuthScope, runtime_auth_scope

ALLOWED_AUTH_TYPES = frozenset({"none", "bearer", "api_key", "basic", "headers"})
_ENV_ID_CLEAN_RE = re.compile(r"[^a-z0-9_-]+")
_ENV_DEFAULT_NAMES = {
    "DEV": "开发环境",
    "TEST": "测试环境",
    "STAGING": "预发环境",
    "UAT": "验收环境",
    "PROD": "生产环境",
}
_MIGRATION_COLUMNS: tuple[tuple[str, str], ...] = (
    ("business_group", "TEXT NOT NULL DEFAULT ''"),
    ("tags_json", "TEXT NOT NULL DEFAULT '[]'"),
    ("active_env_id", "TEXT NOT NULL DEFAULT 'default'"),
    ("environments_json", "TEXT NOT NULL DEFAULT '[]'"),
)

OPENAPI_STORE_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS openapi_services (
    issuer TEXT NOT NULL DEFAULT '',
    tenant_id TEXT NOT NULL DEFAULT '',
    service_id TEXT NOT NULL,
    name TEXT NOT NULL,
    short_name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    business_group TEXT NOT NULL DEFAULT '',
    tags_json TEXT NOT NULL DEFAULT '[]',
    base_url TEXT NOT NULL,
    spec_url TEXT NOT NULL DEFAULT '',
    auth_type TEXT NOT NULL DEFAULT 'none'
        CHECK(auth_type IN ('none', 'bearer', 'api_key', 'basic', 'headers')),
    auth_config_json TEXT NOT NULL DEFAULT '{}',
    secrets_key_id TEXT NOT NULL DEFAULT '',
    secrets_ciphertext BLOB NOT NULL DEFAULT X'',
    active_env_id TEXT NOT NULL DEFAULT 'default',
    environments_json TEXT NOT NULL DEFAULT '[]',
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


def reset_openapi_schema_cache() -> None:
    """Clear the cached schema-initialization stamp (mainly for tests/migrations)."""
    with _schema_lock:
        _initialized_files.clear()


def _migrate_openapi_columns(connection: Any, db_path: str) -> None:
    if is_postgres_url(db_path):
        for col, ddl in _MIGRATION_COLUMNS:
            connection.execute(
                f"ALTER TABLE openapi_services ADD COLUMN IF NOT EXISTS {col} {ddl}"
            )
        return
    existing_cols = {
        str(row["name"]).lower()
        for row in connection.execute("PRAGMA table_info(openapi_services)").fetchall()
    }
    for col, ddl in _MIGRATION_COLUMNS:
        if col.lower() not in existing_cols:
            connection.execute(f"ALTER TABLE openapi_services ADD COLUMN {col} {ddl}")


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
                _migrate_openapi_columns(connection, db_path)
                if connection.in_transaction:
                    connection.execute("COMMIT")
                _initialized_files.add(stamp)
        return connection
    except BaseException:
        connection.close()
        raise


def normalize_business_group(value: str | None) -> str:
    return str(value or "").strip()[:32]


def normalize_tags(tags: Sequence[str] | str | None) -> list[str]:
    if tags is None:
        return []
    raw_items: Sequence[str]
    if isinstance(tags, str):
        raw_items = re.split(r"[,，]+", tags)
    else:
        raw_items = tags
    cleaned: list[str] = []
    seen: set[str] = set()
    for item in raw_items:
        text = str(item or "").strip()[:24]
        if not text:
            continue
        key = text.lower()
        if key in seen:
            continue
        seen.add(key)
        cleaned.append(text)
        if len(cleaned) >= 10:
            break
    return cleaned


def normalize_env_id(value: str | None) -> str:
    cleaned = _ENV_ID_CLEAN_RE.sub("-", str(value or "").strip().lower()).strip("_-")
    return cleaned[:32] if cleaned else "default"


def normalize_env_tag(value: str | None) -> str:
    cleaned = str(value or "").strip().upper()[:12]
    return cleaned or "PROD"


def default_env_name(tag: str) -> str:
    return _ENV_DEFAULT_NAMES.get(normalize_env_tag(tag), "默认环境")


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

    @staticmethod
    def _clean_env_entries_for_storage(entries: list[dict[str, Any]]) -> str:
        serializable = [
            {
                "id": str(e["id"]),
                "name": str(e["name"]),
                "tag": str(e["tag"]),
                "base_url": str(e["base_url"]),
                "auth_type": str(e["auth_type"]),
                "auth_config": e.get("auth_config") if isinstance(e.get("auth_config"), dict) else {},
                "secrets_key_id": str(e.get("secrets_key_id") or ""),
                "secrets_ciphertext_b64": str(e.get("secrets_ciphertext_b64") or ""),
            }
            for e in entries
        ]
        return json.dumps(serializable, ensure_ascii=False)

    @staticmethod
    def _extract_raw_env_entries(row: sqlite3.Row) -> tuple[str, list[dict[str, Any]], bool]:
        """Parse environments_json or synthesize a legacy default entry if empty."""
        row_keys = set(row.keys())
        raw_active = str(row["active_env_id"] or "") if "active_env_id" in row_keys else "default"
        raw_envs_json = str(row["environments_json"] or "[]") if "environments_json" in row_keys else "[]"
        try:
            parsed = json.loads(raw_envs_json)
        except json.JSONDecodeError:
            parsed = []

        entries: list[dict[str, Any]] = []
        if isinstance(parsed, list):
            seen_ids: set[str] = set()
            for item in parsed:
                if not isinstance(item, dict):
                    continue
                eid = normalize_env_id(str(item.get("id") or ""))
                if eid in seen_ids:
                    continue
                seen_ids.add(eid)
                tag = normalize_env_tag(str(item.get("tag") or "PROD"))
                entries.append(
                    {
                        "id": eid,
                        "name": str(item.get("name") or "").strip() or default_env_name(tag),
                        "tag": tag,
                        "base_url": str(item.get("base_url") or ""),
                        "auth_type": str(item.get("auth_type") or "none").lower(),
                        "auth_config": item.get("auth_config")
                        if isinstance(item.get("auth_config"), dict)
                        else {},
                        "secrets_key_id": str(item.get("secrets_key_id") or ""),
                        "secrets_ciphertext_b64": str(item.get("secrets_ciphertext_b64") or ""),
                    }
                )

        if entries:
            active_id = normalize_env_id(raw_active)
            if not any(e["id"] == active_id for e in entries):
                active_id = entries[0]["id"]
            return active_id, entries, False

        auth_config = json.loads(row["auth_config_json"] or "{}")
        active_id = normalize_env_id(raw_active or "default")
        entries = [
            {
                "id": active_id,
                "name": default_env_name("PROD"),
                "tag": "PROD",
                "base_url": str(row["base_url"] or ""),
                "auth_type": str(row["auth_type"] or "none").lower(),
                "auth_config": auth_config if isinstance(auth_config, dict) else {},
                "secrets_key_id": str(row["secrets_key_id"] or ""),
                "secrets_ciphertext_b64": "",
            }
        ]
        return active_id, entries, True

    def _unseal_env_entry_secrets(
        self,
        keyring: VaultKeyring,
        t_scope: AuthScope,
        service_id: str,
        entry: dict[str, Any],
        *,
        legacy_row: sqlite3.Row | None = None,
        is_legacy_synth: bool = False,
    ) -> dict[str, Any]:
        ct_b64 = str(entry.get("secrets_ciphertext_b64") or "")
        if ct_b64:
            return keyring.unseal_json(
                t_scope,
                visibility="tenant",
                record_kind="openapi_service_env",
                record_id=f"{service_id}:{entry['id']}",
                key_id=str(entry.get("secrets_key_id") or ""),
                ciphertext=base64.b64decode(ct_b64.encode("ascii")),
            )
        if is_legacy_synth and legacy_row is not None:
            top_blob = bytes(legacy_row["secrets_ciphertext"] or b"")
            if top_blob:
                return keyring.unseal_json(
                    t_scope,
                    visibility="tenant",
                    record_kind="openapi_service",
                    record_id=service_id,
                    key_id=str(legacy_row["secrets_key_id"] or ""),
                    ciphertext=top_blob,
                )
        return {}

    def _seal_env_entry_secrets(
        self,
        keyring: VaultKeyring,
        t_scope: AuthScope,
        service_id: str,
        env_id: str,
        norm_auth: str,
        clean_sec: dict[str, Any],
    ) -> tuple[str, str]:
        if norm_auth != "none" and clean_sec:
            env_key_id, env_ct = keyring.seal_json(
                t_scope,
                visibility="tenant",
                record_kind="openapi_service_env",
                record_id=f"{service_id}:{env_id}",
                secret_dict=clean_sec,
            )
            return env_key_id, base64.b64encode(env_ct).decode("ascii")
        return "", ""

    def _hydrate_legacy_entries_b64(
        self,
        keyring: VaultKeyring,
        t_scope: AuthScope,
        service_id: str,
        entries: list[dict[str, Any]],
        row: sqlite3.Row,
        is_legacy_synth: bool,
    ) -> None:
        if not is_legacy_synth:
            return
        top_blob = bytes(row["secrets_ciphertext"] or b"")
        if not top_blob:
            return
        for entry in entries:
            if not entry.get("secrets_ciphertext_b64") and entry.get("auth_type") != "none":
                sec = keyring.unseal_json(
                    t_scope,
                    visibility="tenant",
                    record_kind="openapi_service",
                    record_id=service_id,
                    key_id=str(row["secrets_key_id"] or ""),
                    ciphertext=top_blob,
                )
                k_id, b64 = self._seal_env_entry_secrets(
                    keyring,
                    t_scope,
                    service_id,
                    entry["id"],
                    str(entry.get("auth_type") or "none"),
                    sec,
                )
                entry["secrets_key_id"] = k_id
                entry["secrets_ciphertext_b64"] = b64

    def _row_to_dict(
        self,
        row: sqlite3.Row,
        t_scope: AuthScope,
        *,
        include_secrets: bool = False,
        include_catalog: bool = True,
    ) -> dict[str, Any]:
        row_keys = set(row.keys())
        clean_id = str(row["service_id"])
        auth_config = json.loads(row["auth_config_json"] or "{}")
        risk_overrides = json.loads(row["risk_overrides_json"] or "{}")
        catalog = json.loads(row["catalog_json"] or "[]") if include_catalog else []
        secrets_blob = bytes(row["secrets_ciphertext"] or b"")
        has_credentials = bool(secrets_blob) and str(row["auth_type"]) != "none"

        raw_tags = json.loads(str(row["tags_json"] or "[]")) if "tags_json" in row_keys else []
        tags = normalize_tags(raw_tags if isinstance(raw_tags, list) else [])
        business_group = (
            normalize_business_group(str(row["business_group"] or ""))
            if "business_group" in row_keys
            else ""
        )

        active_env_id, raw_envs, is_legacy_synth = self._extract_raw_env_entries(row)
        active_env = next((e for e in raw_envs if e["id"] == active_env_id), raw_envs[0])
        sanitized_envs: list[dict[str, Any]] = []
        for entry in raw_envs:
            entry_has_cred = (
                (bool(entry.get("secrets_ciphertext_b64")) or (is_legacy_synth and bool(secrets_blob)))
                and str(entry.get("auth_type") or "none") != "none"
            )
            sanitized_envs.append(
                {
                    "id": entry["id"],
                    "name": entry["name"],
                    "tag": entry["tag"],
                    "base_url": entry["base_url"],
                    "auth_type": entry["auth_type"],
                    "auth_config": entry["auth_config"],
                    "has_credentials": entry_has_cred,
                    "is_active": entry["id"] == active_env["id"],
                }
            )

        out: dict[str, Any] = {
            "service_id": clean_id,
            "name": str(row["name"]),
            "short_name": str(row["short_name"]),
            "description": str(row["description"] or ""),
            "business_group": business_group,
            "tags": tags,
            "base_url": str(row["base_url"]),
            "spec_url": str(row["spec_url"] or ""),
            "auth_type": str(row["auth_type"] or "none"),
            "auth_config": auth_config if isinstance(auth_config, dict) else {},
            "has_credentials": has_credentials,
            "active_env_id": active_env["id"],
            "active_env_name": active_env["name"],
            "active_env_tag": active_env["tag"],
            "environments": sanitized_envs,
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
            keyring = self._keyring()
            if active_env.get("secrets_ciphertext_b64"):
                out["auth_secrets"] = self._unseal_env_entry_secrets(
                    keyring,
                    t_scope,
                    clean_id,
                    active_env,
                    legacy_row=row,
                    is_legacy_synth=is_legacy_synth,
                )
            elif secrets_blob:
                out["auth_secrets"] = keyring.unseal_json(
                    t_scope,
                    visibility="tenant",
                    record_kind="openapi_service",
                    record_id=clean_id,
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

    def _persist_active_env_mirror(
        self,
        connection: Any,
        keyring: VaultKeyring,
        t_scope: AuthScope,
        service_id: str,
        active_env_id: str,
        entries: list[dict[str, Any]],
        *,
        now: float,
    ) -> sqlite3.Row:
        active_env = next((e for e in entries if e["id"] == active_env_id), entries[0])
        resolved_active_id = active_env["id"]
        active_sec = self._unseal_env_entry_secrets(keyring, t_scope, service_id, active_env)
        if active_env["auth_type"] != "none" and active_sec:
            top_key_id, top_ciphertext = keyring.seal_json(
                t_scope,
                visibility="tenant",
                record_kind="openapi_service",
                record_id=service_id,
                secret_dict=active_sec,
            )
        else:
            top_key_id, top_ciphertext = "", b""

        connection.execute(
            """
            UPDATE openapi_services
            SET base_url=?, auth_type=?, auth_config_json=?,
                secrets_key_id=?, secrets_ciphertext=?,
                active_env_id=?, environments_json=?, updated_at=?
            WHERE issuer=? AND tenant_id=? AND service_id=?
            """,
            (
                active_env["base_url"],
                active_env["auth_type"],
                json.dumps(active_env.get("auth_config") or {}, ensure_ascii=False),
                top_key_id,
                top_ciphertext,
                resolved_active_id,
                self._clean_env_entries_for_storage(entries),
                now,
                t_scope.issuer,
                t_scope.tenant_id,
                service_id,
            ),
        )
        saved = connection.execute(
            "SELECT * FROM openapi_services WHERE issuer=? AND tenant_id=? AND service_id=?",
            (t_scope.issuer, t_scope.tenant_id, service_id),
        ).fetchone()
        assert saved is not None
        return saved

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
        business_group: str | None = None,
        tags: Sequence[str] | str | None = None,
        env_id: str | None = None,
        env_name: str | None = None,
        env_tag: str | None = None,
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
            env_entries: list[dict[str, Any]] = []
            resolved_group = normalize_business_group(business_group)
            resolved_tags = normalize_tags(tags)

            if existing is not None:
                row_keys = set(existing.keys())
                created_at = float(existing["created_at"] or now)
                old_overrides = json.loads(existing["risk_overrides_json"] or "{}")
                if isinstance(old_overrides, dict):
                    merged_overrides.update(old_overrides)
                if business_group is None and "business_group" in row_keys:
                    resolved_group = normalize_business_group(str(existing["business_group"] or ""))
                if tags is None and "tags_json" in row_keys:
                    old_tags = json.loads(str(existing["tags_json"] or "[]"))
                    resolved_tags = normalize_tags(old_tags if isinstance(old_tags, list) else [])

                cur_active_id, env_entries, is_legacy_synth = self._extract_raw_env_entries(existing)
                self._hydrate_legacy_entries_b64(
                    keyring, t_scope, clean_id, env_entries, existing, is_legacy_synth
                )
                target_env_id = normalize_env_id(env_id) if env_id else cur_active_id
                target_entry = next((e for e in env_entries if e["id"] == target_env_id), None)
                if target_entry is not None:
                    existing_secrets = self._unseal_env_entry_secrets(
                        keyring, t_scope, clean_id, target_entry
                    )
            else:
                target_env_id = normalize_env_id(env_id or "default")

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

            env_key_id, env_b64 = self._seal_env_entry_secrets(
                keyring, t_scope, clean_id, target_env_id, norm_auth, clean_sec
            )
            norm_tag = normalize_env_tag(env_tag) if env_tag is not None else ""
            existing_target = next((e for e in env_entries if e["id"] == target_env_id), None)
            if existing_target is not None:
                final_tag = norm_tag or existing_target["tag"]
                final_name = (str(env_name).strip()[:32] if env_name else existing_target["name"]) or default_env_name(final_tag)
                existing_target.update(
                    {
                        "name": final_name,
                        "tag": final_tag,
                        "base_url": base_url,
                        "auth_type": norm_auth,
                        "auth_config": clean_cfg,
                        "secrets_key_id": env_key_id,
                        "secrets_ciphertext_b64": env_b64,
                    }
                )
            else:
                final_tag = norm_tag or "PROD"
                final_name = (str(env_name).strip()[:32] if env_name else "") or default_env_name(final_tag)
                env_entries.append(
                    {
                        "id": target_env_id,
                        "name": final_name,
                        "tag": final_tag,
                        "base_url": base_url,
                        "auth_type": norm_auth,
                        "auth_config": clean_cfg,
                        "secrets_key_id": env_key_id,
                        "secrets_ciphertext_b64": env_b64,
                    }
                )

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
                    business_group, tags_json,
                    base_url, spec_url, auth_type, auth_config_json,
                    secrets_key_id, secrets_ciphertext,
                    active_env_id, environments_json,
                    spec_hash, catalog_json, risk_overrides_json, api_count, high_risk_count,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(issuer, tenant_id, service_id) DO UPDATE SET
                    name=excluded.name,
                    short_name=excluded.short_name,
                    description=excluded.description,
                    business_group=excluded.business_group,
                    tags_json=excluded.tags_json,
                    base_url=excluded.base_url,
                    spec_url=excluded.spec_url,
                    auth_type=excluded.auth_type,
                    auth_config_json=excluded.auth_config_json,
                    secrets_key_id=excluded.secrets_key_id,
                    secrets_ciphertext=excluded.secrets_ciphertext,
                    active_env_id=excluded.active_env_id,
                    environments_json=excluded.environments_json,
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
                    resolved_group,
                    json.dumps(resolved_tags, ensure_ascii=False),
                    base_url,
                    spec_url,
                    norm_auth,
                    json.dumps(clean_cfg, ensure_ascii=False),
                    key_id,
                    ciphertext,
                    target_env_id,
                    self._clean_env_entries_for_storage(env_entries),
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

    def update_service_metadata(
        self,
        service_id: str,
        *,
        name: str | None = None,
        description: str | None = None,
        business_group: str | None = None,
        tags: Sequence[str] | str | None = None,
        scope: AuthScope | None = None,
    ) -> dict[str, Any]:
        t_scope = self._tenant_scope(scope)
        clean_id = str(service_id or "").strip().lower()
        now = time.time()
        connection = _ensure_openapi_schema(self.db_path)
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM openapi_services WHERE issuer=? AND tenant_id=? AND service_id=?",
                (t_scope.issuer, t_scope.tenant_id, clean_id),
            ).fetchone()
            if row is None:
                raise KeyError(f"OpenAPI 服务 '{service_id}' 不存在")

            next_name = str(name).strip() if name is not None and str(name).strip() else str(row["name"])
            next_short = str(row["short_name"])
            if name is not None and str(name).strip():
                next_short = next_name[:18]
            next_desc = str(row["description"] or "") if description is None else str(description).strip()
            next_group = (
                normalize_business_group(str(row["business_group"] or ""))
                if business_group is None
                else normalize_business_group(business_group)
            )
            if tags is None:
                old_tags = json.loads(str(row["tags_json"] or "[]"))
                next_tags = normalize_tags(old_tags if isinstance(old_tags, list) else [])
            else:
                next_tags = normalize_tags(tags)

            connection.execute(
                """
                UPDATE openapi_services
                SET name=?, short_name=?, description=?, business_group=?, tags_json=?, updated_at=?
                WHERE issuer=? AND tenant_id=? AND service_id=?
                """,
                (
                    next_name,
                    next_short,
                    next_desc,
                    next_group,
                    json.dumps(next_tags, ensure_ascii=False),
                    now,
                    t_scope.issuer,
                    t_scope.tenant_id,
                    clean_id,
                ),
            )
            updated = connection.execute(
                "SELECT * FROM openapi_services WHERE issuer=? AND tenant_id=? AND service_id=?",
                (t_scope.issuer, t_scope.tenant_id, clean_id),
            ).fetchone()
            self._commit(connection)
            assert updated is not None
            return self._row_to_dict(updated, t_scope, include_secrets=False, include_catalog=False)
        except BaseException:
            self._rollback(connection)
            raise
        finally:
            connection.close()

    def upsert_environment(
        self,
        service_id: str,
        *,
        env_id: str | None = None,
        name: str,
        tag: str = "PROD",
        base_url: str,
        auth_type: str = "none",
        auth_config: dict[str, Any] | None = None,
        auth_secrets: dict[str, Any] | None = None,
        activate: bool = False,
        scope: AuthScope | None = None,
    ) -> dict[str, Any]:
        t_scope = self._tenant_scope(scope)
        clean_id = str(service_id or "").strip().lower()
        now = time.time()
        keyring = self._keyring()
        connection = _ensure_openapi_schema(self.db_path)
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM openapi_services WHERE issuer=? AND tenant_id=? AND service_id=?",
                (t_scope.issuer, t_scope.tenant_id, clean_id),
            ).fetchone()
            if row is None:
                raise KeyError(f"OpenAPI 服务 '{service_id}' 不存在")

            active_env_id, env_entries, is_legacy_synth = self._extract_raw_env_entries(row)
            self._hydrate_legacy_entries_b64(
                keyring, t_scope, clean_id, env_entries, row, is_legacy_synth
            )

            norm_tag = normalize_env_tag(tag)
            clean_env_name = str(name or "").strip()[:32] or default_env_name(norm_tag)
            norm_eid = normalize_env_id(env_id or norm_tag.lower() or clean_env_name)
            existing_entry = next((e for e in env_entries if e["id"] == norm_eid), None)
            existing_secrets: dict[str, Any] = {}
            if existing_entry is not None:
                existing_secrets = self._unseal_env_entry_secrets(
                    keyring, t_scope, clean_id, existing_entry
                )

            norm_auth, clean_cfg, clean_sec = normalize_auth_payload(
                auth_type,
                auth_config,
                auth_secrets,
                existing_secrets=existing_secrets,
            )
            env_key_id, env_b64 = self._seal_env_entry_secrets(
                keyring, t_scope, clean_id, norm_eid, norm_auth, clean_sec
            )
            new_entry = {
                "id": norm_eid,
                "name": clean_env_name,
                "tag": norm_tag,
                "base_url": str(base_url).strip().rstrip("/"),
                "auth_type": norm_auth,
                "auth_config": clean_cfg,
                "secrets_key_id": env_key_id,
                "secrets_ciphertext_b64": env_b64,
            }
            if existing_entry is not None:
                existing_entry.update(new_entry)
            else:
                env_entries.append(new_entry)

            next_active_id = norm_eid if activate else active_env_id
            saved = self._persist_active_env_mirror(
                connection,
                keyring,
                t_scope,
                clean_id,
                next_active_id,
                env_entries,
                now=now,
            )
            self._commit(connection)
            return self._row_to_dict(saved, t_scope, include_secrets=False, include_catalog=False)
        except BaseException:
            self._rollback(connection)
            raise
        finally:
            connection.close()

    def switch_environment(
        self,
        service_id: str,
        env_id: str,
        *,
        scope: AuthScope | None = None,
    ) -> dict[str, Any]:
        t_scope = self._tenant_scope(scope)
        clean_id = str(service_id or "").strip().lower()
        target_eid = normalize_env_id(env_id)
        now = time.time()
        keyring = self._keyring()
        connection = _ensure_openapi_schema(self.db_path)
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM openapi_services WHERE issuer=? AND tenant_id=? AND service_id=?",
                (t_scope.issuer, t_scope.tenant_id, clean_id),
            ).fetchone()
            if row is None:
                raise KeyError(f"OpenAPI 服务 '{service_id}' 不存在")

            _, env_entries, is_legacy_synth = self._extract_raw_env_entries(row)
            self._hydrate_legacy_entries_b64(
                keyring, t_scope, clean_id, env_entries, row, is_legacy_synth
            )
            if not any(e["id"] == target_eid for e in env_entries):
                raise KeyError(f"服务 '{service_id}' 下不存在环境 '{env_id}'")

            saved = self._persist_active_env_mirror(
                connection,
                keyring,
                t_scope,
                clean_id,
                target_eid,
                env_entries,
                now=now,
            )
            self._commit(connection)
            return self._row_to_dict(saved, t_scope, include_secrets=False, include_catalog=False)
        except BaseException:
            self._rollback(connection)
            raise
        finally:
            connection.close()

    def delete_environment(
        self,
        service_id: str,
        env_id: str,
        *,
        scope: AuthScope | None = None,
    ) -> dict[str, Any]:
        t_scope = self._tenant_scope(scope)
        clean_id = str(service_id or "").strip().lower()
        target_eid = normalize_env_id(env_id)
        now = time.time()
        keyring = self._keyring()
        connection = _ensure_openapi_schema(self.db_path)
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM openapi_services WHERE issuer=? AND tenant_id=? AND service_id=?",
                (t_scope.issuer, t_scope.tenant_id, clean_id),
            ).fetchone()
            if row is None:
                raise KeyError(f"OpenAPI 服务 '{service_id}' 不存在")

            active_env_id, env_entries, is_legacy_synth = self._extract_raw_env_entries(row)
            self._hydrate_legacy_entries_b64(
                keyring, t_scope, clean_id, env_entries, row, is_legacy_synth
            )
            if not any(e["id"] == target_eid for e in env_entries):
                raise KeyError(f"服务 '{service_id}' 下不存在环境 '{env_id}'")
            if len(env_entries) <= 1:
                raise ValueError("至少需要保留一个环境，无法删除最后一个环境")

            remaining = [e for e in env_entries if e["id"] != target_eid]
            next_active_id = remaining[0]["id"] if active_env_id == target_eid else active_env_id
            saved = self._persist_active_env_mirror(
                connection,
                keyring,
                t_scope,
                clean_id,
                next_active_id,
                remaining,
                now=now,
            )
            self._commit(connection)
            return self._row_to_dict(saved, t_scope, include_secrets=False, include_catalog=False)
        except BaseException:
            self._rollback(connection)
            raise
        finally:
            connection.close()

    def get_service_environment_runtime(
        self,
        service_id: str,
        env_id: str | None = None,
        *,
        scope: AuthScope | None = None,
        include_secrets: bool = True,
    ) -> dict[str, Any] | None:
        t_scope = self._tenant_scope(scope)
        clean_id = str(service_id or "").strip().lower()
        if not clean_id:
            return None
        connection = _ensure_openapi_schema(self.db_path)
        try:
            row = connection.execute(
                "SELECT * FROM openapi_services WHERE issuer=? AND tenant_id=? AND service_id=?",
                (t_scope.issuer, t_scope.tenant_id, clean_id),
            ).fetchone()
            if row is None:
                return None
            if not env_id:
                data = self._row_to_dict(row, t_scope, include_secrets=include_secrets, include_catalog=False)
                data.setdefault("env_id", data.get("active_env_id", "default"))
                data.setdefault("env_name", data.get("active_env_name", "默认环境"))
                data.setdefault("env_tag", data.get("active_env_tag", "PROD"))
                if not include_secrets:
                    data.setdefault("auth_secrets", {})
                return data

            target_eid = normalize_env_id(env_id)
            _, env_entries, is_legacy_synth = self._extract_raw_env_entries(row)
            target = next((e for e in env_entries if e["id"] == target_eid), None)
            if target is None:
                raise KeyError(f"服务 '{service_id}' 下不存在环境 '{env_id}'")
            secrets: dict[str, Any] = {}
            if include_secrets:
                keyring = self._keyring()
                secrets = self._unseal_env_entry_secrets(
                    keyring,
                    t_scope,
                    clean_id,
                    target,
                    legacy_row=row,
                    is_legacy_synth=is_legacy_synth,
                )
            return {
                "service_id": clean_id,
                "name": str(row["name"]),
                "env_id": target["id"],
                "env_name": target["name"],
                "env_tag": target["tag"],
                "active_env_id": target["id"],
                "active_env_name": target["name"],
                "active_env_tag": target["tag"],
                "base_url": target["base_url"],
                "auth_type": target["auth_type"],
                "auth_config": target["auth_config"],
                "auth_secrets": secrets,
            }
        finally:
            connection.close()

    def snapshot_active_env_pins(self, scope: AuthScope | None = None) -> dict[str, str]:
        """Return a snapshot mapping service_id -> active_env_id for isolating concurrent agent runs."""
        services = self.list_services(scope, include_catalog=False)
        return {
            str(svc["service_id"]).strip().lower(): str(svc.get("active_env_id") or "default")
            for svc in services
            if svc.get("service_id")
        }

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
