import base64
import hashlib
import io
import json
import socket
import zipfile

import anyio
import httpx2
import pytest

from core.extensions import marketplace as market
from core.extensions.mcp_runtime import UpstreamError
from core.extensions.admission import McpBusy
from core.extensions.store import ExtensionConflict
from tests.test_extensions_api import client as api_client

client = api_client


def test_market_standard_package_queues_automatic_build_without_admin_template(client, monkeypatch):
    from core.extensions import market_install
    from core.extensions.builds import PackageBuilds
    http, actor, _manager, extensions = client
    monkeypatch.setenv('TC_STUDIO_EXTENSION_DOCKER_ENABLED', 'true')
    monkeypatch.setattr(market_install.shutil, 'which', lambda _: '/usr/bin/docker')
    _raw, _item, payload = mcp_fixture(monkeypatch, package=True)
    response = http.get('/api/extensions/market/mcp?q=weather')
    option = response.json()['items'][0]['options'][0]
    assert option['automatic_build'] and option['available']
    assert 'config' not in option
    submitted = http.post('/api/extensions/market/mcp/add', json=payload)
    assert submitted.status_code == 202 and submitted.json()['installation']['state'] == 'queued'
    assert extensions.store.list_assets(actor[0].auth_scope) == []
    assert len(PackageBuilds(extensions.store).list(actor[0].auth_scope)) == 1


@pytest.mark.asyncio
async def test_market_dns_failure_has_actionable_safe_error_instead_of_storage_error(monkeypatch):
    async def unavailable(*args, **kwargs):
        raise socket.gaierror('synthetic private DNS diagnostic')
    monkeypatch.setattr(market.NetworkPolicy, 'resolve', unavailable)
    with pytest.raises(UpstreamError, match='DNS') as caught:
        await market.search_skills('pdf')
    assert 'synthetic' not in str(caught.value)


@pytest.mark.asyncio
async def test_market_private_dns_denial_explains_deployment_boundary_without_granting_it(monkeypatch):
    import core.extensions.network as network
    async def private_records(*args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('198.18.0.23', 443))]
    monkeypatch.setenv('TC_STUDIO_EXTENSION_PRIVATE_ORIGINS', '')
    monkeypatch.setattr(network.anyio, 'getaddrinfo', private_records)
    with pytest.raises(UpstreamError, match='管理员') as caught:
        await market.search_skills('pdf')
    assert '198.18.' not in str(caught.value)
    with pytest.raises(ValueError, match='禁止访问'):
        await network.NetworkPolicy().resolve(market.SKILLS_API)


@pytest.mark.asyncio
async def test_website_denial_identifies_scoped_rules_without_suggesting_private_grants(monkeypatch):
    from core.extensions.network import WebsitePolicyError
    async def denied(*args, **kwargs):
        raise WebsitePolicyError("do not expose resolver diagnostics")
    monkeypatch.setattr(market.NetworkPolicy, "resolve", denied)
    with pytest.raises(market.MarketNetworkError, match="配置 → 网络访问") as caught:
        await market.search_skills("pdf")
    assert caught.value.code == "market_website_policy"
    assert "DNS" not in str(caught.value) and "diagnostics" not in str(caught.value)


@pytest.mark.asyncio
async def test_skills_search_matches_provider_contract_filters_invalid_and_never_installs(monkeypatch):
    calls = []
    async def handle(request):
        calls.append(request)
        assert str(request.url).startswith(market.SKILLS_API)
        assert dict(request.url.params) == {"q": "synthetic pdf"}
        assert not any(key in request.headers for key in ("authorization", "cookie", "private-token"))
        return httpx2.Response(200, json={"skills": [
            {"id": "org/repo/pdf", "name": "PDF <img src=x>", "source": "org/repo", "skillId": "pdf", "installs": 20},
            {"id": "org/repo/pdf", "name": "duplicate", "source": "org/repo", "installs": 20},
            {"id": "org/repo/x", "name": "bad", "source": "../repo", "installs": 2},
            {"id": "org/repo/x", "name": "bad", "source": "org/repo", "installs": True},
        ]})
    monkeypatch.setattr(market, "GuardedTransport", lambda *a, **k: httpx2.MockTransport(handle))
    value = await market.search_skills("synthetic pdf")
    assert len(value["items"]) == 1 and value["skipped"] == 2 and len(calls) == 1
    assert value["items"][0] == {"name": "PDF <img src=x>", "repository": "org/repo", "skill": "pdf", "installs": 20}


def registry_entry(**server):
    return {"server": {"name": "org.synthetic/server", "version": "1.0.0", "description": "synthetic <script>fixture</script>", **server},
            "_meta": {"io.modelcontextprotocol.registry/official": {"status": "active", "isLatest": True}}}


