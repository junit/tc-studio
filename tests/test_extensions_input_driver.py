import asyncio

import anyio
from mcp import types
import pytest

from core.extensions.inputs import McpInputs
from core.extensions.interaction import MAX_ROUNDS, McpInteraction
from core.extensions.bundles import BundleStore
from core.extensions.secrets import SecretVault
from core.extensions.service import ExtensionService
from core.extensions.store import ExtensionConflict, ExtensionPermissionError, ExtensionStore
from core.runtime_context import AuthScope

SCOPE = AuthScope("issuer", "tenant", "alice")
SCHEMA = {"type": "object", "properties": {"ready": {"type": "boolean"}}, "required": ["ready"]}


@pytest.fixture
def driver(tmp_path):
    store = ExtensionStore(str(tmp_path / "facts.db"))
    inputs = McpInputs(store, SecretVault(store, key=b"d" * 32))
    service = ExtensionService(store, BundleStore(tmp_path / "blobs"), inputs.vault)
    asset = service.save_mcp(SCOPE, name="synthetic", config={"url": "https://synthetic.example/mcp"})
    return McpInteraction(inputs, SCOPE, asset["id"], {"run_id": "run-one", "bot_id": "public"}, lambda: None)


def question(state="opaque-state"):
    return types.InputRequiredResult(input_requests={"user": types.ElicitRequest(params=types.ElicitRequestFormParams(message="Ready?", requested_schema=SCHEMA))}, request_state=state)


async def answer(driver, action="accept"):
    with anyio.fail_after(5):
        while not (requests := driver.inputs.pending(SCOPE)):
            await anyio.sleep(0.01)
        record = requests[0]
        await anyio.to_thread.run_sync(lambda: driver.inputs.respond(SCOPE, record["id"], run_id="run-one", action=action,
                                                                     content={"ready": False} if action == "accept" else None))
        return record


@pytest.mark.asyncio
async def test_modern_explicit_driver_echoes_state_and_preserves_false_once(driver):
    calls, checks = [], []
    async def verify():
        checks.append(True)
    driver.verifier = verify
    async def operation(responses, state):
        calls.append((responses, state))
        return question() if len(calls) == 1 else types.CallToolResult(content=[types.TextContent(type="text", text="done")])
    answering = asyncio.create_task(answer(driver))
    result = await driver.drive(operation)
    await answering
    assert result.content[0].text == "done"
    assert calls[0] == (None, None)
    assert calls[1][1] == "opaque-state"
    assert calls[1][0]["user"].content == {"ready": False}
    assert len(calls) == 2 and len(checks) == 3
    assert driver.inputs.pending(SCOPE) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["decline", "cancel"])
async def test_modern_decline_or_cancel_never_sends_a_continuation(driver, action):
    calls = []
    async def operation(responses, state):
        calls.append(True)
        return question()
    answering = asyncio.create_task(answer(driver, action))
    with pytest.raises(ExtensionPermissionError):
        await driver.drive(operation)
    await answering
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_state_only_retries_are_guarded_without_any_callback(driver):
    allowed, calls = [True], []
    def check():
        if not allowed[0]:
            raise ExtensionPermissionError("revoked")
    driver.check = check
    async def operation(responses, state):
        calls.append(True)
        allowed[0] = False
        return types.InputRequiredResult(request_state="state-only")
    with pytest.raises(ExtensionPermissionError):
        await driver.drive(operation)
    assert len(calls) == 1 and driver.requests == 0


@pytest.mark.asyncio
async def test_cancelled_owner_rejects_reverse_rpc_during_sdk_cancellation_drain(driver):
    entered, draining, finish = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def operation(_responses, _state):
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            # The SDK sends a courtesy cancellation before it propagates the
            # owner's CancelledError. Reverse RPC handlers still run meanwhile.
            draining.set()
            await finish.wait()
            raise

    owner = asyncio.create_task(driver.drive(operation))
    try:
        await entered.wait()
        owner.cancel()
        await draining.wait()
        assert driver.started, "Exercise the window before drive.finally"
        with anyio.fail_after(1):
            response = await driver.elicit(None, types.ElicitRequestFormParams(message="Too late", requested_schema=SCHEMA))
        assert isinstance(response, types.ErrorData) and response.code == types.INVALID_REQUEST
        assert driver.inputs.pending(SCOPE) == [] and driver.requests == 0
    finally:
        finish.set()
        with pytest.raises(asyncio.CancelledError):
            await owner


@pytest.mark.asyncio
async def test_round_limit_and_oversize_state_do_not_keep_polling(driver):
    calls = []
    async def operation(responses, state):
        calls.append(True)
        return types.InputRequiredResult(request_state="state-only")
    with pytest.raises(ExtensionPermissionError):
        await driver.drive(operation)
    assert len(calls) == MAX_ROUNDS + 1
    async def too_large(responses, state):
        return types.InputRequiredResult(request_state="x" * (16 * 1024 + 1))
    with pytest.raises(ValueError):
        await driver.drive(too_large)
    assert driver.inputs.pending(SCOPE) == []


@pytest.mark.asyncio
async def test_unsupported_input_batch_is_refused_before_presenting_any_form(driver):
    result = question()
    result.input_requests["roots"] = types.ListRootsRequest(method="roots/list")
    async def operation(responses, state):
        return result
    with pytest.raises(ExtensionPermissionError):
        await driver.drive(operation)
    assert driver.inputs.pending(SCOPE) == []


@pytest.mark.asyncio
async def test_cancelling_wait_clears_input_and_never_resumes_remote_call(driver):
    calls = []
    async def operation(responses, state):
        calls.append(True)
        return question()
    task = asyncio.create_task(driver.drive(operation))
    with anyio.fail_after(5):
        while not (records := driver.inputs.pending(SCOPE)):
            await anyio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    record = driver.inputs._job(SCOPE, records[0]["id"])
    assert record["state"] == "cancelled" and record["result"] is None
    with pytest.raises(ExtensionConflict):
        driver.inputs.respond(SCOPE, record["id"], run_id="run-one", action="accept", content={"ready": True})
    assert len(calls) == 1
