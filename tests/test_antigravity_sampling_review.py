"""Independent protocol regressions with synthetic providers and temporary stores."""

# ruff: noqa: F811 -- shared fixtures are resolved by pytest.
import asyncio
import ipaddress
import json
import socket
from types import SimpleNamespace

import anyio
import httpx2
from mcp import types
import pytest

pytestmark = pytest.mark.slow

from core.extensions.contracts import validate_arguments, validate_schema
from core.extensions.inputs import McpInputs, checked_form
from core.extensions.mcp_runtime import bounded_result, definition_digest
from core.extensions.quotas import ExtensionQuotaExceeded
from core.extensions.sampling import ConfiguredSampler
from core.extensions.secrets import SecretConfigurationError
from core.extensions.store import ExtensionConflict, ExtensionPermissionError, encode
from test_extensions_client_resources import SyntheticSampler, resource_driver, sample_params  # noqa: F401
from test_extensions_client_resource_protocol import TOOL, resource_peer  # noqa: F401
from test_extensions_inputs import ALICE, inputs  # noqa: F401
from test_extensions_mcp import connection, extensions, identity, peer  # noqa: F401


def event(content=None, reason=None, **delta):
    if content is not None:
        delta["content"] = content
    return {"id": "review-stream", "object": "chat.completion.chunk", "created": 1,
            "model": "review-model", "choices": [{"index": 0, "delta": delta, "finish_reason": reason}]}


def stream_response(request, chunks):
    body = "".join("data: " + json.dumps(chunk) + "\n\n" for chunk in chunks) + "data: [DONE]\n\n"
    return httpx2.Response(200, headers={"content-type": "text/event-stream"}, content=body, request=request)


@pytest.fixture
def provider(monkeypatch):
    state = {"chunks": [event("review answer"), event(reason="stop")], "sent": []}

    def resolve(host, port, *args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("8.8.8.8", port or 443))]

    async def send(_transport, request):
        state["sent"].append(request)
        return stream_response(request, state["chunks"])

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    monkeypatch.setattr(httpx2.AsyncHTTPTransport, "handle_async_request", send)
    config = {"provider": "custom", "model_name": "review-model", "base_url": "https://model.example.test/v1", "api_key": "review-provider-key"}
    state["config"] = config
    sampler = ConfiguredSampler(lambda: SimpleNamespace(model_dump=lambda: dict(config)))
    return sampler, state


REQUEST = {"messages": [{"role": "user", "content": "review prompt"}], "max_tokens": 64}


@pytest.mark.asyncio
@pytest.mark.parametrize("tail", [event(), event(""), {"choices": [], "usage": {"completion_tokens": 2, "prompt_tokens": 2, "total_tokens": 4}}])
async def test_sampling_accepts_empty_trailers_after_one_finished_candidate(provider, tail):
    sampler, state = provider
    state["chunks"].append(tail)
    assert await sampler.sample(REQUEST) == {"text": "review answer", "model": "review-model", "stop_reason": "endTurn"}
    assert len(state["sent"]) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("tail", [event("extra"), event(tool_calls=[{"index": 0, "id": "call", "type": "function", "function": {"name": "tool", "arguments": "{}"}}]), event(reason="length")])
async def test_sampling_rejects_extra_content_tools_or_conflicting_termination(provider, tail):
    sampler, state = provider
    state["chunks"].append(tail)
    with pytest.raises((ValueError, ExtensionPermissionError)):
        await sampler.sample(REQUEST)
    assert len(state["sent"]) == 1


@pytest.mark.asyncio
async def test_sampling_maps_explicit_provider_stop_sequence(provider):
    sampler, state = provider
    state["chunks"][-1] = event(reason="stop_sequence")
    assert (await sampler.sample({**REQUEST, "stop": ["END"]}))["stop_reason"] == "stopSequence"


@pytest.mark.asyncio
async def test_sampling_stop_does_not_infer_a_matched_stop_sequence(provider):
    sampler, _state = provider
    assert (await sampler.sample({**REQUEST, "stop": ["END"]}))["stop_reason"] == "endTurn"


