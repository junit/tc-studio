import base64
import json
from types import SimpleNamespace

import pytest

from core.extensions.config_import import parse_entry, preview, submit
from core.extensions.secrets import SecretVault
from tests.test_extensions_package_builds import ALICE, RUNTIME, _complete_locked, builds as build_fixture
from tests.test_extensions_api import client as api_fixture

builds = build_fixture
client = api_fixture


@pytest.mark.parametrize("definition,expected", [
    ({"command": "npx", "args": ["-y", "@scope/server@1.2.3", "--limit", "10"]}, ("npm", "@scope/server", "1.2.3", "", ["--limit", "10"])),
    ({"command": "uvx", "args": ["mcp-server-time@2026.11.11", "--local-timezone=UTC"]}, ("pypi", "mcp-server-time", "2026.11.11", "", ["--local-timezone=UTC"])),
    ({"command": "uvx", "args": ["--from", "mcp-server-time==2026.11.11", "mcp-server-time", "--help"]}, ("pypi", "mcp-server-time", "2026.11.11", "mcp-server-time", ["--help"])),
])
def test_common_commands_convert_without_shell_execution(definition, expected):
    spec = parse_entry("Example", definition)["package"]
    assert tuple(spec[key] for key in ("registry_type", "identifier", "version", "entrypoint", "arguments")) == expected


@pytest.mark.parametrize("definition", [
    {"command": "sh", "args": ["-c", "echo bad"]},
    {"command": "npx", "args": ["--registry", "https://private.example", "example"]},
    {"command": "npx", "args": ["example"], "cwd": "/tmp"},
    {"command": "uvx", "args": ["https://private.example/server.py"]},
    {"command": "npx", "args": ["example"], "env": {"NODE_OPTIONS": "--require=/tmp/file"}},
    {"command": "npx", "args": ["example"], "env": {"KEY": 12}},
])
def test_unsupported_fields_are_explicit_not_ignored(definition):
    result = preview({"mcpServers": {"Unsupported": definition}})
    assert not result[0]["supported"] and result[0]["reason"]


def test_preview_mixed_configs_hides_literals_and_never_resolves_host(monkeypatch):
    monkeypatch.setenv("PRIVATE_IMPORT_KEY", "host-only-value")
    result = preview({"mcpServers": {
        "Remote": {"url": "https://example.org/mcp", "headers": {"Authorization": "Bearer literal-import-value"}},
        "Package": {"command": "npx", "args": ["example@1.0.0"], "env": {"API_KEY": "literal-import-value", "OTHER_KEY": "${PRIVATE_IMPORT_KEY}", "TIMEZONE": "${ZONE:-UTC}"}},
        "Unsupported": {"command": "sh", "args": ["-c", "bad"]},
    }})
    assert [item["supported"] for item in result] == [True, True, False]
    assert result[1]["unresolved"] == ["env.OTHER_KEY"]
    assert "literal-import-value" not in json.dumps(result) and "host-only-value" not in json.dumps(result)


def test_package_import_seals_values_outside_build_then_publishes_personal_secrets(builds, monkeypatch):
    monkeypatch.setenv("TC_STUDIO_EXTENSION_MASTER_KEY", base64.b64encode(b"k" * 32).decode())
    vault = SecretVault(builds.store)
    service = SimpleNamespace(store=builds.store, vault=vault)
    result = submit(service, ALICE, "Imported", {"command": "npx", "args": ["example@1.0.0"], "env": {"API_KEY": "literal-import-value"}})
    intent = result["installation"]["id"]
    with builds.store.connection() as connection:
        assert connection.execute("SELECT ciphertext FROM extension_build_inputs WHERE intent_id=?", (intent,)).fetchone()
        for table in ("extension_package_builds", "extension_build_intents"):
            assert "literal-import-value" not in repr([tuple(row) for row in connection.execute("SELECT * FROM " + table)])
    job = builds.claim()
    assert "literal-import-value" not in repr(job)
    _complete_locked(builds, job, {**RUNTIME, "secret_env_names": ["API_KEY"]}, {"fixed": "lock"})
    builds.publish(builds.pending_publications()[0])
    asset_id = builds.get(ALICE, intent)["asset_id"]
    assert vault.get(ALICE, asset_id, "env.API_KEY") == "literal-import-value"
    assert not builds.store.list_bindings(ALICE, "bot")
    assert not builds.store.tool_policies(ALICE, asset_id)
    with builds.store.connection() as connection:
        assert not connection.execute("SELECT 1 FROM extension_build_inputs").fetchone()


def test_import_preview_and_remote_creation_use_real_api_without_granting_tools(client):
    http, actor, manager, service = client
    remote = {"url": "https://example.org/mcp"}
    result = http.post("/api/extensions/mcp/import/preview", json={"document": {"mcpServers": {"Remote": remote, "Shell": {"command": "sh"}}}})
    assert result.status_code == 200, result.text
    assert [item["supported"] for item in result.json()["entries"]] == [True, False]
    result = http.post("/api/extensions/mcp/import", json={"name": "Remote", "definition": remote})
    assert result.status_code == 202, result.text
    asset_id = result.json()["asset_id"]
    assert service.store.get_asset(actor[0].auth_scope, asset_id)["config"]["url"] == remote["url"]
    assert not service.store.list_bindings(actor[0].auth_scope, "default_assistant")
