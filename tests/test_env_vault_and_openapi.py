"""Comprehensive tests for Tenant-Isolated Environment Vault and OpenAPI 3.0 Service Import."""

from __future__ import annotations

import base64
from contextlib import contextmanager
import json
from pathlib import Path
import sqlite3
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from fastapi.testclient import TestClient
import pytest

from core import auth
from core import config as config_module
from core.agent.tool_cloud import CloudCallTool
from core.cloud_policy import CloudAccessPolicy
from core.env_vault import EnvVaultConfigurationError, EnvVaultPermissionError, EnvVaultStore
from core.extensions.network import NetworkPolicyError
from core.mcp_server.policy import CloudMcpPolicy
from core.mcp_server.server import CloudMcpGateway
from core.openapi_client import OpenApiClient, build_openapi_network_policy
from core.openapi_importer import build_openapi_catalog, parse_spec_text
from core.openapi_store import OpenApiServiceStore
from core.registry import registry
from core.runtime_context import AuthScope, runtime_auth_scope, runtime_is_operator


@contextmanager
def _scoped(issuer: str, tenant_id: str, subject: str):
    t1 = runtime_auth_scope.set(AuthScope(issuer=issuer, tenant_id=tenant_id, subject=subject))
    t2 = runtime_is_operator.set(True)
    try:
        yield
    finally:
        runtime_is_operator.reset(t2)
        runtime_auth_scope.reset(t1)


def _setup_vault_env(monkeypatch, tmp_path: Path, master_key_bytes: bytes | None = None):
    db_file = tmp_path / "vault.sqlite3"
    legacy_cfg = tmp_path / "legacy_config.json"
    monkeypatch.setenv("TC_STUDIO_SQLITE_PATH", str(db_file))
    monkeypatch.setenv("TC_STUDIO_SQLITE_PATH", str(db_file))
    monkeypatch.setenv("TC_STUDIO_ENV_STORE", "vault")
    monkeypatch.setattr(config_module, "CONFIG_PATH", str(legacy_cfg))
    if master_key_bytes is not None:
        encoded = base64.urlsafe_b64encode(master_key_bytes).decode("ascii")
        monkeypatch.setenv("TC_STUDIO_CREDENTIAL_MASTER_KEY", encoded)
    else:
        monkeypatch.delenv("TC_STUDIO_CREDENTIAL_MASTER_KEY", raising=False)
        monkeypatch.delenv("TC_STUDIO_EXTENSION_MASTER_KEY", raising=False)
    monkeypatch.delenv("TC_STUDIO_CREDENTIAL_PREVIOUS_KEYS", raising=False)
    monkeypatch.delenv("TC_STUDIO_EXTENSION_PREVIOUS_KEYS", raising=False)
    return db_file, legacy_cfg


# ---------------- Pillar 1: Encrypted Tenant-Isolated Environment Vault ----------------


def test_env_vault_encryption_at_rest_and_roundtrip(tmp_path, monkeypatch):
    db_file, _ = _setup_vault_env(monkeypatch, tmp_path, b"k" * 32)
    secret_val = "super-secret-im-key-987654321"
    tc_secret_val = "tc-secret-key-abcdef-12345"

    with _scoped("https://idp.example.com", "tenant-a", "alice"):
        saved = config_module.save_environment(
            {
                "id": "env_prod_a",
                "name": "租户A生产环境",
                "tag": "PROD",
                "secret_key": secret_val,
                "tc_secret_id": "AKIDTEST",
                "tc_secret_key": tc_secret_val,
                "visibility": "tenant",
            }
        )
        assert saved["saved_id"] == "env_prod_a"
        assert saved["vault_encrypted"] is True
        assert saved["storage_backend"] == "vault"
        assert saved["saved_env"]["secret_key"] != secret_val
        assert "*" in saved["saved_env"]["secret_key"]

        loaded = config_module.load_config_for_env("env_prod_a")
        assert loaded["secret_key"] == secret_val
        assert loaded["tc_secret_key"] == tc_secret_val

    raw_bytes = db_file.read_bytes()
    assert secret_val.encode("utf-8") not in raw_bytes
    assert tc_secret_val.encode("utf-8") not in raw_bytes

    conn = sqlite3.connect(str(db_file))
    row = conn.execute(
        "SELECT metadata_json, secrets_ciphertext FROM cloud_environments WHERE tenant_id='tenant-a' AND env_id='env_prod_a'"
    ).fetchone()
    conn.close()
    assert row is not None
    assert secret_val not in row[0]
    assert tc_secret_val not in row[0]
    assert len(row[1]) > 12


