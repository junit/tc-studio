"""Bounded discovery adapters, never authorization providers.

skills.sh is a provider API, not an Agent Skills standard. Registry metadata is
untrusted text; package commands, header values and icons are never executed.
"""

from __future__ import annotations

import base64
from contextlib import contextmanager
import hashlib
import json
import re
import socket
import time
from urllib.parse import quote, urlsplit
import uuid

import anyio
import httpx2
from pydantic import BaseModel, ConfigDict, Field, field_validator

from .admission import McpBusy
from .bundles import MAX_INSTRUCTIONS, parse_skill, safe_path
from .mcp_runtime import UpstreamError
from .network import GuardedTransport, NetworkPolicy, NetworkPolicyError, NetworkResolutionError, WebsitePolicyError
from .sources import SkillSource
from .store import scope_values
from .config import McpConfig
from .stdio import MarketPackage
from .work_limits import work_slot

SKILLS_API = "https://skills.sh/api/search"
REGISTRY_API = "https://registry.modelcontextprotocol.io/v0.1/servers"
GITHUB_API = "https://api.github.com"
MAX_RESPONSE = 2 * 1024 * 1024
MAX_RESULTS = 20


class MarketNetworkError(UpstreamError):
    def __init__(self, url: str, *, dns: bool = False, website: bool = False):
        parsed = urlsplit(url)
        # Provider URLs are host-owned constants. Never echo search terms,
        # resolver output, proxy URLs, headers or upstream response bodies.
        self.origin = f"{parsed.scheme}://{parsed.netloc}"
        self.code = "market_website_policy" if website else "market_dns" if dns else "market_network_policy"
        if website:
            message = f"当前扩展网站规则不允许访问 {self.origin}，请联系管理员检查「配置 → 网络访问」中的访问范围与拒绝域名。"
        elif dns:
            message = f"目录域名 DNS 解析失败：{self.origin}"
        else:
            message = f"目录访问被网络策略阻止：{self.origin}。DNS 可能返回了内部或代理地址，需由部署管理员核对。"
        super().__init__(message)


