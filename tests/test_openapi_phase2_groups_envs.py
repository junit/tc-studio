"""Phase 2 tests for OpenAPI business groups/tags, per-service multi-env vault, and lazy API filtering."""

from __future__ import annotations

import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sqlite3
import threading
import time

from fastapi.testclient import TestClient
import pytest

from core import auth
from core import config as config_module
from core.agent.durable_approvals import compute_action_digest, execute_approved_cloud_action
from core.agent.tool_cloud import CloudCallTool
from core.cloud_policy import CloudAccessPolicy
from core.env_vault import VaultKeyring
from core.openapi_client import OpenApiClient
from core.openapi_store import OpenApiServiceStore, reset_openapi_schema_cache
from core.registry import registry
from core.runtime_context import (
    AuthScope,
    openapi_env_pins,
    runtime_auth_scope,
    runtime_is_operator,
)

_MINI_OPENAPI_SPEC = json.dumps(
    {
        "openapi": "3.0.3",
        "info": {"title": "订单支付中心", "version": "1.0.0"},
        "servers": [{"url": "https://prod.orders.example.com/v1"}],
        "paths": {
            "/orders/{orderId}": {
                "get": {
                    "operationId": "getOrder",
                    "summary": "查询订单详情",
                    "parameters": [
                        {"name": "orderId", "in": "path", "required": True, "schema": {"type": "string"}}
                    ],
                }
            },
            "/orders": {
                "post": {
                    "operationId": "createOrder",
                    "summary": "创建订单",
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
        },
    }
)


def _setup_env(monkeypatch, tmp_path: Path, key_byte: bytes = b"m") -> Path:
    db_file = tmp_path / "phase2.sqlite3"
    monkeypatch.setenv("TC_STUDIO_SQLITE_PATH", str(db_file))
    monkeypatch.setenv("TC_STUDIO_ENV_STORE", "vault")
    monkeypatch.setattr(config_module, "CONFIG_PATH", str(tmp_path / "legacy_config.json"))
    monkeypatch.setenv(
        "TC_STUDIO_CREDENTIAL_MASTER_KEY",
        base64.urlsafe_b64encode(key_byte * 32).decode("ascii"),
    )
    monkeypatch.setenv("TC_STUDIO_AUTH_ENABLED", "false")
    auth.reload_auth_settings()
    reset_openapi_schema_cache()
    return db_file


def test_legacy_openapi_table_auto_migrates_and_preserves_secrets(tmp_path, monkeypatch):
    db_file = _setup_env(monkeypatch, tmp_path, b"L")
    scope = AuthScope(issuer="https://idp.example.com", tenant_id="tenant-mig", subject="alice")
    legacy_secret = "legacy-bearer-secret-99999"

    # Pre-create legacy schema WITHOUT business_group, tags_json, active_env_id, environments_json
    conn = sqlite3.connect(str(db_file))
    try:
        conn.executescript(
            """
            CREATE TABLE openapi_services (
                issuer TEXT NOT NULL DEFAULT '',
                tenant_id TEXT NOT NULL DEFAULT '',
                service_id TEXT NOT NULL,
                name TEXT NOT NULL,
                short_name TEXT NOT NULL,
                description TEXT NOT NULL DEFAULT '',
                base_url TEXT NOT NULL,
                spec_url TEXT NOT NULL DEFAULT '',
                auth_type TEXT NOT NULL DEFAULT 'none',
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
            """
        )
        keyring = VaultKeyring(db_path=str(db_file))
        key_id, ct = keyring.seal_json(
            scope,
            visibility="tenant",
            record_kind="openapi_service",
            record_id="legacy_svc",
            secret_dict={"token": legacy_secret},
        )
        now = time.time()
        conn.execute(
            """
            INSERT INTO openapi_services (
                issuer, tenant_id, service_id, name, short_name, description,
                base_url, spec_url, auth_type, auth_config_json,
                secrets_key_id, secrets_ciphertext, spec_hash,
                catalog_json, risk_overrides_json, api_count, high_risk_count,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                scope.issuer,
                scope.tenant_id,
                "legacy_svc",
                "遗留服务",
                "遗留服务",
                "老版本表结构导入",
                "https://legacy.example.com",
                "",
                "bearer",
                "{}",
                key_id,
                ct,
                "hash1",
                "[]",
                "{}",
                0,
                0,
                now,
                now,
            ),
        )
        conn.commit()
    finally:
        conn.close()

    reset_openapi_schema_cache()
    store = OpenApiServiceStore(str(db_file))

    services = store.list_services(scope)
    assert len(services) == 1
    svc = services[0]
    assert svc["service_id"] == "legacy_svc"
    assert svc["business_group"] == ""
    assert svc["tags"] == []
    assert svc["active_env_id"] == "default"
    assert len(svc["environments"]) == 1
    assert svc["environments"][0]["has_credentials"] is True

    # Legacy top-level secret remains decryptable
    full = store.get_service("legacy_svc", scope=scope, include_secrets=True)
    assert full is not None
    assert full["auth_secrets"]["token"] == legacy_secret

    # Adding a dev environment hydrates legacy default env into environments_json,
    # so switching default -> dev -> default never loses legacy secrets!
    store.upsert_environment(
        "legacy_svc",
        env_id="dev",
        name="开发环境",
        tag="DEV",
        base_url="https://dev-legacy.example.com",
        auth_type="bearer",
        auth_secrets={"token": "dev-secret-123"},
        activate=True,
        scope=scope,
    )
    dev_runtime = store.get_service("legacy_svc", scope=scope, include_secrets=True)
    assert dev_runtime is not None
    assert dev_runtime["active_env_id"] == "dev"
    assert dev_runtime["auth_secrets"]["token"] == "dev-secret-123"

    store.switch_environment("legacy_svc", "default", scope=scope)
    restored = store.get_service("legacy_svc", scope=scope, include_secrets=True)
    assert restored is not None
    assert restored["active_env_id"] == "default"
    assert restored["base_url"] == "https://legacy.example.com"
    assert restored["auth_secrets"]["token"] == legacy_secret


def test_reimport_keeps_group_tags_and_env_tag(tmp_path, monkeypatch):
    _setup_env(monkeypatch, tmp_path, b"r")
    import app as app_module

    body = {
        "service_id": "keep_oa",
        "name": "保留测试",
        "base_url": "https://dev.keep.example.com",
        "spec_content": _MINI_OPENAPI_SPEC,
        "business_group": "会员",
        "tags": ["核心"],
        "env_tag": "DEV",
        "env_name": "开发环境",
    }
    with TestClient(app_module.app) as client:
        assert client.post("/api/openapi/services", json=body).status_code == 200
        again = {k: v for k, v in body.items() if k not in {"business_group", "tags", "env_tag", "env_name"}}
        res = client.post("/api/openapi/services", json=again)
        assert res.status_code == 200
        data = res.json()["data"]
        assert data["business_group"] == "会员"
        assert data["tags"] == ["核心"]
        assert data["active_env_tag"] == "DEV"
        assert data["active_env_name"] == "开发环境"


def test_openapi_phase2_groups_multi_env_routes_and_per_service_apis(tmp_path, monkeypatch):
    db_file = _setup_env(monkeypatch, tmp_path, b"p")
    captured: list[dict[str, str]] = []

    class _EnvMockHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002
            return

        def do_HEAD(self):
            captured.append(
                {
                    "method": "HEAD",
                    "path": self.path,
                    "auth": self.headers.get("Authorization", ""),
                }
            )
            self.send_response(200)
            self.end_headers()

        def do_GET(self):
            captured.append(
                {
                    "method": "GET",
                    "path": self.path,
                    "auth": self.headers.get("Authorization", ""),
                }
            )
            body = json.dumps({"ok": True, "path": self.path}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), _EnvMockHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setenv("TC_STUDIO_OPENAPI_PRIVATE_ORIGINS", f"http://127.0.0.1:{port}")

    try:
        import app as app_module

        with TestClient(app_module.app) as client:
            # 1. Import with business_group, tags, initial env_tag & env_name
            resp = client.post(
                "/api/openapi/services",
                json={
                    "service_id": "billing_oa",
                    "name": "计费中心",
                    "base_url": f"http://127.0.0.1:{port}/prod",
                    "spec_content": _MINI_OPENAPI_SPEC,
                    "auth_type": "bearer",
                    "auth_secrets": {"token": "prod-secret-token-111"},
                    "business_group": "交易",
                    "tags": ["核心", "结算", "核心"],  # verifies deduplication
                    "env_tag": "PROD",
                    "env_name": "生产环境",
                },
            )
            assert resp.status_code == 200
            svc = resp.json()["data"]
            assert svc["business_group"] == "交易"
            assert svc["tags"] == ["核心", "结算"]
            assert svc["active_env_id"] == "default"
            assert svc["active_env_tag"] == "PROD"
            assert svc["active_env_name"] == "生产环境"
            assert len(svc["environments"]) == 1
            assert "auth_secrets" not in svc
            assert "secrets_ciphertext_b64" not in json.dumps(svc)

            # Verify /api/services carries group/tags/environments without secrets
            services_res = client.get("/api/services").json()["data"]
            oa_meta = next(s for s in services_res if s["id"] == "billing_oa")
            assert oa_meta["protocol"] == "openapi"
            assert oa_meta["business_group"] == "交易"
            assert oa_meta["tags"] == ["核心", "结算"]
            assert oa_meta["active_env_tag"] == "PROD"
            assert oa_meta["api_count"] == 2
            assert "secrets_ciphertext_b64" not in json.dumps(oa_meta)

            # Verify /api/apis?service=billing_oa strictly returns this service's slice only
            slice_res = client.get("/api/apis", params={"service": "billing_oa"}).json()["data"]
            assert len(slice_res) == 2
            assert {item["service_type"] for item in slice_res} == {"billing_oa"}

            # 2. Update metadata via PATCH /api/openapi/services/{id}
            patch_res = client.patch(
                "/api/openapi/services/billing_oa",
                json={"business_group": "财务", "tags": ["对账", "月结"]},
            )
            assert patch_res.status_code == 200
            assert patch_res.json()["data"]["business_group"] == "财务"
            assert patch_res.json()["data"]["tags"] == ["对账", "月结"]

            # 3. Add DEV and STAGING environments with distinct tokens
            dev_res = client.post(
                "/api/openapi/services/billing_oa/environments",
                json={
                    "env_id": "dev",
                    "name": "开发环境",
                    "tag": "DEV",
                    "base_url": f"http://127.0.0.1:{port}/dev",
                    "auth_type": "bearer",
                    "auth_secrets": {"token": "dev-secret-token-222"},
                    "activate": False,
                },
            )
            assert dev_res.status_code == 200
            assert len(dev_res.json()["data"]["environments"]) == 2
            assert dev_res.json()["data"]["active_env_id"] == "default"

            stg_res = client.post(
                "/api/openapi/services/billing_oa/environments",
                json={
                    "env_id": "staging",
                    "name": "预发环境",
                    "tag": "STAGING",
                    "base_url": f"http://127.0.0.1:{port}/staging",
                    "auth_type": "bearer",
                    "auth_secrets": {"token": "staging-secret-token-333"},
                    "activate": False,
                },
            )
            assert stg_res.status_code == 200
            assert len(stg_res.json()["data"]["environments"]) == 3

            # Verify zero plaintext tokens on disk across all environments
            raw_bytes = db_file.read_bytes()
            assert b"prod-secret-token-111" not in raw_bytes
            assert b"dev-secret-token-222" not in raw_bytes
            assert b"staging-secret-token-333" not in raw_bytes

            # 4. Invoke active PROD env via OpenApiClient
            t1 = runtime_auth_scope.set(AuthScope())
            t2 = runtime_is_operator.set(True)
            try:
                api_meta = registry.get_api("billing_oa_getOrder")
                assert api_meta is not None
                oa_client = OpenApiClient()
                res_prod = oa_client.invoke(api_meta, {"orderId": "ORD-1"})
                assert res_prod["ActionStatus"] == "OK"
                assert captured[-1]["path"] == "/prod/orders/ORD-1"
                assert captured[-1]["auth"] == "Bearer prod-secret-token-111"
            finally:
                runtime_is_operator.reset(t2)
                runtime_auth_scope.reset(t1)

            # 5. Activate DEV env and verify runtime invoke switches URL + token automatically
            act_res = client.post("/api/openapi/services/billing_oa/environments/dev/activate")
            assert act_res.status_code == 200
            assert act_res.json()["data"]["active_env_id"] == "dev"
            assert act_res.json()["data"]["base_url"] == f"http://127.0.0.1:{port}/dev"

            t1 = runtime_auth_scope.set(AuthScope())
            t2 = runtime_is_operator.set(True)
            try:
                api_meta = registry.get_api("billing_oa_getOrder")
                assert api_meta is not None
                res_dev = OpenApiClient().invoke(api_meta, {"orderId": "ORD-2"})
                assert res_dev["ActionStatus"] == "OK"
                assert captured[-1]["path"] == "/dev/orders/ORD-2"
                assert captured[-1]["auth"] == "Bearer dev-secret-token-222"
            finally:
                runtime_is_operator.reset(t2)
                runtime_auth_scope.reset(t1)

            # 6. Probe non-active STAGING env without altering active DEV env
            probe_stg = client.post(
                "/api/openapi/services/billing_oa/test",
                json={"env_id": "staging"},
            )
            assert probe_stg.status_code == 200
            assert probe_stg.json()["is_ok"] is True
            assert probe_stg.json()["env_id"] == "staging"
            assert captured[-1]["path"] == "/staging/"
            assert captured[-1]["auth"] == "Bearer staging-secret-token-333"

            # Empty-body POST .../test stays backward-compatible and probes active env (dev)
            probe_empty = client.post("/api/openapi/services/billing_oa/test")
            assert probe_empty.status_code == 200
            assert probe_empty.json()["is_ok"] is True
            assert probe_empty.json()["env_id"] == "dev"
            assert captured[-1]["path"] == "/dev/"

            # 7. Delete environments cleanly + prevent deleting last remaining env
            del_stg = client.delete("/api/openapi/services/billing_oa/environments/staging")
            assert del_stg.status_code == 200
            assert len(del_stg.json()["data"]["environments"]) == 2

            # Deleting active 'dev' promotes remaining 'default'
            del_dev = client.delete("/api/openapi/services/billing_oa/environments/dev")
            assert del_dev.status_code == 200
            assert len(del_dev.json()["data"]["environments"]) == 1
            assert del_dev.json()["data"]["active_env_id"] == "default"

            # Attempting to delete last remaining 'default' is rejected with 400
            del_last = client.delete("/api/openapi/services/billing_oa/environments/default")
            assert del_last.status_code == 400
    finally:
        server.shutdown()
        server.server_close()


def test_openapi_per_run_pinning_and_durable_approval_environment_isolation(tmp_path, monkeypatch):
    db_file = _setup_env(monkeypatch, tmp_path, b"z")
    captured: list[dict[str, str]] = []

    class _PinHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002
            return

        def do_DELETE(self):
            captured.append(
                {
                    "method": "DELETE",
                    "path": self.path,
                    "auth": self.headers.get("Authorization", ""),
                }
            )
            body = json.dumps({"deleted": True, "path": self.path}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            captured.append(
                {
                    "method": "GET",
                    "path": self.path,
                    "auth": self.headers.get("Authorization", ""),
                }
            )
            body = json.dumps({"ok": True, "path": self.path}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    spec_with_delete = json.dumps(
        {
            "openapi": "3.0.3",
            "info": {"title": "订单安全服务", "version": "1.0.0"},
            "servers": [{"url": "https://placeholder.example.com"}],
            "paths": {
                "/orders/{orderId}": {
                    "get": {
                        "operationId": "getOrder",
                        "parameters": [
                            {"name": "orderId", "in": "path", "required": True, "schema": {"type": "string"}}
                        ],
                    },
                    "delete": {
                        "operationId": "deleteOrder",
                        "summary": "删除订单",
                        "parameters": [
                            {"name": "orderId", "in": "path", "required": True, "schema": {"type": "string"}}
                        ],
                    },
                }
            },
        }
    )

    server = ThreadingHTTPServer(("127.0.0.1", 0), _PinHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setenv("TC_STUDIO_OPENAPI_PRIVATE_ORIGINS", f"http://127.0.0.1:{port}")

    try:
        import app as app_module

        with TestClient(app_module.app) as client:
            assert (
                client.post(
                    "/api/openapi/services",
                    json={
                        "service_id": "pin_oa",
                        "name": "锁定测试服务",
                        "base_url": f"http://127.0.0.1:{port}/prod",
                        "spec_content": spec_with_delete,
                        "auth_type": "bearer",
                        "auth_secrets": {"token": "prod-pin-secret"},
                        "env_tag": "PROD",
                        "env_name": "生产环境",
                    },
                ).status_code
                == 200
            )
            assert (
                client.post(
                    "/api/openapi/services/pin_oa/environments",
                    json={
                        "env_id": "dev",
                        "name": "开发环境",
                        "tag": "DEV",
                        "base_url": f"http://127.0.0.1:{port}/dev",
                        "auth_type": "bearer",
                        "auth_secrets": {"token": "dev-pin-secret"},
                        "activate": False,
                    },
                ).status_code
                == 200
            )

        t1 = runtime_auth_scope.set(AuthScope())
        t2 = runtime_is_operator.set(True)
        try:
            get_meta = registry.get_api("pin_oa_getOrder")
            del_meta = registry.get_api("pin_oa_deleteOrder")
            assert get_meta is not None and del_meta is not None

            # 1. Per-run pin isolates execution even if active env in DB is PROD ('default')
            with openapi_env_pins({"pin_oa": "dev"}):
                res = OpenApiClient().invoke(get_meta, {"orderId": "O-PIN-1"})
                assert res["ActionStatus"] == "OK"
                assert res["_env_id"] == "dev"
                assert res["_env_tag"] == "DEV"
                assert captured[-1]["path"] == "/dev/orders/O-PIN-1"
                assert captured[-1]["auth"] == "Bearer dev-pin-secret"

                # 2. High-risk CloudCallTool approval card captures pinned env + '[DEV]' label
                recorded_reqs: list[dict] = []

                def _suspend_requester(req: dict):
                    recorded_reqs.append(req)
                    return "suspended"

                cloud_tool = CloudCallTool(
                    cloud_policy=CloudAccessPolicy(enabled=True, mode="full"),
                    approval_requester=_suspend_requester,
                )
                tool_res = cloud_tool.forward(
                    "pin_oa_deleteOrder",
                    {"orderId": "O-DEL-1"},
                    service="pin_oa",
                )
                assert tool_res["ActionStatus"] == "SUSPENDED"
                assert len(recorded_reqs) == 1
                assert recorded_reqs[0]["environment_id"] == "dev"
                assert "[DEV]" in recorded_reqs[0]["target_summary"]

            # 3. Missing/deleted pinned env fails closed (NEVER silently falls back to PROD)
            with openapi_env_pins({"pin_oa": "deleted_env_id"}):
                with pytest.raises(ValueError, match="fail-closed"):
                    OpenApiClient().invoke(get_meta, {"orderId": "O-MISS"})

            # 4. Resuming a DEV durable approval while active env is PROD still executes on DEV
            approval_record = {
                "approval_id": "appr_pin_test_1",
                "kind": "cloud_api",
                "bot_id": "default",
                "service": "pin_oa",
                "api_id": del_meta.api_id,
                "canonical_action": del_meta.command,
                "api_path": del_meta.command,
                "payload": {"orderId": "O-DEL-1"},
                "environment_id": "dev",
                "action_digest": compute_action_digest(
                    api_id=del_meta.api_id,
                    canonical_action=del_meta.command,
                    service="pin_oa",
                    payload={"orderId": "O-DEL-1"},
                    environment_id="dev",
                ),
            }
            resume_res = execute_approved_cloud_action(
                approval_record,
                db_path=str(db_file),
                cloud_policy=CloudAccessPolicy(enabled=True, mode="full"),
            )
            assert resume_res["ok"] is True
            assert captured[-1]["method"] == "DELETE"
            assert captured[-1]["path"] == "/dev/orders/O-DEL-1"
            assert captured[-1]["auth"] == "Bearer dev-pin-secret"
        finally:
            runtime_is_operator.reset(t2)
            runtime_auth_scope.reset(t1)
    finally:
        server.shutdown()
        server.server_close()
