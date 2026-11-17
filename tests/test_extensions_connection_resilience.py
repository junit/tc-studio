"""Connection failures keep availability, catalog validity and local setup distinct."""

from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from core.extensions import stdio
from core.extensions.bundles import BundleStore
from core.extensions.service import ExtensionService
from core.extensions.store import ExtensionStore
from core.runtime_context import AuthScope
from tests.test_extensions_api import client as api_client
from tests.test_extensions_setup import setup_case

client = api_client


@pytest.mark.asyncio
@pytest.mark.parametrize("problem,expected", [
    ("image", "镜像不存在"),
    ("daemon", "Docker 服务不可用"),
    ("disabled", "未启用"),
    ("client", "Docker 客户端"),
])
async def test_local_stdio_setup_failure_is_actionable_and_does_not_open_remote_circuit(tmp_path, monkeypatch, problem, expected):
    scope = AuthScope("resilience-issuer", "resilience-tenant", "alice")
    store = ExtensionStore(str(tmp_path / "facts.db"))
    service = ExtensionService(store, BundleStore(tmp_path / "blobs"), None)
    template = store.save_asset(scope, kind="stdio_template", visibility="shared", admin=True, name="Local fixture", config={
        "image": "sha256:" + "a" * 64, "command": ["/app/server"], "network": "none",
    })
    asset = service.save_mcp(scope, name="Time fixture", config={"transport": "stdio", "stdio_template_id": template["id"], "failure_threshold": 1})
    monkeypatch.setenv("TC_STUDIO_EXTENSION_DOCKER_ENABLED", "false" if problem == "disabled" else "true")
    monkeypatch.setattr(stdio.shutil, "which", lambda _name: None if problem == "client" else "/fake/docker")
    started = []

    async def docker(argv, **_kwargs):
        return SimpleNamespace(returncode=int(argv[1:3] == ["image", "inspect"] or problem == "daemon"), stdout=b"", stderr=b"private runtime detail")

    @asynccontextmanager
    async def disconnected(parameters, **_kwargs):
        started.append(parameters)
        raise ConnectionError("private runtime detail")
        yield  # pragma: no cover

    monkeypatch.setattr(stdio.anyio, "run_process", docker)
    monkeypatch.setattr(stdio, "stdio_client", disconnected)
    for _ in range(2):
        with pytest.raises(Exception, match=expected) as caught:
            await service.mcp.discover(scope, asset["id"])
        assert "private runtime detail" not in str(caught.value)
    assert not started, "A local prerequisite failure must be reported before starting the MCP protocol"
    current, config = service.mcp.asset(scope, asset["id"])
    view = service.mcp.admission.view(scope, current, config)
    assert view["failures"] == 0 and view["state"] == "ready"


@pytest.mark.asyncio
async def test_local_docker_timeout_is_bounded_and_does_not_expose_process_output(monkeypatch):
    import anyio

    async def stalled(*_args, **_kwargs):
        await anyio.sleep_forever()

    monkeypatch.setattr(stdio.anyio, "run_process", stalled)
    with pytest.raises(stdio.StdioUnavailable, match="Docker 服务响应超时") as caught:
        await stdio.check_image("/fake/docker", "sha256:" + "a" * 64, 0.01)
    assert caught.value.code == "stdio_docker_unavailable"


