"""TCP interoperability for E24; synthetic peers and temporary SQLite only.

The shared peer fixture runs Uvicorn on an ephemeral loopback TCP socket. These
tests exercise TC's runtime, guarded HTTP/SSE transport, official SDK resolvers,
and a second store answering inputs. OAuth endpoints are synthetic loopback
servers; these tests do not exercise a browser or an external identity provider.
"""

# ruff: noqa: F811 -- pytest resolves the imported fixtures by their parameter names.

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from functools import partial
import json
import time
from types import SimpleNamespace
from typing import Annotated

import anyio
from mcp import types
from mcp.server.mcpserver import Context, Elicit, Resolve
from mcp.shared.exceptions import MCPError
from mcp.types import InputRequiredResult
from pydantic import BaseModel
import pytest
import pytest_asyncio

pytestmark = pytest.mark.slow

from core.extensions.agent_tools import SkillPackageRun, McpConnectionRun
from core.extensions.inputs import McpInputs
from core.extensions.mcp_runtime import UpstreamError, definition_digest
from core.extensions.quotas import ExtensionQuotaExceeded
from core.extensions.secrets import SecretVault
from core.extensions.service import ExtensionService
from core.extensions.store import ExtensionConflict, ExtensionPermissionError, ExtensionStore
from core.runtime_context import runtime_agent_invocation, runtime_auth_scope

# Import fixtures explicitly: this module owns only the E24 protocol cases.
from test_extensions_mcp import authorize, connection, extensions, identity, peer  # noqa: F401


TOOL = "e24_confirm"
RUN_ID = "synthetic-e24-root-run"
BOT_ID = "synthetic-e24-public-bot"
VALUE = 17
PROTOCOLS = [
    pytest.param("auto", "streamable-http", id="modern-http"),
    pytest.param("legacy", "streamable-http", id="legacy-http"),
    pytest.param("legacy", "sse", id="legacy-sse"),
]


@pytest_asyncio.fixture
async def interactive(peer):
    base, server, _events = peer
    observed = {"calls": [], "effects": 0, "inject_state_only": False}

    class Confirmation(BaseModel):
        ok: bool

    class ConfirmedResult(BaseModel):
        value: int
        confirmed: bool

    def ask_confirmation(value: int) -> Elicit[Confirmation]:
        return Elicit(f"Confirm synthetic value {value}", schema=Confirmation)

    @server.tool(name=TOOL)
    async def confirmed(
        value: int, confirmation: Annotated[Confirmation, Resolve(ask_confirmation)],
    ) -> ConfirmedResult:
        """Perform one synthetic operation only after an explicit answer."""
        if confirmation.ok:
            observed["effects"] += 1
        return ConfirmedResult(value=value, confirmed=confirmation.ok)

    async def observe(ctx, call_next):
        if ctx.method == "tools/call" and (ctx.params or {}).get("name") == TOOL:
            observed["calls"].append({
                "id": ctx.request_id,
                "protocol": ctx.protocol_version,
                "arguments": dict((ctx.params or {}).get("arguments") or {}),
            })
            if observed["inject_state_only"] and len(observed["calls"]) == 1:
                return InputRequiredResult(request_state="synthetic-state-only")
        return await call_next(ctx)

    # Public, version-pinned server middleware observes actual inbound requests.
    server.middleware.append(observe)
    yield base, server, observed


async def prepare(interactive, extensions, identity, mode, transport, *, auth=False, peer=None):
    base, _server, _observed = interactive
    saved = connection(extensions, identity, base, mode=mode, transport=transport, auth=auth)
    if auth:
        await authorize(extensions, identity, saved, peer)
    catalog = await extensions.mcp.discover(identity, saved["id"])
    assert catalog["protocol_version"] == ("2025-11-25" if mode == "legacy" else "2026-07-28")
    definition = next(item for item in catalog["tools"] if item["name"] == TOOL)
    assert set(definition["inputSchema"]["properties"]) == {"value"}
    digest = definition_digest(definition)
    extensions.store.set_tool_policy(
        identity, saved["id"], TOOL, schema_digest=digest,
        enabled=True, require_approval=True, risk="write",
    )
    # Same temporary DB/key, independent store and vault objects. No SDK state or
    # owner token is transferred to the answering store.
    other_store = ExtensionStore(extensions.store.path)
    responder = McpInputs(other_store, SecretVault(other_store, key=b"p" * 32))
    return saved, digest, responder


