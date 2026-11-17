import base64
import time

from core.auth import CurrentUser
from core.extensions.inputs import McpInputs
from core.extensions.observation_store import McpActivities
from core.extensions.marketplace import MarketNetworkError
from core.extensions.store import ExtensionStore
from tests.test_extensions_api import client as api_client

client = api_client


def test_pending_imports_are_filtered_before_pagination_and_isolated_from_other_users(client):
    http, actor, _manager, service = client
    scope, store = actor[0].auth_scope, service.store
    asset = service.create_skill_package(scope, '---\nname: pending-import\ndescription: synthetic\n---\n\nInstructions.\n')["asset"]
    pending = store.create_job(scope, "import", {}, asset_id=asset["id"])
    for _ in range(30):
        completed = store.create_job(scope, "import", {}, asset_id=asset["id"])
        with store.connection(write=True) as connection:
            connection.execute("UPDATE extension_jobs SET state='succeeded' WHERE id=?", (completed["id"],))
    cancelled = store.create_job(scope, "import", {}, asset_id=asset["id"])
    with store.connection(write=True) as connection:
        connection.execute("UPDATE extension_jobs SET cancel_requested=1 WHERE id=?", (cancelled["id"],))
    response = http.get("/api/extensions/jobs?active_only=true&limit=1")
    assert response.status_code == 200 and response.headers["Cache-Control"] == "no-store"
    page = response.json()
    assert [job["id"] for job in page["jobs"]] == [pending["id"]]
    assert page["jobs"][0]["can_resume"] and page["jobs"][0]["can_cancel"]
    assert page["next_cursor"] is None
    assert len(http.get("/api/extensions/jobs?limit=50").json()["jobs"]) > 30
    original = actor[0]
    actor[0] = CurrentUser("other-user", frozenset({"admin"}), {"iss": original.issuer, "tenant_id": original.tenant_id})
    assert http.get("/api/extensions/jobs?active_only=true").json()["jobs"] == []


def test_history_aggregates_skill_and_mcp_facts_without_private_payloads(client):
    http, actor, _manager, service = client
    scope, store = actor[0].auth_scope, service.store
    skill = service.create_skill_package(scope, '---\nname: audit-skill\ndescription: synthetic\n---\n\nPrivate instructions never returned.\n')["asset"]
    mcp = service.save_mcp(scope, name="Audit MCP", config={"url": "https://example.org/mcp", "auth_type": "bearer"})
    service.vault.put(scope, mcp["id"], {"token": "private-credential-content"}, expected_version=mcp["version"])
    store.replace_bindings(scope, "bot-test", [skill["id"], mcp["id"]])
    store.replace_bindings(scope, "bot-test", [mcp["id"]])
    activities = McpActivities(store)
    job = activities.begin(scope, mcp["id"], "tool", "private-tool-name", {"run_id": "private-run"})
    activities.finish(scope, job, succeeded=False, error_code="private-upstream-diagnostic")
    inputs = McpInputs(store, service.vault)
    inputs.begin(scope, mcp["id"], run_id="private-input-run", bot_id="bot-test", message="private remote prompt",
                 schema={"type": "object", "properties": {"ready": {"type": "boolean"}}})
    response = http.get("/api/extensions/history?limit=50")
    assert response.status_code == 200 and response.headers["Cache-Control"] == "no-store"
    page = response.json()
    assert {"bot.bind", "bot.unbind", "credentials.update", "version.publish", "mcp-activity", "mcp-input"} <= {item["action"] for item in page["records"]}
    activity = next(item for item in page["records"] if item["id"] == "j:" + job)
    assert activity["state"] == "failed" and activity["kind"] == "mcp"
    for secret in ("Private instructions", "private-credential-content", "private-tool-name", "private-run", "private-upstream-diagnostic", "private remote prompt"):
        assert secret not in response.text
    assert not any({"payload", "result", "lease_id", "owner_subject", "issuer", "tenant_id"} & item.keys() for item in page["records"])
    for family, expected in (("skill_package", {"skill_package", "source"}), ("mcp", {"mcp", "stdio_template"})):
        items = http.get("/api/extensions/history", params={"family": family, "limit": 50}).json()["records"]
        assert items and all(item["kind"] in expected for item in items)
    assert http.get("/api/extensions/storage").headers["Cache-Control"] == "no-store"


def test_history_requires_full_actor_identity_even_for_administrators(client):
    http, actor, _manager, service = client
    original = actor[0]
    service.save_mcp(original.auth_scope, name="Personal audit", config={"url": "https://example.org/mcp"})
    assert http.get("/api/extensions/history").json()["records"]
    for subject, issuer, tenant in (("bob", original.issuer, original.tenant_id),
                                     (original.subject, "other-issuer", original.tenant_id),
                                     (original.subject, original.issuer, "other-tenant")):
        actor[0] = CurrentUser(subject, frozenset({"admin"}), {"iss": issuer, "tenant_id": tenant})
        assert http.get("/api/extensions/history").json()["records"] == []


