"""Resolve skill review targets through the same identity and hash boundaries."""

from __future__ import annotations

from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import re
import stat

from core.runtime_context import runtime_auth_scope, runtime_is_admin, runtime_is_operator, runtime_user_id
from .bundles import safe_path, script_suffix
from .store import ExtensionNotFound, ExtensionPermissionError
from .validations import digest


@contextmanager
def review_identity(user):
    # Routes normally inherit these from AuthenticationMiddleware. Explicit
    # binding also makes the manager adapter safe in apps using dependencies.
    values = [(runtime_auth_scope, user.auth_scope), (runtime_user_id, user.subject),
              (runtime_is_admin, user.is_admin), (runtime_is_operator, user.is_operator)]
    tokens = [(variable, variable.set(value)) for variable, value in values]
    try:
        yield
    finally:
        for variable, token in reversed(tokens):
            variable.reset(token)


def skill_package_target(extensions, scope, asset_id: str, version_id: str, script: str) -> tuple[dict, str | dict, dict, str]:
    asset = extensions.store.get_asset(scope, asset_id)
    if asset["kind"] != "skill_package" or not asset["enabled"]:
        raise ExtensionPermissionError("此技能不可验证")
    version = next((item for item in extensions.store.list_versions(scope, asset_id) if item["id"] == version_id), None)
    if not version:
        raise ExtensionNotFound("技能版本不存在")
    script = safe_path(script)
    if not script_suffix(script):
        raise ValueError("请选择 scripts/ 内的脚本进行合成验证")
    python = script.endswith(".py")
    content = extensions.blobs.read(version["digest"], version["manifest"], script, **({"limit": 64 * 1024} if python else {}))
    target = {"kind": "skill_package", "asset_id": asset_id, "version_id": version_id, "digest": version["digest"],
              "script": script, "code_digest": hashlib.sha256(content).hexdigest()}
    if not python:
        # History must remain readable even when the deployment profile has
        # been disabled. Registration/execution checks its current availability.
        target["executor"] = "container"
        return target, version, {}, "container-stdio-json-v1"
    try:
        return target, content.decode("utf-8-sig"), {}, "description-map"
    except UnicodeError:
        raise ValueError("技能脚本必须为 UTF-8") from None


def script_skill_version(manager, bot_id: str, name: str, revision: int) -> tuple[dict, str]:
    if not re.fullmatch(r"[a-zA-Z0-9_]{1,128}", name):
        raise ValueError("技能名称不合法")
    versions = manager.list_script_skill_versions(bot_id, name)
    version = next((item for item in versions if item["revision"] == revision), None)
    if version is None:
        raise ExtensionNotFound("技能历史版本不存在")
    path = Path(manager._script_skill_source_path(bot_id, version))
    skills_dir_fn = getattr(manager, "_script_skills_dir", None)
    if callable(skills_dir_fn):
        skills_root = Path(skills_dir_fn(bot_id)).resolve()
        # Check symlink components only relative to the resolved script-skills root
        # so macOS system prefixes like /var -> /private/var remain valid.
        current = path
        while True:
            if current.is_symlink():
                raise ValueError("技能源码不能是链接")
            try:
                if current.resolve() == skills_root:
                    break
            except OSError:
                pass
            if current.parent == current:
                raise ValueError("技能源码必须位于脚本技能目录内")
            current = current.parent
    else:
        for component in (path, *path.parents):
            if component in {Path("/var"), Path("/tmp"), Path("/etc")}:
                continue
            if component.is_symlink():
                raise ValueError("技能源码不能是链接")
    metadata = path.lstat()
    if not stat.S_ISREG(metadata.st_mode):
        raise ValueError("技能源码不能是特殊文件")
    if metadata.st_size > 64 * 1024:
        raise ValueError("历史源码超过读取限制")
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError("技能源码不能是特殊文件")
        content = stream.read(64 * 1024 + 1)
    if len(content) > 64 * 1024 or hashlib.sha256(content).hexdigest() != version["code_sha256"]:
        raise ValueError("历史源码完整性检查失败")
    try:
        return version, content.decode("utf-8")
    except UnicodeError:
        raise ValueError("技能脚本必须为 UTF-8") from None


def script_skill_target(manager, bot_id: str, name: str, revision: int) -> tuple[dict, str, dict, str]:
    version, code = script_skill_version(manager, bot_id, name, revision)
    schema, schema_format = version.get("input_schema", {}), version.get("schema_format", "description-map")
    target = {"kind": "script_skill", "bot_id": bot_id, "name": name, "revision": revision,
              "code_digest": version["code_sha256"], "contract_digest": digest([schema_format, schema])}
    # Identity and raw diffs retain the on-disk bytes, including a UTF-8 BOM;
    # AST validation consumes source text with the optional marker removed.
    return target, code.removeprefix("\ufeff"), schema, schema_format


def check_validation_capability(manager, *, package: bool):
    from core.agent.capabilities import load_capability_snapshot

    snapshot = load_capability_snapshot(manager)
    snapshot.validate_scope(manager)
    required = "skill_package_scripts" if package else "script_skills"
    if not snapshot.enabled(required, "agent"):
        raise ExtensionPermissionError("技能验证能力已停用")


def script_skill_diff(manager, bot_id: str, name: str, before_revision: int, after_revision: int) -> dict:
    from .version_diff import compare_versions

    versions, contents, contracts = [], {}, []
    for revision in (before_revision, after_revision):
        version, code = script_skill_version(manager, bot_id, name, revision)
        content = code.encode()
        contents[version["code_sha256"]] = content
        versions.append({"id": str(revision), "asset_id": digest([bot_id, name]), "digest": version["code_sha256"],
                         "manifest": {"files": {"skill.py": {"sha256": version["code_sha256"], "size": len(content)}}}})
        contracts.append({"revision": revision, "schema_format": version.get("schema_format", "description-map"),
                          "input_schema": version.get("input_schema", {})})

    class Sources:
        def read(self, blob_digest, manifest, path, *, limit=None):
            value = contents[blob_digest]
            if limit is not None and len(value) > limit:
                raise ValueError("技能源码超过读取限制")
            return value

    result = compare_versions(Sources(), *versions)
    result["contracts"] = contracts
    return result
