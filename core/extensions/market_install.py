"""Discovery installation state and approved runtime matching, scoped to a user.

No publisher command, argument, image, environment value or URL is executed here.
The publication manifests and actual personal connections are authoritative;
display names and shared assets never establish an installed state.
"""

import os
import shutil

from .config import McpConfig
from .stdio import StdioTemplate
from .store import ExtensionConflict, ExtensionNotFound, scope_values


def skill_states(extensions, scope):
    result = {}
    with extensions.store.connection() as connection:
        rows = connection.execute(
            "SELECT a.id,a.enabled,v.id AS version_id,"
            "json_extract(v.manifest_json,'$.source.repository') AS repository,"
            "json_extract(v.manifest_json,'$.source.subdirectory') AS subdirectory,"
            "json_extract(v.manifest_json,'$.name') AS skill_name,"
            "i.version_id AS installed_version,i.enabled AS install_enabled "
            "FROM extension_assets a JOIN extension_versions v ON v.asset_id=a.id "
            "LEFT JOIN extension_installs i ON i.asset_id=a.id AND i.issuer=a.issuer "
            "AND i.tenant_id=a.tenant_id AND i.owner_subject=a.owner_subject "
            "WHERE a.issuer=? AND a.tenant_id=? AND a.owner_subject=? "
            "AND a.visibility='personal' AND a.kind='skill_package' AND a.deleted=0 "
            "AND json_extract(v.manifest_json,'$.source.type')='github' "
            "AND json_extract(v.manifest_json,'$.source.import_channel')='market' "
            "ORDER BY v.created_at DESC,v.id DESC", scope_values(scope),
        ).fetchall()
    for row in rows:
        if not isinstance(row["repository"], str) or not isinstance(row["subdirectory"], str):
            continue
        # The manifest name also identifies a root-level skill, whose source
        # has no directory basename. Keep old market versions recognizable.
        key = (row["repository"].casefold(), row["skill_name"] or row["subdirectory"].rsplit("/", 1)[-1])
        installed = row["installed_version"] == row["version_id"]
        state = "disabled" if not row["enabled"] else "installed" if installed and row["install_enabled"] else "changed" if row["installed_version"] else "available"
        # Prefer the actual installed version to a later, merely imported one.
        if key not in result or installed:
            result[key] = {"asset_id": row["id"], "version_id": row["version_id"], "state": state}
    return result


def skill_state(extensions, scope, candidate):
    return skill_states(extensions, scope).get((candidate.repository.casefold(), candidate.skill))


def install_known_skill(extensions, scope, state):
    asset = extensions.store.get_asset(scope, state["asset_id"])
    if not asset["enabled"]:
        raise ExtensionConflict("此技能已停用，请在我的技能中管理")
    try:
        installed = extensions.store.get_install(scope, asset["id"])
    except ExtensionNotFound:
        installed = None
    if installed:
        if installed["version_id"] != state["version_id"] or not installed["enabled"]:
            raise ExtensionConflict("已安装的版本已变更或停用，请在我的技能中管理；本次未覆盖")
    else:
        extensions.install(scope, asset["id"], state["version_id"], expected_generation=0)
    return {"asset": extensions.public_asset(scope, extensions.store.get_asset(scope, asset["id"])), "state": "installed"}


def stdio_deployment_error():
    if os.getenv("TC_STUDIO_EXTENSION_DOCKER_ENABLED", "").lower() != "true":
        return "部署尚未启用 MCP 本机容器，请管理员启用后再添加。"
    if not shutil.which("docker"):
        return "服务器缺少 Docker 客户端，请管理员完成本机运行环境配置。"
    return ""