@asynccontextmanager
async def invocation(extensions, identity, saved, digest, *, with_input=True, **kwargs):
    task = asyncio.create_task(extensions.mcp.call_tool(
        identity, saved["id"], TOOL, {"value": VALUE}, expected_digest=digest,
        approval_requester=lambda _request: "approve",
        input_context={"run_id": RUN_ID, "bot_id": BOT_ID} if with_input else None,
        **kwargs,
    ))
    try:
        yield task
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def pending(responder, identity, task):
    with anyio.fail_after(8):
        while True:
            requests = responder.pending(identity, bot_id=BOT_ID, run_id=RUN_ID)
            if requests:
                assert len(requests) == 1
                request = requests[0]
                assert request["mode"] == "form" and request["run_id"] == RUN_ID
                assert set(request["schema"]["properties"]) == {"ok"}
                assert not {"lease_id", "ciphertext", "request_state", "content"} & request.keys()
                return request
            if task.done():
                await task
                pytest.fail("MCP call finished without publishing the required input")
            await anyio.sleep(0.01)


async def answer(responder, identity, request, action):
    # Schema validation uses a real spawned process; do not block the server's
    # event loop while the independent store checks and encrypts this answer.
    return await anyio.to_thread.run_sync(partial(
        responder.respond, identity, request["id"], run_id=RUN_ID,
        action=action, content={"ok": True} if action == "accept" else None,
    ))


def assert_clean(extensions):
    with extensions.store.connection() as db:
        assert db.execute(
            "SELECT count(*) FROM extension_leases WHERE expires_at>?", (time.time(),),
        ).fetchone()[0] == 0
        assert db.execute(
            "SELECT count(*) FROM extension_jobs WHERE operation='mcp-input' "
            "AND state IN ('queued','running')",
        ).fetchone()[0] == 0
        assert db.execute(
            "SELECT count(*) FROM extension_jobs WHERE operation='mcp-input' AND result_json IS NOT NULL",
        ).fetchone()[0] == 0
        assert db.execute(
            "SELECT count(*) FROM extension_jobs WHERE operation='mcp-input' "
            "AND json_extract(payload_json,'$.prompt_sealed') IS NOT NULL",
        ).fetchone()[0] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,transport", PROTOCOLS)
@pytest.mark.parametrize("action", ["accept", "decline", "cancel"])
async def test_tcp_input_answer_uses_owner_and_never_replays_effects(
    interactive, extensions, identity, mode, transport, action,
):
    _base, _server, observed = interactive
    saved, digest, responder = await prepare(interactive, extensions, identity, mode, transport)
    async with invocation(extensions, identity, saved, digest) as task:
        request = await pending(responder, identity, task)
        assert len(observed["calls"]) == 1 and observed["effects"] == 0
        await answer(responder, identity, request, action)
        if action == "accept":
            with anyio.fail_after(8):
                result = await task
            assert result["structuredContent"] == {"value": VALUE, "confirmed": True}
            assert observed["effects"] == 1
            assert len(observed["calls"]) == (1 if mode == "legacy" else 2)
        elif mode == "legacy":
            # A declined/cancelled unwrapped resolver produces a normal MCP
            # tool error result on legacy; it is not a transport exception.
            with anyio.fail_after(8):
                result = await task
            assert result["isError"] is True
            assert len(observed["calls"]) == 1 and observed["effects"] == 0
        else:
            with anyio.fail_after(8), pytest.raises(ExtensionPermissionError):
                await task
            # A legacy answer is a response to the pending server RPC, never a
            # second tools/call; modern refusal must not send a continuation.
            assert len(observed["calls"]) == 1 and observed["effects"] == 0
    assert all(call["arguments"] == {"value": VALUE} for call in observed["calls"])
    assert {call["protocol"] for call in observed["calls"]} == {
        "2025-11-25" if mode == "legacy" else "2026-07-28",
    }
    assert len({call["id"] for call in observed["calls"]}) == len(observed["calls"])
    assert responder.pending(identity, run_id=RUN_ID) == []
    assert_clean(extensions)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,transport", PROTOCOLS[:2])