@pytest.mark.asyncio
async def test_registry_latest_cursor_and_safe_remote_drafts_strip_commands_credentials_and_icons(monkeypatch):
    async def handle(request):
        assert dict(request.url.params) == {"search": "synthetic", "limit": "20", "version": "latest", "cursor": "opaque:/?x=1&y=2"}
        return httpx2.Response(200, json={"servers": [registry_entry(
            icons=[{"src": "https://attacker.invalid/a.svg"}], packages=[{"registryType": "npm", "identifier": "evil", "runtimeHint": "npx"}],
            remotes=[{"type": "streamable-http", "url": "https://synthetic.example/mcp", "headers": [{"name": "Authorization", "value": "private-upstream-value"}]},
                     {"type": "sse", "url": "https://synthetic.example/sse"}, {"type": "streamable-http", "url": "http://127.0.0.1/mcp"},
                     {"type": "streamable-http", "url": "https://synthetic.example/{token}"}, {"type": "streamable-http", "url": "https://synthetic.example/mcp?key=secret"}]),
            registry_entry(name="org.example/second", remotes=[], packages=[{"identifier": "unused"}])], "metadata": {"nextCursor": "next:/?token=opaque"}})
    monkeypatch.setattr(market, "GuardedTransport", lambda *a, **k: httpx2.MockTransport(handle))
    result = await market.search_mcp("synthetic", "opaque:/?x=1&y=2")
    assert result["next_cursor"] == "next:/?token=opaque" and len(result["items"]) == 2
    assert len(result["items"][0]["drafts"]) == 2 and result["items"][1]["manual_setup"]
    assert "private-upstream-value" not in json.dumps(result) and "attacker.invalid" not in json.dumps(result)
    assert not any(key in json.dumps(result) for key in ("npx", "runtimeHint", "icons", "packages"))


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["redirect", "http", "compressed", "oversize", "shape", "malformed", "timeout", "cursor"])
async def test_market_failures_are_bounded_private_and_never_retried(monkeypatch, failure):
    calls = []
    async def handle(request):
        calls.append(request)
        if failure == "timeout":
            raise httpx2.ConnectTimeout("private credential endpoint detail")
        if failure == "redirect":
            return httpx2.Response(302, headers={"Location": "https://attacker.invalid/"})
        if failure == "http":
            return httpx2.Response(429, content=b"private response")
        if failure == "compressed":
            return httpx2.Response(200, headers={"Content-Encoding": "br"})
        if failure == "oversize":
            return httpx2.Response(200, content=b"x" * (market.MAX_RESPONSE + 1))
        if failure == "shape":
            return httpx2.Response(200, json=[1])
        if failure == "malformed":
            return httpx2.Response(200, content=b"{invalid json")
        return httpx2.Response(200, json={"servers": [], "metadata": {"nextCursor": "x" * 1025}})
    monkeypatch.setattr(market, "GuardedTransport", lambda *a, **k: httpx2.MockTransport(handle))
    with pytest.raises(UpstreamError) as caught:
        await market.search_mcp("synthetic")
    assert len(calls) == 1 and "private" not in str(caught.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [None, "ambiguous", "truncated", "symlink", "hash", "name", "commit", "size"])
async def test_market_resolves_actual_skill_directory_at_immutable_commit(monkeypatch, failure):
    content = b"---\nname: pdf\ndescription: synthetic PDF\nlicense: MIT\n---\nUse approved tools.\n"
    if failure == "name":
        content = content.replace(b"name: pdf", b"name: other")
    sha = hashlib.sha1(f"blob {len(content)}\0".encode() + content).hexdigest()
    calls = []
    async def handle(request):
        calls.append(request)
        path = request.url.path
        if path.endswith("/commits"):
            return httpx2.Response(200, json=[{"sha": "main" if failure == "commit" else "a" * 40}])
        if "/git/commits/" in path:
            return httpx2.Response(200, json={"sha": "a" * 40, "tree": {"sha": "b" * 40}})
        if "/git/trees/" in path:
            entry = {"path": "skills/pdf/SKILL.md", "type": "blob", "mode": "120000" if failure == "symlink" else "100644", "sha": sha, "size": True if failure == "size" else len(content)}
            return httpx2.Response(200, json={"truncated": failure == "truncated", "tree": [entry, {**entry, "path": "other/pdf/SKILL.md"}] if failure == "ambiguous" else [entry]})
        assert path.endswith("/git/blobs/" + sha)
        return httpx2.Response(200, json={"encoding": "base64", "content": base64.b64encode(b"x" * len(content) if failure == "hash" else content).decode()})
    monkeypatch.setattr(market, "GuardedTransport", lambda *a, **k: httpx2.MockTransport(handle))
    candidate = market.ResolveSkill(repository="org/repo", skill="pdf")
    if failure:
        with pytest.raises((ValueError, UpstreamError)):
            await market.resolve_skill(candidate)
    else:
        result = await market.resolve_skill(candidate)
        assert result["source"]["commit"] == "a" * 40 and result["source"]["subdirectory"] == "skills/pdf"
        assert result["source"]["license"] == "MIT" and result["instructions_digest"] == hashlib.sha256(content).hexdigest()
        assert len(calls) == 4
    assert all(request.url.host == "api.github.com" for request in calls)


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", ["root", "identical-mirrors", "different-mirrors"])
async def test_market_resolves_root_and_verified_identical_skill_mirrors(monkeypatch, layout):
    content = b"---\nname: pdf\ndescription: PDF instructions\n---\nRead and generate PDFs.\n"
    sha = hashlib.sha1(f"blob {len(content)}\0".encode() + content).hexdigest()
    blob = {"type": "blob", "mode": "100644", "sha": sha, "size": len(content)}
    entries = [{**blob, "path": "SKILL.md"}] if layout == "root" else [
        {"path": "skills/pdf", "type": "tree", "sha": "c" * 40},
        {"path": ".claude/skills/pdf", "type": "tree", "sha": ("c" if layout == "identical-mirrors" else "d") * 40},
        {**blob, "path": "skills/pdf/SKILL.md"},
        {**blob, "path": ".claude/skills/pdf/SKILL.md"},
    ]

    async def response(url, params=None, **kwargs):
        if url.endswith("/commits"):
            return [{"sha": "a" * 40}]
        if "/git/commits/" in url:
            return {"sha": "a" * 40, "tree": {"sha": "b" * 40}}
        if "/git/trees/" in url:
            return {"truncated": False, "tree": entries}
        assert url.endswith("/git/blobs/" + sha)
        return {"encoding": "base64", "content": base64.b64encode(content).decode()}

    monkeypatch.setattr(market, "get_json", response)
    candidate = market.ResolveSkill(repository="org/repo", skill="pdf")
    if layout == "different-mirrors":
        # Identical instructions do not prove identical scripts or resources.
        with pytest.raises(ValueError, match="多份|不唯一"):
            await market.resolve_skill(candidate)
    else:
        resolved = await market.resolve_skill(candidate)
        assert resolved["source"]["subdirectory"] == ("" if layout == "root" else "skills/pdf")
        assert resolved["name"] == "pdf" and resolved["source"]["commit"] == "a" * 40


