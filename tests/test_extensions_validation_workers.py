"""Two real HTTP worker processes sharing synthetic SQLite/container records."""

from concurrent.futures import ThreadPoolExecutor
import json
import multiprocessing
import socket
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

pytestmark = pytest.mark.slow

from core.extensions.bundles import BundleStore
from core.extensions.service import ExtensionService
from core.extensions.store import ExtensionStore
from core.runtime_context import AuthScope
from test_extensions_script_runtime import fake_docker, profile


def _http_worker(database, blobs, data, ready, stopping):
    import asyncio
    from fastapi import FastAPI, Header
    from apis import extensions as api
    from core.agent.bot_manager import BotManager
    from core.auth import CurrentUser, current_user
    import uvicorn

    api.bot_manager = BotManager(data_dir=data)
    service = ExtensionService(ExtensionStore(database), BundleStore(blobs))
    app = FastAPI()
    app.include_router(api.router)

    def actor(x_synthetic_issuer: str = Header(default="https://issuer.test"), x_synthetic_tenant: str = Header(default="tenant")):
        return CurrentUser("alice", frozenset({"operator"}), {"iss": x_synthetic_issuer, "tenant_id": x_synthetic_tenant})

    app.dependency_overrides[current_user] = actor
    app.dependency_overrides[api.service] = lambda: service
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(64)
    server = uvicorn.Server(uvicorn.Config(app, log_level="critical", access_log=False, timeout_graceful_shutdown=1))

    async def serve():
        async def monitor():
            while not stopping.is_set():
                await asyncio.sleep(0.02)
            server.should_exit = True

        monitor_task = asyncio.create_task(monitor())
        ready.put(f"http://127.0.0.1:{listener.getsockname()[1]}")
        try:
            await server.serve(sockets=[listener])
        finally:
            monitor_task.cancel()
            await asyncio.gather(monitor_task, return_exceptions=True)
            listener.close()

    asyncio.run(serve())


def request(origin, path, payload=None, headers=None):
    body = None if payload is None else json.dumps(payload).encode()
    req = Request(origin + path, data=body, headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urlopen(req, timeout=15) as response:
            return response.status, json.loads(response.read())
    except HTTPError as exc:
        return exc.code, json.loads(exc.read())


def test_two_tcp_workers_confirm_claim_and_cancel_one_container_invocation(tmp_path, monkeypatch):
    monkeypatch.setenv("TC_STUDIO_SKILL_DOCKER_ENABLED", "true")
    monkeypatch.setenv("TC_STUDIO_SKILL_RUNTIME_PROFILES", json.dumps([profile(timeout=20)]))
    audit = fake_docker(tmp_path, monkeypatch, "slow")
    scope = AuthScope("https://issuer.test", "tenant", "alice")
    service = ExtensionService(ExtensionStore(tmp_path / "facts.db"), BundleStore(tmp_path / "blobs"))
    imported = service.import_files(scope, [
        ("SKILL.md", b"---\nname: synthetic\ndescription: workers\n---\nRun\n"),
        ("scripts/run.sh", b"printf '1\\n'\n"),
    ])
    target = {"version_id": imported["version"]["id"], "script": "scripts/run.sh"}
    path = f"/api/extensions/skill-packages/{imported['asset']['id']}/validations"
    history = path + "?version_id=" + target["version_id"] + "&script=scripts/run.sh"
    cases = [{"name": "synthetic", "arguments": {}, "expected": 1}]
    context = multiprocessing.get_context("spawn")
    ready, stopping = context.Queue(), context.Event()
    workers = [context.Process(target=_http_worker, args=(service.store.path, str(service.blobs.root),
                str(tmp_path / f"worker-{index}"), ready, stopping)) for index in range(2)]
    try:
        for worker in workers:
            worker.start()
        origins = [ready.get(timeout=20), ready.get(timeout=20)]
        for origin in origins:
            deadline = time.monotonic() + 10
            while True:
                try:
                    if request(origin, history)[0] == 200:
                        break
                except OSError:
                    pass
                assert time.monotonic() < deadline
                time.sleep(0.02)
        status, job = request(origins[0], path, {**target, "cases": cases})
        assert status == 200
        cancel = f"/api/extensions/validations/{job['id']}/cancel"
        execute = f"/api/extensions/validations/{job['id']}/execute"
        for headers in ({"x-synthetic-issuer": "other"}, {"x-synthetic-tenant": "other"}):
            assert request(origins[1], history, headers=headers)[0] == 404
            assert request(origins[1], cancel, {}, headers)[0] == 404
        assert request(origins[1], execute, {"cases": cases})[0] == 403
        assert not audit.exists()
        confirmed = {"cases": cases, "runtime_confirmation": job["confirmation_digest"]}
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(request, origins[0], execute, confirmed)
            deadline = time.monotonic() + 10
            while not audit.exists() or not any(json.loads(line)["args"][0] == "run" for line in audit.read_text().splitlines()):
                assert time.monotonic() < deadline and not first.done()
                time.sleep(0.01)
            assert request(origins[1], execute, confirmed)[0] == 409
            assert request(origins[1], cancel, {})[1]["state"] == "cancelled"
            status, result = first.result(timeout=10)
            assert status == 200 and result["state"] == "cancelled" and result["result"] is None
        records = request(origins[1], history)[1]["records"]
        assert records[0]["id"] == job["id"] and records[0]["result"] is None
        calls = [json.loads(line)["args"] for line in audit.read_text().splitlines()]
        assert len([call for call in calls if call[0] == "run"]) == 1
        assert calls[-1][:2] == ["rm", "-f"]
        with service.store.connection() as connection:
            assert connection.execute("SELECT count(*) FROM extension_leases WHERE purpose='skill-container'").fetchone()[0] == 0
    finally:
        stopping.set()
        for worker in workers:
            worker.join(10)
            if worker.is_alive():
                worker.kill()
                worker.join(5)
            assert worker.exitcode == 0