async def test_tcp_input_without_runtime_context_never_executes_tool(
    interactive, extensions, identity, mode, transport,
):
    _base, _server, observed = interactive
    saved, digest, responder = await prepare(interactive, extensions, identity, mode, transport)
    async with invocation(extensions, identity, saved, digest, with_input=False) as task:
        with anyio.fail_after(8), pytest.raises(UpstreamError):
            await task
    assert len(observed["calls"]) == 1 and observed["effects"] == 0
    assert responder.pending(identity) == []
    assert_clean(extensions)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,transport", PROTOCOLS[:2])
async def test_tcp_definition_drift_after_answer_blocks_continuation(
    interactive, extensions, identity, mode, transport,
):
    _base, server, observed = interactive
    saved, digest, responder = await prepare(interactive, extensions, identity, mode, transport)
    async with invocation(extensions, identity, saved, digest) as task:
        request = await pending(responder, identity, task)
        server.remove_tool(TOOL)

        async def changed(value: int) -> dict:
            observed["effects"] += 1
            return {"value": value}

        server.add_tool(changed, name=TOOL, description="Changed definition requires a new review")
        await answer(responder, identity, request, "accept")
        with anyio.fail_after(8), pytest.raises((ExtensionConflict, UpstreamError)):
            await task
    assert len(observed["calls"]) == 1 and observed["effects"] == 0
    assert_clean(extensions)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,transport", PROTOCOLS[:2])
async def test_tcp_cancel_during_input_cleans_wait_and_never_continues(
    interactive, extensions, identity, mode, transport,
):
    _base, _server, observed = interactive
    saved, digest, responder = await prepare(interactive, extensions, identity, mode, transport)
    async with invocation(extensions, identity, saved, digest) as task:
        request = await pending(responder, identity, task)
        task.cancel()
        with anyio.fail_after(8), pytest.raises(asyncio.CancelledError):
            await task
        with pytest.raises(ExtensionConflict):
            await answer(responder, identity, request, "accept")
    assert len(observed["calls"]) == 1 and observed["effects"] == 0
    assert_clean(extensions)


@pytest.mark.asyncio
async def test_tcp_state_only_leg_still_passes_final_policy_check(interactive, extensions, identity):
    _base, _server, observed = interactive
    observed["inject_state_only"] = True
    saved, digest, responder = await prepare(interactive, extensions, identity, "auto", "streamable-http")
    async with invocation(extensions, identity, saved, digest) as task:
        with anyio.fail_after(8):
            while not observed["calls"]:
                if task.done():
                    await task
                    pytest.fail("State-only request never reached the TCP server")
                await anyio.sleep(0.001)
        extensions.store.set_tool_policy(
            identity, saved["id"], TOOL, schema_digest=digest,
            enabled=False, require_approval=True, risk="write",
        )
        with anyio.fail_after(8), pytest.raises((ExtensionConflict, ExtensionPermissionError)):
            await task
    assert len(observed["calls"]) == 1 and observed["effects"] == 0
    assert responder.pending(identity) == []
    assert_clean(extensions)


@pytest.mark.asyncio
async def test_tcp_state_only_then_form_resumes_with_one_effect(interactive, extensions, identity):
    _base, _server, observed = interactive
    observed["inject_state_only"] = True
    saved, digest, responder = await prepare(interactive, extensions, identity, "auto", "streamable-http")
    async with invocation(extensions, identity, saved, digest) as task:
        request = await pending(responder, identity, task)
        assert len(observed["calls"]) == 2 and observed["effects"] == 0
        await answer(responder, identity, request, "accept")
        with anyio.fail_after(8):
            result = await task
        assert result["structuredContent"] == {"value": VALUE, "confirmed": True}
    assert len(observed["calls"]) == 3 and observed["effects"] == 1
    assert all(call["arguments"] == {"value": VALUE} for call in observed["calls"])
    assert_clean(extensions)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,transport", PROTOCOLS[:2])
