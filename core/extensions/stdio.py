"""Approved, digest-pinned container templates; no user supplied host commands."""

from __future__ import annotations

from contextlib import asynccontextmanager
import os
import hashlib
import json
import math
import re
import shutil
import uuid
import time

import anyio
from mcp import StdioServerParameters, stdio_client
from pydantic import BaseModel, ConfigDict, Field, field_validator

from core.runtime_context import AuthScope
from .secrets import SecretVault
from .store import ExtensionConflict, ExtensionNotFound, ExtensionStore


_CLEANUP_SECONDS = 10
# `docker run --env NAME` copies NAME from the host Docker client's own
# environment, so a credential name must never be one the client, its transport
# or the dynamic loader reads. Prefixes cover client settings Docker may add.
_RESERVED_ENV_NAMES = frozenset({
    "PATH", "HOME", "ENV", "BASH_ENV", "NODE_OPTIONS", "PYTHONPATH", "PYTHONHOME", "TMPDIR",
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY", "SSL_CERT_FILE", "SSL_CERT_DIR", "GODEBUG",
})
_RESERVED_ENV_PREFIXES = ("LD_", "DYLD_", "DOCKER_", "BUILDKIT_", "BUILDX_", "COMPOSE_", "XDG_")
_DOCKER_CLIENT_ENV = frozenset({
    "PATH", "HOME", "DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CONFIG", "DOCKER_TLS_VERIFY", "DOCKER_CERT_PATH",
})


def docker_client_environment() -> dict[str, str]:
    """The deployment's Docker client settings, shared by launch, inspection and cleanup."""
    return {key: value for key, value in os.environ.items() if key in _DOCKER_CLIENT_ENV}


class StdioUnavailable(ValueError):
    """A safe local prerequisite error, separate from remote MCP failures."""

    def __init__(self, code: str, message: str, *, recovery_id: str | None = None):
        super().__init__(message)
        self.code = code
        self.recovery_id = recovery_id


async def check_image(docker: str, image: str, timeout: float, environment: dict[str, str] | None = None) -> None:
    # Inspect only the fixed image ID. Never pull, run, or return daemon output
    # while diagnosing a missing local runtime.
    environment = docker_client_environment() if environment is None else environment
    try:
        with anyio.fail_after(timeout):
            inspected = await anyio.run_process([docker, "image", "inspect", image], env=environment,
                                                stdout=-3, stderr=-3, check=False)
            if inspected.returncode == 0:
                return
            daemon = await anyio.run_process([docker, "info"], env=environment, stdout=-3, stderr=-3, check=False)
    except TimeoutError:
        raise StdioUnavailable("stdio_docker_unavailable", "Docker 服务响应超时，请管理员检查本机容器运行环境后重试。") from None
    except OSError:
        raise StdioUnavailable("stdio_client_unavailable", "无法运行 Docker 客户端，请管理员检查本机容器运行环境。") from None
    if daemon.returncode:
        raise StdioUnavailable("stdio_docker_unavailable", "Docker 服务不可用，请管理员启动或检查本机容器运行环境后重试。")
    raise StdioUnavailable("stdio_image_missing", "此 MCP 固定的本机服务镜像不存在，请管理员重新准备该版本的运行环境；反复读取工具不能恢复缺失镜像。")


class StdioTemplate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    image: str = Field(max_length=512)
    command: list[str] = Field(min_length=1, max_length=32)
    secret_env_names: list[str] = Field(default_factory=list, max_length=16)
    network: str = "none"
    description: str = Field(default="", max_length=4000)
    # A discovery match is an administrator assertion about this exact package
    # definition. Registry commands never become executable template fields.
    market_package: "MarketPackage | None" = None

    @field_validator("image")
    @classmethod
    def fixed_image(cls, value):
        if not re.fullmatch(r"(?:[a-zA-Z0-9][a-zA-Z0-9._:/-]*@)?sha256:[0-9a-f]{64}", value):
            raise ValueError("stdio 镜像必须固定到 sha256 摘要")
        return value

    @field_validator("command")
    @classmethod
    def argv(cls, value):
        if not value[0].startswith("/") or any(len(item) > 2048 or "\0" in item for item in value):
            raise ValueError("stdio 模板必须使用镜像内的绝对可执行路径和参数数组")
        return value

    @field_validator("secret_env_names")
    @classmethod
    def env(cls, values):
        for value in values:
            if not re.fullmatch(r"[A-Z][A-Z0-9_]{0,63}", value) or value in _RESERVED_ENV_NAMES or value.startswith(_RESERVED_ENV_PREFIXES):
                raise ValueError("stdio 凭据环境变量名称无效，不能使用宿主 Docker 客户端、代理或加载器使用的名称")
        return values

    @field_validator("network")
    @classmethod
    def approved_network(cls, value):
        allowed = {"none", *os.getenv("TC_STUDIO_EXTENSION_DOCKER_NETWORKS", "").split(",")}
        if value not in allowed or not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", value) or value in {"host", "bridge"}:
            raise ValueError("stdio 网络必须是 none 或部署批准的隔离网络")
        return value


