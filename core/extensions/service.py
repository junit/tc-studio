"""Product operations over extension facts, immutable blobs and protocol adapters."""

from __future__ import annotations

from contextlib import suppress
import sqlite3
import time
from pathlib import Path
from typing import Any

from core.runtime_context import AuthScope
from .bundles import BundleStore, inspect_zip
from .config import McpConfig, PERSONAL_CLIENT_FIELDS
from .mcp_runtime import McpRuntime
from .package_accounting import PackageAccounting
from .secrets import SecretConfigurationError, SecretVault
from .store import ExtensionConflict, ExtensionNotFound, ExtensionPermissionError, ExtensionStore


class ExtensionService:
    def __init__(self, store: ExtensionStore, blobs: BundleStore, vault: SecretVault | None = None):
        self.store, self.blobs, self.vault = store, blobs, vault
        self.package_accounting = PackageAccounting(store, blobs)
        self.mcp = McpRuntime(store, vault)

    @classmethod
    def for_manager(cls, manager):
        store = ExtensionStore(manager.metadata_store.path)
        try:
            vault = SecretVault(store)
        except SecretConfigurationError:
            vault = None
        result = cls(store, BundleStore(Path(store.path).parent / "extension-blobs"), vault)
        from .sampling import ConfiguredSampler
        result.mcp.sampler_factory = lambda: ConfiguredSampler(manager.get_llm_config)
        return result

    def public_assets(self, scope: AuthScope) -> list[dict[str, Any]]:
        assets = self.store.list_assets(scope)
        with self.store.connection() as connection:
            connection.execute("BEGIN")
            return [self.public_asset(scope, asset, connection=connection) for asset in assets]

    def public_asset(self, scope: AuthScope, asset: dict[str, Any], *, connection=None) -> dict[str, Any]:
        value = {key: data for key, data in asset.items() if key not in {"issuer", "tenant_id", "owner_subject"}}
        value["owned"] = asset["visibility"] == "personal" and asset["owner_subject"] == scope.subject
        value["credentials"] = SecretVault.metadata(self.store, scope, asset["id"], connection=connection)
        if asset["kind"] == "mcp":
            snapshot = self.store.get_catalog(scope, asset["id"], connection=connection)
            value["catalog"] = {"stale": snapshot["stale"], "synced_at": snapshot["synced_at"], "tool_count": len((snapshot["catalog"] or {}).get("tools", []))}
            if asset["config"].get("build_artifact_id"):
                from .stdio import resolve_stdio
                runtime = resolve_stdio(self.store, scope, artifact_id=asset["config"]["build_artifact_id"])
                value["runtime_environment"] = runtime.secret_env_names
                from .builds import PackageBuilds
                value["runtime_package"] = PackageBuilds(self.store).public_package(scope, asset["config"]["build_artifact_id"])
        if asset["kind"] == "skill_package":
            try:
                value["install"] = self.store.get_install(scope, asset["id"], connection=connection)
                value["install"].pop("blob_uri", None)
                value["install"].pop("issuer", None)
                value["install"].pop("tenant_id", None)
                value["install"].pop("owner_subject", None)
            except ExtensionNotFound:
                value["install"] = None
        return value

    def save_mcp(self, scope: AuthScope, *, name: str, config: dict[str, Any], visibility: str = "personal", enabled: bool = True,
                 asset_id: str | None = None, expected_version: int | None = None, admin: bool = False) -> dict[str, Any]:
        if not isinstance(name, str) or not name.strip() or len(name.strip()) > 128 or any(ord(char) < 32 for char in name):
            raise ValueError("扩展名称必须为 1–128 个可见字符")
        checked = McpConfig.model_validate(config).model_dump(mode="json")
        if visibility == "shared" and (checked["roots_enabled"] or checked["roots"] or checked["sampling_enabled"]):
            raise ValueError("工作区与模型权限只能由个人连接自行启用")
        if checked["template_id"]:
            template = self.store.get_asset(scope, checked["template_id"])
            if visibility != "personal" or template["kind"] != "mcp" or template["visibility"] != "shared" or not template["enabled"]:
                raise ValueError("个人连接引用的共享模板不可用")
            if checked["template_version"] != template["version"]:
                raise ExtensionConflict("共享模板已变更，请重新创建个人连接")
            original = McpConfig.model_validate(template["config"]).model_dump(mode="json")
            if any(checked[key] != value for key, value in original.items() if key not in {"template_id", "template_version"} | PERSONAL_CLIENT_FIELDS):
                raise ValueError("模板连接的定义由管理员管理；修改定义请另建独立个人连接")
        elif checked["template_version"]:
            raise ValueError("模板版本必须与模板 ID 一起使用")
        if checked["build_artifact_id"]:
            if visibility != "personal":
                raise ValueError("自动构建产物只能用于个人连接")
            from .stdio import resolve_stdio
            resolve_stdio(self.store, scope, artifact_id=checked["build_artifact_id"])
        elif checked["transport"] == "stdio":
            template = self.store.get_asset(scope, checked["stdio_template_id"])
            if template["kind"] != "stdio_template" or not template["enabled"]:
                raise ValueError("stdio 模板不可用")
            if checked["stdio_template_version"] not in {0, template["version"]}:
                raise ExtensionConflict("stdio 模板已变更，请重新选择执行模板")
            checked["stdio_template_version"] = template["version"]
        if not asset_id:
            # save_asset validates all references again under its INSERT lock.
            saved = self.store.save_asset(scope, kind="mcp", name=name, config=checked, visibility=visibility,
                                          enabled=enabled, admin=admin, expected_version=expected_version)
            return self.public_asset(scope, saved)
        previous = self.store.get_asset(scope, asset_id) if asset_id else None
        credential_fields = (
            "url", "transport", "auth_type", "client_id", "client_metadata_url", "scopes", "token_endpoint_auth_method", "stdio_template_id", "build_artifact_id",
            "oauth_issuer", "jwt_algorithm", "jwt_key_id", "idp_issuer", "idp_client_id", "idp_token_auth_method", "subject_token_type",
            "secret_header_names", "api_key_header", "stdio_template_version",
        )
        # Update + secret invalidation is one database transaction. No request
        # may send old tokens to a newly configured URL between these steps.
        with self.store.connection(write=True) as connection:
            self.store.check_mcp_references(connection, scope, checked, visibility)
            if previous:
                current = self.store._get(connection, scope, asset_id)
                self.store._editable(scope, current, admin)
                if current["version"] != expected_version or current["kind"] != "mcp" or current["visibility"] != visibility:
                    raise ExtensionConflict("连接配置已变更")
                current_config = McpConfig.model_validate(current["config"]).model_dump(mode="json")
                changed = any(current_config.get(key) != checked.get(key) for key in credential_fields)
                from .store import encode
                try:
                    connection.execute(
                        "UPDATE extension_assets SET name=?,config_json=?,enabled=?,version=version+1,updated_at=? WHERE id=?",
                        (name.strip(), encode(checked), int(enabled), time.time(), asset_id),
                    )
                except sqlite3.IntegrityError:
                    raise ExtensionConflict("当前作用域已有同名扩展") from None
                if changed:
                    connection.execute("DELETE FROM extension_secrets WHERE asset_id=?", (asset_id,))
                    connection.execute("DELETE FROM extension_oauth_states WHERE asset_id=?", (asset_id,))
                    connection.execute("UPDATE extension_assets SET credential_version=? WHERE id=?", (current["credential_version"] + 1, asset_id))
                self.store._audit(connection, scope, asset_id, "save")
                saved = self.store._get(connection, scope, asset_id)
            else:
                saved = None
        return self.public_asset(scope, saved)

    def clone_mcp(self, scope: AuthScope, asset_id: str, *, name: str) -> dict[str, Any]:
        template = self.store.get_asset(scope, asset_id)
        if template["kind"] != "mcp" or template["visibility"] != "shared" or not template["enabled"]:
            raise ValueError("只能从启用的共享连接模板创建个人连接")
        return self.save_mcp(scope, name=name, config={**template["config"], "template_id": asset_id, "template_version": template["version"]})

    def import_skill_package(self, scope: AuthScope, data: bytes, *, asset_id: str | None = None, expected_version: int | None = None,
                     visibility: str = "personal", admin: bool = False, provenance: dict[str, Any] | None = None) -> dict[str, Any]:
        manifest, files = inspect_zip(data)
        return self._import_inspected(scope, manifest, files, asset_id=asset_id, expected_version=expected_version,
                                      visibility=visibility, admin=admin, provenance=provenance)

    def import_files(self, scope: AuthScope, entries: list[tuple[str, bytes]], *, asset_id: str | None = None,
                     expected_version: int | None = None, visibility: str = "personal", admin: bool = False) -> dict[str, Any]:
        from .bundles import inspect_files
        manifest, files = inspect_files(entries)
        return self._import_inspected(scope, manifest, files, asset_id=asset_id, expected_version=expected_version,
                                      visibility=visibility, admin=admin,
                                      provenance={"type": "files", "license": manifest["frontmatter"].get("license")})

    def _import_inspected(self, scope: AuthScope, manifest: dict, files: dict[str, bytes], *,
                          asset_id: str | None, expected_version: int | None, visibility: str,
                          admin: bool, provenance: dict[str, Any] | None) -> dict[str, Any]:
        manifest["source"] = provenance or {"type": "upload", "license": manifest["frontmatter"].get("license")}
        if asset_id is None and expected_version not in {None, 0}:
            raise ExtensionConflict("新扩展不能指定已有版本")
        with self.blobs.locked():
            created = asset_id is None
            if asset_id:
                saved = self.store.get_asset(scope, asset_id)
                self.store._editable(scope, saved, admin)
                if saved["kind"] != "skill_package":
                    raise ValueError("只能向技能导入新版本")
                if saved["name"] != manifest["name"]:
                    raise ValueError("更新包的技能名称必须与已登记技能一致")
                if expected_version != saved["version"]:
                    raise ExtensionConflict("升级技能必须提供当前版本")
            else:
                saved = self.store.save_asset(scope, kind="skill_package", name=manifest["name"], config={"description": manifest["description"]}, visibility=visibility, admin=admin)
                asset_id, expected_version = saved["id"], saved["version"]
            digest = self.blobs.fingerprint(files)
            job, lease = None, None
            try:
                self.package_accounting.reserve((saved["issuer"], saved["tenant_id"], saved["owner_subject"]), digest,
                                                sum(len(value) for value in files.values()))
                if self.blobs.publish(files) != digest:
                    raise ValueError("技能包发布摘要不一致")
                job = self.store.create_job(scope, "import", {"digest": digest, "manifest": manifest, "expected_version": expected_version}, asset_id=asset_id)
                lease = self.store.claim_job(scope, job["id"])
                if not lease:
                    raise ExtensionConflict("导入任务已被另一进程认领")
                version = self.store.publish_version(scope, asset_id, digest=digest, manifest=manifest, blob_uri=f"sha256:{digest}", expected_version=expected_version, admin=admin, job=(job["id"], lease))
                self.store.finish_job(scope, job["id"], lease, result={"asset_id": asset_id, "version_id": version["id"], "digest": digest})
                return {"asset": self.public_asset(scope, self.store.get_asset(scope, asset_id)),
                        "version": {key: value for key, value in version.items() if key != "blob_uri"}, "job_id": job["id"], "state": "inspected"}
            except BaseException:
                if job and lease:
                    with suppress(Exception):
                        self.store.finish_job(scope, job["id"], lease, error_code="import_failed")
                if created:
                    # The file publication and SQL facts cannot share a commit.
                    # Compensate every failure before the first version exists,
                    # preserving any version that actually committed. Physical
                    # orphan blobs remain protected by the normal GC grace.
                    with suppress(Exception):
                        with self.store.connection(write=True, accounting_only=True) as connection:
                            unpublished = connection.execute(
                                "SELECT 1 FROM extension_assets WHERE id=? AND version=1 "
                                "AND NOT EXISTS(SELECT 1 FROM extension_versions WHERE asset_id=?)",
                                (asset_id, asset_id),
                            ).fetchone()
                            if unpublished:
                                connection.execute("DELETE FROM extension_jobs WHERE asset_id=?", (asset_id,))
                                connection.execute("DELETE FROM extension_assets WHERE id=?", (asset_id,))
                with suppress(Exception):
                    self.package_accounting.release_unpublished((saved["issuer"], saved["tenant_id"], saved["owner_subject"]), digest)
                raise

    def recover_import(self, scope: AuthScope, job_id: str, *, admin: bool = False) -> dict[str, Any]:
        job = self.store.get_job(scope, job_id)
        if job["state"] in {"succeeded", "cancelled", "failed"}:
            return job
        if job["operation"] != "import":
            raise ValueError("此任务不能通过技能导入恢复")
        with self.blobs.locked():
            lease = self.store.claim_job(scope, job_id)
            if not lease:
                raise ExtensionConflict("导入任务仍由另一进程处理，请稍后重新载入")
            try:
                payload = job["payload"]
                recovered_files = {}
                for path in payload["manifest"]["files"]:
                    recovered_files[path] = self.blobs.read(payload["digest"], payload["manifest"], path)
                if self.blobs.fingerprint(recovered_files) != payload["digest"]:
                    raise ValueError("可恢复技能包摘要不一致")
                asset = self.store.get_asset(scope, job["asset_id"])
                # Only a receipt committed by this exact job can resume an
                # already published version without applying the current CAS
                # and source fence. A matching historical digest is not proof.
                version = self.store.publish_version(scope, asset["id"], digest=payload["digest"], manifest=payload["manifest"],
                                                     blob_uri="sha256:" + payload["digest"], expected_version=payload["expected_version"], admin=admin, job=(job_id, lease))
                self.store.finish_job(scope, job_id, lease, result={"asset_id": asset["id"], "version_id": version["id"], "digest": payload["digest"]})
            except Exception:
                self.store.finish_job(scope, job_id, lease, error_code="recovery_failed")
                raise
        return self.store.get_job(scope, job_id)

    def create_skill_package(self, scope: AuthScope, skill_markdown: str, *, visibility: str = "personal",
                             admin: bool = False, files: list[tuple[str, bytes]] | None = None) -> dict[str, Any]:
        return self.import_files(scope, [("SKILL.md", skill_markdown.encode()), *(files or [])],
                                 visibility=visibility, admin=admin)

    def edit_skill_package(self, scope: AuthScope, asset_id: str, skill_markdown: str, *, expected_version: int,
                           admin: bool = False) -> dict[str, Any]:
        """Publish Markdown while retaining every other file from the current version."""
        asset = self.store.get_asset(scope, asset_id)
        self.store._editable(scope, asset, admin)
        if asset["version"] != expected_version:
            raise ExtensionConflict("技能包已改版，请重新载入后编辑")
        versions = self.store.list_versions(scope, asset_id)
        if not versions:
            raise ExtensionNotFound("技能包版本不存在")
        current = versions[0]
        files = [(path, self.blobs.read(current["digest"], current["manifest"], path))
                 for path in current["manifest"]["files"] if path != "SKILL.md"]
        return self.import_files(scope, [("SKILL.md", skill_markdown.encode()), *files], asset_id=asset_id,
                                 expected_version=expected_version, visibility=asset["visibility"], admin=admin)

    def share_skill_package(self, scope: AuthScope, asset_id: str, *, name: str, expected_version: int,
                            admin: bool = False) -> dict[str, Any]:
        """Explicit shared copy; never change a personal asset's ownership or visibility."""
        if not admin:
            raise ExtensionPermissionError("仅管理员可发布共享技能包")
        asset = self.store.get_asset(scope, asset_id)
        if asset["kind"] != "skill_package" or asset["version"] != expected_version:
            raise ExtensionConflict("技能包已改版，请重新载入")
        versions = self.store.list_versions(scope, asset_id)
        if not versions:
            raise ExtensionNotFound("技能包版本不存在")
        current = versions[0]
        files = {path: self.blobs.read(current["digest"], current["manifest"], path)
                 for path in current["manifest"]["files"]}
        from .bundles import rename_skill_markdown
        markdown = rename_skill_markdown(files.pop("SKILL.md").decode("utf-8-sig"), name)
        return self.create_skill_package(scope, markdown, files=list(files.items()), visibility="shared", admin=True)

    def install(self, scope: AuthScope, asset_id: str, version_id: str, *, expected_generation: int, enabled: bool = True):
        version = next((item for item in self.store.list_versions(scope, asset_id) if item["id"] == version_id), None)
        if version is None:
            raise ExtensionNotFound("技能版本不存在")
        # Check the actual blob before publishing the install pointer.
        for path in version["manifest"]["files"]:
            self.blobs.read(version["digest"], version["manifest"], path)
        return self.store.install_version(scope, asset_id, version_id, expected_generation=expected_generation, enabled=enabled)

    def read_skill_package(self, scope: AuthScope, asset_id: str, path: str = "SKILL.md", *, version_id: str | None = None) -> dict[str, Any]:
        install = self.store.get_install(scope, asset_id)
        if not install["enabled"]:
            raise ExtensionPermissionError("此技能已停用")
        if version_id and version_id != install["version_id"]:
            # A run pins a version. Ordinary upgrades do not silently replace it.
            version = next((item for item in self.store.list_versions(scope, asset_id) if item["id"] == version_id), None)
            if not version:
                raise ExtensionNotFound("任务固定的技能版本不可用")
        else:
            version = install
        content = self.blobs.read(version["digest"], version["manifest"], path, limit=256 * 1024)
        try:
            text = content.decode("utf-8-sig")
        except UnicodeError:
            raise ValueError("此资源是二进制文件，请使用下载入口") from None
        return {
            "asset_id": asset_id,
            "version_id": version_id or install["version_id"],
            "path": path,
            "text": text,
            "files": sorted(version["manifest"].get("files", {})),
            "untrusted_content": True,
        }

    def skill_package_version(self, scope: AuthScope, asset_id: str, version_id: str) -> dict[str, Any]:
        """Inspect an accessible package without changing the personal install pointer."""
        asset = self.store.get_asset(scope, asset_id)
        if asset["kind"] != "skill_package":
            raise ExtensionNotFound("技能不存在")
        version = next((item for item in self.store.list_versions(scope, asset_id) if item["id"] == version_id), None)
        if version is None:
            raise ExtensionNotFound("技能版本不存在")
        return version

    def preview_skill_package_resource(self, scope: AuthScope, asset_id: str, version_id: str, path: str) -> dict[str, Any]:
        from .bundles import safe_path

        version = self.skill_package_version(scope, asset_id, version_id)
        path = safe_path(path)
        entry = version["manifest"]["files"].get(path)
        if entry is None:
            raise ExtensionNotFound("技能资源不存在")
        result = {"asset_id": asset_id, "version_id": version_id, "path": path, "size": entry["size"],
                  "untrusted_content": True, "text": None}
        # Large documents and binary assets are offered as attachments. Never
        # send active HTML/SVG or an unbounded body to the preview renderer.
        if entry["size"] > 256 * 1024:
            return {**result, "preview": "too_large"}
        content = self.blobs.read(version["digest"], version["manifest"], path, limit=256 * 1024)
        try:
            text = content.decode("utf-8-sig")
        except UnicodeError:
            return {**result, "preview": "binary"}
        if any(ord(char) < 32 and char not in "\n\r\t" for char in text):
            return {**result, "preview": "binary"}
        return {**result, "preview": "text", "text": text}
