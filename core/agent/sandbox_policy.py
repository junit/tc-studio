"""Reviewed Python policies. Dependency defaults must not silently widen them."""

import ast
import importlib
from typing import Any
from types import (
    AsyncGeneratorType,
    CodeType,
    CoroutineType,
    FrameType,
    GeneratorType,
    MappingProxyType,
    ModuleType,
    TracebackType,
)

AGENT_IMPORTS = (
    "base64", "bisect", "collections", "copy", "csv", "datetime",
    "decimal", "difflib", "hashlib", "heapq", "hmac", "itertools",
    "json", "math", "queue", "random", "re", "stat", "statistics",
    "textwrap", "time", "unicodedata",
)
# Preserve the locked evaluator's historical baseline for low-level callers
# passing [], but do not inherit new defaults from future dependency versions.
AGENT_BASE_IMPORTS = (
    "collections", "datetime", "itertools", "math", "queue",
    "random", "re", "stat", "statistics", "time", "unicodedata",
)
# Pure-data built-ins audited to expose no file/network/frame introspection.
SAFE_EXTRA_BUILTINS = MappingProxyType({
    "bin": bin,
    "bytearray": bytearray,
    "bytes": bytes,
    "format": format,
    "frozenset": frozenset,
    "hex": hex,
    "oct": oct,
    "repr": repr,
    "slice": slice,
})
# Pure standard-library modules preloaded into evaluator state ONLY when also
# present in evaluator.authorized_imports. Never widens the import allowlist.
PRELOADED_SAFE_MODULES = ("json", "re", "math", "datetime", "time", "csv")
SKILL_MODULE_ATTRIBUTES = MappingProxyType({
    "csv": frozenset({"reader", "writer", "DictReader", "DictWriter", "QUOTE_ALL", "QUOTE_MINIMAL"}),
    "datetime": frozenset({"datetime", "date", "time", "timedelta", "timezone"}),
    "json": frozenset({"dumps", "loads", "dump", "load", "JSONDecodeError"}),
    "math": frozenset({"ceil", "floor", "sqrt", "pi", "fabs", "isfinite", "isnan"}),
    "random": frozenset({"randint", "randrange", "choice", "choices", "sample", "shuffle", "random", "uniform"}),
    "re": frozenset({"compile", "match", "search", "sub", "findall", "split", "escape", "IGNORECASE"}),
    "time": frozenset({"time", "sleep", "strftime", "localtime", "gmtime"}),
})
SKILL_IMPORTS = frozenset(SKILL_MODULE_ATTRIBUTES)

# Frame, generator, coroutine, traceback and function introspection attributes
# do not use dunder names, so dunder-only filters miss them.
BLOCKED_INTROSPECTION_ATTRIBUTES = frozenset({
    "gi_frame", "gi_code", "gi_yieldfrom",
    "cr_frame", "cr_code", "cr_await",
    "ag_frame", "ag_code", "ag_await",
    "tb_frame", "tb_next",
    "f_back", "f_builtins", "f_code", "f_globals", "f_locals", "f_trace",
    "co_consts", "func_globals", "func_code", "im_func", "im_self", "im_class",
})

_BLOCKED_INTROSPECTION_TYPES = (
    FrameType,
    CodeType,
    TracebackType,
    GeneratorType,
    CoroutineType,
    AsyncGeneratorType,
    ModuleType,
)
_SENTINEL = object()


def _is_blocked_attr_name(name: str) -> bool:
    return (
        name in BLOCKED_INTROSPECTION_ATTRIBUTES
        or name.startswith("_")
        or (name.startswith("__") and name.endswith("__"))
    )


def _safe_getattr(obj: Any, name: str, default: Any = _SENTINEL):
    from smolagents.local_python_executor import InterpreterError

    if not isinstance(name, str):
        raise InterpreterError("getattr 属性名必须是字符串")
    if isinstance(obj, _BLOCKED_INTROSPECTION_TYPES):
        raise InterpreterError(f"安全拦截：禁止对内部运行时对象调用 getattr('{name}')")
    if _is_blocked_attr_name(name):
        raise InterpreterError(f"安全拦截：禁止访问内省或私有属性 '{name}'")
    try:
        value = getattr(obj, name)
    except AttributeError:
        if default is not _SENTINEL:
            return default
        raise
    if isinstance(value, _BLOCKED_INTROSPECTION_TYPES):
        raise InterpreterError(f"安全拦截：禁止通过 getattr 获取内部运行时对象 '{name}'")
    return value


def _safe_hasattr(obj: Any, name: str) -> bool:
    try:
        _safe_getattr(obj, name)
        return True
    except AttributeError:
        return False


def _blocked_setattr(*_args, **_kwargs):
    from smolagents.local_python_executor import InterpreterError

    raise InterpreterError("安全拦截：禁止在沙箱中调用 setattr")


def harden_static_tools(static_tools: dict | None) -> dict:
    """Replace dunder-only getattr/hasattr/setattr and inject safe pure builtins."""
    if static_tools is None:
        return {}
    for name, fn in SAFE_EXTRA_BUILTINS.items():
        static_tools.setdefault(name, fn)
    static_tools["getattr"] = _safe_getattr
    static_tools["hasattr"] = _safe_hasattr
    static_tools["setattr"] = _blocked_setattr
    static_tools.pop("delattr", None)
    return static_tools


