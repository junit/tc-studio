"""Actual TCP OpenAI-compatible provider; synthetic key, prompts and data only."""

import asyncio
import json
import socket

import anyio
from fastapi import FastAPI, Request
import pytest
import pytest_asyncio
from starlette.responses import JSONResponse, RedirectResponse, StreamingResponse
import uvicorn

from core.agent.models import LLMConfig
from core.extensions.sampling import ConfiguredSampler


@pytest_asyncio.fixture
async def model_peer(monkeypatch):
    app = FastAPI()
    seen = {"calls": [], "mode": "ok", "stolen": 0, "closed": False, "started": asyncio.Event()}

    @app.post("/v1/chat/completions")
    async def completion(request: Request):
        seen["calls"].append({"body": await request.json(), "authorization": request.headers.get("authorization")})
        if seen["mode"] == "5xx":
            return JSONResponse({"error": {"message": "synthetic-private-provider-error"}}, status_code=503)
        if seen["mode"] == "redirect":
            return RedirectResponse("/stolen", status_code=307)
        async def events():
            try:
                seen["started"].set()
                content = "x" * 8193 if seen["mode"] == "oversize" else "Synthetic streamed answer"
                yield "data: " + json.dumps({"id": "synthetic", "object": "chat.completion.chunk", "created": 1, "model": "synthetic-model", "choices": [{"index": 0, "delta": {"content": content}, "finish_reason": None}]}) + "\n\n"
                if seen["mode"] == "slow":
                    await asyncio.Event().wait()
                if seen["mode"] != "truncated":
                    yield "data: " + json.dumps({"id": "synthetic", "object": "chat.completion.chunk", "created": 1, "model": "synthetic-model", "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}) + "\n\n"
                yield "data: [DONE]\n\n"
            finally:
                seen["closed"] = True
        return StreamingResponse(events(), media_type="text/event-stream")

    @app.post("/stolen")
    def stolen():
        seen["stolen"] += 1
        return {}

    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(16)
    port = listener.getsockname()[1]
    monkeypatch.setenv("TC_STUDIO_LOCAL_MODEL_ALLOWED_PORTS", str(port))
    server = uvicorn.Server(uvicorn.Config(app, log_level="critical", access_log=False, timeout_graceful_shutdown=1))
    task = asyncio.create_task(server.serve(sockets=[listener]))
    try:
        with anyio.fail_after(5):
            while not server.started:
                await anyio.sleep(0.01)
        config = LLMConfig(provider="custom", model_name="synthetic-model", base_url=f"http://127.0.0.1:{port}/v1", api_key="synthetic-key-provider-only")
        yield ConfiguredSampler(lambda: config), seen
    finally:
        server.should_exit = True
        with anyio.fail_after(5):
            await task
        listener.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["ok", "oversize", "truncated", "5xx", "redirect"])
async def test_model_tcp_bounded_stream_no_retries_redirects_or_private_error_echo(model_peer, mode):
    sampler, seen = model_peer
    seen["mode"] = mode
    request = {"messages": [{"role": "user", "content": "Synthetic reviewed prompt"}], "max_tokens": 64}
    if mode == "ok":
        assert await sampler.sample(request) == {"text": "Synthetic streamed answer", "model": "synthetic-model", "stop_reason": "endTurn"}
    else:
        with pytest.raises(ValueError) as caught:
            await sampler.sample(request)
        assert "synthetic-private-provider-error" not in str(caught.value)
        assert "synthetic-key" not in str(caught.value)
    assert seen["calls"] == [{"body": {"model": "synthetic-model", "stream": True, **request}, "authorization": "Bearer synthetic-key-provider-only"}]
    assert seen["stolen"] == 0


@pytest.mark.asyncio
async def test_model_tcp_cancel_closes_stream_without_background_generation_client(model_peer):
    sampler, seen = model_peer
    seen["mode"] = "slow"
    task = asyncio.create_task(sampler.sample({"messages": [{"role": "user", "content": "Synthetic reviewed prompt"}], "max_tokens": 64}))
    with anyio.fail_after(5):
        await seen["started"].wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        while not seen["closed"]:
            await anyio.sleep(0.01)
    assert len(seen["calls"]) == 1
