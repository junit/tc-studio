"""Networkless package managers with a host-owned, bounded download broker.

No Dockerfile, user command, host mount, socket, registry credential, install
script, VCS checkout or source distribution enters the build interface.
"""

from __future__ import annotations

import base64
from contextlib import suppress
import gzip
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import ssl
import struct
import tarfile
import tempfile
import time
from urllib.parse import urlsplit, urlunsplit
import zipfile

import anyio
import httpx2

from .build_specs import REGISTRIES
from .network import GuardedTransport, NetworkPolicy, origin
from .stdio import StdioTemplate
from .store import encode

MAX_DOWNLOAD = 48 * 1024 * 1024
MAX_TOTAL = 256 * 1024 * 1024
MAX_EXPANDED = 768 * 1024 * 1024
WORKSPACE = "/opt/tc-mcp"


class BuildFailure(ValueError):
    """Only messages deliberately written by the host may reach the user."""


def upstream(registry, path):
    if path.startswith("/fetch/"):
        try:
            encoded, _, filename = path[7:].partition("/")
            value = base64.urlsafe_b64decode(
                encoded + "=" * (-len(encoded) % 4)
            ).decode()
            expected = urlsplit(value).path.rsplit("/", 1)[-1]
            if (
                filename
                and filename == expected + ".metadata"
                and expected.endswith(".whl")
            ):
                value += ".metadata"
            elif filename and filename != expected:
                raise ValueError
        except (ValueError, UnicodeError):
            raise BuildFailure("包下载地址格式无效") from None
    elif registry == "npm" and path.startswith("/registry/"):
        value = "https://registry.npmjs.org/" + path[len("/registry/") :]
    elif registry == "pypi" and re.fullmatch(r"/simple/[A-Za-z0-9._-]+/", path):
        value = "https://pypi.org" + path
    else:
        raise BuildFailure("构建请求了未经批准的索引路径")
    parts = urlsplit(value)
    key = origin(value)
    if (
        key[0] != "https"
        or key[1] not in REGISTRIES[registry]
        or key[2] != 443
        or parts.query
    ):
        raise BuildFailure("依赖只能从官方包索引下载，不能引用私网、Git 或自定义来源")
    if registry == "pypi" and not (
        (key[1] == "pypi.org" and re.fullmatch(r"/simple/[A-Za-z0-9._-]+/", parts.path))
        or (
            key[1] == "files.pythonhosted.org"
            and parts.path.startswith("/packages/")
            and parts.path.endswith((".whl", ".whl.metadata"))
        )
    ):
        raise BuildFailure("Python 自动构建只接受 PyPI wheel，不接受源码包")
    return value


def local_url(url):
    parsed = urlsplit(url)
    plain = urlunsplit((parsed.scheme, parsed.netloc, parsed.path, parsed.query, ""))
    # pip derives wheel compatibility from the final filename, so the broker URL
    # must retain it. The host verifies that suffix rather than trusting it.
    return (
        "http://127.0.0.1:8123/fetch/"
        + base64.urlsafe_b64encode(plain.encode()).decode().rstrip("=")
        + "/"
        + parsed.path.rsplit("/", 1)[-1]
        + ("#" + parsed.fragment if parsed.fragment else "")
    )


def rewrite_metadata(registry, url, body):
    if registry == "npm" and not urlsplit(url).path.endswith(".tgz"):
        try:
            data = json.loads(body)
            versions = data.get("versions", {})
            if not isinstance(versions, dict) or len(versions) > 20000:
                raise ValueError
            safe = {}
            for name, value in versions.items():
                if not isinstance(value, dict) or not isinstance(
                    value.get("dist"), dict
                ):
                    continue
                # npm otherwise supports git/file/workspace dependencies, even
                # when lifecycle scripts are disabled. They are outside this recipe.
                dependencies = {
                    **value.get("dependencies", {}),
                    **value.get("optionalDependencies", {}),
                    **value.get("peerDependencies", {}),
                }
                if any(
                    not isinstance(spec, str)
                    or len(spec) > 128
                    or not re.fullmatch(r"[A-Za-z0-9.*+~^<>=| -]+", spec)
                    for spec in dependencies.values()
                ):
                    continue
                target = value["dist"].get("tarball", "")
                if origin(target) != (
                    "https",
                    "registry.npmjs.org",
                    443,
                ) or not urlsplit(target).path.endswith(".tgz"):
                    continue
                value["dist"]["tarball"] = local_url(target)
                safe[name] = value
            data["versions"] = safe
            data["dist-tags"] = {
                key: value
                for key, value in data.get("dist-tags", {}).items()
                if value in safe
            }
            return json.dumps(data, separators=(",", ":")).encode(), "application/json"
        except (ValueError, TypeError, AttributeError):
            raise BuildFailure("npm 索引元数据无效或包含不支持的依赖类型") from None
    if registry == "pypi" and urlsplit(url).hostname == "pypi.org":
        text = body.decode("utf-8")
        # pip's HTML Simple API keeps hashes and Requires-Python attributes.
        text = re.sub(
            r'href="(https://files\.pythonhosted\.org/[^"<> ]+)"',
            lambda match: 'href="' + local_url(match[1]) + '"',
            text,
        )
        return text.encode(), "text/html; charset=utf-8"
    return body, "application/octet-stream"