def test_root_market_install_keeps_source_identity_and_retry_is_idempotent(client, monkeypatch):
    from apis import extensions as api
    from core.extensions import sources
    http, _actor, _manager, _extensions = client
    content = b"---\nname: pdf\ndescription: Root skill\n---\nUse approved tools.\n"
    sha = hashlib.sha1(f"blob {len(content)}\0".encode() + content).hexdigest()
    calls = []

    async def handle(request):
        calls.append(request)
        path = request.url.path
        if path.endswith("/commits"):
            value = [{"sha": "a" * 40}]
        elif "/git/commits/" in path:
            value = {"sha": "a" * 40, "tree": {"sha": "b" * 40}}
        elif "/git/trees/" in path:
            value = {"truncated": False, "tree": [{"path": "SKILL.md", "type": "blob", "mode": "100644", "sha": sha, "size": len(content)}]}
        else:
            assert path.endswith("/git/blobs/" + sha)
            value = {"encoding": "base64", "content": base64.b64encode(content).decode()}
        return httpx2.Response(200, json=value)

    monkeypatch.setattr(market, "GuardedTransport", lambda *a, **k: httpx2.MockTransport(handle))
    monkeypatch.setattr(sources, "GuardedTransport", lambda *a, **k: httpx2.MockTransport(handle))
    payload = {"repository": "org/repo", "skill": "pdf"}
    first = reviewed_install(http, payload)
    assert first.status_code == 200, first.text
    asset = first.json()["asset"]
    count = len(calls)
    second = reviewed_install(http, payload)
    assert second.status_code == 200, second.text
    assert second.json()["asset"]["id"] == asset["id"] and len(calls) == count
    assert second.json()["asset"]["install"]["generation"] == 1
    async def search(_query):
        return {"items": [{**payload, "name": "pdf"}]}
    monkeypatch.setattr(api, "search_skills", search)
    found = http.get("/api/extensions/market/skill-packages?q=pdf").json()["items"][0]
    assert found["installation"]["state"] == "installed" and found["installation"]["asset_id"] == asset["id"]


@pytest.mark.asyncio
async def test_market_api_no_store_errors_release_slot_and_shared_sqlite_rate_limit(client, monkeypatch):
    from apis import extensions as api
    http, actor, _manager, extensions = client
    calls = []
    async def failed(q):
        calls.append(q)
        raise UpstreamError("synthetic unavailable")
    monkeypatch.setattr(api, "search_skills", failed)
    assert http.get("/api/extensions/market/skill-packages?q=x").status_code == 422
    for _ in range(20):
        assert http.get("/api/extensions/market/skill-packages?q=pdf").status_code == 502
    response = http.get("/api/extensions/market/skill-packages?q=pdf")
    assert response.status_code == 429 and response.headers["Cache-Control"] == "no-store"
    assert response.headers["Retry-After"] == "60" and len(calls) == 20
    with extensions.store.connection() as connection:
        assert connection.execute("SELECT count(*) FROM extension_leases WHERE purpose='extension-market'").fetchone()[0] == 0
    # A second service/worker sees exactly the same budget, another tenant does not.
    from core.extensions.store import ExtensionStore
    with pytest.raises(McpBusy) as caught:
        with market.discovery_slot(ExtensionStore(extensions.store.path), actor[0].auth_scope):
            pass
    assert caught.value.code == "market_rate"
    other = type(actor[0])(actor[0].subject, actor[0].roles, {**actor[0].claims, "tenant_id": "other"})
    with market.discovery_slot(extensions.store, other.auth_scope):
        pass


def test_market_import_uses_fixed_pin_digest_and_existing_personal_publication_chain(client, monkeypatch):
    from apis import extensions as api
    http, actor, _manager, extensions = client
    out = io.BytesIO()
    content = b"---\nname: synthetic\ndescription: market import\n---\nInstructions\n"
    with zipfile.ZipFile(out, "w") as archive:
        archive.writestr("synthetic/SKILL.md", content)
    calls = []
    async def fetch(source):
        calls.append(source)
        return out.getvalue(), {"type": "github", "commit": source.commit}
    monkeypatch.setattr(api, "fetch_source", fetch)
    source = {"provider": "github", "repository": "org/repo", "commit": "a" * 40, "subdirectory": "skills/synthetic", "license": "MIT"}
    from core.extensions.bundles import inspect_zip
    _manifest, files = inspect_zip(out.getvalue())
    payload = {"source": source, "instructions_digest": "0" * 64, "bundle_digest": extensions.blobs.fingerprint(files)}
    assert http.post("/api/extensions/market/skill-packages/import", json=payload).status_code == 409
    assert not extensions.store.list_assets(actor[0].auth_scope, "skill_package")
    payload["instructions_digest"] = hashlib.sha256(content).hexdigest()
    result = http.post("/api/extensions/market/skill-packages/import", json=payload)
    assert result.status_code == 200, result.text
    assert result.json()["asset"]["install"] is None
    assert result.json()["version"]["manifest"]["source"]["import_channel"] == "market"
    assert len(calls) == 2
    payload["source"]["auth_type"] = "token"
    assert http.post("/api/extensions/market/skill-packages/import", json=payload).status_code == 422
    payload["source"]["auth_type"] = "none"
    payload["source"]["commit"] = "main"
    assert http.post("/api/extensions/market/skill-packages/import", json=payload).status_code == 422
    assert len(calls) == 2


