"""Pinned source adapters. Downloads never run git, scripts or install hooks."""

from __future__ import annotations

import base64
import hashlib
import io
import re
import zipfile
import zlib
from typing import Callable, Literal
from urllib.parse import quote, urlsplit

import anyio
import httpx2
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .bundles import MAX_ARCHIVE, MAX_EXPANDED, MAX_MEMBER, MAX_MEMBERS, safe_path
from .network import GuardedTransport, NetworkPolicy
from .store import ExtensionPermissionError

GITHUB_API = "https://api.github.com"


class SourceConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    auth_type: Literal["none", "token"] = "none"
    template_id: str = Field(default="", max_length=64)
    template_version: int = Field(default=0, ge=0, strict=True)

    @model_validator(mode="after")
    def template_reference(self):
        if bool(self.template_id) != bool(self.template_version):
            raise ValueError("来源模板 ID 与版本必须同时提供")
        return self


class SkillSource(SourceConfig):
    provider: Literal["github"] = "github"
    repository: str = Field(pattern=r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
    commit: str = Field(pattern="^[0-9a-f]{40}$")
    # Empty means the repository root. Dot/slash aliases remain forbidden so
    # every immutable source has exactly one normalized path representation.
    subdirectory: str = Field(max_length=512)
    license: str = Field(min_length=1, max_length=256)
    description: str = Field(default="", max_length=4000)

    @field_validator("repository")
    @classmethod
    def repository_path(cls, value):
        return safe_path(value)

    @field_validator("subdirectory")
    @classmethod
    def directory(cls, value):
        return safe_path(value) if value else ""


class GitLabSource(SourceConfig):
    provider: Literal["gitlab"] = "gitlab"
    base_url: str = Field(default="https://gitlab.com", max_length=2048)
    repository: str = Field(min_length=3, max_length=256)
    commit: str = Field(pattern="^[0-9a-f]{40}$")
    subdirectory: str = Field(min_length=1, max_length=512)
    license: str = Field(min_length=1, max_length=256)
    description: str = Field(default="", max_length=4000)

    @field_validator("base_url")
    @classmethod
    def server(cls, value):
        NetworkPolicy().validate_url(value)
        parsed = urlsplit(value)
        if parsed.query or parsed.path not in {"", "/"}:
            raise ValueError("GitLab base_url 必须为准确来源，不包含路径或查询")
        return value.rstrip("/")

    @field_validator("repository", "subdirectory")
    @classmethod
    def path(cls, value):
        value = safe_path(value)
        if not re.fullmatch(r"[A-Za-z0-9_./-]+", value):
            raise ValueError("GitLab 仓库和目录必须为规范化路径")
        return value


class ArchiveSource(SourceConfig):
    provider: Literal["archive"] = "archive"
    url: str = Field(min_length=1, max_length=2048)
    sha256: str = Field(pattern="^[0-9a-f]{64}$")
    license: str = Field(min_length=1, max_length=256)
    public_key: str | None = Field(default=None, max_length=64)
    signature: str | None = Field(default=None, max_length=128)
    description: str = Field(default="", max_length=4000)

    @field_validator("url")
    @classmethod
    def download_url(cls, value):
        NetworkPolicy().validate_url(value)
        if urlsplit(value).query:
            raise ValueError("来源 URL 不接受查询参数；凭据请保存到个人来源")
        return value

    @model_validator(mode="after")
    def signing(self):
        if (self.public_key is None) != (self.signature is None):
            raise ValueError("Ed25519 公钥与签名必须同时提供")
        if self.public_key is not None:
            _base64(self.public_key, 32)
            _base64(self.signature, 64)
        return self


def _base64(value: str, size: int) -> bytes:
    try:
        decoded = base64.b64decode(value, validate=True)
    except ValueError:
        raise ValueError("来源的 Base64 编码无效") from None
    if len(decoded) != size or base64.b64encode(decoded).decode() != value:
        raise ValueError("来源公钥或签名长度/编码无效")
    return decoded


def parse_source(value: dict) -> SkillSource | GitLabSource | ArchiveSource:
    if not isinstance(value, dict):
        raise ValueError("技能来源配置必须为对象")
    model = {"github": SkillSource, "gitlab": GitLabSource, "archive": ArchiveSource}.get(value.get("provider", "github"))
    if model is None:
        raise ValueError("不支持此技能来源类型")
    return model.model_validate(value)


def token_headers(source: SourceConfig, token: str | None) -> dict[str, str]:
    if source.auth_type == "none":
        if token is not None:
            raise ValueError("公开来源不能附带个人令牌")
        return {}
    if not token:
        raise ExtensionPermissionError("请先在个人来源中保存访问令牌")
    if len(token) > 8192 or any(not 33 <= ord(char) < 127 for char in token):
        raise ValueError("来源令牌必须为 1–8192 个无空白 ASCII 字符")
    return {"PRIVATE-TOKEN": token} if isinstance(source, GitLabSource) else {"Authorization": "Bearer " + token}


async def _fetch_archive(source: ArchiveSource, *, token: str | None = None, check_current: Callable = lambda: None) -> tuple[bytes, dict]:
    headers = token_headers(source, token)
    check_current()
    async with httpx2.AsyncClient(
        timeout=httpx2.Timeout(20, connect=5), trust_env=False, follow_redirects=False,
        transport=GuardedTransport(NetworkPolicy(), resource_url=source.url, secret_headers=set(headers), max_response_bytes=MAX_ARCHIVE, request_guard=check_current),
    ) as http:
        with anyio.fail_after(120):
            async with http.stream("GET", source.url, headers={**headers, "Accept-Encoding": "identity"}) as response:
                check_current()
                if response.status_code != 200:
                    raise ValueError(f"技能来源读取失败（HTTP {response.status_code}），不跟随重定向")
                if response.headers.get("content-encoding", "identity").lower() != "identity":
                    raise ValueError("技能来源必须返回未编码的 ZIP 字节")
                content = bytearray()
                async for chunk in response.aiter_bytes():
                    check_current()
                    if len(content) + len(chunk) > MAX_ARCHIVE:
                        raise ValueError("技能来源超过 16 MiB 下载限制")
                    content.extend(chunk)
    check_current()
    data = bytes(content)
    if hashlib.sha256(data).hexdigest() != source.sha256:
        raise ValueError("技能来源 SHA-256 不匹配")
    provenance = {"type": "archive", "url": source.url, "sha256": source.sha256, "license": source.license,
                  "authentication": "digest_only"}
    if source.public_key is not None:
        try:
            Ed25519PublicKey.from_public_bytes(_base64(source.public_key, 32)).verify(_base64(source.signature, 64), data)
        except InvalidSignature:
            raise ValueError("技能来源 Ed25519 签名不匹配") from None
        provenance.update(authentication="ed25519", key_fingerprint=hashlib.sha256(_base64(source.public_key, 32)).hexdigest())
    return data, provenance


def _source_archive(files: dict[str, bytes]) -> bytes:
    if not files:
        raise ValueError("固定版本中不存在此技能目录或目录没有文件")
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        for name, data in files.items():
            # Match inspect_zip's ratio fence. Moderately compressible source
            # trees need not consume their expanded size on the ZIP wire, while
            # highly repetitive files remain stored rather than creating a ZIP
            # that our own bounded reader would reject as a compression bomb.
            compressor = zlib.compressobj(level=6, wbits=-15)
            compressed_size = len(compressor.compress(data)) + len(compressor.flush())
            compression = zipfile.ZIP_DEFLATED if len(data) <= max(4096, compressed_size * 100) else zipfile.ZIP_STORED
            archive.writestr(name, data, compress_type=compression, compresslevel=6)
            if out.tell() > MAX_ARCHIVE:
                raise ValueError("技能来源打包后超过 16 MiB 限制")
    result = out.getvalue()
    if len(result) > MAX_ARCHIVE:
        raise ValueError("技能来源打包后超过 16 MiB 限制")
    return result


async def _fetch_gitlab(source: GitLabSource, *, token: str | None = None, check_current: Callable = lambda: None) -> tuple[bytes, dict]:
    base = f"{source.base_url}/api/v4/projects/{quote(source.repository, safe='')}/repository"
    headers = token_headers(source, token)
    async with httpx2.AsyncClient(
        headers=headers,
        timeout=httpx2.Timeout(20, connect=5), trust_env=False, follow_redirects=False,
        transport=GuardedTransport(NetworkPolicy(), resource_url=base, secret_headers=set(headers), max_response_bytes=6 * 1024 * 1024, request_guard=check_current),
    ) as http:
        async def get(path, params=None):
            check_current()
            response = await http.get(base + path, params=params)
            check_current()
            if response.status_code != 200:
                raise ValueError(f"技能来源读取失败（HTTP {response.status_code}）")
            return response.json()

        with anyio.fail_after(120):
            commit = await get("/commits/" + source.commit)
            if not isinstance(commit, dict) or commit.get("id") != source.commit:
                raise ValueError("技能来源 commit 不匹配")
            entries = []
            for page in range(1, 7):
                batch = await get("/tree", {"ref": source.commit, "path": source.subdirectory, "recursive": "true", "per_page": 100, "page": page})
                if not isinstance(batch, list) or len(batch) > 100:
                    raise ValueError("技能来源目录无效")
                entries.extend(batch)
                if len(entries) > MAX_MEMBERS:
                    raise ValueError("技能来源目录过大")
                if len(batch) < 100:
                    break
            files, total, seen = {}, 0, set()
            for item in entries:
                path = safe_path(item["path"])
                if not path.startswith(source.subdirectory + "/") or path.casefold() in seen:
                    raise ValueError("技能来源目录越界或存在重名成员")
                seen.add(path.casefold())
                if item["type"] == "tree":
                    continue
                if item["type"] != "blob" or item.get("mode") not in {"100644", "100755"} or not re.fullmatch(r"[0-9a-f]{40}", item["id"]):
                    raise ValueError("技能来源禁止链接、子模块和无效标识")
                blob = await get("/blobs/" + item["id"])
                size = blob["size"]
                if type(size) is not int or not 0 <= size <= MAX_MEMBER or total + size > MAX_EXPANDED:
                    raise ValueError("技能来源超过大小限制")
                if blob.get("encoding") != "base64":
                    raise ValueError("技能来源编码不支持")
                data = base64.b64decode(blob["content"].replace("\n", ""), validate=True)
                if len(data) != size or hashlib.sha1(f"blob {size}\0".encode() + data).hexdigest() != item["id"]:
                    raise ValueError("技能来源内容摘要不匹配")
                total += size
                files[source.subdirectory.split("/")[-1] + path[len(source.subdirectory):]] = data
            return _source_archive(files), {"type": "gitlab", "url": source.base_url, "repository": source.repository,
                                    "commit": source.commit, "subdirectory": source.subdirectory, "license": source.license}


async def fetch_source(source: SkillSource | GitLabSource | ArchiveSource, *, token: str | None = None,
                       check_current: Callable = lambda: None) -> tuple[bytes, dict]:
    from .mcp_runtime import UpstreamError
    try:
        if isinstance(source, SkillSource):
            return await _fetch_github(source, token=token, check_current=check_current)
        if isinstance(source, GitLabSource):
            return await _fetch_gitlab(source, token=token, check_current=check_current)
        return await _fetch_archive(source, token=token, check_current=check_current)
    except (httpx2.HTTPError, TimeoutError):
        raise UpstreamError("技能来源暂不可用，请稍后重试") from None
    except (KeyError, TypeError, AttributeError, IndexError, RecursionError, UnicodeError):
        raise ValueError("技能来源返回的元数据无效") from None


async def _fetch_github(source: SkillSource, *, token: str | None = None, check_current: Callable = lambda: None) -> tuple[bytes, dict]:
    base = f"{GITHUB_API}/repos/{source.repository}/git"
    headers = token_headers(source, token)
    async with httpx2.AsyncClient(
        headers={**headers, "Accept": "application/vnd.github+json", "User-Agent": "TC-Studio-Skills/1"},
        timeout=httpx2.Timeout(20, connect=5), trust_env=False, follow_redirects=False,
        transport=GuardedTransport(NetworkPolicy(), resource_url=base, secret_headers=set(headers), max_response_bytes=6 * 1024 * 1024, request_guard=check_current),
    ) as http:
        async def get(path):
            check_current()
            response = await http.get(base + path)
            check_current()
            if response.status_code != 200:
                raise ValueError(f"技能来源读取失败（HTTP {response.status_code}），请检查固定版本或来源配额")
            try:
                value = response.json()
            except ValueError:
                raise ValueError("技能来源返回了无效 JSON") from None
            if not isinstance(value, dict):
                raise ValueError("技能来源响应无效")
            return value

        with anyio.fail_after(120):
            commit = await get("/commits/" + source.commit)
            if commit.get("sha") != source.commit:
                raise ValueError("技能来源 commit 不匹配")
            tree_id = commit["tree"]["sha"]
            for component in source.subdirectory.split("/") if source.subdirectory else []:
                if not re.fullmatch(r"[0-9a-f]{40}", tree_id):
                    raise ValueError("技能来源目录标识无效")
                tree = await get("/trees/" + tree_id)
                if tree.get("truncated"):
                    raise ValueError("技能来源目录过大")
                match = next((item for item in tree["tree"] if item["path"] == component and item["type"] == "tree"), None)
                if not match:
                    raise ValueError("固定版本中不存在此技能目录")
                tree_id = match["sha"]
            if not re.fullmatch(r"[0-9a-f]{40}", tree_id):
                raise ValueError("技能来源目录标识无效")
            tree = await get("/trees/" + tree_id + "?recursive=1")
            entries = tree.get("tree", [])
            if tree.get("truncated") or len(entries) > MAX_MEMBERS:
                raise ValueError("技能来源目录过大或不完整")
            total, files, seen = 0, {}, set()
            for item in entries:
                path = safe_path(item["path"])
                if path.casefold() in seen:
                    raise ValueError("技能来源包含重名成员")
                seen.add(path.casefold())
                if item["type"] == "tree":
                    continue
                if item["type"] != "blob" or item.get("mode") not in {"100644", "100755"}:
                    raise ValueError("技能来源禁止符号链接和子模块")
                size = item.get("size", MAX_MEMBER + 1)
                if type(size) is not int or not 0 <= size <= MAX_MEMBER or total + size > MAX_EXPANDED:
                    raise ValueError("技能来源超过大小限制")
                total += size
                if not re.fullmatch(r"[0-9a-f]{40}", item["sha"]):
                    raise ValueError("技能来源内容标识无效")
                blob = await get("/blobs/" + item["sha"])
                if blob.get("encoding") != "base64":
                    raise ValueError("技能来源编码不支持")
                content = base64.b64decode(blob["content"].replace("\n", ""), validate=True)
                if len(content) != size or hashlib.sha1(f"blob {size}\0".encode() + content).hexdigest() != item["sha"]:
                    raise ValueError("技能来源内容摘要不匹配")
                files[path] = content
            prefix = source.subdirectory.split("/")[-1] + "/" if source.subdirectory else ""
            return _source_archive({prefix + name: content for name, content in files.items()}), {
                "type": "github", "repository": source.repository, "commit": source.commit,
                "subdirectory": source.subdirectory, "license": source.license,
                "url": f"https://github.com/{source.repository}/tree/{source.commit}/{source.subdirectory}",
            }


async def fetch_github(source: SkillSource, *, token: str | None = None, check_current: Callable = lambda: None) -> tuple[bytes, dict]:
    from .mcp_runtime import UpstreamError
    try:
        return await _fetch_github(source, token=token, check_current=check_current)
    except (httpx2.HTTPError, KeyError, TypeError, AttributeError, IndexError, RecursionError, UnicodeError, TimeoutError):
        raise UpstreamError("技能来源暂不可用或响应不完整，请稍后重试") from None
