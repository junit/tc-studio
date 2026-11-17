"""Personal agent selections can only narrow a connection's reviewed tools."""

import json
import re
import time

from .mcp_runtime import definition_digest
from .store import ExtensionConflict, ExtensionPermissionError, encode, scope_values


class BotToolScopes:
    def __init__(self, store):
        self.store = store

    def _bound(self, connection, scope, bot_id, asset_id):
        asset = self.store._get(connection, scope, asset_id)
        if asset["kind"] != "mcp" or asset["visibility"] != "personal" or asset["owner_subject"] != scope.subject:
            raise ExtensionPermissionError("只能配置本人的 MCP 连接工具范围")
        if not connection.execute(
            "SELECT 1 FROM extension_bindings WHERE issuer=? AND tenant_id=? AND owner_subject=? AND bot_id=? AND asset_id=?",
            (*scope_values(scope), bot_id, asset_id),
        ).fetchone():
            raise ExtensionPermissionError("请先将此连接关联当前智能体")
        return asset

    @staticmethod
    def _selection(connection, scope, bot_id, asset_id):
        row = connection.execute(
            "SELECT generation,tools_json FROM extension_bot_tool_scopes WHERE issuer=? AND tenant_id=? AND owner_subject=? AND bot_id=? AND asset_id=?",
            (*scope_values(scope), bot_id, asset_id),
        ).fetchone()
        return {"generation": row["generation"] if row else 0,
                "mode": "selected" if row and row["tools_json"] is not None else "connection",
                "tools": json.loads(row["tools_json"]) if row and row["tools_json"] is not None else {}}

    def get(self, scope, bot_id, asset_id):
        with self.store.connection() as connection:
            asset = self._bound(connection, scope, bot_id, asset_id)
            result = self._selection(connection, scope, bot_id, asset_id)
        catalog = self.store.get_catalog(scope, asset_id)
        policies = self.store.tool_policies(scope, asset_id)
        permitted = {tool["name"]: definition_digest(tool) for tool in (catalog["catalog"] or {}).get("tools", [])
                     if policies.get(tool["name"], {}).get("enabled")
                     and policies[tool["name"]]["schema_digest"] == definition_digest(tool)} if not catalog["stale"] else {}
        return {**result, "asset_version": asset["version"], "available": permitted,
                "effective": list(permitted) if result["mode"] == "connection" else
                [name for name, digest in permitted.items() if result["tools"].get(name) == digest]}

    def save(self, scope, bot_id, asset_id, *, expected_generation, expected_version, mode, tools):
        if (mode not in {"connection", "selected"} or not isinstance(tools, dict) or len(tools) > 512
                or mode == "connection" and tools or any(not isinstance(name, str) or not 1 <= len(name) <= 256
                    or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest) for name, digest in tools.items())):
            raise ValueError("智能体工具范围无效")
        with self.store.connection(write=True) as connection:
            asset = self._bound(connection, scope, bot_id, asset_id)
            previous = self._selection(connection, scope, bot_id, asset_id)
            if asset["version"] != expected_version or previous["generation"] != expected_generation:
                raise ExtensionConflict("连接或智能体工具范围已变更，请重新载入")
            # One write transaction pins both the reviewed directory and policies.
            catalog = self.store.get_catalog(scope, asset_id, connection=connection)
            definitions = {tool["name"]: definition_digest(tool) for tool in (catalog["catalog"] or {}).get("tools", [])}
            rows = connection.execute(
                "SELECT tool_name,schema_digest,enabled FROM extension_tool_policies WHERE issuer=? AND tenant_id=? AND owner_subject=? AND asset_id=?",
                (*scope_values(scope), asset_id),
            ).fetchall()
            allowed = {row["tool_name"]: row["schema_digest"] for row in rows if row["enabled"]}
            if tools and (catalog["stale"] or any(definitions.get(name) != digest or allowed.get(name) != digest for name, digest in tools.items())):
                raise ExtensionConflict("只能选择此连接已审核许可且定义未变化的工具")
            if mode != previous["mode"] or tools != previous["tools"]:
                connection.execute(
                    "INSERT INTO extension_bot_tool_scopes VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(issuer,tenant_id,owner_subject,bot_id,asset_id) "
                    "DO UPDATE SET generation=excluded.generation,tools_json=excluded.tools_json,updated_at=excluded.updated_at",
                    (*scope_values(scope), bot_id, asset_id, expected_generation + 1,
                     encode(tools) if mode == "selected" else None, time.time()),
                )
                self.store._audit(connection, scope, asset_id, "bot.tools")
        return self.get(scope, bot_id, asset_id)

    def filter_map(self, scope, bot_id, asset_id) -> dict[str, str] | None:
        """Return selected {tool_name: digest} map when narrowed, or None for connection default."""
        with self.store.connection() as connection:
            self._bound(connection, scope, bot_id, asset_id)
            selected = self._selection(connection, scope, bot_id, asset_id)
            return selected["tools"] if selected["mode"] == "selected" else None

    def check(self, scope, bot_id, asset_id, name, digest):
        with self.store.connection() as connection:
            self._bound(connection, scope, bot_id, asset_id)
            selected = self._selection(connection, scope, bot_id, asset_id)
        if selected["mode"] == "selected" and selected["tools"].get(name) != digest:
            raise ExtensionPermissionError("此工具不在当前智能体允许的工具范围内")


def permitted_tools(store, scope, bot_id: str, asset_id: str, catalog_snapshot: dict) -> list[dict]:
    """Return enabled, schema-pinned tools allowed for this bot without N+1 queries."""
    if catalog_snapshot.get("stale") or not catalog_snapshot.get("catalog"):
        return []
    tools = catalog_snapshot["catalog"].get("tools", [])
    if not tools:
        return []
    policies = store.tool_policies(scope, asset_id)
    try:
        selected_map = BotToolScopes(store).filter_map(scope, bot_id, asset_id)
    except ExtensionPermissionError:
        return []
    result = []
    for tool in tools:
        policy = policies.get(tool["name"])
        if not policy or not policy["enabled"]:
            continue
        digest = definition_digest(tool)
        if policy["schema_digest"] != digest:
            continue
        if selected_map is not None and selected_map.get(tool["name"]) != digest:
            continue
        result.append(tool)
    return result