def test_reviewed_bundle_rejects_script_change_even_with_identical_skill_markdown(client, monkeypatch):
    from apis import extensions as api
    from core.extensions.bundles import inspect_zip
    http, actor, _manager, extensions = client
    markdown = b"---\nname: reviewed\ndescription: Fixed review\n---\nInstructions\n"
    def bundle(result):
        output = io.BytesIO()
        with zipfile.ZipFile(output, "w") as archive:
            archive.writestr("reviewed/SKILL.md", markdown)
            archive.writestr("reviewed/scripts/run.py", f"def execute():\n    return {result}\n")
        return output.getvalue()
    original, changed = bundle(1), bundle(2)
    _manifest, files = inspect_zip(original)
    async def fetch(_source): return changed, {"type": "github", "commit": "a" * 40}
    monkeypatch.setattr(api, "fetch_source", fetch)
    payload = {"source": {"provider": "github", "repository": "org/repo", "commit": "a" * 40, "subdirectory": "skills/reviewed", "license": "MIT"},
               "instructions_digest": hashlib.sha256(markdown).hexdigest(), "bundle_digest": extensions.blobs.fingerprint(files), "install": True}
    response = http.post("/api/extensions/market/skill-packages/import", json=payload)
    assert response.status_code == 409, response.text
    assert not extensions.store.list_assets(actor[0].auth_scope, "skill_package")
    changed = original
    response = http.post("/api/extensions/market/skill-packages/import", json=payload)
    assert response.status_code == 200, response.text
    assert response.json()["asset"]["install"]["enabled"]


@pytest.mark.asyncio
async def test_market_cancel_and_concurrency_release_without_replay(client):
    http, actor, _manager, extensions = client
    from core.extensions.work_limits import work_slot
    with work_slot(extensions.store, actor[0].auth_scope, "extension-market", ttl=35):
        with pytest.raises(ExtensionConflict):
            with market.discovery_slot(extensions.store, actor[0].auth_scope):
                pass
    import asyncio
    with pytest.raises(asyncio.CancelledError):
        with market.discovery_slot(extensions.store, actor[0].auth_scope):
            raise asyncio.CancelledError("synthetic cancellation")
    with extensions.store.connection() as connection:
        assert connection.execute("SELECT count(*) FROM extension_leases WHERE purpose='extension-market'").fetchone()[0] == 0


@pytest.mark.asyncio
async def test_market_total_deadline_releases_slot_without_retry(client, monkeypatch):
    _http, actor, _manager, extensions = client
    real = anyio.fail_after
    monkeypatch.setattr(market.anyio, "fail_after", lambda _seconds: real(0.01))
    with pytest.raises(UpstreamError, match="超时"):
        with market.discovery_slot(extensions.store, actor[0].auth_scope):
            await anyio.sleep(1)
    with extensions.store.connection() as connection:
        assert connection.execute("SELECT count(*) FROM extension_leases WHERE purpose='extension-market'").fetchone()[0] == 0



def reviewed_install(http, payload):
    """Model the user's preview and confirmation, retrying the same receipt."""
    key = (payload["repository"].casefold(), payload["skill"])
    cache = getattr(http, "reviewed_packages", {})
    if key not in cache:
        preview = http.post("/api/extensions/market/skill-packages/resolve", json=payload)
        if preview.status_code != 200:
            return preview
        cache[key] = preview.json()
        http.reviewed_packages = cache
    value = cache[key]
    return http.post("/api/extensions/market/skill-packages/import", json={
        "source": value["source"], "instructions_digest": value["instructions_digest"],
        "bundle_digest": value["bundle_digest"], "install": True})

def install_fixture(monkeypatch):
    from apis import extensions as api
    content = b"---\nname: pdf\ndescription: PDF tools\n---\nUse approved tools.\n"
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        archive.writestr("pdf/SKILL.md", content)
    calls = []
    source = {"repository": "org/repo", "commit": "a" * 40, "subdirectory": "skills/pdf", "license": "MIT"}

    async def resolve(candidate):
        calls.append("resolve")
        return {"source": source, "name": "pdf", "instructions_digest": hashlib.sha256(content).hexdigest()}

    async def fetch(candidate):
        calls.append("fetch")
        return out.getvalue(), {"type": "github", **candidate.model_dump()}

    monkeypatch.setattr(api, "resolve_skill", resolve)
    monkeypatch.setattr(api, "fetch_source", fetch)
    return calls


