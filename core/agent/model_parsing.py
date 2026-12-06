"""Model-output parsing helpers used by the smolagents integration."""

from __future__ import annotations

import logging
import re

import smolagents.agents as saa


logger = logging.getLogger("tim.agent.model_parsing")
_original_parse_code_blobs = getattr(saa, "parse_code_blobs", None)


def robust_parse_code_blobs(text: str, code_block_tags: tuple[str, str]) -> str:
    """Parse standard, XML, and provider-native Python code blocks."""
    if _original_parse_code_blobs:
        try:
            return _original_parse_code_blobs(text, code_block_tags)
        except Exception as parse_error:
            logger.debug("Primary code parser failed: %s", parse_error)

    dsml_match = re.search(
        r"<parameter name=[\"\']code[\"\']>([\s\S]*?)</parameter>",
        text,
    )
    if dsml_match:
        code = dsml_match.group(1).strip()
        if code:
            return code

    tag_match = re.search(
        r"<(?:code|python|execute)>([\s\S]*?)</(?:code|python|execute)>",
        text,
        re.IGNORECASE,
    )
    if tag_match:
        code = tag_match.group(1).strip()
        if code:
            return code

    if _original_parse_code_blobs:
        return _original_parse_code_blobs(text, code_block_tags)
    return text


def install_code_parser() -> None:
    if _original_parse_code_blobs:
        saa.parse_code_blobs = robust_parse_code_blobs


install_code_parser()

__all__ = ["install_code_parser", "robust_parse_code_blobs"]
