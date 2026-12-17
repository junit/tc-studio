"""
智能体工具集定义：TIM 166 API 工具、提示词自我强化、记忆持久化、技能自沉淀与执行
"""

from __future__ import annotations

import ast
import asyncio
import base64
import inspect
import json
import multiprocessing
import os
import re
import time
from collections.abc import Coroutine
from contextlib import suppress
from typing import Any, cast

from smolagents import Tool

from ..runtime_context import (
    runtime_auth_scope,
    runtime_capability_cancelled,
    runtime_is_admin,
    runtime_is_operator,
    runtime_user_id,
)
from ..tim_client import TimClient
from .bot_manager import BotIdConflict, BotManager, ResourceQuotaExceeded
from .executor_transport import decode_message, encode_message
from .file_capabilities import FILE_OPERATION, FileCapabilityBroker, RemoteFile
from .sandbox_policy import (
    BLOCKED_INTROSPECTION_ATTRIBUTES,
    SKILL_IMPORTS,
    SKILL_MODULE_ATTRIBUTES,
)
from .tool_cloud import (
    CloudCallTool,
    CloudCommonSpecsTool,
    CloudGetDocTool,
    CloudPreviewTool,
    CloudSearchApisTool,
    build_sandbox_scope,
)
from .tool_memory import (
    DeleteLearnedGuidelineTool,
    DeleteMemoryTool,
    EnhancePromptTool,
    ListLearnedGuidelinesTool,
    RecallMemoryTool,
    ReplaceLearnedGuidelineTool,
    SaveMemoryTool,
)
from .tool_runtime import (
    _TOOL_DEPS,
    _clear_tool_dep,
    _get_tool_dep,
    _register_tool_deps,
)

DEFAULT_READ_FILE_CHARS = 4_000
MAX_READ_FILE_CHARS = 100_000

__all__ = [
    "_TOOL_DEPS",
    "_clear_tool_dep",
    "_get_tool_dep",
    "_register_tool_deps",
    "AskUserTool",
    "CallAgentTool",
    "CloudCallTool",
    "CloudCommonSpecsTool",
    "CloudGetDocTool",
    "CloudPreviewTool",
    "CloudSearchApisTool",
    "CreateBotTool",
    "DeleteLearnedGuidelineTool",
    "DeleteMemoryTool",
    "DeleteScriptSkillTool",
    "EnhancePromptTool",
    "ListAgentsTool",
    "ListFilesTool",
    "ListLearnedGuidelinesTool",
    "ListScriptSkillsTool",
    "MAX_READ_FILE_CHARS",
    "MAX_SKILL_CODE_BYTES",
    "PythonScriptRunner",
    "ReadFileTool",
    "ReadScriptSkillTool",
    "RecallMemoryTool",
    "ReplaceLearnedGuidelineTool",
    "RunScriptSkillTool",
    "SaveMemoryTool",
    "SaveScriptSkillTool",
    "ScriptSkillRunner",
    "SearchKnowledgeTool",
    "_MISSING",
    "_SAFE_MODULE_ATTRS",
    "_SKILL_ALLOWED_IMPORTS",
    "_SKILL_BLOCKED_ATTRIBUTES",
    "_SKILL_BLOCKED_NAMES",
    "_SKILL_RLIMIT_AS_BYTES",
    "_SKILL_RLIMIT_NOFILE",
    "_SKILL_RLIMIT_NPROC",
    "_SKILL_TIMEOUT_SECONDS",
    "_SkillCloudClientProxy",
    "_SkillTimClientProxy",
    "_SafeModuleProxy",
    "_invoke_skill_callable",
    "_rpc_recv",
    "_rpc_send",
    "_safe_rpc_value",
    "_skill_dependency",
    "_skill_rpc_call",
    "_skill_rpc_callable",
    "_skill_safe_builtins",
    "_skill_worker_entry",
    "_validate_skill_ast",
    "build_bot_tools",
    "build_sandbox_scope",
]

class SaveScriptSkillTool(Tool):
    name = "save_script_skill"
    description = "将当前用户的 Python 脚本保存为脚本技能。保存会做静态检查，不代表业务验证通过；编辑时必须提供 expected_revision。"
    inputs = {
        "name": {
            "type": "string",
            "description": "技能名称，纯字母数字下划线，如 'batch_mute_group_members'"
        },
        "description": {
            "type": "string",
            "description": "技能的功能描述"
        },
        "python_code": {
            "type": "string",
            "description": "完整的 Python 脚本代码。脚本中可定义 def execute(tim_client, **kwargs) 函数或直接执行逻辑"
        },
        "input_schema": {
            "type": "object",
            "description": "技能入参对象；description-map 为说明字典，json-schema-2020-12 为强校验 JSON Schema。",
            "nullable": True
        },
        "schema_format": {
            "type": "string", "description": "description-map 或 json-schema-2020-12", "nullable": True,
        },
        "expected_revision": {
            "type": "integer", "description": "创建为 0；编辑为读取到的当前版本", "nullable": True,
        },
    }
    output_type = "string"

    def __init__(self, bot_id: str, bot_manager: BotManager):
        super().__init__()
        _register_tool_deps(self, bot_id=bot_id, bot_manager=bot_manager)

    def _can_edit_definition(self) -> bool:
        bot_manager = _get_tool_dep(self, "bot_manager")
        bot_id = _get_tool_dep(self, "bot_id")
        bot = bot_manager.get_bot(bot_id)
        return bool(bot and bot_manager.can_access_bot(bot))

    def forward(self, name: str, description: str, python_code: str, input_schema: dict | None = None, schema_format: str | None = None, expected_revision: int | None = None) -> str:
        if not self._can_edit_definition():
            return "❌ 无权修改该智能体中的个人技能"
        if len(python_code.encode("utf-8")) > MAX_SKILL_CODE_BYTES:
            return "❌ 技能代码超过 64 KiB 限制"
        try:
            _validate_skill_ast(python_code)
        except (SyntaxError, ValueError) as exc:
            return f"❌ 技能代码预检失败: {exc}"
        bot_manager = _get_tool_dep(self, "bot_manager")
        bot_id = _get_tool_dep(self, "bot_id")
        try:
            skill = bot_manager.save_script_skill(bot_id, name, description, python_code, input_schema, schema_format=schema_format or "description-map", expected_revision=0 if expected_revision is None else expected_revision)
        except ValueError as exc:
            return f"❌ 技能保存失败: {exc}"
        return f"⚡ 技能 [{skill.name}] 已成功保存到当前智能体的专属技能库！后续可通过 run_script_skill('{skill.name}') 直接调用。"


class ListScriptSkillsTool(Tool):
    name = "list_script_skills"
    description = "查看当前智能体已沉淀的所有技能列表及入参规范。"
    inputs = {}
    output_type = "array"

    def __init__(self, bot_id: str, bot_manager: BotManager):
        super().__init__()
        _register_tool_deps(self, bot_id=bot_id, bot_manager=bot_manager)

    def forward(self) -> list:
        bot_manager = _get_tool_dep(self, "bot_manager")
        bot_id = _get_tool_dep(self, "bot_id")
        skills = bot_manager.list_script_skills(bot_id)
        return [
            {
                "name": s.name,
                "description": s.description,
                "input_schema": s.input_schema,
                "schema_format": s.schema_format,
                "revision": s.revision,
                "validation_status": s.validation_status,
                "created_at": s.created_at
            }
            for s in skills
        ]


