"""Reviewed Python policies. Dependency defaults must not silently widen them."""

import ast
import importlib
from types import MappingProxyType

AGENT_IMPORTS = (
    "collections", "csv", "datetime", "itertools", "json", "math", "queue",
    "random", "re", "stat", "statistics", "time", "unicodedata",
)
# Preserve the locked evaluator's historical baseline for low-level callers
# passing [], but do not inherit new defaults from future dependency versions.
AGENT_BASE_IMPORTS = tuple(name for name in AGENT_IMPORTS if name not in {"csv", "json"})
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

    class _GuardedLocalPythonExecutor(LocalPythonExecutor):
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
    # list as well, so a dependency upgrade cannot add an unreviewed module.
    evaluator = _GuardedLocalPythonExecutor(list(imports), **kwargs)
    evaluator.authorized_imports = list(dict.fromkeys((*AGENT_BASE_IMPORTS, *imports)))
    return evaluator
