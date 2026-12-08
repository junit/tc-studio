"""Sanitize SVG images before serving agent artifacts."""

import base64
import binascii
import re
import xml.etree.ElementTree as ET
from typing import List, Optional

# SVG is an active XML format.  It is safe to preview only after parsing and
# removing script-capable elements/attributes and external references.  Keep
# this separate from the general upload limit so sanitisation cannot allocate
# an unbounded in-memory document.
MAX_SAFE_SVG_BYTES = 5 * 1024 * 1024


_SVG_DANGEROUS_TAGS = {
    "script",
    "base",
    "foreignobject",
    "iframe",
    "object",
    "embed",
    "link",
    "audio",
    "video",
    "style",
    "animate",
    "animatemotion",
    "animatetransform",
    "discard",
    "mpath",
    "set",
}
_SVG_URI_ATTRIBUTES = {"href", "src", "action", "formaction", "poster"}

# Inline SVG styles are useful for exported drawings (for example
# ``fill:#0f172a;stroke-width:2``), but SVG-capable browsers also interpret
# CSS URLs and a handful of legacy CSS properties as active content.  Keep a
# presentation-property allowlist so a future CSS property cannot silently
# become an execution sink.  ``url(#id)`` is handled separately below and is
# limited to same-document fragments.
_SVG_SAFE_STYLE_PROPERTIES = {
    "alignment-baseline",
    "baseline-shift",
    "clip",
    "clip-path",
    "clip-rule",
    "color",
    "color-interpolation",
    "color-interpolation-filters",
    "color-rendering",
    "cursor",
    "direction",
    "display",
    "dominant-baseline",
    "enable-background",
    "fill",
    "fill-opacity",
    "fill-rule",
    "filter",
    "flood-color",
    "flood-opacity",
    "font-family",
    "font-size",
    "font-size-adjust",
    "font-stretch",
    "font-style",
    "font-variant",
    "font-weight",
    "glyph-orientation-horizontal",
    "glyph-orientation-vertical",
    "image-rendering",
    "isolation",
    "letter-spacing",
    "lighting-color",
    "marker-end",
    "marker-mid",
    "marker-start",
    "mask",
    "mask-type",
    "mix-blend-mode",
    "opacity",
    "overflow",
    "paint-order",
    "pointer-events",
    "shape-rendering",
    "stop-color",
    "stop-opacity",
    "stroke",
    "stroke-dasharray",
    "stroke-dashoffset",
    "stroke-linecap",
    "stroke-linejoin",
    "stroke-miterlimit",
    "stroke-opacity",
    "stroke-width",
    "text-anchor",
    "text-decoration",
    "text-rendering",
    "transform",
    "transform-box",
    "transform-origin",
    "unicode-bidi",
    "vector-effect",
    "visibility",
    "white-space",
    "word-spacing",
    "writing-mode",
}


def _split_svg_style_declarations(value: str) -> Optional[List[str]]:
    """Split a CSS declaration list without treating quoted ``;`` as syntax.

    This is deliberately a small parser rather than a regular expression:
    CSS allows parentheses and quoted strings in values.  Backslash escapes,
    comments, and control characters are rejected by the caller because they
    are common ways to hide a dangerous token from a blacklist.
    """
    declarations: List[str] = []
    start = 0
    quote: Optional[str] = None
    depth = 0
    for index, char in enumerate(value):
        if quote:
            if char == quote:
                quote = None
            continue
        if char in ("'", '"'):
            quote = char
        elif char == "(":
            depth += 1
        elif char == ")":
            if depth == 0:
                return None
            depth -= 1
        elif char == ";" and depth == 0:
            declarations.append(value[start:index])
            start = index + 1
    if quote or depth:
        return None
    declarations.append(value[start:])
    return declarations


def _is_safe_svg_local_url_target(value: str) -> bool:
    target = value.strip()
    if len(target) >= 2 and target[0] in ("'", '"') and target[-1] == target[0]:
        target = target[1:-1].strip()
    return bool(re.fullmatch(r"#[A-Za-z0-9_.:-]{1,256}", target))


