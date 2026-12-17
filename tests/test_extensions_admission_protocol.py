# ruff: noqa: F811 -- pytest resolves imported fixtures by parameter name.
"""Real loopback TCP failures and cancellation; never contacts a real provider."""

import asyncio
from contextlib import asynccontextmanager
import json
import socket
import threading
import time

import anyio
from fastapi import FastAPI
from mcp.server.mcpserver import MCPServer
from mcp.types import Completion
import pytest
import pytest_asyncio

pytestmark = pytest.mark.slow
import uvicorn

from core.extensions.admission import McpBusy
from core.extensions.mcp_runtime import UpstreamError, definition_digest
from core.extensions.observation_store import McpActivities
from core.extensions.store import ExtensionConflict, ExtensionNotFound, ExtensionPermissionError
from tests.test_extensions_mcp import extensions, identity, peer  # noqa: F401 -- pytest fixtures
from tests.test_extensions_mcp import authorize, connection


@pytest_asyncio.fixture
async def unreliable(monkeypatch):
    original_tasks = set(asyncio.all_tasks())
    server = MCPServer("synthetic-admission-peer")
    state = {"effects": 0, "calls": 0, "status": 200, "delay": 0, "completions": 0, "complete_delay": 0}

    @server.tool()
    async def write(value: int) -> dict:
        """A synthetic operation whose side effect can be counted exactly."""
        state["effects"] += 1
        await anyio.sleep(state["delay"])
        return {"value": value}

    @server.prompt()
    def suggestion(name: str) -> str:
        return "Hello " + name

    @server.completion()
    async def complete(ref, argument, context):
        state["completions"] += 1
        await anyio.sleep(state["complete_delay"])
        return Completion(values=["synthetic"])

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0)); sock.listen(64)
    base = f"http://127.0.0.1:{sock.getsockname()[1]}"
    monkeypatch.setenv("TC_STUDIO_EXTENSION_PRIVATE_ORIGINS", base)
    mcp_app = server.streamable_http_app()

    @asynccontextmanager
    async def lifespan(_app):
        async with mcp_app.router.lifespan_context(mcp_app):
            yield

    class Proxy:
        async def __call__(self, scope, receive, send):
            if scope["type"] == "http" and scope["method"] == "POST":
                body, original_receive, original_send, delivered = b"", receive, send, False
                while True:
                    message = await receive()
                    body += message.get("body", b"")
                    if not message.get("more_body"):
                        break
                is_call = json.loads(body).get("method") == "tools/call"
                if is_call:
                    state["calls"] += 1

                async def replay():
                    nonlocal delivered
                    if not delivered:
                        delivered = True
                        return {"type": "http.request", "body": body}
                    return await original_receive()

                async def replace_status(message):
                    if is_call and state["status"] != 200 and message["type"] == "http.response.start":
                        message = {**message, "status": state["status"], "headers": [*message.get("headers", []), (b"retry-after", b"1")]}
                    await original_send(message)

                receive, send = replay, replace_status
            await mcp_app(scope, receive, send)

    app = FastAPI(lifespan=lifespan)
    app.mount("/http", Proxy())
    runner = uvicorn.Server(uvicorn.Config(app, log_level="critical", access_log=False, timeout_graceful_shutdown=1))
    task = asyncio.create_task(runner.serve(sockets=[sock]))
    try:
        with anyio.fail_after(5):
            while not runner.started:
                await anyio.sleep(0.01)
        yield base, state
    finally:
        runner.should_exit = True
        with anyio.fail_after(10):
            await task
        sock.close()
        watchers = [task for task in asyncio.all_tasks() - original_tasks if getattr(task.get_coro(), "__name__", "") == "_shutdown_watcher"]
        for watcher in watchers:
            watcher.cancel()
        await asyncio.gather(*watchers, return_exceptions=True)


async def prepared(extensions, identity, base, **overrides):
    saved = extensions.save_mcp(identity, name="unreliable", config={
        "url": base + "/http/mcp", "call_timeout": 1, "max_concurrency": 1,
        "failure_threshold": 1, "recovery_timeout": 1, "backoff_base": 0.1, **overrides,
    })
    catalog = await extensions.mcp.discover(identity, saved["id"])
    definition = next(item for item in catalog["tools"] if item["name"] == "write")
    digest = definition_digest(definition)
    extensions.store.set_tool_policy(identity, saved["id"], "write", schema_digest=digest, enabled=True, require_approval=True, risk="write")
    return saved, digest


def state(extensions, identity, saved):
    asset, config = extensions.mcp.asset(identity, saved["id"])
    return extensions.mcp.admission.view(identity, asset, config)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [429, 503])