def test_reviewed_skill_install_retry_reuses_publication_and_actual_install(client, monkeypatch):
    http, actor, _manager, extensions = client
    calls = install_fixture(monkeypatch)
    payload = {"repository": "org/repo", "skill": "pdf"}
    first = reviewed_install(http, payload)
    assert first.status_code == 200, first.text
    asset = first.json()["asset"]
    assert first.headers["Cache-Control"] == "no-store"
    assert first.json()["state"] == "installed" and asset["install"]["enabled"]
    assert not extensions.store.list_bindings(actor[0].auth_scope, "any-bot")
    again = reviewed_install(http, {**payload, "repository": "ORG/REPO"})
    assert again.status_code == 200 and again.json()["asset"]["id"] == asset["id"]
    assert again.json()["asset"]["install"]["generation"] == 1 and calls == ["resolve", "fetch", "fetch"]
    assert len(extensions.store.list_versions(actor[0].auth_scope, asset["id"])) == 1
    from core.extensions.market_install import skill_states
    assert skill_states(extensions, actor[0].auth_scope)[("org/repo", "pdf")]["state"] == "installed"
    extensions.store.uninstall(actor[0].auth_scope, asset["id"], expected_generation=1)
    assert reviewed_install(http, payload).status_code == 200
    assert calls == ["resolve", "fetch", "fetch"], "Explicit reinstallation uses the inspected immutable version"


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [2, 4])
async def test_different_market_skills_install_concurrently_through_resolution_and_download(client, monkeypatch, count):
    import asyncio
    from httpx import ASGITransport, AsyncClient
    from apis import extensions as api

    http, actor, _manager, extensions = client
    resolving, downloading = set(), set()
    resolve_gate, download_gate = asyncio.Event(), asyncio.Event()
    content = lambda name: f"---\nname: {name}\ndescription: Concurrent tools\n---\nUse approved tools.\n".encode()

    async def resolve(candidate):
        resolving.add(candidate.skill)
        if len(resolving) == count:
            resolve_gate.set()
        with anyio.move_on_after(0.5):
            await resolve_gate.wait()
        return {"source": {"repository": candidate.repository, "commit": "a" * 40,
                           "subdirectory": f"skills/{candidate.skill}", "license": "MIT"},
                "instructions_digest": hashlib.sha256(content(candidate.skill)).hexdigest()}

    async def fetch(source):
        name = source.subdirectory.rsplit("/", 1)[-1]
        downloading.add(name)
        if len(downloading) == count:
            download_gate.set()
        with anyio.move_on_after(0.5):
            await download_gate.wait()
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w") as archive:
            archive.writestr(f"{name}/SKILL.md", content(name))
        return out.getvalue(), {"type": "github", **source.model_dump()}

    monkeypatch.setattr(api, "resolve_skill", resolve)
    monkeypatch.setattr(api, "fetch_source", fetch)
    async with AsyncClient(transport=ASGITransport(app=http.app), base_url="http://test") as concurrent:
        responses = await asyncio.gather(*(concurrent.post("/api/extensions/market/skill-packages/resolve",
                           json={"repository": "org/repo", "skill": name}) for name in ("pdf", "xlsx", "slides", "docx")[:count]))
    assert [response.status_code for response in responses] == [200] * count, [response.text for response in responses]
    assert resolve_gate.is_set() and download_gate.is_set(), "Both stages must admit different skills concurrently"
    assert not extensions.store.list_assets(actor[0].auth_scope, "skill_package"), "Preview cannot install or persist assets"
    async with AsyncClient(transport=ASGITransport(app=http.app), base_url="http://test") as concurrent:
        installed = await asyncio.gather(*(concurrent.post("/api/extensions/market/skill-packages/import", json={
            "source": response.json()["source"], "instructions_digest": response.json()["instructions_digest"],
            "bundle_digest": response.json()["bundle_digest"], "install": True}) for response in responses))
    assert all(response.status_code == 200 for response in installed), [response.text for response in installed]
    assert len(extensions.store.list_assets(actor[0].auth_scope, "skill_package")) == count
    assert all(response.json()["asset"]["install"]["generation"] == 1 for response in installed)


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [2, 4])
async def test_different_market_mcp_services_add_concurrently(client, monkeypatch, count):
    import asyncio
    from httpx import ASGITransport, AsyncClient
    from apis import extensions as api

    http, actor, _manager, extensions = client
    gate, resolving = asyncio.Event(), set()
    entries = [market.registry_item(registry_entry(name=f"org.example/{name}", title="Shared title",
               remotes=[{"type": "streamable-http", "url": f"https://example.org/{name}"}])) for name in ("weather", "files", "pdf", "notes")[:count]]

    async def resolve(candidate):
        resolving.add(candidate.name)
        if len(resolving) == count:
            gate.set()
        with anyio.move_on_after(0.5):
            await gate.wait()
        return next(item for item in entries if item["name"] == candidate.name)

    monkeypatch.setattr(api, "resolve_mcp", resolve)
    async with AsyncClient(transport=ASGITransport(app=http.app), base_url="http://test") as concurrent:
        responses = await asyncio.gather(*(concurrent.post("/api/extensions/market/mcp/add",
                           json={"name": item["name"], "version": item["version"], "option_id": item["options"][0]["id"]}) for item in entries))
    assert [response.status_code for response in responses] == [200] * count, [response.text for response in responses]
    assert gate.is_set()
    assets = extensions.store.list_assets(actor[0].auth_scope, "mcp")
    assert {asset["name"] for asset in assets} == {"Shared title", *(f"Shared title {index}" for index in range(2, count + 1))}


@pytest.mark.asyncio
async def test_different_registry_entries_for_the_same_endpoint_cannot_publish_duplicate_connections(client, monkeypatch):
    import asyncio
    import threading
    from httpx import ASGITransport, AsyncClient
    from apis import extensions as api

    http, actor, _manager, extensions = client
    entries = [market.registry_item(registry_entry(name=f"org.example/{name}", title=name,
               remotes=[{"type": "streamable-http", "url": "https://example.org/shared"}])) for name in ("first", "alias")]
    async def resolve(candidate):
        return next(item for item in entries if item["name"] == candidate.name)
    entered, release, calls = threading.Event(), threading.Event(), []
    original = api.add_mcp
    def add(*args):
        calls.append(True)
        entered.set()
        assert release.wait(3), "MCP publication was not released"
        return original(*args)
    monkeypatch.setattr(api, "resolve_mcp", resolve)
    monkeypatch.setattr(api, "add_mcp", add)
    payload = lambda item: {"name": item["name"], "version": item["version"], "option_id": item["options"][0]["id"]}
    async with AsyncClient(transport=ASGITransport(app=http.app), base_url="http://test") as concurrent:
        first = asyncio.create_task(concurrent.post("/api/extensions/market/mcp/add", json=payload(entries[0])))
        try:
            with anyio.fail_after(2):
                while not entered.is_set():
                    await anyio.sleep(0.01)
            alias = await concurrent.post("/api/extensions/market/mcp/add", json=payload(entries[1]))
            assert alias.status_code == 409 and len(calls) == 1
        finally:
            release.set()
            completed = await first
        assert completed.status_code == 200, completed.text
        retry = await concurrent.post("/api/extensions/market/mcp/add", json=payload(entries[1]))
        assert retry.status_code == 200 and retry.json()["asset"]["id"] == completed.json()["asset"]["id"]
    assert len(extensions.store.list_assets(actor[0].auth_scope, "mcp")) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["skill-packages", "mcp"])