def archive_size(body, url):
    total, count = 0, 0

    def member(name, size, link=False):
        nonlocal total, count
        path = PurePosixPath(name)
        count += 1
        total += size
        if (
            path.is_absolute()
            or ".." in path.parts
            or "\\" in name
            or "\0" in name
            or link
        ):
            raise BuildFailure("依赖归档包含路径跳转、链接或特殊文件")
        if count > 20000 or size > 192 * 1024 * 1024 or total > MAX_EXPANDED:
            raise BuildFailure("依赖归档解压后超过构建容量限制")
        if len(name) > 1024:
            raise BuildFailure("依赖归档路径过长")

    try:
        if urlsplit(url).path.endswith(".whl"):
            # Bound directory allocation before ZipFile constructs ZipInfo
            # objects. Reject ZIP64/multidisk; ordinary wheels don't need them.
            end = body.rfind(b"PK\x05\x06", max(0, len(body) - 65557))
            if end < 0 or len(body) - end < 22:
                raise BuildFailure("wheel ZIP 目录无效")
            _, disk, start_disk, on_disk, entries, directory_size, offset, comment = (
                struct.unpack_from("<4s4H2IH", body, end)
            )
            if (
                disk
                or start_disk
                or on_disk != entries
                or entries > 20000
                or directory_size > 8 * 1024 * 1024
                or offset + directory_size != end
                or end + 22 + comment != len(body)
            ):
                raise BuildFailure("wheel ZIP 目录超过限制或使用不支持的格式")
            position, actual = offset, 0
            while position < end:
                if (
                    body[position : position + 4] != b"PK\x01\x02"
                    or position + 46 > end
                ):
                    raise BuildFailure("wheel ZIP 目录损坏")
                name_size, extra_size, comment_size = struct.unpack_from(
                    "<3H", body, position + 28
                )
                position += 46 + name_size + extra_size + comment_size
                actual += 1
                if actual > 20000 or position > end:
                    raise BuildFailure("wheel 文件数量超过限制")
            if actual != entries:
                raise BuildFailure("wheel ZIP 文件数量不一致")
            with zipfile.ZipFile(io.BytesIO(body)) as archive:
                for item in archive.infolist():
                    member(
                        item.filename,
                        item.file_size,
                        (item.external_attr >> 16) & 0o170000 == 0o120000,
                    )
                    if item.file_size > max(1, item.compress_size) * 500:
                        raise BuildFailure("依赖归档压缩比超出限制")
        else:
            # TarInfo parses extension headers before yielding a member.
            # Bound expansion AND metadata parsing: a small archive can still
            # claim a huge header, amplify tiny PAX records or nest headers.
            with tempfile.SpooledTemporaryFile(max_size=8 * 1024 * 1024) as expanded:
                size = 0
                with gzip.GzipFile(fileobj=io.BytesIO(body)) as source:
                    while chunk := source.read(64 * 1024):
                        size += len(chunk)
                        if size > 128 * 1024 * 1024 or size > max(1, len(body)) * 500:
                            raise BuildFailure("npm 归档展开大小或压缩比超过限制")
                        expanded.write(chunk)
                expanded.seek(0)
                metadata_bytes, header_count, extension_depth = 0, 0, 0
                extensions = {tarfile.XHDTYPE, tarfile.XGLTYPE, tarfile.SOLARIS_XHDTYPE,
                              tarfile.GNUTYPE_LONGNAME, tarfile.GNUTYPE_LONGLINK}

                class BoundedTarInfo(tarfile.TarInfo):
                    def _proc_gnusparse_00(self, *args):
                        raise BuildFailure("npm 归档不支持稀疏文件")

                    _proc_gnusparse_01 = _proc_gnusparse_00
                    _proc_gnusparse_10 = _proc_gnusparse_00

                    def _proc_member(self, archive):
                        nonlocal metadata_bytes, header_count, extension_depth
                        header_count += 1
                        if (header_count > 20000 or self.size < 0
                                or self.size > size - archive.fileobj.tell()
                                or self.type == tarfile.GNUTYPE_SPARSE):
                            raise BuildFailure("npm 归档头大小或数量超过限制")
                        extension = self.type in extensions
                        if extension:
                            metadata_bytes += self.size
                            extension_depth += 1
                            if metadata_bytes > 1024 * 1024 or extension_depth > 32:
                                raise BuildFailure("npm 归档扩展元数据超过限制")
                        try:
                            return super()._proc_member(archive)
                        finally:
                            if extension:
                                extension_depth -= 1

                with tarfile.open(fileobj=expanded, mode="r:", tarinfo=BoundedTarInfo) as archive:
                    for item in archive:
                        member(
                            item.name, item.size, not (item.isfile() or item.isdir())
                        )
        if total > max(1, len(body)) * 500:
            raise BuildFailure("依赖归档压缩比超出限制")
        return total
    except (
        tarfile.TarError,
        zipfile.BadZipFile,
        OSError,
        EOFError,
        OverflowError,
        struct.error,
    ):
        raise BuildFailure("依赖归档损坏") from None


