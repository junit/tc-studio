"""Prepare and inspect a runtime before an explicit, atomic connection switch."""

import json
import time
import uuid

import anyio

from .build_specs import BuildRequest
from .builds import PackageBuilds
from .config import McpConfig
from .mcp_runtime import definition_digest
from .store import ExtensionConflict, ExtensionNotFound, ExtensionPermissionError, encode, scope_values


class RuntimeVersions:
    def __init__(self, service):
        self.service = service
        self.store = service.store
        self.builds = PackageBuilds(self.store)

    def _asset(self, connection, scope, asset_id, expected_version=None):
        asset = self.store._get(connection, scope, asset_id)
        config = McpConfig.model_validate(asset["config"])
        if (asset["kind"] != "mcp" or asset["visibility"] != "personal" or asset["owner_subject"] != scope.subject
                or config.transport != "stdio" or not config.build_artifact_id or config.template_id):
            raise ExtensionPermissionError("只有本人的独立自动构建连接支持运行版本管理")
        if not asset["enabled"] or expected_version is not None and asset["version"] != expected_version:
            raise ExtensionConflict("连接已停用或变更，请重新载入")
        return asset

    def _version(self, connection, scope, asset_id, version_id):
        row = connection.execute(
            "SELECT * FROM extension_runtime_versions WHERE id=? AND asset_id=? AND issuer=? AND tenant_id=? AND owner_subject=? AND state!='discarded'",
            (version_id, asset_id, *scope_values(scope)),
        ).fetchone()
        if row is None:
            raise ExtensionNotFound("运行版本不存在或已移除")
        return dict(row)

    def _package(self, connection, scope, artifact_id):
        self.builds.require_runtime(connection, scope, artifact_id)
        row = connection.execute(
            "SELECT b.spec_json,a.manifest_json FROM extension_build_artifacts a JOIN extension_package_builds b ON b.id=a.build_id WHERE a.id=?",
            (artifact_id,),
        ).fetchone()
        return json.loads(row["spec_json"]), json.loads(row["manifest_json"]).get("resolved_version", "")

    def list(self, scope, asset_id):
        with self.store.connection() as connection:
            asset = self._asset(connection, scope, asset_id)
            package, resolved = self._package(connection, scope, asset["config"]["build_artifact_id"])
            from .secrets import SecretVault
            credentials = SecretVault.metadata(self.store, scope, asset_id, connection=connection)
            active_names = set(package["secret_env_names"])
            versions = []
            for row in connection.execute(
                "SELECT * FROM extension_runtime_versions WHERE asset_id=? AND issuer=? AND tenant_id=? AND owner_subject=? AND state!='discarded' ORDER BY created_at DESC LIMIT 10",
                (asset_id, *scope_values(scope)),
            ):
                spec, fixed = self._package(connection, scope, row["artifact_id"])
                catalog = json.loads(row["catalog_json"]) if row["catalog_json"] else None
                versions.append({"id": row["id"], "package": spec, "resolved_version": fixed,
                                 "current": row["artifact_id"] == asset["config"]["build_artifact_id"],
                                 "state": row["state"], "created_at": row["created_at"],
                                 "credential_fields": [name for name in spec["secret_env_names"] if name not in active_names],
                                 "missing_credentials": [name for name in spec["secret_env_names"] if "env." + name not in credentials],
                                 "validated": row["validated_version"] == asset["version"] and row["validated_credentials"] == asset["credential_version"]
                                              and bool(row["validated_at"] and row["validated_at"] >= time.time() - 600),
                                 "tools": [{"name": tool["name"], "schema_digest": definition_digest(tool)} for tool in (catalog or {}).get("tools", [])]})
        return {"asset_version": asset["version"], "package": package, "resolved_version": resolved, "versions": versions}

    def credentials(self, scope, asset_id, version_id, expected_version, values):
        from .secrets import SecretConfigurationError, validate_credential_entry
        if not self.service.vault:
            raise SecretConfigurationError("请先配置扩展主密钥")
        for field, value in (values or {}).items():
            validate_credential_entry(field, value)
        with self.store.connection(write=True) as connection:
            asset = self._asset(connection, scope, asset_id, expected_version)
            version = self._version(connection, scope, asset_id, version_id)
            active, _ = self._package(connection, scope, asset["config"]["build_artifact_id"])
            candidate, _ = self._package(connection, scope, version["artifact_id"])
            allowed = {"env." + name for name in candidate["secret_env_names"] if name not in active["secret_env_names"]}
            if not values or set(values) - allowed or any(not isinstance(value, str) or not value for value in values.values()):
                raise ValueError("这里只能填写候选版本新增的环境变量；当前使用的凭据请在连接设置修改")
            # These names are unused by the active runtime. Do not invalidate a
            # working connection just to prepare a candidate's new input.
            self.service.vault.put(scope, asset_id, values, expected_version=expected_version, invalidate=False, connection=connection)
            connection.execute("UPDATE extension_runtime_versions SET validated_version=NULL,validated_at=NULL,validation_token=NULL WHERE asset_id=?", (asset_id,))
        return self.list(scope, asset_id)

    def prepare(self, scope, asset_id, request: BuildRequest, expected_version):
        with self.store.connection() as connection:
            asset = self._asset(connection, scope, asset_id, expected_version)
            runtime = self.builds.require_runtime(connection, scope, asset["config"]["build_artifact_id"])
            count = connection.execute(
                "SELECT count(*) FROM extension_runtime_versions WHERE asset_id=? AND state!='discarded'", (asset_id,),
            ).fetchone()[0]
            if count >= 8:
                raise ValueError("此连接已保留 8 个运行版本，请先移除不用的候选或历史版本")
        return self.builds.submit(scope, request, target_asset_id=asset_id, target_version=expected_version,
                                  intent_kind="candidate", runtime_network=runtime["network"])

    async def validate(self, scope, asset_id, version_id, expected_version):
        token = uuid.uuid4().hex
        with self.store.connection(write=True) as connection:
            asset = self._asset(connection, scope, asset_id, expected_version)
            version = self._version(connection, scope, asset_id, version_id)
            connection.execute("UPDATE extension_runtime_versions SET catalog_json=NULL,validated_version=NULL,validated_credentials=NULL,validated_at=NULL,validation_token=?,updated_at=? WHERE id=?",
                               (token, time.time(), version_id))
        # This discovery overrides only this operation's runtime; active calls,
        # health, catalog, secrets, policies and bindings keep their old state.
        catalog = await self.service.mcp.discover(scope, asset_id, persist=False, _candidate_artifact_id=version["artifact_id"])
        payload = encode(catalog, limit=2 * 1024 * 1024)
        def publish():
            with self.store.connection(write=True) as connection:
                current = self._asset(connection, scope, asset_id, expected_version)
                current_version = self._version(connection, scope, asset_id, version_id)
                if current["credential_version"] != asset["credential_version"] or current_version["validation_token"] != token:
                    raise ExtensionConflict("验证期间凭据已变更，请重新验证")
                connection.execute(
                    "UPDATE extension_runtime_versions SET catalog_json=?,validated_version=?,validated_credentials=?,validated_at=?,updated_at=? WHERE id=?",
                    (payload, expected_version, asset["credential_version"], time.time(), time.time(), version_id),
                )
        await anyio.to_thread.run_sync(publish)
        return self.list(scope, asset_id)

    def activate(self, scope, asset_id, version_id, expected_version):
        with self.store.connection(write=True) as connection:
            asset = self._asset(connection, scope, asset_id, expected_version)
            version = self._version(connection, scope, asset_id, version_id)
            if (version["validated_version"] != expected_version or version["validated_credentials"] != asset["credential_version"]
                    or not version["validated_at"] or version["validated_at"] < time.time() - 600 or not version["catalog_json"]):
                raise ExtensionConflict("请先使用当前连接配置重新验证此运行版本，验证有效期为 10 分钟")
            runtime = self.builds.require_runtime(connection, scope, version["artifact_id"])
            old_runtime = self.builds.require_runtime(connection, scope, asset["config"]["build_artifact_id"])
            if runtime["network"] != old_runtime["network"]:
                raise ExtensionConflict("版本切换不能更改连接的隔离网络")
            if version["artifact_id"] == asset["config"]["build_artifact_id"]:
                raise ExtensionConflict("此运行版本已在使用")
            now = time.time()
            if not connection.execute("SELECT 1 FROM extension_runtime_versions WHERE asset_id=? AND artifact_id=? AND state!='discarded'",
                                      (asset_id, asset["config"]["build_artifact_id"])).fetchone():
                if connection.execute("SELECT count(*) FROM extension_runtime_versions WHERE asset_id=? AND state!='discarded'", (asset_id,)).fetchone()[0] >= 8:
                    raise ExtensionConflict("请先移除不用的候选版本，为当前版本保留回退名额")
                connection.execute(
                    "INSERT INTO extension_runtime_versions(id,issuer,tenant_id,owner_subject,asset_id,artifact_id,source_version,state,created_at,updated_at) VALUES(?,?,?,?,?,?,?,'retained',?,?)",
                    (uuid.uuid4().hex, *scope_values(scope), asset_id, asset["config"]["build_artifact_id"], expected_version, now, now),
                )
            config = {**asset["config"], "build_artifact_id": version["artifact_id"]}
            connection.execute("UPDATE extension_assets SET config_json=?,version=version+1,updated_at=? WHERE id=?", (encode(config), now, asset_id))
            connection.execute("UPDATE extension_runtime_versions SET state='retained',updated_at=? WHERE asset_id=? AND state='active'", (now, asset_id))
            connection.execute("UPDATE extension_runtime_versions SET state='active',updated_at=? WHERE id=?", (now, version_id))
            self.store.save_catalog(scope, asset_id, json.loads(version["catalog_json"]), version=expected_version + 1,
                                    credential_version=asset["credential_version"], connection=connection)
            self.store._audit(connection, scope, asset_id, "runtime.switch")
        return self.service.public_asset(scope, self.store.get_asset(scope, asset_id))

    def discard(self, scope, asset_id, version_id, expected_version):
        with self.store.connection(write=True, accounting_only=True) as connection:
            asset = self._asset(connection, scope, asset_id, expected_version)
            version = self._version(connection, scope, asset_id, version_id)
            if version["artifact_id"] == asset["config"]["build_artifact_id"]:
                raise ExtensionConflict("不能移除当前使用的运行版本")
            connection.execute("UPDATE extension_runtime_versions SET state='discarded',catalog_json=NULL,updated_at=? WHERE id=?", (time.time(), version_id))
            still_referenced = connection.execute(
                "SELECT 1 FROM extension_assets WHERE issuer=? AND tenant_id=? AND owner_subject=? "
                "AND kind='mcp' AND deleted=0 AND id!=? AND json_extract(config_json,'$.build_artifact_id')=? LIMIT 1",
                (*scope_values(scope), asset_id, version["artifact_id"]),
            ).fetchone()
            if not still_referenced:
                connection.execute("UPDATE extension_build_intents SET state='cancelled',updated_at=? WHERE id=? AND intent_kind='candidate'", (time.time(), version_id))
            self.store._audit(connection, scope, asset_id, "runtime.discard")
