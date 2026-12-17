import base64
import io
import json
from concurrent.futures import ThreadPoolExecutor
import multiprocessing
import tarfile
import time
import zipfile

import pytest

pytestmark = pytest.mark.slow

from core.extensions.build_specs import (
    BuildRequest,
    PackageBuild,
    fingerprint,
    registry_package,
)
from core.extensions.builds import BuildCancelled, PackageBuilds
from core.extensions.build_recipes import (
    BuildFailure,
    archive_size,
    context_archive,
    rewrite_metadata,
    upstream,
    validate_lock,
)
from core.extensions.config import McpConfig
from core.extensions.store import ExtensionNotFound, ExtensionStore
from core.runtime_context import AuthScope

ALICE = AuthScope("issuer", "tenant", "alice")
BOB = AuthScope("issuer", "tenant", "bob")
RUNTIME = {
    "image": "sha256:" + "a" * 64,
    "command": ["/usr/local/bin/node", "/opt/tc-mcp/work/server.js"],
    "secret_env_names": [],
    "network": "none",
}


@pytest.fixture
def builds(tmp_path, monkeypatch):
    monkeypatch.setenv("TC_STUDIO_EXTENSION_DOCKER_ENABLED", "true")
    return PackageBuilds(ExtensionStore(str(tmp_path / "facts.db")))


def request(name="example", **kwargs):
    return BuildRequest(
        name=name,
        package=PackageBuild(
            registry_type="npm", identifier="example", version="1.0.0", **kwargs
        ),
    )


def complete(builds, job):
    builds.heartbeat(job, "packaging")
    builds.finish(job, RUNTIME, {"lock": {"version": "1.0.0"}})


def _complete_locked(builds, job, runtime, locked):
    builds.save_resolution(job, locked)
    builds.heartbeat(job, "packaging")
    builds.finish(job, runtime, {
        "package": job["spec"], "profile": job["profile"], "lock": locked,
        "resolved_version": "1.0.0", "expanded_bytes": 1024,
    })


def _locked_install(builds, *, registry="npm", version="latest", scope=ALICE):
    package = PackageBuild(
        registry_type=registry, identifier="example", version=version,
        entrypoint="example", arguments=["--timezone", "UTC"], secret_env_names=["API_KEY"],
    )
    builds.submit(scope, BuildRequest(name="Locked example", package=package))
    job = builds.claim()
    if registry == "npm":
        locked = {"lockfileVersion": 3, "packages": {
            "": {"dependencies": {"example": version}},
            "node_modules/example": {
                "version": "1.0.0", "resolved": "https://registry.npmjs.org/example/-/example-1.0.0.tgz",
                "integrity": "sha512-YQ==", "dependencies": {"dependency": "^2.0.0"},
            },
            "node_modules/dependency": {
                "version": "2.1.0", "resolved": "https://registry.npmjs.org/dependency/-/dependency-2.1.0.tgz",
                "integrity": "sha512-Yg==",
            },
        }}
        command = ["/usr/local/bin/node", "/opt/tc-mcp/work/node_modules/example/server.js"]
    else:
        locked = [
            {"name": "example", "version": "1.0.0", "file": "example-1.0.0-py3-none-any.whl", "sha256": "a" * 64},
            {"name": "dependency", "version": "2.1.0", "file": "dependency-2.1.0-py3-none-any.whl", "sha256": "b" * 64},
        ]
        command = ["/usr/local/bin/python", "-I", "/opt/tc-mcp/launch.py"]
    runtime = {**RUNTIME, "command": command + package.arguments, "secret_env_names": package.secret_env_names}
    _complete_locked(builds, job, runtime, locked)
    builds.publish(builds.pending_publications()[0])
    asset = builds.store.list_assets(scope, "mcp")[0]
    return asset, job, runtime, locked


def _approved_template(builds, runtime, *, registry="npm", version="latest"):
    return builds.store.save_asset(ALICE, kind="stdio_template", visibility="shared", admin=True,
        name="Approved example", config={**runtime, "market_package": {
            "server_name": "Example", "registry_type": registry, "identifier": "example",
            "version": version, "metadata_digest": "c" * 64,
        }})


