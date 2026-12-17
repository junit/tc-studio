"""Runtime review probes with synthetic SQLite, clocks, transports and Docker."""

from contextlib import asynccontextmanager
import json
import logging
import socket
import threading
import time
from types import SimpleNamespace
from typing import get_args

import anyio
import httpx2
from mcp import types
import pytest

from core.extensions import mcp_runtime as runtime_module
from core.extensions import machine_auth as machine_module
from core.extensions import stdio as stdio_module
from core.extensions.config import McpConfig
from core.extensions.mcp_failures import McpFeedback
from core.extensions.mcp_runtime import McpRuntime, UpstreamError, definition_digest
from core.extensions.network import (
    GuardedTransport, NetworkPolicy, NetworkPolicyError, NetworkResolutionError,
    _BoundedStream,
)
from core.extensions.observation_store import WATCH_SECONDS
from core.extensions.store import ExtensionConflict, ExtensionPermissionError, ExtensionStore
from core.runtime_context import AuthScope


@pytest.fixture
def runtime_probe(tmp_path, monkeypatch):
    store = ExtensionStore(str(tmp_path / "runtime-review.db"))
    scope = AuthScope("review-issuer", "review-tenant", "alice")
    template = store.save_asset(scope, kind="stdio_template", visibility="shared", admin=True,
                                name="fake container", config={
                                    "image": "sha256:" + "a" * 64,
                                    "command": ["/synthetic/server"], "network": "none",
                                })
    config = McpConfig(transport="stdio", stdio_template_id=template["id"],
                       stdio_template_version=template["version"], failure_threshold=1)
    asset = store.save_asset(scope, kind="mcp", name="runtime probe", config=config.model_dump())
    state = SimpleNamespace(store=store, scope=scope, asset=asset, config=config,
                            runtime=McpRuntime(store, None), containers={}, removed=[],
                            now=1000.0, connect_error=None, list_error=None, errors=[],
                            tools=None, prompts=None, resources=None, templates=None, rpc_calls=0, rpc_result=None)
    original_record = McpFeedback.record

    def record(feedback, error, **kwargs):
        state.errors.append(error)
        original_record(feedback, error, **kwargs)

    monkeypatch.setattr(McpFeedback, "record", record)
    monkeypatch.setenv("TC_STUDIO_EXTENSION_DOCKER_ENABLED", "true")
    monkeypatch.setattr(stdio_module.shutil, "which", lambda _name: "/fake/docker")
    monkeypatch.setattr(stdio_module, "time", SimpleNamespace(time=lambda: state.now))

    @asynccontextmanager
    async def fake_stdio(parameters, **_kwargs):
        args = parameters.args
        name = args[args.index("--name") + 1]
        labels = dict(args[i + 1].split("=", 1) for i, value in enumerate(args) if value == "--label")
        state.containers[name] = labels
        yield None, None

    async def docker(arguments, **_kwargs):
        if arguments[1:3] == ["image", "inspect"]:
            output = b""
        elif arguments[1] == "ps":
            output = "\n".join(state.containers).encode()
        elif arguments[1] == "inspect":
            output = json.dumps(state.containers[arguments[2]]).encode()
        else:
            assert arguments[1:3] == ["rm", "-f"]
            state.removed.append(arguments[3])
            state.containers.pop(arguments[3], None)
            output = b""
        return SimpleNamespace(returncode=0, stdout=output)

    class Client:
        def __init__(self, transport, **_kwargs):
            self.transport = transport
            self.server_capabilities = SimpleNamespace(tools=True, resources=False, prompts=False)
            self.protocol_version = "2026-07-28"
            self.server_info = types.Implementation(name="fake", version="1")
            self.session = self

        async def __aenter__(self):
            if state.connect_error:
                raise state.connect_error
            await self.transport.__aenter__()
            return self

        async def __aexit__(self, *args):
            return await self.transport.__aexit__(*args)

        async def list_tools(self, **_kwargs):
            if state.list_error:
                raise state.list_error
            if state.tools is not None:
                return types.ListToolsResult(tools=state.tools)
            await anyio.sleep_forever()

        async def list_prompts(self, **_kwargs):
            return types.ListPromptsResult(prompts=state.prompts or [])

        async def list_resources(self, **_kwargs):
            return types.ListResourcesResult(resources=state.resources or [])

        async def list_resource_templates(self, **_kwargs):
            return types.ListResourceTemplatesResult(resource_templates=state.templates or [])

        async def call_tool(self, *_args, **_kwargs):
            state.rpc_calls += 1
            if state.rpc_result is not None:
                return state.rpc_result
            await anyio.sleep_forever()

        async def send_request(self, *_args, **_kwargs):
            state.rpc_calls += 1
            if state.rpc_result is not None:
                return state.rpc_result
            await anyio.sleep_forever()

        async def complete(self, *_args, **_kwargs):
            state.rpc_calls += 1
            return types.CompleteResult(completion=types.Completion(values=["value"]))

    monkeypatch.setattr(stdio_module, "stdio_client", fake_stdio)
    monkeypatch.setattr(stdio_module.anyio, "run_process", docker)
    monkeypatch.setattr(runtime_module, "Client", Client)
    return state


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["validation", "storage"])
async def test_catalog_work_does_not_block_other_event_loop_tasks(runtime_probe, monkeypatch, stage):
    probe = runtime_probe
    probe.tools = [types.Tool(name="lookup", input_schema={"type": "object"})]
    started, finished = threading.Event(), threading.Event()
    responsive = []
    original = runtime_module.validate_schema if stage == "validation" else probe.store.save_catalog

    def slow_work(*args, **kwargs):
        started.set()
        try:
            time.sleep(0.15)
            return original(*args, **kwargs)
        finally:
            finished.set()

    async def unrelated_request():
        while not started.is_set():
            await anyio.sleep(0.005)
        responsive.append(not finished.is_set())

    if stage == "validation":
        monkeypatch.setattr(runtime_module, "validate_schema", slow_work)
    else:
        monkeypatch.setattr(probe.store, "save_catalog", slow_work)
    async with anyio.create_task_group() as tasks:
        tasks.start_soon(unrelated_request)
        await probe.runtime.discover(probe.scope, probe.asset["id"])
    assert responsive == [True], "Reading a remote catalog must not freeze unrelated HTTP work on the event loop"


