"""Official SDK resolver interoperability over actual TCP, HTTP and legacy SSE."""

# ruff: noqa: F811
import asyncio
from typing import Annotated

import anyio
from mcp import types
from mcp.server.mcpserver import ListRoots, Resolve, Sample
import pytest
import pytest_asyncio

pytestmark = pytest.mark.slow

from core.extensions.mcp_runtime import definition_digest
from core.extensions.store import ExtensionPermissionError
from core.extensions.inputs import McpInputs
from test_extensions_mcp import connection, extensions, identity, peer  # noqa: F401
from test_extensions_client_resources import SyntheticSampler

TOOL = "synthetic_client_resources"


@pytest_asyncio.fixture
async def resource_peer(peer):
    base, server, _events = peer
    observed = {"effects": 0, "calls": 0, "received": []}

    def roots() -> ListRoots:
        return ListRoots()

    def sample() -> Sample:
        return Sample(messages=[types.SamplingMessage(role="user", content=types.TextContent(type="text", text="Synthetic peer prompt"))], max_tokens=64)

    @server.tool(name=TOOL)
    def use_client(root_result: Annotated[types.ListRootsResult, Resolve(roots)],
                   model_result: Annotated[types.CreateMessageResult, Resolve(sample)]) -> dict:
        observed["effects"] += 1
        observed["received"].append({"roots": [str(root.uri) for root in root_result.roots], "model": model_result.model, "text": model_result.content.text})
        return {"ok": True}

    async def observe(ctx, call_next):
        if ctx.method == "tools/call" and (ctx.params or {}).get("name") == TOOL:
            observed["calls"] += 1
        return await call_next(ctx)
    server.middleware.append(observe)
    return base, server, observed


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,transport", [("auto", "streamable-http"), ("legacy", "streamable-http"), ("legacy", "sse")])
@pytest.mark.parametrize("refuse", [None, "sampling-result"])
async def test_tcp_roots_sampling_only_return_reviewed_content(resource_peer, extensions, identity, mode, transport, refuse):
    base, _server, observed = resource_peer
    asset = connection(extensions, identity, base, mode=mode, transport=transport)
    asset = extensions.save_mcp(identity, name=asset["name"], asset_id=asset["id"], expected_version=asset["version"],
                                config={**asset["config"], "roots_enabled": True, "roots": [{"uri": "file:///remote/project", "name": "Synthetic remote"}], "sampling_enabled": True})
    catalog = await extensions.mcp.discover(identity, asset["id"])
    definition = next(item for item in catalog["tools"] if item["name"] == TOOL)
    digest = definition_digest(definition)
    extensions.store.set_tool_policy(identity, asset["id"], TOOL, schema_digest=digest, enabled=True, require_approval=False, risk="read")
    sampler = SyntheticSampler()
    extensions.mcp.sampler_factory = lambda: sampler
    inputs = McpInputs(extensions.store, extensions.vault)
    task = asyncio.create_task(extensions.mcp.call_tool(identity, asset["id"], TOOL, {}, expected_digest=digest,
                                                      input_context={"run_id": "synthetic-tcp-run", "bot_id": "public-bot"}))
    seen = []
    try:
        with anyio.fail_after(12):
            while not task.done():
                for record in inputs.pending(identity):
                    assert not observed["effects"] and not observed["received"]
                    seen.append(record["mode"])
                    if record["mode"] == "sampling-result":
                        assert len(sampler.calls) == 1
                        assert record["details"]["text"] == "Synthetic answer"
                    inputs.respond(identity, record["id"], run_id="synthetic-tcp-run", action="decline" if record["mode"] == refuse else "accept")
                await anyio.sleep(0.01)
            if refuse:
                with pytest.raises(ExtensionPermissionError):
                    await task
            else:
                result = await task
                assert bool(result.get("isError")) == bool(refuse)
        if refuse:
            assert not observed["effects"] and not observed["received"]
            if mode != "legacy":
                assert observed["calls"] == 1
        else:
            assert observed["effects"] == 1
            assert observed["received"] == [{"roots": ["file:///remote/project"], "model": "synthetic-model", "text": "Synthetic answer"}]
            assert set(seen) == {"roots", "sampling", "sampling-result"}
        assert inputs.pending(identity) == [] and len(sampler.calls) == 1
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