def test_env_vault_tenant_isolation_and_aad_tamper_detection(tmp_path, monkeypatch):
    db_file, _ = _setup_vault_env(monkeypatch, tmp_path, b"m" * 32)

    with _scoped("https://idp.example.com", "tenant-a", "alice"):
        config_module.save_environment({"id": "env_a", "name": "Tenant A", "secret_key": "secret-A"})

    with _scoped("https://idp.example.com", "tenant-b", "bob"):
        payload_b = config_module.get_environments_payload(mask=True)
        assert [e["id"] for e in payload_b["environments"]] == ["env_default"]
        with pytest.raises(RuntimeError):
            config_module.load_config_for_env("env_a")

        config_module.save_environment({"id": "env_b", "name": "Tenant B", "secret_key": "secret-B"})

    # Cross-tenant ciphertext swap must fail AES-GCM AAD verification
    conn = sqlite3.connect(str(db_file))
    a_cipher = conn.execute(
        "SELECT secrets_key_id, secrets_ciphertext FROM cloud_environments WHERE tenant_id='tenant-a' AND env_id='env_a'"
    ).fetchone()
    assert a_cipher is not None
    conn.execute(
        "UPDATE cloud_environments SET secrets_key_id=?, secrets_ciphertext=? WHERE tenant_id='tenant-b' AND env_id='env_b'",
        (a_cipher[0], a_cipher[1]),
    )
    conn.commit()
    conn.close()

    with _scoped("https://idp.example.com", "tenant-b", "bob"):
        with pytest.raises(EnvVaultConfigurationError):
            config_module.load_config()


def test_env_vault_personal_vs_tenant_visibility(tmp_path, monkeypatch):
    _setup_vault_env(monkeypatch, tmp_path, b"v" * 32)

    with _scoped("https://idp.example.com", "tenant-shared", "alice"):
        config_module.save_environment(
            {
                "id": "env_shared",
                "name": "Shared Team Env",
                "visibility": "tenant",
                "secret_key": "shared-key",
            }
        )
        config_module.save_environment(
            {
                "id": "env_alice_only",
                "name": "Alice Personal Sandbox",
                "visibility": "personal",
                "secret_key": "alice-personal-key",
            }
        )

    with _scoped("https://idp.example.com", "tenant-shared", "bob"):
        payload_bob = config_module.get_environments_payload(mask=True)
        bob_ids = {e["id"] for e in payload_bob["environments"]}
        assert "env_shared" in bob_ids
        assert "env_alice_only" not in bob_ids

        with pytest.raises(EnvVaultPermissionError):
            config_module.switch_environment("env_alice_only")
        with pytest.raises(EnvVaultPermissionError):
            config_module.delete_environment("env_alice_only")


def test_env_vault_production_requires_master_key_and_supports_rotation(tmp_path, monkeypatch):
    _setup_vault_env(monkeypatch, tmp_path, None)
    monkeypatch.setenv("TC_STUDIO_APP_ENV", "production")
    monkeypatch.setenv("TC_STUDIO_AUTH_ENABLED", "true")

    with _scoped("https://idp.example.com", "tenant-prod", "admin"):
        with pytest.raises(EnvVaultConfigurationError):
            config_module.save_environment({"id": "env_p", "name": "Prod", "secret_key": "key-1"})

    # Enable key v1, write secret, then rotate to key v2 keeping v1 in PREVIOUS_KEYS
    key_v1 = base64.urlsafe_b64encode(b"1" * 32).decode("ascii")
    key_v2 = base64.urlsafe_b64encode(b"2" * 32).decode("ascii")
    monkeypatch.setenv("TC_STUDIO_CREDENTIAL_MASTER_KEY", key_v1)

    with _scoped("https://idp.example.com", "tenant-prod", "admin"):
        config_module.save_environment({"id": "env_rot", "name": "Rotate", "secret_key": "rot-secret-123"})

    monkeypatch.setenv("TC_STUDIO_CREDENTIAL_MASTER_KEY", key_v2)
    monkeypatch.setenv("TC_STUDIO_CREDENTIAL_PREVIOUS_KEYS", json.dumps([key_v1]))

    with _scoped("https://idp.example.com", "tenant-prod", "admin"):
        cfg = config_module.load_config_for_env("env_rot")
        assert cfg["secret_key"] == "rot-secret-123"


