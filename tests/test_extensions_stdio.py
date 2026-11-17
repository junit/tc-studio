"""Real Docker acceptance is opt-in, with an explicitly provided synthetic image."""

import json
import hashlib
import os
import subprocess
import time
import uuid

import pytest

from core.extensions.bundles import BundleStore
from core.extensions.secrets import SecretVault
from core.extensions.service import ExtensionService
from core.extensions.store import ExtensionStore
from core.extensions.stdio import reap_expired_containers
from core.runtime_context import AuthScope


@pytest.mark.asyncio
async def test_real_container_stdio_limits_secrets_and_cleanup(tmp_path, monkeypatch):
    image = os.getenv("TC_STUDIO_TEST_MCP_IMAGE")
    if not image:
        pytest.skip("requires an explicitly built synthetic MCP image")
    monkeypatch.setenv("TC_STUDIO_EXTENSION_DOCKER_ENABLED", "true")
    scope = AuthScope("synthetic-issuer", "synthetic-tenant", "alice")
    store = ExtensionStore(str(tmp_path / "facts.db"))
    vault = SecretVault(store, key=b"s" * 32)
    service = ExtensionService(store, BundleStore(tmp_path / "blobs"), vault)
    template = store.save_asset(scope, kind="stdio_template", visibility="shared", admin=True, name="synthetic isolated MCP", config={
        "image": image, "command": ["/app/.venv/bin/python", "/app/synthetic_server.py"], "secret_env_names": ["SYNTHETIC_CREDENTIAL"], "network": "none",
    })
    connection = service.save_mcp(scope, name="synthetic stdio", config={"transport": "stdio", "stdio_template_id": template["id"], "auth_type": "headers"})
    vault.put(scope, connection["id"], {"env.SYNTHETIC_CREDENTIAL": "synthetic-value"})
    catalog = await service.mcp.discover(scope, connection["id"])
    assert [tool["name"] for tool in catalog["tools"]] == ["environment"]
    async with service.mcp.connect(scope, connection["id"]) as (client, _http, _storage, _asset, _config):
        result = await client.call_tool("environment", {})
        content = json.loads(result.content[0].text)
        assert content == {"credential_present": True, "global_key_absent": True, "uid": 65534, "tmp_writable": True, "root_readonly": True}
        instance = hashlib.sha256(os.path.realpath(store.path).encode()).hexdigest()
        containers = subprocess.check_output(["docker", "ps", "--filter", "label=tc-studio.instance=" + instance, "--format", "{{.Names}}"], text=True).splitlines()
        assert len(containers) == 1
        inspected = json.loads(subprocess.check_output(["docker", "inspect", containers[0], "--format", "{{json .HostConfig}}"], text=True))
        assert inspected["ReadonlyRootfs"] is True
        assert inspected["PidsLimit"] == 32 and inspected["Memory"] == 512 * 1024 * 1024
        assert inspected["NetworkMode"] == "none" and inspected["NanoCpus"] == 1_000_000_000
    for name in containers:
        result = subprocess.run(["docker", "inspect", name], capture_output=True)
        assert result.returncode != 0, "SDK/container teardown left a live container"


@pytest.mark.asyncio
async def test_expired_orphan_container_is_reaped_without_touching_another_database(tmp_path):
    image = os.getenv("TC_STUDIO_TEST_MCP_IMAGE")
    if not image:
        pytest.skip("requires an explicitly built synthetic MCP image")
    store = ExtensionStore(str(tmp_path / "facts.db"))
    instance = hashlib.sha256(os.path.realpath(store.path).encode()).hexdigest()
    names = ["tc-studio-mcp-" + uuid.uuid4().hex for _ in range(2)]
    try:
        for name, owner in zip(names, [instance, "other-database"]):
            subprocess.run([
                "docker", "run", "--pull=never", "-d", "--rm", "--name", name, "--read-only", "--network=none", "--user=65534:65534",
                "--memory=64m", "--cpus=0.1", "--pids-limit=8", "--cap-drop=ALL", "--label", "tc-studio.extension=mcp",
                "--label", "tc-studio.instance=" + owner, "--label", "tc-studio.expires-at=" + str(time.time() - 1),
                image, "/app/.venv/bin/python", "-c", "import time; time.sleep(60)",
            ], check=True, stdout=subprocess.DEVNULL)
        assert await reap_expired_containers(store) == 1
        assert subprocess.run(["docker", "inspect", names[0]], capture_output=True).returncode != 0
        assert subprocess.run(["docker", "inspect", names[1]], capture_output=True).returncode == 0
    finally:
        for name in names:
            subprocess.run(["docker", "rm", "-f", name], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
