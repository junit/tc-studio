"""Roots/sampling permission tests; only temporary facts and synthetic providers."""

import asyncio
import json
import multiprocessing
from types import SimpleNamespace

import anyio
from mcp import types
import pytest

from core.extensions.bundles import BundleStore
from core.extensions.config import McpConfig
from core.extensions.inputs import McpInputs
from core.extensions.interaction import McpInteraction
from core.extensions.sampling import ConfiguredSampler, checked_sample, reserve_sample
from core.extensions.secrets import SecretVault
from core.extensions.service import ExtensionService
from core.extensions.store import ExtensionConflict, ExtensionNotFound, ExtensionPermissionError, ExtensionStore
from core.runtime_context import AuthScope

SCOPE = AuthScope("synthetic-issuer", "tenant", "alice")
CONTEXT = {"run_id": "synthetic-resource-run", "bot_id": "public-bot"}


def sample_params(**kwargs):
    return types.CreateMessageRequestParams(messages=[types.SamplingMessage(role="user", content=types.TextContent(type="text", text="Synthetic prompt"))], max_tokens=64, **kwargs)


class SyntheticSampler:
    model = "synthetic-model"

    def __init__(self):
        self.calls = []
        self.active = True
        self.started = asyncio.Event()
        self.slow = False
        self.stopped = False

    def check(self):
        if not self.active:
            raise ExtensionConflict("synthetic model revoked")

    async def sample(self, request):
        self.calls.append(request)
        self.started.set()
        try:
            if self.slow:
                await asyncio.Event().wait()
            return {"text": "Synthetic answer", "model": self.model, "stop_reason": "endTurn"}
        finally:
            self.stopped = True


@pytest.fixture
def resource_driver(tmp_path):
    store = ExtensionStore(str(tmp_path / "facts.db"))
    vault = SecretVault(store, key=b"r" * 32)
    service = ExtensionService(store, BundleStore(tmp_path / "blobs"), vault)
    config = {"url": "https://synthetic.example/mcp", "roots_enabled": True,
              "roots": [{"name": "Remote workspace", "uri": "file:///projects/synthetic"}], "sampling_enabled": True}
    asset = service.save_mcp(SCOPE, name="synthetic resources", config=config)
    sampler = SyntheticSampler()
    driver = McpInteraction(McpInputs(store, vault), SCOPE, asset["id"], CONTEXT, lambda: None,
                            config=McpConfig.model_validate(config), sampler_factory=lambda: sampler)
    return driver, sampler, service


async def respond(driver, task, *, actions=None, inspect=None):
    seen = []
    with anyio.fail_after(10):
        while not task.done():
            pending = driver.inputs.pending(SCOPE)
            if pending:
                record = pending[0]
                if inspect:
                    inspect(record)
                action = (actions or {}).get(record["mode"], "accept")
                driver.inputs.respond(SCOPE, record["id"], run_id=CONTEXT["run_id"], action=action)
                seen.append(record)
            await anyio.sleep(0.01)
    return seen


async def run_request(driver, request):
    responses_seen = []
    async def operation(responses, state):
        responses_seen.append(responses)
        if responses is None:
            return types.InputRequiredResult(input_requests={"resource": request}, request_state="synthetic-state")
        assert state == "synthetic-state"
        return types.CallToolResult(content=[types.TextContent(type="text", text="done")])
    return await driver.drive(operation), responses_seen


@pytest.mark.asyncio
async def test_roots_shares_only_confirmed_configured_uris_without_filesystem_access(resource_driver, monkeypatch):
    driver, sampler, _ = resource_driver
    import builtins
    original = builtins.open
    def no_host_file(file, *args, **kwargs):
        assert "projects/synthetic" not in str(file)
        return original(file, *args, **kwargs)
    monkeypatch.setattr(builtins, "open", no_host_file)
    task = asyncio.create_task(run_request(driver, types.ListRootsRequest()))
    seen = await respond(driver, task)
    _result, calls = await task
    assert [item["mode"] for item in seen] == ["roots"]
    roots = calls[1]["resource"].roots
    assert [str(root.uri) for root in roots] == ["file:///projects/synthetic"]
    assert not sampler.calls


