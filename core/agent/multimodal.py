"""Safe native image-part builder and vision-fallback detector for multimodal chat."""

from __future__ import annotations

import base64
import io
import os
import re
from typing import Any

MAX_IMAGES_PER_TURN = 4
MAX_IMAGE_WIRE_BYTES = 4 * 1024 * 1024
MAX_IMAGE_EDGE_PX = 1920
SUPPORTED_IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif"})

_MIME_BY_EXT = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}

_VISION_UNSUPPORTED_RE = re.compile(
    r"(?:"
    r"image_url|"
    r"does not support image|"
    r"unsupported.*image|"
    r"vision.*not supported|"
    r"multimodal.*not supported|"
    r"unknown variant.*image_url|"
    r"invalid_type.*content|"
    r"content must be a string|"
    r"expected a string"
    r")",
    re.IGNORECASE,
)


def _is_image_attachment(item: dict[str, Any]) -> bool:
    if str(item.get("category") or "").lower() == "image":
        return True
    for key in ("saved_name", "name"):
        val = str(item.get(key) or "").lower()
        _, ext = os.path.splitext(val)
        if ext in SUPPORTED_IMAGE_EXTS:
            return True
    return False


def _resolve_upload_image_path(item: dict[str, Any], uploads_dir: str) -> str | None:
    if not uploads_dir:
        return None
    real_uploads = os.path.realpath(uploads_dir)
    if not os.path.isdir(real_uploads):
        return None

    for key in ("saved_name", "name"):
        raw = str(item.get(key) or "").strip()
        if not raw:
            continue
        basename = os.path.basename(raw)
        if not basename or basename in {".", ".."}:
            continue
        candidate = os.path.realpath(os.path.join(real_uploads, basename))
        if os.path.commonpath([real_uploads, candidate]) != real_uploads:
            continue
        if os.path.isfile(candidate):
            return candidate
    return None


def _encode_bounded_image(file_path: str) -> tuple[bytes, str] | None:
    _, ext = os.path.splitext(file_path.lower())
    default_mime = _MIME_BY_EXT.get(ext, "image/png")
    try:
        with open(file_path, "rb") as fh:
            raw_bytes = fh.read()
    except OSError:
        return None
    if not raw_bytes:
        return None

    try:
        from PIL import Image

        with Image.open(io.BytesIO(raw_bytes)) as img:
            width, height = img.size
            if width <= 0 or height <= 0 or width * height > 40_000_000:
                return None
            needs_resize = max(width, height) > MAX_IMAGE_EDGE_PX
            needs_compress = len(raw_bytes) > MAX_IMAGE_WIRE_BYTES
            if not needs_resize and not needs_compress:
                return raw_bytes, default_mime

            working = img.copy()
            if max(width, height) > MAX_IMAGE_EDGE_PX:
                working.thumbnail((MAX_IMAGE_EDGE_PX, MAX_IMAGE_EDGE_PX), Image.Resampling.LANCZOS)
            if working.mode not in ("RGB", "L"):
                working = working.convert("RGB")
            out_buf = io.BytesIO()
            working.save(out_buf, format="JPEG", quality=85, optimize=True)
            encoded = out_buf.getvalue()
            if len(encoded) > MAX_IMAGE_WIRE_BYTES:
                out_buf = io.BytesIO()
                working.thumbnail((1280, 1280), Image.Resampling.LANCZOS)
                working.save(out_buf, format="JPEG", quality=75, optimize=True)
                encoded = out_buf.getvalue()
            if len(encoded) <= MAX_IMAGE_WIRE_BYTES:
                return encoded, "image/jpeg"
            return None
    except Exception:
        if len(raw_bytes) <= MAX_IMAGE_WIRE_BYTES:
            return raw_bytes, default_mime
        return None


def build_image_content_parts(
    attachments: list[dict[str, Any]] | None,
    uploads_dir: str,
) -> list[dict[str, Any]]:
    """Build bounded OpenAI ``image_url`` parts from verified uploaded image attachments."""
    if not attachments or not uploads_dir:
        return []
    parts: list[dict[str, Any]] = []
    seen_paths: set[str] = set()
    for item in attachments:
        if len(parts) >= MAX_IMAGES_PER_TURN:
            break
        if not isinstance(item, dict) or not _is_image_attachment(item):
            continue
        resolved = _resolve_upload_image_path(item, uploads_dir)
        if not resolved or resolved in seen_paths:
            continue
        seen_paths.add(resolved)
        encoded = _encode_bounded_image(resolved)
        if not encoded:
            continue
        raw, mime = encoded
        b64 = base64.b64encode(raw).decode("ascii")
        parts.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}})
    return parts


def is_vision_unsupported_error(exc: Exception) -> bool:
    """Detect provider 400/422 errors indicating text-only models reject multipart images."""
    status_code = getattr(exc, "status_code", None)
    text = str(exc)
    if _VISION_UNSUPPORTED_RE.search(text):
        return True
    if status_code in {400, 422} and any(
        token in text.lower() for token in ("image", "vision", "content", "multimodal")
    ):
        return True
    return False