def validate_lock(registry, locked):
    encode(locked)
    try:
        if registry == "npm":
            packages = locked["packages"]
            if (
                locked["lockfileVersion"] != 3
                or not isinstance(packages, dict)
                or not 1 <= len(packages) <= 512
            ):
                raise ValueError
            for path, package in packages.items():
                if (
                    len(path) > 1024
                    or PurePosixPath(path).is_absolute()
                    or ".." in PurePosixPath(path).parts
                    or "\\" in path
                    or package.get("link")
                ):
                    raise ValueError
                if path and not path.startswith("node_modules/"):
                    raise ValueError
                if package.get("resolved"):
                    url = package["resolved"]
                    if (
                        origin(url) != ("https", "registry.npmjs.org", 443)
                        or urlsplit(url).query
                    ):
                        raise ValueError
                    if not re.fullmatch(
                        r"sha(?:256|512)-[A-Za-z0-9+/]+={0,2}",
                        package.get("integrity", ""),
                    ):
                        raise ValueError
        else:
            if not isinstance(locked, list) or not 1 <= len(locked) <= 256:
                raise ValueError
            for package in locked:
                if (
                    not re.fullmatch(
                        r"[A-Za-z0-9][A-Za-z0-9._-]{0,213}", package["name"]
                    )
                    or not re.fullmatch(r"[A-Za-z0-9.+!-]{1,128}", package["version"])
                    or not re.fullmatch(r"[A-Za-z0-9_.+!-]+\.whl", package["file"])
                    or not re.fullmatch(r"[0-9a-f]{64}", package["sha256"])
                ):
                    raise ValueError
    except (ValueError, TypeError, KeyError, AttributeError):
        raise BuildFailure("依赖锁包含不支持的来源、链接、哈希或包格式") from None


class DownloadBroker:
    def __init__(self, store, job):
        self.registry, self.scope = job["spec"]["registry_type"], job["scope"]
        self.policy = NetworkPolicy(scope=self.scope, database_path=store.path)
        self.total, self.expanded, self.requests = 0, 0, 0
        self.materials = {}

    async def fetch(self, path):
        url = upstream(self.registry, path)
        self.requests += 1
        if self.requests > 1024:
            raise BuildFailure("依赖下载请求过多")
        # Public package downloads never use the deployment's MCP client cert.
        verify = ssl.create_default_context(
            cafile=self.policy.deployment()["extension_ca_file"] or None
        )
        transport = GuardedTransport(
            self.policy,
            resource_url=url,
            verify=verify,
            max_response_bytes=MAX_DOWNLOAD,
        )
        async with httpx2.AsyncClient(
            transport=transport, trust_env=False, follow_redirects=False, timeout=45
        ) as client:
            response = await client.get(
                url,
                headers={
                    "Accept": "application/vnd.npm.install-v1+json"
                    if self.registry == "npm"
                    else "text/html"
                },
            )
            if response.status_code not in {200, 404}:
                raise BuildFailure("官方包索引暂不可用，请稍后重试")
            body = response.content
        self.total += len(body)
        if self.total > MAX_TOTAL:
            raise BuildFailure("构建下载总量超过 256 MiB")
        if response.status_code == 404:
            return 404, b"Not found", "text/plain"
        if urlsplit(url).path.endswith((".tgz", ".whl")):
            self.expanded += await anyio.to_thread.run_sync(archive_size, body, url)
            if self.expanded > MAX_EXPANDED or len(self.materials) >= 512:
                raise BuildFailure("依赖解压总量或数量超过限制")
            self.materials[url] = {
                "url": url,
                "sha256": hashlib.sha256(body).hexdigest(),
                "bytes": len(body),
            }
        body, content_type = rewrite_metadata(self.registry, url, body)
        return 200, body, content_type


