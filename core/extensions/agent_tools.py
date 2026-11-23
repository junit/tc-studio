"""Fixed host RPC tools; extension packages cannot inject new Python objects."""

from __future__ import annotations

from dataclasses import dataclass
import uuid
from typing import Any

import anyio
from smolagents import Tool

from core.runtime_context import runtime_agent_invocation, runtime_auth_scope, runtime_capability_cancelled, runtime_is_operator, runtime_root_bot_id
from core.agent.tools import _get_tool_dep, _register_tool_deps
from .mcp_runtime import definition_digest
from .oauth import AuthorizationRequired
from .service import ExtensionService
from .store import ExtensionConflict, ExtensionNotFound, ExtensionPermissionError, encode


@dataclass
class BoundAssetRun:
    context: Any
    asset_kind = ""

    def __post_init__(self):
        self.scope = runtime_auth_scope.get()
        self.service = ExtensionService.for_manager(self.context.manager)
        self.assets = {item["id"]: item for item in self.service.store.list_bindings(self.scope, self.context.bot_id) if item["kind"] == self.asset_kind}
        for template in (self.service.store.list_bot_templates(self.scope, self.context.bot_id) if self.asset_kind == "mcp" else []):
            if not any(item["kind"] == "mcp" and item["config"].get("template_id") == template["id"] for item in self.assets.values()):
                self.assets.setdefault(template["id"], template)
        self.skill_packages = {}
        for asset_id, asset in self.assets.items():
            if asset["kind"] == "skill_package":
                try:
                    self.skill_packages[asset_id] = self.service.store.get_install(self.scope, asset_id)
                except ExtensionNotFound:
                    continue
        self.activated: set[str] = set()
        self.pin = None
        if self.skill_packages:
            from .package_pins import PackageRunPin
            self.pin = PackageRunPin(self.service.store, self.scope, self.skill_packages)
        self.template_origins: dict[str, str] = {}
        invocation = runtime_agent_invocation.get()
        root_bot_id = runtime_root_bot_id.get()
        self.input_context = {"run_id": invocation[0], "bot_id": root_bot_id or invocation[1]} if invocation else None


    def check(self, asset_id: str | None = None, *, required_capability: str | None = None):
        from core.agent.capabilities import load_capability_snapshot
        if runtime_auth_scope.get() != self.scope:
            raise ExtensionPermissionError("扩展运行身份不匹配")
        snapshot = load_capability_snapshot(self.context.manager)
        if required_capability and not snapshot.enabled(required_capability, self.context.kind):
            raise ExtensionPermissionError(f"{required_capability} 能力已停用")
        if self.pin:
            self.pin.check()
        if asset_id:
            if asset_id in self.template_origins:
                self.check(self.template_origins[asset_id])
            if asset_id not in self.assets:
                raise ExtensionPermissionError("此扩展没有关联本次智能体任务")
            current_bindings = {item["id"] for item in self.service.store.list_bindings(self.scope, self.context.bot_id)}
            current_bindings.update(item["id"] for item in self.service.store.list_bot_templates(self.scope, self.context.bot_id))
            current = self.service.store.get_asset(self.scope, asset_id)
            if asset_id not in current_bindings or not current["enabled"]:
                raise ExtensionPermissionError("此扩展已经停用或取消关联")
            if current["kind"] == "mcp" and current["version"] != self.assets[asset_id]["version"]:
                raise ExtensionConflict("MCP 配置已变更，请启动新任务")
            capability = "skill_packages" if current["kind"] == "skill_package" else "mcp"
            if not snapshot.enabled(capability, self.context.kind):
                raise ExtensionPermissionError(f"{capability} 能力已停用")
            if current["kind"] == "mcp":
                self.service.mcp.asset(self.scope, asset_id)
            elif current["kind"] == "skill_package" and not self.service.store.get_install(self.scope, asset_id)["enabled"]:
                raise ExtensionPermissionError("此技能安装已停用")


    def directory(self, kind: str | None = None):
        from .script_runtime import runtime_catalog
        kind = kind or self.asset_kind
        if kind != self.asset_kind:
            raise ValueError("扩展目录类型无效")
        self.check(required_capability="skill_packages" if kind == "skill_package" else "mcp" if kind == "mcp" else None)
        runtime = runtime_catalog()
        supported = {suffix for profile in runtime["profiles"] for suffix in profile["suffixes"]}
        current_bindings = {
            item["id"]: item for item in self.service.store.list_bindings(self.scope, self.context.bot_id)
        }
        if kind == "mcp":
            current_bindings.update({
                item["id"]: item for item in self.service.store.list_bot_templates(self.scope, self.context.bot_id)
            })
        values = []
        for asset_id, asset in self.assets.items():
            if asset_id in self.template_origins.values():
                continue
            if kind is not None and asset["kind"] != kind:
                continue
            current_asset = current_bindings.get(asset_id)
            if not current_asset or not current_asset["enabled"]:
                continue
            if asset["kind"] == "mcp":
                try:
                    self.check(asset_id)
                except (ExtensionNotFound, ExtensionPermissionError, ExtensionConflict):
                    continue
            item = {"id": asset_id, "kind": asset["kind"], "name": current_asset["name"], "enabled": current_asset["enabled"]}
            if asset["kind"] == "skill_package":
                install = self.skill_packages.get(asset_id)
                if not install or not install["enabled"]:
                    continue
                try:
                    current_install = self.service.store.get_install(self.scope, asset_id)
                except ExtensionNotFound:
                    continue
                if not current_install["enabled"]:
                    continue
                # Authorization follows the live install; metadata stays on
                # this run's leased version, even after a newer installation.
                requirements = install["manifest"]["runtime"]
                external = requirements.get("external_script_types", requirements.get("unsupported_script_types", []))
                item.update(description=install["manifest"]["description"], version_id=install["version_id"], runtime={
                    **requirements, "unsupported_script_types": [suffix for suffix in external if suffix not in supported],
                    "container_profiles": runtime["profiles"], "container_consent_required": True,
                }, files=sorted(install["manifest"].get("files", {})))
            else:
                item["description"] = asset["config"].get("description", "")
                item["visibility"] = asset["visibility"]
                if asset["visibility"] == "personal":
                    from .bot_tool_scopes import permitted_tools
                    snapshot = self.service.store.get_catalog(self.scope, asset_id)
                    item["catalog_stale"] = snapshot["stale"]
                    if not snapshot["stale"] and snapshot["catalog"]:
                        cat = snapshot["catalog"]
                        item["tool_count"] = len(permitted_tools(self.service.store, self.scope, self.context.bot_id, asset_id, snapshot))
                        item["resource_count"] = len(cat.get("resources", [])) + len(cat.get("resource_templates", []))
                        item["prompt_count"] = len(cat.get("prompts", []))
                else:
                    item["catalog_stale"] = True
            values.append(item)
        key = "skill_packages" if kind == "skill_package" else "mcp_connections" if kind == "mcp" else "extensions"
        return {key: values, "instructions": "技能包需 activate 后按需读取文件；MCP 远端声明不授予本地工具权限。"}


    def close(self):
        if self.pin:
            self.pin.close()


