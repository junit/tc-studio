"""Bounded, read-only previews of two already-authorized skill versions."""

from __future__ import annotations

import codecs
import difflib
import hashlib
import re
from collections.abc import Mapping
from typing import Any, Protocol

from .bundles import MAX_EXPANDED, MAX_MEMBER, MAX_MEMBERS, safe_path
from .store import encode

MAX_TEXT_BYTES = 64 * 1024
MAX_DIFF_BYTES = 128 * 1024
MAX_LINE_BYTES = 8 * 1024
MAX_LINES = 2048
MAX_LINE_PAIRS = 250_000
MAX_TOTAL_LINE_PAIRS = 1_000_000


class BlobReader(Protocol):
    def read(self, digest: str, manifest: dict[str, Any], name: str, *, limit: int) -> bytes: ...


def _version(value: Mapping[str, Any]) -> tuple[dict[str, str], dict[str, Any], dict[str, dict[str, Any]]]:
    if not isinstance(value, Mapping):
        raise ValueError("技能版本必须为对象")
    manifest = value.get("manifest")
    files = manifest.get("files") if isinstance(manifest, dict) else None
    if not isinstance(files, dict) or not 1 <= len(files) <= MAX_MEMBERS:
        raise ValueError("技能版本文件目录无效或超过 512 个成员")
    checked: dict[str, dict[str, Any]] = {}
    total = 0
    for name, entry in files.items():
        name = safe_path(name)
        if not isinstance(entry, dict):
            raise ValueError("技能版本文件元数据无效")
        size, checksum = entry.get("size"), entry.get("sha256")
        if type(size) is not int or not 0 <= size <= MAX_MEMBER:
            raise ValueError("技能版本文件大小无效或超过 4 MiB")
        if not isinstance(checksum, str) or not re.fullmatch(r"[0-9a-f]{64}", checksum):
            raise ValueError("技能版本文件摘要无效")
        total += size
        if total > MAX_EXPANDED:
            raise ValueError("技能版本展开大小超过 32 MiB")
        checked[name] = {"size": size, "sha256": checksum}
    descriptor = {name: checked[name]["sha256"] for name in sorted(checked)}
    expected_digest = hashlib.sha256(encode(descriptor).encode()).hexdigest()
    digest = value.get("digest", expected_digest)
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ValueError("技能版本摘要无效")
    version_id = value.get("id", digest)
    if not isinstance(version_id, str) or not 1 <= len(version_id) <= 128:
        raise ValueError("技能版本 ID 无效")
    if "blob_uri" in value:
        if value["blob_uri"] != "sha256:" + digest:
            raise ValueError("技能版本不可变地址无效")
        if expected_digest != digest:
            raise ValueError("技能版本目录与内容摘要不匹配")
    # Legacy readers may identify one source by its content SHA, rather than
    # BundleStore's descriptor SHA. In either case _read verifies every file.
    # Pass a bounded snapshot to BundleStore.read, never a caller-supplied URI.
    return {"id": version_id, "digest": digest}, {"files": checked}, checked


def _read(blobs: BlobReader, meta: dict[str, str], manifest: dict[str, Any], name: str) -> bytes:
    content = blobs.read(meta["digest"], manifest, name, limit=MAX_MEMBER)
    entry = manifest["files"][name]
    if len(content) != entry["size"] or hashlib.sha256(content).hexdigest() != entry["sha256"]:
        raise ValueError("技能资源完整性检查失败")
    return content


def _text(content: bytes | None) -> tuple[bool, str | None]:
    if content is None:
        return False, ""
    if b"\x00" in content:
        return True, None
    try:
        if len(content) <= MAX_TEXT_BYTES:
            return False, content.decode("utf-8")
        # Classify oversized content without creating a multi-MiB string or
        # passing any prefix to difflib as though it were the complete file.
        decoder = codecs.getincrementaldecoder("utf-8")("strict")
        for offset in range(0, len(content), 8192):
            decoder.decode(content[offset:offset + 8192])
        decoder.decode(b"", final=True)
        return False, None
    except UnicodeError:
        return True, None


def _unified(before: list[str], after: list[str], old_label: str, new_label: str, budget: int) -> tuple[str, bool]:
    chunks: list[str] = []
    used = 0
    for line in difflib.unified_diff(before, after, fromfile=old_label, tofile=new_label):
        if not line.endswith("\n"):
            line += "\n\\ No newline at end of file\n"
        data = line.encode("utf-8")
        if len(data) > budget - used:
            chunks.append(data[:budget - used].decode("utf-8", errors="ignore"))
            return "".join(chunks), True
        chunks.append(line)
        used += len(data)
    return "".join(chunks), False