@pytest.mark.asyncio
@pytest.mark.parametrize("recovery_problem", [None, "disabled", "queue", "network"])
async def test_missing_approved_template_image_queues_background_recovery(tmp_path, monkeypatch, recovery_problem):
    from core.extensions.builds import PackageBuilds

    scope = AuthScope("recovery-issuer", "recovery-tenant", "alice")
    store = ExtensionStore(str(tmp_path / "facts.db"))
    service = ExtensionService(store, BundleStore(tmp_path / "blobs"), None)
    template = store.save_asset(
        scope,
        kind="stdio_template",
        visibility="shared",
        admin=True,
        name="Recoverable runtime",
        config={
            "image": "sha256:" + "a" * 64,
            "command": ["/app/old-server"],
            "network": "none",
            "market_package": {
                "server_name": "World time",
                "registry_type": "pypi",
                "identifier": "mcp-server-time",
                "version": "2026.11.11",
                "metadata_digest": "b" * 64,
            },
        },
    )
    asset = service.save_mcp(
        scope,
        name="Recoverable connection",
        config={"transport": "stdio", "stdio_template_id": template["id"], "failure_threshold": 1},
    )
    monkeypatch.setenv("TC_STUDIO_EXTENSION_DOCKER_ENABLED", "true")
    monkeypatch.setattr(stdio.shutil, "which", lambda _name: "/fake/docker")
    queued = {"id": "r" * 32, "state": "queued"}
    called = []

    def recover(self, current_scope, template_id):
        called.append((current_scope, template_id))
        if recovery_problem == "network":
            from core.extensions.network import NetworkResolutionError
            raise NetworkResolutionError("private fixture resolver detail")
        if recovery_problem:
            raise ValueError("部署尚未启用 MCP 自动容器构建" if recovery_problem == "disabled" else "安装队列已满，请等待现有任务完成")
        return queued

    monkeypatch.setattr(PackageBuilds, "request_template_recovery", recover)

    # The fake command receives ["image", "inspect", ...] and ["info"].
    async def docker(argv, **_kwargs):
        return SimpleNamespace(
            returncode=1 if argv[1:3] == ["image", "inspect"] else 0,
            stdout=b"",
            stderr=b"",
        )

    monkeypatch.setattr(stdio.anyio, "run_process", docker)
    for _ in range(2):
        with pytest.raises(stdio.StdioUnavailable) as caught:
            await service.mcp.discover(scope, asset["id"])
        assert caught.value.code == ("stdio_recovery_unavailable" if recovery_problem else "stdio_image_recovery_queued")
        assert caught.value.recovery_id == (None if recovery_problem else queued["id"])
        assert "private fixture" not in str(caught.value)
    assert called == [(scope, template["id"])] * 2
    current, config = service.mcp.asset(scope, asset["id"])
    health = service.mcp.admission.view(scope, current, config)
    assert health["failures"] == 0 and health["state"] == "ready"


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["artifact", "template"])
async def test_missing_image_rebuilds_original_lock_and_launches_repaired_runtime_in_place(tmp_path, monkeypatch, kind):
    import io
    import json
    import tarfile

    from core.extensions import build_recipes
    from core.extensions.builds import PackageBuilds
    from core.extensions.secrets import SecretVault
    from tests.test_extensions_package_builds import ALICE, _approved_template, _locked_install

    monkeypatch.setenv("TC_STUDIO_EXTENSION_DOCKER_ENABLED", "true")
    store = ExtensionStore(str(tmp_path / "facts.db"))
    vault = SecretVault(store, key=b"k" * 32)
    service = ExtensionService(store, BundleStore(tmp_path / "blobs"), vault)
    builds = PackageBuilds(store)
    asset, source, runtime, locked = _locked_install(builds)
    if kind == "template":
        template = _approved_template(builds, runtime)
        saved = service.save_mcp(ALICE, name="Shared template connection", config={
            "transport": "stdio", "stdio_template_id": template["id"],
        })
        asset = store.get_asset(ALICE, saved["id"])
    personal_value = "review-fixture-value"
    asset = vault.put(ALICE, asset["id"], {"env.API_KEY": personal_value}, expected_version=asset["version"])
    old_image, new_image = runtime["image"], "sha256:" + "d" * 64
    launches, contexts = [], []

    async def docker(argv, **_kwargs):
        assert argv[0] == "/fake/docker"
        return SimpleNamespace(returncode=int(argv[1:3] == ["image", "inspect"] and argv[3] == old_image), stdout=b"", stderr=b"")

    @asynccontextmanager
    async def connected(parameters, **_kwargs):
        launches.append(parameters)
        yield ("fixture-read", "fixture-write")

    monkeypatch.setattr(stdio.shutil, "which", lambda _name: "/fake/docker")
    monkeypatch.setattr(stdio.anyio, "run_process", docker)
    monkeypatch.setattr(stdio, "stdio_client", connected)
    with pytest.raises(stdio.StdioUnavailable) as caught:
        await service.mcp.discover(ALICE, asset["id"])
    assert caught.value.code == "stdio_image_recovery_queued" and not launches
    intent_id = caught.value.recovery_id
    job = builds.claim()
    assert job["locked"] == locked and job["profile"] == source["profile"]

    async def build_docker(args, **kwargs):
        if args[0] == "cp":
            with tarfile.open(fileobj=io.BytesIO(kwargs["input"])) as archive:
                contexts.append(json.load(archive.extractfile("tc-mcp/config.json")))
        return new_image.encode() if args[0] == "commit" else b""

    class Process:
        @property
        def stdout(self):
            async def events():
                yield json.dumps({"type": "lock", "lock": locked}).encode() + b"\n"
                yield json.dumps({"type": "result", "version": "1.0.0", "lock": locked,
                                  "command": runtime["command"][:-2]}).encode() + b"\n"
            return events()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def wait(self):
            return 0

    async def process(*_args, **_kwargs):
        return Process()

    async def no_network(*_args, **_kwargs):
        pytest.fail("The deterministic review fixture must never access a package registry")

    monkeypatch.setattr(build_recipes, "docker_command", build_docker)
    monkeypatch.setattr(build_recipes.anyio, "open_process", process)
    monkeypatch.setattr(build_recipes.DownloadBroker, "fetch", no_network)
    await build_recipes.build_package(store, builds, job)
    builds.publish(builds.pending_publications()[0])
    assert builds.get(ALICE, intent_id)["state"] == "repaired"
    assert contexts[0]["version"] == "latest" and contexts[0]["locked"] == locked
    assert personal_value not in json.dumps(contexts)
    current = store.get_asset(ALICE, asset["id"])
    assert current["version"] == asset["version"] + 1
    async with stdio.open_stdio(store, vault, ALICE, asset["id"], current["config"]["stdio_template_id"],
                               artifact_id=current["config"]["build_artifact_id"], operation_timeout=10) as streams:
        assert streams == ("fixture-read", "fixture-write")
    assert len(launches) == 1 and new_image in launches[0].args and old_image not in launches[0].args
    assert launches[0].args[-len(runtime["command"][1:]):] == runtime["command"][1:]
    assert launches[0].env["API_KEY"] == personal_value