class SkillPackageRun(BoundAssetRun):
    asset_kind = "skill_package"

    def select_version(self, asset_id: str, version_id: str):
        """Keep explicit/replayed skill selection pinned for every later tool call."""
        self.check(asset_id)
        install = self.skill_packages.get(asset_id)
        if not install:
            raise ExtensionPermissionError("本次任务没有可用的技能安装")
        if install["version_id"] == version_id:
            return
        version = next((item for item in self.service.store.list_versions(self.scope, asset_id)
                        if item["id"] == version_id), None)
        if version is None:
            raise ExtensionConflict("任务固定的技能版本已归档")
        from .package_pins import PackageRunPin

        installs = {**self.skill_packages, asset_id: {**version, "version_id": version_id, "enabled": True}}
        pin = PackageRunPin(self.service.store, self.scope, installs)
        previous = self.pin
        self.skill_packages, self.pin = installs, pin
        self.activated.discard(asset_id)
        if previous:
            previous.close()

    def use(self, action: str, extension_id: str, resource: str | None, arguments: dict | None):
        self.check(extension_id)
        install = self.skill_packages.get(extension_id)
        if not install:
            raise ExtensionPermissionError("本次任务没有可用的技能安装")
        if action == "activate":
            if extension_id in self.activated:
                return {"already_activated": True, "version_id": install["version_id"], "files": sorted(install["manifest"]["files"])}
            result = self.service.read_skill_package(self.scope, extension_id, version_id=install["version_id"])
            self.activated.add(extension_id)
            return result
        if extension_id not in self.activated:
            raise ExtensionPermissionError("请先激活此技能")
        if action == "read":
            return self.service.read_skill_package(self.scope, extension_id, resource or "SKILL.md", version_id=install["version_id"])
        if action == "copy-asset":
            from core.agent.generated_files import safe_generated_name
            if not resource or not resource.startswith("assets/") or not self.context.files:
                raise ExtensionPermissionError("只能将 assets/ 资源复制到本次任务的受控文件工作区")
            content = self.service.blobs.read(install["digest"], install["manifest"], resource)
            name = safe_generated_name(resource.split("/")[-1])
            return self.context.files.save_file(name, content, publish=False)
        if action == "run-script":
            from .package_runner import SkillPackageRunner
            return SkillPackageRunner(self).execute(extension_id, install, resource or "", arguments)
        raise ValueError("此技能不支持请求的动作")

    def run_container(self, extension_id, install, script, arguments):
        from core.agent.capabilities import load_capability_snapshot
        from .script_runtime import execution_payload, execute_script, profile_for

        profile = profile_for(script)
        # Detach from mutable caller-owned input before consent. The approved
        # object must be exactly the one subsequently serialized for execution.
        import json
        kwargs = json.loads(encode(arguments if arguments is not None else {}, limit=128 * 1024))
        # Verify membership/digests and the argument protocol before asking for
        # consent. No container is started by inspection or import.
        execution_payload(self.service, install, script, kwargs, profile)
        if not self.context.approval_requester:
            raise ExtensionPermissionError("容器脚本需要本次执行的明确确认")
        decision = self.context.approval_requester({
            "approval_id": "appr_" + uuid.uuid4().hex, "kind": "extension_script",
            "api_path": "skill:" + extension_id + "/" + script,
            "target_summary": self.assets[extension_id]["name"] + " · " + profile.label,
            "warning": "运行此固定版本脚本。容器无法使用宿主凭据或联网；产出文件会加入本次会话。",
            "payload": {"version_id": install["version_id"], "script": script, "runtime": profile.id,
                        "runtime_fingerprint": profile.fingerprint(), "timeout_seconds": profile.timeout,
                        "arguments": kwargs}, "timeout_seconds": 300,
        })
        if decision != "approve":
            raise ExtensionPermissionError("用户未确认本次脚本执行")

        def guard():
            self.check(extension_id)
            if not load_capability_snapshot(self.context.manager).enabled("skill_package_scripts", self.context.kind):
                raise ExtensionPermissionError("技能包脚本执行能力已撤销")
            cancelled = runtime_capability_cancelled.get()
            if cancelled and cancelled():
                raise ExtensionPermissionError("任务已取消")

        result = anyio.run(lambda: execute_script(self.service, self.scope, install, script, kwargs, profile, guard=guard))
        guard()
        artifacts = result.pop("artifacts")
        if artifacts and not self.context.files:
            raise ValueError("本次会话没有可用的产出文件工作区")
        if artifacts:
            result["files"] = [self.context.files.save_file(name, data, publish=True) for name, data in artifacts]
        result["runtime"] = profile.id
        return result