@pytest.mark.asyncio
async def test_sampling_pins_checked_dns_with_original_host_and_tls_name(provider):
    sampler, state = provider
    await sampler.sample(REQUEST)
    request, = state["sent"]
    assert request.url.host == "8.8.8.8"
    assert request.headers["host"] == "model.example.test"
    assert request.extensions["sni_hostname"] == "model.example.test"


@pytest.mark.asyncio
async def test_sampling_rebinding_to_metadata_is_rejected_before_transport(provider, monkeypatch):
    sampler, state = provider
    lookups = 0

    def rebind(host, port, *args, **kwargs):
        nonlocal lookups
        lookups += 1
        address = "8.8.8.8" if lookups == 1 else "169.254.169.254"
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (address, port or 443))]

    async def send(_transport, request):
        try:
            address = str(ipaddress.ip_address(request.url.host))
        except ValueError:
            address = socket.getaddrinfo(request.url.host, request.url.port or 443)[0][4][0]
        state["sent"].append(address)
        return stream_response(request, state["chunks"])

    monkeypatch.setattr(socket, "getaddrinfo", rebind)
    monkeypatch.setattr(httpx2.AsyncHTTPTransport, "handle_async_request", send)
    with pytest.raises(ValueError):
        await sampler.sample(REQUEST)
    assert not state["sent"]


@pytest.mark.asyncio
@pytest.mark.parametrize("pinning", [False, True])
async def test_actual_tcp_rebinding_is_blocked_by_model_address_pinning(monkeypatch, pinning):
    received = []

    async def sink(reader, writer):
        try:
            headers = await reader.readuntil(b"\r\n\r\n")
            received.append(headers)
            length = next(int(line.split(b":", 1)[1]) for line in headers.split(b"\r\n") if line.lower().startswith(b"content-length:"))
            await reader.readexactly(length)
            payload = "".join("data: " + json.dumps(chunk) + "\n\n" for chunk in [event("review answer"), event(reason="stop")]) + "data: [DONE]\n\n"
            body = payload.encode()
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nContent-Length: " + str(len(body)).encode() + b"\r\nConnection: close\r\n\r\n" + body)
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    server = await asyncio.start_server(sink, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    original = socket.getaddrinfo
    lookups = 0

    def rebind(host, target_port, *args, **kwargs):
        nonlocal lookups
        if host not in {"model.example.test", b"model.example.test"}:
            return original(host, target_port, *args, **kwargs)
        lookups += 1
        address = "8.8.8.8" if lookups == 1 else "127.0.0.1"
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (address, target_port))]

    monkeypatch.setattr(socket, "getaddrinfo", rebind)
    if not pinning:
        # Control: the previous ordinary transport resolves the checked name
        # again and reaches this disposable local sink with a synthetic key.
        import core.extensions.sampling as sampling
        monkeypatch.setattr(sampling, "GuardedTransport", lambda *_args, **_kwargs: httpx2.AsyncHTTPTransport(trust_env=False, retries=0))
    config = {"provider": "custom", "model_name": "review-model", "base_url": f"http://model.example.test:{port}/v1", "api_key": "review-provider-key"}
    sampler = ConfiguredSampler(lambda: SimpleNamespace(model_dump=lambda: dict(config)))
    try:
        with anyio.fail_after(5):
            if pinning:
                with pytest.raises(ValueError):
                    await sampler.sample(REQUEST)
            else:
                assert (await sampler.sample(REQUEST))["text"] == "review answer"
        assert lookups >= 2
        if pinning:
            assert received == []
        else:
            assert len(received) == 1 and b"authorization: bearer review-provider-key" in received[0].lower()
    finally:
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
@pytest.mark.parametrize("base_url,addresses,allowed_hosts,success", [
    ("https://model.example.test:8080/v1", ["127.0.0.1"], "", False),
    ("https://model.example.test/v1", ["10.0.0.2"], "10.0.0.0/8", False),
    ("https://model.example.test/v1", ["10.0.0.2"], "model.example.test", True),
    ("https://model.example.test/v1", ["10.0.0.2", "8.8.8.8"], "model.example.test", False),
    ("https://api.openai.com/v1", ["198.18.0.1"], "", True),
    ("https://api.openai.com/v1", ["169.254.169.254"], "", False),
    ("http://localhost:11434/v1", ["127.0.0.1"], "", True),
    ("http://localhost:11434/v1", ["8.8.8.8"], "", False),
])
async def test_model_pinning_preserves_exact_existing_host_exceptions(provider, monkeypatch, base_url, addresses, allowed_hosts, success):
    _sampler, state = provider
    monkeypatch.setenv("TC_STUDIO_ALLOW_PRIVATE_MODEL_HOSTS", allowed_hosts)

    def resolve(_host, port, *args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (address, port)) for address in addresses]

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    config = {**state["config"], "base_url": base_url}
    sampler = ConfiguredSampler(lambda: SimpleNamespace(model_dump=lambda: dict(config)))
    if success:
        assert (await sampler.sample(REQUEST))["text"] == "review answer"
        request, = state["sent"]
        assert request.url.host in addresses
        assert request.extensions["sni_hostname"] == httpx2.URL(base_url).host
    else:
        with pytest.raises(ValueError):
            await sampler.sample(REQUEST)
        assert not state["sent"]


