import base64
import hashlib

import httpx2
import pytest

from core.extensions.bundles import inspect_zip
from core.extensions.mcp_runtime import UpstreamError
from core.extensions.sources import SkillSource, fetch_github


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [None, "symlink", "submodule", "truncated", "digest", "missing", "timeout"])
async def test_fixed_github_source_checks_tree_blob_and_never_runs_install_hooks(monkeypatch, failure):
    source = SkillSource(repository="synthetic/synthetic", commit="a" * 40, subdirectory="synthetic", license="MIT")
    content = b"---\nname: synthetic\ndescription: source fixture\nlicense: MIT\n---\nInstructions\n"
    sha = hashlib.sha1(f"blob {len(content)}\0".encode() + content).hexdigest()
    paths = []

    async def handle(request):
        path = request.url.path
        paths.append(path)
        if failure == "timeout":
            raise httpx2.ConnectTimeout("synthetic timeout")
        if failure == "missing":
            return httpx2.Response(200, json={})
        if path.endswith("/commits/" + source.commit):
            return httpx2.Response(200, json={"sha": source.commit, "tree": {"sha": "b" * 40}})
        if path.endswith("/trees/" + "b" * 40):
            return httpx2.Response(200, json={"tree": [{"path": "synthetic", "type": "tree", "sha": "c" * 40}]})
        if path.endswith("/trees/" + "c" * 40):
            return httpx2.Response(200, json={"truncated": failure == "truncated", "tree": [{
                "path": "SKILL.md", "type": "commit" if failure == "submodule" else "blob", "sha": sha,
                "mode": "120000" if failure == "symlink" else "100644", "size": len(content),
            }]})
        assert path.endswith("/blobs/" + sha)
        return httpx2.Response(200, json={"encoding": "base64", "content": base64.b64encode(b"x" * len(content) if failure == "digest" else content).decode()})

    monkeypatch.setattr("core.extensions.sources.GuardedTransport", lambda *args, **kwargs: httpx2.MockTransport(handle))
    if failure:
        with pytest.raises((ValueError, UpstreamError)):
            await fetch_github(source)
    else:
        archive, provenance = await fetch_github(source)
        manifest, files = inspect_zip(archive)
        assert manifest["name"] == "synthetic" and files["SKILL.md"] == content
        assert provenance["commit"] == source.commit and provenance["license"] == "MIT"
        assert len(paths) == 4


@pytest.mark.parametrize("repository", ["../synthetic", "synthetic/..", "synthetic/.git/extra"])
def test_repository_cannot_escape_fixed_api_path(repository):
    with pytest.raises(ValueError):
        SkillSource(repository=repository, commit="a" * 40, subdirectory="synthetic", license="MIT")