class McpConnectionRun(BoundAssetRun):
    asset_kind = "mcp"

    def personal_mcp(self, template_id: str) -> str:
        """Resume only a bound personal clone of this run's approved template."""
        template = self.assets[template_id]

        def resolve():
            self.check(template_id)
            matches = [item for item in self.service.store.list_bindings(self.scope, self.context.bot_id)
                       if item["kind"] == "mcp" and item["visibility"] == "personal" and item["enabled"]
                       and item["config"].get("template_id") == template_id
                       and item["config"].get("template_version") == template["version"]]
            if len(matches) > 1:
                raise ExtensionConflict("此模板关联了多个个人连接，请仅保留本次使用的连接")
            if matches:
                connection = matches[0]
                self.service.mcp.asset(self.scope, connection["id"])
                self.assets[connection["id"]] = connection
                self.template_origins[connection["id"]] = template_id
                return connection["id"]
            return None

        personal = resolve()
        if personal:
            return personal
        if not self.context.approval_requester:
            raise AuthorizationRequired("请从共享模板创建个人连接并关联当前智能体")
        decision = self.context.approval_requester({
            "approval_id": "appr_" + uuid.uuid4().hex, "kind": "mcp_oauth", "connection_id": template_id,
            "api_path": "mcp:" + template_id, "payload": {}, "target_summary": template["name"],
            "warning": "打开我的扩展，从此共享模板创建个人连接，关联当前智能体，完成授权、同步目录并审核工具，再点击继续。",
            "timeout_seconds": 300,
        })
        if decision != "approve":
            raise ExtensionPermissionError("用户已取消个人连接配置")
        personal = resolve()
        if not personal:
            raise AuthorizationRequired("尚未关联此模板的个人连接")
        return personal


    async def _cancelable_call(self, operation, extension_id: str):
        cancelled = runtime_capability_cancelled.get()
        result = None
        revoked = None
        operation_error = None
        async with anyio.create_task_group() as tasks:
            async def watch():
                nonlocal revoked
                while True:
                    await anyio.sleep(0.1)
                    try:
                        self.check(extension_id)
                    except (ExtensionConflict, ExtensionPermissionError, ValueError) as exc:
                        revoked = exc
                        tasks.cancel_scope.cancel()
                        return
                    if cancelled and cancelled():
                        tasks.cancel_scope.cancel()
                        return
            tasks.start_soon(watch)
            try:
                result = await operation()
            except Exception as exc:
                operation_error = exc
            finally:
                tasks.cancel_scope.cancel()
        if cancelled and cancelled():
            raise ExtensionPermissionError("任务已取消")
        if revoked:
            raise ExtensionPermissionError("扩展权限或智能体关联已撤销；远端副作用请核对服务端结果") from None
        if operation_error:
            raise operation_error
        return result


    def authorized_call(self, extension_id: str, operation):
        def call():
            return anyio.run(self._cancelable_call, operation, extension_id)
        try:
            return call()
        except AuthorizationRequired:
            if not self.context.approval_requester:
                raise
            decision = self.context.approval_requester({
                "approval_id": "appr_" + uuid.uuid4().hex, "kind": "mcp_oauth", "connection_id": extension_id,
                "api_path": "mcp:" + extension_id, "payload": {}, "target_summary": self.assets[extension_id]["name"],
                "warning": "打开我的扩展，为此连接完成个人授权并同步目录，再点击继续。工具执行仍受独立审批策略约束。",
                "timeout_seconds": 300,
            })
            if decision != "approve":
                raise ExtensionPermissionError("用户已取消个人授权")
            current = self.service.store.get_asset(self.scope, extension_id)
            pinned = self.assets[extension_id]
            if (current["kind"] != pinned["kind"] or current["visibility"] != pinned["visibility"]
                    or current["config"] != pinned["config"]):
                raise ExtensionConflict("MCP 配置已变更，请启动新任务")
            # Saving only credentials advances the asset version. Explicit
            # authorization may accept that new generation while the exact
            # connection definition and all binding checks remain pinned.
            self.assets[extension_id] = current
            self.check(extension_id)
            return call()


    def use(self, action: str, extension_id: str, resource: str | None, arguments: dict | None, *,
            expected_command_digest: str | None = None):
        # Only the host command loader supplies this pin; model tools keep
        # their existing inputs and cannot select or override it in arguments.
        if expected_command_digest is not None and action != "get-prompt":
            raise ValueError("命令版本固定只适用于 MCP 提示")
        self.check(extension_id)
        asset = self.assets[extension_id]
        if asset["visibility"] == "shared":
            extension_id = self.personal_mcp(extension_id)
        if not runtime_is_operator.get():
            raise ExtensionPermissionError("调用外部 MCP 需要 operator 权限")
        if action == "list-tools":
            catalog = self.service.store.get_catalog(self.scope, extension_id)
            if catalog["stale"]:
                raise ExtensionConflict("请在我的扩展中同步工具目录")
            offset = (arguments or {}).get("offset", 0)
            if type(offset) is not int or offset < 0:
                raise ValueError("工具目录 offset 无效")
            from .bot_tool_scopes import permitted_tools
            tools = permitted_tools(self.service.store, self.scope, self.context.bot_id, extension_id, catalog)
            return {
                "tools": tools[offset:offset + 32],
                "total": len(tools),
                "next_offset": offset + 32 if len(tools) > offset + 32 else None,
            }
        if action in {"list-resources", "list-prompts"}:
            catalog = self.service.store.get_catalog(self.scope, extension_id)
            if catalog["stale"] or not catalog["catalog"]:
                raise ExtensionConflict("请在我的扩展中同步资源和提示目录")
            offset = (arguments or {}).get("offset", 0)
            if type(offset) is not int or offset < 0:
                raise ValueError("目录 offset 无效")
            cat = catalog["catalog"]
            if action == "list-resources":
                resources = cat.get("resources", [])
                return {
                    "resources": resources[offset:offset + 32],
                    "resource_templates": cat.get("resource_templates", []) if offset == 0 else [],
                    "total": len(resources),
                    "next_offset": offset + 32 if len(resources) > offset + 32 else None,
                }
            prompts = cat.get("prompts", [])
            return {
                "prompts": prompts[offset:offset + 32],
                "total": len(prompts),
                "next_offset": offset + 32 if len(prompts) > offset + 32 else None,
            }
        if action == "call-tool":
            catalog = self.service.store.get_catalog(self.scope, extension_id)
            definition = next((item for item in (catalog["catalog"] or {}).get("tools", []) if item["name"] == resource), None)

            async def invoke():
                nonlocal definition
                if definition is None:
                    current = self.service.store.get_catalog(self.scope, extension_id)
                    if current["catalog"] is None or current["stale"]:
                        raise AuthorizationRequired("请先完成个人授权、同步目录并审核工具")
                    definition = next((item for item in current["catalog"].get("tools", []) if item["name"] == resource), None)
                    if definition is None:
                        raise ExtensionPermissionError("此工具不存在于已同步目录")
                from .bot_tool_scopes import BotToolScopes
                def tool_guard():
                    self.check(extension_id)
                    BotToolScopes(self.service.store).check(self.scope, self.context.bot_id, extension_id, resource, definition_digest(definition))
                tool_guard()
                return await self.service.mcp.call_tool(
                    self.scope, extension_id, resource, arguments or {}, expected_digest=definition_digest(definition),
                    approval_requester=self.context.approval_requester, cancelled=runtime_capability_cancelled.get(),
                    guard=tool_guard, input_context=self.input_context, sampler_factory=self.sampler,
                )

            return self.authorized_call(extension_id, invoke)
        if action in {"read-resource", "get-prompt"}:
            return self.authorized_call(extension_id, lambda: self.service.mcp.read(
                self.scope, extension_id, "resource" if action == "read-resource" else "prompt", resource or "", arguments,
                input_context=self.input_context, guard=lambda: self.check(extension_id), cancelled=runtime_capability_cancelled.get(),
                sampler_factory=self.sampler, expected_command_digest=expected_command_digest,
            ))
        raise ValueError("此 MCP 连接不支持请求的动作")


    def sampler(self):
        from .sampling import ConfiguredSampler
        engine = getattr(self.context, "engine", None)
        if engine is None:
            raise ExtensionPermissionError("本次任务没有可用的模型上下文")
        def configuration():
            bot = self.context.manager.get_bot(self.context.bot_id)
            if bot is None:
                raise ExtensionPermissionError("本次智能体已不存在")
            return engine.get_effective_llm_config(bot)
        return ConfiguredSampler(configuration)


