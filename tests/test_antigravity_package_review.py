"""Antigravity package slice: disposable facts and mock upstreams, no Docker."""

import ast
import asyncio
import base64
import copy
import hashlib
import io
import os
import random
import threading
from types import SimpleNamespace
import zipfile

import anyio
import httpx2
import pytest

from core.extensions import activity, container_validation, market_install, sources, version_diff
from core.extensions.bundles import BundleStore, MAX_MEMBER, inspect_zip
from core.extensions.package_accounting import PackageAccounting
from core.extensions.quotas import ExtensionQuotaExceeded
from core.extensions.service import ExtensionService
from core.extensions.skill_review import script_skill_diff, script_skill_target, skill_package_target
from core.extensions.store import ExtensionConflict, ExtensionPermissionError, ExtensionStore
from core.extensions.validation_runner import run_validation
from core.runtime_context import AuthScope


SCOPE = AuthScope("https://review.example", "package-review", "reviewer")
SKILL = b"---\nname: example\ndescription: Synthetic package review\n---\nUse approved tools.\n"


@pytest.fixture
def service(tmp_path):
    return ExtensionService(ExtensionStore(tmp_path / "facts.db"), BundleStore(tmp_path / "blobs"))


def build_option():
    return {"title": "Example", "name": "example", "description": "Synthetic", "options": [{
        "id": "package", "transport": "stdio", "package": {"registry_type": "npm", "identifier": "example", "version": "1.0.0"},
        "build_spec": {"registry_type": "npm", "identifier": "example", "version": "1.0.0", "secret_env_names": ["EXAMPLE_KEY"]},
    }]}


def enable_builds(monkeypatch):
    monkeypatch.setattr(market_install, "stdio_deployment_error", lambda: "")
    monkeypatch.setattr("core.extensions.build_specs.available", lambda: True)
    monkeypatch.setattr("core.extensions.builds.PackageBuilds.lookup", lambda *args: None)


def test_automatic_build_reports_credential_names_without_creating_connection(service, monkeypatch):
    enable_builds(monkeypatch)
    item = market_install.decorate_mcp(service, SCOPE, build_option(), assets=[])
    option = item["options"][0]
    assert option["available"] and option["automatic_build"]
    assert "config" not in option
    assert option["needs_credentials"] is True
    with pytest.raises(ExtensionConflict, match="自动|准备|安装"):
        market_install.add_mcp(service, SCOPE, item, "package")
    assert service.store.list_assets(SCOPE) == []


def test_redecoration_discards_old_installation_and_availability_fields(service, monkeypatch):
    enable_builds(monkeypatch)
    item = build_option()
    option = item["options"][0]
    # Simulate a prior snapshot while the connection/template was still present.
    option.update(asset_id="removed-connection", asset_enabled=True, asset_stale=True,
                  automatic_build=True, reason="old reason", can_prepare=True,
                  config={"transport": "stdio", "auth_type": "none", "stdio_template_id": "removed-template", "stdio_template_version": 1})
    market_install.decorate_mcp(service, SCOPE, item, assets=[])
    option = item["options"][0]
    assert not {"asset_id", "asset_enabled", "asset_stale", "config", "reason", "can_prepare"} & option.keys()
    assert option["automatic_build"] and option["installation"] is None
    monkeypatch.setattr(market_install, "stdio_deployment_error", lambda: "deployment unavailable")
    market_install.decorate_mcp(service, SCOPE, item, assets=[])
    assert not option["available"] and not option.get("automatic_build")


def test_remote_redecoration_preserves_config_and_clears_deleted_asset(service):
    config = {"transport": "streamable-http", "url": "https://mcp.example/api", "auth_type": "none"}
    saved = service.save_mcp(SCOPE, name="remote", config=config)
    item = {"description": "Synthetic", "options": [{"id": "remote", "transport": "streamable-http", "config": config.copy()}]}
    market_install.decorate_mcp(service, SCOPE, item)
    assert item["options"][0]["asset_id"] == saved["id"]
    market_install.decorate_mcp(service, SCOPE, item, assets=[])
    assert "asset_id" not in item["options"][0]
    assert item["options"][0]["config"] == config