def context_archive(job):
    extension = "npm.cjs" if job["spec"]["registry_type"] == "npm" else "pypi.py"
    helper = (Path(__file__).parent / "build_helpers" / extension).read_bytes()
    files = {
        "config.json": encode(
            {**job["spec"], "locked": job.get("locked")}, limit=512 * 1024
        ).encode(),
        "builder." + extension.split(".")[-1]: helper,
    }
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w") as archive:
        for name in ("tc-mcp", "tc-mcp/work"):
            info = tarfile.TarInfo(name)
            info.type, info.mode, info.uid, info.gid = (
                tarfile.DIRTYPE,
                0o755,
                65534,
                65534,
            )
            archive.addfile(info)
        for name, body in files.items():
            info = tarfile.TarInfo("tc-mcp/" + name)
            info.size, info.mode, info.uid, info.gid = len(body), 0o644, 65534, 65534
            archive.addfile(info, io.BytesIO(body))
    return output.getvalue()


async def docker_command(args, *, input=None, output=False):
    from .stdio import docker_client_environment

    docker = shutil.which("docker")
    if not docker:
        raise BuildFailure("部署未安装 Docker 客户端")
    result = await anyio.run_process(
        [docker, *args],
        input=input,
        stdout=-1 if output else -3,
        stderr=-3,
        env=docker_client_environment(),
        check=False,
    )
    if result.returncode:
        raise BuildFailure(
            "Docker 构建操作失败，请检查镜像可用性、磁盘空间和 Docker 服务"
        )
    return result.stdout if output else b""