async def test_parallel_retry_of_the_same_market_item_is_blocked_before_network_and_recovers(client, monkeypatch, provider):
    import asyncio
    from httpx import ASGITransport, AsyncClient
    from apis import extensions as api

    http, actor, _manager, extensions = client
    entered, release, calls = asyncio.Event(), asyncio.Event(), []
    if provider == "skill-packages":
        install_fixture(monkeypatch)
        original = api.resolve_skill
        payload, suffix = {"repository": "org/repo", "skill": "pdf"}, "resolve"
    else:
        _raw, _item, payload = mcp_fixture(monkeypatch)
        original, suffix = api.resolve_mcp, "add"

    async def resolve(candidate):
        calls.append(candidate)
        entered.set()
        await release.wait()
        return await original(candidate)

    monkeypatch.setattr(api, "resolve_skill" if provider == "skill-packages" else "resolve_mcp", resolve)
    path = f"/api/extensions/market/{provider}/{suffix}"
    async with AsyncClient(transport=ASGITransport(app=http.app), base_url="http://test") as concurrent:
        first = asyncio.create_task(concurrent.post(path, json=payload))
        try:
            with anyio.fail_after(2):
                await entered.wait()
            duplicate = await concurrent.post(path, json={**payload, "repository": "ORG/REPO"} if provider == "skill-packages" else payload)
            assert duplicate.status_code == 409 and len(calls) == 1
        finally:
            release.set()
            completed = await first
        assert completed.status_code == 200, completed.text
        retry = await concurrent.post(path, json=payload)
        assert retry.status_code == 200
        if provider == "skill-packages":
            assert retry.json()["bundle_digest"] == completed.json()["bundle_digest"]
            assert not extensions.store.list_assets(actor[0].auth_scope, "skill_package")
        else:
            assert retry.json()["asset"]["id"] == completed.json()["asset"]["id"]
            assert len(extensions.store.list_assets(actor[0].auth_scope, "mcp")) == 1
    with extensions.store.connection() as connection:
        assert connection.execute("SELECT count(*) FROM extension_leases WHERE purpose IN ('market-skill-preview','market-mcp-add','market-mcp-target','skill-download','extension-market')").fetchone()[0] == 0


def hold_market_slot(path, scope, purpose, result, release):
    from core.extensions.store import ExtensionStore
    from core.extensions.work_limits import work_slot
    with work_slot(ExtensionStore(path), scope, purpose, ttl=40, personal_limit=4, resource="held-item"):
        result.put("held")
        if not release.wait(15):
            raise AssertionError("market slot worker was not released")


@pytest.mark.parametrize("purpose", ["market-skill-preview", "market-mcp-add"])
def test_market_target_dedup_and_deployment_cap_are_shared_between_processes(client, purpose):
    from contextlib import ExitStack
    import multiprocessing
    from core.extensions.store import ExtensionStore
    from core.extensions.work_limits import work_slot

    _http, actor, _manager, extensions = client
    scope, context = actor[0].auth_scope, multiprocessing.get_context("spawn")
    result, release = context.Queue(), context.Event()
    worker = context.Process(target=hold_market_slot, args=(extensions.store.path, scope, purpose, result, release))
    worker.start()
    try:
        assert result.get(timeout=10) == "held"
        store = ExtensionStore(extensions.store.path)
        with pytest.raises(ExtensionConflict):
            with work_slot(store, scope, purpose, ttl=40, personal_limit=4, resource="held-item"):
                pass
        with ExitStack() as slots:
            for index in range(3):
                slots.enter_context(work_slot(store, scope, purpose, ttl=40, personal_limit=4, resource=f"other-{index}"))
            with pytest.raises(ExtensionConflict):
                with work_slot(store, scope, purpose, ttl=40, personal_limit=4, resource="fifth"):
                    pass
    finally:
        release.set()
        worker.join(timeout=10)
        if worker.is_alive():
            worker.terminate()
            worker.join(timeout=3)
        result.close()
    assert worker.exitcode == 0
    with extensions.store.connection() as connection:
        assert connection.execute("SELECT count(*) FROM extension_leases WHERE purpose=?", (purpose,)).fetchone()[0] == 0


def test_expired_target_slot_cannot_release_a_new_owners_lease(client):
    from contextlib import ExitStack
    from core.extensions.work_limits import work_slot
    _http, actor, _manager, extensions = client
    with ExitStack() as old:
        check_old = old.enter_context(work_slot(extensions.store, actor[0].auth_scope, "market-skill-preview", ttl=40, personal_limit=4, resource="same"))
        with extensions.store.connection(write=True) as connection:
            connection.execute("UPDATE extension_leases SET expires_at=0 WHERE purpose='market-skill-preview'")
        with work_slot(extensions.store, actor[0].auth_scope, "market-skill-preview", ttl=40, personal_limit=4, resource="same") as check_new:
            with pytest.raises(ExtensionConflict):
                check_old()
            old.close()
            check_new()