def _is_safe_svg_raster_data_url(value: str, *, max_bytes: int) -> bool:
    """Accept only well-formed, magic-byte-checked raster data URLs."""
    prefix, separator, encoded = value.partition(",")
    if not separator or len(value) > max_bytes or ";base64" not in prefix.lower():
        return False
    media_type = prefix.split(":", 1)[-1].split(";", 1)[0].lower()
    magic_by_type = {
        "image/png": (b"\x89PNG\r\n\x1a\n",),
        "image/jpeg": (b"\xff\xd8\xff",),
        "image/gif": (b"GIF87a", b"GIF89a"),
        "image/webp": (b"RIFF",),
    }
    try:
        decoded = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error):
        return False
    if media_type not in magic_by_type or not any(decoded.startswith(magic) for magic in magic_by_type[media_type]):
        return False
    if media_type == "image/webp" and len(decoded) < 12:
        return False
    return media_type != "image/webp" or decoded[8:12] == b"WEBP"


def _sanitize_svg_style(value: str) -> Optional[str]:
    """Keep safe inline SVG CSS declarations and discard active ones.

    The returned string contains only allowlisted presentation properties.  A
    declaration containing a URL is retained only when the URL is a local
    fragment (``url(#gradient)``); all external/data/script URLs, CSS imports,
    expressions, custom-property indirection, escapes, and malformed syntax
    are discarded.  Returning ``None`` means no safe declarations remain.
    """
    if not isinstance(value, str) or not value or len(value) > 8192:
        return None
    # Reject CSS comments, escapes, control characters, and characters that
    # would turn a declaration into a nested rule or markup.  Whitespace is
    # safe and is retained for readable output.
    if (
        "/*" in value
        or "*/" in value
        or "\\" in value
        or any(ord(char) < 0x20 and char not in "\t\n\r\f" for char in value)
        or any(char in value for char in "{}<>")
    ):
        return None

    declarations = _split_svg_style_declarations(value)
    if declarations is None:
        return None

    safe: List[str] = []
    for declaration in declarations:
        declaration = declaration.strip()
        if not declaration:
            continue
        # Find the property/value separator outside a quoted string or
        # function.  A colon inside ``url(...)`` or a quoted font name is not
        # a declaration separator.
        quote: Optional[str] = None
        depth = 0
        separator = -1
        for index, char in enumerate(declaration):
            if quote:
                if char == quote:
                    quote = None
                continue
            if char in ("'", '"'):
                quote = char
            elif char == "(":
                depth += 1
            elif char == ")":
                depth -= 1
            elif char == ":" and depth == 0:
                separator = index
                break
        if separator <= 0 or quote or depth:
            continue

        property_name = declaration[:separator].strip().lower()
        property_value = declaration[separator + 1 :].strip()
        if (
            property_name not in _SVG_SAFE_STYLE_PROPERTIES
            or not property_value
            or not re.fullmatch(r"-?[a-z][a-z0-9-]*", property_name)
        ):
            continue

        # Normalize only for inspection.  CSS whitespace can otherwise split
        # javascript:/expression() tokens across lines.  Backslashes and
        # comments were rejected above, so this catches their plain forms and
        # cannot be bypassed with a CSS escape.
        normalized_value = re.sub(r"\s+", "", property_value).lower()
        if any(
            token in normalized_value
            for token in (
                "javascript:",
                "vbscript:",
                "data:",
                "expression(",
                "var(",
                "-moz-binding",
                "behavior:",
                "progid:",
                "@import",
            )
        ):
            continue
        if "@" in property_value:
            continue

        # CSS URL functions are only useful for same-document SVG resources.
        # Do not accept a bare ``url`` token or any external/data URL.  The
        # exact shape also prevents nested functions and quote tricks.
        urls = re.findall(r"url\s*\(([^)]*)\)", property_value, flags=re.IGNORECASE)
        if re.search(r"url\s*\(", property_value, flags=re.IGNORECASE):
            if not urls or any(not _is_safe_svg_local_url_target(target) for target in urls):
                continue
            if re.sub(r"url\s*\([^)]*\)", "", property_value, flags=re.IGNORECASE).lower().find("url") >= 0:
                continue
        elif re.search(r"\burl\b", normalized_value, flags=re.IGNORECASE):
            continue

        safe.append(f"{property_name}:{property_value}")

    return ";".join(safe) or None