@pytest.mark.asyncio
@pytest.mark.parametrize("connect_timeout,call_timeout,lifetime", [
    (1, 1, 0), (15, 60, WATCH_SECONDS), (120, 300, WATCH_SECONDS),
])
async def test_stdio_janitor_uses_the_runtime_budget(runtime_probe, connect_timeout, call_timeout, lifetime):
    probe = runtime_probe
    config = probe.config.model_copy(update={"connect_timeout": connect_timeout, "call_timeout": call_timeout})
    probe.store.save_asset(probe.scope, kind="mcp", asset_id=probe.asset["id"], name="runtime probe",
                           config=config.model_dump(), expected_version=probe.asset["version"])
    started = probe.now
    budget = connect_timeout + call_timeout + lifetime
    try:
        async with probe.runtime.connect(probe.scope, probe.asset["id"], lifetime=lifetime):
            labels = next(iter(probe.containers.values()))
            expires = float(labels["tc-studio.expires-at"])
            probe.now = started + (601 if lifetime else budget - 1)
            early_reaped = await stdio_module.reap_expired_containers(probe.store)
            early_live = bool(probe.containers)
            probe.now = max(expires + 1, probe.now)
            late_reaped = await stdio_module.reap_expired_containers(probe.store)
    except UpstreamError:
        pytest.fail(f"fake transport failed before the deadline check: {probe.errors!r}")
    assert started + budget <= expires <= started + budget + 30
    assert early_reaped == 0 and early_live
    assert late_reaped == 1 and not probe.containers


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["discover", "connect-group"])
async def test_remote_deadline_opens_the_circuit(runtime_probe, phase):
    probe = runtime_probe
    if phase == "connect-group":
        probe.connect_error = ExceptionGroup("SDK", [ExceptionGroup("transport", [TimeoutError()])])
    else:
        config = probe.config.model_copy(update={"call_timeout": 1})
        probe.store.save_asset(probe.scope, kind="mcp", asset_id=probe.asset["id"], name="runtime probe",
                               config=config.model_dump(), expected_version=probe.asset["version"])
    with pytest.raises(UpstreamError):
        await probe.runtime.discover(probe.scope, probe.asset["id"])
    asset, config = probe.runtime.asset(probe.scope, probe.asset["id"])
    health = probe.runtime.admission.view(probe.scope, asset, config)
    assert health["failures"] == 1 and health["state"] == "open"
    assert health["active"] == 0 and not probe.containers


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["tool", "prompt"])
async def test_interactive_rpc_deadline_counts_once_without_replaying(runtime_probe, monkeypatch, kind):
    probe = runtime_probe
    short_config = probe.config.model_copy(update={"connect_timeout": 1, "call_timeout": 1})
    probe.asset = probe.store.save_asset(
        probe.scope,
        kind="mcp",
        asset_id=probe.asset["id"],
        name="runtime probe",
        config=short_config.model_dump(),
        expected_version=probe.asset["version"],
    )
    probe.config = short_config
    tool = types.Tool.model_validate({"name": "hang", "inputSchema": {"type": "object"}})
    prompt = types.Prompt(name="hang")
    definition = tool.model_dump(mode="json", by_alias=True, exclude_none=True)
    catalog = {"tools": [definition], "resources": [], "resource_templates": [],
               "prompts": [prompt.model_dump(mode="json", by_alias=True, exclude_none=True)]}
    probe.tools, probe.prompts = [tool], [prompt]
    probe.store.save_catalog(probe.scope, probe.asset["id"], catalog,
                             version=probe.asset["version"], credential_version=probe.asset["credential_version"])
    digest = definition_digest(definition)
    probe.store.set_tool_policy(probe.scope, probe.asset["id"], "hang", schema_digest=digest,
                                enabled=True, require_approval=True, risk="write")
    monkeypatch.setattr(runtime_module, "INTERACTION_SECONDS", 0.05)

    async def progress():
        async def close():
            pass
        return None, close

    kwargs = {"input_context": {"run_id": "review-run", "bot_id": "review-bot"}, "progress": progress}
    with pytest.raises(UpstreamError):
        if kind == "tool":
            await probe.runtime._call_tool(probe.scope, probe.asset["id"], "hang", {},
                                           expected_digest=digest, approval_requester=lambda _request: "approve", **kwargs)
        else:
            await probe.runtime._read(probe.scope, probe.asset["id"], "prompt", "hang", **kwargs)
    health = probe.runtime.admission.view(probe.scope, probe.asset, probe.config)
    assert probe.rpc_calls == 1
    assert health["failures"] == 1 and health["state"] == "open" and health["active"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [
    TimeoutError("local validator"), ExtensionPermissionError("user refused"),
    ExceptionGroup("SDK", [ExtensionConflict("local revision changed")]),
])
async def test_local_failures_do_not_open_the_circuit(runtime_probe, error):
    probe = runtime_probe
    probe.list_error = error
    with pytest.raises((UpstreamError, ExtensionPermissionError, ExtensionConflict)):
        await probe.runtime.discover(probe.scope, probe.asset["id"])
    health = probe.runtime.admission.view(probe.scope, probe.asset, probe.config)
    assert health["failures"] == 0 and health["active"] == 0


