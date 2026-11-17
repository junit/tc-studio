"""One-time storage migrations for ADR-0004; no runtime aliases live here."""

from __future__ import annotations

import hashlib
import json
import time


OLD_CAPABILITIES = {
    "cloud", "live_urls", "prompt", "memory", "skills", "extensions", "delegation",
    "files", "pdf", "charts", "knowledge", "bot_creation", "web_read",
}


def migrate_policy(value: dict) -> dict:
    from core.agent.web_policy import WebReadPolicy
    from core.network_rules import WebsiteRules

    if not isinstance(value, dict) or type(value.get("schema_version")) is not int:
        raise ValueError("能力策略迁移失败：策略格式无效")
    version = value["schema_version"]
    if version == 4:
        return value
    if version not in {1, 2, 3}:
        raise ValueError("能力策略迁移失败：未知策略版本")
    fields = {"schema_version", "disabled_ids"}
    if version >= 2:
        fields.update({"enabled_ids", "web_read"})
    if version >= 3:
        fields.add("extension_network")
    if set(value) != fields:
        raise ValueError("能力策略迁移失败：策略字段无效")
    selections = []
    for name in ("disabled_ids", "enabled_ids"):
        items = value.get(name, [])
        if (not isinstance(items, list) or len(items) > 128
                or any(type(item) is not str for item in items)
                or len(set(items)) != len(items) or set(items) - OLD_CAPABILITIES):
            raise ValueError("能力策略迁移失败：能力标识无效")
        selections.append(set(items))
    disabled, enabled = selections
    if disabled & enabled:
        raise ValueError("能力策略迁移失败：授权冲突")
    mapped_disabled = disabled - {"skills", "extensions"}
    mapped_enabled = enabled - {"skills", "extensions"}
    for source, destination in ((disabled, mapped_disabled), (enabled, mapped_enabled)):
        if "skills" in source:
            destination.add("script_skills")
        if "extensions" in source:
            destination.update({"skill_packages", "mcp"})
    # Both old capabilities were default-on. Either deny must keep scripts off.
    if disabled & {"skills", "extensions"}:
        mapped_disabled.add("skill_package_scripts")
    web = WebReadPolicy.model_validate(value.get("web_read", {}))
    network = WebsiteRules.model_validate(value.get("extension_network", {"mode": "all_public"}))
    if "web_read" in enabled and not web.configured():
        raise ValueError("能力策略迁移失败：缺少网页批准范围")
    return {"schema_version": 4, "disabled_ids": sorted(mapped_disabled),
            "enabled_ids": sorted(mapped_enabled), "web_read": web.model_dump(mode="json"),
            "extension_network": network.model_dump(mode="json")}


def migrate_script_storage(connection) -> None:
    """Run under a writer transaction and preserve source hashes/revisions.

    A pre-cutover build started after the rename recreates its tables empty;
    those hold no facts and are dropped. Legacy rows next to a current table
    are ambiguous, so the upgrade stops instead of choosing one copy.
    """
    for old, new in (("bot_skills", "bot_script_skills"), ("bot_skill_versions", "bot_script_skill_versions")):
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if old in tables:
            if new in tables:
                if connection.execute(f"SELECT 1 FROM {old} LIMIT 1").fetchone() is not None:
                    raise ValueError("技能迁移发现新旧事实表并存，请恢复成对备份后重新升级")
                connection.execute(f"DROP TABLE {old}")
                continue
            connection.execute(f"ALTER TABLE {old} RENAME TO {new}")
    # RENAME keeps the old index name; the schema creates idx_bot_script_skills_scope.
    connection.execute("DROP INDEX IF EXISTS idx_bot_skills_scope")


def migrate_script_contracts(connection) -> None:
    from core.network_rules import CAPABILITY_POLICY_KEY

    connection.execute("BEGIN IMMEDIATE")
    try:
        connection.execute("CREATE TABLE IF NOT EXISTS skill_form_migrations (name TEXT PRIMARY KEY, applied_at REAL NOT NULL)")
        if connection.execute("SELECT 1 FROM skill_form_migrations WHERE name='script-contracts-v4'").fetchone():
            connection.commit()
            return
        for row in connection.execute("SELECT rowid,value_json FROM app_settings WHERE setting_key=?", (CAPABILITY_POLICY_KEY,)).fetchall():
            value = json.loads(row["value_json"])
            migrated = migrate_policy(value)
            if migrated != value:
                connection.execute("UPDATE app_settings SET value_json=?,version=version+1,updated_at=? WHERE rowid=?",
                                   (json.dumps(migrated, ensure_ascii=False), time.time(), row["rowid"]))
        for table in ("bot_script_skills", "bot_script_skill_versions"):
            for row in connection.execute(f"SELECT rowid,definition_json FROM {table}").fetchall():
                definition = json.loads(row["definition_json"])
                if definition.get("schema_format", "legacy-description") == "legacy-description":
                    definition["schema_format"] = "description-map"
                    connection.execute(f"UPDATE {table} SET definition_json=? WHERE rowid=?",
                                       (json.dumps(definition, ensure_ascii=False), row["rowid"]))
        connection.execute("INSERT INTO skill_form_migrations VALUES('script-contracts-v4',?)", (time.time(),))
        connection.commit()
    except BaseException:
        connection.rollback()
        raise


def migrate_validation_targets(connection) -> None:
    """Keep prior evidence readable, without claiming it matches the new runner."""
    def digest(value):
        return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                        separators=(",", ":"), allow_nan=False).encode()).hexdigest()

    connection.execute("BEGIN IMMEDIATE")
    try:
        if connection.execute("SELECT 1 FROM extension_storage_meta WHERE key='skill-form-validation-v4'").fetchone():
            connection.commit()
            return
        rows = connection.execute("SELECT id,state,payload_json FROM extension_jobs WHERE operation='validation'").fetchall()
        for row in rows:
            payload = json.loads(row["payload_json"])
            target = payload.get("target", {})
            previous = target.get("kind")
            if previous not in {"legacy", "package"}:
                continue
            payload["prior_target"] = dict(target)
            target["kind"] = "script_skill" if previous == "legacy" else "skill_package"
            payload["resource_key"] = digest([target["kind"], target["bot_id"], target["name"]]
                                             if previous == "legacy" else [target["kind"], target["asset_id"]])
            payload["naming_migration"] = True
            connection.execute("UPDATE extension_jobs SET payload_json=?,state=CASE WHEN state IN ('queued','running','reconnecting') "
                               "THEN 'failed' ELSE state END,error_code=CASE WHEN state IN ('queued','running','reconnecting') "
                               "THEN 'contract_migrated' ELSE error_code END WHERE id=?",
                               (json.dumps(payload, ensure_ascii=False), row["id"]))
        connection.execute("INSERT INTO extension_storage_meta(key,value) VALUES('skill-form-validation-v4','applied')")
        connection.commit()
    except BaseException:
        connection.rollback()
        raise