async def test_tcp_ambiguous_write_failure_opens_circuit_without_replay(unreliable, extensions, identity, status):
    base, observed = unreliable
    saved, digest = await prepared(extensions, identity, base)
    observed["status"] = status
    kwargs = {"expected_digest": digest, "approval_requester": lambda _: "approve"}
    with pytest.raises(UpstreamError):
        await extensions.mcp.call_tool(identity, saved["id"], "write", {"value": 7}, **kwargs)
    assert observed["calls"] == observed["effects"] == 1
    assert state(extensions, identity, saved)["state"] == "open"
    with pytest.raises(McpBusy) as caught:
        await extensions.mcp.call_tool(identity, saved["id"], "write", {"value": 8}, **kwargs)
    assert caught.value.status_code == 503
    assert observed["calls"] == observed["effects"] == 1
    await anyio.sleep(1.1)
    observed["status"] = 200
    await extensions.mcp.call_tool(identity, saved["id"], "write", {"value": 9}, **kwargs)
    assert observed["calls"] == observed["effects"] == 2
    assert state(extensions, identity, saved)["state"] == "ready"


@pytest.mark.asyncio
async def test_tcp_sdk_timeout_counts_failure_without_replaying_effect(unreliable, extensions, identity):
    base, observed = unreliable
    saved, digest = await prepared(extensions, identity, base)
    observed["delay"] = 2
    with pytest.raises(UpstreamError):
        await extensions.mcp.call_tool(identity, saved["id"], "write", {"value": 7}, expected_digest=digest, approval_requester=lambda _: "approve")
    assert observed["calls"] == observed["effects"] == 1
    assert state(extensions, identity, saved)["state"] == "open"


@pytest.mark.asyncio
async def test_tcp_completion_timeout_is_sdk_failure_without_competing_local_timer(unreliable, extensions, identity):
    base, observed = unreliable
    saved, _digest = await prepared(extensions, identity, base)
    observed["complete_delay"] = 2
    with pytest.raises(UpstreamError):
        await extensions.mcp.complete(identity, saved["id"], "prompt", "suggestion", "name", "s")
    assert observed["completions"] == 1 and observed["effects"] == 0
    assert state(extensions, identity, saved)["state"] == "open"


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_kind", ["task", "flag"])
async def test_cancel_active_wire_call_releases_capacity_without_failure_or_replay(unreliable, extensions, identity, cancel_kind):
    base, observed = unreliable
    saved, digest = await prepared(extensions, identity, base, call_timeout=5)
    observed["delay"] = 3
    cancelled = [False]
    task = asyncio.create_task(extensions.mcp.call_tool(identity, saved["id"], "write", {"value": 1}, expected_digest=digest,
                                                       approval_requester=lambda _: "approve", cancelled=lambda: cancelled[0]))
    try:
        with anyio.fail_after(5):
            while not observed["effects"]:
                await anyio.sleep(0.01)
        if cancel_kind == "task":
            task.cancel()
        else:
            cancelled[0] = True
        with anyio.fail_after(5):
            result = (await asyncio.gather(task, return_exceptions=True))[0]
        assert isinstance(result, (asyncio.CancelledError, ExtensionPermissionError))
        view = state(extensions, identity, saved)
        assert view["active"] == view["waiting"] == view["failures"] == 0
        assert observed["calls"] == observed["effects"] == 1
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["cancel", "timeout", "binding", "credential", "template"])
async def test_queued_operation_never_sends_after_cancel_expiry_or_revocation(unreliable, extensions, identity, action):
    base, observed = unreliable
    saved, digest = await prepared(extensions, identity, base, queue_timeout=0.3 if action == "timeout" else 3)
    if action == "template":
        template = extensions.save_mcp(identity, name="shared", config=saved["config"], visibility="shared", admin=True)
        saved = extensions.clone_mcp(identity, template["id"], name="personal")
        catalog = await extensions.mcp.discover(identity, saved["id"])
        digest = definition_digest(catalog["tools"][0])
        extensions.store.set_tool_policy(identity, saved["id"], "write", schema_digest=digest, enabled=True, require_approval=True, risk="write")
    asset, config = extensions.mcp.asset(identity, saved["id"])
    admission = extensions.mcp.admission
    held = admission.begin(identity, asset, config, duration=20)
    generation = admission.claim(identity, asset, config, held, first=True)
    with extensions.store.connection() as sql:
        starts = sql.execute("SELECT starts FROM extension_mcp_health WHERE asset_id=?", (saved["id"],)).fetchone()[0]
    cancelled, allowed = [False], [True]
    def guard():
        if not allowed[0]:
            raise ExtensionPermissionError("synthetic binding revoked")
    task = asyncio.create_task(extensions.mcp.call_tool(identity, saved["id"], "write", {"value": 1}, expected_digest=digest,
                                                       approval_requester=lambda _: "approve", cancelled=lambda: cancelled[0], guard=guard))
    try:
        with anyio.fail_after(5):
            while admission.view(identity, asset, config)["waiting"] == 0:
                await anyio.sleep(0.01)
        if action == "cancel":
            task.cancel()
        elif action == "binding":
            allowed[0] = False
        elif action == "credential":
            extensions.vault.put(identity, saved["id"], {"synthetic": "synthetic"})
        elif action == "template":
            extensions.store.delete_asset(identity, template["id"], expected_version=template["version"], admin=True)
        result = (await asyncio.gather(task, return_exceptions=True))[0]
        assert isinstance(result, (asyncio.CancelledError, McpBusy, ExtensionConflict, ExtensionNotFound, ExtensionPermissionError))
        assert observed["calls"] == observed["effects"] == 0
        with extensions.store.connection() as sql:
            assert sql.execute("SELECT count(*) FROM extension_leases WHERE purpose='mcp-wait'").fetchone()[0] == 0
            assert sql.execute("SELECT starts FROM extension_mcp_health WHERE asset_id=?", (saved["id"],)).fetchone()[0] == starts
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        admission.finish(identity, asset, config, held, generation)


