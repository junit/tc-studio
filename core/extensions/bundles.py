"""Agent Skills format and immutable bundles. Importing never executes package code.

Format: https://agentskills.io/specification
Validation concepts follow agentskills/agentskills skills-ref (Apache-2.0);
the bounded archive/storage implementation below is specific to TC Studio.
"""

from __future__ import annotations

from contextlib import contextmanager
import hashlib
import io
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import struct
import threading
import time
import unicodedata
import zipfile
from typing import Any, Iterable, Iterator

import strictyaml

from core.file_storage import fcntl
from .store import ExtensionConflict, encode

MAX_ARCHIVE = 16 * 1024 * 1024
MAX_EXPANDED = 32 * 1024 * 1024
MAX_MEMBER = 4 * 1024 * 1024
MAX_MEMBERS = 512
MAX_INSTRUCTIONS = 128 * 1024

_storage_locks: dict[str, threading.Lock] = {}
_storage_locks_guard = threading.Lock()
_storage_lock_state = threading.local()


def safe_path(name: str) -> str:
    if not isinstance(name, str) or not name or len(name) > 512:
        raise ValueError("技能资源路径无效")
    if "\\" in name or ":" in name or any(ord(char) < 32 for char in name):
        raise ValueError("技能资源路径包含非法字符")
    path = PurePosixPath(name)
    if path.is_absolute() or any(part in {"", ".", ".."} for part in name.split("/")):
        raise ValueError("技能资源路径越界")
    if unicodedata.normalize("NFC", name) != name:
        raise ValueError("技能资源路径必须使用 NFC 编码")
    return path.as_posix()


def script_suffix(name: str) -> str:
    """Candidate interpreter suffix; documents and suffixless resources cannot run.

    Other suffixes remain candidates, since deployment profiles can supply an
    arbitrary fixed CLI. Their presence never grants execution permission.
    """
    path = PurePosixPath(name)
    suffix = path.suffix
    return suffix if name.startswith("scripts/") and re.fullmatch(r"\.[a-z0-9]{1,12}", suffix) and suffix not in {".md", ".txt"} else ""


def parse_skill(data: bytes, *, directory_name: str | None = None) -> dict[str, Any]:
    if len(data) > MAX_INSTRUCTIONS:
        raise ValueError("SKILL.md 超过 128 KiB")
    try:
        text = data.decode("utf-8-sig").replace("\r\n", "\n")
    except UnicodeError as exc:
        raise ValueError("SKILL.md 必须为 UTF-8") from exc
    if not text.startswith("---\n") or "\n---\n" not in text[4:]:
        raise ValueError("SKILL.md 缺少 YAML frontmatter")
    header, body = text[4:].split("\n---\n", 1)
    if len(header.encode()) > 16 * 1024:
        raise ValueError("技能 frontmatter 超过 16 KiB")
    try:
        metadata = strictyaml.load(header).data
    except strictyaml.YAMLError as exc:
        raise ValueError("技能 frontmatter 无效，禁止重复键、标签及 YAML 别名") from exc
    if not isinstance(metadata, dict):
        raise ValueError("技能 frontmatter 必须是对象")
    name, description = metadata.get("name"), metadata.get("description")
    if not isinstance(name, str) or not 1 <= len(name) <= 64 or unicodedata.normalize("NFC", name) != name:
        raise ValueError("技能名称必须为 1–64 个规范化字符")
    if name.startswith("-") or name.endswith("-") or "--" in name or any(
        char != "-" and (not char.isalnum() or char != char.lower()) for char in name
    ):
        raise ValueError("技能名称只能包含小写字母、数字和单连字符")
    if directory_name is not None and name != directory_name:
        raise ValueError("技能名称必须与包目录一致")
    if not isinstance(description, str) or not description.strip() or len(description) > 1024:
        raise ValueError("技能 description 必须为 1–1024 个字符")
    if not body.strip():
        raise ValueError("技能指令正文不能为空")
    if "compatibility" in metadata and (not isinstance(metadata["compatibility"], str) or len(metadata["compatibility"]) > 500):
        raise ValueError("技能 compatibility 必须为最多 500 字符的字符串")
    for key in ("license", "allowed-tools"):
        if key in metadata and not isinstance(metadata[key], str):
            raise ValueError(f"技能 {key} 必须是字符串")
    interaction_mode: str | None = None
    if "interaction_mode" in metadata:
        raw_mode = metadata["interaction_mode"]
        if not isinstance(raw_mode, str) or raw_mode not in {"standard", "interview"}:
            raise ValueError("技能 interaction_mode 必须为 standard 或 interview")
        interaction_mode = raw_mode
    if "metadata" in metadata and (
        not isinstance(metadata["metadata"], dict) or any(not isinstance(value, str) for value in metadata["metadata"].values())
    ):
        raise ValueError("技能 metadata 必须是字符串映射")
    return {
        "name": name,
        "description": description.strip(),
        "interaction_mode": interaction_mode,
        "frontmatter": metadata,
        "instructions": body.strip(),
    }


