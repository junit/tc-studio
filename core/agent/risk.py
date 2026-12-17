"""Shared high-risk API classification and confirmation helpers.

Classification follows a three-layer architecture:
1. Declarative API metadata (`is_destructive` / `risk_level`) on resolved catalog/class entries.
2. Explicit canonical high-risk actions for non-destructive-verb operations
   (privilege changes, mass broadcasts, global muting) identified by canonical path/command.
3. CamelCase & delimiter-aware lexical token matching for destructive verbs (fail-closed
   safety net for uncatalogued future actions) and token-aware configurable keywords.
"""

from __future__ import annotations

import re
from typing import Any, Iterable

from .constants import HIGH_RISK_API_KEYWORDS

# Canonical actions whose blast radius or irreversibility is high even though their
# command names do not start with a standard destructive verb (no opaque numeric doc IDs).
HIGH_RISK_CANONICAL_ACTIONS = frozenset(
    {
        "change_group_owner",
        "modify_admin",
        "setnospeaking",
        "push_all_member",
        "all_member_push",
        "im_push/all_member_push",
    }
)

# Exact word tokens matched on split identifier components (CamelCase / snake_case / slash).
_DESTRUCTIVE_VERBS = frozenset(
    {
        "delete",
        "destroy",
        "clear",
        "clean",
        "drop",
        "forbid",
        "recall",
        "withdraw",
        "kick",
        "ban",
        "remove",
        "close",
    }
)

# Unseparated compound identifiers (e.g. droplivestream, admin_msgwithdraw) may
# concatenate unambiguous >=4-char destructive verbs without underscores/CamelCase.
_COMPOUND_DESTRUCTIVE_VERBS = (
    "delete",
    "destroy",
    "clear",
    "clean",
    "drop",
    "forbid",
    "recall",
    "withdraw",
    "remove",
)

# Read-only leading verbs never trigger heuristic matches when ambiguous tokens
# (e.g. Bandwidth vs ban, unban_group_member) appear in later noun phrases.
_READ_ONLY_VERBS = frozenset(
    {"describe", "get", "query", "list", "search", "fetch", "pull", "check"}
)

# Compatibility export summarizing recognized lexical markers (no duplicates).
HIGH_RISK_NAME_MARKERS = tuple(sorted(_DESTRUCTIVE_VERBS | HIGH_RISK_CANONICAL_ACTIONS))

_CAMEL_BOUNDARY_1 = re.compile(r"([a-z0-9])([A-Z])")
_CAMEL_BOUNDARY_2 = re.compile(r"([A-Z]+)([A-Z][a-z])")
_TOKEN_SPLIT_RE = re.compile(r"[^a-zA-Z0-9]+")


def _tokenize_identifier(raw: str) -> list[str]:
    """Split CamelCase, slash, and snake/kebab identifiers into lowercase word tokens."""
    if not raw:
        return []
    expanded = _CAMEL_BOUNDARY_2.sub(r"\1_\2", _CAMEL_BOUNDARY_1.sub(r"\1_\2", str(raw)))
    return [tok.lower() for tok in _TOKEN_SPLIT_RE.split(expanded) if tok]


def _action_tokens(target_name: str, api_meta: Any | None = None) -> list[str]:
    """Return word tokens for the terminal command/action segment of an API."""
    raw_action = (
        (getattr(api_meta, "command", None) if api_meta else None)
        or (getattr(api_meta, "action", None) if api_meta else None)
        or target_name
    )
    segment = str(raw_action or "").strip().rsplit("/", 1)[-1]
    return _tokenize_identifier(segment)


def _raw_identities(target_name: str, api_meta: Any | None = None) -> list[str]:
    """Collect original-cased identifier strings (excluding localized display names)."""
    values: list[str] = [str(target_name or "")]
    if api_meta is not None:
        for attr in ("api_id", "command", "action", "full_command"):
            val = getattr(api_meta, attr, "")
            if val:
                values.append(str(val))
        service = str(getattr(api_meta, "service_name", "") or "")
        command = str(getattr(api_meta, "command", "") or "")
        if service and command:
            values.append(f"{service}/{command}")
    return [v.strip() for v in values if v and v.strip()]


def _has_contiguous_tokens(haystack: list[str], needle: list[str]) -> bool:
    if not needle or len(needle) > len(haystack):
        return False
    span = len(needle)
    return any(haystack[i : i + span] == needle for i in range(len(haystack) - span + 1))


def _matches_configured_keyword(
    keyword: str,
    identities: list[str],
    tokenized_identities: list[list[str]],
) -> bool:
    """Match a configured keyword using canonical equality, token sequences, or long stems."""
    if keyword in identities:
        return True
    kw_tokens = _tokenize_identifier(keyword)
    if not kw_tokens:
        return False
    if len(kw_tokens) == 1:
        tok = kw_tokens[0]
        for ident_tokens in tokenized_identities:
            if tok in ident_tokens:
                return True
            if len(tok) >= 5 and any(
                ident_tok.startswith(tok) or ident_tok.endswith(tok)
                for ident_tok in ident_tokens
            ):
                return True
        return False
    return any(_has_contiguous_tokens(ident_tokens, kw_tokens) for ident_tokens in tokenized_identities)