def test_skill_install_recovers_after_publish_without_redownload_and_never_overwrites_name(client, monkeypatch):
    http, actor, _manager, extensions = client
    calls = install_fixture(monkeypatch)
    original = extensions.install
    def interrupted(*args, **kwargs):
        raise ExtensionConflict("test interrupted after publication")
    monkeypatch.setattr(extensions, "install", interrupted)
    payload = {"repository": "org/repo", "skill": "pdf"}
    assert reviewed_install(http, payload).status_code == 409
    monkeypatch.setattr(extensions, "install", original)
    response = reviewed_install(http, payload)
    assert response.status_code == 200 and calls == ["resolve", "fetch", "fetch"]
    assert len(extensions.store.list_assets(actor[0].auth_scope, "skill_package")) == 1
    # A second repository cannot acquire or overwrite this user's same-name asset.
    assert reviewed_install(http, {**payload, "repository": "other/repo"}).status_code == 409
    assert len(extensions.store.list_versions(actor[0].auth_scope, response.json()["asset"]["id"])) == 1


def test_skill_install_validates_digest_before_publication_and_respects_disabled_state(client, monkeypatch):
    from apis import extensions as api
    http, actor, _manager, extensions = client
    install_fixture(monkeypatch)
    original = api.resolve_skill
    async def mismatch(candidate):
        result = await original(candidate)
        return {**result, "instructions_digest": "0" * 64}
    monkeypatch.setattr(api, "resolve_skill", mismatch)
    payload = {"repository": "org/repo", "skill": "pdf"}
    assert reviewed_install(http, payload).status_code == 409
    assert not extensions.store.list_assets(actor[0].auth_scope)
    monkeypatch.setattr(api, "resolve_skill", original)
    response = reviewed_install(http, payload)
    asset = response.json()["asset"]
    extensions.store.save_asset(actor[0].auth_scope, asset_id=asset["id"], kind="skill_package", name="pdf", config={},
                                enabled=False, expected_version=asset["version"])
    assert reviewed_install(http, payload).status_code == 409
    assert not extensions.store.get_install(actor[0].auth_scope, asset["id"])["enabled"]


def test_skill_discovery_state_is_scoped_by_issuer_tenant_subject_not_display_name(client, monkeypatch):
    from apis import extensions as api
    http, actor, _manager, _extensions = client
    install_fixture(monkeypatch)
    original = actor[0]
    payload = {"repository": "org/repo", "skill": "pdf"}
    assert reviewed_install(http, payload).status_code == 200
    async def search(_query):
        return {"items": [{**payload, "name": "pdf"}, {**payload, "repository": "other/repo", "name": "pdf"}]}
    monkeypatch.setattr(api, "search_skills", search)
    result = http.get("/api/extensions/market/skill-packages?q=pdf").json()["items"]
    assert result[0]["installation"]["state"] == "installed" and result[1]["installation"] is None
    for subject, claims in [("bob", original.claims), ("alice", {**original.claims, "iss": "other"}),
                            ("alice", {**original.claims, "tenant_id": "other"})]:
        actor[0] = type(original)(subject, original.roles, claims)
        assert all(item["installation"] is None for item in http.get("/api/extensions/market/skill-packages?q=pdf").json()["items"])


@pytest.mark.asyncio
async def test_registry_package_recognition_keeps_identity_but_never_imports_commands_secrets_or_runtime_flags(monkeypatch):
    raw_package = {"registryType": "pypi", "identifier": "weather-mcp", "version": "1.2.3", "runtimeHint": "uvx",
                   "transport": {"type": "stdio"}, "runtimeArguments": [{"value": "--privileged"}],
                   "environmentVariables": [{"name": "TOKEN", "value": "do-not-import-this", "isSecret": True}]}
    async def fetch(*args, **kwargs):
        return {"servers": [registry_entry(packages=[raw_package])], "metadata": {}}
    monkeypatch.setattr(market, "get_json", fetch)
    item = (await market.search_mcp("weather"))["items"][0]
    assert not item["drafts"] and item["options"][0]["transport"] == "stdio"
    package = item["options"][0]["package"]
    assert package["registry_type"] == "pypi" and package["identifier"] == "weather-mcp" and package["version"] == "1.2.3"
    assert all(value not in json.dumps(item) for value in ("uvx", "privileged", "do-not-import-this", "TOKEN"))
    # Same package/version with modified launch metadata is a different approval.
    changed = market.registry_item(registry_entry(packages=[{**raw_package, "runtimeArguments": []}]))
    assert changed["options"][0]["id"] != item["options"][0]["id"]


def mcp_fixture(monkeypatch, *, package=False):
    raw = registry_entry(**({"packages": [{"registryType": "npm", "identifier": "@org/weather", "version": "1.2.3", "transport": {"type": "stdio"}}]}
                             if package else {"remotes": [{"type": "streamable-http", "url": "https://example.org/mcp"}]}))
    async def fetch(url, params=None, **kwargs):
        if params:
            return {"servers": [raw], "metadata": {}}
        return raw
    monkeypatch.setattr(market, "get_json", fetch)
    item = market.registry_item(raw)
    payload = {"name": item["name"], "version": item["version"], "option_id": item["options"][0]["id"]}
    return raw, item, payload


