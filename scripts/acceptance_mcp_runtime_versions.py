"""Real package build, candidate discovery, switch and rollback on disposable data."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import tempfile

import anyio

from acceptance_mcp_runtime_recovery import docker, run_probe_build
from core.extensions.build_specs import BuildRequest, PackageBuild
from core.extensions.builds import PackageBuilds
from core.extensions.build_worker import publish_ready
from core.extensions.bot_tool_scopes import BotToolScopes
from core.extensions.bundles import BundleStore
from core.extensions.mcp_runtime import definition_digest, UpstreamError
from core.extensions.runtime_versions import RuntimeVersions
from core.extensions.secrets import SecretVault
from core.extensions.service import ExtensionService
from core.extensions.store import ExtensionConflict, ExtensionPermissionError, ExtensionStore
from core.network_settings import network_context
from core.runtime_context import AuthScope


async def main(args):
    if not Path(__file__).resolve().parents[1].name.startswith("tc-studio-checks-"):
        raise RuntimeError("Run through scripts/run_isolated_checks.py")
    os.environ["TC_STUDIO_EXTENSION_DOCKER_ENABLED"] = "true"
    if args.approve_test_proxy_dns:
        os.environ["TC_STUDIO_EXTENSION_PRIVATE_ORIGINS"] = "https://pypi.org,https://files.pythonhosted.org"
    with tempfile.TemporaryDirectory(prefix="tc-runtime-versions-") as directory:
        store = ExtensionStore(str(Path(directory) / "facts.db"))
        service = ExtensionService(store, BundleStore(Path(directory) / "blobs"), SecretVault(store, key=b"v" * 32))
        builds, versions = PackageBuilds(store), RuntimeVersions(service)
        scope = AuthScope("runtime-versions-probe", "temporary", "tester")
        instance = hashlib.sha256(os.path.realpath(store.path).encode()).hexdigest()
        prefix = "tc-studio-mcp-build-" + instance[:12] + ":"
        async def build_pending():
            job = builds.claim()
            assert job
            await run_probe_build(builds, job)
            await publish_ready(builds)
        try:
            with network_context(scope, store.path):
                package = PackageBuild(registry_type="pypi", identifier="mcp-server-time", version="2026.11.11")
                intent = builds.submit(scope, BuildRequest(name="Time versions", package=package))
                await build_pending()
                installed = builds.get(scope, intent["id"])
                assert installed["state"] == "installed", installed
                asset = store.get_asset(scope, installed["asset_id"])
                catalog = await service.mcp.discover(scope, asset["id"])
                tool = next(tool for tool in catalog["tools"] if tool["name"] == "get_current_time")
                digest = definition_digest(tool)
                store.set_tool_policy(scope, asset["id"], tool["name"], schema_digest=digest, enabled=True, risk="read", require_approval=False)
                store.replace_bindings(scope, "probe-bot", [asset["id"]])
                BotToolScopes(store).save(scope, "probe-bot", asset["id"], expected_generation=0, expected_version=1,
                                          mode="selected", tools={tool["name"]: digest})
                definition_changes = []
                async def read_time():
                    result = await service.mcp.call_tool(scope, asset["id"], tool["name"], {"timezone": "Asia/Shanghai"}, expected_digest=digest)
                    assert not result.get("isError"), result
                    return result
                async def review_switched_tool(previous_selection):
                    nonlocal tool, digest
                    selection = BotToolScopes(store).get(scope, "probe-bot", asset["id"])
                    assert all(selection[key] == previous_selection[key] for key in ("generation", "mode", "tools"))
                    current = next(item for item in store.get_catalog(scope, asset["id"])["catalog"]["tools"] if item["name"] == tool["name"])
                    current_digest = definition_digest(current)
                    if current_digest != digest:
                        try:
                            await read_time()
                        except ExtensionPermissionError:
                            pass
                        else:
                            raise AssertionError("Changed tools must not inherit the old definition's approval")
                        assert selection["effective"] == []
                        definition_changes.append(sorted(key for key in set(tool) | set(current) if tool.get(key) != current.get(key)))
                        # Explicit approval in this disposable test follows the
                        # same connection review and agent selection steps as UI.
                        store.set_tool_policy(scope, asset["id"], current["name"], schema_digest=current_digest,
                                              enabled=True, risk="read", require_approval=False)
                        BotToolScopes(store).save(scope, "probe-bot", asset["id"], expected_generation=selection["generation"],
                                                  expected_version=store.get_asset(scope, asset["id"])["version"],
                                                  mode="selected", tools={current["name"]: current_digest})
                    tool, digest = current, current_digest
                original = asset["config"]["build_artifact_id"]
                bad = versions.prepare(scope, asset["id"], BuildRequest(name=asset["name"], package=package.model_copy(update={"arguments": ["--invalid-candidate-option"]})), 1)
                await build_pending()
                assert builds.get(scope, bad["id"])["state"] == "ready"
                try:
                    await versions.validate(scope, asset["id"], bad["id"], 1)
                except UpstreamError:
                    pass
                else:
                    raise AssertionError("Invalid command should fail discovery")
                try:
                    versions.activate(scope, asset["id"], bad["id"], 1)
                except ExtensionConflict:
                    pass
                else:
                    raise AssertionError("Failed candidate must not activate")
                await read_time()
                good = versions.prepare(scope, asset["id"], BuildRequest(name=asset["name"], package=package.model_copy(update={"arguments": ["--local-timezone", "UTC"]})), 1)
                await build_pending()
                assert builds.get(scope, good["id"])["state"] == "ready"
                await versions.validate(scope, asset["id"], good["id"], 1)
                assert store.get_asset(scope, asset["id"])["config"]["build_artifact_id"] == original
                selection = BotToolScopes(store).get(scope, "probe-bot", asset["id"])
                switched = versions.activate(scope, asset["id"], good["id"], 1)
                await review_switched_tool(selection)
                result = await read_time()
                old = next(row for row in versions.list(scope, asset["id"])["versions"] if not row["current"] and row["state"] == "retained")
                await versions.validate(scope, asset["id"], old["id"], switched["version"])
                selection = BotToolScopes(store).get(scope, "probe-bot", asset["id"])
                restored = versions.activate(scope, asset["id"], old["id"], switched["version"])
                assert restored["config"]["build_artifact_id"] == original
                await review_switched_tool(selection)
                await read_time()
                assert len(store.list_assets(scope, "mcp")) == 1
                assert BotToolScopes(store).get(scope, "probe-bot", asset["id"])["effective"] == [tool["name"]]
                print(json.dumps({"package": package.identifier, "failed_candidate_kept_live": True, "candidate_validated_before_switch": True,
                                  "switched_same_connection": True, "rollback_succeeded": True, "agent_subset_preserved": True,
                                  "changed_tool_requires_review": bool(definition_changes), "tool_definition_changed_fields": definition_changes,
                                  "tool_count": len(catalog["tools"]), "get_current_time": result}, ensure_ascii=False), flush=True)
        finally:
            for name in docker("ps", "-a", "--filter", "label=tc-studio.instance=" + instance, "--format", "{{.Names}}").stdout.splitlines():
                docker("rm", "-f", name, check=False)
            for tag in docker("image", "ls", "--format", "{{.Repository}}:{{.Tag}}").stdout.splitlines():
                if tag.startswith(prefix):
                    docker("image", "rm", tag, check=False)
            assert not docker("ps", "-a", "--filter", "label=tc-studio.instance=" + instance, "--format", "{{.Names}}").stdout.strip()
            print(json.dumps({"orphan_containers": 0, "cleanup_scope": "temporary database instance only"}), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--approve-test-proxy-dns", action="store_true")
    anyio.run(main, parser.parse_args())
