# ruff: noqa: F811 -- pytest resolves the imported fixture by parameter name.
from core.auth import CurrentUser, require_operator
from core.extensions.observation_store import McpActivities
from tests.test_extensions_api import client  # noqa: F401 -- imported pytest fixture


def prepared(client):
    http, actor, _manager, extensions = client
    scope = actor[0].auth_scope
    asset = extensions.save_mcp(scope, name="watch test", config={"url": "https://synthetic.example/mcp"})
    extensions.store.save_catalog(scope, asset["id"], {"tools": [], "resources": [{"uri": "synthetic://report"}], "prompts": []}, version=1, credential_version=0)
    return http, actor, extensions, scope, asset


def test_observation_api_private_view_and_old_stop_cannot_cancel_replacement(client):
    http, actor, extensions, scope, asset = prepared(client)
    path = f"/api/extensions/mcp/{asset['id']}/observation"
    assert http.get(path).json() == {"watch": None, "activities": []}
    assert http.get(path).headers["Cache-Control"] == "no-store"
    assert http.post(path, json={"resource_uris": ["synthetic://unknown"]}).status_code == 422
    assert http.post(path, json={"resource_uris": [], "owner": "forged"}).status_code == 422
    first = http.post(path, json={"resource_uris": ["synthetic://report"]}).json()["watch"]
    assert first["state"] == "queued"
    raw = http.get("/api/extensions/jobs/" + first["id"]).json()
    assert "lease_id" not in raw and "payload" not in raw and "reservation" not in str(raw)
    assert http.post(path, json={}).status_code == 409
    stop = path + "/stop"
    assert http.post(stop, json={"watch_id": first["id"]}).json()["watch"]["state"] == "cancelled"
    second = http.post(path, json={}).json()["watch"]
    http.post(stop, json={"watch_id": first["id"]})
    assert http.get(path).json()["watch"]["id"] == second["id"]
    assert http.get(path).json()["watch"]["state"] == "queued"
    actor[0] = CurrentUser("alice", frozenset({"admin", "operator"}), {"iss": "other-issuer", "tenant_id": scope.tenant_id})
    assert http.get(path).status_code == 404
    assert http.post(stop, json={"watch_id": second["id"]}).status_code == 404


def test_observation_deployment_disabled_and_viewer_cannot_start(client, monkeypatch):
    http, actor, _extensions, scope, asset = prepared(client)
    path = f"/api/extensions/mcp/{asset['id']}/observation"
    monkeypatch.setenv("TC_STUDIO_EXTENSION_OBSERVATION_ENABLED", "false")
    assert http.post(path, json={}).status_code == 503
    monkeypatch.setenv("TC_STUDIO_EXTENSION_OBSERVATION_ENABLED", "true")
    http.app.dependency_overrides.pop(require_operator)
    actor[0] = CurrentUser(scope.subject, frozenset({"viewer"}), {"iss": scope.issuer, "tenant_id": scope.tenant_id})
    assert http.get(path).status_code == 403
    assert http.post(path, json={}).status_code == 403


def test_activity_api_context_filter_and_cancel_hides_payload(client):
    http, actor, extensions, scope, asset = prepared(client)
    activities = McpActivities(extensions.store)
    job_id = activities.begin(scope, asset["id"], "tool", "write", {"run_id": "my-run", "bot_id": "public"})
    activities.progress(scope, job_id, 0, 2)
    value = http.get("/api/extensions/activities?bot_id=public&run_id=my-run")
    assert value.headers["Cache-Control"] == "no-store"
    assert value.json()["activities"][0]["progress"] == 0
    assert http.get("/api/extensions/activities?bot_id=other").json()["activities"] == []
    raw = http.get("/api/extensions/jobs/" + job_id).json()
    assert not {"lease_id", "payload", "result", "issuer", "owner_subject"} & raw.keys()
    actor[0] = CurrentUser("alice", frozenset({"admin", "operator"}), {"iss": scope.issuer, "tenant_id": "other"})
    assert http.get("/api/extensions/activities?bot_id=public").json()["activities"] == []
    assert http.post(f"/api/extensions/activities/{job_id}/cancel").status_code == 404
    actor[0] = CurrentUser(scope.subject, frozenset({"operator"}), {"iss": scope.issuer, "tenant_id": scope.tenant_id})
    assert http.post(f"/api/extensions/activities/{job_id}/cancel").json()["activity"]["state"] == "cancelled"