@pytest.mark.asyncio
@pytest.mark.parametrize("refuse", [None, "sampling", "sampling-result"])
async def test_sampling_requires_separate_input_and_output_consent_and_erases_payloads(resource_driver, refuse):
    driver, sampler, _ = resource_driver
    task = asyncio.create_task(run_request(driver, types.CreateMessageRequest(params=sample_params())))
    seen = await respond(driver, task, actions={refuse: "decline"} if refuse else None)
    if refuse:
        with pytest.raises(ExtensionPermissionError):
            await task
    else:
        _result, calls = await task
        assert calls[1]["resource"].content.text == "Synthetic answer"
        assert calls[1]["resource"].model == "synthetic-model"
    assert len(sampler.calls) == (0 if refuse == "sampling" else 1)
    assert [item["mode"] for item in seen] == (["sampling"] if refuse == "sampling" else ["sampling", "sampling-result"])
    if sampler.calls:
        assert sampler.calls == [{"messages": [{"role": "user", "content": "Synthetic prompt"}], "max_tokens": 64}]
    with driver.inputs.store.connection() as db:
        raw = [dict(row) for row in db.execute("SELECT * FROM extension_jobs WHERE operation='mcp-input'")]
    assert all(row["result_json"] is None and 'prompt_sealed' not in row["payload_json"] for row in raw)
    assert "Synthetic prompt" not in json.dumps(raw) and "Synthetic answer" not in json.dumps(raw)


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", [AuthScope("other", "tenant", "alice"), AuthScope(SCOPE.issuer, "other", "alice"), AuthScope(SCOPE.issuer, "tenant", "bob")])
async def test_resource_consent_full_identity_and_run_cannot_be_bypassed(resource_driver, scope):
    driver, _sampler, _ = resource_driver
    task = asyncio.create_task(run_request(driver, types.ListRootsRequest()))
    def inspect(record):
        assert driver.inputs.pending(scope) == []
        with pytest.raises(ExtensionNotFound):
            driver.inputs.respond(scope, record["id"], run_id=CONTEXT["run_id"], action="accept")
        with pytest.raises(ExtensionNotFound):
            driver.inputs.respond(SCOPE, record["id"], run_id="other-run", action="accept")
        with pytest.raises(ValueError):
            driver.inputs.respond(SCOPE, record["id"], run_id=CONTEXT["run_id"], action="accept", content={"roots": [{"uri": "file:///etc"}]})
    await respond(driver, task, inspect=inspect)
    await task


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["cancel", "revoke", "model-change"])
async def test_inflight_sampling_is_cancelled_and_never_publishes_output(resource_driver, kind):
    driver, sampler, _ = resource_driver
    sampler.slow = True
    revoked = False
    def check():
        if revoked:
            raise ExtensionPermissionError("synthetic revoked")
    driver.check = check
    task = asyncio.create_task(run_request(driver, types.CreateMessageRequest(params=sample_params())))
    with anyio.fail_after(5):
        while not (records := driver.inputs.pending(SCOPE)):
            await anyio.sleep(0.01)
        driver.inputs.respond(SCOPE, records[0]["id"], run_id=CONTEXT["run_id"], action="accept")
        await sampler.started.wait()
        if kind == "cancel":
            task.cancel()
        elif kind == "revoke":
            revoked = True
        else:
            sampler.active = False
        result = await asyncio.gather(task, return_exceptions=True)
    assert isinstance(result[0], BaseException) and sampler.stopped
    assert driver.inputs.pending(SCOPE) == []
    with driver.inputs.store.connection() as db:
        assert db.execute("SELECT count(*) FROM extension_leases WHERE purpose='mcp-sampling'").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM extension_leases WHERE purpose='sampling-window'").fetchone()[0] == 1


@pytest.mark.parametrize("kwargs", [
    {"include_context": "allServers"}, {"metadata": {}}, {"tools": []}, {"tool_choice": types.ToolChoice(mode="none")},
    {"temperature": float("nan")}, {"stop_sequences": [""]}, {"system_prompt": "x" * (12 * 1024)},
])
def test_sampling_rejects_context_tools_metadata_invalid_bounds(kwargs):
    with pytest.raises((ValueError, PermissionError)):
        checked_sample(sample_params(**kwargs), 1024)


@pytest.mark.parametrize("uri", ["file://host/path", "https://host/path", "file:///a/../b", "file:///a/%2e%2e/b", "file:///a?token=x", "file:///a#fragment", "file:///a%00b", "file:///a%252fb", "file:///a\\b"])
def test_roots_canonical_uri_validation(uri):
    with pytest.raises(ValueError):
        McpConfig(url="https://synthetic.example/mcp", roots=[{"uri": uri}])