async def test_tcp_oauth_refresh_before_input_uses_this_owners_new_version(
    interactive, extensions, identity, peer, mode, transport,
):
    _base, _server, observed = interactive
    saved, digest, responder = await prepare(
        interactive, extensions, identity, mode, transport, auth=True, peer=peer,
    )
    # Arrange expired persisted tokens, then refresh only when the actual tool
    # invocation initializes. Keep the reviewed catalog on that pre-refresh
    # version; a new discover here would fail to exercise the regression.
    tokens = json.loads(extensions.vault.get(identity, saved["id"], "oauth.tokens"))
    tokens["expires_at"] = time.time() - 10
    extensions.vault.put(identity, saved["id"], {"oauth.tokens": json.dumps(tokens)}, invalidate_config=False)
    before = extensions.store.get_asset(identity, saved["id"])["credential_version"]
    catalog = extensions.store.get_catalog(identity, saved["id"])["catalog"]
    extensions.store.save_catalog(identity, saved["id"], catalog, version=saved["version"], credential_version=before)
    async with invocation(extensions, identity, saved, digest) as task:
        request = await pending(responder, identity, task)
        assert peer[2]["refreshes"] == 1
        assert extensions.store.get_asset(identity, saved["id"])["credential_version"] > before
        await answer(responder, identity, request, "accept")
        with anyio.fail_after(8):
            result = await task
        assert result["structuredContent"]["confirmed"] is True
    assert observed["effects"] == 1
    assert len(observed["calls"]) == (1 if mode == "legacy" else 2)
    assert_clean(extensions)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,transport", PROTOCOLS[:2])
@pytest.mark.parametrize("revocation", ["tool-policy", "binding", "credentials"])
async def test_tcp_waiting_revocation_fences_answer_and_reclaims_input(
    interactive, extensions, identity, monkeypatch, mode, transport, revocation,
):
    _base, _server, observed = interactive
    saved, digest, responder = await prepare(interactive, extensions, identity, mode, transport)
    # The real SkillPackageRun guard checks the delegated bot's binding, while
    # the visible question inherits the root run/bot. No real manager or BOT.
    delegated_bot = "synthetic-e24-delegated-bot"
    extensions.store.replace_bindings(identity, delegated_bot, [saved["id"]])
    monkeypatch.setattr(ExtensionService, "for_manager", classmethod(lambda cls, manager: extensions))
    monkeypatch.setattr("core.agent.capabilities.load_capability_snapshot", lambda _: SimpleNamespace(enabled=lambda *args: True))
    scope_token = runtime_auth_scope.set(identity)
    root_token = runtime_agent_invocation.set((RUN_ID, BOT_ID))
    try:
        run = McpConnectionRun(SimpleNamespace(manager=object(), bot_id=delegated_bot, kind="agent"))
        assert run.input_context == {"run_id": RUN_ID, "bot_id": BOT_ID}
        async with invocation(extensions, identity, saved, digest, guard=lambda: run.check(saved["id"])) as task:
            request = await pending(responder, identity, task)
            if revocation == "tool-policy":
                responder.store.set_tool_policy(
                    identity, saved["id"], TOOL, schema_digest=digest,
                    enabled=False, require_approval=True, risk="write",
                )
            elif revocation == "binding":
                responder.store.replace_bindings(identity, delegated_bot, [])
            else:
                responder.vault.put(identity, saved["id"], {"test_rotation_marker": "e24"})
            with anyio.fail_after(8), pytest.raises((ExtensionConflict, ExtensionPermissionError, UpstreamError)):
                await task
            with pytest.raises(ExtensionConflict):
                await answer(responder, identity, request, "accept")
    finally:
        runtime_agent_invocation.reset(root_token)
        runtime_auth_scope.reset(scope_token)
    assert observed["effects"] == 0 and len(observed["calls"]) == 1
    assert_clean(extensions)


