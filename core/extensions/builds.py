"""Durable, fenced builds shared by personal installation intents on one host."""

from __future__ import annotations

import json
import os
import time
import uuid

from core.runtime_context import AuthScope
from .build_specs import RECIPE_VERSION, BuildRequest, PackageBuild, available, fingerprint, profile
from .config import McpConfig
from .network import NetworkPolicy
from .store import (
    ExtensionConflict,
    ExtensionNotFound,
    ExtensionStore,
    encode,
    scope_values,
)

ACTIVE = ("preparing", "resolving", "installing", "packaging")
REPAIRS = {"template_repair", "artifact_repair"}
RUNTIME_FIELDS = ("image", "command", "secret_env_names", "network")


class BuildStateError(ValueError):
    """Host-authored build state/capacity failures safe for the worker view."""


class BuildCancelled(Exception):
    pass


class PackageBuilds:
    def __init__(self, store: ExtensionStore):
        self.store = store

    def _get(self, connection, scope, intent_id):
        row = connection.execute(
            "SELECT * FROM extension_build_intents WHERE id=? AND issuer=? AND tenant_id=? AND owner_subject=?",
            (intent_id, *scope_values(scope)),
        ).fetchone()
        if row is None:
            raise ExtensionNotFound("安装任务不存在或无权访问")
        return dict(row)

    def _public(self, connection, row):
        build = connection.execute(
            "SELECT state,error FROM extension_package_builds WHERE id=?",
            (row["build_id"],),
        ).fetchone()
        kind = row["intent_kind"] if "intent_kind" in row.keys() else "install"
        target_asset_id = row["target_asset_id"] if "target_asset_id" in row.keys() else None
        asset = connection.execute(
            "SELECT deleted FROM extension_assets WHERE id=?", (row["asset_id"],)
        ).fetchone()
        state = row["state"]
        if state == "queued":
            state = build["state"]
        if state == "installed" and (asset is None or asset["deleted"]):
            state = "removed"
        elif kind == "candidate" and state == "installed":
            state = "ready"
        elif kind in REPAIRS and state == "installed":
            state = "repaired"
        return {
            "id": row["id"],
            "name": row["name"],
            "state": state,
            "asset_id": (
                row["asset_id"]
                if kind not in REPAIRS and state == "installed"
                else None
            ),
            "kind": kind,
            "target_asset_id": target_asset_id,
            "version_id": row["id"] if kind == "candidate" and state == "ready" else None,
            "error": row["error"] or (build["error"] if state == "failed" else None),
            "created_at": row["created_at"],
        }

    def get(self, scope, intent_id):
        with self.store.connection() as connection:
            return self._public(connection, self._get(connection, scope, intent_id))

    def list(self, scope):
        with self.store.connection() as connection:
            rows = connection.execute(
                "SELECT * FROM extension_build_intents WHERE issuer=? AND tenant_id=? AND owner_subject=? ORDER BY created_at DESC LIMIT 64",
                scope_values(scope),
            ).fetchall()
            return [self._public(connection, row) for row in rows]

    def lookup(self, scope, spec):
        selected = profile(spec["registry_type"])
        build_id = fingerprint([scope.issuer, scope.tenant_id, spec, selected])
        with self.store.connection() as connection:
            row = connection.execute(
                "SELECT * FROM extension_build_intents WHERE issuer=? AND tenant_id=? AND owner_subject=? AND build_id=?",
                (*scope_values(scope), build_id),
            ).fetchone()
            if row is None:
                # The original build can expire after an in-place repair. The
                # marketplace must still recognize that same personal connection.
                row = connection.execute(
                    "SELECT i.* FROM extension_build_intents i JOIN extension_assets x ON x.id=i.asset_id "
                    "JOIN extension_build_artifacts a ON json_extract(x.config_json,'$.build_artifact_id')=a.id "
                    "JOIN extension_package_builds b ON b.id=a.build_id WHERE i.issuer=? AND i.tenant_id=? "
                    "AND i.owner_subject=? AND i.intent_kind='artifact_repair' AND i.state='installed' "
                    "AND x.deleted=0 AND x.visibility='personal' AND x.issuer=i.issuer AND x.tenant_id=i.tenant_id "
                    "AND x.owner_subject=i.owner_subject AND b.state='succeeded' AND b.spec_json=? AND b.profile_json=? "
                    "ORDER BY i.updated_at DESC LIMIT 1",
                    (*scope_values(scope), encode(spec), encode(selected)),
                ).fetchone()
                if row:
                    return {**self._public(connection, row), "state": "installed", "asset_id": row["asset_id"]}
            return self._public(connection, row) if row else None

    def submit(
        self,
        scope: AuthScope,
        request: BuildRequest,
        *,
        target_asset_id: str | None = None,
        target_version: int | None = None,
        runtime_network: str | None = None,
        intent_kind: str = "template_repair",
        fixed_profile: dict | None = None,
        locked: dict | list | None = None,
        secret_values: dict[str, str] | None = None,
        vault=None,
    ):
        if not available():
            raise ValueError("部署尚未启用 MCP 自动容器构建")
        targeted = target_asset_id is not None
        repair = targeted and intent_kind in REPAIRS
        if targeted and (target_version is None or target_version < 1 or intent_kind not in REPAIRS | {"candidate"}):
            raise ValueError("运行环境恢复目标版本无效")
        if repair and (fixed_profile is None or locked is None):
            raise ValueError("自动恢复必须使用原构建的运行配置和完整依赖锁")
        spec, selected, now = (
            request.package.model_dump(),
            fixed_profile if targeted and fixed_profile is not None else profile(request.package.registry_type, network=runtime_network),
            time.time(),
        )
        self.check_policy(scope, request.package)
        issuer, tenant, subject = scope_values(scope)
        build_id = fingerprint(
            [issuer, tenant, spec, selected, intent_kind, target_asset_id, target_version, locked]
            if targeted
            else [issuer, tenant, spec, selected]
        )
        with self.store.connection(write=True) as connection:
            if targeted:
                target = self.store._get(connection, scope, target_asset_id)
                self._check_repair_target(scope, target, intent_kind, target_version)
            previous = connection.execute(
                "SELECT * FROM extension_build_intents WHERE issuer=? AND tenant_id=? AND owner_subject=? AND build_id=?",
                (issuer, tenant, subject, build_id),
            ).fetchone()
            if previous and self._public(connection, previous)["state"] not in {
                "failed",
                "cancelled",
                "removed",
            }:
                if secret_values:
                    raise ExtensionConflict("该扩展包已在队列或已安装，请在对应连接的凭据设置中更新密钥")
                return self._public(connection, previous)
            counts = connection.execute(
                "SELECT count(*),sum(issuer=? AND tenant_id=? AND owner_subject=?) FROM extension_build_intents WHERE state='queued'",
                (issuer, tenant, subject),
            ).fetchone()
            if counts[0] >= 32 or (counts[1] or 0) >= 4:
                raise ValueError("安装队列已满，请等待现有任务完成")
            if (
                not previous
                and connection.execute(
                    "SELECT count(*) FROM extension_build_intents WHERE issuer=? AND tenant_id=? AND owner_subject=?",
                    (issuer, tenant, subject),
                ).fetchone()[0]
                >= 32
            ):
                raise ValueError(
                    "个人包安装数量已达上限；删除不用的连接后，缓存保留期结束会释放额度"
                )
            if connection.execute(
                "SELECT 1 FROM extension_package_builds WHERE id=? AND state='collecting'",
                (build_id,),
            ).fetchone():
                raise ExtensionConflict("运行环境正在回收，请稍后重试")
            if (
                connection.execute(
                    "SELECT count(*) FROM extension_package_builds"
                ).fetchone()[0]
                >= 256
                and not connection.execute(
                    "SELECT 1 FROM extension_package_builds WHERE id=?", (build_id,)
                ).fetchone()
            ):
                raise ValueError("构建缓存容量已满，请管理员清理未使用的构建缓存")
            connection.execute(
                "INSERT INTO extension_package_builds(id,issuer,tenant_id,spec_json,profile_json,state,created_at,updated_at) VALUES(?,?,?,?,?,'queued',?,?) ON CONFLICT(id) DO NOTHING",
                (build_id, issuer, tenant, encode(spec), encode(selected), now, now),
            )
            connection.execute(
                "UPDATE extension_package_builds SET state='queued',attempts=0,error=NULL,updated_at=? WHERE id=? AND state IN ('failed','cancelled')",
                (now, build_id),
            )
            if repair:
                # A failed publication can leave a succeeded cache entry whose
                # local image has since disappeared. Retrying a repair must do
                # real work, rather than endlessly republish that stale entry.
                if previous and previous["state"] in {"failed", "cancelled"}:
                    connection.execute(
                        "UPDATE extension_package_builds SET state='queued',artifact_id=NULL,attempts=0,"
                        "generation=generation+1,lease_id=NULL,lease_until=NULL,error=NULL,updated_at=? "
                        "WHERE id=? AND state='succeeded'",
                        (now, build_id),
                    )
                saved = self._resolution(connection, build_id)
                if saved is not None and fingerprint(saved) != fingerprint(locked):
                    raise BuildStateError("自动恢复的依赖锁与原构建不一致")
                connection.execute(
                    "INSERT INTO extension_build_resolutions VALUES(?,?,?) ON CONFLICT(build_id) DO NOTHING",
                    (build_id, encode(locked), now),
                )
            intent_id = previous["id"] if previous else uuid.uuid4().hex
            connection.execute(
                "INSERT INTO extension_build_intents(id,issuer,tenant_id,owner_subject,build_id,name,state,asset_id,error,intent_kind,target_asset_id,target_version,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,'queued',NULL,NULL,?,?,?, ?,?) "
                "ON CONFLICT(id) DO UPDATE SET state='queued',asset_id=NULL,error=NULL,name=excluded.name,"
                "intent_kind=excluded.intent_kind,target_asset_id=excluded.target_asset_id,target_version=excluded.target_version,updated_at=excluded.updated_at",
                (
                    intent_id,
                    issuer,
                    tenant,
                    subject,
                    build_id,
                    request.name,
                    intent_kind if targeted else "install",
                    target_asset_id,
                    target_version,
                    now,
                    now,
                ),
            )
            if secret_values:
                if targeted or not vault or set(secret_values) - {"env." + name for name in request.package.secret_env_names}:
                    raise ValueError("导入凭据必须使用已声明的环境变量和扩展主密钥")
                from .secrets import validate_credential_entry

                for field, value in secret_values.items():
                    validate_credential_entry(field, value)
                key_id, sealed = vault.seal(scope, intent_id, "import.env", encode(secret_values, limit=128 * 1024))
                connection.execute(
                    "INSERT INTO extension_build_inputs VALUES(?,?,?,?,?,?,?) ON CONFLICT(intent_id) DO UPDATE SET key_id=excluded.key_id,ciphertext=excluded.ciphertext,expires_at=excluded.expires_at",
                    (intent_id, *scope_values(scope), key_id, sealed, now + 24 * 3600),
                )
        # A cached image still goes through the same fenced, atomic publication.
        return self.get(scope, intent_id)

    @staticmethod
    def _check_repair_target(scope, target, kind, version):
        expected_kind = "mcp" if kind in {"artifact_repair", "candidate"} else "stdio_template"
        expected_visibility = "personal" if kind in {"artifact_repair", "candidate"} else "shared"
        if (target["kind"] != expected_kind or target["visibility"] != expected_visibility
                or not target["enabled"] or target["version"] != version
                or kind in {"artifact_repair", "candidate"} and target["owner_subject"] != scope.subject):
            raise ExtensionConflict("待恢复的运行环境已停用或变更，请重新载入后重试")

    def _recovery_source(self, connection, scope, artifact_id):
        """Recover only a proven recipe and its first complete, verified lock."""
        from .build_recipes import validate_lock
        from .stdio import StdioTemplate

        row = connection.execute(
            "SELECT a.build_id,b.spec_json,b.profile_json,a.runtime_json,a.manifest_json FROM extension_build_artifacts a "
            "JOIN extension_package_builds b ON b.id=a.build_id WHERE a.id=? AND b.issuer=? AND b.tenant_id=? "
            "AND b.state='succeeded' AND b.artifact_id=a.id",
            (artifact_id, scope.issuer, scope.tenant_id),
        ).fetchone()
        if row is None:
            return None
        try:
            package = PackageBuild.model_validate_json(row["spec_json"])
            selected, manifest = json.loads(row["profile_json"]), json.loads(row["manifest_json"])
            runtime = StdioTemplate.model_validate_json(row["runtime_json"]).model_dump(mode="json")
            locked = self._resolution(connection, row["build_id"])
            validate_lock(package.registry_type, locked)
            if (selected.get("recipe") != RECIPE_VERSION
                    or selected.get("platform") not in {"linux/amd64", "linux/arm64"}
                    or manifest.get("package") != package.model_dump()
                    or manifest.get("profile") != selected
                    or fingerprint(manifest.get("lock")) != fingerprint(locked)):
                return None
            StdioTemplate.fixed_image(selected["image"])
            StdioTemplate.approved_network(selected["network"])
            if package.registry_type == "npm":
                packages = locked["packages"]
                fixed = packages["node_modules/" + package.identifier]["version"]
                if any(not item.get("resolved") or not item.get("integrity")
                       for path, item in packages.items() if path):
                    return None
            else:
                fixed = next(item["version"] for item in locked if item["name"].lower().replace("_", "-").replace(".", "-") == package.identifier)
            if not fixed or manifest.get("resolved_version") != fixed:
                return None
        except (ValueError, KeyError, TypeError, AttributeError, StopIteration):
            return None
        return {"package": package, "profile": selected, "locked": locked, "runtime": runtime}

    def request_artifact_recovery(self, scope: AuthScope, connection_id: str, artifact_id: str):
        """Rebuild a personal connection's exact installed package, in place."""
        with self.store.connection() as connection:
            target = self.store._get(connection, scope, connection_id)
            self._check_repair_target(scope, target, "artifact_repair", target["version"])
            config = McpConfig.model_validate(target["config"])
            if config.transport != "stdio" or config.build_artifact_id != artifact_id:
                raise ExtensionConflict("待恢复的连接已变更，请重新载入后重试")
            self.require_runtime(connection, scope, artifact_id)
            source = self._recovery_source(connection, scope, artifact_id)
        if source is None:
            return None
        return self.submit(
            scope, BuildRequest(name=target["name"], package=source["package"]),
            target_asset_id=target["id"], target_version=target["version"],
            intent_kind="artifact_repair", fixed_profile=source["profile"], locked=source["locked"],
        )

    def request_template_recovery(self, scope: AuthScope, template_id: str):
        """Restore a proven build using verified metadata and its original lock.

        A market reference alone does not pin dependencies or describe a manually
        prepared command. Such templates require an administrator; never guess
        their entry point, arguments, or the current meaning of a version range.
        """
        from .stdio import StdioTemplate

        template = self.store.get_asset(scope, template_id)
        if (
            template["kind"] != "stdio_template"
            or template["visibility"] != "shared"
            or not template["enabled"]
        ):
            raise ExtensionConflict("stdio 执行模板不可用，无法自动恢复")
        checked = StdioTemplate.model_validate(template["config"])
        market = checked.market_package
        if market is None or market.version == "未声明":
            return None
        with self.store.connection() as connection:
            rows = connection.execute(
                "SELECT a.id FROM extension_build_artifacts a JOIN extension_package_builds b ON b.id=a.build_id "
                "WHERE b.issuer=? AND b.tenant_id=? AND b.state='succeeded' "
                "AND json_extract(a.runtime_json,'$.image')=? ORDER BY a.created_at DESC",
                (scope.issuer, scope.tenant_id, checked.image),
            ).fetchall()
            source = None
            for row in rows:
                candidate = self._recovery_source(connection, scope, row["id"])
                if candidate is None:
                    continue
                package = candidate["package"]
                if ((package.registry_type, package.identifier, package.version)
                        == (market.registry_type, market.identifier, market.version)
                        and all(candidate["runtime"][field] == getattr(checked, field) for field in RUNTIME_FIELDS)):
                    source = candidate
                    break
        if source is None:
            return None
        request = BuildRequest(name=template["name"], package=source["package"])
        return self.submit(
            scope,
            request,
            target_asset_id=template["id"],
            target_version=template["version"],
            fixed_profile=source["profile"],
            locked=source["locked"],
        )

    def retry(self, scope, intent_id):
        with self.store.connection() as connection:
            row = self._get(connection, scope, intent_id)
            build = connection.execute(
                "SELECT spec_json,profile_json FROM extension_package_builds WHERE id=?",
                (row["build_id"],),
            ).fetchone()
            spec, selected = json.loads(build["spec_json"]), json.loads(build["profile_json"])
            locked = self._resolution(connection, row["build_id"])
        return self.submit(
            scope,
            BuildRequest(name=row["name"], package=PackageBuild.model_validate(spec)),
            target_asset_id=row.get("target_asset_id"),
            target_version=row.get("target_version"),
            intent_kind=row["intent_kind"],
            fixed_profile=selected if row.get("target_asset_id") else None,
            locked=locked if row["intent_kind"] in REPAIRS else None,
        )

    def cancel(self, scope, intent_id):
        with self.store.connection(write=True) as connection:
            row = self._get(connection, scope, intent_id)
            if row["state"] == "queued":
                connection.execute("DELETE FROM extension_build_inputs WHERE intent_id=?", (intent_id,))
                connection.execute(
                    "UPDATE extension_build_intents SET state='cancelled',updated_at=? WHERE id=?",
                    (time.time(), intent_id),
                )
                if not connection.execute(
                    "SELECT 1 FROM extension_build_intents WHERE build_id=? AND state='queued'",
                    (row["build_id"],),
                ).fetchone():
                    # Fence before process cleanup. Another subscriber's work survives.
                    connection.execute(
                        "UPDATE extension_package_builds SET state='cancelled',generation=generation+1,lease_id=NULL,lease_until=NULL WHERE id=? AND state!='succeeded'",
                        (row["build_id"],),
                    )
        return self.get(scope, intent_id)

    def check_policy(self, scope, spec):
        from .build_specs import REGISTRIES

        policy = NetworkPolicy(scope=scope, database_path=self.store.path)
        for host in REGISTRIES[spec.registry_type]:
            policy.check_resolved("https://" + host + "/")

    def claim(self):
        with self.store.connection(write=True) as connection:
            now, lease_id = time.time(), uuid.uuid4().hex
            # A lease failure is retryable, with a finite crash budget.
            connection.execute(
                "UPDATE extension_package_builds SET state='failed',error='构建进程反复中断，请重试' WHERE lease_until<? AND attempts>=3 AND state IN ('preparing','resolving','installing','packaging')",
                (now,),
            )
            connection.execute(
                "UPDATE extension_build_intents SET state='failed',updated_at=? WHERE state='queued' AND build_id IN (SELECT id FROM extension_package_builds WHERE state='failed')", (now,)
            )
            if (
                connection.execute(
                    "SELECT count(*) FROM extension_package_builds WHERE state IN ('preparing','resolving','installing','packaging') AND lease_until>=?",
                    (now,),
                ).fetchone()[0]
                >= 2
            ):
                return None
            row = connection.execute(
                "SELECT b.* FROM extension_package_builds b WHERE (b.state='queued' OR (b.state IN ('preparing','resolving','installing','packaging') AND b.lease_until<?)) AND EXISTS(SELECT 1 FROM extension_build_intents i WHERE i.build_id=b.id AND i.state='queued') ORDER BY b.created_at LIMIT 1",
                (now,),
            ).fetchone()
            if not row:
                return None
            connection.execute(
                "UPDATE extension_package_builds SET state='preparing',generation=generation+1,lease_id=?,lease_until=?,attempts=attempts+1,updated_at=? WHERE id=?",
                (lease_id, now + 20, now, row["id"]),
            )
            scope_row = connection.execute(
                "SELECT issuer,tenant_id,owner_subject FROM extension_build_intents WHERE build_id=? AND state='queued' LIMIT 1",
                (row["id"],),
            ).fetchone()
            return {
                **dict(row),
                "lease_id": lease_id,
                "generation": row["generation"] + 1,
                "scope": AuthScope(*scope_row),
                "spec": json.loads(row["spec_json"]),
                "profile": json.loads(row["profile_json"]),
                "locked": self._resolution(connection, row["id"]),
            }

    @staticmethod
    def _resolution(connection, build_id):
        row = connection.execute(
            "SELECT lock_json FROM extension_build_resolutions WHERE build_id=?",
            (build_id,),
        ).fetchone()
        return json.loads(row[0]) if row else None

    def save_resolution(self, job, locked):
        payload = encode(locked)
        with self.store.connection(write=True) as connection:
            if not connection.execute(
                "SELECT 1 FROM extension_package_builds WHERE id=? AND lease_id=? AND generation=? AND lease_until>=? AND state IN ('preparing','resolving','installing','packaging')",
                (job["id"], job["lease_id"], job["generation"], time.time()),
            ).fetchone():
                raise BuildCancelled()
            previous = self._resolution(connection, job["id"])
            if previous is not None and fingerprint(previous) != fingerprint(locked):
                raise BuildStateError("重试的依赖锁与首次解析结果不一致")
            connection.execute(
                "INSERT INTO extension_build_resolutions VALUES(?,?,?) ON CONFLICT(build_id) DO NOTHING",
                (job["id"], payload, time.time()),
            )

    def heartbeat(self, job, state=None):
        with self.store.connection(write=True) as connection:
            now = time.time()
            result = connection.execute(
                "UPDATE extension_package_builds SET lease_until=?,updated_at=?,state=coalesce(?,state) WHERE id=? AND lease_id=? AND generation=? AND lease_until>=? AND state IN ('preparing','resolving','installing','packaging') AND EXISTS(SELECT 1 FROM extension_build_intents WHERE build_id=? AND state='queued')",
                (
                    now + 20,
                    now,
                    state,
                    job["id"],
                    job["lease_id"],
                    job["generation"],
                    now,
                    job["id"],
                ),
            )
            if result.rowcount != 1:
                raise BuildCancelled()

    def finish(self, job, runtime, manifest):
        # An artifact belongs to one fenced build generation, even if a rebuild
        # happens to produce identical bytes and metadata. Never borrow another
        # build's entitlement or let an old publication match a later attempt.
        artifact_id = fingerprint([job["id"], job["generation"], runtime, manifest])
        with self.store.connection(write=True) as connection:
            now = time.time()
            locked = self._resolution(connection, job["id"])
            if locked is not None and fingerprint(locked) != fingerprint(
                manifest.get("lock")
            ):
                raise BuildStateError("构建结果与固定的依赖锁不一致")
            maximum = int(
                os.getenv("TC_STUDIO_MCP_BUILD_CACHE_BYTES", str(4 * 1024**3))
            )
            if not 256 * 1024**2 <= maximum <= 64 * 1024**3:
                raise BuildStateError("构建缓存容量必须为 256 MiB–64 GiB")
            used = connection.execute(
                "SELECT coalesce(sum(json_extract(manifest_json,'$.expanded_bytes')),0) FROM extension_build_artifacts"
            ).fetchone()[0]
            if used + manifest.get("expanded_bytes", 0) > maximum:
                raise BuildStateError("构建缓存容量已满，请管理员清理不用的运行环境后重试")
            result = connection.execute(
                "UPDATE extension_package_builds SET state='succeeded',artifact_id=?,lease_id=NULL,lease_until=NULL,error=NULL,updated_at=? WHERE id=? AND lease_id=? AND generation=? AND lease_until>=? AND state='packaging' AND EXISTS(SELECT 1 FROM extension_build_intents WHERE build_id=? AND state='queued')",
                (
                    artifact_id,
                    now,
                    job["id"],
                    job["lease_id"],
                    job["generation"],
                    now,
                    job["id"],
                ),
            )
            if result.rowcount != 1:
                raise BuildCancelled()
            connection.execute(
                "INSERT INTO extension_build_artifacts VALUES(?,?,?,?,?) ON CONFLICT(id) DO NOTHING",
                (artifact_id, job["id"], encode(runtime), encode(manifest), now),
            )

    def fail(self, job, message):
        with self.store.connection(write=True) as connection:
            now = time.time()
            updated = connection.execute(
                "UPDATE extension_package_builds SET state='failed',error=?,lease_id=NULL,lease_until=NULL,updated_at=? WHERE id=? AND lease_id=? AND generation=? AND lease_until>=? AND state IN ('preparing','resolving','installing','packaging')",
                (
                    message[:400],
                    now,
                    job["id"],
                    job["lease_id"],
                    job["generation"],
                    now,
                ),
            )
            if updated.rowcount:
                connection.execute(
                    "UPDATE extension_build_intents SET state='failed',error=?,updated_at=? WHERE build_id=? AND state='queued'",
                    (message[:400], now, job["id"]),
                )

    def pending_publications(self):
        with self.store.connection() as connection:
            return [
                dict(row)
                for row in connection.execute(
                    "SELECT i.*,b.spec_json,b.artifact_id FROM extension_build_intents i JOIN extension_package_builds b ON b.id=i.build_id WHERE i.state='queued' AND b.state='succeeded' LIMIT 32"
                )
            ]

    def publish(self, pending):
        scope = AuthScope(
            pending["issuer"], pending["tenant_id"], pending["owner_subject"]
        )
        self.check_policy(scope, PackageBuild.model_validate_json(pending["spec_json"]))
        config = McpConfig(
            transport="stdio", build_artifact_id=pending["artifact_id"]
        ).model_dump(mode="json")
        with self.store.connection(write=True) as connection:
            try:
                row = self._get(connection, scope, pending["id"])
            except ExtensionNotFound:
                return  # A terminal personal intent can expire independently.
            if row["state"] != "queued":
                return
            current = connection.execute(
                "SELECT state,artifact_id FROM extension_package_builds WHERE id=?",
                (row["build_id"],),
            ).fetchone()
            if (
                not current
                or current["state"] != "succeeded"
                or current["artifact_id"] != pending["artifact_id"]
            ):
                return
            if row.get("intent_kind") == "template_repair":
                self._publish_template_repair(
                    connection,
                    scope,
                    row,
                    pending["artifact_id"],
                )
                return
            if row.get("intent_kind") == "artifact_repair":
                self._publish_artifact_repair(connection, scope, row, pending["artifact_id"])
                return
            if row.get("intent_kind") == "candidate":
                target = self.store._get(connection, scope, row["target_asset_id"])
                self._check_repair_target(scope, target, "candidate", row["target_version"])
                if connection.execute("SELECT count(*) FROM extension_runtime_versions WHERE asset_id=? AND state!='discarded'", (target["id"],)).fetchone()[0] >= 8:
                    raise BuildStateError("此连接保留的运行版本已满，请移除不用的候选或历史版本")
                now = time.time()
                connection.execute(
                    "INSERT INTO extension_runtime_versions(id,issuer,tenant_id,owner_subject,asset_id,artifact_id,source_version,state,created_at,updated_at) "
                    "VALUES(?,?,?,?,?,?,?,'ready',?,?) ON CONFLICT(id) DO UPDATE SET artifact_id=excluded.artifact_id,source_version=excluded.source_version,state='ready',catalog_json=NULL,validated_version=NULL,validated_credentials=NULL,validated_at=NULL,updated_at=excluded.updated_at",
                    (row["id"], *scope_values(scope), target["id"], pending["artifact_id"], row["target_version"], now, now),
                )
                connection.execute("UPDATE extension_build_intents SET state='installed',asset_id=?,updated_at=? WHERE id=?",
                                   (target["id"], now, row["id"]))
                self.store._audit(connection, scope, target["id"], "runtime.prepare")
                return
            name, asset_id, now = row["name"], uuid.uuid4().hex, time.time()
            for number in range(1, 1001):
                candidate = name if number == 1 else name[:118] + f" ({number})"
                if not connection.execute(
                    "SELECT 1 FROM extension_assets WHERE issuer=? AND tenant_id=? AND owner_subject=? AND kind='mcp' AND name=? AND deleted=0",
                    (*scope_values(scope), candidate),
                ).fetchone():
                    break
            else:
                raise ValueError("同名连接过多，请更换连接名称")
            connection.execute(
                "INSERT INTO extension_assets(id,issuer,tenant_id,owner_subject,kind,name,visibility,config_json,created_at,updated_at) VALUES(?,?,?,?,'mcp',?,'personal',?,?,?)",
                (asset_id, *scope_values(scope), candidate, encode(config), now, now),
            )
            supplied = connection.execute("SELECT * FROM extension_build_inputs WHERE intent_id=?", (row["id"],)).fetchone()
            if supplied and supplied["expires_at"] > now:
                from .secrets import SecretVault
                vault = SecretVault(self.store)
                values = json.loads(vault.unseal(scope, row["id"], "import.env", supplied["key_id"], supplied["ciphertext"]))
                for field, value in values.items():
                    key_id, ciphertext = vault.seal(scope, asset_id, field, value)
                    connection.execute("INSERT INTO extension_secrets VALUES(?,?,?,?,?,?,?,?)",
                                       (*scope_values(scope), asset_id, field, key_id, ciphertext, now))
                connection.execute("UPDATE extension_assets SET credential_version=1 WHERE id=?", (asset_id,))
            connection.execute("DELETE FROM extension_build_inputs WHERE intent_id=?", (row["id"],))
            connection.execute(
                "UPDATE extension_build_intents SET state='installed',asset_id=?,updated_at=? WHERE id=?",
                (asset_id, now, row["id"]),
            )
            self.store._audit(connection, scope, asset_id, "save")

    def _publish_artifact_repair(self, connection, scope, row, artifact_id):
        target = self.store._get(connection, scope, row["target_asset_id"])
        self._check_repair_target(scope, target, "artifact_repair", row["target_version"])
        config = McpConfig.model_validate(target["config"]).model_dump(mode="json")
        if config["transport"] != "stdio" or not config["build_artifact_id"]:
            raise ExtensionConflict("待恢复的连接已变更")
        previous = self.require_runtime(connection, scope, config["build_artifact_id"])
        runtime = connection.execute(
            "SELECT runtime_json FROM extension_build_artifacts WHERE id=? AND build_id=?",
            (artifact_id, row["build_id"]),
        ).fetchone()
        if runtime is None:
            raise BuildStateError("自动恢复产物不存在")
        restored = json.loads(runtime["runtime_json"])
        if any(previous.get(field) != restored.get(field) for field in RUNTIME_FIELDS if field != "image"):
            raise BuildStateError("自动恢复不能更改已批准的命令、凭据或网络")
        config["build_artifact_id"] = artifact_id
        now = time.time()
        connection.execute(
            "UPDATE extension_assets SET config_json=?,version=version+1,updated_at=? WHERE id=? AND version=?",
            (encode(config), now, target["id"], row["target_version"]),
        )
        connection.execute(
            "UPDATE extension_runtime_versions SET state='retained',updated_at=? WHERE asset_id=? AND state='active'",
            (now, target["id"]),
        )
        existing_rv = connection.execute(
            "SELECT id FROM extension_runtime_versions WHERE asset_id=? AND artifact_id=? AND state!='discarded' LIMIT 1",
            (target["id"], artifact_id),
        ).fetchone()
        if existing_rv is not None:
            connection.execute(
                "UPDATE extension_runtime_versions SET state='active',updated_at=? WHERE id=?",
                (now, existing_rv[0]),
            )
        else:
            connection.execute(
                "INSERT INTO extension_runtime_versions(id,issuer,tenant_id,owner_subject,asset_id,artifact_id,source_version,state,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,'active',?,?)",
                (uuid.uuid4().hex, *scope_values(scope), target["id"], artifact_id, row["target_version"] + 1, now, now),
            )
        connection.execute(
            "UPDATE extension_build_intents SET state='installed',asset_id=?,updated_at=? WHERE id=? AND state='queued'",
            (target["id"], now, row["id"]),
        )
        self.store._audit(connection, scope, target["id"], "runtime.repair")

    def _publish_template_repair(self, connection, scope, row, artifact_id):
        from .stdio import StdioTemplate

        target = connection.execute(
            "SELECT * FROM extension_assets WHERE id=? AND issuer=? AND tenant_id=? "
            "AND kind='stdio_template' AND visibility='shared' AND deleted=0",
            (row["target_asset_id"], scope.issuer, scope.tenant_id),
        ).fetchone()
        if target is None:
            raise ExtensionNotFound("待恢复的 stdio 模板已删除或不可用")
        runtime_row = connection.execute(
            "SELECT runtime_json FROM extension_build_artifacts WHERE id=? AND build_id=?",
            (artifact_id, row["build_id"]),
        ).fetchone()
        if runtime_row is None:
            raise BuildStateError("自动恢复产物不存在")
        runtime = json.loads(runtime_row["runtime_json"])
        template = self.store._asset(target)
        if not template["enabled"]:
            raise ExtensionConflict("待恢复的 stdio 模板已停用")
        current = StdioTemplate.model_validate(template["config"]).model_dump(mode="json")
        runtime_fields = RUNTIME_FIELDS
        matches = all(current.get(field) == runtime.get(field) for field in runtime_fields)
        target_version = row["target_version"]
        now = time.time()
        if template["version"] == target_version:
            if any(current.get(field) != runtime.get(field) for field in runtime_fields if field != "image"):
                raise BuildStateError("自动恢复不能更改已批准的命令、凭据或网络")
            repaired = StdioTemplate.model_validate(
                {**current, **{field: runtime[field] for field in runtime_fields}}
            ).model_dump(mode="json")
            connection.execute(
                "UPDATE extension_assets SET config_json=?,version=version+1,updated_at=? "
                "WHERE id=? AND version=? AND deleted=0",
                (encode(repaired), now, template["id"], target_version),
            )
            new_version = target_version + 1
            # Existing personal connections keep their credentials and policies,
            # but point at the repaired template revision immediately. Their
            # catalog row still has to be read again before tool authorization.
            rows = connection.execute(
                "SELECT * FROM extension_assets WHERE issuer=? AND tenant_id=? AND kind='mcp' "
                "AND deleted=0 AND json_extract(config_json,'$.stdio_template_id')=? "
                "AND json_extract(config_json,'$.stdio_template_version')=?",
                (scope.issuer, scope.tenant_id, template["id"], target_version),
            ).fetchall()
            repaired_templates: dict[str, tuple[int, int]] = {}
            for item in rows:
                if item["visibility"] == "shared":
                    repaired_templates[item["id"]] = (item["version"], item["version"] + 1)
            for item in rows:
                config = json.loads(item["config_json"])
                config["stdio_template_version"] = new_version
                parent_id = config.get("template_id")
                if parent_id in repaired_templates and config.get("template_version") == repaired_templates[parent_id][0]:
                    config["template_version"] = repaired_templates[parent_id][1]
                connection.execute(
                    "UPDATE extension_assets SET config_json=?,version=version+1,updated_at=? WHERE id=?",
                    (encode(config), now, item["id"]),
                )
            self.store._audit(connection, scope, template["id"], "runtime.repair")
        elif template["version"] == target_version + 1 and matches:
            new_version = template["version"]
        else:
            raise ExtensionConflict("共享 stdio 模板已在自动恢复期间变更，请重新核对后重试")
        connection.execute(
            "UPDATE extension_build_intents SET state='installed',asset_id=?,updated_at=? "
            "WHERE id=? AND state='queued'",
            (template["id"], now, row["id"]),
        )

    def publication_failed(self, intent_id, message):
        with self.store.connection(write=True) as connection:
            connection.execute(
                "UPDATE extension_build_intents SET state='failed',error=?,updated_at=? WHERE id=? AND state='queued'",
                (message, time.time(), intent_id),
            )

    def runtime(self, scope, artifact_id):
        with self.store.connection() as connection:
            return self.require_runtime(connection, scope, artifact_id)

    def public_package(self, scope, artifact_id):
        with self.store.connection() as connection:
            self.require_runtime(connection, scope, artifact_id)
            row = connection.execute(
                "SELECT manifest_json FROM extension_build_artifacts WHERE id=?",
                (artifact_id,),
            ).fetchone()
            manifest = json.loads(row[0])
            package = manifest.get("package", {})
            return {
                "registry_type": package.get("registry_type", ""),
                "identifier": package.get("identifier", ""),
                "requested_version": package.get("version", ""),
                "resolved_version": manifest.get("resolved_version", ""),
            }

    @staticmethod
    def require_runtime(connection, scope, artifact_id):
        values = scope_values(scope)
        row = connection.execute(
            "SELECT a.runtime_json FROM extension_build_artifacts a "
            "JOIN extension_package_builds b ON b.id=a.build_id "
            "WHERE a.id=? AND b.state='succeeded' AND ("
            "EXISTS(SELECT 1 FROM extension_build_intents i WHERE i.build_id=a.build_id "
            "AND i.issuer=? AND i.tenant_id=? AND i.owner_subject=? AND i.state='installed') "
            "OR EXISTS(SELECT 1 FROM extension_assets x WHERE x.issuer=? AND x.tenant_id=? AND x.owner_subject=? "
            "AND x.kind='mcp' AND x.deleted=0 AND json_extract(x.config_json,'$.build_artifact_id')=a.id)"
            ") LIMIT 1",
            (artifact_id, *values, *values),
        ).fetchone()
        if not row:
            raise ExtensionNotFound("构建产物不存在或无权使用，请先安装此包")
        return json.loads(row[0])

    def reserve_collection(self, *, now=None):
        with self.store.connection(write=True) as connection:
            now = time.time() if now is None else now
            connection.execute("DELETE FROM extension_build_inputs WHERE expires_at<?", (now,))
            row = connection.execute(
                "SELECT b.id FROM extension_package_builds b WHERE ((b.state IN ('succeeded','failed','cancelled') AND b.updated_at<?) OR (b.state='collecting' AND b.lease_until<?)) AND NOT EXISTS(SELECT 1 FROM extension_build_intents i WHERE i.build_id=b.id AND i.state='queued') AND NOT EXISTS(SELECT 1 FROM extension_runtime_versions v JOIN extension_build_artifacts a ON a.id=v.artifact_id JOIN extension_assets x ON x.id=v.asset_id WHERE a.build_id=b.id AND v.state!='discarded' AND x.deleted=0) AND NOT EXISTS(SELECT 1 FROM extension_assets x JOIN extension_build_artifacts a ON (json_extract(x.config_json,'$.build_artifact_id')=a.id OR (x.kind='stdio_template' AND json_extract(x.config_json,'$.image')=json_extract(a.runtime_json,'$.image'))) WHERE a.build_id=b.id AND x.deleted=0) ORDER BY b.updated_at LIMIT 1",
                (now - 24 * 3600, now),
            ).fetchone()
            if not row:
                return None
            lease_id = uuid.uuid4().hex
            connection.execute(
                "UPDATE extension_package_builds SET state='collecting',lease_id=?,lease_until=?,updated_at=? WHERE id=?",
                (lease_id, now + 120, now, row["id"]),
            )
            artifacts = connection.execute(
                "SELECT runtime_json,manifest_json FROM extension_build_artifacts WHERE build_id=?",
                (row["id"],),
            ).fetchall()
            return {
                "id": row["id"],
                "lease_id": lease_id,
                "artifacts": [
                    (json.loads(item[0]), json.loads(item[1])) for item in artifacts
                ],
            }

    def collected(self, reserved):
        with self.store.connection(write=True) as connection:
            if not connection.execute(
                "SELECT 1 FROM extension_package_builds WHERE id=? AND state='collecting' AND lease_id=? AND lease_until>=?",
                (reserved["id"], reserved["lease_id"], time.time()),
            ).fetchone():
                raise BuildCancelled()
            connection.execute("DELETE FROM extension_build_inputs WHERE intent_id IN (SELECT id FROM extension_build_intents WHERE build_id=?)", (reserved["id"],))
            connection.execute("DELETE FROM extension_runtime_versions WHERE state='discarded' AND artifact_id IN (SELECT id FROM extension_build_artifacts WHERE build_id=?)", (reserved["id"],))
            connection.execute(
                "DELETE FROM extension_build_intents WHERE build_id=?",
                (reserved["id"],),
            )
            connection.execute(
                "DELETE FROM extension_build_artifacts WHERE build_id=?",
                (reserved["id"],),
            )
            connection.execute(
                "DELETE FROM extension_build_resolutions WHERE build_id=?",
                (reserved["id"],),
            )
            connection.execute(
                "DELETE FROM extension_package_builds WHERE id=?", (reserved["id"],)
            )
