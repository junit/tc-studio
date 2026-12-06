"""TC Studio runtime namespace and deployment configuration."""

from __future__ import annotations

from collections.abc import Mapping
import os
from typing import Any


APP_DISPLAY_NAME = "TC Studio"
APP_SLUG = "tc-studio"

CANONICAL_ENV_PREFIX = "TC_STUDIO_"

CANONICAL_DATABASE_FILENAME = "tc_studio.sqlite3"

def canonical_env_name(name: str) -> str:
    """Return the canonical ``TC_STUDIO_*`` name for a setting."""

    value = str(name).strip()
    if value.startswith(CANONICAL_ENV_PREFIX):
        return value
    return CANONICAL_ENV_PREFIX + value


def _non_blank(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value)
    return text if text.strip() else None


def get_env(
    name: str,
    *,
    default: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> str | None:
    """Read one application-owned setting from the canonical namespace."""

    environment = os.environ if environ is None else environ
    canonical = canonical_env_name(name)
    return _non_blank(environment.get(canonical)) or default


def set_default_env(name: str, value: str) -> None:
    """Set a canonical default only when it is not already configured."""

    if get_env(name) is None:
        os.environ.setdefault(canonical_env_name(name), value)