def test_two_subscribers_deduplicate_and_cancel_only_own_intent(builds):
    first = builds.submit(ALICE, request())
    assert builds.submit(ALICE, request())["id"] == first["id"]
    second = builds.submit(BOB, request())
    job = builds.claim()
    assert job is not None and builds.claim() is None
    builds.cancel(ALICE, first["id"])
    builds.heartbeat(job)
    complete(builds, job)
    for pending in builds.pending_publications():
        builds.publish(pending)
    assert builds.get(ALICE, first["id"])["state"] == "cancelled"
    assert builds.get(BOB, second["id"])["state"] == "installed"
    assert not builds.store.list_assets(ALICE)


def test_cancel_last_subscriber_fences_old_generation_even_after_retry(builds):
    intent = builds.submit(ALICE, request())
    old = builds.claim()
    builds.cancel(ALICE, intent["id"])
    builds.retry(ALICE, intent["id"])
    new = builds.claim()
    assert old["generation"] < new["generation"]
    with pytest.raises(BuildCancelled):
        builds.heartbeat(old)
    with pytest.raises(BuildCancelled):
        builds.finish(old, RUNTIME, {})
    builds.fail(old, "stale failure")
    builds.heartbeat(new)


def test_expired_worker_cannot_publish_and_is_reclaimed(builds):
    builds.submit(ALICE, request())
    old = builds.claim()
    with builds.store.connection(write=True) as connection:
        connection.execute(
            "UPDATE extension_package_builds SET lease_until=?", (time.time() - 1,)
        )
    with pytest.raises(BuildCancelled):
        builds.heartbeat(old)
    new = builds.claim()
    complete(builds, new)
    with pytest.raises(BuildCancelled):
        builds.finish(old, RUNTIME, {})


def test_atomic_publication_and_deleted_connection_never_resurrects(builds):
    intent = builds.submit(ALICE, request())
    complete(builds, builds.claim())
    pending = builds.pending_publications()[0]
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda _: builds.publish(pending), range(4)))
    assets = builds.store.list_assets(ALICE)
    assert len(assets) == 1
    builds.store.delete_asset(
        ALICE, assets[0]["id"], expected_version=assets[0]["version"]
    )
    builds.publish(pending)
    assert builds.get(ALICE, intent["id"])["state"] == "removed"
    assert builds.store.list_assets(ALICE) == []
    # Only an explicit new add may recreate a deleted connection, using cache.
    builds.retry(ALICE, intent["id"])
    builds.publish(builds.pending_publications()[0])
    assert len(builds.store.list_assets(ALICE)) == 1


def test_cancel_racing_publication_does_not_create_asset(builds):
    intent = builds.submit(ALICE, request())
    complete(builds, builds.claim())
    pending = builds.pending_publications()[0]
    builds.cancel(ALICE, intent["id"])
    builds.publish(pending)
    assert builds.store.list_assets(ALICE) == []


def test_scope_isolation_includes_issuer_and_tenant_and_artifact_entitlement(builds):
    intent = builds.submit(ALICE, request())
    complete(builds, builds.claim())
    builds.publish(builds.pending_publications()[0])
    asset = builds.store.list_assets(ALICE)[0]
    artifact = asset["config"]["build_artifact_id"]
    assert builds.runtime(ALICE, artifact) == RUNTIME
    for foreign in [
        BOB,
        AuthScope("other", "tenant", "alice"),
        AuthScope("issuer", "other", "alice"),
    ]:
        with pytest.raises(ExtensionNotFound):
            builds.get(foreign, intent["id"])
        with pytest.raises(ExtensionNotFound):
            builds.runtime(foreign, artifact)


def test_concurrent_submit_is_idempotent_and_has_two_global_slots(builds):
    with ThreadPoolExecutor(max_workers=8) as pool:
        ids = list(
            pool.map(
                lambda _: PackageBuilds(ExtensionStore(builds.store.path)).submit(
                    ALICE, request()
                )["id"],
                range(8),
            )
        )
    assert len(set(ids)) == 1
    builds.submit(
        ALICE,
        BuildRequest(
            name="two", package=PackageBuild(registry_type="npm", identifier="two")
        ),
    )
    builds.submit(
        ALICE,
        BuildRequest(
            name="three", package=PackageBuild(registry_type="npm", identifier="three")
        ),
    )
    with ThreadPoolExecutor(max_workers=3) as pool:
        claimed = list(pool.map(lambda _: builds.claim(), range(3)))
    assert sum(job is not None for job in claimed) == 2


def _independent_claim(path, ready, start, output):
    import os

    ready.put(os.getpid())
    assert start.wait(30)
    job = PackageBuilds(ExtensionStore(path)).claim()
    output.put((os.getpid(), job["id"] if job else None))