class ReadScriptSkillTool(Tool):
    name = "read_script_skill"
    description = "读取当前智能体指定脚本技能的完整源码、入参规范和当前 revision，编辑前应先读取以避免盲目覆盖。"
    inputs = {
        "name": {
            "type": "string",
            "description": "技能名称，例如 'batch_mute_group_members'",
        }
    }
    output_type = "object"

    def __init__(self, bot_id: str, bot_manager: BotManager):
        super().__init__()
        _register_tool_deps(self, bot_id=bot_id, bot_manager=bot_manager)

    def forward(self, name: str) -> dict:
        bot_manager = _get_tool_dep(self, "bot_manager")
        bot_id = _get_tool_dep(self, "bot_id")
        skill = bot_manager.get_script_skill(bot_id, name)
        if skill is None:
            return {"success": False, "error": f"未找到脚本技能 [{name}]"}
        if skill.integrity_status != "verified":
            return {
                "success": False,
                "name": skill.name,
                "revision": skill.revision,
                "error": skill.integrity_error or "技能源码完整性校验失败",
            }
        return {
            "success": True,
            "name": skill.name,
            "description": skill.description,
            "python_code": skill.code,
            "input_schema": skill.input_schema,
            "schema_format": skill.schema_format,
            "revision": skill.revision,
            "validation_status": skill.validation_status,
            "created_at": skill.created_at,
            "integrity_status": skill.integrity_status,
        }


class DeleteScriptSkillTool(Tool):
    name = "delete_script_skill"
    description = "删除当前智能体的脚本技能。先用 read_script_skill 读取当前 revision，再提交 expected_revision，避免误删并发更新后的技能。"
    inputs = {
        "name": {
            "type": "string",
            "description": "技能名称",
        },
        "expected_revision": {
            "type": "integer",
            "description": "read_script_skill 返回的当前 revision",
            "nullable": True,
        },
    }
    output_type = "object"

    def __init__(self, bot_id: str, bot_manager: BotManager):
        super().__init__()
        _register_tool_deps(self, bot_id=bot_id, bot_manager=bot_manager)

    def forward(self, name: str, expected_revision: int | None = None) -> dict:
        bot_manager = _get_tool_dep(self, "bot_manager")
        bot_id = _get_tool_dep(self, "bot_id")
        skill = bot_manager.get_script_skill(bot_id, name)
        if skill is None:
            return {"success": False, "error": f"未找到脚本技能 [{name}]"}
        if expected_revision is None:
            return {
                "success": False,
                "requires_revision": True,
                "name": skill.name,
                "revision": skill.revision,
                "message": "请先确认该技能当前 revision，再提交 expected_revision",
            }
        try:
            removed = bot_manager.delete_script_skill(
                bot_id,
                name,
                expected_revision=expected_revision,
            )
        except ValueError as exc:
            return {"success": False, "error": str(exc), "name": skill.name}
        return {
            "success": removed,
            "name": skill.name,
            "revision": skill.revision,
            "message": "技能已删除" if removed else "技能未找到",
        }

_SKILL_ALLOWED_IMPORTS = SKILL_IMPORTS
_SKILL_BLOCKED_NAMES = frozenset({
    "__import__",
    "__builtins__",
    "breakpoint",
    "classmethod",
    "compile",
    "delattr",
    "dir",
    "eval",
    "exec",
    "format",
    "getattr",
    "globals",
    "hasattr",
    "help",
    "id",
    "input",
    "locals",
    "memoryview",
    "object",
    "property",
    "setattr",
    "staticmethod",
    "super",
    "vars",
})
_SKILL_BLOCKED_ATTRIBUTES = frozenset({
    "__bases__",
    "__builtins__",
    "__class__",
    "__code__",
    "__dict__",
    "__getattribute__",
    "__globals__",
    "__mro__",
    "__subclasses__",
    "__setattr__",
}) | BLOCKED_INTROSPECTION_ATTRIBUTES
_SKILL_TIMEOUT_SECONDS = 25.0
_SKILL_RLIMIT_AS_BYTES = 512 * 1024 * 1024
_SKILL_RLIMIT_NOFILE = 128
_SKILL_RLIMIT_NPROC = 32
MAX_SKILL_CODE_BYTES = 64 * 1024
_MISSING = object()

_SAFE_MODULE_ATTRS = SKILL_MODULE_ATTRIBUTES


class _SafeModuleProxy:
    """Expose only a fixed set of non-module attributes from an allowed module."""

    __slots__ = ("_module", "_allowed")

    def __init__(self, module: Any, allowed: set[str]):
        object.__setattr__(self, "_module", module)
        object.__setattr__(self, "_allowed", frozenset(allowed))

    def __getattr__(self, name: str) -> Any:
        if name not in object.__getattribute__(self, "_allowed"):
            raise AttributeError(f"技能禁止访问模块属性 '{name}'")
        value = getattr(object.__getattribute__(self, "_module"), name)
        if inspect.ismodule(value):
            raise AttributeError("技能禁止访问模块对象")
        return value


def _validate_skill_ast(code: str) -> None:
    """Reject imports/reflection that cannot be safely exposed to a skill worker."""
    parsed_ast = ast.parse(code)
    imported_modules: dict[str, str] = {}
    for item in ast.walk(parsed_ast):
        if isinstance(item, ast.Import):
            for alias in item.names:
                module = alias.name.split(".", 1)[0]
                imported_modules[alias.asname or module] = module
    for node in ast.walk(parsed_ast):
        if isinstance(node, ast.Import):
            for alias in node.names:
                module = alias.name.split(".", 1)[0]
                if module not in _SKILL_ALLOWED_IMPORTS or alias.name != module:
                    raise ValueError(f"技能代码禁止导入模块 '{alias.name}'")
        elif isinstance(node, ast.ImportFrom):
            module = (node.module or "").split(".", 1)[0]
            if module not in _SKILL_ALLOWED_IMPORTS or node.module != module:
                raise ValueError(f"技能代码禁止从模块 '{node.module}' 导入")
            allowed_attrs = _SAFE_MODULE_ATTRS.get(module, set())
            for alias in node.names:
                if alias.name == "*" or alias.name.startswith("_"):
                    raise ValueError(f"技能代码禁止从模块 '{node.module}' 导入内省或通配属性")
                if alias.name not in allowed_attrs:
                    raise ValueError(f"技能代码禁止从模块 '{node.module}' 导入属性 '{alias.name}'")
        elif isinstance(node, ast.Name) and (
            node.id in _SKILL_BLOCKED_NAMES
            or (node.id.startswith("_") and node.id != "__name__")
        ):
            raise ValueError(f"技能代码禁止使用危险内置函数 '{node.id}'")
        elif isinstance(node, (ast.Match, ast.MatchClass)):
            raise ValueError("技能代码禁止使用 match/case 模式匹配语法")
        elif isinstance(node, ast.Attribute):
            if isinstance(node.value, ast.Name) and node.value.id in imported_modules:
                module = imported_modules[node.value.id]
                if node.attr not in _SAFE_MODULE_ATTRS.get(module, set()):
                    raise ValueError(f"技能代码禁止访问模块属性 '{node.value.id}.{node.attr}'")
            if node.attr in {"format", "format_map"}:
                raise ValueError(f"技能代码禁止调用字符串格式化属性 '{node.attr}'")
            if node.attr in _SKILL_BLOCKED_ATTRIBUTES or (
                node.attr.startswith("_") and node.attr != "__name__"
            ):
                raise ValueError(f"技能代码禁止访问内省属性 '{node.attr}'")
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in _SKILL_BLOCKED_NAMES:
            raise ValueError(f"技能代码禁止调用危险内置函数 '{node.func.id}'")