def test_history_keyset_pages_ties_without_duplicates_and_rejects_malformed_cursor(client):
    http, actor, _manager, service = client
    store, scope = service.store, actor[0].auth_scope
    asset = service.save_mcp(scope, name="Pagination", config={"url": "https://example.org/mcp"})
    for _ in range(5):
        store.create_job(scope, "sync", {}, asset_id=asset["id"])
        with store.connection(write=True) as connection:
            store._audit(connection, scope, asset["id"], "connection.test")
    with store.connection(write=True) as connection:
        connection.execute("UPDATE extension_jobs SET created_at=100")
        connection.execute("UPDATE extension_audit SET created_at=100")
    expected = http.get("/api/extensions/history?limit=50").json()["records"]
    records, cursor = [], None
    for _ in range(10):
        page = http.get("/api/extensions/history", params={"limit": 2, **({"cursor": cursor} if cursor else {})}).json()
        records += page["records"]
        cursor = page["next_cursor"]
        if not cursor:
            break
    assert [item["id"] for item in records] == [item["id"] for item in expected]
    assert len(records) == len({item["id"] for item in records}) == 11
    for raw in ("garbage", "[]", "[true,\"a:00000000000000000001\"]", "[1,\"unexpected\"]", "[NaN,\"j:" + "a" * 32 + "\"]"):
        bad = base64.urlsafe_b64encode(raw.encode()).decode()
        assert http.get("/api/extensions/history", params={"cursor": bad}).status_code == 422
    for params in ({"family": "other"}, {"limit": 0}, {"limit": 51}):
        assert http.get("/api/extensions/history", params=params).status_code == 422


def test_history_expired_and_deleted_facts_are_not_reported_as_success(client):
    http, actor, _manager, service = client
    scope, store = actor[0].auth_scope, service.store
    asset = service.save_mcp(scope, name="Deleted MCP", config={"url": "https://example.org/mcp"})
    job = McpActivities(store).begin(scope, asset["id"], "resource", "private-uri", None)
    with store.connection(write=True) as connection:
        connection.execute("UPDATE extension_jobs SET lease_until=? WHERE id=?", (time.time() - 1, job))
    item = next(item for item in http.get("/api/extensions/history").json()["records"] if item["id"] == "j:" + job)
    assert item["state"] == "failed"
    store.delete_asset(scope, asset["id"], expected_version=asset["version"])
    page = http.get("/api/extensions/history").json()
    assert any(item["action"] == "delete" and item["asset_status"] == "deleted" and item["asset_name"] == "Deleted MCP" for item in page["records"])
    assert any(item["id"] == "j:" + job and item["state"] == "cancelled" for item in page["records"])


def test_history_records_shared_template_bind_changes_once_without_read_side_effects(client):
    http, actor, _manager, service = client
    scope, store = actor[0].auth_scope, service.store
    asset = service.save_mcp(scope, name="Shared", visibility="shared", admin=True, config={"url": "https://example.org/mcp"})
    store.replace_bot_templates(scope, "test-bot", [asset["id"]])
    store.replace_bot_templates(scope, "test-bot", [asset["id"]])
    store.replace_bot_templates(scope, "test-bot", [])
    before = http.get("/api/extensions/history").json()
    after = http.get("/api/extensions/history").json()
    assert before == after
    actions = [item["action"] for item in before["records"]]
    assert actions.count("bot.template.bind") == actions.count("bot.template.unbind") == 1


def test_history_keeps_safe_asset_name_and_type_after_physical_asset_collection(client):
    http, actor, _manager, service = client
    scope, store = actor[0].auth_scope, service.store
    asset = service.save_mcp(scope, name="Retained audit name", config={"url": "https://example.org/mcp"})
    store.delete_asset(scope, asset["id"], expected_version=asset["version"])
    with store.connection(write=True) as connection:
        connection.execute("DELETE FROM extension_assets WHERE id=?", (asset["id"],))
    page = http.get("/api/extensions/history?family=mcp").json()
    assert len(page["records"]) == 2
    assert all(item["asset_name"] == "Retained audit name" and item["kind"] == "mcp" and item["asset_status"] == "unavailable" for item in page["records"])


def test_history_migrates_old_audit_schema_and_backfill_respects_full_identity(client):
    _http, actor, _manager, service = client
    scope, store = actor[0].auth_scope, service.store
    asset = service.save_mcp(scope, name="Historical name", config={"url": "https://example.org/mcp"})
    with store.connection(write=True) as connection:
        connection.execute("ALTER TABLE extension_audit DROP COLUMN asset_kind")
        connection.execute("ALTER TABLE extension_audit DROP COLUMN asset_name")
        connection.execute("INSERT INTO extension_audit(issuer,tenant_id,owner_subject,asset_id,action,created_at) VALUES('other-issuer',?,?,?,'save',?)",
                           (scope.tenant_id, scope.subject, asset["id"], time.time()))
    upgraded = ExtensionStore(store.path)
    assert upgraded.list_history(scope)["records"][0]["asset_name"] == "Historical name"
    with upgraded.connection() as connection:
        foreign = connection.execute("SELECT asset_kind,asset_name FROM extension_audit WHERE issuer='other-issuer'").fetchone()
        assert tuple(foreign) == (None, None)
    assert ExtensionStore(store.path).list_history(scope) == upgraded.list_history(scope)


def test_market_network_error_api_is_structured_and_does_not_echo_query_or_network_details(client, monkeypatch):
    from apis import extensions as api
    http, _actor, _manager, _service = client
    async def blocked(_query):
        raise MarketNetworkError("https://skills.sh/api/search?private=must-not-return")
    monkeypatch.setattr(api, "search_skills", blocked)
    response = http.get("/api/extensions/market/skill-packages?q=private-query")
    assert response.status_code == 502 and response.headers["Cache-Control"] == "no-store"
    detail = response.json()["detail"]
    assert detail["code"] == "market_network_policy" and detail["origin"] == "https://skills.sh"
    assert "private" not in response.text