def _sanitize_svg_stylesheet(value: str) -> Optional[str]:
    """Filter a small, static subset of an SVG ``<style>`` stylesheet.

    SVG exports commonly put presentation declarations in rules such as
    ``.background{fill:#fff}``.  At-rules (including ``@import`` and
    ``@font-face``) and nested CSS are intentionally unsupported; retaining
    only selector/declaration blocks keeps the stylesheet useful without
    exposing browser-specific CSS execution features.
    """
    if not isinstance(value, str) or not value or len(value) > 64 * 1024:
        return None
    if (
        "/*" in value
        or "*/" in value
        or "\\" in value
        or any(ord(char) < 0x20 and char not in "\t\n\r\f" for char in value)
        or any(char in value for char in "<>")
    ):
        return None

    rules: List[str] = []
    cursor = 0
    length = len(value)
    while cursor < length:
        while cursor < length and value[cursor].isspace():
            cursor += 1
        if cursor >= length:
            break

        # Find the next top-level rule opener/terminator.  A top-level
        # semicolon belongs to an at-rule such as @import; discard that
        # at-rule and continue so a later safe rule is still useful.
        quote: Optional[str] = None
        paren_depth = 0
        opener = -1
        terminator = ""
        index = cursor
        while index < length:
            char = value[index]
            if quote:
                if char == quote:
                    quote = None
            elif char in ("'", '"'):
                quote = char
            elif char == "(":
                paren_depth += 1
            elif char == ")":
                if paren_depth == 0:
                    return None
                paren_depth -= 1
            elif paren_depth == 0 and char in "{};":
                opener = index
                terminator = char
                break
            index += 1
        if quote or paren_depth or opener == -1:
            return None
        if terminator == ";":
            # Only at-rules may appear between ordinary rules.  A stray
            # declaration or selector is malformed and causes the style
            # element to be dropped.
            if not value[cursor:opener].lstrip().startswith("@"):
                return None
            cursor = opener + 1
            continue
        if terminator == "}":
            return None

        selector = value[cursor:opener].strip()
        body_start = opener + 1
        index = body_start
        quote = None
        paren_depth = 0
        nested_depth = 0
        closer = -1
        while index < length:
            char = value[index]
            if quote:
                if char == quote:
                    quote = None
            elif char in ("'", '"'):
                quote = char
            elif char == "(":
                paren_depth += 1
            elif char == ")":
                if paren_depth == 0:
                    return None
                paren_depth -= 1
            elif paren_depth == 0 and char == "{":
                nested_depth += 1
            elif paren_depth == 0 and char == "}":
                if nested_depth:
                    nested_depth -= 1
                else:
                    closer = index
                    break
            index += 1
        if quote or paren_depth or closer == -1:
            return None

        # At-rules with blocks (for example @font-face/@media) and nested
        # blocks are skipped as a unit.  The preceding and following ordinary
        # rules remain available for preview.
        if (
            not selector
            or ";" in selector
            or selector.lstrip().startswith("@")
            or nested_depth
            or re.search(r"(?:url|javascript|vbscript|data)\s*\(", selector, flags=re.IGNORECASE)
        ):
            cursor = closer + 1
            continue

        declarations = _sanitize_svg_style(value[body_start:closer])
        if declarations:
            rules.append(f"{selector}{{{declarations}}}")
        cursor = closer + 1

    return "".join(rules) or None


def _svg_local_name(value: str) -> str:
    return value.rsplit("}", 1)[-1].lower()