def test_independent_processes_share_global_build_admission(builds):
    for name in ("one", "two", "three"):
        builds.submit(
            ALICE,
            BuildRequest(
                name=name, package=PackageBuild(registry_type="npm", identifier=name)
            ),
        )
    context = multiprocessing.get_context("spawn")
    ready, output, start = context.Queue(), context.Queue(), context.Event()
    processes = [
        context.Process(
            target=_independent_claim, args=(builds.store.path, ready, start, output)
        )
        for _ in range(3)
    ]
    try:
        for process in processes:
            process.start()
        for _ in processes:
            ready.get(timeout=30)
        start.set()
        results = [output.get(timeout=30) for _ in processes]
    finally:
        for process in processes:
            process.join(timeout=10)
            if process.is_alive():
                process.terminate()
                process.join(timeout=5)
        ready.close()
        output.close()
    assert len({pid for pid, _job in results}) == 3
    assert len({job for _pid, job in results if job}) == 2
    assert sum(job is None for _pid, job in results) == 1


@pytest.mark.parametrize(
    "patch",
    [
        dict(identifier="https://evil/package"),
        dict(identifier="../foo"),
        dict(version="git+https://evil"),
        dict(entrypoint="/bin/sh"),
        dict(secret_env_names=["NODE_OPTIONS"]),
        dict(secret_env_names=["LD_PRELOAD"]),
        dict(arguments=["x\nvalue"]),
    ],
)
def test_build_input_rejects_execution_and_credential_bypass(patch):
    with pytest.raises(ValueError):
        PackageBuild.model_validate(
            {"registry_type": "npm", "identifier": "example", **patch}
        )


@pytest.mark.parametrize(
    "url",
    [
        "http://registry.npmjs.org/x.tgz",
        "https://127.0.0.1/x.tgz",
        "https://registry.npmjs.org.evil/x.tgz",
        "https://registry.npmjs.org:444/x.tgz",
        "https://registry.npmjs.org/x.tgz?token=secret",
        "https://user:secret@registry.npmjs.org/x.tgz",
    ],
)
def test_broker_rejects_noncanonical_download_origins(url):
    encoded = base64.urlsafe_b64encode(url.encode()).decode().rstrip("=")
    with pytest.raises((BuildFailure, ValueError)):
        upstream("npm", "/fetch/" + encoded)


def test_wheel_only_and_no_arbitrary_index_paths():
    for url in [
        "https://files.pythonhosted.org/packages/source.tar.gz",
        "https://pypi.org/admin/",
        "https://files.pythonhosted.org/not-packages/test.whl",
    ]:
        with pytest.raises(BuildFailure):
            upstream(
                "pypi",
                "/fetch/" + base64.urlsafe_b64encode(url.encode()).decode().rstrip("="),
            )


def test_npm_metadata_discards_git_and_rewrites_downloads():
    data = {
        "versions": {
            "1.0.0": {
                "dependencies": {"a": "^1.0.0"},
                "dist": {
                    "tarball": "https://registry.npmjs.org/example/-/example-1.0.0.tgz"
                },
            },
            "2.0.0": {
                "dependencies": {"a": "git+https://example/a"},
                "dist": {
                    "tarball": "https://registry.npmjs.org/example/-/example-2.0.0.tgz"
                },
            },
        },
        "dist-tags": {"latest": "1.0.0", "bad": "2.0.0"},
    }
    body, _ = rewrite_metadata(
        "npm", "https://registry.npmjs.org/example", json.dumps(data).encode()
    )
    value = json.loads(body)
    assert list(value["versions"]) == ["1.0.0"] and value["dist-tags"] == {
        "latest": "1.0.0"
    }
    assert value["versions"]["1.0.0"]["dist"]["tarball"].startswith(
        "http://127.0.0.1:8123/fetch/"
    )


def test_archive_traversal_symlink_and_bomb_rejected():
    for path, link, size in [
        ("../escape", False, 1),
        ("package/link", True, 0),
        ("package/huge", False, 193 * 1024 * 1024),
    ]:
        output = io.BytesIO()
        with tarfile.open(fileobj=output, mode="w:gz") as archive:
            entry = tarfile.TarInfo(path)
            entry.type = tarfile.SYMTYPE if link else tarfile.REGTYPE
            entry.size = size
            if size < 100:
                archive.addfile(entry, io.BytesIO(b"x" * size) if not link else None)
            else:
                # A header declaring excess is sufficient to prove rejection.
                archive.fileobj.write(entry.tobuf())
        with pytest.raises(BuildFailure):
            archive_size(output.getvalue(), "https://registry.npmjs.org/x.tgz")
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("safe", b"0" * 2 * 1024 * 1024)
    with pytest.raises(BuildFailure):
        archive_size(output.getvalue(), "https://files.pythonhosted.org/packages/a.whl")