class ListSkillPackagesTool(Tool):
    name = "list_skill_packages"
    description = "列出本次智能体任务绑定的技能包。先查看包内文件清单，再按需激活或读取内容。"
    inputs = {}
    output_type = "object"

    def __init__(self, run: BoundAssetRun):
        super().__init__()
        _register_tool_deps(self, extension_run=run)

    def forward(self) -> dict:
        try:
            return _get_tool_dep(self, "extension_run").directory("skill_package")
        except (ValueError, PermissionError) as exc:
            return {"success": False, "error": str(exc)}


class UseSkillPackageTool(Tool):
    name = "use_skill_package"
    description = "使用已绑定技能包。支持 activate/read/copy-asset/run-script；activate 返回固定版本的包内文件清单，读取和执行均受本地权限与运行时策略约束。"
    inputs = {
        "action": {"type": "string", "description": "动作"},
        "package_id": {"type": "string", "description": "list_skill_packages 返回的技能包 ID"},
        "resource": {"type": "string", "description": "资源路径、工具名或提示名", "nullable": True},
        "arguments": {"type": "object", "description": "工具/脚本参数或目录 offset", "nullable": True},
    }
    output_type = "object"

    def __init__(self, run: BoundAssetRun):
        super().__init__()
        _register_tool_deps(self, extension_run=run)

    def forward(self, action: str, package_id: str, resource: str | None = None, arguments: dict | None = None) -> dict:
        try:
            return _get_tool_dep(self, "extension_run").use(action, package_id, resource, arguments)
        except (ValueError, PermissionError) as exc:
            return {"success": False, "error": str(exc), "error_code": "authorization_required" if isinstance(exc, AuthorizationRequired) else "extension_rejected"}