def test_public_template_never_enables_personal_resource_permissions(resource_driver):
    _driver, _sampler, service = resource_driver
    with pytest.raises(ValueError):
        service.save_mcp(SCOPE, name="shared", visibility="shared", admin=True, config={"url": "https://synthetic.example/mcp", "sampling_enabled": True})
    shared = service.save_mcp(SCOPE, name="shared", visibility="shared", admin=True, config={"url": "https://synthetic.example/mcp"})
    personal = service.clone_mcp(SCOPE, shared["id"], name="Alice")
    assert not personal["config"]["sampling_enabled"] and not personal["config"]["roots_enabled"]
    personal = service.save_mcp(SCOPE, name="Alice", asset_id=personal["id"], expected_version=personal["version"], config={**personal["config"], "sampling_enabled": True})
    assert personal["config"]["sampling_enabled"]
    assert not service.store.get_asset(SCOPE, shared["id"])["config"]["sampling_enabled"]


def _reserve_worker(path, start, results):
    store = ExtensionStore(path)
    start.wait(5)
    successes = 0
    for _ in range(8):
        try:
            reserve_sample(store, SCOPE)
            successes += 1
        except ExtensionConflict:
            pass
    results.put(successes)


def test_sampling_rolling_budget_survives_two_real_workers_and_new_store(resource_driver):
    driver, _, _ = resource_driver
    mp = multiprocessing.get_context("spawn")
    start, results = mp.Event(), mp.Queue()
    workers = [mp.Process(target=_reserve_worker, args=(driver.inputs.store.path, start, results)) for _ in range(2)]
    try:
        for worker in workers:
            worker.start()
        start.set()
        assert sum(results.get(timeout=15) for _ in workers) == 8
        for worker in workers:
            worker.join(10)
            assert worker.exitcode == 0
        with pytest.raises(ExtensionConflict):
            reserve_sample(ExtensionStore(driver.inputs.store.path), SCOPE)
        reserve_sample(ExtensionStore(driver.inputs.store.path), AuthScope("different-issuer", SCOPE.tenant_id, SCOPE.subject))
    finally:
        for worker in workers:
            if worker.is_alive():
                worker.kill()
            worker.join(5)
        results.close()


def test_host_model_configuration_change_fences_sampling():
    cfg = {"provider": "custom", "model_name": "synthetic-model", "base_url": "https://synthetic.example/v1", "api_key": "synthetic-provider-only-key"}
    sampler = ConfiguredSampler(lambda: SimpleNamespace(model_dump=lambda: dict(cfg)))
    assert sampler.model == "synthetic-model"
    sampler.check()
    cfg["api_key"] = "synthetic-rotated-key"
    with pytest.raises(ExtensionConflict):
        sampler.check()


@pytest.mark.asyncio
async def test_three_samples_in_mixed_batch_reject_before_any_consent(resource_driver):
    driver, sampler, _ = resource_driver
    async def operation(_responses, _state):
        return types.InputRequiredResult(input_requests={"root": types.ListRootsRequest(), **{f"s{number}": types.CreateMessageRequest(params=sample_params()) for number in range(3)}})
    with pytest.raises(ExtensionPermissionError):
        await driver.drive(operation)
    assert driver.inputs.pending(SCOPE) == [] and not sampler.calls


@pytest.mark.asyncio
async def test_legacy_denied_resource_request_cannot_ask_again_in_same_invocation(resource_driver):
    driver, _sampler, _ = resource_driver
    driver.config = McpConfig(url="https://synthetic.example/mcp")
    async def operation(_responses, _state):
        result = await driver.roots(object())
        assert isinstance(result, types.ErrorData) and result.code == types.INVALID_REQUEST
        result = await driver.elicit(None, types.ElicitRequestFormParams(message="Try again", requested_schema={"type": "object", "properties": {}}))
        assert isinstance(result, types.ErrorData) and result.code == types.INVALID_REQUEST
        return types.CallToolResult(content=[])
    await driver.drive(operation)
    assert driver.inputs.pending(SCOPE) == []


def test_sampling_cross_connection_attempt_budget_expires_but_is_not_refunded(resource_driver, monkeypatch):
    driver, _, _ = resource_driver
    clock = [10000.0]
    monkeypatch.setattr("core.extensions.sampling.time.time", lambda: clock[0])
    for _ in range(8):
        reserve_sample(driver.inputs.store, SCOPE)
    with pytest.raises(ExtensionConflict):
        reserve_sample(ExtensionStore(driver.inputs.store.path), SCOPE)
    clock[0] += 60
    reserve_sample(ExtensionStore(driver.inputs.store.path), SCOPE)
    with driver.inputs.store.connection() as db:
        assert db.execute("SELECT count(*) FROM extension_leases WHERE purpose='sampling-window'").fetchone()[0] == 1