@pytest.mark.asyncio
async def test_caller_cancellation_does_not_open_the_circuit(runtime_probe):
    probe = runtime_probe
    with anyio.move_on_after(0.05) as cancellation:
        await probe.runtime.discover(probe.scope, probe.asset["id"])
    assert cancellation.cancel_called
    health = probe.runtime.admission.view(probe.scope, probe.asset, probe.config)
    assert health["failures"] == 0 and health["active"] == 0 and not probe.containers


def test_connecting_group_timeout_is_counted_and_feedback_is_sticky():
    feedback = McpFeedback()
    feedback.record(ExceptionGroup("SDK", [ExceptionGroup("connection", [TimeoutError()])]), connecting=True)
    assert feedback.failed
    feedback.record(ValueError("local cleanup"))
    assert feedback.failed


def records(*addresses):
    return [(socket.AF_INET6 if ":" in address else socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 443))
            for address in addresses]


@pytest.mark.asyncio
@pytest.mark.parametrize("proxy", ["", "http://proxy.example:8080"])
async def test_multiple_addresses_pin_one_destination_without_replaying_a_write(monkeypatch, proxy):
    sent, options = [], []

    async def dns(*_args, **_kwargs):
        return records("93.184.216.34", "2606:4700:4700::1111")

    class Transport(httpx2.AsyncBaseTransport):
        def __init__(self, **kwargs):
            options.append(kwargs)

        async def handle_async_request(self, request):
            sent.append(request)
            raise httpx2.ConnectError("synthetic first-address failure")

    policy = NetworkPolicy(approved_origins=[])
    monkeypatch.setattr(policy, "deployment", lambda: {"extension_proxy_url": proxy})
    monkeypatch.setattr("anyio.getaddrinfo", dns)
    monkeypatch.setattr(httpx2, "AsyncHTTPTransport", Transport)
    url = "https://review.example/mcp"
    async with httpx2.AsyncClient(transport=GuardedTransport(policy, resource_url=url, verify=False)) as client:
        with pytest.raises(httpx2.ConnectError):
            await client.post(url, content=b"synthetic write")
    assert len(sent) == 1
    assert sent[0].url.host == "2606:4700:4700::1111"
    assert sent[0].headers["Host"] == "review.example"
    assert sent[0].extensions["sni_hostname"] == "review.example"
    assert options[0]["proxy"] == (proxy or None) and options[0]["retries"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("dns_result", ["unavailable", "mixed-private"])
async def test_explicit_proxy_keeps_local_dns_validation(monkeypatch, dns_result):
    sent = []

    async def dns(*_args, **_kwargs):
        if dns_result == "unavailable":
            raise socket.gaierror("synthetic resolver error")
        return records("8.8.8.8", "127.0.0.1")

    class Transport(httpx2.AsyncBaseTransport):
        def __init__(self, **_kwargs):
            pass

        async def handle_async_request(self, request):
            sent.append(request)
            return httpx2.Response(200)

    policy = NetworkPolicy(approved_origins=[])
    monkeypatch.setattr(policy, "deployment", lambda: {"extension_proxy_url": "http://proxy.example:8080"})
    monkeypatch.setattr("anyio.getaddrinfo", dns)
    monkeypatch.setattr(httpx2, "AsyncHTTPTransport", Transport)
    url = "https://review.example/mcp"
    expected = NetworkResolutionError if dns_result == "unavailable" else NetworkPolicyError
    async with httpx2.AsyncClient(transport=GuardedTransport(policy, resource_url=url, verify=False)) as client:
        with pytest.raises(expected):
            await client.get(url)
    assert not sent


@pytest.mark.asyncio
async def test_guard_error_with_completed_failing_read_still_closes_the_source():
    closed, checks = [], []

    class Source(httpx2.AsyncByteStream):
        async def __aiter__(self):
            raise httpx2.ReadError("synthetic read failure")
            yield b"unreachable"

        async def aclose(self):
            closed.append(True)

    def guard():
        checks.append(True)
        if len(checks) > 1:
            raise ExtensionConflict("synthetic revocation")

    with pytest.raises(ExtensionConflict):
        async for _chunk in _BoundedStream(Source(), 16, guard):
            pytest.fail("failed source produced a chunk")
    assert closed


def test_stdio_preserves_empty_following_arguments():
    template = stdio_module.StdioTemplate(image="sha256:" + "a" * 64, command=["/bin/x", ""])
    assert template.command == ["/bin/x", ""]


@pytest.mark.parametrize("command", [[""], ["", "value"], ["relative", ""], ["/bin/x", "\0"], ["/bin/x", "x" * 2049]])
def test_stdio_keeps_executable_length_and_nul_checks(command):
    with pytest.raises(ValueError):
        stdio_module.StdioTemplate(image="sha256:" + "a" * 64, command=command)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["prompt", "resource", "completion-prompt", "completion-resource-template"])