def test_missing_reservation_is_reconciled_past_present_disk_objects(service):
    accounting = PackageAccounting(service.store, service.blobs)
    present, absent = "1" * 64, "2" * 64
    for key in (present, absent):
        accounting.reserve((SCOPE.issuer, SCOPE.tenant_id, SCOPE.subject), key, 7)
    (service.blobs.root / present).mkdir()
    with service.store.connection(write=True) as sql:
        sql.execute("UPDATE extension_blob_objects SET created_at=1")
        sql.execute("UPDATE extension_blob_owners SET created_at=1")
    with service.blobs.locked():
        for _ in range(3):
            # No process-local progress is required to get past the first row.
            PackageAccounting(service.store, service.blobs).release_collected(set(), cutoff=2, collected=[], limit=1)
    with service.store.connection() as sql:
        keys = {row[0] for row in sql.execute("SELECT object_key FROM extension_blob_objects")}
    assert present in keys and absent not in keys
    assert (service.blobs.root / present).is_dir()


def test_last_owner_charge_releases_after_grace_even_if_file_collection_is_deferred(service):
    saved = service.import_files(SCOPE, [("SKILL.md", SKILL)])
    service.store.delete_asset(SCOPE, saved["asset"]["id"], expected_version=saved["asset"]["version"])
    with service.store.connection(write=True) as sql:
        sql.execute("UPDATE extension_assets SET updated_at=1")
        sql.execute("UPDATE extension_blob_owners SET created_at=1")
    accounting = PackageAccounting(service.store, service.blobs)
    with service.blobs.locked():
        accounting.release_collected(set(), cutoff=2, collected=[], limit=1)
    assert (service.blobs.root / saved["version"]["digest"]).is_dir()
    usage = service.store.storage_usage(SCOPE, admin=True)
    assert usage["personal"]["package_bytes"] == 0
    assert usage["deployment"]["package_bytes"] == len(SKILL)


def test_owner_only_release_shares_limit_with_object_release(service):
    accounting = service.package_accounting
    absent, retained = "1" * 64, "2" * 64
    for key in (absent, retained):
        accounting.reserve((SCOPE.issuer, SCOPE.tenant_id, SCOPE.subject), key, 4)
    (service.blobs.root / retained).mkdir()
    with service.store.connection(write=True) as sql:
        sql.execute("UPDATE extension_blob_objects SET created_at=1")
        sql.execute("UPDATE extension_blob_owners SET created_at=1")
    with service.blobs.locked():
        first = accounting.release_collected(set(), cutoff=2, collected=[], limit=1)
        assert first == {"released_reservations": 1, "released_owner_charges": 0}
        assert service.store.storage_usage(SCOPE)["personal"]["package_bytes"] == 4
        second = accounting.release_collected(set(), cutoff=2, collected=[], limit=1)
        assert second == {"released_reservations": 0, "released_owner_charges": 1}
    usage = service.store.storage_usage(SCOPE, admin=True)
    assert usage["personal"]["package_bytes"] == 0 and usage["deployment"]["package_bytes"] == 4


def test_physical_collection_and_crash_scan_share_batch_allowance(service):
    accounting = service.package_accounting
    collected, absent = "2" * 64, "1" * 64
    for key in (collected, absent):
        accounting.reserve((SCOPE.issuer, SCOPE.tenant_id, SCOPE.subject), key, 4)
    with service.store.connection(write=True) as sql:
        sql.execute("UPDATE extension_blob_objects SET created_at=1")
        sql.execute("UPDATE extension_blob_owners SET created_at=1")
    with service.blobs.locked():
        report = accounting.release_collected(set(), cutoff=2, collected=[collected], limit=1)
    assert report == {"released_reservations": 1, "released_owner_charges": 0}
    assert service.store.storage_usage(SCOPE)["personal"]["package_bytes"] == 4


@pytest.mark.parametrize("kind", ["oversize", "directory", "fifo"])
def test_existing_bundle_verification_rejects_nonregular_or_oversized_content(tmp_path, monkeypatch, kind):
    directory = tmp_path / "bundle"
    directory.mkdir()
    path = directory / "resource"
    data = b"x" * (MAX_MEMBER + 1) if kind == "oversize" else b""
    if kind == "directory":
        path.mkdir()
    elif kind == "fifo":
        os.mkfifo(path)
        # Guard the reproducer itself: the buggy implementation must not block
        # this test forever by opening a pipe without a writer.
        monkeypatch.setattr(type(path), "read_bytes", lambda self: pytest.fail("attempted to read a FIFO"))
    else:
        path.write_bytes(data)
    with pytest.raises(ValueError, match="技能|资源"):
        BundleStore._verify(directory, {"resource": hashlib.sha256(data).hexdigest()})