class ResolveSkill(BaseModel):
    model_config = ConfigDict(extra="forbid")
    repository: str = Field(pattern=r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$", max_length=256)
    skill: str = Field(pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$", max_length=64)

    @field_validator("repository")
    @classmethod
    def path(cls, value):
        return safe_path(value)


def text(value, maximum=1024, *, empty=False):
    if (not isinstance(value, str) or len(value) > maximum or not empty and not value
            or any(ord(char) < 32 and char not in "\n\t" for char in value)):
        raise ValueError("市场返回的元数据无效")
    return value


def search_query(value):
    value = text(value, 100).strip()
    if len(value) < 2 or any(ord(char) < 32 for char in value):
        raise ValueError("请输入 2–100 个字符的搜索词")
    return value


@contextmanager
def discovery_slot(store, scope, *, personal_limit=1):
    with work_slot(store, scope, "extension-market", ttl=35, personal_limit=personal_limit) as check:
        with store.connection(write=True) as connection:
            now, identity = time.time(), scope_values(scope)
            connection.execute("DELETE FROM extension_leases WHERE purpose='market-rate' AND expires_at<=?", (now,))
            counts = connection.execute(
                "SELECT count(*),sum(CASE WHEN issuer=? AND tenant_id=? AND owner_subject=? THEN 1 ELSE 0 END) "
                "FROM extension_leases WHERE purpose='market-rate'", identity,
            ).fetchone()
            if counts[0] >= 120 or (counts[1] or 0) >= 20:
                raise McpBusy("market_rate", 60)
            ticket = uuid.uuid4().hex
            connection.execute(
                "INSERT INTO extension_leases(issuer,tenant_id,owner_subject,resource,purpose,lease_id,generation,expires_at) "
                "VALUES(?,?,?,?,'market-rate',?,1,?)", (*identity, ticket, ticket, now + 60),
            )
        try:
            with anyio.fail_after(25):
                yield check
        except TimeoutError:
            raise UpstreamError("市场查询超时，请重新搜索") from None


async def get_json(url, params=None, *, limit=MAX_RESPONSE):
    # All callers construct a URL from a fixed provider base and validated path.
    # No user URL, cursor URL, publisher headers, HTTP proxy environment or token.
    try:
        async with httpx2.AsyncClient(
            headers={"Accept": "application/json", "User-Agent": "TC-Studio-Discovery/1", "Accept-Encoding": "identity"},
            transport=GuardedTransport(NetworkPolicy(), resource_url=url, max_response_bytes=limit),
            trust_env=False, follow_redirects=False, timeout=httpx2.Timeout(10, connect=5),
        ) as http:
            async with http.stream("GET", url, params=params) as response:
                if response.status_code != 200:
                    raise UpstreamError(f"市场暂不可用（HTTP {response.status_code}），未自动重试")
                if response.headers.get("content-encoding", "identity").lower() != "identity":
                    raise UpstreamError("市场返回了不支持的编码")
                data = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(data) + len(chunk) > limit:
                        raise UpstreamError("市场响应超过大小限制")
                    data.extend(chunk)
                import json
                return json.loads(data)
    except UpstreamError:
        raise
    except WebsitePolicyError:
        raise MarketNetworkError(url, website=True) from None
    except NetworkPolicyError:
        raise MarketNetworkError(url) from None
    except (socket.gaierror, NetworkResolutionError):
        raise MarketNetworkError(url, dns=True) from None
    except (httpx2.HTTPError, TimeoutError, ValueError, RecursionError, UnicodeError):
        raise UpstreamError("市场暂不可用或响应无效，请稍后重试") from None


async def search_skills(query):
    data = await get_json(SKILLS_API, {"q": search_query(query)})
    if not isinstance(data, dict) or not isinstance(data.get("skills"), list) or len(data["skills"]) > 1000:
        raise UpstreamError("技能市场响应格式无效")
    items, skipped, seen = [], 0, set()
    for raw in data["skills"]:
        try:
            if not isinstance(raw, dict):
                raise ValueError
            identifier = text(raw.get("id"), 400)
            repository = raw.get("source") or "/".join(identifier.split("/")[:2])
            candidate = ResolveSkill(repository=repository, skill=raw.get("skillId") or identifier.split("/")[-1])
            name = text(raw.get("name"), 128)
            installs = raw.get("installs", 0)
            if type(installs) is not int or not 0 <= installs <= 10**12:
                raise ValueError
            key = (candidate.repository, candidate.skill)
            if key in seen:
                continue
            seen.add(key)
            items.append({"name": name, **candidate.model_dump(), "installs": installs})
        except ValueError:
            skipped += 1
    return {"provider": "skills.sh", "items": items[:MAX_RESULTS], "next_cursor": None,
            "skipped": skipped, "truncated": len(items) > MAX_RESULTS, "untrusted_content": True}


def remote_draft(remote):
    if not isinstance(remote, dict) or remote.get("type") not in {"streamable-http", "sse"}:
        return None
    url = text(remote.get("url"), 2048)
    if any(char in url for char in "{}") or urlsplit(url).query or remote.get("variables"):
        return None
    NetworkPolicy(approved_origins=[]).validate_url(url)
    transport = remote["type"]
    # No metadata header value, environment variable, executable or icon survives.
    headers = remote.get("headers", [])
    if not isinstance(headers, list) or len(headers) > 16:
        return None
    names = [text(header["name"], 64) for header in headers]
    # Import names only. Even publisher-provided constants/defaults may contain
    # secrets, and may never become stored or automatically transmitted values.
    result = {"transport": transport, "url": url, "mode": "legacy" if transport == "sse" else "auto",
              "auth_type": "headers" if names else "none", **({"secret_header_names": names} if names else {})}
    McpConfig.model_validate(result)
    return result


def option_id(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(",", ":")).encode()).hexdigest()


def registry_item(entry):
    server = entry["server"]
    name, version = text(server["name"], 200), text(server["version"], 255)
    description = text(server["description"], 4000)
    state = entry.get("_meta", {}).get("io.modelcontextprotocol.registry/official", {}).get("status", "unknown")
    remotes, packages = server.get("remotes", []), server.get("packages", [])
    if any(not isinstance(values, list) or len(values) > 32 for values in (remotes, packages)):
        raise ValueError("目录连接方式过多或格式无效")
    drafts, options = [], []
    if state == "active":
        for remote in remotes:
            try:
                draft = remote_draft(remote)
                if draft and draft not in drafts:
                    drafts.append(draft)
                    options.append({"id": option_id(draft), "transport": draft["transport"],
                                    "label": "远程 HTTP" if draft["transport"] == "streamable-http" else "远程 SSE",
                                    "config": draft})
            except (KeyError, TypeError, AttributeError, ValueError):
                continue
        for package in packages:
            try:
                if package["transport"]["type"] != "stdio":
                    continue
                reference = MarketPackage(server_name=name, registry_type=package["registryType"],
                                          identifier=package["identifier"], version=package.get("version") or "未声明",
                                          metadata_digest=option_id(package)).model_dump()
                option = {"id": option_id(reference), "transport": "stdio", "label": f'{reference["registry_type"]}（stdio）',
                          "package": reference}
                try:
                    from .build_specs import registry_package
                    option["build_spec"] = registry_package(package).model_dump()
                except (KeyError, TypeError, AttributeError, ValueError):
                    option["build_reason"] = "此包的来源、运行参数或凭据声明暂不支持自动识别，请从 npm / PyPI 包添加，或联系管理员提供专用运行环境"
                if not any(value["id"] == option["id"] for value in options):
                    options.append(option)
            except (KeyError, TypeError, AttributeError, ValueError):
                continue
    return {"name": name, "title": text(server.get("title", name), 200), "version": version,
            "description": description, "status": state if state in {"active", "deprecated", "deleted"} else "unknown",
            "drafts": drafts, "options": options, "manual_setup": not bool(options)}


class AddMcp(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    name: str = Field(min_length=1, max_length=200)
    version: str = Field(min_length=1, max_length=255)
    option_id: str = Field(pattern=r"^[0-9a-f]{64}$")

    @field_validator("name", "version")
    @classmethod
    def path_value(cls, value):
        text(value, 255)
        if value in {".", ".."} or any(ord(char) < 32 for char in value):
            raise ValueError("目录标识无效")
        return value


async def resolve_mcp(candidate: AddMcp):
    data = await get_json(REGISTRY_API + "/" + quote(candidate.name, safe="") + "/versions/" + quote(candidate.version, safe=""))
    try:
        result = registry_item(data)
        if result["name"] != candidate.name or result["version"] != candidate.version or result["status"] != "active":
            raise ValueError
        if not any(option["id"] == candidate.option_id for option in result["options"]):
            raise ValueError
        return result
    except (KeyError, TypeError, AttributeError, ValueError):
        raise ValueError("目录条目已变更或此连接方式不可用，请重新搜索") from None


async def search_mcp(query, cursor=None):
    params = {"search": search_query(query), "limit": MAX_RESULTS, "version": "latest"}
    if cursor is not None:
        params["cursor"] = text(cursor, 1024)
    data = await get_json(REGISTRY_API, params)
    if not isinstance(data, dict) or not isinstance(data.get("servers"), list) or len(data["servers"]) > MAX_RESULTS:
        raise UpstreamError("MCP 市场响应格式无效")
    metadata = data.get("metadata", {})
    if not isinstance(metadata, dict):
        raise UpstreamError("MCP 市场分页格式无效")
    next_cursor = metadata.get("nextCursor") or None
    try:
        if next_cursor:
            text(next_cursor, 1024)
        items, skipped, seen = [], 0, set()
        for entry in data["servers"]:
            try:
                item = registry_item(entry)
                key = (item["name"], item["version"])
                if key not in seen:
                    items.append(item)
                    seen.add(key)
            except (KeyError, TypeError, AttributeError, ValueError):
                skipped += 1
        return {"provider": "MCP Registry", "items": items, "next_cursor": next_cursor, "skipped": skipped, "untrusted_content": True}
    except (ValueError, TypeError, RecursionError):
        raise UpstreamError("MCP 市场返回了无效分页") from None


async def resolve_skill(candidate: ResolveSkill):
    """Resolve HEAD once, then use only immutable Git object IDs. Nothing is saved."""
    base = GITHUB_API + "/repos/" + candidate.repository
    try:
        commits = await get_json(base + "/commits", {"per_page": 1})
        if not isinstance(commits, list) or len(commits) != 1:
            raise ValueError
        commit = commits[0]["sha"]
        if not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40}", commit):
            raise ValueError
        fixed = await get_json(base + "/git/commits/" + commit)
        tree = fixed["tree"]["sha"]
        if fixed["sha"] != commit or not re.fullmatch(r"[0-9a-f]{40}", tree):
            raise ValueError
        entries = await get_json(base + "/git/trees/" + tree, {"recursive": 1})
        if entries.get("truncated") or not isinstance(entries.get("tree"), list) or len(entries["tree"]) > 5000:
            raise ValueError("仓库目录过大，需由管理员登记固定来源")
        matches = []
        for item in entries["tree"]:
            path = safe_path(item["path"])
            parts = path.split("/")
            if len(parts) > 1 and parts[-1] == "SKILL.md" and parts[-2] == candidate.skill:
                matches.append((path, item))
        if not matches:
            # Single-skill repositories commonly put SKILL.md at their root.
            # Its frontmatter must still match the requested market identity.
            matches = [(item["path"], item) for item in entries["tree"] if item["path"] == "SKILL.md"]
        if len(matches) > 1:
            # Some repositories mirror one skill under several agent folders.
            # Equal instruction blobs alone are insufficient: scripts could
            # differ. Collapse mirrors only when the entire Git subtree and
            # the instruction object IDs agree.
            directories = {item["path"]: item for item in entries["tree"] if item["type"] == "tree"}
            trees = [directories.get(path.rsplit("/", 1)[0], {}).get("sha") for path, _ in matches]
            if (all(isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{40}", sha) for sha in trees)
                    and len(set(trees)) == 1 and len({item["sha"] for _, item in matches}) == 1):
                matches = [min(matches, key=lambda match: (not match[0].startswith("skills/"), match[0].count("/"), match[0]))]
        if len(matches) != 1:
            raise ValueError("仓库中存在多份不同的同名技能，无法确定安装内容。请上传所需技能目录。" if matches
                             else "搜索索引中的技能已移动或不存在，请重新搜索，或上传该技能目录。")
        path, item = matches[0]
        sha, size = item["sha"], item.get("size")
        if (item["type"] != "blob" or item.get("mode") not in {"100644", "100755"}
                or type(size) is not int or not 0 < size <= MAX_INSTRUCTIONS or not re.fullmatch(r"[0-9a-f]{40}", sha)):
            raise ValueError
        blob = await get_json(base + "/git/blobs/" + sha)
        if blob.get("encoding") != "base64":
            raise ValueError
        content = base64.b64decode(blob["content"].replace("\n", ""), validate=True)
        if len(content) != size or hashlib.sha1(f"blob {size}\0".encode() + content).hexdigest() != sha:
            raise ValueError
        manifest = parse_skill(content, directory_name=candidate.skill)
        source = SkillSource(repository=candidate.repository, commit=commit, subdirectory=path.rsplit("/", 1)[0] if "/" in path else "",
                             license=manifest["frontmatter"].get("license") or "未声明，请自行核对许可", description=manifest["description"])
        return {"source": source.model_dump(mode="json"), "name": manifest["name"], "description": manifest["description"],
                "instructions_digest": hashlib.sha256(content).hexdigest(), "untrusted_content": True}
    except (KeyError, TypeError, AttributeError, IndexError, RecursionError, UnicodeError):
        raise UpstreamError("技能仓库返回了无效元数据") from None