class MarketPackage(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    server_name: str = Field(min_length=1, max_length=200)
    registry_type: str = Field(pattern=r"^[a-z][a-z0-9-]{0,31}$")
    identifier: str = Field(min_length=1, max_length=512)
    version: str = Field(min_length=1, max_length=255)
    metadata_digest: str = Field(pattern=r"^[0-9a-f]{64}$")

    @field_validator("server_name", "identifier", "version")
    @classmethod
    def visible(cls, value):
        if any(ord(char) < 32 or ord(char) == 127 for char in value):
            raise ValueError("目录包标识不能包含控制字符")
        return value


StdioTemplate.model_rebuild()


def resolve_stdio(store, scope, template_id="", artifact_id=""):
    if artifact_id:
        from .builds import PackageBuilds
        return StdioTemplate.model_validate(PackageBuilds(store).runtime(scope, artifact_id))
    asset = store.get_asset(scope, template_id)
    if asset["kind"] != "stdio_template" or asset["visibility"] != "shared" or not asset["enabled"]:
        raise ValueError("stdio 执行模板不可用")
    return StdioTemplate.model_validate(asset["config"])


@asynccontextmanager
async def open_stdio(store: ExtensionStore, vault: SecretVault | None, scope: AuthScope, connection_id: str, template_id: str, *,
                     operation_timeout: float, artifact_id: str = ""):
    if not math.isfinite(operation_timeout) or operation_timeout <= 0:
        raise ValueError("stdio 连接生命周期无效")
    if os.getenv("TC_STUDIO_EXTENSION_DOCKER_ENABLED", "").lower() != "true":
        raise StdioUnavailable("stdio_disabled", "部署尚未启用受控 stdio 容器，请管理员启用本机服务运行环境。")
    docker = shutil.which("docker")
    if not docker:
        raise StdioUnavailable("stdio_client_unavailable", "部署未安装 Docker 客户端，请管理员准备本机服务运行环境。")
    template = resolve_stdio(store, scope, template_id, artifact_id)
    client_env = docker_client_environment()
    try:
        await check_image(docker, template.image, min(5, operation_timeout / 2), client_env)
    except StdioUnavailable as exc:
        if exc.code == "stdio_image_missing":
            from .builds import PackageBuilds
            from .network import NetworkPolicyError, NetworkResolutionError
            from .quotas import ExtensionQuotaExceeded

            builds = PackageBuilds(store)
            try:
                if artifact_id:
                    recovery = await anyio.to_thread.run_sync(
                        builds.request_artifact_recovery, scope, connection_id, artifact_id,
                    )
                elif template_id:
                    recovery = await anyio.to_thread.run_sync(
                        builds.request_template_recovery, scope, template_id,
                    )
                else:
                    recovery = None
            except (ExtensionQuotaExceeded, ExtensionConflict):
                raise
            except ExtensionNotFound:
                raise ExtensionConflict("待恢复的运行环境已删除或不可用，请重新载入连接。") from None
            except (NetworkPolicyError, NetworkResolutionError):
                raise StdioUnavailable("stdio_recovery_unavailable", "自动恢复暂时无法访问原软件包来源，请检查扩展网络访问范围和 DNS 后重试。") from None
            except ValueError as problem:
                raise StdioUnavailable("stdio_recovery_unavailable", str(problem)) from None
            if recovery:
                raise StdioUnavailable(
                    "stdio_image_recovery_queued",
                    "本机服务镜像不存在，系统已按原构建配置和固定依赖锁自动排队恢复；恢复完成后可重新读取工具。",
                    recovery_id=recovery["id"],
                ) from None
        raise
    name = "tc-studio-mcp-" + uuid.uuid4().hex
    instance = hashlib.sha256(os.path.realpath(store.path).encode()).hexdigest()
    env = {**client_env, "LANG": "C.UTF-8"}
    args = [
        "run", "--rm", "--pull=never", "--init", "--name", name, "--label", "tc-studio.extension=mcp",
        "--label", "tc-studio.instance=" + instance,
        "--label", "tc-studio.expires-at=" + str(time.time() + operation_timeout + _CLEANUP_SECONDS),
        "--read-only", "--cap-drop=ALL", "--security-opt=no-new-privileges", "--pids-limit=32",
        "--memory=512m", "--memory-swap=512m", "--cpus=1", "--ulimit", "nofile=128:128",
        "--user=65534:65534", "--network", template.network,
        "--tmpfs", "/tmp:rw,noexec,nosuid,nodev,size=64m,mode=1777", "-i",
    ]
    for field in template.secret_env_names:
        value = vault.get(scope, connection_id, "env." + field) if vault else None
        if value is None:
            from .oauth import AuthorizationRequired
            raise AuthorizationRequired("此本机连接缺少个人环境变量，请先填写服务凭据")
        if value is not None:
            env[field] = value
            args.extend(["--env", field])
    # Never inherit an image's ENTRYPOINT in front of the approved argv.
    args.extend(["--env", "LANG=C.UTF-8", "--entrypoint", template.command[0], template.image, *template.command[1:]])
    try:
        # SDK 2.3 creates a process group and reaps its descendants. The container
        # also needs explicit cleanup because a killed Docker client may detach.
        with open(os.devnull, "w") as stderr:
            async with stdio_client(StdioServerParameters(command=docker, args=args, env=env), errlog=stderr) as streams:
                yield streams
    finally:
        with anyio.CancelScope(shield=True):
            with anyio.move_on_after(_CLEANUP_SECONDS):
                await anyio.run_process([docker, "rm", "-f", name], env=client_env, stdout=-3, stderr=-3, check=False)


async def reap_expired_containers(store: ExtensionStore) -> int:
    """Reap only this database's containers after the absolute operation budget.

    MCP labels include the runtime's connection, RPC and observation/interaction
    budget plus cleanup time; skill scripts are bounded below 45 seconds.
    Labels survive a worker crash;
    another worker or the next startup can therefore clean up abandoned children.
    No untrusted container environment or logs are read by the janitor.
    """
    docker = shutil.which("docker")
    if not docker:
        return 0
    client_env = docker_client_environment()
    instance = hashlib.sha256(os.path.realpath(store.path).encode()).hexdigest()
    count = 0
    with anyio.move_on_after(15):
        listed = await anyio.run_process([
            docker, "ps", "-a", "--filter", "label=tc-studio.extension",
            "--filter", "label=tc-studio.instance=" + instance, "--format", "{{.Names}}",
        ], stderr=-3, env=client_env, check=False)
        if listed.returncode:
            return 0
        for name in listed.stdout.decode().splitlines()[:256]:
            if not re.fullmatch(r"tc-studio-(?:(?:mcp|skill-package)-[0-9a-f]{32}|build-[0-9a-f]{16}-[0-9a-f]{32})", name):
                continue
            inspected = await anyio.run_process([docker, "inspect", name, "--format", "{{json .Config.Labels}}"], stderr=-3, env=client_env, check=False)
            if inspected.returncode:
                continue
            try:
                labels = json.loads(inspected.stdout)
                expired = float(labels["tc-studio.expires-at"]) < time.time()
            except (ValueError, KeyError, TypeError):
                continue
            if labels.get("tc-studio.extension") == "build" and labels.get("tc-studio.instance") == instance:
                # Recover canceled and crashed builders without waiting the full
                # absolute timeout. A live lease protects the current generation.
                with store.connection() as connection:
                    exists = connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='extension_package_builds'").fetchone()
                    live = connection.execute("SELECT 1 FROM extension_package_builds WHERE id=? AND lease_id=? AND generation=? AND lease_until>=? AND state IN ('preparing','resolving','installing','packaging')",
                                              (labels.get("tc-studio.build-id"), labels.get("tc-studio.build-lease"), labels.get("tc-studio.build-generation"), time.time())).fetchone() if exists else None
                expired = expired or not live
            if labels.get("tc-studio.instance") == instance and labels.get("tc-studio.extension") in {"mcp", "skill_package", "build"} and expired:
                removed = await anyio.run_process([docker, "rm", "-f", name], stdout=-3, stderr=-3, env=client_env, check=False)
                count += removed.returncode == 0
    return count


async def container_janitor(store: ExtensionStore) -> None:
    while True:
        try:
            await reap_expired_containers(store)
        except (OSError, ValueError):
            # An unavailable Docker daemon must not crash unrelated HTTP workers.
            pass
        await anyio.sleep(30)
