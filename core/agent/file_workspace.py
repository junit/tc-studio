"""Bounded file workspace and generated-asset publication helpers."""

# ruff: noqa

from __future__ import annotations

import os
import threading
import uuid
import weakref
from collections.abc import Iterable
from contextlib import suppress
from pathlib import Path
from typing import Any

from ..file_storage import _fsync_directory
from .generated_files import encode_generated_file, safe_generated_name, validate_generated_file
from .pdf_reports import render_pdf_report


MAX_GENERATED_FILE_BYTES = 100 * 1024 * 1024
MAX_GENERATED_FILES = 1000
MAX_GENERATED_TOTAL_BYTES = 512 * 1024 * 1024

_SANDBOX_FILE_QUOTA_LOCK = threading.RLock()
_SANDBOX_FILE_ESCAPE_ATTRIBUTES = frozenset(
    {"buffer", "raw", "detach", "fileno", "__dict__"}
)
_SANDBOX_QUOTA_FILES: weakref.WeakKeyDictionary[Any, dict[str, Any]] = (
    weakref.WeakKeyDictionary()
)
_SANDBOX_QUOTA_TOTALS: dict[str, int] = {}


def _sandbox_quota_file_state(proxy: Any) -> dict[str, Any]:
    try:
        return _SANDBOX_QUOTA_FILES[proxy]
    except KeyError as exc:
        raise ValueError("沙箱文件对象已失效") from exc


def _asset_temp_path(destination: str) -> str:
    stem, suffix = os.path.splitext(destination)
    return f"{stem}.{os.getpid()}.{threading.get_ident()}.tmp{suffix}"


def _commit_generated_asset(
    temp_path: str,
    destination: str,
    uploads_dir: str,
    *,
    validate: bool = True,
    replace: bool = False,
) -> int:
    """Apply generated-file quotas before exposing the asset to downloads."""
    try:
        file_size = os.path.getsize(temp_path)
        if file_size > MAX_GENERATED_FILE_BYTES:
            raise ValueError("生成文件超过 100 MiB 限制")
        if validate:
            validate_generated_file(temp_path)
        existing_files = []
        for entry in os.scandir(uploads_dir):
            if entry.name in {os.path.basename(temp_path), os.path.basename(destination)}:
                continue
            if entry.is_file(follow_symlinks=False):
                existing_files.append(entry)
        if len(existing_files) + 1 > MAX_GENERATED_FILES:
            raise ValueError("智能体生成文件数量已达到上限")
        existing_bytes = sum(
            entry.stat(follow_symlinks=False).st_size for entry in existing_files
        )
        if existing_bytes + file_size > MAX_GENERATED_TOTAL_BYTES:
            raise ValueError("智能体生成文件总大小已达到 512 MiB 限制")
        if replace:
            os.replace(temp_path, destination)
        else:
            # link(2) publishes atomically and fails if the destination exists,
            # including when another process wins a name collision.
            os.link(temp_path, destination)
            os.remove(temp_path)
        _fsync_directory(Path(uploads_dir))
        with _SANDBOX_FILE_QUOTA_LOCK:
            _SANDBOX_QUOTA_TOTALS.pop(uploads_dir, None)
        return file_size
    except Exception:
        with suppress(OSError):
            os.remove(temp_path)
        raise


def _save_generated_file(
    uploads_dir: str,
    filename: str,
    data: Any,
    lock: Any,
    *,
    unique: bool = True,
    validate: bool = True,
) -> str:
    """One atomic publication path for normal and delegated agent artifacts."""
    safe_name = safe_generated_name(filename)
    stored_name = (
        f"g_{uuid.uuid4().hex}_{safe_name}"
        if unique
        else safe_name
    )
    destination = os.path.join(uploads_dir, stored_name)
    temp_path = _asset_temp_path(destination)
    try:
        payload = encode_generated_file(safe_name, data, strict=validate)
        if len(payload) > MAX_GENERATED_FILE_BYTES:
            raise ValueError("生成文件超过 100 MiB 限制")
        with open(temp_path, "xb") as stream:
            os.chmod(temp_path, 0o600)
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        with lock:
            _commit_generated_asset(
                temp_path,
                destination,
                uploads_dir,
                validate=validate,
                replace=not unique,
            )
        return destination
    finally:
        with suppress(OSError):
            os.remove(temp_path)