async def test_read_and_completion_verify_the_remote_catalog_before_sending(runtime_probe, kind):
    probe = runtime_probe
    catalog = {
        "tools": [], "resources": [{"name": "report", "uri": "review://report"}],
        "resource_templates": [{"name": "item", "uriTemplate": "review://item/{name}"}],
        "prompts": [{"name": "greeting"}],
    }
    probe.store.save_catalog(probe.scope, probe.asset["id"], catalog,
                             version=probe.asset["version"], credential_version=probe.asset["credential_version"])
    probe.rpc_result = types.GetPromptResult(messages=[])

    async def progress():
        async def close():
            pass
        return None, close

    with pytest.raises(ExtensionConflict):
        if kind.startswith("completion-"):
            target = "greeting" if kind == "completion-prompt" else "review://item/{name}"
            await probe.runtime.complete(probe.scope, probe.asset["id"], kind.removeprefix("completion-"), target, "name", "s")
        else:
            await probe.runtime._read(probe.scope, probe.asset["id"], kind,
                                      "greeting" if kind == "prompt" else "review://report", progress=progress)
    assert probe.rpc_calls == 0
    health = probe.runtime.admission.view(probe.scope, probe.asset, probe.config)
    assert health["failures"] == 0 and health["active"] == 0


@pytest.mark.asyncio
async def test_sse_creates_one_owned_http_client(runtime_probe, monkeypatch):
    probe, clients = runtime_probe, []
    config = McpConfig(transport="sse", mode="legacy", url="https://review.example/sse")
    probe.store.save_asset(probe.scope, kind="mcp", asset_id=probe.asset["id"], name="SSE probe",
                           config=config.model_dump(), expected_version=probe.asset["version"])
    original_client = httpx2.AsyncClient

    def make_client(*args, **kwargs):
        client = original_client(*args, **kwargs)
        clients.append(client)
        return client

    @asynccontextmanager
    async def sse(_url, *, httpx_client_factory, auth, **_kwargs):
        async with httpx_client_factory(headers=None, timeout=httpx2.Timeout(1), auth=auth):
            yield None, None

    monkeypatch.setattr(httpx2, "AsyncClient", make_client)
    monkeypatch.setattr(runtime_module, "sse_client", sse)
    async with probe.runtime.connect(probe.scope, probe.asset["id"]) as (_client, http, *_rest):
        active = http
    assert len(clients) == 1 and active is clients[0]
    assert all(client.is_closed for client in clients)