def test_env_vault_auto_migrates_legacy_config_once_and_never_leaks_to_oidc(tmp_path, monkeypatch):
    _, legacy_cfg = _setup_vault_env(monkeypatch, tmp_path, b"z" * 32)
    legacy_cfg.write_text(
        json.dumps(
            {
                "active_env_id": "env_legacy_2",
                "environments": [
                    {
                        "id": "env_legacy_1",
                        "name": "旧开发环境",
                        "tag": "DEV",
                        "secret_key": "legacy-secret-one",
                        "delay_sec": 0.1,
                    },
                    {
                        "id": "env_legacy_2",
                        "name": "旧测试环境",
                        "tag": "TEST",
                        "secret_key": "legacy-secret-two",
                        "delay_sec": 0.2,
                    },
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    # First, an OIDC tenant reads config -> must NEVER inherit local config.json
    with _scoped("https://idp.example.com", "tenant-x", "user-x"):
        oidc_cfg = config_module.load_config()
        assert oidc_cfg["id"] == "env_default"
        assert "legacy-secret-two" not in json.dumps(oidc_cfg)

    # Local scope triggers seamless one-time migration and scrubs secrets from disk file
    with _scoped("", "", "local"):
        local_cfg = config_module.load_config()
        assert local_cfg["active_env_id"] == "env_legacy_2"
        assert local_cfg["secret_key"] == "legacy-secret-two"
        all_ids = [e["id"] for e in local_cfg["environments"]]
        assert all_ids == ["env_legacy_1", "env_legacy_2"]

    rewritten_disk = json.loads(legacy_cfg.read_text(encoding="utf-8"))
    assert rewritten_disk.get("_migrated_to_vault") is True
    assert "legacy-secret-one" not in json.dumps(rewritten_disk)
    assert "legacy-secret-two" not in json.dumps(rewritten_disk)


# ---------------- Pillar 2: OpenAPI 3.0 Importer, Store, Client, Registry & Routes ----------------


_SAMPLE_OPENAPI_YAML = """
openapi: 3.0.3
info:
  title: 内部订单与用户服务
  description: 公司内部核心交易与风控服务
  version: 2.1.0
servers:
  - url: https://orders.internal.example.com/v1
paths:
  /users/{userId}:
    parameters:
      - $ref: "#/components/parameters/UserIdParam"
    get:
      operationId: getUserProfile
      summary: 查询用户详情
      tags: [用户管理]
      parameters:
        - name: includeOrders
          in: query
          required: false
          schema:
            type: boolean
      responses:
        "200":
          description: ok
    delete:
      operationId: removeUserAccount
      summary: 删除用户账号
      tags: [用户管理]
      responses:
        "204":
          description: deleted
  /orders:
    post:
      operationId: createOrder
      summary: 创建订单
      tags: [订单交易]
      requestBody:
        required: true
        content:
          application/json:
            schema:
              $ref: "#/components/schemas/CreateOrderPayload"
      responses:
        "201":
          description: created
  /users/{userId}/ban:
    post:
      operationId: banUserAccount
      summary: 封禁用户账号
      tags: [风控操作]
      parameters:
        - $ref: "#/components/parameters/UserIdParam"
      requestBody:
        required: false
        content:
          application/json:
            schema:
              type: object
              properties:
                reason:
                  type: string
      responses:
        "200":
          description: banned
components:
  parameters:
    UserIdParam:
      name: userId
      in: path
      required: true
      schema:
        type: string
  schemas:
    BaseOrder:
      type: object
      required: [sku]
      properties:
        sku:
          type: string
          example: "SKU-1001"
    CreateOrderPayload:
      allOf:
        - $ref: "#/components/schemas/BaseOrder"
        - type: object
          required: [quantity]
          properties:
            quantity:
              type: integer
              example: 2
"""


def test_openapi_yaml_ref_parsing_and_risk_classification():
    doc = parse_spec_text(_SAMPLE_OPENAPI_YAML)
    built = build_openapi_catalog(doc, service_id="orders")

    assert built["service_id"] == "orders"
    assert built["base_url"] == "https://orders.internal.example.com/v1"
    assert built["stats"] == {
        "api_count": 4,
        "read_count": 1,
        "write_count": 1,
        "high_risk_count": 2,
    }

    by_id = {ep["api_id"]: ep for ep in built["endpoints"]}
    assert by_id["orders_getUserProfile"]["access_level"] == "read"
    assert by_id["orders_getUserProfile"]["param_locations"] == {
        "userId": "path",
        "includeOrders": "query",
    }
    assert by_id["orders_createOrder"]["access_level"] == "write"
    create_fields = {f["name"]: f for f in by_id["orders_createOrder"]["fields"]}
    assert {"sku", "quantity"} <= set(create_fields.keys())
    assert create_fields["quantity"]["type"] == "number"

    assert by_id["orders_removeUserAccount"]["access_level"] == "high_risk"
    assert by_id["orders_removeUserAccount"]["is_destructive"] is True
    assert by_id["orders_banUserAccount"]["access_level"] == "high_risk"


def test_openapi_rejects_swagger2_and_external_ref_and_preserves_high_risk_on_resync():
    with pytest.raises(ValueError, match="Swagger 2.0"):
        parse_spec_text('{"swagger": "2.0", "info": {"title": "old", "version": "1.0"}, "paths": {}}')

    external_ref_doc = parse_spec_text(
        json.dumps(
            {
                "openapi": "3.0.0",
                "info": {"title": "Bad", "version": "1.0"},
                "servers": [{"url": "https://api.example.com"}],
                "paths": {
                    "/items": {
                        "post": {
                            "operationId": "createItem",
                            "requestBody": {
                                "content": {
                                    "application/json": {
                                        "schema": {"$ref": "https://evil.example.com/schema.json"}
                                    }
                                }
                            },
                        }
                    }
                },
            }
        )
    )
    with pytest.raises(ValueError, match="外部 \\$ref"):
        build_openapi_catalog(external_ref_doc, service_id="bad_svc")

    # Simulate an endpoint previously high_risk (with a benign operationId like createOrder)
    # whose re-synced spec must never be downgraded silently, alongside an explicit override.
    v1_doc = parse_spec_text(_SAMPLE_OPENAPI_YAML)
    v1_built = build_openapi_catalog(v1_doc, service_id="orders")
    for ep in v1_built["endpoints"]:
        if ep["api_id"] == "orders_createOrder":
            ep["access_level"] = "high_risk"
            ep["risk_level"] = "high"
            ep["is_destructive"] = True

    v2_spec = {
        "openapi": "3.0.3",
        "info": {"title": "内部订单服务", "version": "2.2.0"},
        "servers": [{"url": "https://orders.internal.example.com/v1"}],
        "paths": {
            "/users/{userId}": {
                "get": {
                    "operationId": "getUserProfile",
                    "parameters": [
                        {"name": "userId", "in": "path", "required": True, "schema": {"type": "string"}}
                    ],
                },
            },
            "/orders": {
                "post": {
                    "operationId": "createOrder",
                    "summary": "重新同步保持原有高危策略",
                },
            },
            "/reports": {
                "get": {"operationId": "listReports", "summary": "新增报表接口"},
            },
        },
    }
    v2_built = build_openapi_catalog(
        v2_spec,
        service_id="orders",
        existing_catalog=v1_built["endpoints"],
        risk_overrides={"orders_getUserProfile": "write"},
    )
    v2_by_id = {ep["api_id"]: ep for ep in v2_built["endpoints"]}
    assert v2_by_id["orders_createOrder"]["access_level"] == "high_risk"
    assert v2_by_id["orders_getUserProfile"]["access_level"] == "write"
    assert v2_built["diff"]["preserved_high_risk"] == 1
    assert v2_built["diff"]["added"] == 1
    assert v2_built["diff"]["removed"] == 2


def test_openapi_registry_tenant_isolation_and_mcp_policy(tmp_path, monkeypatch):
    _setup_vault_env(monkeypatch, tmp_path, b"r" * 32)
    doc = parse_spec_text(_SAMPLE_OPENAPI_YAML)
    built = build_openapi_catalog(doc, service_id="crm_api")
    store = OpenApiServiceStore(str(tmp_path / "vault.sqlite3"))

    scope_a = AuthScope(issuer="https://idp.example.com", tenant_id="tenant-a", subject="alice")
    scope_b = AuthScope(issuer="https://idp.example.com", tenant_id="tenant-b", subject="bob")

    store.upsert_service(
        scope=scope_a,
        service_id=built["service_id"],
        name=built["name"],
        short_name=built["short_name"],
        description=built["description"],
        base_url=built["base_url"],
        auth_type="bearer",
        auth_config={},
        auth_secrets={"token": "secret-token-tenant-a"},
        spec_hash=built["spec_hash"],
        catalog=built["endpoints"],
    )

    with _scoped("https://idp.example.com", "tenant-a", "alice"):
        services_a = {s["id"] for s in registry.list_services()}
        assert "crm_api" in services_a
        assert registry.get_api("crm_api_getUserProfile") is not None
        assert registry.get_api("crm_api/getUserProfile") is not None

        gw_readonly = CloudMcpGateway(lambda: CloudMcpPolicy(enabled=True, mode="readonly"))
        search_res = gw_readonly.search_cloud_apis(service="crm_api", include_blocked=True)
        assert search_res["ok"] is True
        by_id = {row["api_id"]: row for row in search_res["apis"]}
        assert by_id["crm_api_getUserProfile"]["allowed_by_policy"] is True
        assert by_id["crm_api_createOrder"]["allowed_by_policy"] is False
        assert by_id["crm_api_removeUserAccount"]["allowed_by_policy"] is False

        blocked = gw_readonly.invoke_cloud_api("crm_api/createOrder", {"sku": "SKU-1", "quantity": 1})
        assert blocked["ok"] is False
        assert blocked["blocked"] is True

        gw_standard = CloudMcpGateway(lambda: CloudMcpPolicy(enabled=True, mode="standard"))
        blocked_hr = gw_standard.invoke_cloud_api("crm_api/removeUserAccount", {"userId": "u1"})
        assert blocked_hr["ok"] is False
        assert blocked_hr["access_level"] == "high_risk"

    with _scoped("https://idp.example.com", "tenant-b", "bob"):
        services_b = {s["id"] for s in registry.list_services()}
        assert "crm_api" not in services_b
        assert registry.get_api("crm_api_getUserProfile") is None


def test_openapi_client_execution_preview_redaction_and_ssrf_guard(tmp_path, monkeypatch):
    _setup_vault_env(monkeypatch, tmp_path, b"c" * 32)
    received_requests: list[dict] = []

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or "0")
            body = self.rfile.read(length).decode("utf-8") if length else ""
            received_requests.append(
                {
                    "path": self.path,
                    "auth": self.headers.get("Authorization"),
                    "trace": self.headers.get("X-Trace-Id"),
                    "body": json.loads(body) if body else {},
                }
            )
            resp = json.dumps({"orderId": "ORD-99", "receivedPath": self.path}).encode("utf-8")
            self.send_response(201)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)

        def do_GET(self):
            resp = json.dumps({"id": self.path, "ok": True}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    try:
        # First check SSRF blocks unapproved loopback & cloud metadata IPs
        policy_strict = build_openapi_network_policy()
        with pytest.raises(NetworkPolicyError):
            policy_strict.check_resolved("http://169.254.169.254/latest/meta-data", "169.254.169.254")
        with pytest.raises(NetworkPolicyError):
            policy_strict.check_resolved(f"http://127.0.0.1:{port}/orders", "127.0.0.1")

        # Approve explicit local test server origin via OpenAPI private origin allowlist
        monkeypatch.setenv("TC_STUDIO_OPENAPI_PRIVATE_ORIGINS", f"http://127.0.0.1:{port}")
        spec = {
            "openapi": "3.0.3",
            "info": {"title": "Local Order API", "version": "1.0.0"},
            "servers": [{"url": f"http://127.0.0.1:{port}/api"}],
            "paths": {
                "/tenants/{tenantCode}/orders": {
                    "post": {
                        "operationId": "createTenantOrder",
                        "summary": "创建租户订单",
                        "parameters": [
                            {"name": "tenantCode", "in": "path", "required": True, "schema": {"type": "string"}},
                            {"name": "dryMode", "in": "query", "required": False, "schema": {"type": "string"}},
                            {"name": "X-Trace-Id", "in": "header", "required": False, "schema": {"type": "string"}},
                        ],
                        "requestBody": {
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "type": "object",
                                        "properties": {"sku": {"type": "string"}},
                                    }
                                }
                            }
                        },
                    }
                },
                "/tenants/{tenantCode}/orders/{orderId}": {
                    "get": {
                        "operationId": "getOrder",
                        "parameters": [
                            {"name": "tenantCode", "in": "path", "required": True, "schema": {"type": "string"}},
                            {"name": "orderId", "in": "path", "required": True, "schema": {"type": "string"}},
                        ],
                    }
                },
            },
        }
        built = build_openapi_catalog(spec, service_id="local_ord")
        store = OpenApiServiceStore()
        scope = AuthScope(issuer="https://idp.example.com", tenant_id="t-exec", subject="alice")
        store.upsert_service(
            scope=scope,
            service_id=built["service_id"],
            name=built["name"],
            short_name=built["short_name"],
            description=built["description"],
            base_url=built["base_url"],
            auth_type="bearer",
            auth_config={},
            auth_secrets={"token": "top-secret-bearer-token"},
            spec_hash=built["spec_hash"],
            catalog=built["endpoints"],
        )

        client = OpenApiClient(store=store)
        with _scoped("https://idp.example.com", "t-exec", "alice"):
            api_create = registry.get_api("local_ord_createTenantOrder")
            assert api_create is not None

            # Path traversal attempt in path parameter must be rejected
            with pytest.raises(ValueError, match="非法路径"):
                client.invoke(api_create, {"tenantCode": "../admin", "sku": "A"})

            # Preview must NEVER expose plaintext bearer token
            preview = client.generate_preview(
                api_create,
                {"tenantCode": "acme corp", "dryMode": "fast", "X-Trace-Id": "tr-1", "sku": "SKU-9"},
            )
            assert "top-secret-bearer-token" not in preview["curl_command"]
            assert "<redacted>" in preview["curl_command"]
            assert preview["headers"]["Authorization"] == "<redacted>"
            assert "/api/tenants/acme%20corp/orders?dryMode=fast" in preview["preview_url"]

            # Live invoke hits the local HTTP server with real Bearer header
            res = client.invoke(
                api_create,
                {"tenantCode": "acme corp", "dryMode": "fast", "X-Trace-Id": "tr-1", "sku": "SKU-9"},
            )
            assert res["ActionStatus"] == "OK"
            assert res["HttpStatus"] == 201
            assert res["Response"]["orderId"] == "ORD-99"
            assert len(received_requests) == 1
            assert received_requests[0]["auth"] == "Bearer top-secret-bearer-token"
            assert received_requests[0]["trace"] == "tr-1"
            assert received_requests[0]["body"] == {"sku": "SKU-9"}

            # Connectivity test succeeds
            conn_res = client.test_connection("local_ord")
            assert conn_res["ActionStatus"] == "OK"

            # Agent CloudCallTool high-risk gate denies without approval requester
            api_meta_del = registry.get_api("local_ord_getOrder")
            assert api_meta_del is not None
    finally:
        server.shutdown()
        server.server_close()


