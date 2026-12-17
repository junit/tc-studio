"""Two real Uvicorn workers, one synthetic TCP source and shared SQLite."""

from concurrent.futures import ThreadPoolExecutor
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import multiprocessing
import socket
import threading
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen
import zipfile

import pytest

pytestmark = pytest.mark.slow

from core.extensions.bundles import BundleStore
from core.extensions.secrets import SecretVault
from core.extensions.service import ExtensionService
from core.extensions.store import ExtensionStore
from core.runtime_context import AuthScope


def worker(database, blobs, data, ready, stopping):
    import asyncio
    from fastapi import FastAPI, Header
    from apis import extensions as api
    from core.agent.bot_manager import BotManager
    from core.auth import CurrentUser, current_user
    import uvicorn
    api.bot_manager = BotManager(data_dir=data)
    store = ExtensionStore(database)
    service = ExtensionService(store, BundleStore(blobs), SecretVault(store, key=b"s" * 32))
    app = FastAPI()
    app.include_router(api.router)
    def actor(x_synthetic_subject: str = Header(default="alice"), x_synthetic_tenant: str = Header(default="tenant"), x_synthetic_issuer: str = Header(default="https://issuer.test")):
        return CurrentUser(x_synthetic_subject, frozenset({"admin", "operator"}), {"iss": x_synthetic_issuer, "tenant_id": x_synthetic_tenant})
    app.dependency_overrides[current_user] = actor
    app.dependency_overrides[api.service] = lambda: service
    async def search(q, cursor=None):
        return {"items": [], "next_cursor": None}
    api.search_mcp = search
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0)); listener.listen(64)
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


def request(origin, path, *, method="GET", payload=None, headers=None):
    req = Request(origin + path, method=method, data=None if payload is None else json.dumps(payload).encode(), headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urlopen(req, timeout=15) as response:
            return response.status, json.loads(response.read())
    except HTTPError as exc:
        return exc.code, json.loads(exc.read())


def test_two_tcp_workers_revoke_private_download_and_share_market_budget(tmp_path, monkeypatch):
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("SKILL.md", "---\nname: synthetic\ndescription: workers\n---\nInstructions\n")
    data, began, release, seen = archive.getvalue(), threading.Event(), threading.Event(), []
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(self.headers.get("Authorization")); began.set()
            if not release.wait(10):
                self.send_error(504); return
            self.send_response(200); self.send_header("Content-Length", str(len(data))); self.end_headers(); self.wfile.write(data)
        def log_message(self, *args):
            pass
    upstream = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=upstream.serve_forever, daemon=True); thread.start()
    origin = f"http://127.0.0.1:{upstream.server_port}"
    monkeypatch.setenv("TC_STUDIO_EXTENSION_PRIVATE_ORIGINS", origin)
    scope = AuthScope("https://issuer.test", "tenant", "alice")
    store = ExtensionStore(tmp_path / "facts.db")
    service = ExtensionService(store, BundleStore(tmp_path / "blobs"), SecretVault(store, key=b"s" * 32))
    template = store.save_asset(scope, kind="source", name="private", config={"provider": "archive", "url": origin + "/synthetic.zip", "sha256": hashlib.sha256(data).hexdigest(), "license": "MIT", "auth_type": "token"}, visibility="shared", admin=True)
    context = multiprocessing.get_context("spawn")
    ready, stopping = context.Queue(), context.Event()
    workers = [context.Process(target=worker, args=(store.path, str(service.blobs.root), str(tmp_path / f"worker-{index}"), ready, stopping)) for index in range(2)]
    try:
        for process in workers:
            process.start()
        origins = [ready.get(timeout=20), ready.get(timeout=20)]
        for address in origins:
            deadline = time.monotonic() + 10
            while True:
                try:
                    if request(address, "/api/extensions")[0] == 200:
                        break
                except OSError:
                    pass
                assert time.monotonic() < deadline
                time.sleep(0.02)
        status, personal = request(origins[0], f"/api/extensions/sources/{template['id']}/clone", method="POST", payload={"name": "my source", "expected_version": 1})
        assert status == 200
        credentials = f"/api/extensions/sources/{personal['id']}/credentials"
        status, personal = request(origins[1], credentials, method="PUT", payload={"expected_version": 1, "values": {"source.token": "synthetic-workers"}})
        assert status == 200
        path = f"/api/extensions/sources/{personal['id']}/import?expected_source_version={personal['version']}"
        for headers in ({"X-Synthetic-Subject": "bob"}, {"X-Synthetic-Tenant": "other"}, {"X-Synthetic-Issuer": "other"}):
            assert request(origins[1], path, method="POST", headers=headers)[0] == 404
        with ThreadPoolExecutor(max_workers=1) as pool:
            download = pool.submit(request, origins[0], path, method="POST")
            assert began.wait(10)
            status, cleared = request(origins[1], credentials, method="PUT", payload={"expected_version": personal["version"], "values": {"source.token": None}})
            assert status == 200
            release.set()
            assert download.result(timeout=10)[0] == 409
        assert not store.list_assets(scope, "skill") and seen == ["Bearer synthetic-workers"]
        status, personal = request(origins[1], credentials, method="PUT", payload={"expected_version": cleared["version"], "values": {"source.token": "synthetic-workers"}})
        assert status == 200
        status, imported = request(origins[0], f"/api/extensions/sources/{personal['id']}/import?expected_source_version={personal['version']}", method="POST")
        assert status == 200 and imported["asset"]["install"] is None and len(seen) == 2
        assert imported["asset"]["id"] not in json.dumps(request(origins[1], "/api/extensions", headers={"X-Synthetic-Subject": "bob"})[1])
        for number in range(20):
            assert request(origins[number % 2], "/api/extensions/market/mcp?q=synthetic")[0] == 200
        assert request(origins[1], "/api/extensions/market/mcp?q=synthetic")[0] == 429
        assert request(origins[1], "/api/extensions/market/mcp?q=synthetic", headers={"X-Synthetic-Tenant": "other"})[0] == 200
        with store.connection() as connection:
            assert connection.execute("SELECT count(*) FROM extension_leases WHERE purpose IN ('extension-market','skill-download')").fetchone()[0] == 0
    finally:
        release.set(); stopping.set()
        for process in workers:
            process.join(10)
            if process.is_alive():
                process.kill(); process.join(5)
            assert process.exitcode == 0
        upstream.shutdown(); upstream.server_close(); thread.join(2)