@pytest.mark.parametrize("failure", ["circuit", "upstream", "runtime"])
def test_failed_refresh_keeps_persisted_catalog_grants_and_personal_binding(client, monkeypatch, failure):
    from core.extensions.admission import McpBusy
    from core.extensions.mcp_runtime import UpstreamError

    http, actor, _manager, service, asset, payload = setup_case(client)
    assert http.put(f"/api/extensions/mcp/{asset['id']}/setup", json=payload).status_code == 200
    before = http.get(f"/api/extensions/mcp/{asset['id']}/catalog").json()

    async def unavailable(*_args, **_kwargs):
        if failure == "circuit":
            raise McpBusy("circuit_open", retry_after=30)
        if failure == "runtime":
            raise stdio.StdioUnavailable("stdio_image_missing", "此 MCP 固定的本机服务镜像不存在")
        raise UpstreamError("MCP 服务暂不可用")

    monkeypatch.setattr(service.mcp, "discover", unavailable)
    result = http.post(f"/api/extensions/mcp/{asset['id']}/catalog/refresh")
    assert result.status_code == (502 if failure == "upstream" else 503)
    if failure == "circuit":
        assert result.json()["detail"]["code"] == "circuit_open"
        assert result.json()["detail"]["retry_after"] == 30
        assert result.headers["Retry-After"] == "30"
    elif failure == "runtime":
        assert result.json()["detail"]["code"] == "stdio_image_missing"
    after = http.get(f"/api/extensions/mcp/{asset['id']}/catalog").json()
    assert before == after and not after["stale"]
    assert [value["id"] for value in service.store.list_bindings(actor[0].auth_scope, "default_assistant")] == [asset["id"]]