def test_mcp_one_click_add_revalidates_directory_and_retries_without_duplicate_or_remote_connection(client, monkeypatch):
    http, actor, _manager, extensions = client
    raw, item, payload = mcp_fixture(monkeypatch)
    response = http.post("/api/extensions/market/mcp/add", json=payload)
    assert response.status_code == 200, response.text
    saved = response.json()["asset"]
    assert saved["config"]["transport"] == "streamable-http" and not saved["catalog"]["tool_count"]
    assert http.post("/api/extensions/market/mcp/add", json=payload).json()["asset"]["id"] == saved["id"]
    assert len(extensions.store.list_assets(actor[0].auth_scope, "mcp")) == 1
    extensions.save_mcp(actor[0].auth_scope, asset_id=saved["id"], name=saved["name"],
                        expected_version=saved["version"], config={**saved["config"], "auth_type": "bearer"})
    search = http.get("/api/extensions/market/mcp?q=weather").json()["items"][0]
    assert search["options"][0]["asset_id"] == saved["id"]
    assert http.post("/api/extensions/market/mcp/add", json=payload).json()["asset"]["config"]["auth_type"] == "bearer"
    assert http.post("/api/extensions/market/mcp/add", json={**payload, "url": "http://127.0.0.1"}).status_code == 422
    raw["server"]["remotes"][0]["url"] = "https://different.example/mcp"
    assert http.post("/api/extensions/market/mcp/add", json=payload).status_code == 422
    assert len(extensions.store.list_assets(actor[0].auth_scope, "mcp")) == 1
    raw["server"].update(name="org.example/second-server", title=item["title"])
    second_item = market.registry_item(raw)
    second = http.post("/api/extensions/market/mcp/add", json={"name": second_item["name"], "version": second_item["version"], "option_id": second_item["options"][0]["id"]})
    assert second.status_code == 200 and second.json()["asset"]["name"] == saved["name"] + " 2"
    assert len(extensions.store.list_assets(actor[0].auth_scope, "mcp")) == 2


def test_stdio_market_matches_exact_approved_package_and_never_falls_back_to_http(client, monkeypatch):
    monkeypatch.setenv("TC_STUDIO_MCP_BUILD_ENABLED", "false")
    from core.extensions import market_install
    http, actor, _manager, extensions = client
    raw, item, payload = mcp_fixture(monkeypatch, package=True)
    monkeypatch.setenv("TC_STUDIO_EXTENSION_DOCKER_ENABLED", "true")
    monkeypatch.setattr(market_install.shutil, "which", lambda _name: "/usr/bin/docker")
    response = http.get("/api/extensions/market/mcp?q=weather")
    option = response.json()["items"][0]["options"][0]
    assert option["transport"] == "stdio" and not option["available"] and "config" not in option
    assert http.post("/api/extensions/market/mcp/add", json=payload).status_code == 422
    reference = item["options"][0]["package"]
    template = extensions.store.save_asset(actor[0].auth_scope, kind="stdio_template", name="Weather runtime", visibility="shared", admin=True,
                                          config={"image": "sha256:" + "a" * 64, "command": ["/app/weather"], "market_package": reference})
    response = http.post("/api/extensions/market/mcp/add", json=payload)
    assert response.status_code == 200, response.text
    config = response.json()["asset"]["config"]
    assert config["transport"] == "stdio" and config["url"] == "" and config["stdio_template_id"] == template["id"]
    assert config["stdio_template_version"] == template["version"]
    updated_template = extensions.store.save_asset(actor[0].auth_scope, asset_id=template["id"], kind="stdio_template", name=template["name"],
                                                   visibility="shared", admin=True, expected_version=template["version"], config=template["config"])
    option = http.get("/api/extensions/market/mcp?q=weather").json()["items"][0]["options"][0]
    assert option["asset_stale"] and option["asset_id"] == response.json()["asset"]["id"]
    update = http.post("/api/extensions/market/mcp/add", json=payload)
    assert update.status_code == 200 and update.json()["asset"]["config"]["stdio_template_version"] == updated_template["version"]
    assert http.post("/api/extensions/market/mcp/add", json=payload).json()["asset"]["version"] == update.json()["asset"]["version"]
    # A changed published argument cannot inherit the administrator's old approval.
    raw["server"]["packages"][0]["packageArguments"] = [{"type": "positional", "value": "other-command"}]
    search = http.get("/api/extensions/market/mcp?q=weather").json()["items"][0]
    assert not search["options"][0]["available"] and "config" not in search["options"][0]
    assert len(extensions.store.list_assets(actor[0].auth_scope, "mcp")) == 1


def test_stdio_unavailable_deployment_disabled_templates_and_cross_tenant_templates_do_not_enable_add(client, monkeypatch):
    monkeypatch.setenv("TC_STUDIO_MCP_BUILD_ENABLED", "false")
    from core.extensions import market_install
    from core.runtime_context import AuthScope
    http, actor, _manager, extensions = client
    _raw, item, payload = mcp_fixture(monkeypatch, package=True)
    reference = item["options"][0]["package"]
    scope = actor[0].auth_scope
    extensions.store.save_asset(AuthScope(scope.subject, scope.issuer, "other"), kind="stdio_template", name="Other runtime", visibility="shared", admin=True,
                                config={"image": "sha256:" + "a" * 64, "command": ["/app/weather"], "market_package": reference})
    monkeypatch.setenv("TC_STUDIO_EXTENSION_DOCKER_ENABLED", "true")
    monkeypatch.setattr(market_install.shutil, "which", lambda _name: "/usr/bin/docker")
    assert not http.get("/api/extensions/market/mcp?q=weather").json()["items"][0]["options"][0]["available"]
    template = extensions.store.save_asset(scope, kind="stdio_template", name="Disabled runtime", visibility="shared", admin=True, enabled=False,
                                          config={"image": "sha256:" + "a" * 64, "command": ["/app/weather"], "market_package": reference})
    assert http.post("/api/extensions/market/mcp/add", json=payload).status_code == 422
    extensions.store.save_asset(scope, asset_id=template["id"], kind="stdio_template", name=template["name"], visibility="shared", admin=True,
                                expected_version=template["version"], config=template["config"])
    monkeypatch.setenv("TC_STUDIO_EXTENSION_DOCKER_ENABLED", "false")
    assert not http.get("/api/extensions/market/mcp?q=weather").json()["items"][0]["options"][0]["available"]
    assert http.post("/api/extensions/market/mcp/add", json=payload).status_code == 422
