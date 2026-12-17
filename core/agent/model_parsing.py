"""Model-output parsing and streaming helpers used by the smolagents integration."""

from __future__ import annotations

import ast
import logging
import re
import threading
from typing import Any

import smolagents.agents as saa


logger = logging.getLogger("tim.agent.model_parsing")
_original_parse_code_blobs = getattr(saa, "parse_code_blobs", None)
_original_live = getattr(saa, "Live", None)
_original_markdown = getattr(saa, "Markdown", None)
_original_agglomerate_stream_deltas = getattr(saa, "agglomerate_stream_deltas", None)
_noop_live_state = threading.local()

_THINK_BLOCK_RE = re.compile(r"<think>[\s\S]*?</think>", re.IGNORECASE)
_UNCLOSED_THINK_RE = re.compile(r"<think>[\s\S]*$", re.IGNORECASE)
_STRAY_THINK_TAG_RE = re.compile(r"</?think>", re.IGNORECASE)
_HALLUCINATED_CALLING_TOOLS_RE = re.compile(r"Calling tools:\s*\[[\s\S]*$")
_MAX_PARSE_ERROR_INPUT_CHARS = 4000


def strip_think_content(text: str) -> str:
    """Remove <think>...</think>, unclosed <think> tails, and stray think tags."""
    if not text:
        return ""
    cleaned = _THINK_BLOCK_RE.sub("", str(text))
    cleaned = _UNCLOSED_THINK_RE.sub("", cleaned)
    cleaned = _STRAY_THINK_TAG_RE.sub("", cleaned)
    return cleaned.strip()


def sanitize_step_model_output(text: str) -> str:
    """Strip reasoning envelopes and hallucinated Calling tools suffixes from step output."""
    if not text:
        return ""
    cleaned = strip_think_content(text)
    cleaned = _HALLUCINATED_CALLING_TOOLS_RE.sub("", cleaned)
    return cleaned.strip()


def _is_valid_python(code: str) -> bool:
    if not code or not code.strip():
        return False
    try:
        ast.parse(code)
        return True
    except SyntaxError:
        return False


def _extract_outermost_valid_block(
    candidate: str,
    open_pattern: str,
    close_pattern: str,
) -> str | None:
    try:
        open_match = re.search(open_pattern, candidate, re.DOTALL)
        if not open_match:
            return None
        tail = candidate[open_match.end() :]
        close_starts = [m.start() for m in re.finditer(close_pattern, tail, re.DOTALL)]
    except re.error:
        return None
    for rel_end in reversed(close_starts):
        snippet = tail[:rel_end].strip()
        if _is_valid_python(snippet):
            return snippet
    return None


def _extract_code_candidate(
    candidate: str,
    code_block_tags: tuple[str, str],
) -> str | None:
    if not candidate:
        return None
    if _original_parse_code_blobs:
        try:
            primary = _original_parse_code_blobs(candidate, code_block_tags)
        except Exception as parse_error:
            logger.debug("Primary code parser failed: %s", parse_error)
        else:
            if _is_valid_python(primary):
                return primary
            for open_pat, close_pat in (
                (code_block_tags[0], code_block_tags[1]),
                (r"```(?:python|py)\b[^\n]*\n", r"\n```(?=\s|$)"),
            ):
                recovered = _extract_outermost_valid_block(candidate, open_pat, close_pat)
                if recovered is not None:
                    return recovered
            return primary

    dsml_match = re.search(
        r"<parameter name=[\"\']code[\"\']>([\s\S]*?)</parameter>",
        candidate,
    )
    if dsml_match:
        code = dsml_match.group(1).strip()
        if code:
            return code

    tag_match = re.search(
        r"<(?:code|python|execute)>([\s\S]*?)</(?:code|python|execute)>",
        candidate,
        re.IGNORECASE,
    )
    if tag_match:
        code = tag_match.group(1).strip()
        if code:
            return code

    return None


def robust_parse_code_blobs(text: str, code_block_tags: tuple[str, str]) -> str:
    """Parse standard, XML, and provider-native Python code blocks."""
    outside_think = strip_think_content(text)
    if outside_think:
        extracted = _extract_code_candidate(outside_think, code_block_tags)
        if extracted is not None:
            return extracted

    # Only fall back to parsing inside <think> when every <think> block was properly
    # closed; an unclosed <think> indicates an aborted reasoning stream whose draft
    # code must not be executed.
    without_closed_think = _THINK_BLOCK_RE.sub("", str(text or ""))
    has_unclosed_think = bool(_UNCLOSED_THINK_RE.search(without_closed_think))
    if not has_unclosed_think:
        extracted = _extract_code_candidate(text, code_block_tags)
        if extracted is not None:
            return extracted

    if _original_parse_code_blobs:
        if outside_think:
            error_source = outside_think[:_MAX_PARSE_ERROR_INPUT_CHARS]
        elif has_unclosed_think:
            error_source = "模型思考过程未闭合，未在思考链外输出正式代码块"
        else:
            error_source = str(text or "")[:_MAX_PARSE_ERROR_INPUT_CHARS]
        return _original_parse_code_blobs(error_source, code_block_tags)
    return outside_think or ("" if has_unclosed_think else text)


class _NoopLive:
    """Drop-in replacement for rich.live.Live during server streaming."""

    def __init__(self, *_args: Any, **_kwargs: Any) -> None:
        pass

    def __enter__(self) -> _NoopLive:
        depth = getattr(_noop_live_state, "depth", 0)
        _noop_live_state.depth = depth + 1
        return self

    def __exit__(self, *_args: Any) -> bool:
        depth = getattr(_noop_live_state, "depth", 0)
        _noop_live_state.depth = max(0, depth - 1)
        return False

    def update(self, *_args: Any, **_kwargs: Any) -> None:
        return None


class _DummyAgglomeratedMessage:
    def render_as_markdown(self) -> str:
        return ""


_DUMMY_AGGLOMERATED_MESSAGE = _DummyAgglomeratedMessage()


def _fast_agglomerate_stream_deltas(stream_deltas: Any, *args: Any, **kwargs: Any) -> Any:
    if getattr(_noop_live_state, "depth", 0) > 0:
        return _DUMMY_AGGLOMERATED_MESSAGE
    if _original_agglomerate_stream_deltas:
        return _original_agglomerate_stream_deltas(stream_deltas, *args, **kwargs)
    return _DUMMY_AGGLOMERATED_MESSAGE


def _fast_markdown(*args: Any, **kwargs: Any) -> Any:
    if getattr(_noop_live_state, "depth", 0) > 0:
        return ""
    if _original_markdown:
        return _original_markdown(*args, **kwargs)
    return ""


def install_code_parser() -> None:
    if _original_parse_code_blobs:
        saa.parse_code_blobs = robust_parse_code_blobs


def install_stream_optimizations() -> None:
    """Bypass O(N^2) per-token Rich Live/Markdown rendering in smolagents."""
    if _original_live is not None and saa.Live is not _NoopLive:
        saa.Live = _NoopLive
    if _original_markdown is not None and saa.Markdown is not _fast_markdown:
        saa.Markdown = _fast_markdown
    if (
        _original_agglomerate_stream_deltas is not None
        and saa.agglomerate_stream_deltas is not _fast_agglomerate_stream_deltas
    ):
        saa.agglomerate_stream_deltas = _fast_agglomerate_stream_deltas


install_code_parser()
install_stream_optimizations()

__all__ = [
    "install_code_parser",
    "install_stream_optimizations",
    "robust_parse_code_blobs",
    "sanitize_step_model_output",
    "strip_think_content",
]