def test_registry_never_imports_secret_values_or_runtime_switches():
    value = registry_package(
        {
            "registryType": "npm",
            "identifier": "example",
            "environmentVariables": [
                {
                    "name": "API_KEY",
                    "value": "publisher-secret",
                    "default": "other-secret",
                }
            ],
        }
    )
    assert value.secret_env_names == ["API_KEY"]
    assert "publisher-secret" not in json.dumps(
        value.model_dump()
    ) and "other-secret" not in json.dumps(value.model_dump())
    with pytest.raises(ValueError):
        registry_package(
            {
                "registryType": "npm",
                "identifier": "example",
                "runtimeArguments": [{"value": "--require=evil.js"}],
            }
        )
    with pytest.raises(ValueError):
        registry_package(
            {
                "registryType": "npm",
                "identifier": "example",
                "packageArguments": [{"value": "private-value", "isSecret": True}],
            }
        )


def test_runtime_config_cannot_mix_template_with_artifact():
    McpConfig(transport="stdio", build_artifact_id="a" * 64)
    with pytest.raises(ValueError):
        McpConfig(
            transport="stdio", build_artifact_id="a" * 64, stdio_template_id="template"
        )


def test_context_contains_only_trusted_helper_and_structured_spec(builds):
    builds.submit(ALICE, request())
    job = builds.claim()
    with tarfile.open(fileobj=io.BytesIO(context_archive(job))) as archive:
        names = archive.getnames()
        assert set(names) == {
            "tc-mcp",
            "tc-mcp/work",
            "tc-mcp/config.json",
            "tc-mcp/builder.cjs",
        }
        assert all(item.uid == 65534 for item in archive)
    assert len(fingerprint(job["profile"])) == 64


def test_collection_protects_referenced_images_and_fences_new_references(builds):
    from core.extensions.store import ExtensionConflict

    intent = builds.submit(ALICE, request())
    complete(builds, builds.claim())
    builds.publish(builds.pending_publications()[0])
    future = time.time() + 48 * 3600
    assert builds.reserve_collection(now=future) is None
    asset = builds.store.list_assets(ALICE)[0]
    artifact_id = asset["config"]["build_artifact_id"]
    builds.store.delete_asset(ALICE, asset["id"], expected_version=asset["version"])
    reserved = builds.reserve_collection(now=future)
    assert reserved is not None
    with pytest.raises(ExtensionConflict):
        builds.retry(ALICE, intent["id"])
    with pytest.raises(ExtensionNotFound):
        builds.runtime(ALICE, artifact_id)
    with pytest.raises(ExtensionNotFound):
        builds.store.save_asset(
            ALICE, kind="mcp", name="late ref", config=asset["config"]
        )
    builds.collected(reserved)
    assert builds.list(ALICE) == []


def test_collecting_image_cannot_gain_a_new_template_reference(builds):
    from core.extensions.store import ExtensionConflict

    intent = builds.submit(ALICE, request())
    complete(builds, builds.claim())
    builds.publish(builds.pending_publications()[0])
    asset = builds.store.get_asset(ALICE, builds.get(ALICE, intent["id"])["asset_id"])
    builds.store.delete_asset(ALICE, asset["id"], expected_version=asset["version"])
    reserved = builds.reserve_collection(now=time.time() + 48 * 3600)
    assert reserved is not None
    with pytest.raises(ExtensionConflict):
        builds.store.save_asset(ALICE, kind="stdio_template", visibility="shared", admin=True,
            name="Racing template", config=RUNTIME)