@pytest.mark.asyncio
async def test_tool_can_wait_when_all_personal_active_slots_and_activity_records_are_occupied(unreliable, extensions, identity):
    base, observed = unreliable
    saved, digest = await prepared(extensions, identity, base, max_concurrency=4, queue_timeout=0.3)
    asset, config = extensions.mcp.asset(identity, saved["id"])
    admission, activities = extensions.mcp.admission, McpActivities(extensions.store)
    held = [admission.begin(identity, asset, config, duration=20) for _ in range(4)]
    jobs = [activities.begin(identity, saved["id"], "tool", "write", {}) for _ in range(4)]
    try:
        with pytest.raises(McpBusy) as caught:
            await extensions.mcp.call_tool(identity, saved["id"], "write", {"value": 1}, expected_digest=digest, approval_requester=lambda _: "approve")
        assert caught.value.code == "queue_timeout"
        assert observed["effects"] == observed["calls"] == 0
        assert state(extensions, identity, saved)["waiting"] == 0
    finally:
        for ticket in held:
            admission.finish(identity, asset, config, ticket, ticket.generation)
        for job in jobs:
            activities.finish(identity, job, succeeded=False)


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["begin-wait", "begin-active", "claim-probe"])
async def test_native_cancel_during_committed_ticket_handoff_releases_exact_owner_without_send(unreliable, extensions, identity, monkeypatch, phase):
    base, observed = unreliable
    saved, _digest = await prepared(extensions, identity, base)
    asset, config = extensions.mcp.asset(identity, saved["id"])
    admission = extensions.mcp.admission
    held = admission.begin(identity, asset, config, duration=20) if phase != "begin-active" else None
    committed, release = threading.Event(), threading.Event()
    original_begin, original_claim = admission.begin, admission.claim
    probe_ready = [False]

    def begin(*args, **kwargs):
        ticket = original_begin(*args, **kwargs)
        if phase.startswith("begin"):
            committed.set()
            if not release.wait(10):
                raise RuntimeError("synthetic ticket handoff timed out")
        return ticket

    def claim(*args, **kwargs):
        generation = original_claim(*args, **kwargs)
        if probe_ready[0] and generation is not None:
            committed.set()
            if not release.wait(10):
                raise RuntimeError("synthetic probe handoff timed out")
        return generation

    monkeypatch.setattr(admission, "begin", begin)
    monkeypatch.setattr(admission, "claim", claim)

    async def execute():
        async with extensions.mcp.connect(identity, saved["id"]):
            pytest.fail("Cancelled ticket reached the network")

    task = asyncio.create_task(execute())
    try:
        if phase == "claim-probe":
            with anyio.fail_after(5):
                while admission.view(identity, asset, config)["waiting"] != 1:
                    await anyio.sleep(0.01)
            # Convert the already queued operation into the sole recovery
            # probe, then pause after its SQL promotion has committed.
            probe_ready[0] = True
            with extensions.store.connection(write=True) as sql:
                sql.execute("UPDATE extension_mcp_health SET failures=1,opened_until=1,retry_at=0,generation=generation+1 WHERE asset_id=?", (saved["id"],))
                sql.execute("DELETE FROM extension_leases WHERE lease_id=?", (held.token,))
        with anyio.fail_after(5):
            while not committed.is_set():
                await anyio.sleep(0.01)
        task.cancel()
        await anyio.sleep(0.02)
        task.cancel()  # Repeated native cancellation must not abandon SQL.
        release.set()
        with anyio.fail_after(5):
            result = (await asyncio.gather(task, return_exceptions=True))[0]
        assert isinstance(result, asyncio.CancelledError)
        view = admission.view(identity, asset, config)
        assert view["waiting"] == 0
        assert view["active"] == int(phase == "begin-wait")
        assert view["state"] == ("recovery_ready" if phase == "claim-probe" else "ready")
        assert observed["effects"] == observed["calls"] == 0
        with extensions.store.connection() as sql:
            starts = sql.execute("SELECT starts FROM extension_mcp_health WHERE asset_id=?", (saved["id"],)).fetchone()[0]
            assert starts == (3 if phase == "claim-probe" else 2)
    finally:
        release.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        if held:
            admission.finish(identity, asset, config, held, held.generation)