def package_name_from(value: str, *, fallback: str = "script-skill") -> str:
    """Map an arbitrary identifier onto the parse_skill name rule."""
    name = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")
    return name[:64].rstrip("-") or fallback


def rename_skill_markdown(markdown: str, name: str) -> str:
    """Replace only the frontmatter name; other fields, comments and the body stay as written."""
    text = markdown.replace("\r\n", "\n")
    if not text.startswith("---\n") or "\n---\n" not in text[4:]:
        raise ValueError("SKILL.md 缺少 YAML frontmatter")
    header, body = text[4:].split("\n---\n", 1)
    try:
        document = strictyaml.load(header)
        document["name"] = name
        rendered = document.as_yaml()
    except strictyaml.YAMLError as exc:
        raise ValueError("技能 frontmatter 无效，禁止重复键、标签及 YAML 别名") from exc
    return "---\n" + rendered + ("" if rendered.endswith("\n") else "\n") + "---\n" + body


def _inspect_entries(entries: Iterable[tuple[str, bytes | None]]) -> tuple[dict[str, Any], dict[str, bytes]]:
    # None is reserved for ZIP directory records; inspect_files accepts bytes only.
    files: dict[str, bytes] = {}
    seen: set[str] = set()
    namespace: dict[str, tuple[str, bool]] = {}
    total = 0
    for count, entry in enumerate(entries, 1):
        if count > MAX_MEMBERS:
            raise ValueError("技能包成员数量超过 512")
        try:
            name, content = entry
        except (TypeError, ValueError) as exc:
            raise ValueError("技能文件条目必须为路径和 bytes") from exc
        name = safe_path(name)
        key = name.casefold()
        if key in seen:
            raise ValueError("技能包包含重名或大小写冲突的成员")
        seen.add(key)
        parts = name.split("/")
        for index in range(1, len(parts) + 1):
            prefix = "/".join(parts[:index])
            directory = index < len(parts) or content is None
            previous = namespace.get(prefix.casefold())
            if previous is not None:
                if previous[0] != prefix:
                    raise ValueError("技能包包含大小写冲突的路径")
                if previous[1] != directory:
                    raise ValueError("技能包文件与目录路径冲突")
            namespace[prefix.casefold()] = (prefix, directory)
        if content is None:
            continue
        if not isinstance(content, bytes):
            raise ValueError("技能文件内容必须为 bytes")
        total += len(content)
        if len(content) > MAX_MEMBER or total > MAX_EXPANDED:
            raise ValueError("技能包超过单文件 4 MiB 或展开 32 MiB 限制")
        files[name] = content
    roots = [name for name in files if name == "SKILL.md" or name.count("/") == 1 and name.endswith("/SKILL.md")]
    if len(roots) != 1:
        raise ValueError("每个安装包必须且只能包含一个根 SKILL.md")
    root = roots[0].removesuffix("SKILL.md")
    if any(not name.startswith(root) and name != root.rstrip("/") for name, _ in namespace.values()) or any(
        name.casefold().endswith("/skill.md") and name != roots[0] for name in files
    ):
        raise ValueError("安装包不能包含技能目录外的文件或嵌套技能")
    normalized = {name[len(root):]: content for name, content in files.items()}
    manifest = parse_skill(normalized["SKILL.md"], directory_name=root.rstrip("/") or None)
    manifest["files"] = {
        name: {"sha256": hashlib.sha256(content).hexdigest(), "size": len(content)} for name, content in sorted(normalized.items())
    }
    unsupported = sorted({suffix for name in normalized if (suffix := script_suffix(name)) and suffix != ".py"})
    # Keep the existing manifest shape stable. ``unsupported_script_types`` is
    # the package's declared non-Python script set; the deployment catalog is
    # consulted later to decide which of those can actually run.
    manifest["runtime"] = {"python": "controlled", "unsupported_script_types": unsupported, "dependencies_installed": False}
    manifest["trust"] = "unreviewed"
    manifest["validation"] = "not_run"
    return manifest, normalized