def test_bundle_verification_stops_at_package_boundary_and_rejects_internal_links(tmp_path):
    actual = tmp_path / "actual"
    directory = actual / "parent" / "bundle"
    directory.mkdir(parents=True)
    content = b"safe"
    (directory / "resource").write_bytes(content)
    alias = tmp_path / "alias"
    alias.symlink_to(actual, target_is_directory=True)
    descriptor = {"resource": hashlib.sha256(content).hexdigest()}
    BundleStore._verify(alias / "parent" / "bundle", descriptor)
    (directory / "nested").symlink_to(directory, target_is_directory=True)
    with pytest.raises(ValueError, match="链接"):
        BundleStore._verify(directory, {"nested/resource": descriptor["resource"]})


def mock_repository(monkeypatch, provider, files):
    source = (sources.SkillSource if provider == "github" else sources.GitLabSource)(
        repository="team/example", commit="a" * 40, subdirectory="example", license="MIT")
    blobs = {}
    entries = []
    for name, content in files.items():
        sha = hashlib.sha1(f"blob {len(content)}\0".encode() + content).hexdigest()
        blobs[sha] = content
        entries.append({"path": name if provider == "github" else "example/" + name,
                        "type": "blob", "mode": "100644", "sha": sha, "id": sha, "size": len(content)})

    async def handle(request):
        path = request.url.path
        if "/commits/" in path:
            return httpx2.Response(200, json={"sha": source.commit, "id": source.commit, "tree": {"sha": "b" * 40}})
        if provider == "github" and path.endswith("/trees/" + "b" * 40):
            return httpx2.Response(200, json={"tree": [{"path": "example", "type": "tree", "sha": "c" * 40}]})
        if path.endswith("/tree") or "/trees/" in path:
            return httpx2.Response(200, json=entries if provider == "gitlab" else {"tree": entries})
        content = blobs[path.rsplit("/", 1)[-1]]
        return httpx2.Response(200, json={"size": len(content), "encoding": "base64", "content": base64.b64encode(content).decode()})

    monkeypatch.setattr(sources, "GuardedTransport", lambda *a, **kw: httpx2.MockTransport(handle))
    return source


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["github", "gitlab"])
async def test_empty_repository_directory_fails_at_source_boundary(monkeypatch, provider):
    source = mock_repository(monkeypatch, provider, {})
    with pytest.raises(ValueError, match="目录|文件|空"):
        await sources.fetch_source(source)


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["github", "gitlab"])
async def test_source_archive_uses_compression_without_violating_zip_ratio_fence(monkeypatch, provider):
    rng = random.Random(42)
    data = b"".join(block * 4 for block in (rng.randbytes(256) for _ in range(48)))
    files = {"SKILL.md": SKILL, "references/data": data, "references/repetitive": b"x" * 8192}
    # Scale the archive cap down; the expanded-size boundary and ratio fence
    # stay unchanged, matching a moderately compressible 16--32 MiB source.
    monkeypatch.setattr(sources, "MAX_ARCHIVE", 32 * 1024)
    source = mock_repository(monkeypatch, provider, files)
    archive, _ = await sources.fetch_source(source)
    assert len(archive) <= sources.MAX_ARCHIVE
    assert inspect_zip(archive)[1] == files
    with zipfile.ZipFile(io.BytesIO(archive)) as packed:
        assert packed.getinfo("example/references/data").compress_type == zipfile.ZIP_DEFLATED
        assert packed.getinfo("example/references/repetitive").compress_type == zipfile.ZIP_STORED


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["github", "gitlab"])
async def test_source_archive_cap_still_rejects_incompressible_content(monkeypatch, provider):
    monkeypatch.setattr(sources, "MAX_ARCHIVE", 32 * 1024)
    source = mock_repository(monkeypatch, provider, {"SKILL.md": SKILL, "references/random": random.Random(41).randbytes(33 * 1024)})
    with pytest.raises(ValueError, match="打包后"):
        await sources.fetch_source(source)


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["github", "gitlab"])
async def test_malformed_source_metadata_has_consistent_validation_error(monkeypatch, provider):
    source = mock_repository(monkeypatch, provider, {})
    monkeypatch.setattr(sources, "GuardedTransport", lambda *a, **kw: httpx2.MockTransport(lambda request: httpx2.Response(200, json={"sha": source.commit, "id": source.commit})))
    with pytest.raises(ValueError, match="元数据|目录"):
        await sources.fetch_source(source)