def test_template_runtime_recovery_deduplicates_and_updates_existing_connections(builds):
    from core.extensions.config import McpConfig

    _original, _source, original_runtime, locked = _locked_install(builds, registry="pypi")
    template = _approved_template(builds, original_runtime, registry="pypi")
    config = McpConfig(
        transport="stdio",
        stdio_template_id=template["id"],
        stdio_template_version=template["version"],
    ).model_dump()
    alice = builds.store.save_asset(ALICE, kind="mcp", name="Alice time", config=config)
    bob = builds.store.save_asset(BOB, kind="mcp", name="Bob time", config={
        **config,
        "stdio_template_version": template["version"],
    })

    first = builds.request_template_recovery(ALICE, template["id"])
    second = builds.request_template_recovery(BOB, template["id"])
    assert first["state"] == second["state"] == "queued"
    assert first["id"] != second["id"]

    job = builds.claim()
    assert job is not None
    assert job["locked"] == locked
    runtime = {**original_runtime, "image": "sha256:" + "d" * 64}
    _complete_locked(builds, job, runtime, locked)
    pending = builds.pending_publications()
    assert len(pending) == 2
    for item in pending:
        builds.publish(item)

    updated_template = builds.store.get_asset(ALICE, template["id"])
    assert updated_template["version"] == template["version"] + 1
    assert updated_template["config"]["image"] == runtime["image"]
    assert updated_template["config"]["command"] == runtime["command"]
    assert updated_template["config"]["market_package"] == template["config"]["market_package"]
    for scope, asset_id in ((ALICE, alice["id"]), (BOB, bob["id"])):
        updated = builds.store.get_asset(scope, asset_id)
        assert updated["version"] == 2
        assert updated["config"]["stdio_template_version"] == updated_template["version"]
    assert builds.get(ALICE, first["id"])["state"] == "repaired"
    assert builds.get(BOB, second["id"])["state"] == "repaired"


@pytest.mark.parametrize("registry", ["npm", "pypi"])
def test_artifact_recovery_keeps_original_profile_lock_credentials_policies_and_binding(builds, monkeypatch, registry):
    from core.extensions.mcp_runtime import definition_digest
    from core.extensions.secrets import SecretVault

    asset, source, runtime, locked = _locked_install(builds, registry=registry)
    vault = SecretVault(builds.store, key=b"k" * 32)
    personal_value = "review-fixture-value"
    asset = vault.put(ALICE, asset["id"], {"env.API_KEY": personal_value}, expected_version=asset["version"])
    tool = {"name": "write", "inputSchema": {"type": "object"}, "description": "Write fixture"}
    builds.store.save_catalog(ALICE, asset["id"], {"tools": [tool]}, version=asset["version"], credential_version=asset["credential_version"])
    policy = {"schema_digest": definition_digest(tool), "enabled": True, "require_approval": True, "risk": "write"}
    builds.store.set_tool_policies(ALICE, asset["id"], {"write": policy}, bot_id="bot-one")
    before_policy = builds.store.tool_policies(ALICE, asset["id"])
    before_bindings = [item["id"] for item in builds.store.list_bindings(ALICE, "bot-one")]
    with builds.store.connection() as connection:
        before_binding_rows = [tuple(row) for row in connection.execute("SELECT * FROM extension_bindings WHERE asset_id=?", (asset["id"],))]
    before_usage = builds.store.storage_usage(ALICE)["personal"]

    monkeypatch.setenv("TC_STUDIO_MCP_BUILD_" + registry.upper() + "_IMAGE", "sha256:" + "f" * 64)
    monkeypatch.setenv("TC_STUDIO_MCP_BUILD_PLATFORM", "linux/amd64" if source["profile"]["platform"] == "linux/arm64" else "linux/arm64")
    intent = builds.request_artifact_recovery(ALICE, asset["id"], asset["config"]["build_artifact_id"])
    assert intent["kind"] == "artifact_repair" and intent["target_asset_id"] == asset["id"]
    job = builds.claim()
    assert job["spec"] == source["spec"] and job["spec"]["version"] == "latest"
    assert job["profile"] == source["profile"] and job["locked"] == locked
    with tarfile.open(fileobj=io.BytesIO(context_archive(job))) as archive:
        config = json.load(archive.extractfile("tc-mcp/config.json"))
    assert config["locked"] == locked and config["arguments"] == ["--timezone", "UTC"]
    assert personal_value not in json.dumps(config)
    _complete_locked(builds, job, {**runtime, "image": "sha256:" + "d" * 64}, locked)
    pending = builds.pending_publications()[0]
    builds.publish(pending)
    builds.publish(pending)
    updated = builds.store.get_asset(ALICE, asset["id"])
    assert updated["version"] == asset["version"] + 1
    assert updated["credential_version"] == asset["credential_version"]
    assert updated["config"] == {**asset["config"], "build_artifact_id": pending["artifact_id"]}
    assert len(builds.store.list_assets(ALICE, "mcp")) == 1
    assert vault.get(ALICE, asset["id"], "env.API_KEY") == personal_value
    assert builds.store.tool_policies(ALICE, asset["id"]) == before_policy
    assert [item["id"] for item in builds.store.list_bindings(ALICE, "bot-one")] == before_bindings
    with builds.store.connection() as connection:
        assert [tuple(row) for row in connection.execute("SELECT * FROM extension_bindings WHERE asset_id=?", (asset["id"],))] == before_binding_rows
    assert builds.store.get_catalog(ALICE, asset["id"])["stale"]
    assert builds.store.storage_usage(ALICE)["personal"]["assets"] == before_usage["assets"]
    assert builds.get(ALICE, intent["id"])["state"] == "repaired"
    with pytest.raises(ExtensionNotFound):
        builds.runtime(BOB, pending["artifact_id"])


