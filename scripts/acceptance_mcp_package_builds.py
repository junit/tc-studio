"""Real package/Docker acceptance, with temporary SQLite and no developer data.

Run through run_isolated_checks.py. --approve-test-proxy-dns approves only the
three official package origins in this temporary test, for trusted Fake-IP DNS.
"""

import argparse
import asyncio
import base64
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import tarfile
import time
from unittest.mock import patch
import uuid

import anyio

from core.extensions.build_specs import BuildRequest, PackageBuild
from core.extensions.builds import PackageBuilds
from core.extensions.build_worker import run_build, publish_ready
from core.extensions.build_recipes import (
    BuildFailure,
    DownloadBroker,
    archive_size,
    rewrite_metadata,
    upstream,
)
from core.extensions.bundles import BundleStore
from core.extensions.build_maintenance import collect_build_cache
from core.extensions.service import ExtensionService
from core.extensions.stdio import reap_expired_containers
from core.extensions.store import ExtensionStore
from core.network_settings import network_context
from core.runtime_context import AuthScope


async def verify_install_script_is_disabled(store, builds, scope):
    package = {
        "name": "tc-studio-script-canary",
        "version": "1.0.0",
        "bin": {"tc-studio-script-canary": "index.js"},
        "scripts": {
            "postinstall": "/usr/local/bin/node -e \"require('fs').writeFileSync('/opt/tc-mcp/work/install-script-ran','bad')\""
        },
    }
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w:gz") as archive:
        for name, body in [
            ("package/package.json", json.dumps(package).encode()),
            ("package/index.js", b'console.log("fixture");'),
        ]:
            info = tarfile.TarInfo(name)
            info.size, info.mode = len(body), 0o644
            archive.addfile(info, io.BytesIO(body))
    archive_body = output.getvalue()
    url = "https://registry.npmjs.org/tc-studio-script-canary/-/tc-studio-script-canary-1.0.0.tgz"
    metadata = {
        "versions": {
            "1.0.0": {
                **package,
                "hasInstallScript": True,
                "dist": {
                    "tarball": url,
                    "integrity": "sha512-"
                    + base64.b64encode(hashlib.sha512(archive_body).digest()).decode(),
                },
            }
        },
        "dist-tags": {"latest": "1.0.0"},
    }

    async def controlled_fetch(broker, path):
        target = upstream("npm", path)
        if target == url:
            broker.expanded += archive_size(archive_body, url)
            broker.materials[url] = {
                "url": url,
                "sha256": hashlib.sha256(archive_body).hexdigest(),
                "bytes": len(archive_body),
            }
            return 200, archive_body, "application/octet-stream"
        body, content_type = rewrite_metadata(
            "npm", target, json.dumps(metadata).encode()
        )
        return 200, body, content_type

    intent = builds.submit(
        scope,
        BuildRequest(
            name="install-script-canary",
            package=PackageBuild(
                registry_type="npm", identifier=package["name"], version="1.0.0"
            ),
        ),
    )
    job = builds.claim()
    os.environ["TC_STUDIO_BUILD_CANARY"] = "isolated-test-value"
    try:
        with patch.object(DownloadBroker, "fetch", controlled_fetch):
            await run_build(builds, job)
        await publish_ready(builds)
        completed = builds.get(scope, intent["id"])
        assert completed["state"] == "installed", completed
        asset = store.get_asset(scope, completed["asset_id"])
        runtime = builds.runtime(scope, asset["config"]["build_artifact_id"])
        probe = "console.log(JSON.stringify({script_ran:require('fs').existsSync('/opt/tc-mcp/work/install-script-ran'),host_secret_present:!!process.env.TC_STUDIO_BUILD_CANARY,uid:process.getuid()}))"
        value = json.loads(
            subprocess.check_output(
                [
                    "docker",
                    "run",
                    "--rm",
                    "--network=none",
                    "--read-only",
                    "--memory=128m",
                    "--cap-drop=ALL",
                    "--entrypoint",
                    "/usr/local/bin/node",
                    runtime["image"],
                    "-e",
                    probe,
                ],
                text=True,
            )
        )
        assert value == {
            "script_ran": False,
            "host_secret_present": False,
            "uid": 65534,
        }, value
        print(
            json.dumps(
                {
                    "install_script_disabled": True,
                    "host_secret_absent": True,
                    "build_uid": value["uid"],
                }
            ),
            flush=True,
        )
        return asset
    finally:
        os.environ.pop("TC_STUDIO_BUILD_CANARY", None)


