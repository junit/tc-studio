"""Exercise lost-image recovery with real Docker on isolated, disposable data.

Run through scripts/run_isolated_checks.py. Only image tags and containers from
this temporary database instance may be removed. No application data is read.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import traceback
from unittest.mock import patch

import anyio

from core.extensions.build_specs import BuildRequest, PackageBuild
from core.extensions.builds import PackageBuilds
from core.extensions.build_worker import publish_ready, run_build
from core.extensions import build_worker
from core.extensions.bundles import BundleStore
from core.extensions.mcp_runtime import definition_digest
from core.extensions.secrets import SecretVault
from core.extensions.service import ExtensionService
from core.extensions.stdio import StdioUnavailable
from core.extensions.store import ExtensionStore
from core.network_settings import network_context
from core.runtime_context import AuthScope


def docker(*arguments, check=True):
    return subprocess.run(["docker", *arguments], capture_output=True, text=True, check=check, timeout=30)


async def run_probe_build(builds, job):
    original = build_worker.build_package

    async def diagnose(*arguments):
        try:
            return await original(*arguments)
        except Exception:
            # This process contains disposable fixtures only. Production build
            # errors remain redacted by run_build's normal API path.
            traceback.print_exc()
            raise

    job["diagnostic_sink"] = lambda value: print(json.dumps({"package_diagnostic": value}), flush=True)
    with patch.object(build_worker, "build_package", diagnose):
        await run_build(builds, job)


async def main(args):
    root = Path(__file__).resolve().parents[1]
    if not root.name.startswith("tc-studio-checks-"):
        raise RuntimeError("Run through the isolated source-copy runner")
    os.environ["TC_STUDIO_EXTENSION_DOCKER_ENABLED"] = "true"
    if args.approve_test_proxy_dns:
        os.environ["TC_STUDIO_EXTENSION_PRIVATE_ORIGINS"] = "https://pypi.org,https://files.pythonhosted.org"
    with tempfile.TemporaryDirectory(prefix="tc-studio-recovery-acceptance-") as directory:
        store = ExtensionStore(str(Path(directory) / "facts.db"))
        vault = SecretVault(store, key=b"r" * 32)
        service = ExtensionService(store, BundleStore(Path(directory) / "blobs"), vault)
        builds = PackageBuilds(store)
        scope = AuthScope("recovery-acceptance", "temporary", "tester")
        instance = hashlib.sha256(os.path.realpath(store.path).encode()).hexdigest()
        prefix = "tc-studio-mcp-build-" + instance[:12] + ":"
        try:
            with network_context(scope, store.path):
                intent = builds.submit(scope, BuildRequest(name="Time recovery probe", package=PackageBuild(
                    registry_type="pypi", identifier="mcp-server-time", version="2026.11.11",
                )))
                job = builds.claim()
                await run_probe_build(builds, job)
                await publish_ready(builds)
                installed = builds.get(scope, intent["id"])
                assert installed["state"] == "installed", installed
                asset = store.get_asset(scope, installed["asset_id"])
                artifact = asset["config"]["build_artifact_id"]
                runtime = builds.runtime(scope, artifact)
                with store.connection() as connection:
                    manifest = json.loads(connection.execute(
                        "SELECT manifest_json FROM extension_build_artifacts WHERE id=?", (artifact,),
                    ).fetchone()[0])
                asset = vault.put(scope, asset["id"], {"env.UNUSED_KEY": "isolated-recovery-canary"}, expected_version=asset["version"])
                catalog = await service.mcp.discover(scope, asset["id"])
                tool = next(tool for tool in catalog["tools"] if tool["name"] == "get_current_time")
                store.set_tool_policy(scope, asset["id"], tool["name"], enabled=True, require_approval=False,
                                      risk="read", schema_digest=definition_digest(tool))
                store.replace_bindings(scope, "probe-bot", [asset["id"]])
                policy = store.tool_policy(scope, asset["id"], tool["name"])
                assert manifest["image_tag"].startswith(prefix)
                assert docker("image", "inspect", manifest["image_tag"], "--format", "{{.Id}}").stdout.strip() == runtime["image"]
                docker("image", "rm", manifest["image_tag"])
                assert docker("image", "inspect", runtime["image"], check=False).returncode, "Test image still has another reference; do not remove it"

                try:
                    await service.mcp.discover(scope, asset["id"])
                except StdioUnavailable as error:
                    assert error.code == "stdio_image_recovery_queued" and error.recovery_id
                    recovery_id = error.recovery_id
                else:
                    raise AssertionError("A missing image must queue recovery")
                recovery = builds.claim()
                assert recovery and recovery["locked"] == manifest["lock"]
                assert recovery["spec"] == job["spec"] and recovery["profile"] == job["profile"]
                await run_probe_build(builds, recovery)
                await publish_ready(builds)
                restored = builds.get(scope, recovery_id)
                assert restored["state"] == "repaired", restored
                current = store.get_asset(scope, asset["id"])
                assert current["version"] == asset["version"] + 1
                assert current["credential_version"] == asset["credential_version"]
                assert len(store.list_assets(scope, "mcp")) == 1
                assert vault.get(scope, asset["id"], "env.UNUSED_KEY") == "isolated-recovery-canary"
                assert store.tool_policy(scope, asset["id"], tool["name"]) == policy
                assert [row["id"] for row in store.list_bindings(scope, "probe-bot")] == [asset["id"]]
                reread = await service.mcp.discover(scope, asset["id"])
                definition = next(tool for tool in reread["tools"] if tool["name"] == "get_current_time")
                result = await service.mcp.call_tool(scope, asset["id"], "get_current_time", {"timezone": "Asia/Shanghai"},
                                                     expected_digest=definition_digest(definition))
                assert not result.get("isError"), result
                print(json.dumps({"package": "mcp-server-time", "resolved_version": manifest["resolved_version"],
                    "recovery_state": restored["state"], "same_connection": True, "original_lock_preserved": True,
                    "credentials_policies_bindings_preserved": True, "catalog_tools": len(reread["tools"]),
                    "get_current_time": result}, ensure_ascii=False), flush=True)
        finally:
            containers = docker("ps", "-a", "--filter", "label=tc-studio.instance=" + instance, "--format", "{{.Names}}").stdout.splitlines()
            for name in containers:
                docker("rm", "-f", name, check=False)
            for tag in docker("image", "ls", "--format", "{{.Repository}}:{{.Tag}}").stdout.splitlines():
                if tag.startswith(prefix):
                    docker("image", "rm", tag, check=False)
            assert not containers, containers
            print(json.dumps({"orphan_containers": 0, "cleanup_scope": "temporary database instance only"}), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--approve-test-proxy-dns", action="store_true")
    anyio.run(main, parser.parse_args())
