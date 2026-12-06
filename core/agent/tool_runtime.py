"""Private dependency storage shared by agent tool modules."""

from __future__ import annotations

import weakref
from typing import Any

_TOOL_DEPS: weakref.WeakKeyDictionary[Any, dict[str, Any]] = weakref.WeakKeyDictionary()


def _register_tool_deps(tool: Any, **deps: Any) -> None:
    current = _TOOL_DEPS.get(tool)
    if current is None:
        current = {}
        _TOOL_DEPS[tool] = current
    current.update({name: value for name, value in deps.items() if value is not None})


def _get_tool_dep(tool: Any, name: str, default: Any = None) -> Any:
    return _TOOL_DEPS.get(tool, {}).get(name, default)


def _clear_tool_dep(tool: Any, name: str) -> None:
    deps = _TOOL_DEPS.get(tool)
    if deps is not None:
        deps.pop(name, None)