def test_repeated_artifact_loss_uses_current_connection_and_original_lock(builds):
    asset, _source, runtime, locked = _locked_install(builds)
    previous_ids = set()
    for image in ("b", "c"):
        artifact = asset["config"]["build_artifact_id"]
        intent = builds.request_artifact_recovery(ALICE, asset["id"], artifact)
        assert intent["id"] not in previous_ids
        previous_ids.add(intent["id"])
        assert builds.request_artifact_recovery(ALICE, asset["id"], artifact)["id"] == intent["id"]
        job = builds.claim()
        assert job is not None and job["locked"] == locked
        _complete_locked(builds, job, {**runtime, "image": "sha256:" + image * 64}, locked)
        builds.publish(builds.pending_publications()[0])
        updated = builds.store.get_asset(ALICE, asset["id"])
        assert updated["version"] == asset["version"] + 1
        asset = updated
    assert len(builds.store.list_assets(ALICE, "mcp")) == 1


def test_marketplace_still_recognizes_repaired_connection_after_original_cache_expires(builds):
    asset, source, runtime, locked = _locked_install(builds)
    builds.request_artifact_recovery(ALICE, asset["id"], asset["config"]["build_artifact_id"])
    job = builds.claim()
    _complete_locked(builds, job, {**runtime, "image": "sha256:" + "d" * 64}, locked)
    builds.publish(builds.pending_publications()[0])
    reserved = builds.reserve_collection(now=time.time() + 48 * 3600)
    assert reserved["id"] == source["id"]
    builds.collected(reserved)
    found = builds.lookup(ALICE, source["spec"])
    assert found["state"] == "installed" and found["asset_id"] == asset["id"]
    assert builds.lookup(BOB, source["spec"]) is None


@pytest.mark.parametrize("kind", ["artifact", "template"])
def test_recovery_cancel_retry_fences_worker_and_stale_publication(builds, kind):
    asset, _source, runtime, locked = _locked_install(builds)
    if kind == "template":
        asset = _approved_template(builds, runtime)
        recover = lambda: builds.request_template_recovery(ALICE, asset["id"])
    else:
        recover = lambda: builds.request_artifact_recovery(ALICE, asset["id"], asset["config"]["build_artifact_id"])
    intent = recover()
    old = builds.claim()
    builds.cancel(ALICE, intent["id"])
    builds.retry(ALICE, intent["id"])
    job = builds.claim()
    assert job["generation"] > old["generation"] and job["locked"] == locked
    with pytest.raises(BuildCancelled):
        _complete_locked(builds, old, runtime, locked)
    restored = {**runtime, "image": "sha256:" + "d" * 64}
    _complete_locked(builds, job, restored, locked)
    stale = builds.pending_publications()[0]
    builds.cancel(ALICE, intent["id"])
    builds.publish(stale)
    assert builds.store.get_asset(ALICE, asset["id"])["version"] == asset["version"]
    builds.retry(ALICE, intent["id"])
    new = builds.claim()
    assert new is not None and new["locked"] == locked
    _complete_locked(builds, new, restored, locked)
    latest = builds.pending_publications()[0]
    assert latest["artifact_id"] != stale["artifact_id"]
    builds.publish(stale)
    assert builds.store.get_asset(ALICE, asset["id"])["version"] == asset["version"]
    builds.publish(latest)
    assert builds.get(ALICE, intent["id"])["state"] == "repaired"


def test_recovery_after_failed_publication_rebuilds_successful_cache(builds):
    asset, _source, runtime, locked = _locked_install(builds)
    intent = builds.request_artifact_recovery(ALICE, asset["id"], asset["config"]["build_artifact_id"])
    job = builds.claim()
    _complete_locked(builds, job, runtime, locked)
    builds.publication_failed(intent["id"], "fixture publication failed; cached image is now missing")
    assert builds.request_artifact_recovery(ALICE, asset["id"], asset["config"]["build_artifact_id"])["id"] == intent["id"]
    retried = builds.claim()
    assert retried is not None and retried["generation"] > job["generation"]
    assert retried["locked"] == locked