def _pdf_report_data(filename: str, title: str, content: str) -> bytes:
    if not isinstance(filename, str) or not filename.lower().endswith(".pdf"):
        raise ValueError("PDF 报告文件名必须以 .pdf 结尾")
    return render_pdf_report(title, content)


def _sandbox_regular_file_bytes(root_dir: str) -> int:
    """Return the current size of regular files directly in ``root_dir``."""
    total = 0
    try:
        entries = os.scandir(root_dir)
    except OSError:
        return 0
    with entries:
        for entry in entries:
            try:
                if entry.is_file(follow_symlinks=False):
                    total += entry.stat(follow_symlinks=False).st_size
            except OSError:
                continue
    return total


def _sandbox_write_size(file_obj: Any, data: Any) -> int:
    """Estimate the bytes a file object's ``write`` call will append."""
    if isinstance(data, str):
        encoding = getattr(file_obj, "encoding", None) or "utf-8"
        errors = getattr(file_obj, "errors", None) or "strict"
        return len(data.encode(encoding, errors))
    if isinstance(data, (bytes, bytearray, memoryview)):
        return memoryview(data).nbytes
    raise TypeError("a bytes-like object or string is required")


class _QuotaFile:
    """A file-object proxy that enforces bot output quotas efficiently."""

    __slots__ = ("__weakref__",)

    def __init__(self, file_obj: Any, root_dir: str, candidate: str, mode: str):
        with _SANDBOX_FILE_QUOTA_LOCK:
            current_size = self._native_size(file_obj, candidate)
            _SANDBOX_QUOTA_TOTALS[root_dir] = _sandbox_regular_file_bytes(
                root_dir,
            )
            _SANDBOX_QUOTA_FILES[self] = {
                "file": file_obj,
                "root": root_dir,
                "path": candidate,
                "mode": mode,
                "size": current_size,
                "closed": False,
            }

    @staticmethod
    def _native_size(file_obj: Any, candidate: str) -> int:
        try:
            return int(os.fstat(file_obj.fileno()).st_size)
        except (AttributeError, OSError, ValueError):
            try:
                return int(os.path.getsize(candidate))
            except OSError:
                return 0

    def __getattribute__(self, name: str) -> Any:
        if name == "_state":
            raise AttributeError("沙箱文件对象不提供 _state 属性")
        return object.__getattribute__(self, name)

    def __getattr__(self, name: str) -> Any:
        if name == "_state" or name in _SANDBOX_FILE_ESCAPE_ATTRIBUTES:
            raise AttributeError(f"沙箱文件对象不提供 {name} 属性")
        return getattr(_sandbox_quota_file_state(self)["file"], name)

    def __enter__(self):
        _sandbox_quota_file_state(self)["file"].__enter__()
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.close()
        return False

    def close(self):
        state = _sandbox_quota_file_state(self)
        if state["closed"]:
            return None
        with _SANDBOX_FILE_QUOTA_LOCK:
            file_obj = state["file"]
            try:
                file_obj.flush()
                actual_size = self._native_size(file_obj, state["path"])
                _SANDBOX_QUOTA_TOTALS[state["root"]] = (
                    _SANDBOX_QUOTA_TOTALS.get(state["root"], 0)
                    + actual_size
                    - state["size"]
                )
                state["size"] = actual_size
            finally:
                state["closed"] = True
            try:
                return file_obj.close()
            finally:
                _SANDBOX_QUOTA_TOTALS.pop(state["root"], None)

    def __iter__(self):
        return self

    def __next__(self):
        return next(_sandbox_quota_file_state(self)["file"])

    def _stream_size(self) -> int:
        return int(_sandbox_quota_file_state(self)["size"])

    def _stream_position(self, current_size: int) -> int:
        state = _sandbox_quota_file_state(self)
        if "a" in state["mode"]:
            return current_size
        try:
            position = state["file"].tell()
            return max(0, int(position))
        except (AttributeError, OSError, ValueError, TypeError):
            return current_size

    def _check_projected_size(self, projected_size: int, current_size: int) -> None:
        if projected_size > MAX_GENERATED_FILE_BYTES:
            raise ValueError("生成文件超过 100 MiB 限制")
        state = _sandbox_quota_file_state(self)
        total = _SANDBOX_QUOTA_TOTALS.get(state["root"])
        if total is None:
            total = _sandbox_regular_file_bytes(state["root"])
            _SANDBOX_QUOTA_TOTALS[state["root"]] = total
        if (
            total - current_size + projected_size
            > MAX_GENERATED_TOTAL_BYTES
        ):
            raise ValueError("智能体生成文件总大小已达到 512 MiB 限制")

    def write(self, data: Any):
        with _SANDBOX_FILE_QUOTA_LOCK:
            state = _sandbox_quota_file_state(self)
            current_size = int(state["size"])
            position = self._stream_position(current_size)
            payload_size = _sandbox_write_size(state["file"], data)
            projected_size = max(current_size, position + payload_size)
            self._check_projected_size(projected_size, current_size)
            result = state["file"].write(data)
            delta = projected_size - current_size
            state["size"] = projected_size
            _SANDBOX_QUOTA_TOTALS[state["root"]] = (
                _SANDBOX_QUOTA_TOTALS.get(state["root"], 0) + delta
            )
            return result

    def writelines(self, lines: Iterable[Any]):
        for line in lines:
            self.write(line)

    def truncate(self, size: int | None = None):
        with _SANDBOX_FILE_QUOTA_LOCK:
            state = _sandbox_quota_file_state(self)
            current_size = int(state["size"])
            if size is None:
                size = self._stream_position(current_size)
            try:
                target_size = int(size)
            except (TypeError, ValueError) as exc:
                raise TypeError("truncate size must be an integer") from exc
            if target_size < 0:
                raise ValueError("negative truncate size")
            self._check_projected_size(target_size, current_size)
            result = state["file"].truncate(target_size)
            delta = target_size - current_size
            state["size"] = target_size
            _SANDBOX_QUOTA_TOTALS[state["root"]] = (
                _SANDBOX_QUOTA_TOTALS.get(state["root"], 0) + delta
            )
            return result


