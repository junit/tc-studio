"""Regression evidence for the workspace Standards review."""

import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from core.agent.bot_manager import BotManager
from core.auth import CurrentUser
from core.network_settings import ENV_FIELDS, deployment_view


@pytest.fixture
def core_review_api(tmp_path, monkeypatch):
    from apis import agent_dependencies
    import app as app_module
    from core import auth

    for name in (*ENV_FIELDS.values(), "TC_STUDIO_NETWORK_CONFIG"):
        monkeypatch.delenv(name, raising=False)
    manager = BotManager(data_dir=str(tmp_path / "data"))
    monkeypatch.setattr(agent_dependencies, "bot_manager", manager)
    actor = SimpleNamespace(user=CurrentUser(
        "alice", frozenset({"admin", "network_admin"}),
        {"iss": "https://review.example", "tenant_id": "tenant-a"},
    ))
    monkeypatch.setattr(auth, "authenticate_request", lambda _request: actor.user)
    with TestClient(app_module.app, raise_server_exceptions=False) as client:
        yield manager, client, actor


@pytest.mark.parametrize("origin", [
    "https://10.0.0.1", "https://[fd00::1]", "https://service",
    "https://service.local", "https://service.internal", "https://a.localhost",
    "https://invalid_name.example",
])
def test_web_private_origin_requires_a_usable_web_hostname(core_review_api, origin):
    manager, client, _actor = core_review_api
    response = client.put("/api/agent/network/deployment", json={
        "expected_version": 0, "web_private_origins": [origin],
    })
    assert response.status_code == 422, response.text
    assert deployment_view(manager.settings_store)["version"] == 0


def test_web_origin_validation_preserves_extension_exceptions_and_cas(core_review_api):
    manager, client, _actor = core_review_api
    payload = {
        "expected_version": 0,
        "web_private_origins": ["https://faß.example"],
        "extension_private_origins": ["http://10.0.0.1:8080", "http://service.internal"],
    }
    response = client.put("/api/agent/network/deployment", json=payload)
    assert response.status_code == 200, response.text
    assert response.json()["values"]["web_private_origins"] == ["https://xn--fa-hia.example"]
    assert response.json()["values"]["extension_private_origins"] == payload["extension_private_origins"]
    assert client.put("/api/agent/network/deployment", json=payload).status_code == 409
    assert deployment_view(manager.settings_store)["version"] == 1


def test_missing_historical_skill_source_returns_a_controlled_error(core_review_api):
    manager, client, actor = core_review_api
    endpoint = "/api/agent/bots/default_assistant/script-skills"
    for revision in (1, 2):
        response = client.post(endpoint, json={
            "name": "report", "description": "review fixture",
            "python_code": f"result = {revision}", "expected_revision": revision - 1,
        })
        assert response.status_code == 200, response.text
    versions = manager.metadata_store.list_script_skill_versions(
        "default_assistant", "report", issuer=actor.user.issuer,
        tenant_id=actor.user.tenant_id, owner_subject=actor.user.subject,
    )
    historical = next(item for item in versions if item["revision"] == 1)
    source = next(Path(manager.bots_dir).rglob(f"s_{historical['code_sha256']}.py"))
    source.unlink()

    response = client.post(f"{endpoint}/report/rollback", json={
        "revision": 1, "expected_revision": 2,
    })
    assert response.status_code == 422, response.text
    assert str(source) not in response.text
    current = client.get(f"{endpoint}/report").json()["skill"]
    assert current["revision"] == 2 and current["integrity_status"] == "verified"


def test_skill_rollback_and_delete_serialize_source_access(tmp_path, monkeypatch):
    manager = BotManager(data_dir=str(tmp_path / "data"))
    other_manager = BotManager(data_dir=manager.data_dir)
    for revision in (1, 2):
        manager.save_script_skill("default_assistant", "report", "review fixture", f"result = {revision}")

    versions_loaded = threading.Event()
    continue_rollback = threading.Event()
    delete_started = threading.Event()
    delete_finished = threading.Event()
    list_versions = manager.list_script_skill_versions

    def pause_after_versions(*args, **kwargs):
        versions = list_versions(*args, **kwargs)
        versions_loaded.set()
        assert continue_rollback.wait(5)
        return versions

    def delete():
        delete_started.set()
        try:
            return other_manager.delete_script_skill("default_assistant", "report")
        finally:
            delete_finished.set()

    monkeypatch.setattr(manager, "list_script_skill_versions", pause_after_versions)
    with ThreadPoolExecutor(max_workers=2) as workers:
        rollback = workers.submit(manager.rollback_script_skill, "default_assistant", "report", 1, 2)
        try:
            assert versions_loaded.wait(5)
            deletion = workers.submit(delete)
            assert delete_started.wait(5)
            deleted_during_source_read = delete_finished.wait(0.2)
        finally:
            continue_rollback.set()
        assert not deleted_during_source_read, "删除在回滚读取历史源码前移除了该源码"
        assert rollback.result(timeout=5).revision == 3
        assert deletion.result(timeout=5)
    assert other_manager.get_script_skill("default_assistant", "report") is None