@pytest.mark.asyncio
async def test_progress_retains_fast_terminal_update_and_fences_late_callback(service):
    asset = service.store.save_asset(SCOPE, kind="mcp", name="progress", config={})
    async with activity.tracked_activity(service.store, SCOPE, asset["id"], "tool", "example", None) as (open_leg, _, _status):
        progress, close = await open_leg()
        await progress(0, 100)
        await progress(100, 100)
        await close()
        await progress(1, 100)
    job = activity.McpActivities(service.store).list(SCOPE)[0]
    assert job["state"] == "succeeded" and job["progress"] == job["total"] == 100


@pytest.mark.asyncio
async def test_activity_preserves_domain_error_when_cleanup_also_fails(service):
    asset = service.store.save_asset(SCOPE, kind="mcp", name="errors", config={})
    with pytest.raises(ExtensionQuotaExceeded):
        async with activity.tracked_activity(service.store, SCOPE, asset["id"], "tool", "example", None):
            raise ExceptionGroup("operation and cleanup", [ExtensionQuotaExceeded("quota"), OSError("cleanup")])
    assert activity.McpActivities(service.store).list(SCOPE)[0]["state"] == "failed"


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["begin", "finish"])
async def test_native_task_cancel_settles_local_activity_write_before_return(service, monkeypatch, operation):
    asset = service.store.save_asset(SCOPE, kind="mcp", name="native-cancel", config={})
    started, release = threading.Event(), threading.Event()
    original = getattr(activity.McpActivities, operation)

    def delayed(self, *args, **kw):
        started.set()
        if not release.wait(5):
            raise RuntimeError("local test coordination timed out")
        return original(self, *args, **kw)

    monkeypatch.setattr(activity.McpActivities, operation, delayed)

    async def invoke():
        async with activity.tracked_activity(service.store, SCOPE, asset["id"], "tool", "example", None):
            pass

    task = asyncio.create_task(invoke())
    try:
        with anyio.fail_after(5):
            while not started.is_set():
                await anyio.sleep(0.001)
        task.cancel()
        await anyio.sleep(0.02)
        assert not task.done(), "caller returned while its local SQLite write was still running"
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
    jobs = activity.McpActivities(service.store).list(SCOPE)
    assert len(jobs) == 1 and jobs[0]["state"] != "running"


def test_utf8_diff_budget_does_not_emit_following_header_fragment(service, monkeypatch):
    first = service.import_files(SCOPE, [("SKILL.md", SKILL)])
    second = service.import_files(SCOPE, [("SKILL.md", SKILL), ("refs/a", "中\n".encode()), ("refs/b", b"b\n")],
                                  asset_id=first["asset"]["id"], expected_version=first["asset"]["version"])
    captured = []
    real = version_diff._unified

    def record(before, after, old_label, new_label, budget):
        captured.append((before, after, old_label, new_label))
        return real(before, after, old_label, new_label, budget)

    monkeypatch.setattr(version_diff, "_unified", record)
    version_diff.compare_versions(service.blobs, first["version"], second["version"])
    before, after, old_label, new_label = captured[0]
    complete, _ = real(before, after, old_label, new_label, 4096)
    cap = complete.encode().index("中".encode()) + 1
    monkeypatch.setattr(version_diff, "MAX_DIFF_BYTES", cap)
    result = version_diff.compare_versions(service.blobs, first["version"], second["version"])
    rows = {row["path"]: row for row in result["files"]}
    assert rows["refs/a"]["truncated"]
    assert rows["refs/b"]["diff"] is None and rows["refs/b"]["omitted"] == "total_diff_limit"
    assert result["diff_bytes"] == sum(len((row["diff"] or "").encode()) for row in rows.values()) <= cap


def test_bom_python_review_preserves_raw_digest_and_decodes_compilable_code(service):
    raw = b"\xef\xbb\xbfresult = 1\n"
    saved = service.import_files(SCOPE, [("SKILL.md", SKILL), ("scripts/run.py", raw)])
    target, code, _, _format = skill_package_target(service, SCOPE, saved["asset"]["id"], saved["version"]["id"], "scripts/run.py")
    assert target["code_digest"] == hashlib.sha256(raw).hexdigest()
    ast.parse(code)
    assert code == "result = 1\n"
    assert run_validation(code, [{"name": "bom", "arguments": {}, "expected": 1}])["status"] == "passed"