def sanitize_svg(content: bytes, *, max_bytes: int = MAX_SAFE_SVG_BYTES) -> bytes:
    """Return a conservative, non-active SVG suitable for an ``<img>``.

    SVG files are user-controlled XML and may contain script, event handlers,
    CSS, or external references.  We reject DTD/entity constructs before
    parsing (the stdlib parser is not an HTML sanitizer), remove active nodes
    and event attributes, retain only filtered static CSS declarations, and
    keep URI attributes only for local fragments or embedded raster images.
    Callers should fall back to an attachment when this validation fails.
    """
    if not isinstance(content, (bytes, bytearray)) or len(content) > max_bytes:
        raise ValueError("SVG 文件超过安全预览大小限制")
    raw = bytes(content)
    # Require valid UTF-8 (with optional UTF-8 BOM). Reject UTF-16/UTF-32 and
    # binary payloads so alternative XML encodings cannot bypass text checks.
    if raw.startswith((b"\xff\xfe", b"\xfe\xff", b"\x00\x00\xfe\xff", b"\xff\xfe\x00\x00")) or b"\x00" in raw:
        raise ValueError("SVG 文件编码不受支持")
    try:
        decoded_text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError("SVG 文件必须为 UTF-8 编码") from exc
    lowered = decoded_text.lower()
    # Do not let an XML entity/stylesheet declaration reach ElementTree.  This
    # also rejects external entities and the common billion-laughs payload.
    if any(marker in lowered for marker in ("<!doctype", "<!entity", "<?xml-stylesheet")):
        raise ValueError("SVG 包含不允许的 XML 声明")
    try:
        root = ET.fromstring(decoded_text.encode("utf-8"))
    except (ET.ParseError, ValueError, UnicodeError) as exc:
        raise ValueError("SVG XML 结构无效") from exc
    if _svg_local_name(root.tag) != "svg":
        raise ValueError("SVG 根元素无效")

    def scrub(element: ET.Element) -> None:
        for child in list(element):
            child_local = _svg_local_name(child.tag)
            if child_local == "style":
                # Keep only ordinary selector/declaration rules.  A style
                # element with nested XML, unsupported at-rules, or no safe
                # declarations is removed as active content.
                if list(child) or not child.text:
                    element.remove(child)
                    continue
                safe_stylesheet = _sanitize_svg_stylesheet(child.text)
                if safe_stylesheet is None:
                    element.remove(child)
                    continue
                child.attrib.clear()
                child.text = safe_stylesheet
            elif child_local in _SVG_DANGEROUS_TAGS:
                element.remove(child)
            else:
                scrub(child)

        for attr_name, attr_value in list(element.attrib.items()):
            local = _svg_local_name(attr_name)
            value = str(attr_value).strip()
            lowered_value = value.lower()
            # Event attributes (onload, onclick, ...) are executable in
            # SVG-capable user agents.  Inline CSS is filtered declaration by
            # declaration so static presentation styles remain usable.
            if local.startswith("on"):
                element.attrib.pop(attr_name, None)
                continue
            if local == "style":
                safe_style = _sanitize_svg_style(value)
                if safe_style is None:
                    element.attrib.pop(attr_name, None)
                else:
                    element.attrib[attr_name] = safe_style
                continue
            # URI-bearing values can occur in presentation attributes too
            # (fill/filter/clip-path).  Keep only local fragment references;
            # external URLs and javascript/data markup are removed globally.
            if (
                any(scheme in lowered_value for scheme in ("javascript:", "vbscript:", "data:text/", "data:image/svg"))
                or ("url(" in lowered_value and not re.fullmatch(r"url\(\s*#[^)]{1,256}\s*\)", lowered_value))
            ):
                element.attrib.pop(attr_name, None)
                continue
            if local in _SVG_URI_ATTRIBUTES:
                # Permit only same-document fragments and embedded raster
                # images.  SVG-in-SVG, javascript:, http(s), and data URLs
                # containing markup are intentionally not previewable.
                safe_local = value.startswith("#") and len(value) <= 256
                safe_raster = _is_safe_svg_raster_data_url(value, max_bytes=max_bytes)
                if not (safe_local or safe_raster):
                    element.attrib.pop(attr_name, None)

    try:
        scrub(root)
    except RecursionError as exc:
        raise ValueError("SVG 嵌套层级超过安全上限") from exc
    try:
        sanitized = ET.tostring(root, encoding="utf-8", xml_declaration=True)
    except RecursionError as exc:
        raise ValueError("SVG 嵌套层级超过安全上限") from exc
    if len(sanitized) > max_bytes:
        raise ValueError("SVG 清洗结果超过安全预览大小限制")
    return sanitized


# -------------------------------------------------------------
# DTO 请求体定义
# -------------------------------------------------------------