def inspect_files(entries: Iterable[tuple[str, bytes]]) -> tuple[dict[str, Any], dict[str, bytes]]:
    """Inspect supplied relative paths and bytes, never reading host paths.

    Accept a root SKILL.md or one wrapper matching its frontmatter name. Paths
    are literal (including percent escapes). Limits count supplied files, not
    their implicit parent directories; ZIP-only limits do not apply here.
    """
    def checked_entries():
        for entry in entries:
            try:
                name, content = entry
            except (TypeError, ValueError) as exc:
                raise ValueError("技能文件条目必须为路径和 bytes") from exc
            if not isinstance(content, bytes):
                raise ValueError("技能文件内容必须为 bytes")
            yield name, content

    return _inspect_entries(checked_entries())


def _preflight_zip_directory(data: bytes) -> None:
    """Bound ZIP central-directory allocations before zipfile constructs ZipInfo objects."""
    end = data.rfind(b"PK\x05\x06", max(0, len(data) - 65557))
    if end < 0 or len(data) - end < 22:
        raise ValueError("技能包必须是有效的 ZIP 文件")
    _, disk, start_disk, on_disk, entries, directory_size, offset, comment = (
        struct.unpack_from("<4s4H2IH", data, end)
    )
    if (
        disk
        or start_disk
        or on_disk != entries
        or entries > MAX_MEMBERS
        or directory_size > 2 * 1024 * 1024
        or offset + directory_size != end
        or end + 22 + comment != len(data)
    ):
        raise ValueError("技能 ZIP 成员数量超过 512 或使用不支持的格式")
    position, actual = offset, 0
    while position < end:
        if data[position : position + 4] != b"PK\x01\x02" or position + 46 > end:
            raise ValueError("技能包必须是有效的 ZIP 文件")
        name_size, extra_size, comment_size = struct.unpack_from("<3H", data, position + 28)
        position += 46 + name_size + extra_size + comment_size
        actual += 1
        if actual > MAX_MEMBERS or position > end:
            raise ValueError("技能 ZIP 成员数量超过 512")
    if actual != entries:
        raise ValueError("技能包必须是有效的 ZIP 文件")


