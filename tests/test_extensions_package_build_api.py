import json

from core.auth import CurrentUser
from core.extensions.builds import PackageBuilds
from tests.test_extensions_api import client as api_client

client = api_client
PAYLOAD = {
    "name": "Example package",
    "package": {"registry_type": "npm", "identifier": "example", "version": "1.0.0"},
}


def test_package_install_is_async_idempotent_scoped_and_no_credentials_enter_build(
    client, monkeypatch
):
    http, actor, _manager, extensions = client
    monkeypatch.setenv("TC_STUDIO_EXTENSION_DOCKER_ENABLED", "true")
    first = http.post("/api/extensions/mcp/installations", json=PAYLOAD)
    assert first.status_code == 202 and first.headers["Cache-Control"] == "no-store"
    intent = first.json()["installation"]
    assert intent["state"] == "queued" and intent["asset_id"] is None
    assert (
        http.post("/api/extensions/mcp/installations", json=PAYLOAD).json()[
            "installation"
        ]["id"]
        == intent["id"]
    )
    assert not extensions.store.list_assets(actor[0].auth_scope)
    listing = http.get("/api/extensions/mcp/installations")
    assert (
        listing.status_code == 200 and listing.json()["items"][0]["id"] == intent["id"]
    )
    assert not any(
        key in json.dumps(listing.json())
        for key in ["lease_id", "owner_subject", "profile_json", "spec_json"]
    )
    actor[0] = CurrentUser(
        "bob", frozenset({"operator"}), {"iss": "https://issuer.test", "tenant_id": "a"}
    )
    assert http.get("/api/extensions/mcp/installations").json()["items"] == []
    assert (
        http.get("/api/extensions/mcp/installations/" + intent["id"]).status_code == 404
    )
    assert (
        http.post(
            "/api/extensions/mcp/installations/" + intent["id"] + "/cancel"
        ).status_code
        == 404
    )


def test_package_api_cancel_retry_no_inline_docker_and_malformed_top_level(
    client, monkeypatch
):
    http, actor, _manager, extensions = client
    monkeypatch.setenv("TC_STUDIO_EXTENSION_DOCKER_ENABLED", "true")
    for value in [
        [],
        [1, 2],
        {
            "name": "Bad",
            "package": {"registry_type": "npm", "identifier": "http://evil/a"},
        },
        {**PAYLOAD, "credentials": {"API_KEY": "not-accepted"}},
        {
            "name": "Bad",
            "package": {**PAYLOAD["package"], "env": {"API_KEY": "not-accepted"}},
        },
    ]:
        assert (
            http.post("/api/extensions/mcp/installations", json=value).status_code
            == 422
        )
    intent = http.post("/api/extensions/mcp/installations", json=PAYLOAD).json()[
        "installation"
    ]
    assert (
        http.post(
            "/api/extensions/mcp/installations/" + intent["id"] + "/cancel"
        ).json()["state"]
        == "cancelled"
    )
    assert PackageBuilds(extensions.store).claim() is None
    assert (
        http.post(
            "/api/extensions/mcp/installations/" + intent["id"] + "/retry"
        ).status_code
        == 202
    )
    assert PackageBuilds(extensions.store).claim() is not None
    assert not extensions.store.list_assets(actor[0].auth_scope)


def test_auto_artifact_is_personal_and_does_not_auto_authorize_tools(
    client, monkeypatch
):
    http, actor, _manager, extensions = client
    monkeypatch.setenv("TC_STUDIO_EXTENSION_DOCKER_ENABLED", "true")
    intent = http.post("/api/extensions/mcp/installations", json=PAYLOAD).json()[
        "installation"
    ]
    builds = PackageBuilds(extensions.store)
    job = builds.claim()
    runtime = {
        "image": "sha256:" + "a" * 64,
        "command": ["/usr/local/bin/node", "/opt/server.js"],
        "secret_env_names": ["API_KEY"],
        "network": "none",
    }
    builds.heartbeat(job, "packaging")
    builds.finish(job, runtime, {"lock": {}})
    builds.publish(builds.pending_publications()[0])
    completed = http.get("/api/extensions/mcp/installations/" + intent["id"]).json()
    asset = http.get("/api/extensions").json()["assets"][0]
    assert completed["state"] == "installed" and asset["owned"]
    assert asset["runtime_environment"] == ["API_KEY"] and asset["credentials"] == {}
    assert not extensions.store.list_bindings(actor[0].auth_scope, "any-bot")
    assert (
        http.put(
            f"/api/extensions/mcp/{asset['id']}/credentials",
            json={
                "values": {"env.API_KEY": "personal-only"},
                "expected_version": asset["version"],
            },
        ).status_code
        == 200
    )
    public = http.get("/api/extensions").json()
    assert "personal-only" not in json.dumps(public)
    actor[0] = CurrentUser(
        "bob", frozenset({"operator"}), {"iss": "https://issuer.test", "tenant_id": "a"}
    )
    assert (
        http.post(
            "/api/extensions/mcp",
            json={"name": "stolen artifact", "config": asset["config"]},
        ).status_code
        == 404
    )
