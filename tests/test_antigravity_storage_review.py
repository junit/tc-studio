"""Count concrete SQLite work instead of inferring production latency."""

import sqlite3

import pytest

from tests.test_extensions_api import client as api_client
from core.extensions import store as storage
from core.extensions.store import ExtensionStore

client = api_client


@pytest.mark.parametrize("replacement", ["removed", "replaced", "truncated"])
def test_main_database_path_reuse_reinitializes_the_actual_file(tmp_path, replacement):
    from core.persistence import open_database

    path = tmp_path / "reused.db"
    with open_database(str(path)) as connection:
        assert connection.execute("SELECT 1 FROM bots LIMIT 1").fetchone() is None
    connection.close()
    if replacement == "removed":
        path.unlink()
    elif replacement == "replaced":
        empty = tmp_path / "replacement.db"
        with sqlite3.connect(empty) as other:
            other.execute("CREATE TABLE retained_marker(value TEXT)")
        empty.replace(path)
    else:
        path.write_bytes(b"")
    with open_database(str(path)) as current:
        assert current.execute("SELECT 1 FROM bots LIMIT 1").fetchone() is None
        if replacement == "replaced":
            assert current.execute("SELECT count(*) FROM retained_marker").fetchone()[0] == 0
    current.close()


def test_old_build_intents_upgrade_before_target_index_is_created(tmp_path):
    path = tmp_path / "old-facts.db"
    with sqlite3.connect(path) as connection:
        connection.execute(
            "CREATE TABLE extension_build_intents ("
            "id TEXT PRIMARY KEY, issuer TEXT NOT NULL, tenant_id TEXT NOT NULL, owner_subject TEXT NOT NULL, "
            "build_id TEXT NOT NULL, name TEXT NOT NULL, state TEXT NOT NULL, asset_id TEXT, error TEXT, "
            "created_at REAL NOT NULL, updated_at REAL NOT NULL, "
            "UNIQUE(issuer,tenant_id,owner_subject,build_id))"
        )
    store = ExtensionStore(path)
    with store.connection() as connection:
        columns = {row[1] for row in connection.execute("PRAGMA table_info(extension_build_intents)")}
        assert {"intent_kind", "target_asset_id", "target_version"} <= columns
        assert connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='index' AND name='idx_build_template_recovery'"
        ).fetchone()


def test_warm_store_construction_does_not_rerun_ddl(tmp_path, monkeypatch):
    path = tmp_path / "facts.db"
    ExtensionStore(path)
    statements = []
    original = storage.open_database

    def opened(*args, **kwargs):
        connection = original(*args, **kwargs)
        connection.set_trace_callback(statements.append)
        return connection

    monkeypatch.setattr(storage, "open_database", opened)
    ExtensionStore(path)
    assert not [statement for statement in statements if statement.lstrip().upper().startswith(("CREATE ", "ALTER ", "BEGIN IMMEDIATE"))]


def test_catalog_api_reads_policies_in_a_bounded_number_of_connections(client, monkeypatch):
    http, actor, _manager, service = client
    scope = actor[0].auth_scope
    saved = service.save_mcp(scope, name="catalog-count", config={"url": "https://fixture.invalid/mcp"})
    service.store.save_catalog(scope, saved["id"], {"tools": [{"name": f"tool{index}", "inputSchema": {"type": "object"}} for index in range(128)]}, version=saved["version"], credential_version=0)
    calls = []
    original = storage.open_database

    def opened(*args, **kwargs):
        calls.append(True)
        return original(*args, **kwargs)

    monkeypatch.setattr(storage, "open_database", opened)
    response = http.get(f"/api/extensions/mcp/{saved['id']}/catalog")
    assert response.status_code == 200 and len(response.json()["catalog"]["tools"]) == 128
    assert len(calls) <= 3


def test_asset_list_reuses_a_read_connection_for_public_projections(client, monkeypatch):
    http, actor, _manager, service = client
    for index in range(24):
        service.save_mcp(actor[0].auth_scope, name=f"fixture-{index}", config={"url": "https://fixture.invalid/mcp"})
    calls = []
    original = storage.open_database

    def opened(*args, **kwargs):
        calls.append(True)
        return original(*args, **kwargs)

    monkeypatch.setattr(storage, "open_database", opened)
    response = http.get("/api/extensions")
    assert response.status_code == 200 and len(response.json()["assets"]) == 24
    assert len(calls) <= 4