@pytest.mark.parametrize("change", ["edit", "disable", "delete"])
def test_artifact_recovery_never_overwrites_a_changed_or_deleted_connection(builds, change):
    from core.extensions.store import ExtensionConflict

    asset, _source, runtime, locked = _locked_install(builds)
    builds.request_artifact_recovery(ALICE, asset["id"], asset["config"]["build_artifact_id"])
    job = builds.claim()
    _complete_locked(builds, job, {**runtime, "image": "sha256:" + "d" * 64}, locked)
    pending = builds.pending_publications()[0]
    if change == "delete":
        builds.store.delete_asset(ALICE, asset["id"], expected_version=asset["version"])
    else:
        builds.store.save_asset(ALICE, kind="mcp", name="Edited", config=asset["config"],
            asset_id=asset["id"], expected_version=asset["version"], enabled=change != "disable")
    with pytest.raises((ExtensionConflict, ExtensionNotFound)):
        builds.publish(pending)
    assert all(item["config"]["build_artifact_id"] != pending["artifact_id"] for item in builds.store.list_assets(ALICE, "mcp"))


@pytest.mark.parametrize("foreign", [BOB, AuthScope("other", "tenant", "alice"), AuthScope("issuer", "other", "alice")])
def test_artifact_recovery_rejects_foreign_connections(builds, foreign):
    asset, _source, _runtime, _locked = _locked_install(builds)
    with pytest.raises(ExtensionNotFound):
        builds.request_artifact_recovery(foreign, asset["id"], asset["config"]["build_artifact_id"])


@pytest.mark.parametrize("missing", ["resolution", "manifest-lock", "dependency-hash"])
def test_artifact_recovery_does_not_fall_back_to_latest_when_original_lock_is_unusable(builds, missing):
    asset, source, _runtime, _locked = _locked_install(builds)
    with builds.store.connection(write=True) as connection:
        if missing == "resolution":
            connection.execute("DELETE FROM extension_build_resolutions WHERE build_id=?", (source["id"],))
        elif missing == "manifest-lock":
            connection.execute("UPDATE extension_build_artifacts SET manifest_json=json_remove(manifest_json,'$.lock')")
        else:
            connection.execute("UPDATE extension_build_resolutions SET lock_json=json_remove(lock_json,'$.packages.\"node_modules/dependency\".integrity')")
    assert builds.request_artifact_recovery(ALICE, asset["id"], asset["config"]["build_artifact_id"]) is None
    assert builds.claim() is None


@pytest.mark.parametrize("version", ["latest", "^1.0.0", "1.0.0"])
def test_market_reference_without_original_build_never_guesses_template_command(builds, version):
    template = _approved_template(builds, {**RUNTIME, "command": ["/app/custom-server", "--required-flag"]}, version=version)
    assert builds.request_template_recovery(ALICE, template["id"]) is None
    assert builds.claim() is None
    assert builds.store.get_asset(ALICE, template["id"])["config"] == template["config"]


def test_template_recovery_rejects_a_customized_command_even_with_known_image(builds):
    _asset, _source, runtime, _locked = _locked_install(builds)
    template = _approved_template(builds, {**runtime, "command": runtime["command"] + ["--administrator-setting"]})
    assert builds.request_template_recovery(ALICE, template["id"]) is None
    assert builds.claim() is None


def test_active_template_image_protects_repair_provenance_from_cache_collection(builds):
    asset, _source, runtime, locked = _locked_install(builds)
    template = _approved_template(builds, runtime)
    builds.request_template_recovery(ALICE, template["id"])
    job = builds.claim()
    _complete_locked(builds, job, {**runtime, "image": "sha256:" + "d" * 64}, locked)
    builds.publish(builds.pending_publications()[0])
    builds.store.delete_asset(ALICE, asset["id"], expected_version=asset["version"])
    reserved = builds.reserve_collection(now=time.time() + 48 * 3600)
    assert reserved["id"] != job["id"]
    builds.collected(reserved)
    assert builds.reserve_collection(now=time.time() + 48 * 3600) is None