def test_bom_legacy_review_keeps_raw_diff_identity(tmp_path):
    path = tmp_path / "legacy.py"
    raw = b"\xef\xbb\xbfresult = 1\n"
    path.write_bytes(raw)
    version = {"revision": 1, "code_sha256": hashlib.sha256(raw).hexdigest()}
    manager = SimpleNamespace(list_script_skill_versions=lambda *a: [version], _script_skill_source_path=lambda *a: str(path))
    target, code, _, _format = script_skill_target(manager, "bot", "example", 1)
    ast.parse(code)
    assert target["code_digest"] == version["code_sha256"]
    result = script_skill_diff(manager, "bot", "example", 1, 1)
    assert result["summary"]["unchanged"] == 1


@pytest.mark.parametrize("name", ["README.md", "data.txt", "Makefile"])
def test_review_does_not_route_non_script_resources_to_container(service, name):
    saved = service.import_files(SCOPE, [("SKILL.md", SKILL), ("scripts/" + name, b"resource")])
    with pytest.raises(ValueError, match="脚本"):
        skill_package_target(service, SCOPE, saved["asset"]["id"], saved["version"]["id"], "scripts/" + name)
    assert "" not in saved["version"]["manifest"]["runtime"]["unsupported_script_types"]


def test_python_compatibility_and_deployment_cli_paths_are_explicit_review_targets(service):
    from core.extensions.script_runtime import ScriptProfile

    saved = service.import_files(SCOPE, [("SKILL.md", SKILL), ("scripts/run.py", b"result = 1"), ("scripts/run.sh", b"exit 0"),
                                         ("scripts/query.json", b"{}")])
    asset_id, version_id = saved["asset"]["id"], saved["version"]["id"]
    python, code, _, _format = skill_package_target(service, SCOPE, asset_id, version_id, "scripts/run.py")
    shell, version, _, _format = skill_package_target(service, SCOPE, asset_id, version_id, "scripts/run.sh")
    assert "executor" not in python and code == "result = 1"
    assert shell["executor"] == "container" and version["id"] == version_id
    # A .json file can be input to a deployment-owned CLI. The suffix alone
    # cannot establish that the author's file is mistakenly classified code.
    profile = ScriptProfile(id="cli", label="CLI", image="sha256:" + "a" * 64, command=["/usr/bin/example", "{script}"], suffixes=[".json"])
    assert profile.suffixes == [".json"]
    assert skill_package_target(service, SCOPE, asset_id, version_id, "scripts/query.json")[0]["executor"] == "container"


def test_container_review_budget_is_independent_of_profile_timeout(monkeypatch):
    profile = SimpleNamespace(timeout=20, id="example", label="Example", fingerprint=lambda: "fixed")
    monkeypatch.setattr(container_validation.script_runtime, "profile_for", lambda script: profile)
    runtime = container_validation.runtime_fingerprint("scripts/run.sh")
    assert runtime["script_timeout_seconds"] == 20 and runtime["case_timeout_seconds"] == 5
    snapshot = copy.deepcopy(runtime)
    invoked = []

    async def execute(*args, guard, **kwargs):
        guard()
        invoked.append(args[3])
        return {"result": 1, "artifacts": []}

    monkeypatch.setattr(container_validation.script_runtime, "execute_script", execute)
    result = container_validation.run_validation(None, SCOPE, {}, "scripts/run.sh", [{"name": "budget", "arguments": {}, "expected": 1}],
                                                 runtime=runtime, cancelled=lambda: False)
    assert result["status"] == "passed" and invoked == ["scripts/run.sh"] and runtime == snapshot


@pytest.mark.parametrize("domain", [
    ExtensionConflict("runtime changed"),
    ExtensionPermissionError("runtime revoked"),
    ExtensionQuotaExceeded("runtime quota"),
])
def test_script_task_group_preserves_domain_failures(domain):
    from core.extensions.script_runtime import _script_group_error

    found, broken = _script_group_error(ExceptionGroup("tasks", [
        ExceptionGroup("watch", [domain]),
        BrokenPipeError("peer closed"),
    ]))
    assert found is domain and broken


def test_script_task_group_marks_broken_pipe_without_domain_error():
    from core.extensions.script_runtime import _script_group_error

    found, broken = _script_group_error(ExceptionGroup("tasks", [BrokenPipeError("peer closed")]))
    assert found is None and broken