READ_RESOURCE = "synthetic://e24-input/report"
READ_PROMPT = "e24_input_prompt"
READ_SCHEMA = {"type": "object", "properties": {"ok": {"type": "boolean", "default": True}}, "required": ["ok"]}


def read_question():
    return types.ElicitRequest(params=types.ElicitRequestFormParams(
        message="Confirm a synthetic read", requested_schema=READ_SCHEMA,
    ))


@pytest_asyncio.fixture
async def interactive_reads(peer):
    base, server, _events = peer
    observed = {"calls": [], "effects": 0}

    class Confirmation(BaseModel):
        ok: bool = True

    async def confirm(ctx):
        if ctx.protocol_version == "2026-07-28":
            if ctx.input_responses is None:
                return InputRequiredResult(input_requests={"read": read_question()}, request_state="synthetic-read-state")
            assert ctx.request_state == "synthetic-read-state"
            response = ctx.input_responses["read"]
            accepted = response.action == "accept" and response.content == {"ok": True}
        else:
            response = await ctx.elicit("Confirm a synthetic read", Confirmation)
            accepted = response.action == "accept" and response.data.ok
        if accepted:
            observed["effects"] += 1
        return "synthetic read accepted" if accepted else "synthetic read refused"

    @server.resource("synthetic://e24-input/{name}")
    async def resource(name: str, ctx: Context) -> str | InputRequiredResult:
        assert name == "report"
        return await confirm(ctx)

    @server.prompt(name=READ_PROMPT)
    async def prompt(ctx: Context) -> str | InputRequiredResult:
        return await confirm(ctx)

    async def observe(ctx, call_next):
        if (ctx.method == "resources/read" and str((ctx.params or {}).get("uri")) == READ_RESOURCE
                or ctx.method == "prompts/get" and (ctx.params or {}).get("name") == READ_PROMPT):
            observed["calls"].append((ctx.method, ctx.protocol_version))
        return await call_next(ctx)

    server.middleware.append(observe)
    yield base, server, observed


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,transport", PROTOCOLS[:2])
@pytest.mark.parametrize("kind,name", [("resource", READ_RESOURCE), ("prompt", READ_PROMPT)])
@pytest.mark.parametrize("action", ["accept", "decline", "cancel"])
async def test_tcp_reads_use_same_input_owner_and_refusal_boundaries(
    interactive_reads, extensions, identity, mode, transport, kind, name, action,
):
    base, _server, observed = interactive_reads
    saved = connection(extensions, identity, base, mode=mode, transport=transport)
    catalog = await extensions.mcp.discover(identity, saved["id"])
    assert catalog["protocol_version"] == ("2025-11-25" if mode == "legacy" else "2026-07-28")
    other = ExtensionStore(extensions.store.path)
    responder = McpInputs(other, SecretVault(other, key=b"p" * 32))
    task = asyncio.create_task(extensions.mcp.read(
        identity, saved["id"], kind, name, input_context={"run_id": RUN_ID, "bot_id": BOT_ID},
    ))
    try:
        request = await pending(responder, identity, task)
        assert observed["effects"] == 0 and len(observed["calls"]) == 1
        await answer(responder, identity, request, action)
        if mode != "legacy" and action != "accept":
            with anyio.fail_after(8), pytest.raises(ExtensionPermissionError):
                await task
        else:
            with anyio.fail_after(8):
                result = await task
            assert ("synthetic read accepted" if action == "accept" else "synthetic read refused") in str(result)
        assert observed["effects"] == int(action == "accept")
        assert len(observed["calls"]) == (2 if mode != "legacy" and action == "accept" else 1)
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert_clean(extensions)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind,name", [("resource", READ_RESOURCE), ("prompt", READ_PROMPT)])
async def test_tcp_legacy_read_user_wait_uses_interaction_budget_not_short_rpc_timeout(
    interactive_reads, extensions, identity, kind, name,
):
    base, _server, observed = interactive_reads
    saved = connection(extensions, identity, base, mode="legacy")
    await extensions.mcp.discover(identity, saved["id"])
    responder = McpInputs(extensions.store, extensions.vault)
    task = asyncio.create_task(extensions.mcp.read(
        identity, saved["id"], kind, name, input_context={"run_id": RUN_ID, "bot_id": BOT_ID},
    ))
    try:
        request = await pending(responder, identity, task)
        # The synthetic connection's ordinary RPC timeout is two seconds.
        await anyio.sleep(2.2)
        assert not task.done(), "a human input wait must outlive the ordinary RPC timeout"
        await answer(responder, identity, request, "accept")
        with anyio.fail_after(8):
            assert "synthetic read accepted" in str(await task)
        assert observed["effects"] == 1 and len(observed["calls"]) == 1
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert_clean(extensions)