async def verify_orphan_and_cache_collection(store, builds, scope, asset):
    instance = hashlib.sha256(os.path.realpath(store.path).encode()).hexdigest()
    runtime = builds.runtime(scope, asset["config"]["build_artifact_id"])
    pending = builds.submit(
        scope,
        BuildRequest(
            name="orphan-probe",
            package=PackageBuild(
                registry_type="npm",
                identifier="tc-studio-orphan-probe",
                version="1.0.0",
            ),
        ),
    )
    job = builds.claim()
    names = [
        "tc-studio-build-" + job["id"][:16] + "-" + uuid.uuid4().hex for _ in range(3)
    ]
    try:
        for index, name in enumerate(names):
            await anyio.run_process(
                [
                    "docker",
                    "run",
                    "-d",
                    "--name",
                    name,
                    "--network=none",
                    "--read-only",
                    "--memory=64m",
                    "--pids-limit=16",
                    "--cpus=0.1",
                    "--cap-drop=ALL",
                    "--security-opt=no-new-privileges",
                    "--label",
                    "tc-studio.extension=build",
                    "--label",
                    "tc-studio.instance="
                    + (instance if index < 2 else "other-test-database"),
                    "--label",
                    "tc-studio.build-id=" + job["id"],
                    "--label",
                    "tc-studio.build-lease="
                    + (job["lease_id"] if index == 1 else "stale"),
                    "--label",
                    "tc-studio.build-generation=" + str(job["generation"]),
                    "--label",
                    "tc-studio.expires-at=" + str(time.time() + 60),
                    "--entrypoint",
                    "/bin/sh",
                    runtime["image"],
                    "-c",
                    "while :; do sleep 1; done",
                ]
            )
        builds.heartbeat(job)
        assert await reap_expired_containers(store) == 1
        for index, name in enumerate(names):
            inspected = await anyio.run_process(
                ["docker", "inspect", name], check=False
            )
            assert (inspected.returncode == 0) == (index != 0)
        builds.cancel(scope, pending["id"])
        assert await reap_expired_containers(store) == 1
        foreign = await anyio.run_process(["docker", "inspect", names[2]], check=False)
        assert foreign.returncode == 0
    finally:
        await anyio.run_process(["docker", "rm", "-f", *names], check=False)
    artifact_id = asset["config"]["build_artifact_id"]
    with store.connection(write=True) as connection:
        row = connection.execute(
            "SELECT build_id,manifest_json FROM extension_build_artifacts WHERE id=?",
            (artifact_id,),
        ).fetchone()
        build_id, manifest = row[0], json.loads(row[1])
        connection.execute(
            "UPDATE extension_package_builds SET updated_at=? WHERE id=?",
            (time.time() - 25 * 3600, build_id),
        )
    assert (
        await collect_build_cache(store) == 0
    )  # A live personal reference protects it.
    store.delete_asset(scope, asset["id"], expected_version=asset["version"])
    assert await collect_build_cache(store) == 1
    inspected = await anyio.run_process(
        ["docker", "image", "inspect", manifest["image_tag"]], check=False
    )
    assert inspected.returncode != 0
    with store.connection() as connection:
        assert (
            connection.execute(
                "SELECT 1 FROM extension_build_resolutions WHERE build_id=?",
                (build_id,),
            ).fetchone()
            is None
        )
    print(
        json.dumps(
            {
                "stale_lease_container_reaped": True,
                "live_and_foreign_containers_protected": True,
                "referenced_cache_protected": True,
                "unreferenced_cache_tag_collected": True,
            }
        ),
        flush=True,
    )