# Non-essential math shortcuts and pure data builtins frequently shadowed by
# script variables (e.g. `exp`, `log`, `format`, `filter`, `type`, `min`, `max`).
SHADOWABLE_BASE_TOOLS: frozenset[str] = frozenset(
    {
        "acos",
        "asin",
        "atan",
        "atan2",
        "ceil",
        "cos",
        "degrees",
        "exp",
        "filter",
        "floor",
        "format",
        "log",
        "map",
        "max",
        "min",
        "next",
        "radians",
        "sin",
        "slice",
        "sqrt",
        "sum",
        "tan",
        "type",
    }
)


def _wrap_shadowable_builtin(fn: Any) -> Any:
    """Wrap C builtins moved into custom_tools so evaluate_call accepts them."""
    import builtins
    import inspect

    if inspect.getmodule(fn) is builtins and inspect.isbuiltin(fn):
        def _shadowable_wrapper(*args: Any, **kwargs: Any) -> Any:
            return fn(*args, **kwargs)

        return _shadowable_wrapper
    return fn


def split_shadowable_tools(
    static_tools: dict | None,
    custom_tools: dict | None = None,
) -> tuple[dict, dict]:
    """Keep security/business tools immutable while allowing safe builtin shadowing."""
    hardened = harden_static_tools(static_tools)
    target_custom = custom_tools if custom_tools is not None else {}
    from smolagents import local_python_executor as lpe

    base_tools = getattr(lpe, "BASE_PYTHON_TOOLS", {}) or {}
    for name in list(hardened):
        if name not in SHADOWABLE_BASE_TOOLS:
            continue
        val = hardened[name]
        # Never move an explicitly injected business tool/function whose name
        # happens to collide with a shadowable builtin.
        is_builtin_default = (
            (name in base_tools and val is base_tools[name])
            or (name in SAFE_EXTRA_BUILTINS and val is SAFE_EXTRA_BUILTINS[name])
        )
        if is_builtin_default:
            hardened.pop(name, None)
            target_custom.setdefault(name, _wrap_shadowable_builtin(val))
    return hardened, target_custom


def _patch_local_python_executor() -> None:
    """Propagate loop/return control-flow exceptions past sandboxed try/except blocks."""
    from smolagents import local_python_executor as lpe

    if getattr(lpe, "_tim_control_flow_patched", False):
        return

    control_flow_types = tuple(
        cls
        for attr in ("BreakException", "ContinueException", "ReturnException", "FinalAnswerException")
        if isinstance((cls := getattr(lpe, attr, None)), type) and issubclass(cls, BaseException)
    )
    if not control_flow_types:
        lpe._tim_control_flow_patched = True
        return

    def _safe_evaluate_try(
        try_node: ast.Try,
        state: dict[str, Any],
        static_tools: dict[str, Any],
        custom_tools: dict[str, Any],
        authorized_imports: list[str],
    ) -> None:
        try:
            for stmt in try_node.body:
                lpe.evaluate_ast(stmt, state, static_tools, custom_tools, authorized_imports)
        except control_flow_types:
            raise
        except Exception as exc:
            matched = False
            for handler in try_node.handlers:
                if handler.type is None or isinstance(
                    exc,
                    lpe.evaluate_ast(
                        handler.type,
                        state,
                        static_tools,
                        custom_tools,
                        authorized_imports,
                    ),
                ):
                    matched = True
                    if handler.name:
                        state[handler.name] = exc
                    for stmt in handler.body:
                        lpe.evaluate_ast(stmt, state, static_tools, custom_tools, authorized_imports)
                    break
            if not matched:
                raise exc
        else:
            if try_node.orelse:
                for stmt in try_node.orelse:
                    lpe.evaluate_ast(stmt, state, static_tools, custom_tools, authorized_imports)
        finally:
            if try_node.finalbody:
                for stmt in try_node.finalbody:
                    lpe.evaluate_ast(stmt, state, static_tools, custom_tools, authorized_imports)

    lpe.evaluate_try = _safe_evaluate_try
    lpe._tim_control_flow_patched = True


def reject_blocked_introspection(code: str) -> None:
    """Reject non-dunder frame/code introspection attributes before evaluation."""
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr in BLOCKED_INTROSPECTION_ATTRIBUTES:
            raise ValueError(f"安全拦截：禁止访问运行时内省属性 '{node.attr}'")


def create_local_evaluator(imports, **kwargs):
    from smolagents.local_python_executor import InterpreterError, LocalPythonExecutor

    _patch_local_python_executor()

    class _GuardedLocalPythonExecutor(LocalPythonExecutor):
        def send_tools(self, tools):
            super().send_tools(tools)
            split_shadowable_tools(self.static_tools, self.custom_tools)

        def __call__(self, code_action: str):
            try:
                reject_blocked_introspection(code_action)
            except ValueError as exc:
                raise InterpreterError(str(exc)) from exc
            for mod_name in PRELOADED_SAFE_MODULES:
                if mod_name in self.authorized_imports and mod_name not in self.state:
                    self.state[mod_name] = importlib.import_module(mod_name)
            return super().__call__(code_action)

    # LocalPythonExecutor adds BASE_BUILTIN_MODULES itself. Replace its resolved
    # list with an immutable tuple so runtime introspection cannot mutate it.
    evaluator = _GuardedLocalPythonExecutor(list(imports), **kwargs)
    evaluator.authorized_imports = tuple(dict.fromkeys((*AGENT_BASE_IMPORTS, *imports)))
    if getattr(evaluator, "static_tools", None) is not None:
        split_shadowable_tools(evaluator.static_tools, evaluator.custom_tools)
    return evaluator