@pytest.mark.asyncio
async def test_native_cancel_keeps_schema_capacity_until_bounded_validator_has_cleaned_up(unreliable, extensions, identity, monkeypatch):
    from core.extensions import mcp_runtime
    base, observed = unreliable
    saved, digest = await prepared(extensions, identity, base, queue_capacity=0)
    started, release = threading.Event(), threading.Event()

    def validating(*_args):
        started.set()
        if not release.wait(10):
            raise RuntimeError("synthetic local validator deadline")
    monkeypatch.setattr(mcp_runtime, "validate_arguments", validating)
    options = {"expected_digest": digest, "approval_requester": lambda _: "approve"}
    task = asyncio.create_task(extensions.mcp.call_tool(identity, saved["id"], "write", {"value": 1}, **options))
    try:
        with anyio.fail_after(5):
            while not started.is_set():
                await anyio.sleep(0.01)
        task.cancel()
        await anyio.sleep(0.05)
        # A cancelled await must not release a slot while its thread's bounded
        # schema subprocess is still running/cleaning up.
        assert not task.done() and state(extensions, identity, saved)["active"] == 1
        with pytest.raises(McpBusy) as caught:
            await extensions.mcp.call_tool(identity, saved["id"], "write", {"value": 2}, **options)
        assert caught.value.code == "capacity"
        release.set()
        with anyio.fail_after(5):
            result = (await asyncio.gather(task, return_exceptions=True))[0]
        assert isinstance(result, asyncio.CancelledError)
        assert state(extensions, identity, saved)["active"] == state(extensions, identity, saved)["failures"] == 0
        assert observed["calls"] == observed["effects"] == 0
    finally:
        release.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_actual_oauth_refresh_preserves_admitted_health_and_start_count(peer, extensions, identity):
    base, _server, observed = peer
    saved = connection(extensions, identity, base, auth=True)
    await authorize(extensions, identity, saved, peer)
    await extensions.mcp.discover(identity, saved["id"])
    raw = json.loads(extensions.vault.get(identity, saved["id"], "oauth.tokens"))
    raw["expires_at"] = time.time() - 10
    # Test setup expires only the token, without changing its version baseline.
    extensions.vault.put(identity, saved["id"], {"oauth.tokens": json.dumps(raw)}, invalidate=False)
    with extensions.store.connection() as sql:
        before = sql.execute("SELECT starts,generation FROM extension_mcp_health WHERE asset_id=?", (saved["id"],)).fetchone()
    await extensions.mcp.discover(identity, saved["id"])
    assert observed["refreshes"] == 1
    current = extensions.store.get_asset(identity, saved["id"])
    with extensions.store.connection() as sql:
        after = sql.execute("SELECT starts,generation,credential_version FROM extension_mcp_health WHERE asset_id=?", (saved["id"],)).fetchone()
    assert after[0] == before[0] + 1 and after[1] == before[1] and after[2] == current["credential_version"]


@pytest.mark.asyncio
async def test_local_schema_refusal_and_cancellation_do_not_open_circuit(unreliable, extensions, identity):
    base, observed = unreliable
    saved, digest = await prepared(extensions, identity, base)
    for arguments, approval in (({"value": "bad"}, "approve"), ({"value": 1}, "reject")):
        with pytest.raises((ValueError, ExtensionPermissionError)):
            await extensions.mcp.call_tool(identity, saved["id"], "write", arguments, expected_digest=digest, approval_requester=lambda _: approval)
    assert state(extensions, identity, saved)["failures"] == 0
    assert observed["calls"] == observed["effects"] == 0