def _confined_open(root_dir: str, file, mode="r", *args, **kwargs):
    """Open a basename inside a bot directory with bounded write capability."""
    raw_path = os.fspath(file)
    if isinstance(raw_path, bytes):
        raw_path = os.fsdecode(raw_path)
    if not isinstance(raw_path, str):
        raise TypeError("沙箱文件路径必须是字符串或 PathLike")
    root_path = os.path.realpath(root_dir)
    candidate = os.path.realpath(
        os.path.join(root_path, os.path.basename(raw_path)),
    )
    if os.path.commonpath([root_path, candidate]) != root_path:
        raise PermissionError("沙箱文件路径超出智能体产出物目录")
    try:
        file_obj = open(candidate, mode, *args, **kwargs)
        if any(flag in mode for flag in "wax+"):
            return _QuotaFile(file_obj, root_path, candidate, mode)
        return file_obj
    except OSError as exc:
        raise OSError(f"无法访问沙箱文件: {candidate}") from exc


__all__ = [
    "MAX_GENERATED_FILE_BYTES",
    "MAX_GENERATED_FILES",
    "MAX_GENERATED_TOTAL_BYTES",
    "_SANDBOX_QUOTA_TOTALS",
    "_QuotaFile",
    "_asset_temp_path",
    "_commit_generated_asset",
    "_confined_open",
    "_pdf_report_data",
    "_sandbox_quota_file_state",
    "_sandbox_regular_file_bytes",
    "_sandbox_write_size",
    "_save_generated_file",
]