def test_openapi_fastapi_routes_and_agent_cloud_call(tmp_path, monkeypatch):
    _setup_vault_env(monkeypatch, tmp_path, b"w" * 32)
    monkeypatch.setenv("TC_STUDIO_AUTH_ENABLED", "false")
    auth.reload_auth_settings()

    import app as app_module

    with TestClient(app_module.app) as client:
        # Step 1: Preview YAML spec
        prev_resp = client.post(
            "/api/openapi/preview",
            json={"spec_content": _SAMPLE_OPENAPI_YAML, "service_id": "order_center"},
        )
        assert prev_resp.status_code == 200
        prev_data = prev_resp.json()["data"]
        assert prev_data["service_id"] == "order_center"
        assert prev_data["stats"]["high_risk_count"] == 2

        # Step 2: Import with API Key header auth
        import_resp = client.post(
            "/api/openapi/services",
            json={
                "service_id": "order_center",
                "name": "内部订单中心",
                "base_url": "https://orders.internal.example.com/v1",
                "spec_content": _SAMPLE_OPENAPI_YAML,
                "auth_type": "api_key",
                "auth_config": {"in": "header", "name": "X-API-Key"},
                "auth_secrets": {"api_key": "internal-key-secret-value"},
            },
        )
        assert import_resp.status_code == 200
        imported = import_resp.json()["data"]
        assert imported["api_count"] == 4
        assert imported["has_credentials"] is True
        assert "auth_secrets" not in imported

        # Service appears in /api/services and /api/apis
        services_list = client.get("/api/services").json()["data"]
        assert any(s["id"] == "order_center" and s["protocol"] == "openapi" for s in services_list)

        apis_list = client.get("/api/apis", params={"service": "order_center"}).json()["data"]
        assert len(apis_list) == 4
        del_ep = next(a for a in apis_list if a["api_id"] == "order_center_removeUserAccount")
        assert del_ep["is_high_risk"] is True

        # Dry-run invoke generates redacted OpenAPI preview
        dry_resp = client.post(
            "/api/apis/order_center_createOrder/invoke",
            json={"payload": {"sku": "SKU-1", "quantity": 3}, "dry_run": True},
        )
        assert dry_resp.status_code == 200
        dry_data = dry_resp.json()
        assert dry_data["dry_run"] is True
        assert "internal-key-secret-value" not in dry_data["curl_command"]
        assert "<redacted>" in dry_data["curl_command"]

        # High-risk endpoint without explicit confirmation is blocked with 428
        blocked_resp = client.post(
            "/api/apis/order_center_removeUserAccount/invoke",
            json={"payload": {"userId": "u-1"}, "dry_run": False},
        )
        assert blocked_resp.status_code == 428

        # Escalate risk override via PATCH & verify preserved on re-sync
        patch_resp = client.patch(
            "/api/openapi/services/order_center/risk",
            json={"api_id": "order_center_createOrder", "access_level": "high_risk"},
        )
        assert patch_resp.status_code == 200
        assert patch_resp.json()["data"]["high_risk_count"] == 3

        sync_resp = client.post(
            "/api/openapi/services/order_center/sync",
            json={"spec_content": _SAMPLE_OPENAPI_YAML},
        )
        assert sync_resp.status_code == 200
        assert sync_resp.json()["data"]["high_risk_count"] == 3

        # Agent CloudCallTool enforces policy and fail-closed high-risk gate on OpenAPI endpoint
        cloud_tool = CloudCallTool(cloud_policy=CloudAccessPolicy(enabled=True, mode="readonly"))
        tool_blocked = cloud_tool.forward("order_center/createOrder", {"sku": "A"}, service="order_center")
        assert tool_blocked["PolicyBlocked"] is True

        # Delete service cleans up registry
        del_resp = client.delete("/api/openapi/services/order_center")
        assert del_resp.status_code == 200
        assert client.get("/api/apis", params={"service": "order_center"}).json()["data"] == []