def inspect_zip(data: bytes) -> tuple[dict[str, Any], dict[str, bytes]]:
    if not data or len(data) > MAX_ARCHIVE:
        raise ValueError("技能 ZIP 必须小于 16 MiB")
    _preflight_zip_directory(data)
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            members = archive.infolist()
            if len(members) > MAX_MEMBERS:
                raise ValueError("技能 ZIP 成员数量超过 512")

            def entries():
                total = 0
                for member in members:
                    # ZipInfo truncates filename at NUL while keeping orig_filename.
                    if member.orig_filename != member.filename:
                        raise ValueError("技能 ZIP 成员路径无效")
                    directory = member.is_dir()
                    name = safe_path(member.filename[:-1] if directory else member.filename)
                    mode = member.external_attr >> 16
                    if stat.S_IFMT(mode) not in {0, stat.S_IFDIR if directory else stat.S_IFREG} or member.flag_bits & 1:
                        raise ValueError("技能 ZIP 禁止链接、特殊文件和加密成员")
                    if directory:
                        if member.file_size:
                            raise ValueError("技能 ZIP 目录不能包含文件内容")
                        yield name, None
                        continue
                    total += member.file_size
                    if member.file_size > MAX_MEMBER or total > MAX_EXPANDED or member.file_size > max(4096, member.compress_size * 100):
                        raise ValueError("技能 ZIP 超过解压大小或压缩比限制")
                    with archive.open(member) as source:
                        content = source.read(MAX_MEMBER + 1)
                    if len(content) != member.file_size or len(content) > MAX_MEMBER:
                        raise ValueError("技能 ZIP 成员大小不一致")
                    yield name, content

            return _inspect_entries(entries())
    except (zipfile.BadZipFile, RuntimeError, NotImplementedError, EOFError) as exc:
        raise ValueError("技能 ZIP 已损坏或使用不支持的压缩格式") from exc