def resolve_api(target_name: str) -> Any | None:
    from ..cloud_policy import resolve_cloud_api

    return resolve_cloud_api(target_name)


def api_identities(target_name: str, api_meta: Any | None = None) -> list[str]:
    """Return all stable names for an API, including the submitted alias."""
    values: list[str] = [str(target_name or "")]
    if api_meta is not None:
        # A bare service name must not be an approval identity: accepting
        # ``approved_high_risk_paths=["live"]`` would blanket-approve every
        # destructive action in the live service.  The service is retained
        # only as part of the canonical ``service/command`` paths below.
        for attr in (
            "api_id",
            "command",
            "action",
            "name",
            "full_command",
        ):
            value = getattr(api_meta, attr, "")
            if value:
                values.append(str(value))
        service = str(getattr(api_meta, "service_name", "") or "")
        command = str(getattr(api_meta, "command", "") or "")
        if service and command:
            values.extend((f"{service}/{command}", f"v4/{service}/{command}"))
    return list(dict.fromkeys(value.strip().lower() for value in values if value.strip()))


def is_high_risk_api(
    target_name: str,
    api_meta: Any | None = None,
    keywords: Iterable[str] | None = None,
) -> bool:
    """Classify an API after alias resolution via metadata, canonical map, and token rules."""
    identities = api_identities(target_name, api_meta)
    command = str(
        getattr(api_meta, "command", "") or getattr(api_meta, "action", "") or ""
    ).strip().lower()
    api_id = str(getattr(api_meta, "api_id", "") or "").strip().lower()

    # Layer 1: declarative API risk metadata (explicit high-risk wins immediately)
    if api_meta is not None:
        explicit_destructive = getattr(api_meta, "is_destructive", None)
        explicit_level = str(getattr(api_meta, "risk_level", "") or "").strip().lower()
        if explicit_destructive is True or explicit_level in {"high", "high_risk", "destructive"}:
            return True

    # Layer 2: canonical high-risk actions without obvious destructive verbs
    if (
        command in HIGH_RISK_CANONICAL_ACTIONS
        or api_id in HIGH_RISK_CANONICAL_ACTIONS
        or any(ident in HIGH_RISK_CANONICAL_ACTIONS for ident in identities)
    ):
        return True

    # Token-aware configurable keywords (tenant overrides + default high-risk terms)
    raw_identities = _raw_identities(target_name, api_meta)
    tokenized_identities = [_tokenize_identifier(ident) for ident in raw_identities]
    configured = tuple(
        str(item).strip().lower()
        for item in (keywords if keywords is not None else HIGH_RISK_API_KEYWORDS)
        if str(item).strip()
    )
    if any(
        _matches_configured_keyword(keyword, identities, tokenized_identities)
        for keyword in configured
    ):
        return True

    # Allow explicit declarative opt-out after custom tenant keyword check
    if api_meta is not None:
        explicit_destructive = getattr(api_meta, "is_destructive", None)
        explicit_level = str(getattr(api_meta, "risk_level", "") or "").strip().lower()
        if explicit_destructive is False or explicit_level in {"low", "normal", "safe"}:
            return False

    # Layer 3: read-only guard followed by tokenized & compound destructive verb checks
    action_tokens = _action_tokens(target_name, api_meta)
    if action_tokens and action_tokens[0] in _READ_ONLY_VERBS:
        return False

    raw_tokens: set[str] = set(action_tokens)
    for ident_tokens in tokenized_identities:
        raw_tokens.update(ident_tokens)

    if any(tok in _DESTRUCTIVE_VERBS for tok in raw_tokens):
        return True
    return any(
        tok.startswith(verb) or tok.endswith(verb)
        for tok in raw_tokens
        for verb in _COMPOUND_DESTRUCTIVE_VERBS
    )


def get_configured_high_risk_keywords() -> list[str]:
    """Read tenant-scoped custom high-risk keywords from SQLite with safe default fallback."""
    try:
        from ..persistence import SqliteAppSettingsStore
        from ..runtime_context import runtime_auth_scope

        scope = runtime_auth_scope.get()
        setting = SqliteAppSettingsStore().get(
            "security.high_risk_keywords",
            issuer=scope.issuer,
            tenant_id=scope.tenant_id,
        )
        if setting is not None:
            keywords = setting.get("value")
            if isinstance(keywords, list) and keywords:
                normalized = list(
                    dict.fromkeys(
                        str(keyword).strip().lower()
                        for keyword in keywords
                        if str(keyword).strip()
                    )
                )
                if normalized:
                    return normalized
    except Exception:
        pass
    return list(HIGH_RISK_API_KEYWORDS)


def matching_confirmation_paths(target_name: str, api_meta: Any | None = None) -> set[str]:
    """Return canonical and submitted paths accepted by explicit confirmation."""
    return set(api_identities(target_name, api_meta))