def test_recovery_respects_personal_record_quota_without_changing_connection(builds):
    from dataclasses import replace
    from core.extensions.quotas import ExtensionQuotaExceeded

    asset, _source, _runtime, _locked = _locked_install(builds)
    usage = builds.store.storage_usage(ALICE)["personal"]
    builds.store.quota_policy = replace(builds.store.quota_policy, personal_records=usage["records"])
    with pytest.raises(ExtensionQuotaExceeded):
        builds.request_artifact_recovery(ALICE, asset["id"], asset["config"]["build_artifact_id"])
    assert builds.store.get_asset(ALICE, asset["id"]) == asset
    assert builds.claim() is None


def test_cache_expanded_byte_quota_prevents_publication_atomically(builds, monkeypatch):
    monkeypatch.setenv("TC_STUDIO_MCP_BUILD_CACHE_BYTES", str(256 * 1024**2))
    intent = builds.submit(ALICE, request())
    job = builds.claim()
    builds.heartbeat(job, "packaging")
    with pytest.raises(ValueError, match="缓存容量已满"):
        builds.finish(job, RUNTIME, {"expanded_bytes": 257 * 1024**2})
    assert builds.get(ALICE, intent["id"])["state"] == "packaging"
    assert builds.pending_publications() == []


def test_install_retry_retains_first_resolution_and_rejects_changed_lock(builds):
    intent = builds.submit(ALICE, request())
    old = builds.claim()
    locked = {"packages": {"node_modules/example": {"version": "1.0.0"}}}
    builds.save_resolution(old, locked)
    builds.fail(old, "interrupted after resolution")
    builds.retry(ALICE, intent["id"])
    current = builds.claim()
    assert current["locked"] == locked
    with pytest.raises(BuildCancelled):
        builds.save_resolution(old, locked)
    with pytest.raises(ValueError, match="依赖锁"):
        builds.save_resolution(
            current, {"packages": {"node_modules/example": {"version": "2.0.0"}}}
        )
    builds.heartbeat(current, "packaging")
    with pytest.raises(ValueError, match="固定的依赖锁"):
        builds.finish(current, RUNTIME, {"lock": {}})
    builds.finish(current, RUNTIME, {"lock": locked})


def test_valid_archive_is_not_misreported_as_traversal_or_bomb():
    data = b"ordinary MCP source\n" * 20
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w:gz") as archive:
        entry = tarfile.TarInfo("package/dist/server.js")
        entry.size = len(data)
        archive.addfile(entry, io.BytesIO(data))
    assert archive_size(
        output.getvalue(), "https://registry.npmjs.org/example.tgz"
    ) == len(data)
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("example/__init__.py", data)
    assert archive_size(
        output.getvalue(), "https://files.pythonhosted.org/packages/example.whl"
    ) == len(data)


@pytest.mark.parametrize(
    "package",
    [
        {
            "resolved": "https://internal.example/package.tgz",
            "integrity": "sha512-YQ==",
        },
        {"resolved": "file:/etc/passwd", "integrity": "sha512-YQ=="},
        {"resolved": "https://registry.npmjs.org/example.tgz"},
        {
            "resolved": "https://registry.npmjs.org/example.tgz",
            "integrity": "sha1-YQ==",
        },
        {"link": True},
    ],
)
def test_npm_lock_rejects_unapproved_sources_and_unverified_or_linked_packages(package):
    with pytest.raises(BuildFailure, match="依赖锁"):
        validate_lock(
            "npm", {"lockfileVersion": 3, "packages": {"node_modules/example": package}}
        )


def test_dependency_locks_accept_fixed_hashes_and_reject_paths_or_requirement_injection():
    node = {
        "resolved": "https://registry.npmjs.org/example/-/example-1.0.0.tgz",
        "integrity": "sha512-YQ==",
    }
    validate_lock(
        "npm", {"lockfileVersion": 3, "packages": {"node_modules/example": node}}
    )
    with pytest.raises(BuildFailure, match="依赖锁"):
        validate_lock(
            "npm", {"lockfileVersion": 3, "packages": {"node_modules/../../etc": node}}
        )
    wheel = {
        "name": "example",
        "version": "1.0.0",
        "file": "example-1.0.0-py3-none-any.whl",
        "sha256": "a" * 64,
    }
    validate_lock("pypi", [wheel])
    for changed in [
        {"sha256": ""},
        {"version": "1.0.0\n--index-url=https://internal.example"},
        {"file": "../example.whl"},
    ]:
        with pytest.raises(BuildFailure, match="依赖锁"):
            validate_lock("pypi", [{**wheel, **changed}])