class BundleStore:
    def __init__(self, root: str | Path):
        self.root = Path(root).absolute()
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self.root.is_symlink():
            raise ValueError("技能存储根目录不能是链接")
        self.root = self.root.resolve()

    @contextmanager
    def locked(self, *, timeout: float = 5) -> Iterator[None]:
        """Fence publication through its SQL commit against collection on this host.

        The OS releases the lock after process death. No network operation belongs
        inside this context. A bounded wait keeps a busy store recoverable in UI.
        """
        if fcntl is None:
            raise ValueError("扩展包写入与回收需要支持 POSIX 文件锁的平台")
        key = str(self.root)
        held = getattr(_storage_lock_state, "held", set())
        if key in held:
            yield
            return
        with _storage_locks_guard:
            local_lock = _storage_locks.setdefault(key, threading.Lock())
        deadline = time.monotonic() + timeout
        if not local_lock.acquire(timeout=max(0, timeout)):
            raise ExtensionConflict("技能文件存储正忙，请稍后重试")
        fd = None
        try:
            fd = os.open(self.root / ".storage.lock", os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
            os.fchmod(fd, 0o600)
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise ExtensionConflict("技能文件存储正忙，请稍后重试") from None
                    time.sleep(min(0.02, max(0, deadline - time.monotonic())))
            _storage_lock_state.held = held | {key}
            try:
                yield
            finally:
                _storage_lock_state.held = held
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            if fd is not None:
                os.close(fd)
            local_lock.release()

    def publish(self, files: dict[str, bytes]) -> str:
        with self.locked():
            return self._publish(files)

    @staticmethod
    def fingerprint(files: dict[str, bytes]) -> str:
        descriptor = {safe_path(name): hashlib.sha256(content).hexdigest() for name, content in sorted(files.items())}
        return hashlib.sha256(encode(descriptor, limit=256 * 1024).encode()).hexdigest()

    def _publish(self, files: dict[str, bytes]) -> str:
        descriptor = {safe_path(name): hashlib.sha256(content).hexdigest() for name, content in sorted(files.items())}
        digest = hashlib.sha256(encode(descriptor, limit=256 * 1024).encode()).hexdigest()
        target = self.root / digest
        if target.is_dir():
            self._verify(target, descriptor)
            return digest
        # A deterministic stage belongs to the same reserved digest. After a
        # killed writer it remains charged until collected or safely replaced.
        staging = self.root / (".stage-" + digest)
        if staging.is_symlink():
            raise ValueError("技能临时目录不能是链接")
        if staging.exists():
            shutil.rmtree(staging)
        staging.mkdir(mode=0o700)
        try:
            for name, content in files.items():
                path = staging / safe_path(name)
                path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "wb") as stream:
                    stream.write(content)
                    stream.flush()
                    os.fsync(stream.fileno())
            try:
                os.rename(staging, target)
            except OSError:
                if not target.is_dir():
                    raise
                self._verify(target, descriptor)
            directory_fd = os.open(self.root, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
            return digest
        finally:
            shutil.rmtree(staging, ignore_errors=True)

    def collect_unreferenced(
        self, protected: set[str], *, older_than: float, dry_run: bool, limit: int,
    ) -> dict[str, Any]:
        """Called with the same lock held while the caller reads SQL references."""
        with self.locked():
            entries = []
            with os.scandir(self.root) as directories:
                for entry in directories:
                    is_bundle = re.fullmatch(r"[0-9a-f]{64}", entry.name) is not None
                    is_stage = entry.name.startswith(".stage-")
                    if not (is_bundle or is_stage) or entry.name in protected:
                        continue
                    if not entry.is_dir(follow_symlinks=False) or entry.stat(follow_symlinks=False).st_mtime >= older_than:
                        continue
                    path = Path(entry.path)
                    size = 0
                    for parent, children, files in os.walk(path, followlinks=False):
                        children[:] = [child for child in children if not (Path(parent) / child).is_symlink()]
                        for name in files:
                            metadata = (Path(parent) / name).lstat()
                            if stat.S_ISREG(metadata.st_mode):
                                size += metadata.st_size
                    if not dry_run:
                        shutil.rmtree(path)
                    entries.append({"name": entry.name, "kind": "bundle" if is_bundle else "staging", "bytes": size})
                    if len(entries) >= limit:
                        break
            if entries and not dry_run:
                directory_fd = os.open(self.root, os.O_RDONLY)
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
            eligible_bytes = sum(entry["bytes"] for entry in entries)
            return {"dry_run": dry_run, "candidates": len(entries), "removed": 0 if dry_run else len(entries),
                    "eligible_bytes": eligible_bytes, "removed_bytes": 0 if dry_run else eligible_bytes,
                    "batch_limit_reached": len(entries) == limit, "entries": entries}

    @staticmethod
    def _verify(directory: Path, descriptor: dict[str, str]) -> None:
        if directory.is_symlink() or not directory.is_dir():
            raise ValueError("技能内容完整性检查失败")
        for name, digest in descriptor.items():
            path = directory / safe_path(name)
            parent = path.parent
            while parent != directory:
                if parent.is_symlink():
                    raise ValueError("技能资源不能是链接")
                parent = parent.parent
            if path.is_symlink():
                raise ValueError("技能资源不能是链接")
            metadata = path.lstat()
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_size > MAX_MEMBER:
                raise ValueError("技能资源不能是特殊文件或超过大小限制")
            fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
            with os.fdopen(fd, "rb") as stream:
                if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                    raise ValueError("技能资源不能是特殊文件")
                content = stream.read(MAX_MEMBER + 1)
            if len(content) > MAX_MEMBER or hashlib.sha256(content).hexdigest() != digest:
                raise ValueError("技能内容完整性检查失败")

    def read(self, digest: str, manifest: dict[str, Any], name: str, *, limit: int = MAX_MEMBER) -> bytes:
        import re
        if not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ValueError("技能内容摘要无效")
        name = safe_path(name)
        entry = manifest.get("files", {}).get(name)
        if not isinstance(entry, dict) or entry.get("size", MAX_MEMBER + 1) > limit:
            raise ValueError("技能资源不存在或超过读取限制")
        path = self.root / digest / name
        if any(component.is_symlink() for component in (path, *path.parents)) or not path.is_file():
            raise ValueError("技能资源不能是链接或特殊文件")
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(fd, "rb") as stream:
            content = stream.read(limit + 1)
        if len(content) != entry.get("size") or hashlib.sha256(content).hexdigest() != entry.get("sha256"):
            raise ValueError("技能资源完整性检查失败")
        return content