def decorate_mcp(extensions, scope, item, *, can_admin=False, assets=None):
    assets = assets if assets is not None else extensions.store.list_assets(scope)
    templates = []
    for asset in assets:
        if asset["kind"] == "stdio_template" and asset["visibility"] == "shared" and asset["enabled"]:
            try:
                templates.append((asset, StdioTemplate.model_validate(asset["config"])))
            except ValueError:
                continue
    for option in item["options"]:
        # Routes deliberately recheck this same publisher item after acquiring
        # the target lock. Never carry an earlier local snapshot into that check.
        for field in ("asset_id", "asset_enabled", "asset_stale", "automatic_build", "installation", "reason", "can_prepare", "needs_credentials"):
            option.pop(field, None)
        option["available"] = True
        if option["transport"] == "stdio":
            # Stdio config is derived solely from the current approved template;
            # remote config, in contrast, belongs to the resolved Registry item.
            option.pop("config", None)
            matches = [(asset, config) for asset, config in templates
                       if config.market_package and config.market_package.model_dump() == option["package"]]
            if matches:
                asset, config = matches[0]
                option["config"] = {"transport": "stdio", "url": "", "mode": "auto", "auth_type": "none",
                                    "stdio_template_id": asset["id"], "stdio_template_version": asset["version"]}
                option["needs_credentials"] = bool(config.secret_env_names)
            reason = stdio_deployment_error() or ("此包尚未准备本机运行环境，请管理员准备一次后再添加。" if not matches else "")
            if not matches and option.get("build_spec"):
                from .build_specs import available
                from .builds import PackageBuilds
                if available() and not stdio_deployment_error():
                    reason = ""
                    option["automatic_build"] = True
                    option["needs_credentials"] = bool(option["build_spec"].get("secret_env_names"))
                    option["installation"] = PackageBuilds(extensions.store).lookup(scope, option["build_spec"])
                    if option["installation"] and option["installation"]["state"] == "installed":
                        option["asset_id"] = option["installation"]["asset_id"]
                        installed = next((value for value in assets if value["id"] == option["asset_id"]), None)
                        option["asset_enabled"] = installed["enabled"] if installed else False
            elif not matches and option.get("build_reason"):
                reason = stdio_deployment_error() or option["build_reason"]
            if reason:
                option.update(available=False, reason=reason, can_prepare=can_admin and not matches)
        config = option.get("config")
        if config:
            option["needs_credentials"] = option.get("needs_credentials", config["auth_type"] != "none")
            # Include transport-specific identity, not only the name/URL. A
            # manually configured connection may satisfy the same safe option.
            checked = McpConfig.model_validate({**config, "description": item["description"]}).model_dump(mode="json")
            for asset in assets:
                if asset["kind"] != "mcp" or asset["visibility"] != "personal" or asset["owner_subject"] != scope.subject:
                    continue
                try:
                    existing = McpConfig.model_validate(asset["config"]).model_dump(mode="json")
                except ValueError:
                    continue
                keys = {"transport", "stdio_template_id"} if config["transport"] == "stdio" else {"transport", "url"}
                if all(existing[key] == checked[key] for key in keys):
                    option["asset_id"] = asset["id"]
                    option["asset_enabled"] = asset["enabled"]
                    option["asset_stale"] = config["transport"] == "stdio" and existing["stdio_template_version"] != checked["stdio_template_version"]
                    break
    item["can_prepare"] = can_admin
    return item


def add_mcp(extensions, scope, item, option_id):
    option = next(value for value in item["options"] if value["id"] == option_id)
    if option.get("asset_id"):
        asset = extensions.store.get_asset(scope, option["asset_id"])
        if option.get("asset_stale"):
            if not option["available"]:
                raise ValueError(option["reason"])
            # An explicit update advances only the approved runtime reference;
            # personal auth, permissions and credentials remain user-owned.
            updated = extensions.save_mcp(scope, asset_id=asset["id"], name=asset["name"], enabled=asset["enabled"],
                                          expected_version=asset["version"],
                                          config={**asset["config"], "stdio_template_version": option["config"]["stdio_template_version"]})
            return {"asset": updated, "state": "added"}
        return {"asset": extensions.public_asset(scope, asset), "state": "added"}
    if not option["available"]:
        raise ValueError(option["reason"])
    if not option.get("config"):
        # The API queues automatic builds separately. A template/installation
        # disappearing between its two checks must produce a retryable conflict,
        # never a KeyError or an unapproved personal connection.
        raise ExtensionConflict("运行环境尚未准备完成，请通过自动安装流程重新添加")
    # Different publishers often use the same title. Keep both connections with
    # a small suffix; never overwrite or force the user through a naming form.
    base = " ".join(item["title"].split())[:128] or item["name"][:128]
    for _ in range(4):
        used = {asset["name"] for asset in extensions.store.list_assets(scope, "mcp") if asset["visibility"] == "personal"}
        name, counter = base, 2
        while name in used:
            suffix = f" {counter}"
            name, counter = base[:128 - len(suffix)] + suffix, counter + 1
        try:
            saved = extensions.save_mcp(scope, name=name, config={**option["config"], "description": item["description"]})
            return {"asset": saved, "state": "added"}
        except ExtensionConflict:
            # Only retry a local name collision; never replay network calls,
            # template changes, credentials or an existing connection update.
            if not any(asset["visibility"] == "personal" and asset["name"] == name
                       for asset in extensions.store.list_assets(scope, "mcp")):
                raise
    raise ExtensionConflict("连接名称正被其他操作使用，请重试添加")