@pytest.mark.parametrize("name", ["$ref", "$dynamicRef"])
def test_schema_reference_spelling_is_legal_as_a_property_name(name):
    schema = {"type": "object", "properties": {name: {"type": "string"}}, "required": [name]}
    validate_arguments(schema, "json-schema-2020-12", {name: "literal"})


@pytest.mark.parametrize("keyword,value", [("default", {"$ref": "https://data.example.test/literal"}), ("const", {"$dynamicRef": "literal"}), ("enum", [{"$ref": "literal"}]), ("examples", [{"$ref": "literal"}])])
def test_schema_annotation_and_instance_literals_are_not_references(keyword, value):
    validate_schema({"type": "object", keyword: value}, "json-schema-2020-12")


def test_literal_reference_text_remains_data_during_instance_validation():
    literal = {"$ref": "https://data.example.test/literal"}
    validate_arguments({"type": "object", "const": literal}, "json-schema-2020-12", literal)


def test_local_references_to_a_definition_named_ref_still_validate():
    schema = {"type": "object", "$defs": {"$ref": {"type": "integer"}}, "properties": {"value": {"$ref": "#/$defs/$ref"}}}
    validate_arguments(schema, "json-schema-2020-12", {"value": 7})
    with pytest.raises(ValueError):
        validate_arguments(schema, "json-schema-2020-12", {"value": "wrong"})


def test_local_pointer_cannot_fetch_an_external_reference_hidden_in_literal_data():
    schema = {"type": "object", "default": {"$ref": "urn:review:unavailable"}, "$ref": "#/default"}
    with pytest.raises(ValueError, match="资源限制"):
        validate_arguments(schema, "json-schema-2020-12", {})


def test_structured_output_can_opt_into_result_budget_without_enlarging_inputs():
    schema = {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}
    result = bounded_result(types.CallToolResult(content=[], structured_content={"text": "x" * (160 * 1024)}))
    assert 128 * 1024 < len(encode(result).encode()) < 2 * 1024 * 1024
    with pytest.raises(ValueError):
        validate_arguments(schema, "json-schema-2020-12", result["structuredContent"])
    validate_arguments(schema, "json-schema-2020-12", result["structuredContent"], max_bytes=2 * 1024 * 1024, label="MCP 工具输出")


@pytest.mark.parametrize("max_bytes", [128 * 1024, 2 * 1024 * 1024])
def test_contract_budget_is_an_exact_utf8_json_byte_limit(max_bytes):
    empty_bytes = len(encode({"text": ""}).encode())
    count, remainder = divmod(max_bytes - empty_bytes, len("文".encode()))
    value = {"text": "文" * count + "x" * remainder}
    assert len(encode(value, limit=max_bytes).encode()) == max_bytes
    validate_arguments({"type": "object"}, "json-schema-2020-12", value, max_bytes=max_bytes, label="MCP 工具输出")
    with pytest.raises(ValueError, match="MCP 工具输出.*字节"):
        validate_arguments({"type": "object"}, "json-schema-2020-12", {"text": value["text"] + "x"}, max_bytes=max_bytes, label="MCP 工具输出")