async def main(args):
    os.environ["TC_STUDIO_EXTENSION_DOCKER_ENABLED"] = "true"
    if args.approve_test_proxy_dns:
        os.environ["TC_STUDIO_EXTENSION_PRIVATE_ORIGINS"] = (
            "https://registry.npmjs.org,https://pypi.org,https://files.pythonhosted.org"
        )
    with tempfile.TemporaryDirectory(
        prefix="tc-studio-package-acceptance-"
    ) as directory:
        store = ExtensionStore(str(Path(directory) / "facts.db"))
        builds = PackageBuilds(store)
        scope = AuthScope("package-acceptance", "temporary", "tester")
        service = ExtensionService(store, BundleStore(Path(directory) / "blobs"))
        packages = [
            ("npm", "@modelcontextprotocol/server-memory"),
            ("npm", "@modelcontextprotocol/server-everything"),
            ("pypi", "mcp-server-time"),
            ("pypi", "mcp-server-fetch"),
        ]
        if args.package:
            packages = [(args.registry, args.package)]
        images, report, retried_registries = [], [], set()
        try:
            for registry, package in packages:
                with network_context(scope, store.path):
                    request = BuildRequest(
                        name=package[:128],
                        package=PackageBuild(
                            registry_type=registry, identifier=package
                        ),
                    )
                    intent = builds.submit(scope, request)
                    job = builds.claim()
                    job["diagnostic_sink"] = lambda value: print(
                        json.dumps({"package_diagnostic": value}), flush=True
                    )
                    # Interrupt after persisting the first dependency lock, then
                    # use the real resolver/installer again. A retry must install
                    # those exact hashes, even when the requested version is latest.
                    retried = registry not in retried_registries
                    if retried:
                        save_resolution = builds.save_resolution
                        first_lock = None

                        def interrupt_after_resolution(current, locked):
                            nonlocal first_lock
                            save_resolution(current, locked)
                            first_lock = locked
                            raise BuildFailure("isolated interruption after resolution")

                        with patch.object(
                            builds, "save_resolution", interrupt_after_resolution
                        ):
                            await run_build(builds, job)
                        assert builds.get(scope, intent["id"])["state"] == "failed"
                        assert first_lock is not None
                        builds.retry(scope, intent["id"])
                        job = builds.claim()
                        assert job["locked"] == first_lock
                        retried_registries.add(registry)
                    await run_build(builds, job)
                    await publish_ready(builds)
                    completed = builds.get(scope, intent["id"])
                    if completed["state"] != "installed":
                        raise AssertionError(completed)
                    asset = store.get_asset(scope, completed["asset_id"])
                    runtime = builds.runtime(
                        scope, asset["config"]["build_artifact_id"]
                    )
                    if retried:
                        with store.connection() as connection:
                            stored = connection.execute(
                                "SELECT manifest_json FROM extension_build_artifacts WHERE id=?",
                                (asset["config"]["build_artifact_id"],),
                            ).fetchone()
                        assert json.loads(stored[0])["lock"] == first_lock
                    images.append(runtime["image"])
                    try:
                        catalog = await service.mcp.discover(scope, asset["id"])
                    except Exception:
                        # This isolated probe has no credentials. Capture process
                        # diagnostics here, never in the production build API.
                        diagnostic = subprocess.run(
                            [
                                "docker",
                                "run",
                                "--rm",
                                "--network=none",
                                "--read-only",
                                "--user=65534:65534",
                                "--tmpfs",
                                "/tmp:rw,size=64m",
                                runtime["image"],
                                *runtime["command"],
                            ],
                            input='{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26","capabilities":{},"clientInfo":{"name":"probe","version":"1"}}}\n',
                            text=True,
                            capture_output=True,
                            timeout=15,
                        )
                        print(
                            json.dumps(
                                {
                                    "runtime_exit": diagnostic.returncode,
                                    "diagnostic": diagnostic.stderr[-4000:],
                                    "response": diagnostic.stdout[-1000:],
                                }
                            ),
                            flush=True,
                        )
                        raise
                    assert len(catalog["tools"]) > 0
                    # Cached add for another user reuses the same artifact, but
                    # still creates a distinct personal connection with no grants.
                    other = AuthScope(scope.issuer, scope.tenant_id, "other")
                    second = builds.submit(other, request)
                    assert builds.claim() is None
                    await publish_ready(builds)
                    cached = builds.get(other, second["id"])
                    assert (
                        cached["state"] == "installed"
                        and cached["asset_id"] != asset["id"]
                    )
                    assert (
                        store.tool_policy(
                            other, cached["asset_id"], catalog["tools"][0]["name"]
                        )
                        is None
                    )
                    result = {
                        "registry": registry,
                        "package": package,
                        "tools": len(catalog["tools"]),
                        "image": runtime["image"],
                        "cache_reused": True,
                        "retry_preserved_dependency_lock": retried,
                    }
                    report.append(result)
                    print(json.dumps(result), flush=True)
            with network_context(scope, store.path):
                canary = await verify_install_script_is_disabled(store, builds, scope)
                await verify_orphan_and_cache_collection(store, builds, scope, canary)
            # Cancel a real, running build with a distinct runtime argument spec.
            # No package code is run; the broker/container must still be killed.
            with network_context(scope, store.path):
                cancellation = builds.submit(
                    scope,
                    BuildRequest(
                        name="cancel-probe",
                        package=PackageBuild(
                            registry_type="npm",
                            identifier=packages[0][1]
                            if packages[0][0] == "npm"
                            else "@modelcontextprotocol/server-memory",
                            arguments=["--cancel-probe"],
                        ),
                    ),
                )
                job = builds.claim()
                async with anyio.create_task_group() as tasks:
                    tasks.start_soon(run_build, builds, job)
                    with anyio.fail_after(45):
                        while True:
                            running = await anyio.run_process(
                                [
                                    "docker",
                                    "ps",
                                    "--filter",
                                    "label=tc-studio.build-id=" + job["id"],
                                    "--format",
                                    "{{.Names}}",
                                ]
                            )
                            if running.stdout.strip():
                                break
                            await anyio.sleep(0.2)
                    name = running.stdout.decode().strip().splitlines()[0]
                    inspected = json.loads(
                        subprocess.check_output(["docker", "inspect", name], text=True)
                    )[0]
                    limits = inspected["HostConfig"]
                    assert (
                        limits["NetworkMode"] == "none"
                        and limits["Memory"] == 768 * 1024 * 1024
                    )
                    assert (
                        limits["PidsLimit"] == 64
                        and limits["NanoCpus"] == 1_000_000_000
                    )
                    assert (
                        not limits["Binds"]
                        and inspected["Config"]["User"] == "65534:65534"
                    )
                    assert limits["CapDrop"] == ["ALL"]
                    builds.cancel(scope, cancellation["id"])
                assert builds.get(scope, cancellation["id"])["state"] == "cancelled"
                remaining = await anyio.run_process(
                    [
                        "docker",
                        "ps",
                        "-a",
                        "--filter",
                        "label=tc-studio.build-id=" + job["id"],
                        "--format",
                        "{{.Names}}",
                    ]
                )
                assert not remaining.stdout.strip()
                print(
                    json.dumps(
                        {
                            "real_running_build_cancelled": True,
                            "container_removed": True,
                            "networkless_nonroot_limits_verified": True,
                        }
                    ),
                    flush=True,
                )
            instance = hashlib.sha256(os.path.realpath(store.path).encode()).hexdigest()
            containers = subprocess.check_output(
                [
                    "docker",
                    "ps",
                    "-a",
                    "--filter",
                    "label=tc-studio.instance=" + instance,
                    "--format",
                    "{{.Names}}",
                ],
                text=True,
            ).splitlines()
            assert not containers, containers
            print(
                json.dumps({"passed": len(report), "orphan_containers": 0}), flush=True
            )
        finally:
            # Test-created tags only; never prune images belonging to the app.
            instance = hashlib.sha256(os.path.realpath(store.path).encode()).hexdigest()
            tags = subprocess.check_output(
                ["docker", "image", "ls", "--format", "{{.Repository}}:{{.Tag}}"],
                text=True,
            ).splitlines()
            for tag in tags:
                if tag.startswith("tc-studio-mcp-build-" + instance[:12] + ":"):
                    subprocess.run(
                        ["docker", "image", "rm", tag],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--approve-test-proxy-dns", action="store_true")
    parser.add_argument("--registry", choices=["npm", "pypi"], default="npm")
    parser.add_argument("--package")
    asyncio.run(main(parser.parse_args()))
