# ruff: noqa: F811 -- pytest resolves imported fixtures by parameter name.
"""Actual independent HTTP workers share admission facts in one local SQLite."""

import asyncio
import multiprocessing
import socket

import anyio
import httpx2
import pytest

pytestmark = pytest.mark.slow

from tests.test_extensions_admission_protocol import unreliable, prepared  # noqa: F401 -- pytest fixture
from tests.test_extensions_mcp import extensions, identity  # noqa: F401 -- pytest fixtures
from tests.test_extensions_observation_workers import _http_worker


@pytest.mark.asyncio
async def test_two_http_workers_share_active_queue_rejection_and_owner_only_promotion(unreliable, extensions, identity):
    base, observed = unreliable
    saved, digest = await prepared(extensions, identity, base, call_timeout=5, queue_capacity=1, queue_timeout=4)
    context = multiprocessing.get_context("spawn")
    processes, clients, calls = [], [], []
    try:
        for _ in range(2):
            listener = socket.socket()
            listener.bind(("127.0.0.1", 0)); listener.listen(32)
            port = listener.getsockname()[1]
            process = context.Process(target=_http_worker, args=(extensions.store.path, str(extensions.blobs.root), identity, listener))
            process.start()
            listener.close()
            processes.append(process)
            clients.append(httpx2.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=15, trust_env=False))
        for http in clients:
            with anyio.fail_after(20):
                while True:
                    try:
                        if (await http.get("/_test/owners")).status_code == 200:
                            break
                    except httpx2.HTTPError:
                        pass
                    await anyio.sleep(0.1)
        observed["delay"] = 1.2
        path = f"/api/extensions/mcp/{saved['id']}"
        payload = {"arguments": {"value": 1}, "schema_digest": digest, "confirm": True}
        calls.append(asyncio.create_task(clients[0].post(path + "/tools/write/call", json=payload)))
        with anyio.fail_after(5):
            while not observed["effects"]:
                await anyio.sleep(0.01)
        calls.append(asyncio.create_task(clients[1].post(path + "/tools/write/call", json=payload)))
        with anyio.fail_after(5):
            while (await clients[0].get(path + "/capacity")).json()["waiting"] != 1:
                await anyio.sleep(0.01)
        for http in clients:
            view = await http.get(path + "/capacity")
            assert view.status_code == 200 and view.headers["Cache-Control"] == "no-store"
            assert view.json()["active"] == view.json()["waiting"] == 1
        denied = await clients[0].post(path + "/test")
        assert denied.status_code == 429 and denied.json()["detail"]["code"] == "queue_full"
        assert int(denied.headers["Retry-After"]) >= 1
        responses = await asyncio.gather(*calls)
        assert all(response.status_code == 200 and not response.json()["isError"] for response in responses)
        assert observed["effects"] == observed["calls"] == 2
        final = (await clients[1].get(path + "/capacity")).json()
        assert final["active"] == final["waiting"] == final["failures"] == 0
        with extensions.store.connection() as sql:
            # One catalog discovery, then two sends. Local schema slots and the
            # rejected test never spend remote starts.
            assert sql.execute("SELECT starts FROM extension_mcp_health WHERE asset_id=?", (saved["id"],)).fetchone()[0] == 3
    finally:
        for call in calls:
            call.cancel()
        await asyncio.gather(*calls, return_exceptions=True)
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