@pytest.mark.parametrize("name", ["mcp.client.auth.oauth2", "mcp.client.auth.extensions.client_credentials", "mcp.client.auth.extensions.identity_assertion"])
@pytest.mark.parametrize("level", [logging.DEBUG, logging.INFO, logging.WARNING, logging.ERROR])
def test_auth_logging_redacts_details_without_false_failures(runtime_probe, caplog, name, level):
    logger = logging.getLogger(name)
    with caplog.at_level(level, logger=name):
        logger.log(level, "auth detail %s", "fixture-secret")
    record = next(record for record in reversed(caplog.records) if record.name == name)
    assert record.levelno == level
    if level < logging.WARNING:
        assert record.getMessage() == "auth detail fixture-secret"
    else:
        assert "fixture-secret" not in record.getMessage()
        assert record.getMessage() == ("MCP OAuth failed; details withheld" if level >= logging.ERROR
                                       else "MCP OAuth warning; details withheld")


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["idp-metadata", "as-metadata", "idp-exchange"])
async def test_enterprise_revocation_during_dns_prevents_the_next_send(tmp_path, monkeypatch, phase):
    alive, sent, lookups = [True], [], []

    def check():
        if not alive[0]:
            raise ExtensionConflict("fixture OAuth lease revoked")

    def get(_field):
        check()
        return None

    storage = SimpleNamespace(
        check=check, scope=AuthScope("review-issuer", "review-tenant", "alice"), asset_id="review-asset",
        store=SimpleNamespace(path=str(tmp_path / "machine-review.db")), _get=get,
        _put=lambda _field, _value: check(),
        vault=SimpleNamespace(get=lambda *_args: "fixture-credential"),
    )
    config = McpConfig(url="https://resource.example/mcp", auth_type="enterprise", client_id="review-client",
                       oauth_issuer="https://as.example", token_endpoint_auth_method="client_secret_basic",
                       idp_issuer="https://idp.example", idp_client_id="review-idp-client")
    provider = machine_module.EnterpriseProvider(storage, config)
    policy = NetworkPolicy(approved_origins=[])
    monkeypatch.setattr(machine_module, "NetworkPolicy", lambda **_kwargs: policy)

    async def dns(host, *_args, **_kwargs):
        lookups.append(host)
        if phase != "idp-exchange" or len(lookups) == 2:
            alive[0] = False
        return records("8.8.8.8")

    class Transport(httpx2.AsyncBaseTransport):
        def __init__(self, **_kwargs):
            pass

        async def handle_async_request(self, request):
            sent.append(request.method)
            issuer = "https://" + request.headers["Host"]
            if request.method == "GET":
                return httpx2.Response(200, json={"issuer": issuer, "token_endpoint": issuer + "/token",
                                                  "authorization_endpoint": issuer + "/authorize",
                                                  "response_types_supported": ["code"]})
            return httpx2.Response(200, json={"access_token": "fixture-assertion", "issued_token_type": machine_module.ID_JAG})

    monkeypatch.setattr("anyio.getaddrinfo", dns)
    monkeypatch.setattr(httpx2, "AsyncHTTPTransport", Transport)
    with pytest.raises(ExtensionConflict):
        if phase == "as-metadata":
            flow = provider._auth_flow(httpx2.Request("POST", config.url))
            try:
                await anext(flow)
            finally:
                await flow.aclose()
        else:
            await provider._id_jag(config.oauth_issuer, config.url)
    assert sent == (["GET"] if phase == "idp-exchange" else [])


def test_configured_modern_protocol_is_supported_by_the_pinned_sdk():
    from mcp_types.version import KNOWN_PROTOCOL_VERSIONS, MODERN_PROTOCOL_VERSIONS

    configured = set(get_args(McpConfig.model_fields["mode"].annotation)) - {"auto", "legacy"}
    assert configured <= set(MODERN_PROTOCOL_VERSIONS)
    assert "2026-07-28" in KNOWN_PROTOCOL_VERSIONS