@pytest.mark.parametrize("value", [[], {"count": "private-output-value"}])
def test_output_contract_error_uses_its_label_without_echoing_output(value):
    schema = {"type": "object", "properties": {"count": {"type": "integer"}}}
    with pytest.raises(ValueError, match="MCP 工具输出") as caught:
        validate_arguments(schema, "json-schema-2020-12", value, max_bytes=2 * 1024 * 1024, label="MCP 工具输出")
    assert "private-output-value" not in str(caught.value)
    assert "参数" not in str(caught.value)


def test_output_schema_worker_keeps_hard_timeout_and_output_label():
    schema = {"type": "object", "properties": {"text": {"type": "string", "pattern": "^(a+)+$"}}}
    with pytest.raises(ValueError, match="MCP 工具输出.*资源限制"):
        validate_arguments(schema, "json-schema-2020-12", {"text": "a" * 80 + "!"}, max_bytes=2 * 1024 * 1024, label="MCP 工具输出")


@pytest.mark.parametrize("branch", ["properties", "$defs", "patternProperties", "dependentSchemas"])
@pytest.mark.parametrize("keyword", ["$ref", "$dynamicRef"])
def test_external_references_still_rejected_in_schema_maps(branch, keyword):
    with pytest.raises(ValueError, match="文档内引用"):
        validate_schema({"type": "object", branch: {"nested": {keyword: "https://schema.example.test/external"}}}, "json-schema-2020-12")


@pytest.mark.parametrize("keyword", ["allOf", "anyOf", "oneOf", "prefixItems"])
def test_external_references_still_rejected_in_schema_arrays(keyword):
    with pytest.raises(ValueError, match="文档内引用"):
        validate_schema({"type": "object", keyword: [{"$ref": "https://schema.example.test/external"}]}, "json-schema-2020-12")


@pytest.mark.parametrize("field", [
    {"type": "string", "default": {"$ref": "https://data.example.test/literal"}},
    {"type": "boolean", "default": "true"},
    {"type": "integer", "default": True},
    {"type": "integer", "minimum": 1, "default": 0},
    {"type": "string", "format": "date", "default": "2025-02-29"},
    {"type": "array", "items": {"type": "string", "enum": ["allowed"]}, "default": ["other"]},
])
def test_form_rejects_invalid_defaults_before_creating_a_question(field):
    with pytest.raises(ValueError):
        checked_form({"type": "object", "properties": {"value": field}})


def test_invalid_default_does_not_create_an_unanswerable_encrypted_question(inputs):
    service, asset = inputs
    schema = {"type": "object", "properties": {"value": {"type": "string", "default": {"$ref": "https://data.example.test/literal"}}}}
    with pytest.raises(ValueError):
        service.begin(ALICE, asset["id"], run_id="review-run", message="Invalid default", schema=schema)
    assert service.pending(ALICE) == []
    with service.store.connection() as db:
        assert db.execute("SELECT count(*) FROM extension_jobs WHERE operation='mcp-input'").fetchone()[0] == 0


def test_form_defaults_are_valid_display_metadata_and_never_supply_answers(inputs):
    service, asset = inputs
    schema = {"type": "object", "properties": {"confirm": {"type": "boolean", "default": False}}, "required": ["confirm"]}
    record, owner = service.begin(ALICE, asset["id"], run_id="review-run", message="Review default", schema=schema)
    with pytest.raises(ValueError):
        service.respond(ALICE, record["id"], run_id="review-run", action="accept", content={})
    service.respond(ALICE, record["id"], run_id="review-run", action="accept", content={"confirm": False})
    assert service.take(ALICE, record["id"], owner)["content"] == {"confirm": False}


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["roots", "sample"])
@pytest.mark.parametrize("error_type", [ExtensionConflict, ExtensionQuotaExceeded, SecretConfigurationError])
@pytest.mark.parametrize("legacy", [False, True])
async def test_resource_callbacks_preserve_host_domain_errors(resource_driver, method, error_type, legacy):
    driver, _sampler, _service = resource_driver
    error = error_type("review host-only failure")

    def fail():
        raise error

    driver.started = True
    driver.check = fail
    context = object() if legacy else None
    arguments = (context,) if method == "roots" else (context, sample_params())
    if legacy:
        result = await getattr(driver, method)(*arguments)
        assert isinstance(result, types.ErrorData)
        assert "host-only" not in result.message
        assert driver.resource_error is error
        with pytest.raises(error_type) as caught:
            driver.fence()
    else:
        with pytest.raises(error_type) as caught:
            await getattr(driver, method)(*arguments)
    assert caught.value is error
    assert driver.refused and not driver.waiting