def compare_versions(blobs: BlobReader, before: Mapping[str, Any], after: Mapping[str, Any]) -> dict[str, Any]:
    """Compare ExtensionStore._version records without changing or executing them.

    Callers authorize both records. Provided asset IDs must match before any
    blob read. A legacy caller omitting both IDs guarantees the asset boundary.
    Only manifest.files is required; absent digest is derived from its hashes,
    and absent version ID defaults to that digest. Every referenced file, even
    unchanged or omitted content, is bounded and verified; no blob is scanned.

    Returns asset_id, before/after {id, digest}, sorted files, status summary,
    limits, diff_bytes, omitted/truncated flags and untrusted_content=True.
    Each file has path, status, before_size/after_size and before_sha256/
    after_sha256 (None if absent), binary, diff (str or None), omitted (reason
    string or None), and truncated. Omission reasons are binary,
    text_too_large, line_too_long, complexity_limit, total_complexity_limit,
    file_diff_limit or total_diff_limit; unchanged files need no diff.
    """
    if not isinstance(before, Mapping) or not isinstance(after, Mapping):
        raise ValueError("技能版本必须为对象")
    asset_id = before.get("asset_id")
    if asset_id != after.get("asset_id") or (asset_id is not None and (
        not isinstance(asset_id, str) or not 1 <= len(asset_id) <= 128
    )):
        raise ValueError("只能比较同一 asset_id 的技能版本")
    old_meta, old_manifest, old_files = _version(before)
    new_meta, new_manifest, new_files = _version(after)
    files: list[dict[str, Any]] = []
    summary = dict.fromkeys(("added", "removed", "modified", "unchanged"), 0)
    diff_bytes = work = 0
    total_diff_exhausted = False
    for name in sorted(old_files.keys() | new_files.keys()):
        old_entry, new_entry = old_files.get(name), new_files.get(name)
        status = "added" if old_entry is None else "removed" if new_entry is None else (
            "unchanged" if old_entry == new_entry else "modified"
        )
        old_content = _read(blobs, old_meta, old_manifest, name) if old_entry is not None else None
        if new_entry is not None:
            new_content = old_content if old_entry == new_entry and old_meta["digest"] == new_meta["digest"] else (
                _read(blobs, new_meta, new_manifest, name)
            )
        else:
            new_content = None
        old_binary, old_text = _text(old_content)
        new_binary, new_text = _text(new_content)
        row = {"path": name, "status": status,
               "before_size": old_entry["size"] if old_entry is not None else None,
               "after_size": new_entry["size"] if new_entry is not None else None,
               "before_sha256": old_entry["sha256"] if old_entry is not None else None,
               "after_sha256": new_entry["sha256"] if new_entry is not None else None,
               "binary": old_binary or new_binary, "diff": None, "omitted": None, "truncated": False}
        summary[status] += 1
        files.append(row)
        if status == "unchanged":
            continue
        if row["binary"]:
            row["omitted"] = "binary"
            continue
        if old_text is None or new_text is None:
            row["omitted"] = "text_too_large"
            continue
        if total_diff_exhausted or diff_bytes >= MAX_DIFF_BYTES:
            row["omitted"] = "total_diff_limit"
            continue
        old_lines, new_lines = old_text.splitlines(keepends=True), new_text.splitlines(keepends=True)
        if any(len(line.encode("utf-8")) > MAX_LINE_BYTES for line in (*old_lines, *new_lines)):
            row["omitted"] = "line_too_long"
            continue
        cost = (len(old_lines) + 1) * (len(new_lines) + 1)
        if max(len(old_lines), len(new_lines)) > MAX_LINES or cost > MAX_LINE_PAIRS:
            row["omitted"] = "complexity_limit"
            continue
        if work + cost > MAX_TOTAL_LINE_PAIRS:
            row["omitted"] = "total_complexity_limit"
            continue
        work += cost
        budget = min(MAX_TEXT_BYTES, MAX_DIFF_BYTES - diff_bytes)
        text, truncated = _unified(
            old_lines, new_lines,
            old_meta["digest"] + "/" + name if old_entry is not None else "/dev/null",
            new_meta["digest"] + "/" + name if new_entry is not None else "/dev/null", budget,
        )
        row.update(diff=text, truncated=truncated)
        if truncated:
            row["omitted"] = "total_diff_limit" if MAX_DIFF_BYTES - diff_bytes < MAX_TEXT_BYTES else "file_diff_limit"
            # A partial UTF-8 codepoint is discarded from displayed text, but
            # its leftover bytes cannot fund a new file's incomplete header.
            total_diff_exhausted = budget == MAX_DIFF_BYTES - diff_bytes
        diff_bytes += len(text.encode("utf-8"))
    return {"asset_id": asset_id, "before": old_meta, "after": new_meta, "files": files, "summary": summary,
            "diff_bytes": diff_bytes, "omitted": any(row["omitted"] for row in files),
            "truncated": any(row["truncated"] for row in files), "untrusted_content": True,
            "limits": {"text_bytes_per_side": MAX_TEXT_BYTES, "diff_bytes_per_file": MAX_TEXT_BYTES,
                       "diff_bytes_total": MAX_DIFF_BYTES, "line_bytes": MAX_LINE_BYTES, "lines_per_side": MAX_LINES,
                       "line_pairs_per_file": MAX_LINE_PAIRS, "line_pairs_total": MAX_TOTAL_LINE_PAIRS}}
