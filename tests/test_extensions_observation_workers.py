# ruff: noqa: F811 -- pytest resolves imported fixtures by parameter name.
import asyncio
from contextlib import asynccontextmanager
import multiprocessing
from pathlib import Path
import socket

import anyio
import httpx2
import pytest

pytestmark = pytest.mark.slow

from core.extensions.mcp_runtime import definition_digest
from core.extensions.observation_store import McpObservations
from tests.test_extensions_mcp import peer, extensions, identity  # noqa: F401 -- imported pytest fixtures
from tests.test_extensions_mcp import connection
from tests.test_extensions_observation_protocol import observable  # noqa: F401 -- imported pytest fixture
from tests.test_extensions_observation_protocol import wait_for
from tests.test_extensions_input_protocol import interactive  # noqa: F401 -- imported pytest fixture
from tests.test_extensions_input_protocol import TOOL, RUN_ID


def _http_worker(path, blobs, scope, listener):
    from fastapi import FastAPI
    import uvicorn
    from apis import extensions as api
    from core.auth import CurrentUser, current_user, require_operator
    from core.extensions.bundles import BundleStore
    from core.extensions.observation import observation_worker
    from core.extensions.secrets import SecretVault
    from core.extensions.service import ExtensionService
    from core.extensions.store import ExtensionStore

    store = ExtensionStore(path)
    vault = SecretVault(store, key=b"p" * 32)
    service = ExtensionService(store, BundleStore(Path(blobs)), vault)
    owned = set()
    original_claim = McpObservations.claim

    def observed_claim(self, identity, job_id):
        owner = original_claim(self, identity, job_id)
        if owner:
            owned.add(job_id)
        return owner
    # Observation only: no change to the claim predicate, TTL or lease token.
    McpObservations.claim = observed_claim

    @asynccontextmanager
    async def lifespan(_app):
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(observation_worker, store, vault)
            try:
                yield
            finally:
                tasks.cancel_scope.cancel()

    app = FastAPI(lifespan=lifespan)
    app.include_router(api.router)
    actor = CurrentUser(scope.subject, frozenset({"operator"}), {"iss": scope.issuer, "tenant_id": scope.tenant_id})
    app.dependency_overrides[current_user] = lambda: actor
    app.dependency_overrides[require_operator] = lambda: actor
    app.dependency_overrides[api.service] = lambda: service

    @app.get("/_test/owners")
    def owners():
        return sorted(owned)

    uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=listener.getsockname()[1], access_log=False, log_level="error")).run(sockets=[listener])


@pytest.mark.asyncio
async def test_two_spawned_http_workers_share_input_and_reclaim_crashed_watch(observable, interactive, extensions, identity):
    base, observed, _emit = observable
    _base, _server, input_observed = interactive
    saved = connection(extensions, identity, base)
    saved = extensions.save_mcp(identity, asset_id=saved["id"], expected_version=saved["version"], name=saved["name"],
                                config={**saved["config"], "max_concurrency": 1})
    catalog = await extensions.mcp.discover(identity, saved["id"])
    definition = next(item for item in catalog["tools"] if item["name"] == TOOL)
    digest = definition_digest(definition)
    extensions.store.set_tool_policy(identity, saved["id"], TOOL, schema_digest=digest, enabled=True, require_approval=True, risk="write")
    context = multiprocessing.get_context("spawn")
    processes, clients, sockets = [], [], []
    try:
        for _ in range(2):
            listener = socket.socket()
            listener.bind(("127.0.0.1", 0))
            listener.listen(32)
            port = listener.getsockname()[1]
            sockets.append(listener)
            process = context.Process(target=_http_worker, args=(extensions.store.path, str(extensions.blobs.root), identity, listener))
            process.start()
            processes.append(process)
            listener.close()
            clients.append(httpx2.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=15, trust_env=False))
        for http in clients:
            with anyio.fail_after(20):
                while True:
                    try:
                        response = await http.get("/_test/owners")
                        if response.status_code == 200:
                            break
                    except httpx2.HTTPError:
                        pass
                    await anyio.sleep(0.1)

        # The invocation lives in worker 0; input is read and answered by 1.
        call = asyncio.create_task(clients[0].post(f"/api/extensions/mcp/{saved['id']}/tools/{TOOL}/call", json={
            "arguments": {"value": 42}, "schema_digest": digest, "confirm": True, "input_run_id": RUN_ID,
        }))
        try:
            with anyio.fail_after(10):
                while True:
                    inputs = (await clients[1].get("/api/extensions/inputs", params={"run_id": RUN_ID})).json()["requests"]
                    if inputs:
                        break
                    if call.done():
                        pytest.fail((await call).text)
                    await anyio.sleep(0.05)
            answer = await clients[1].post(f"/api/extensions/inputs/{inputs[0]['id']}/respond", json={"run_id": RUN_ID, "action": "accept", "content": {"ok": True}})
            assert answer.status_code == 200
            result = await call
            assert result.status_code == 200 and not result.json()["isError"]
            assert input_observed["effects"] == 1 and len(input_observed["calls"]) == 2
        finally:
            if not call.done():
                call.cancel()
            await asyncio.gather(call, return_exceptions=True)

        path = f"/api/extensions/mcp/{saved['id']}/observation"
        created = await clients[0].post(path, json={"resource_uris": ["synthetic://watched"]})
        assert created.status_code == 200
        watch_id = created.json()["watch"]["id"]
        observations = McpObservations(extensions.store)
        initial = await wait_for(lambda: (value if (value := observations.view(identity, watch_id))["resource_snapshots"] else None))
        assert observed["listen"] == 1
        capacity_path = f"/api/extensions/mcp/{saved['id']}/capacity"
        assert (await clients[0].get(capacity_path)).json()["active"] == 1
        owners = [(await http.get("/_test/owners")).json() for http in clients]
        assert sum(watch_id in ids for ids in owners) == 1
        owner_index = next(i for i, ids in enumerate(owners) if watch_id in ids)
        other_index = 1 - owner_index
        assert (await clients[other_index].get(path)).json()["watch"]["id"] == watch_id
        old_digest = initial["resource_snapshots"][0]["digest"]
        observed["body"] = "private-resource-after-owner-crash"
        processes[owner_index].kill()
        await anyio.to_thread.run_sync(processes[owner_index].join, 5)
        with anyio.fail_after(30):
            while True:
                latest = (await clients[other_index].get(path)).json()["watch"]
                if latest["reconnects"] >= 1 and latest["resource_snapshots"] and latest["resource_snapshots"][0]["digest"] != old_digest:
                    break
                await anyio.sleep(0.2)
        assert latest["id"] == watch_id and latest["state"] == "running"
        # With a one-slot connection, takeover proves both the watch owner and
        # its long-lived MCP capacity lease expired after the process died.
        assert (await clients[other_index].get(capacity_path)).json()["active"] == 1
        assert observed["listen"] == 2
        assert latest["catalog_stale"]
        assert not extensions.store.tool_policy(identity, saved["id"], TOOL)["enabled"]
        stopped = await clients[other_index].post(path + "/stop", json={"watch_id": watch_id})
        assert stopped.status_code == 200 and stopped.json()["watch"]["state"] == "cancelled"
    finally:
        for http in clients:
            await http.aclose()
        for process in processes:
            if process.is_alive():
                process.terminate()
            await anyio.to_thread.run_sync(process.join, 5)
            if process.is_alive():
                process.kill()
                await anyio.to_thread.run_sync(process.join, 5)
            process.close()
        for listener in sockets:
            listener.close()
