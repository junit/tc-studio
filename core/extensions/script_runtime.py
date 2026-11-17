"""Digest-pinned, deployment-owned Bash/Node/CLI profiles; no host execution."""

from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import time
import uuid

import anyio
from pydantic import BaseModel, ConfigDict, Field, field_validator

from .bundles import safe_path
from .stdio import StdioTemplate, docker_client_environment
from .quotas import ExtensionQuotaExceeded
from .store import ExtensionConflict, ExtensionPermissionError, encode
from .work_limits import work_slot

MAX_PACKAGE = 8 * 1024 * 1024
MAX_WIRE = 6 * 1024 * 1024


class ScriptProfile(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(pattern="^[a-z][a-z0-9-]{0,47}$")
    label: str = Field(min_length=1, max_length=80)
    image: str = Field(max_length=512)
    launcher: str = "/usr/local/bin/python3"
    command: list[str] = Field(min_length=2, max_length=16)
    suffixes: list[str] = Field(min_length=1, max_length=8)
    timeout: int = Field(default=20, ge=1, le=30, strict=True)

    @field_validator("image")
    @classmethod
    def fixed_image(cls, value):
        return StdioTemplate.fixed_image(value)

    @field_validator("launcher")
    @classmethod
    def executable(cls, value):
        if not re.fullmatch(r"/[A-Za-z0-9_./-]{1,255}", value) or ".." in value.split("/"):
            raise ValueError("运行时 launcher 必须为镜像内绝对路径")
        return value

    @field_validator("command")
    @classmethod
    def argv(cls, value):
        if value.count("{script}") != 1 or value[0] == "{script}":
            raise ValueError("运行时 command 必须包含且只包含一个 {script} 参数")
        StdioTemplate.argv(value)
        if any("{" in item or "}" in item for item in value if item != "{script}"):
            raise ValueError("运行时不接受其他命令占位符")
        return value

    @field_validator("suffixes")
    @classmethod
    def extensions(cls, value):
        if len(set(value)) != len(value) or any(not re.fullmatch(r"\.[a-z0-9]{1,12}", item) or item in {".py", ".md", ".txt"} for item in value):
            raise ValueError("运行时 suffixes 必须为不重复的脚本扩展名；Python 保留原执行器")
        return value

    def fingerprint(self):
        return hashlib.sha256(encode(self.model_dump(mode="json")).encode()).hexdigest()


def profiles() -> list[ScriptProfile]:
    raw = os.getenv("TC_STUDIO_SKILL_RUNTIME_PROFILES", "[]")
    try:
        if len(raw.encode()) > 64 * 1024:
            raise ValueError()
        values = json.loads(raw)
        if not isinstance(values, list) or len(values) > 16:
            raise ValueError()
        result = [ScriptProfile.model_validate(value) for value in values]
        suffixes = [item for profile in result for item in profile.suffixes]
        if len({p.id for p in result}) != len(result) or len(set(suffixes)) != len(suffixes):
            raise ValueError()
        return result
    except (ValueError, TypeError, RecursionError):
        raise ValueError("部署的技能运行时配置无效，请联系管理员检查") from None


def profile_for(script: str) -> ScriptProfile:
    path = safe_path(script)
    if not path.startswith("scripts/"):
        raise ValueError("只能执行技能 scripts/ 目录内的脚本")
    if os.getenv("TC_STUDIO_SKILL_DOCKER_ENABLED", "").lower() != "true":
        raise ValueError("部署尚未启用技能容器运行时")
    profile = next((p for p in profiles() if PurePosixPath(path).suffix in p.suffixes), None)
    if profile is None:
        raise ValueError("此脚本没有可用的受控运行时，请联系部署管理员")
    return profile


def runtime_catalog() -> dict:
    enabled = os.getenv("TC_STUDIO_SKILL_DOCKER_ENABLED", "").lower() == "true"
    return {"python": "controlled", "container_enabled": enabled,
            "profiles": [{"id": p.id, "label": p.label, "suffixes": p.suffixes, "timeout": p.timeout,
                          "fingerprint": p.fingerprint()} for p in profiles()] if enabled else []}


def execution_payload(service, install: dict, script: str, arguments: dict, profile: ScriptProfile) -> bytes:
    safe_path(script)
    if not script.startswith("scripts/") or PurePosixPath(script).suffix not in profile.suffixes:
        raise ValueError("脚本与受控运行时不匹配")
    if script not in install["manifest"]["files"]:
        raise ValueError("脚本不存在于本次固定技能版本")
    if not isinstance(arguments, dict):
        raise ValueError("脚本入参必须为 JSON 对象")
    encode(arguments, limit=128 * 1024)
    files, total = {}, 0
    for name in install["manifest"]["files"]:
        data = service.blobs.read(install["digest"], install["manifest"], name)
        total += len(data)
        if total > MAX_PACKAGE:
            raise ValueError("技能容器单次执行最多装载 8 MiB 包内容")
        files[name] = base64.b64encode(data).decode()
    payload = json.dumps({"files": files, "script": script, "command": profile.command, "arguments": arguments,
                          "timeout": profile.timeout}, allow_nan=False, ensure_ascii=True).encode()
    if len(payload) > 12 * 1024 * 1024:
        raise ValueError("技能容器输入超过 12 MiB 协议限制")
    return payload


def _decode_result(data: bytes) -> dict:
    try:
        value = json.loads(data)
        if not isinstance(value, dict) or set(value) != {"result", "artifacts"}:
            raise ValueError()
        encode(value["result"], limit=128 * 1024)
        if not isinstance(value["artifacts"], list) or len(value["artifacts"]) > 16:
            raise ValueError()
        total, names, artifacts = 0, set(), []
        for artifact in value["artifacts"]:
            if not isinstance(artifact, dict) or set(artifact) != {"name", "content"}:
                raise ValueError()
            name = safe_path(artifact["name"])
            if "/" in name or name.startswith(".") or len(name) > 128 or name.casefold() in names:
                raise ValueError()
            names.add(name.casefold())
            content = base64.b64decode(artifact["content"], validate=True)
            total += len(content)
            if len(content) > 1024 * 1024 or total > 4 * 1024 * 1024:
                raise ValueError()
            artifacts.append((name, content))
        return {"success": True, "result": value["result"], "artifacts": artifacts}
    except (ValueError, KeyError, TypeError, RecursionError, UnicodeError):
        raise ValueError("技能容器未返回有效结果，或输出超过限制") from None


def _script_group_error(error: BaseException) -> tuple[BaseException | None, bool]:
    """Recover domain failures hidden by an anyio task-group exception group."""
    pending, visited, broken_pipe = [error], 0, False
    while pending and visited < 128:
        item = pending.pop()
        visited += 1
        if isinstance(item, BaseExceptionGroup):
            pending.extend(item.exceptions[:128])
        elif isinstance(item, (ExtensionConflict, ExtensionPermissionError, ExtensionQuotaExceeded)):
            return item, broken_pipe
        elif isinstance(item, (BrokenPipeError, anyio.BrokenResourceError)):
            broken_pipe = True
    return None, broken_pipe


async def _check_image(docker: str, image: str, environment: dict) -> None:
    """An image VOLUME silently creates writable disk outside our tmpfs caps."""
    process, data = None, bytearray()
    try:
        with anyio.fail_after(5):
            with anyio.CancelScope(shield=True):
                process = await anyio.open_process(
                    [docker, "image", "inspect", image, "--format", "{{json .Config.Volumes}}"],
                    env=environment, stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
            async for chunk in process.stdout:
                if len(data) + len(chunk) > 4096:
                    raise ValueError("技能镜像配置超过限制")
                data.extend(chunk)
            await process.wait()
            if process.returncode:
                raise ValueError("技能镜像未预先安装或暂不可用")
        if json.loads(data) not in (None, {}):
            raise ValueError("技能镜像不能声明 VOLUME；只能使用受限 tmpfs")
    except (json.JSONDecodeError, UnicodeError, RecursionError):
        raise ValueError("技能镜像配置无效") from None
    except TimeoutError:
        raise ValueError("技能镜像检查超时") from None
    finally:
        if process is not None:
            with anyio.CancelScope(shield=True):
                if process.returncode is None:
                    try:
                        process.kill()
                    except ProcessLookupError:
                        pass
                with anyio.move_on_after(2):
                    await process.aclose()


async def execute_script(service, scope, install: dict, script: str, arguments: dict,
                         profile: ScriptProfile, *, guard) -> dict:
    docker = shutil.which("docker")
    if not docker:
        raise ValueError("部署未安装 Docker 客户端")
    payload = execution_payload(service, install, script, arguments, profile)
    launcher = Path(__file__).with_name("script_worker.py").read_text()
    name = "tc-studio-skill-package-" + uuid.uuid4().hex
    instance = hashlib.sha256(os.path.realpath(service.store.path).encode()).hexdigest()
    args = [docker, "run", "--rm", "--pull=never", "--init", "--no-healthcheck", "--log-driver=none", "--ipc=none", "--name", name,
            "--label", "tc-studio.extension=skill_package", "--label", "tc-studio.instance=" + instance,
            "--label", "tc-studio.expires-at=" + str(time.time() + 45), "--read-only", "--cap-drop=ALL",
            "--security-opt=no-new-privileges", "--pids-limit=32", "--memory=512m", "--memory-swap=512m", "--cpus=1",
            "--ulimit", "nofile=128:128", "--user=65534:65534", "--network=none",
            "--tmpfs", "/tmp:rw,noexec,nosuid,nodev,size=32m,mode=1777",
            "--tmpfs", "/work:rw,noexec,nosuid,nodev,size=32m,mode=1777", "--workdir=/work",
            "--entrypoint", profile.launcher, "-i", profile.image, "-I", "-S", "-c", launcher, "/work"]
    # Docker client configuration stays on the host. None of it is passed via
    # --env, a mount, a socket or an RPC tool into the script's container.
    environment = docker_client_environment()
    output, errors = bytearray(), bytearray()
    with work_slot(service.store, scope, "skill-container", ttl=120) as check_slot:
        guard()
        if profile_for(script).fingerprint() != profile.fingerprint():
            raise ExtensionConflict("技能运行时已变更，请重新确认")
        check_slot()
        await _check_image(docker, profile.image, environment)
        guard()
        check_slot()
        if profile_for(script).fingerprint() != profile.fingerprint():
            raise ExtensionConflict("技能运行时已变更，请重新确认")
        process = None
        try:
            with anyio.fail_after(profile.timeout + 5):
                await anyio.lowlevel.checkpoint_if_cancelled()
                # Cancellation must not land between OS process creation and
                # assigning the handle needed by the bounded finally cleanup.
                with anyio.CancelScope(shield=True):
                    process = await anyio.open_process(args, env=environment, start_new_session=True)
                stdout_done, stderr_done = anyio.Event(), anyio.Event()

                async def send():
                    await process.stdin.send(payload)
                    await process.stdin.aclose()

                async def receive(stream, target, limit, done):
                    try:
                        async for chunk in stream:
                            if len(target) + len(chunk) > limit:
                                raise ValueError("技能容器输出超过限制")
                            target.extend(chunk)
                    finally:
                        done.set()

                async def watch():
                    while True:
                        guard()
                        check_slot()
                        if profile_for(script).fingerprint() != profile.fingerprint():
                            raise ExtensionConflict("技能运行时已变更，执行已终止")
                        await anyio.sleep(0.1)

                async with anyio.create_task_group() as tasks:
                    tasks.start_soon(send)
                    tasks.start_soon(receive, process.stdout, output, MAX_WIRE, stdout_done)
                    tasks.start_soon(receive, process.stderr, errors, 32 * 1024, stderr_done)
                    tasks.start_soon(watch)
                    await process.wait()
                    await stdout_done.wait()
                    await stderr_done.wait()
                    tasks.cancel_scope.cancel()
                if process.returncode:
                    raise ValueError("技能容器执行失败；请检查镜像、脚本协议和资源限制")
            guard()
            check_slot()
            return _decode_result(bytes(output))
        except TimeoutError:
            raise ValueError("技能容器执行超时，已请求终止") from None
        except ExceptionGroup as group:
            domain, broken_pipe = _script_group_error(group)
            if domain is not None:
                raise domain from None
            if broken_pipe:
                raise ValueError("技能容器连接中断，执行结果未知，请核对产出") from None
            raise ValueError("技能容器执行已中止；请核对权限、运行时和输出限制") from None
        except (BrokenPipeError, anyio.BrokenResourceError):
            raise ValueError("技能容器连接中断，执行结果未知，请核对产出") from None
        finally:
            with anyio.CancelScope(shield=True):
                with anyio.move_on_after(10):
                    await anyio.run_process([docker, "rm", "-f", name], env=environment,
                                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
                if process is not None:
                    if process.returncode is None:
                        try:
                            process.kill()
                        except ProcessLookupError:
                            pass
                    with anyio.move_on_after(2):
                        await process.aclose()
