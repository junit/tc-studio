import base64
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import threading
import zipfile

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
import httpx2
import pytest

from core.extensions.bundles import inspect_zip
from core.extensions.sources import ArchiveSource, GitLabSource, fetch_source, parse_source


def bundle(text="Instructions"):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        archive.writestr("synthetic/SKILL.md", "---\nname: synthetic\ndescription: source fixture\n---\n" + text)
    return out.getvalue()


def signed(data):
    key = Ed25519PrivateKey.generate()
    return {"public_key": base64.b64encode(key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)).decode(),
            "signature": base64.b64encode(key.sign(data)).decode()}


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [None, "digest", "signature", "redirect", "compressed", "oversize"])
async def test_archive_pins_bytes_and_optional_publisher_without_executing(monkeypatch, failure):
    data = bundle()
    keys = signed(data)
    if failure == "signature":
        keys = signed(b"different bytes")
    source = ArchiveSource(url="https://synthetic.example/skill.zip", sha256="0" * 64 if failure == "digest" else hashlib.sha256(data).hexdigest(), license="MIT", **keys)

    async def handle(request):
        assert request.url == source.url and "authorization" not in request.headers
        if failure == "redirect":
            return httpx2.Response(302, headers={"Location": "https://elsewhere.example/skill.zip"})
        headers = {"Content-Encoding": "br"} if failure == "compressed" else {}
        return httpx2.Response(200, headers=headers, content=data)

    monkeypatch.setattr("core.extensions.sources.GuardedTransport", lambda *a, **k: httpx2.MockTransport(handle))
    if failure == "oversize":
        monkeypatch.setattr("core.extensions.sources.MAX_ARCHIVE", 64)
    if failure:
        with pytest.raises(ValueError):
            await fetch_source(source)
    else:
        archive, provenance = await fetch_source(source)
        assert inspect_zip(archive)[0]["name"] == "synthetic"
        assert provenance["authentication"] == "ed25519"
        assert len(provenance["key_fingerprint"]) == 64 and "public_key" not in provenance


@pytest.mark.asyncio
async def test_real_tcp_archive_with_deployment_origin_and_digest_only(monkeypatch):
    data, requests = bundle(), []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append((self.path, self.headers.get("Authorization")))
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    origin = f"http://127.0.0.1:{server.server_port}"
    monkeypatch.setenv("TC_STUDIO_EXTENSION_PRIVATE_ORIGINS", origin)
    try:
        source = ArchiveSource(url=origin + "/synthetic.zip", sha256=hashlib.sha256(data).hexdigest(), license="MIT")
        result, provenance = await fetch_source(source)
        assert result == data and provenance["authentication"] == "digest_only"
        assert requests == [("/synthetic.zip", None)]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


@pytest.mark.parametrize("changes", [
    {"url": "file:///tmp/skill.zip"}, {"url": "https://synthetic-user@example.test/skill.zip"},
    {"url": "https://example.test/skill.zip?token=secret"}, {"url": "http://127.0.0.1/skill.zip"},
    {"sha256": "main"}, {"public_key": "a"}, {"signature": "b"},
    {"public_key": "a" * 44, "signature": "b" * 88}, {"install_command": "synthetic"},
])
def test_archive_config_rejects_unsafe_or_incomplete_pin(changes):
    with pytest.raises(ValueError):
        parse_source({"provider": "archive", "url": "https://synthetic.example/skill.zip", "sha256": "a" * 64, "license": "MIT", **changes})


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [None, "symlink", "submodule", "digest", "outside", "duplicate", "shape", "size", "commit"])
async def test_gitlab_fixed_commit_tree_and_blob_fences(monkeypatch, failure):
    content = b"---\nname: synthetic\ndescription: GitLab fixture\n---\nInstructions\n"
    sha = hashlib.sha1(f"blob {len(content)}\0".encode() + content).hexdigest()
    source = GitLabSource(repository="group/team/repo", commit="a" * 40, subdirectory="skills/synthetic", license="MIT")
    calls = []

    async def handle(request):
        calls.append(request)
        path = request.url.path
        if "/commits/" in path:
            return httpx2.Response(200, json={"id": "b" * 40 if failure == "commit" else source.commit})
        if path.endswith("/tree"):
            assert request.url.params["ref"] == source.commit
            entry = {"path": "skills/elsewhere/SKILL.md" if failure == "outside" else "skills/synthetic/SKILL.md",
                     "id": sha, "type": "commit" if failure == "submodule" else "blob", "mode": "120000" if failure == "symlink" else "100644"}
            return httpx2.Response(200, json={} if failure == "shape" else [entry, entry] if failure == "duplicate" else [entry])
        return httpx2.Response(200, json={"size": True if failure == "size" else len(content), "encoding": "base64",
                                        "content": base64.b64encode(b"x" * len(content) if failure == "digest" else content).decode()})

    monkeypatch.setattr("core.extensions.sources.GuardedTransport", lambda *a, **k: httpx2.MockTransport(handle))
    if failure:
        with pytest.raises(ValueError):
            await fetch_source(source)
    else:
        data, provenance = await fetch_source(source)
        assert inspect_zip(data)[1]["SKILL.md"] == content and provenance["commit"] == source.commit
        assert len(calls) == 3
        assert "%2F" in str(calls[0].url) and "group%2Fteam%2Frepo" in str(calls[0].url)


@pytest.mark.asyncio
async def test_gitlab_pagination_is_bounded_and_never_follows_remote_links(monkeypatch):
    source = GitLabSource(repository="group/repo", commit="a" * 40, subdirectory="synthetic", license="MIT")
    pages = []

    async def handle(request):
        if "/commits/" in request.url.path:
            return httpx2.Response(200, json={"id": source.commit})
        page = int(request.url.params["page"])
        pages.append(page)
        return httpx2.Response(200, headers={"Link": '<https://untrusted.invalid/>; rel="next"'},
                               json=[{"path": f"synthetic/dir-{page}-{i}", "type": "tree"} for i in range(100)])

    monkeypatch.setattr("core.extensions.sources.GuardedTransport", lambda *a, **k: httpx2.MockTransport(handle))
    with pytest.raises(ValueError, match="过大"):
        await fetch_source(source)
    assert pages == [1, 2, 3, 4, 5, 6]


def test_gitlab_and_legacy_github_config_normalize_without_general_git_urls():
    github = parse_source({"repository": "group/repo", "commit": "a" * 40, "subdirectory": "synthetic", "license": "MIT"})
    assert github.provider == "github"
    for values in [{"base_url": "https://gitlab.com/api/v4"}, {"repository": "../repo"}, {"subdirectory": "synthetic/.."}, {"commit": "main"}]:
        with pytest.raises(ValueError):
            GitLabSource.model_validate({"repository": "group/repo", "commit": "a" * 40, "subdirectory": "synthetic", "license": "MIT", **values})