class ListMcpConnectionsTool(Tool):
    name = "list_mcp_connections"
    description = "列出本次智能体任务绑定的 MCP 连接、工具目录和资源状态。"
    inputs = {}
    output_type = "object"

    def __init__(self, run: BoundAssetRun):
        super().__init__()
        _register_tool_deps(self, extension_run=run)

    def forward(self) -> dict:
        try:
            return _get_tool_dep(self, "extension_run").directory("mcp")
        except (ValueError, PermissionError) as exc:
            return {"success": False, "error": str(exc)}


class UseMcpConnectionTool(Tool):
    name = "use_mcp_connection"
    description = "使用已绑定 MCP 连接，调用已审核的工具或读取资源、提示。远端声明不授予本地权限。"
    inputs = {
        "action": {"type": "string", "description": "list-tools/call-tool/list-resources/read-resource/list-prompts/get-prompt"},
        "connection_id": {"type": "string", "description": "list_mcp_connections 返回的 MCP 连接 ID"},
        "resource": {"type": "string", "description": "远程工具名、资源 URI 或提示名", "nullable": True},
        "arguments": {"type": "object", "description": "工具参数或目录 offset", "nullable": True},
    }
    output_type = "object"

    def __init__(self, run: BoundAssetRun):
        super().__init__()
        _register_tool_deps(self, extension_run=run)

    def forward(self, action: str, connection_id: str, resource: str | None = None, arguments: dict | None = None) -> dict:
        try:
            return _get_tool_dep(self, "extension_run").use(action, connection_id, resource, arguments)
        except (ValueError, PermissionError) as exc:
            return {"success": False, "error": str(exc), "error_code": "authorization_required" if isinstance(exc, AuthorizationRequired) else "extension_rejected"}


def build_skill_package_tools(context):
    run = SkillPackageRun(context)
    return [ListSkillPackagesTool(run), UseSkillPackageTool(run)]


def build_mcp_tools(context):
    run = McpConnectionRun(context)
    return [ListMcpConnectionsTool(run), UseMcpConnectionTool(run)]