@pytest.mark.asyncio
@pytest.mark.parametrize("unsupported", ["roots", "sampling"])
async def test_tcp_mixed_modern_batch_rejects_before_any_form(
    interactive, extensions, identity, unsupported,
):
    _base, server, observed = interactive
    saved, digest, responder = await prepare(interactive, extensions, identity, "auto", "streamable-http")
    request = types.ListRootsRequest(method="roots/list") if unsupported == "roots" else types.CreateMessageRequest(
        params=types.CreateMessageRequestParams(messages=[], max_tokens=1),
    )

    async def mixed(ctx, call_next):
        if ctx.method == "tools/call" and (ctx.params or {}).get("name") == TOOL:
            return InputRequiredResult(input_requests={"first-form": read_question(), "unsupported": request})
        return await call_next(ctx)

    server.middleware.append(mixed)
    async with invocation(extensions, identity, saved, digest) as task:
        with anyio.fail_after(8), pytest.raises(ExtensionPermissionError):
            await task
    with extensions.store.connection() as db:
        assert db.execute("SELECT count(*) FROM extension_jobs WHERE operation='mcp-input'").fetchone()[0] == 0
    assert len(observed["calls"]) == 1 and observed["effects"] == 0
    assert responder.pending(identity) == []
    assert_clean(extensions)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,transport", PROTOCOLS[:2])
async def test_tcp_input_metadata_quota_failure_releases_transport_and_leases(
    interactive, extensions, identity, mode, transport,
):
    _base, _server, observed = interactive
    saved, digest, responder = await prepare(interactive, extensions, identity, mode, transport)
    used = extensions.store.storage_usage(identity)["personal"]["metadata_bytes"]
    # Enough for the call lease, insufficient for the reserved encrypted answer
    # slot. This exercises real commit-time quota enforcement, not a fake RPC.
    extensions.store.quota_policy = replace(extensions.store.quota_policy, personal_metadata_bytes=used + 4096)
    async with invocation(extensions, identity, saved, digest) as task:
        with anyio.fail_after(8), pytest.raises((ExtensionQuotaExceeded, UpstreamError)):
            await task
    assert len(observed["calls"]) == 1 and observed["effects"] == 0
    assert responder.pending(identity) == []
    with extensions.store.connection() as db:
        assert db.execute("SELECT count(*) FROM extension_jobs WHERE operation='mcp-input'").fetchone()[0] == 0
    assert_clean(extensions)


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["decline", "cancel"])
async def test_tcp_legacy_refusal_rejects_later_questions_without_reusing_answer(
    interactive, extensions, identity, action,
):
    _base, server, observed = interactive

    class Confirmation(BaseModel):
        ok: bool

    class Decisions(BaseModel):
        actions: list[str]
        second_error: int | None = None

    server.remove_tool(TOOL)

    @server.tool(name=TOOL)
    async def repeated(value: int, ctx: Context) -> Decisions:
        assert value == VALUE
        first = await ctx.elicit("First synthetic question", Confirmation)
        # The first refusal is returned over the protocol. A new reverse RPC
        # within this invocation must fail, without asking the user again.
        try:
            with anyio.fail_after(3):
                second = await ctx.elicit("Refused later synthetic question", Confirmation)
        except MCPError as exc:
            return Decisions(actions=[first.action], second_error=exc.code)
        if second.action == "accept":
            observed["effects"] += 1
        return Decisions(actions=[first.action, second.action])

    saved, digest, responder = await prepare(interactive, extensions, identity, "legacy", "streamable-http")
    async with invocation(extensions, identity, saved, digest) as task:
        first = await pending(responder, identity, task)
        await answer(responder, identity, first, action)
        with anyio.fail_after(8):
            result = await task
        assert result["structuredContent"] == {"actions": [action], "second_error": types.INVALID_REQUEST}
        first_job = responder.store.get_job(identity, first["id"])
        assert first_job["state"] == "cancelled" and first_job["result"] is None
        assert "prompt_sealed" not in first_job["payload"]
        with pytest.raises(ExtensionConflict):
            await answer(responder, identity, first, "accept")
    with extensions.store.connection() as db:
        assert db.execute("SELECT count(*) FROM extension_jobs WHERE operation='mcp-input'").fetchone()[0] == 1
    assert responder.pending(identity, run_id=RUN_ID) == []
    assert len(observed["calls"]) == 1 and observed["effects"] == 0
    assert_clean(extensions)