@pytest.mark.asyncio
@pytest.mark.parametrize("upstream_fails", [False, True])
async def test_legacy_owner_recovers_domain_error_after_sanitized_callback(resource_driver, upstream_fails):
    driver, _sampler, _service = resource_driver
    error = ExtensionQuotaExceeded("review host metadata budget")

    async def fail(*_args):
        raise error

    driver._consent = fail

    async def operation(_responses, _state):
        result = await driver.roots(object())
        assert isinstance(result, types.ErrorData)
        assert "metadata budget" not in result.message
        if upstream_fails:
            raise RuntimeError("review upstream failure")
        return types.CallToolResult(content=[], is_error=True)

    with pytest.raises(ExtensionQuotaExceeded) as caught:
        await driver.drive(operation)
    assert caught.value is error


@pytest.mark.asyncio
async def test_sampling_task_group_preserves_provider_domain_error(resource_driver):
    driver, sampler, _service = resource_driver
    error = ExtensionConflict("review configuration changed")

    async def consent(*_args):
        return None

    async def fail(_request):
        raise error

    driver.started = True
    driver._consent = consent
    sampler.sample = fail
    with pytest.raises(ExtensionConflict) as caught:
        await driver.sample(None, sample_params())
    assert caught.value is error
    with driver.inputs.store.connection() as db:
        assert db.execute("SELECT count(*) FROM extension_leases WHERE purpose='mcp-sampling'").fetchone()[0] == 0


@pytest.mark.asyncio
async def test_permission_denials_still_return_sanitized_protocol_error(resource_driver):
    driver, _sampler, _service = resource_driver
    driver.started = True

    def deny():
        raise ExtensionPermissionError("private permission details")

    driver.check = deny
    result = await driver.roots(object())
    assert isinstance(result, types.ErrorData)
    assert "private permission" not in result.message
    assert driver.resource_failed and driver.refused


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["auto", "legacy"])
@pytest.mark.parametrize("capability", ["roots", "sampling"])
@pytest.mark.parametrize("error_type", [ExtensionConflict, ExtensionQuotaExceeded, SecretConfigurationError])
async def test_tcp_resource_failure_preserves_domain_type_without_remote_details(
    resource_peer, extensions, identity, monkeypatch, mode, capability, error_type,
):
    base, _server, observed = resource_peer
    asset = connection(extensions, identity, base, mode=mode)
    asset = extensions.save_mcp(identity, name=asset["name"], asset_id=asset["id"], expected_version=asset["version"],
                                config={**asset["config"], "roots_enabled": True, "sampling_enabled": True})
    catalog = await extensions.mcp.discover(identity, asset["id"])
    definition = next(item for item in catalog["tools"] if item["name"] == TOOL)
    digest = definition_digest(definition)
    extensions.store.set_tool_policy(identity, asset["id"], TOOL, schema_digest=digest, enabled=True, require_approval=False, risk="read")
    sampler = SyntheticSampler()
    extensions.mcp.sampler_factory = lambda: sampler
    error = error_type("review host-only failure")
    original = McpInputs.begin

    def fail(self, *args, **kwargs):
        if kwargs.get("capability") == capability:
            raise error
        return original(self, *args, **kwargs)

    monkeypatch.setattr(McpInputs, "begin", fail)
    inputs = McpInputs(extensions.store, extensions.vault)
    task = asyncio.create_task(extensions.mcp.call_tool(identity, asset["id"], TOOL, {}, expected_digest=digest,
                                                       input_context={"run_id": "review-tcp-run", "bot_id": "public-bot"}))
    try:
        with anyio.fail_after(10):
            while not task.done():
                for record in inputs.pending(identity):
                    inputs.respond(identity, record["id"], run_id="review-tcp-run", action="accept")
                await anyio.sleep(0.01)
            with pytest.raises(error_type) as caught:
                await task
            assert caught.value is error
        assert observed["effects"] == 0
        assert inputs.pending(identity) == []
        assert not sampler.calls
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