async def build_package(store, builds, job):
    if not shutil.which("docker"):
        raise BuildFailure("部署未安装 Docker 客户端")
    instance = hashlib.sha256(os.path.realpath(store.path).encode()).hexdigest()
    name = "tc-studio-build-" + job["id"][:16] + "-" + job["lease_id"]
    tag = "tc-studio-mcp-build-" + instance[:12] + ":" + job["lease_id"]
    selected, registry = job["profile"], job["spec"]["registry_type"]
    committed, published = False, False
    broker = DownloadBroker(store, job)
    try:
        with anyio.fail_after(600):
            # Only deployment-pinned official base images can be pulled. Pulling
            # is daemon work; it never executes a package or receives a user secret.
            try:
                await docker_command(["image", "inspect", selected["image"]])
            except BuildFailure:
                await docker_command(
                    ["pull", "--platform", selected["platform"], selected["image"]]
                )
            helper = (
                ["/usr/local/bin/node", WORKSPACE + "/builder.cjs"]
                if registry == "npm"
                else ["/usr/local/bin/python", "-I", WORKSPACE + "/builder.py"]
            )
            await docker_command(
                [
                    "create",
                    "--pull=never",
                    "--platform",
                    selected["platform"],
                    "--init",
                    "--interactive",
                    "--name",
                    name,
                    "--label",
                    "tc-studio.extension=build",
                    "--label",
                    "tc-studio.instance=" + instance,
                    "--label",
                    "tc-studio.build-id=" + job["id"],
                    "--label",
                    "tc-studio.build-lease=" + job["lease_id"],
                    "--label",
                    "tc-studio.build-generation=" + str(job["generation"]),
                    "--label",
                    "tc-studio.expires-at=" + str(time.time() + 650),
                    "--network=none",
                    "--cap-drop=ALL",
                    "--security-opt=no-new-privileges",
                    "--pids-limit=64",
                    "--memory=768m",
                    "--memory-swap=768m",
                    "--cpus=1",
                    "--ulimit",
                    "nofile=256:256",
                    "--ulimit",
                    "fsize=805306368:805306368",
                    "--user=65534:65534",
                    "--env",
                    "HOME=/tmp",
                    "--tmpfs",
                    "/tmp:rw,nosuid,nodev,size=192m,mode=1777",
                    "--entrypoint",
                    helper[0],
                    selected["image"],
                    *helper[1:],
                ]
            )
            await docker_command(
                ["cp", "--archive", "-", name + ":/opt/"], input=context_archive(job)
            )
            result = None
            from .stdio import docker_client_environment

            process = await anyio.open_process(
                [shutil.which("docker"), "start", "--attach", "--interactive", name],
                stderr=-3,
                env=docker_client_environment(),
            )
            async with process:
                buffer = b""
                async for chunk in process.stdout:
                    buffer += chunk
                    if len(buffer) > 1024 * 1024:
                        raise BuildFailure("构建器响应超过限制")
                    while b"\n" in buffer:
                        line, buffer = buffer.split(b"\n", 1)
                        event = json.loads(line)
                        if event.get("type") == "fetch":
                            status, body, content_type = await broker.fetch(
                                event["path"]
                            )
                            request_id = event["id"]

                            async def send(value):
                                await process.stdin.send(
                                    json.dumps(
                                        {"id": request_id, **value},
                                        separators=(",", ":"),
                                    ).encode()
                                    + b"\n"
                                )

                            await send(
                                {
                                    "type": "headers",
                                    "status": status,
                                    "headers": {
                                        "Content-Type": content_type,
                                        "Content-Length": str(len(body)),
                                    },
                                }
                            )
                            for start in range(0, len(body), 48 * 1024):
                                await send(
                                    {
                                        "type": "chunk",
                                        "data": base64.b64encode(
                                            body[start : start + 48 * 1024]
                                        ).decode(),
                                    }
                                )
                            await send({"type": "end"})
                        elif event.get("type") == "phase" and event.get("state") in {
                            "resolving",
                            "installing",
                        }:
                            await anyio.to_thread.run_sync(
                                builds.heartbeat, job, event["state"]
                            )
                        elif event.get("type") == "lock":
                            validate_lock(registry, event["lock"])
                            await anyio.to_thread.run_sync(
                                builds.save_resolution, job, event["lock"]
                            )
                        elif event.get("type") == "failure":
                            if callable(job.get("diagnostic_sink")):
                                job["diagnostic_sink"](event.get("diagnostic", ""))
                            if event.get("code") == "entrypoint":
                                entries = [
                                    entry
                                    for entry in event.get("entries", [])
                                    if re.fullmatch(
                                        r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", entry
                                    )
                                ]
                                raise BuildFailure(
                                    "无法唯一确定启动入口。请填写包入口名称"
                                    + (
                                        "：" + ", ".join(entries)
                                        if entries
                                        else "；此包未声明可执行入口"
                                    )
                                )
                            raise BuildFailure(
                                "依赖解析或离线安装失败。请核对包名和版本；需要安装脚本、源码编译或系统组件的包暂不支持"
                            )
                        elif event.get("type") == "result":
                            result = event
                        else:
                            raise BuildFailure("构建器协议响应无效")
                if await process.wait() or not result:
                    raise BuildFailure("构建容器未正常完成，请重试")
            await anyio.to_thread.run_sync(builds.heartbeat, job, "packaging")
            # Image config IDs identify locally loaded images. They are not OCI
            # registry manifest digests, and runtime always uses --pull=never.
            image = (
                (
                    await docker_command(
                        [
                            "commit",
                            "--change",
                            'ENTRYPOINT ["/usr/bin/env"]',
                            "--change",
                            "CMD []",
                            "--change",
                            "USER 65534:65534",
                            "--change",
                            "LABEL tc-studio.extension=runtime",
                            name,
                            tag,
                        ],
                        output=True,
                    )
                )
                .decode()
                .strip()
            )
            committed = True
            command = result["command"] + job["spec"]["arguments"]
            runtime = StdioTemplate(
                image=image,
                command=command,
                secret_env_names=job["spec"]["secret_env_names"],
                network=selected["network"],
            ).model_dump(mode="json")
            manifest = {
                "profile": selected,
                "package": job["spec"],
                "resolved_version": result["version"],
                "lock": result["lock"],
                "materials": list(broker.materials.values()),
                "expanded_bytes": broker.expanded,
                "image_tag": tag,
            }
            encode(manifest)
            await anyio.to_thread.run_sync(builds.finish, job, runtime, manifest)
            published = True
    except TimeoutError:
        raise BuildFailure(
            "构建超过 10 分钟，容器已终止；可重试或检查依赖兼容性"
        ) from None
    finally:
        # Killing a Docker client alone does not kill a container. This removal
        # runs even on timeout, user cancellation, lease loss and worker shutdown.
        with anyio.CancelScope(shield=True):
            with anyio.move_on_after(15):
                with suppress(BuildFailure, OSError):
                    await docker_command(["rm", "-f", name])
                if committed and not published:
                    with suppress(BuildFailure, OSError):
                        await docker_command(["image", "rm", tag])