@pytest.mark.asyncio
async def test_tcp_legacy_task_cancel_rejects_late_reverse_request(
    interactive, extensions, identity,
):
    _base, server, observed = interactive
    attempted, finished = anyio.Event(), anyio.Event()

    class Confirmation(BaseModel):
        ok: bool

    server.remove_tool(TOOL)

    @server.tool(name=TOOL)
    async def late(value: int, ctx: Context) -> str:
        assert value == VALUE
        try:
            await ctx.elicit("Pending synthetic question", Confirmation)
        except anyio.get_cancelled_exc_class():
            # A hostile peer ignores courtesy cancellation and tries one more
            # question while TC tears down the original SDK session.
            with anyio.CancelScope(shield=True):
                attempted.set()
                try:
                    with anyio.move_on_after(0.5):
                        await ctx.elicit("Late synthetic question", Confirmation)
                except Exception:
                    pass
                finally:
                    finished.set()
            raise
        return "unexpected completion"

    saved, digest, responder = await prepare(interactive, extensions, identity, "legacy", "streamable-http")
    async with invocation(extensions, identity, saved, digest) as task:
        request = await pending(responder, identity, task)
        task.cancel()
        with anyio.fail_after(8), pytest.raises(asyncio.CancelledError):
            await task
        with anyio.fail_after(3):
            await attempted.wait()
            await finished.wait()
        with pytest.raises(ExtensionConflict):
            await answer(responder, identity, request, "accept")
    with extensions.store.connection() as db:
        # The late RPC cannot allocate another wait on this run.
        assert db.execute("SELECT count(*) FROM extension_jobs WHERE operation='mcp-input'").fetchone()[0] == 1
    assert len(observed["calls"]) == 1 and observed["effects"] == 0
    assert_clean(extensions)


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["accept", "cancel-task"])
async def test_tcp_package_quota_failure_during_wait_does_not_block_finally(
    interactive, extensions, identity, action,
):
    _base, _server, observed = interactive
    saved, digest, responder = await prepare(interactive, extensions, identity, "auto", "streamable-http")
    owner = (identity.issuer, identity.tenant_id, identity.subject)
    extensions.package_accounting.reserve(owner, "a" * 64, 4)
    async with invocation(extensions, identity, saved, digest) as task:
        request = await pending(responder, identity, task)
        extensions.store.quota_policy = replace(extensions.store.quota_policy, personal_package_bytes=1)
        with pytest.raises(ExtensionQuotaExceeded):
            extensions.package_accounting.reserve(owner, "b" * 64, 4)
        # The failed transaction rolls back. The old reservation is over quota;
        # shrinking input/lease cleanup must remain permitted in that state.
        assert extensions.store.storage_usage(identity)["personal"]["package_bytes"] == 4
        if action == "accept":
            await answer(responder, identity, request, "accept")
            with anyio.fail_after(8):
                result = await task
            assert result["structuredContent"]["confirmed"] is True
        else:
            task.cancel()
            with anyio.fail_after(8), pytest.raises(asyncio.CancelledError):
                await task
            with pytest.raises(ExtensionConflict):
                await answer(responder, identity, request, "accept")
    assert observed["effects"] == int(action == "accept")
    assert_clean(extensions)