class _SafeTypeView:
    """Expose only a value's class name without exposing the underlying class object."""

    __slots__ = ("__name__",)

    def __init__(self, name: str):
        object.__setattr__(self, "__name__", name)

    def __repr__(self) -> str:
        return f"<type '{object.__getattribute__(self, '__name__')}'>"

    def __str__(self) -> str:
        return repr(self)

    def __eq__(self, other: object) -> bool:
        name = object.__getattribute__(self, "__name__")
        if isinstance(other, _SafeTypeView):
            return name == object.__getattribute__(other, "__name__")
        if isinstance(other, type):
            return name == other.__name__
        return False


def _safe_skill_type(*args):
    if len(args) != 1:
        raise TypeError("安全拦截：技能禁止使用多参数 type() 动态创建类")
    return _SafeTypeView(type(args[0]).__name__)


def _skill_safe_builtins() -> dict:
    import builtins

    safe = {
        name: value
        for name, value in builtins.__dict__.items()
        if name not in _SKILL_BLOCKED_NAMES and name not in {"__import__", "open", "type"} and not name.startswith("_")
    }
    return safe


def _safe_rpc_value(value: Any) -> Any:
    # JSON-facing skill results carry binary data explicitly; the internal RPC
    # transport still keeps bytes intact for file/PDF capability calls.
    if isinstance(value, (bytes, bytearray)):
        return {"encoding": "base64", "data": base64.b64encode(value).decode("ascii")}
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, (list, tuple)):
        return [_safe_rpc_value(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _safe_rpc_value(item) for key, item in value.items()}
    return str(value)


def _rpc_send(conn, message: dict[str, Any]) -> None:
    conn.send_bytes(encode_message(message, 8 * 1024 * 1024))


def _rpc_recv(conn) -> dict[str, Any]:
    return decode_message(conn.recv_bytes(8 * 1024 * 1024), 8 * 1024 * 1024)


def _skill_rpc_call(conn, name: str, args: tuple, kwargs: dict):
    _rpc_send(conn, {"kind": "call", "name": name, "args": args, "kwargs": kwargs})
    while True:
        response = _rpc_recv(conn)
        if response.get("kind") != "response":
            continue
        if response.get("ok"):
            value = response.get("value")
            if name == "open":
                return RemoteFile(lambda *items: _skill_rpc_call(conn, FILE_OPERATION, items, {}), value)
            return value
        raise RuntimeError(response.get("error", "技能 RPC 调用失败"))


def _skill_rpc_callable(conn, name: str):
    def call(*args, **kwargs):
        return _skill_rpc_call(conn, name, args, kwargs)

    return call


class _SkillTimClientProxy:
    __slots__ = ("_conn",)

    def __init__(self, conn):
        self._conn = conn

    def __call__(self, api_path: str = "", payload: dict | None = None, timeout: int = 15):
        return _skill_rpc_call(self._conn, "tim_client.call", (api_path, payload or {}, timeout), {})

    def invoke(self, service_name: str, command: str, payload: dict, timeout: int = 15):
        return _skill_rpc_call(self._conn, "tim_client.invoke", (service_name, command, payload, timeout), {})

_SkillTimClientProxy.__name__ = "TimClient"


class _SkillCloudClientProxy:
    __slots__ = ("_conn",)

    def __init__(self, conn):
        self._conn = conn

    def invoke_api(self, action_or_path: str, payload: dict | None = None, service: str | None = None):
        return _skill_rpc_call(
            self._conn,
            "cloud_call",
            (action_or_path, payload or {}, service),
            {},
        )

    @property
    def tim_client(self):
        return _SkillTimClientProxy(self._conn)


_SkillCloudClientProxy.__name__ = "UniversalCloudClient"


def _skill_dependency(name: str, scope: dict):
    if name in ("client", "cloud_client"):
        return scope.get("cloud_client", _MISSING)
    if name == "tim_client":
        return scope.get("tim_client", _MISSING)
    if name == "cloud_call":
        return scope.get(name, _MISSING)
    if name in scope and not name.startswith("_"):
        return scope[name]
    if name.endswith("_call") and name in scope:
        return scope[name]
    return _MISSING


def _invoke_skill_callable(execute, args: dict, scope: dict):
    signature = inspect.signature(execute)
    positional = []
    keyword = dict(args)
    has_var_keyword = False

    for parameter in signature.parameters.values():
        if parameter.kind == inspect.Parameter.VAR_KEYWORD:
            has_var_keyword = True
            continue
        if parameter.kind == inspect.Parameter.VAR_POSITIONAL:
            continue
        if parameter.name in keyword:
            value = keyword.pop(parameter.name)
        else:
            value = _skill_dependency(parameter.name, scope)
            if value is _MISSING:
                if parameter.default is not inspect.Parameter.empty:
                    continue
                continue
        if parameter.kind == inspect.Parameter.POSITIONAL_ONLY:
            positional.append(value)
        else:
            keyword[parameter.name] = value

    if has_var_keyword:
        keyword.update(args)
    return execute(*positional, **keyword)


def _scrub_worker_environment() -> None:
    """Remove host secrets and control-plane config variables from skill workers."""
    if multiprocessing.current_process().name == "MainProcess":
        return
    sensitive_tokens = ("KEY", "SECRET", "TOKEN", "PASSWORD", "CREDENTIAL", "AUTH")
    for key in list(os.environ.keys()):
        upper = key.upper()
        if (
            upper.startswith("TC_STUDIO_")
            or upper.startswith("TIM_")
            or upper.startswith("OIDC_")
            or any(token in upper for token in sensitive_tokens)
        ):
            os.environ.pop(key, None)


def _skill_worker_entry(conn, code: str, args: dict, function_names: list, constants: dict, cloud_enabled: bool):
    """Execute a skill in a killable worker with only RPC-backed capabilities."""
    try:
        _scrub_worker_environment()
        with suppress(Exception):
            import resource
            for limit_name, values in (
                ("RLIMIT_CPU", (int(_SKILL_TIMEOUT_SECONDS) + 2, int(_SKILL_TIMEOUT_SECONDS) + 2)),
                ("RLIMIT_FSIZE", (16 * 1024 * 1024, 16 * 1024 * 1024)),
                ("RLIMIT_AS", (_SKILL_RLIMIT_AS_BYTES, _SKILL_RLIMIT_AS_BYTES)),
                ("RLIMIT_NOFILE", (_SKILL_RLIMIT_NOFILE, _SKILL_RLIMIT_NOFILE)),
                ("RLIMIT_NPROC", (_SKILL_RLIMIT_NPROC, _SKILL_RLIMIT_NPROC)),
            ):
                if hasattr(resource, limit_name):
                    with suppress(Exception):
                        resource.setrlimit(getattr(resource, limit_name), values)

        def safe_import(name, globals=None, locals=None, fromlist=(), level=0):
            module = str(name).split(".", 1)[0]
            if module not in _SKILL_ALLOWED_IMPORTS:
                raise ImportError(f"安全拦截：禁止导入模块 '{name}'")
            real = __import__(name, globals, locals, fromlist, level)
            return _SafeModuleProxy(real, _SAFE_MODULE_ATTRS[module])

        safe_builtins = _skill_safe_builtins()
        safe_builtins["__import__"] = safe_import
        safe_builtins["type"] = _safe_skill_type
        scope = {
            "__builtins__": safe_builtins,
            "args": args,
            "kwargs": args,
            "result": None,
            **constants,
            **{name: _skill_rpc_callable(conn, name) for name in function_names},
        }
        if cloud_enabled:
            scope.update(tim_client=_SkillTimClientProxy(conn), cloud_client=_SkillCloudClientProxy(conn))

        import builtins as _builtins
        _builtins.exec(code, scope, scope)  # noqa: S102

        execute = scope.get("execute")
        if callable(execute):
            result = _invoke_skill_callable(execute, args, scope)
            if inspect.isawaitable(result):
                result = asyncio.run(cast(Coroutine[Any, Any, Any], result))
        else:
            result = scope.get("result", "Skill executed successfully")
        _rpc_send(conn, {"kind": "result", "ok": True, "value": result})
    except BaseException as exc:
        with suppress(Exception):
            _rpc_send(conn, {"kind": "result", "ok": False, "error": f"{type(exc).__name__}: {exc}"})
    finally:
        conn.close()


class PythonScriptRunner:
    """Shared killable worker and host RPC; no domain target lookup."""

    def __init__(
        self,
        bot_id: str,
        bot_manager: BotManager,
        tim_client: TimClient,
        cloud_client: Any | None = None,
        approval_requester: Any | None = None,
        capability_snapshot: Any | None = None,
    ):
        from ..cloud_client import UniversalCloudClient

        _register_tool_deps(
            self,
            bot_id=bot_id,
            bot_manager=bot_manager,
            tim_client=tim_client,
            cloud_client=cloud_client if cloud_client is not None else UniversalCloudClient(),
            approval_requester=approval_requester,
            capability_snapshot=capability_snapshot,
        )


    def _dispatch_skill_rpc(self, caller_tool: CloudCallTool, request: dict, *, scope=None, broker=None):
        cancelled = runtime_capability_cancelled.get()
        if cancelled and cancelled():
            raise RuntimeError("任务已取消")
        name = request.get("name", "")
        args = request.get("args", ())
        kwargs = request.get("kwargs", {})
        if not isinstance(args, (list, tuple)) or not isinstance(kwargs, dict):
            raise ValueError("技能能力参数无效")
        if scope is not None:
            if name == FILE_OPERATION and broker is not None and "open" in scope:
                return broker.call(*args, **kwargs)
            function = scope.get(name)
            if callable(function):
                value = function(*args, **kwargs)
                return broker.register(value) if name == "open" else value
            if name not in {"tim_client.call", "tim_client.invoke"} or "cloud_call" not in scope:
                raise RuntimeError(f"技能不允许调用未注册能力: {name}")
        else:
            from .capabilities import load_capability_snapshot
            snapshot = _get_tool_dep(self, "capability_snapshot") or load_capability_snapshot(_get_tool_dep(self, "bot_manager"))
            snapshot.validate_scope(_get_tool_dep(self, "bot_manager"))
            if not snapshot.enabled("cloud", _get_tool_dep(self, "execution_context", "script_skill")):
                raise RuntimeError("云 API 能力已禁用")
        if name == "cloud_call":
            return caller_tool.forward(*args, **kwargs)
        if name == "im_call":
            path = args[0] if args else kwargs.get("path", "")
            payload = args[1] if len(args) > 1 else kwargs.get("payload", {})
            return caller_tool.forward(path, payload or {}, service="im")
        if name == "tim_client.call":
            api_path, payload, timeout = args
            return caller_tool.forward(api_path, payload or {}, service="im")
        if name == "tim_client.invoke":
            service_name, command, payload, _timeout = args
            path = f"{service_name}/{command}" if service_name else command
            return caller_tool.forward(path, payload or {}, service="im")
        if name.startswith("service:"):
            service = name.split(":", 1)[1]
            action_or_path = args[0] if args else kwargs.get("action_or_path", "")
            payload = args[1] if len(args) > 1 else kwargs.get("payload", {})
            return caller_tool.forward(action_or_path, payload or {}, service=service)
        raise RuntimeError(f"技能不允许调用未注册能力: {name}")


    def _run_isolated(self, skill_code: str, args: dict, caller_tool: CloudCallTool, capability_snapshot=None) -> dict:
        from .capabilities import CapabilityContext, CapabilitySession
        context = CapabilityContext(
            _get_tool_dep(self, "bot_id"), _get_tool_dep(self, "bot_manager"),
            _get_tool_dep(self, "tim_client"), cloud_client=_get_tool_dep(self, "cloud_client"),
            approval_requester=_get_tool_dep(self, "approval_requester"),
            kind=_get_tool_dep(self, "execution_context", "script_skill"), snapshot=capability_snapshot or _get_tool_dep(self, "capability_snapshot"),
        )
        def bind_skill_tools(*_args, **_kwargs):
            from .capabilities import build_capability_tools
            return [caller_tool if tool.name == "cloud_call" else tool
                    for tool in build_capability_tools(context)]

        with CapabilitySession(context, tools_builder=bind_skill_tools,
                               shared_files=_get_tool_dep(self, "generated_files")) as session:
            broker = FileCapabilityBroker()
            session.scope.update(_get_tool_dep(self, "extra_scope", {}))
            first_file = len(session.files)
            try:
                result = self._run_script_skill_process(skill_code, args, caller_tool, session, broker)
                if result.get("success") and len(session.files) > first_file:
                    result["files"] = list(session.files[first_file:])
                return result
            finally:
                broker.close_all()


    def _run_script_skill_process(self, skill_code, args, caller_tool, session, broker):
        functions = [name for name, value in session.scope.items() if callable(value)]
        constants = {name: value for name, value in session.scope.items() if not callable(value)}

        context = multiprocessing.get_context("spawn")
        parent_conn, child_conn = context.Pipe()
        process = context.Process(
            target=_skill_worker_entry,
            args=(child_conn, skill_code, args, functions, constants, "cloud_call" in session.scope),
            daemon=True,
        )
        approval_started_at = None
        deadline = 0.0
        previous_approval_callback = _get_tool_dep(caller_tool, "approval_wait_callback")

        def mark_approval_waiting(waiting: bool):
            nonlocal approval_started_at, deadline
            if waiting:
                approval_started_at = time.monotonic()
            elif approval_started_at is not None:
                # Human approval time must not consume the skill deadline. Extend
                # it before the approved call re-checks cancellation, which
                # includes this deadline.
                deadline += time.monotonic() - approval_started_at
                approval_started_at = None

        _register_tool_deps(caller_tool, approval_wait_callback=mark_approval_waiting)
        try:
            process.start()
            child_conn.close()
        except Exception as exc:
            if previous_approval_callback is None:
                _clear_tool_dep(caller_tool, "approval_wait_callback")
            else:
                _register_tool_deps(caller_tool, approval_wait_callback=previous_approval_callback)
            child_conn.close()
            parent_conn.close()
            return {"success": False, "error": f"技能隔离进程启动失败: {exc}"}

        deadline = time.monotonic() + _SKILL_TIMEOUT_SECONDS
        result_message = None
        timed_out = False
        try:
            while time.monotonic() < deadline:
                guard = _get_tool_dep(self, "execution_guard")
                if guard:
                    guard()
                if parent_conn.poll(0.05):
                    message = _rpc_recv(parent_conn)
                    if message.get("kind") == "call":
                        try:
                            from ..runtime_context import capability_cancellation
                            with capability_cancellation(lambda: time.monotonic() >= deadline or not process.is_alive()):
                                value = self._dispatch_skill_rpc(caller_tool, message, scope=session.scope, broker=broker)
                            _rpc_send(parent_conn, {"kind": "response", "ok": True, "value": value})
                        except Exception as exc:
                            _rpc_send(parent_conn, {"kind": "response", "ok": False, "error": str(exc)})
                    elif message.get("kind") == "result":
                        result_message = message
                        break
                if not process.is_alive():
                    while parent_conn.poll():
                        message = _rpc_recv(parent_conn)
                        if message.get("kind") == "result":
                            result_message = message
                    break
            else:
                timed_out = True
        except (EOFError, OSError, ValueError, json.JSONDecodeError) as exc:
            if result_message is None:
                result_message = {"kind": "result", "ok": False, "error": str(exc)}
        finally:
            if previous_approval_callback is None:
                _clear_tool_dep(caller_tool, "approval_wait_callback")
            else:
                _register_tool_deps(caller_tool, approval_wait_callback=previous_approval_callback)
            if timed_out or process.is_alive():
                process.terminate()
                process.join(1.0)
                if process.is_alive() and hasattr(process, "kill"):
                    process.kill()
                    process.join(1.0)
            else:
                process.join(1.0)
            parent_conn.close()

        if timed_out:
            return {"success": False, "error": f"执行技能超时，隔离进程已终止（超过 {_SKILL_TIMEOUT_SECONDS:g} 秒限制）"}
        if not result_message:
            return {"success": False, "error": "技能隔离进程异常退出"}
        if result_message.get("ok"):
            return {"success": True, "result": _safe_rpc_value(result_message.get("value"))}
        return {"success": False, "error": f"执行技能失败: {result_message.get('error', '未知错误')}"}



class ScriptSkillRunner(PythonScriptRunner):
    """Resolve and validate one scoped immutable script skill before execution."""

    def run(self, name: str, kwargs: Any | None = None, *, expected_revision: int | None = None) -> dict:
        if not runtime_is_operator.get():
            return {"success": False, "error": "当前用户缺少 operator 权限，禁止通过 Agent 运行技能"}
        bot_manager = _get_tool_dep(self, "bot_manager")
        bot_id = _get_tool_dep(self, "bot_id")
        from .capabilities import CapabilityPolicyError, load_capability_snapshot
        try:
            snapshot = _get_tool_dep(self, "capability_snapshot") or load_capability_snapshot(bot_manager)
            snapshot.validate_scope(bot_manager)
            if not snapshot.enabled("script_skills"):
                return {"success": False, "error": "技能库能力已禁用"}
        except CapabilityPolicyError as exc:
            return {"success": False, "error": str(exc)}
        skill = bot_manager.get_script_skill(bot_id, name)
        if not skill:
            return {"error": f"未找到技能: {name}"}
        if expected_revision is not None and expected_revision != skill.revision:
            return {"success": False, "error": "脚本技能已更新，请重新载入后调试", "error_code": "revision_conflict"}
        if skill.integrity_status != "verified":
            return {
                "success": False,
                "error": (
                    "技能完整性校验失败："
                    f"{skill.integrity_error or skill.integrity_status}"
                ),
            }

        args = {} if kwargs is None else kwargs
        if isinstance(args, str):
            try:
                args = json.loads(args.strip())
            except Exception:
                try:
                    parsed = ast.literal_eval(args.strip())
                    args = parsed
                except Exception:
                    return {"success": False, "error": "技能参数必须是有效的 JSON 对象"}
        if not isinstance(args, dict):
            return {"success": False, "error": "技能参数必须是 JSON 对象"}

        from core.extensions.contracts import validate_arguments
        try:
            validate_arguments(skill.input_schema, skill.schema_format, args)
        except ValueError as exc:
            return {"success": False, "error": str(exc), "error_code": "invalid_arguments"}

        try:
            _validate_skill_ast(skill.code)
        except (SyntaxError, ValueError) as exc:
            return {"success": False, "error": f"安全拦截：{exc}"}
        except Exception as exc:
            return {"success": False, "error": f"技能代码语法解析失败: {exc}"}

        caller_tool = CloudCallTool(
            approval_requester=_get_tool_dep(self, "approval_requester"),
            bot_manager=bot_manager,
            tim_client=_get_tool_dep(self, "tim_client"),
            cloud_client=_get_tool_dep(self, "cloud_client"),
        )

        def approved_call_guard():
            current = load_capability_snapshot(bot_manager)
            current.validate_scope(bot_manager)
            if not current.enabled("script_skills") or not current.enabled("cloud", "script_skill"):
                raise PermissionError("技能库或云 API 能力已停用")
            if not bot_manager.get_script_skill(bot_id, name):
                raise PermissionError("脚本技能已删除")

        _register_tool_deps(caller_tool, execution_guard=approved_call_guard)
        try:
            return self._run_isolated(skill.code, args, caller_tool, snapshot)
        except (ValueError, RuntimeError) as exc:
            return {"success": False, "error": f"技能能力初始化失败: {exc}"}



class RunScriptSkillTool(ScriptSkillRunner, Tool):
    name = "run_script_skill"
    description = "运行当前智能体已沉淀的某个专属技能。"
    inputs = {
        "name": {
            "type": "string",
            "description": "技能名称"
        },
        "kwargs": {
            "type": "object",
            "description": "传递给该技能的入参字典",
            "nullable": True
        }
    }
    output_type = "object"

    def __init__(self, bot_id: str, bot_manager: BotManager, tim_client: TimClient,
                 cloud_client: Any | None = None, approval_requester: Any | None = None,
                 capability_snapshot: Any | None = None):
        Tool.__init__(self)
        ScriptSkillRunner.__init__(self, bot_id, bot_manager, tim_client, cloud_client,
                                   approval_requester, capability_snapshot)

    def forward(self, name: str, kwargs: Any | None = None) -> dict:
        return self.run(name, kwargs)


class CreateBotTool(Tool):
    name = "create_bot"
    description = (
        "【仅内建全能助手独享特权】创建并孵化新的专属智能体（支持轻量日常对话助手、单业务域助手或全量业务助手）。"
        "当用户要求创建、新增或孵化新的智能体时（如'帮我建一个社群风控官'、'建一个日常闲聊助手'、'建一个 CRM 订单助手'）调用此工具。"
    )
    inputs = {
        "name": {
            "type": "string",
            "description": "智能体名称，例如 '社群风控官', '日常闲聊助手', 'CRM 订单助手'",
        },
        "goal": {
            "type": "string",
            "description": "智能体的主要职责定位与应用场景",
            "nullable": True,
        },
        "service_scope": {
            "type": "string",
            "description": "可选能力范围：'auto'(按名称与目标自动判断)、'none'(轻量对话，免挂业务API与沙箱)、'all'(全量云与OpenAPI业务) 或指定 service_id（如 'live'、'im' 或已导入的 OpenAPI 服务标识）",
            "nullable": True,
        },
        "avatar": {
            "type": "string",
            "description": "智能体头像 Emoji，如 '🛡️', '💬', '📊', '⚡'。若不提供将自动推断",
            "nullable": True,
        },
        "base_prompt": {
            "type": "string",
            "description": "智能体角色设定提示词（聚焦身份定位、语气风格与核心目标，不要写死底层函数名）。若不提供将自动生成",
            "nullable": True,
        },
        "suggested_prompts": {
            "type": "array",
            "description": "可选：为新智能体预设的 3~4 条典型快捷指令",
            "nullable": True,
        },
    }
    output_type = "object"

    def __init__(self, bot_manager: BotManager):
        super().__init__()
        _register_tool_deps(self, bot_manager=bot_manager)

    def forward(
        self,
        name: str,
        goal: str | None = None,
        service_scope: str | None = None,
        avatar: str | None = None,
        base_prompt: str | None = None,
        suggested_prompts: list | None = None,
    ) -> dict:
        clean_name = name.strip()
        if not clean_name:
            return {"success": False, "error": "智能体名称不能为空"}

        bot_manager = _get_tool_dep(self, "bot_manager")
        profile = bot_manager.generate_bot_profile(
            clean_name,
            goal or "",
            service_scope=service_scope,
        )
        target_id = profile["id"]
        # 避免重名 ID 冲突
        if bot_manager.get_bot(target_id):
            target_id = f"{target_id}_{int(time.time()) % 1000}"

        target_avatar = avatar or profile.get("avatar", "🤖")
        target_desc = goal or profile.get("description", "")
        target_prompt = base_prompt or profile.get("base_prompt", "")
        target_suggested = suggested_prompts or profile.get("suggested_prompts", [])
        target_scope = profile.get("service_scope") or "all"

        # 清洗可能存在的 ChatMessage repr
        target_prompt = BotManager.clean_prompt_text(target_prompt)

        try:
            new_bot = bot_manager.create_bot(
                bot_id=target_id,
                name=clean_name,
                avatar=target_avatar,
                description=target_desc,
                base_prompt=target_prompt,
                suggested_prompts=target_suggested,
                service_scope=target_scope,
                owner_id=(None if runtime_user_id.get() == "local" and not runtime_auth_scope.get().issuer and not runtime_auth_scope.get().tenant_id else runtime_user_id.get()),
            )
        except BotIdConflict:
            return {
                "success": False,
                "error": "智能体 ID 已被其他并发请求占用，请重试生成或更换名称",
            }
        except ResourceQuotaExceeded as exc:
            return {"success": False, "error": str(exc)}
        return {
            "success": True,
            "message": f"🎉 专属智能体【{new_bot.name}】创建成功！已成功入驻工作室，可随时在左侧切换或在对话中通过 @{new_bot.name} 进行协同调度。",
            "bot": {
                "id": new_bot.id,
                "name": new_bot.name,
                "avatar": new_bot.avatar,
                "description": new_bot.description,
                "service_scope": new_bot.service_scope,
                "suggested_prompts": new_bot.suggested_prompts,
            },
        }


class ListAgentsTool(Tool):
    name = "list_agents"
    description = "查看当前工作室入驻的所有智能体清单（包含名称、ID、头像、职责定位与技能数），用于发现其他智能体以便进行协同指挥调度。"
    inputs = {}
    output_type = "array"

    def __init__(self, bot_manager: BotManager):
        super().__init__()
        _register_tool_deps(self, bot_manager=bot_manager)

    def forward(self) -> list:
        user_id = runtime_user_id.get()
        bot_manager = _get_tool_dep(self, "bot_manager")
        bots = [
            bot for bot in bot_manager.list_bots(user_id=user_id)
            if runtime_is_admin.get() or bot.get("visibility") == "public" or bot.get("owner_id") == user_id
        ]
        return [
            {
                "id": b["id"],
                "name": b.get("name", ""),
                "avatar": b.get("avatar", "🤖"),
                "description": b.get("description", ""),
                "script_skills_count": b.get("script_skills_count", 0),
                "mention_handle": f"@{b.get('name', '')}"
            }
            for b in bots
        ]


class CallAgentTool(Tool):
    name = "call_agent"
    description = (
        "指挥或协同其他智能体处理专业子任务（智能体协同/调度指挥机制）。"
        "支持通过智能体名称（例如 '社群风控官'、'@社群风控官'）或智能体 ID 定向派发指令。"
        "目标智能体将独立结合其专属系统提示词、长期记忆与工具技能执行该任务，并返回其分析结论与执行产物。"
    )
    inputs = {
        "agent_name": {
            "type": "string",
            "description": "目标智能体名称或 ID，如 '社群风控官', '消息管理员', '@IM巡检官'"
        },
        "task": {
            "type": "string",
            "description": "派发给该智能体的具体任务描述或要求"
        }
    }
    output_type = "string"

    def __init__(
        self,
        bot_id: str,
        bot_manager: BotManager,
        engine: Any | None = None,
        call_chain: list[str] | None = None,
        approval_requester: Any | None = None,
        orchestration_recorder: Any | None = None,
    ):
        super().__init__()
        _register_tool_deps(
            self,
            bot_id=bot_id,
            bot_manager=bot_manager,
            engine=engine,
            call_chain=tuple(call_chain or (bot_id,)),
            approval_requester=approval_requester,
            orchestration_recorder=orchestration_recorder,
        )

    def forward(self, agent_name: str, task: str) -> str:
        bot_id = _get_tool_dep(self, "bot_id")
        bot_manager = _get_tool_dep(self, "bot_manager")
        engine = _get_tool_dep(self, "engine")
        call_chain = _get_tool_dep(self, "call_chain", ())
        approval_requester = _get_tool_dep(self, "approval_requester")
        orchestration_recorder = _get_tool_dep(self, "orchestration_recorder")
        raw_name = (agent_name or "").strip()
        # 剥除各种标点符号、前缀与外包围符: @, #, 【】, [], "", '', 括号等
        clean_name = re.sub(r"^[@#【\[\"'（(]+", "", raw_name)
        clean_name = re.sub(r"[@#】\]\"'）)]+$", "", clean_name).strip()

        # 如果传入了形如 "消息巡检员 (bot_inspector_9870)" 或 "社群风控官(security_bot)"，抽取 ID 或主要名称
        id_match = re.search(r"[\(（]([a-zA-Z0-9_-]+)[\)）]", clean_name)
        explicit_id = id_match.group(1) if id_match else None
        if explicit_id:
            clean_name = re.sub(r"[\(（][a-zA-Z0-9_-]+[\)）]", "", clean_name).strip()

        all_bots = [
            bot for bot in bot_manager.list_bots(user_id=runtime_user_id.get())
            if runtime_is_admin.get() or bot.get("visibility") == "public" or bot.get("owner_id") == runtime_user_id.get()
        ]
        target_bot = None

        # 1. 显式 ID 匹配
        if explicit_id:
            cand = bot_manager.get_bot(explicit_id)
            active_scope = runtime_auth_scope.get()
            if (
                cand
                and BotManager.bot_scope_matches(
                    cand,
                    issuer=active_scope.issuer,
                    tenant_id=active_scope.tenant_id,
                )
                and (
                    runtime_is_admin.get()
                    or cand.visibility == "public"
                    or cand.owner_id == runtime_user_id.get()
                )
            ):
                target_bot = cand

        # 2. 精确 ID 或名称匹配
        if not target_bot:
            for b in all_bots:
                b_id = b.get("id", "")
                b_name = b.get("name", "")
                if b_id == clean_name or b_name == clean_name or b_name.lower() == clean_name.lower():
                    target_bot = bot_manager.get_bot(b_id)
                    break

        # 3. 子串双向包含匹配 (如 "风控官" in "社群风控官", "巡检" in "消息巡检员")
        if not target_bot and clean_name:
            for b in all_bots:
                b_id = b.get("id", "")
                b_name = b.get("name", "")
                if clean_name in b_name or b_name in clean_name or clean_name.lower() in b_id.lower():
                    target_bot = bot_manager.get_bot(b_id)
                    break

        # 4. 跨语种分词相关性匹配 (复用 context_assembly 分词能力，要求正向词汇重合)
        if not target_bot and len(clean_name) >= 2:
            from .context_assembly import tokenize_for_relevance

            q_tokens = tokenize_for_relevance(clean_name)
            if q_tokens:
                best_bot = None
                best_score = 0.0
                for b in all_bots:
                    if b.get("id") == bot_id:
                        continue
                    candidate_text = f"{b.get('id', '')} {b.get('name', '')} {b.get('description', '')}"
                    overlap = q_tokens & tokenize_for_relevance(candidate_text)
                    if not overlap or not any(len(tok) >= 2 for tok in overlap):
                        continue
                    score = sum(2.0 if len(tok) >= 2 else 0.25 for tok in overlap)
                    if score > best_score:
                        best_score = score
                        best_bot = b
                if best_bot and best_score >= 1.0:
                    target_bot = bot_manager.get_bot(best_bot.get("id", ""))

        if not target_bot:
            available = ", ".join([f"【{b.get('name', '')}】" for b in all_bots])
            return f"❌ 未能通过「{agent_name}」识别到对应智能体。当前团队入驻的智能体伙伴有：{available}。请告知目标智能体名称。"

        if target_bot.id == bot_id:
            return f"⚠️ 智能体「{target_bot.name}」即为当前智能体自身，无需通过 call_agent 自调用，请直接在当前流程中执行该任务。"

        if not engine:
            return f"⚠️ 系统执行引擎未就绪，无法派发给智能体【{target_bot.name}】。"

        t0 = time.time()
        caller_bot = bot_manager.get_bot(bot_id)
        caller_name = caller_bot.name if caller_bot else bot_id

        try:
            snapshot = _get_tool_dep(self, "capability_snapshot")
            snapshot_kwargs = {"capability_snapshot": snapshot} if snapshot is not None else {}
            result = engine.execute_subtask(
                caller_bot_id=bot_id,
                target_bot_id=target_bot.id,
                task=task,
                call_chain=list(call_chain),
                approval_requester=approval_requester,
                orchestration_recorder=orchestration_recorder,
                **snapshot_kwargs,
            )
            elapsed = round(time.time() - t0, 2)
            preview = result.strip()
            if len(preview) > 160:
                preview = preview[:160] + "..."

            record = {
                "caller_bot_id": bot_id,
                "caller_bot_name": caller_name,
                "target_bot_id": target_bot.id,
                "target_bot_name": target_bot.name,
                "target_avatar": target_bot.avatar or "🤖",
                "task": task,
                "status": "success",
                "result_preview": preview,
                "elapsed_seconds": elapsed,
                "timestamp": time.strftime("%H:%M:%S"),
                "owner_id": runtime_user_id.get()
            }
            if orchestration_recorder:
                orchestration_recorder(record)
            elif hasattr(engine, "record_orchestration"):
                engine.record_orchestration(record)

            return (
                f"🤖【{target_bot.name}】执行与协同反馈：\n\n"
                f"{result.strip()}\n"
            )
        except Exception as e:
            elapsed = round(time.time() - t0, 2)
            err_msg = str(e)
            record = {
                "caller_bot_id": bot_id,
                "caller_bot_name": caller_name,
                "target_bot_id": target_bot.id,
                "target_bot_name": target_bot.name,
                "target_avatar": target_bot.avatar or "🤖",
                "task": task,
                "status": "error",
                "result_preview": f"异常: {err_msg}",
                "elapsed_seconds": elapsed,
                "timestamp": time.strftime("%H:%M:%S"),
                "owner_id": runtime_user_id.get()
            }
            if orchestration_recorder:
                orchestration_recorder(record)
            elif hasattr(engine, "record_orchestration"):
                engine.record_orchestration(record)

            return f"❌ 调度智能体【{target_bot.name}】执行子任务时发生异常: {err_msg}"


class ReadFileTool(Tool):
    name = "read_file"
    description = "读取当前智能体产出物目录中的文本、代码、文档（DOCX/PDF/TXT/CSV/JSON/LOG）或已上传附件。只接受该目录内的文件名或绝对路径。"
    inputs = {
        "file_path": {
            "type": "string",
            "description": "当前智能体产出物目录内的文件名或绝对路径"
        },
        "max_chars": {
            "type": "integer",
            "description": "最大读取字符数，默认 4000",
            "nullable": True
        }
    }
    output_type = "string"

    def __init__(self, bot_id: str | None = None, bot_manager: BotManager | None = None):
        super().__init__()
        _register_tool_deps(self, bot_id=bot_id, bot_manager=bot_manager)

    @staticmethod
    def _is_inside_root(root: str, candidate: str) -> bool:
        try:
            return os.path.commonpath([root, candidate]) == root
        except ValueError:
            return False

    def _resolve_readable_path(self, file_path: str) -> str | None:
        """只解析当前智能体已登记的文件，拒绝宿主机路径与目录遍历。"""
        bot_id = _get_tool_dep(self, "bot_id")
        bot_manager = _get_tool_dep(self, "bot_manager")
        if not bot_id or not bot_manager:
            return None
        uploads_dir = os.path.realpath(bot_manager._uploads_dir(bot_id))
        raw = file_path.strip()
        basename = os.path.basename(raw)
        if not basename or basename in {".", ".."}:
            return None
        registered_names = {
            str(item["name"])
            for item in bot_manager.list_bot_files(bot_id)
            if item.get("name")
        }
        if basename not in registered_names:
            return None
        if os.path.isabs(raw):
            candidate = os.path.realpath(raw)
            if self._is_inside_root(uploads_dir, candidate) and os.path.isfile(candidate):
                return candidate
        direct = os.path.realpath(os.path.join(uploads_dir, basename))
        if self._is_inside_root(uploads_dir, direct) and os.path.isfile(direct):
            return direct
        return None

    def forward(self, file_path: str, max_chars: int | None = 4000) -> str:
        if max_chars is None:
            limit = DEFAULT_READ_FILE_CHARS
        elif isinstance(max_chars, bool) or not isinstance(max_chars, int):
            return f"❌ max_chars 必须是 1 到 {MAX_READ_FILE_CHARS} 之间的整数"
        elif max_chars < 1 or max_chars > MAX_READ_FILE_CHARS:
            return f"❌ max_chars 必须是 1 到 {MAX_READ_FILE_CHARS} 之间的整数"
        else:
            limit = max_chars
        path = self._resolve_readable_path(file_path)
        if not path:
            return f"❌ 文件不存在: '{file_path}'"

        from .file_parser import (
            get_file_category_and_type,
            parse_file_summary,
            read_text_with_encoding,
        )
        cat, ftype = get_file_category_and_type(os.path.basename(path))
        if ftype == "docx":
            try:
                from .file_parser import validate_zip_archive
                validate_zip_archive(path)
                import docx
                doc = docx.Document(path)
                paras = [p.text for p in doc.paragraphs if p.text]
                full_text = "\n\n".join(paras)
                if len(full_text) > limit:
                    return full_text[:limit] + f"\n\n[... DOCX 内容已截断，共读取前 {limit} 字符]"
                return full_text or "文档内容为空。"
            except Exception as e:
                return f"读取 DOCX 失败: {e!s}"
        elif ftype == "pdf":
            try:
                from .file_parser import MAX_PDF_FILE_BYTES, MAX_PDF_PAGES
                if os.path.getsize(path) > MAX_PDF_FILE_BYTES:
                    return (
                        "读取 PDF 失败: PDF 文件超过 "
                        f"{MAX_PDF_FILE_BYTES // (1024 * 1024)} MiB 限制"
                    )
                import pypdf
                reader = pypdf.PdfReader(path)
                if len(reader.pages) > MAX_PDF_PAGES:
                    return f"读取 PDF 失败: PDF 页数超过 {MAX_PDF_PAGES} 页限制"
                pages_text = []
                total_chars = 0
                for page in reader.pages:
                    page_text = page.extract_text() or ""
                    if not page_text:
                        continue
                    remaining = limit - total_chars
                    if remaining <= 0:
                        break
                    pages_text.append(page_text[:remaining])
                    total_chars += min(len(page_text), remaining)
                full_text = "\n\n".join(pages_text)
                if len(full_text) > limit:
                    return full_text[:limit] + f"\n\n[... PDF 内容已截断，共读取前 {limit} 字符]"
                return full_text or "PDF 内容为空或仅包含扫描图片。"
            except Exception as e:
                return f"读取 PDF 失败: {e!s}"
        elif ftype in ("xlsx", "xls", "csv"):
            summary_info = parse_file_summary(path, os.path.basename(path))
            return summary_info.get("summary", "")

        text = read_text_with_encoding(path, max_chars=limit)
        return text or "文件内容为空。"


class ListFilesTool(Tool):
    name = "list_files"
    description = "列出当前智能体作用域内可读取的上传文件和产出文件，仅返回文件名、大小、类型、时间与历史引用状态。"
    inputs = {}
    output_type = "array"

    def __init__(self, bot_id: str, bot_manager: BotManager):
        super().__init__()
        _register_tool_deps(self, bot_id=bot_id, bot_manager=bot_manager)

    def forward(self) -> list[dict[str, Any]]:
        bot_manager = _get_tool_dep(self, "bot_manager")
        bot_id = _get_tool_dep(self, "bot_id")
        files = bot_manager.list_bot_files(bot_id)
        return [
            {
                key: item[key]
                for key in (
                    "name",
                    "original_name",
                    "size",
                    "size_formatted",
                    "category",
                    "type",
                    "created_at",
                    "is_referenced",
                )
                if key in item
            }
            for item in files
        ]


class SearchKnowledgeTool(Tool):
    name = "search_knowledge"
    description = (
        "在当前智能体挂载的企业私有知识库、运维手册与业务规范中检索相关文档段落。"
        "当遇到腾讯云 IM 错误排查规范、特定内部群规、违规处置流程、网络故障排查 SOP 或私有配置要求时，调用此工具获取精准规范依据。"
    )
    inputs = {
        "query": {
            "type": "string",
            "description": "检索关键词或问题描述，例如 '解散群规范', '错误码10007排查', '敏感词处置流程'"
        }
    }
    output_type = "string"

    def __init__(
        self,
        bot_id: str,
        rag_mgr: Any | None = None,
        allow_private_knowledge: bool = True,
    ):
        super().__init__()
        from .rag_manager import rag_manager
        _register_tool_deps(
            self,
            bot_id=bot_id,
            rag_mgr=rag_mgr or rag_manager,
            allow_private_knowledge=allow_private_knowledge,
        )

    def forward(self, query: str) -> str:
        if not _get_tool_dep(self, "allow_private_knowledge", True):
            return "当前公共智能体不提供企业私有知识库检索。"
        bot_id = _get_tool_dep(self, "bot_id")
        rag_mgr = _get_tool_dep(self, "rag_mgr")
        results = rag_mgr.search(bot_id, query, top_k=4)
        if not results:
            return f"未在企业知识库中检索到与「{query}」相关的文档段落。请尝试更通用的关键词或查阅官方接口文档。"

        lines = [f"🔍 在企业私有知识库中找到 {len(results)} 条相关依据：\n"]
        for idx, r in enumerate(results, 1):
            lines.append(f"【{idx}】《{r.get('doc_name')}》- {r.get('title')} (匹配度: {r.get('score')}):")
            lines.append(f"{r.get('content')}\n")
        return "\n".join(lines)


class AskUserTool(Tool):
    name = "ask_user"
    description = (
        "向发起本轮对话的用户提出 1-4 个选择题，并暂停执行直到用户作答（最长等待 5 分钟，每轮最多 3 次）。"
        "使用场景：缺少无法自行查询或合理假设的关键信息；存在多个合理方案且选错代价高；需要用户偏好；"
        "用户明确要求访谈、拷问方案或逐轮问答（包括技能包要求提问后等待回答）。"
        "访谈问题应通过此工具展示并等待回答，不要仅在最终回复里列出问卷。"
        "能通过工具、文档或稳妥默认值解决的问题不要问；不要用它确认高危操作（高危操作有独立审批）；"
        "绝不能用它收集密码、令牌、密钥等凭据。"
        "每题提供 2-4 个互斥且具体的选项，推荐项放在第一位并设 recommended=true；"
        "question 只写不带题号的简短题干，不要在题干中重复列出选项或选项说明。"
        "选项名称只放 options[].label，不带①②或1、2等序号；取舍说明只放 options[].description。"
        "界面会自动显示题号和独立选项。"
        "界面会自动提供“其他”自由输入，不要自行添加“其他”选项。"
        "返回 dict：status 为 answered、skipped、replied、timeout、cancelled 或 unavailable；"
        "answers 为 [{question_id, question, selected: [选项文字], other}]；text 为用户直接回复的文字；message 为后续处理建议。"
        "收到 skipped、timeout 或 unavailable 时，本次运行停止追问，未回答事项继续待确认；"
        "只能整理带有明确假设的草案，不能当作用户同意或定案。后续新运行补答后可继续访谈。"
    )
    inputs = {
        "questions": {
            "type": "array",
            "description": (
                "问题列表，每项为 {'question': 不含题号和选项列表的简短题干, 'header': 可选的不超过 12 字短标签, "
                "'options': [{'label': 选项文字, 'description': 可选的取舍说明, 'recommended': 可选布尔}], "
                "'multi_select': 可选布尔，默认单选}"
            ),
        }
    }
    output_type = "object"

    def __init__(self, question_requester: Any | None = None, interaction_recorder: Any | None = None):
        super().__init__()
        _register_tool_deps(
            self,
            question_requester=question_requester,
            interaction_recorder=interaction_recorder,
        )

    def forward(self, questions: Any) -> dict:
        from .questions import (
            DEFAULT_QUESTION_TIMEOUT_SECONDS,
            build_tool_result,
            new_question_set_id,
            normalize_questions,
        )

        if isinstance(questions, str):
            with suppress(ValueError):
                questions = json.loads(questions)
        # Malformed questions raise so the model sees the reason and can fix
        # the call; nothing is shown to the user in that case.
        normalized = normalize_questions(questions)
        requester = _get_tool_dep(self, "question_requester")
        if not requester:
            return build_tool_result("unavailable")
        question_id = new_question_set_id()
        response = requester({
            "question_id": question_id,
            "questions": normalized,
            "timeout_seconds": DEFAULT_QUESTION_TIMEOUT_SECONDS,
        }) or {}
        status = response.get("status") if isinstance(response, dict) else None
        if status not in {"answered", "skipped", "replied", "timeout", "cancelled", "unavailable"}:
            status = "unavailable"
        result = build_tool_result(
            status,
            answers=response.get("answers"),
            text=response.get("text"),
            message=response.get("message"),
        )
        recorder = _get_tool_dep(self, "interaction_recorder")
        if recorder and status != "unavailable":
            with suppress(Exception):
                recorder({
                    "kind": "question",
                    "question_id": question_id,
                    "questions": normalized,
                    "status": status,
                    "answers": result["answers"],
                    "text": result["text"],
                    "resolved_at": time.time(),
                })
        return result


def build_bot_tools(
    bot_id: str,
    bot_manager: BotManager,
    tim_client: TimClient,
    engine: Any | None = None,
    call_chain: list[str] | None = None,
    approval_requester: Any | None = None,
    cloud_client: Any | None = None,
    orchestration_recorder: Any | None = None,
    include_knowledge_tool: bool = True,
    *,
    capability_snapshot=None,
    capability_context: str = "agent",
    question_requester: Any | None = None,
    interaction_recorder: Any | None = None,
) -> list[Tool]:
    """Compatibility entry point; registration and policy belong to the catalog."""
    from .capabilities import CapabilityContext, build_capability_tools

    return build_capability_tools(CapabilityContext(
        bot_id, bot_manager, tim_client, cloud_client=cloud_client, engine=engine,
        call_chain=call_chain, approval_requester=approval_requester,
        orchestration_recorder=orchestration_recorder,
        include_knowledge_tool=include_knowledge_tool,
        kind=capability_context, snapshot=capability_snapshot,
        question_requester=question_requester, interaction_recorder=interaction_recorder,
    ))
