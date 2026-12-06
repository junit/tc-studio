"""H08: model callers preserve explicitly configured Qwen endpoints."""

import socket
from types import SimpleNamespace

import httpx2
import pytest

from core.agent import engine
from core.agent.constants import PROVIDER_DEFAULTS
from core.agent.models import LLMConfig
from core.agent import model_streaming
from core.extensions import sampling


QWEN_DEFAULT = "https://dashscope.aliyuncs.com/compatible-mode/v1"
URL_CASES = [
    pytest.param("qwen", "https://dashscope-intl.aliyuncs.com/compatible-mode",
                 "https://dashscope-intl.aliyuncs.com/compatible-mode", id="regional-intl"),
    pytest.param("qwen", "https://dashscope-us.aliyuncs.com/compatible-mode/v2",
                 "https://dashscope-us.aliyuncs.com/compatible-mode/v2", id="regional-us-custom-version"),
    pytest.param("qwen", "https://dashscope.aliyuncs.com/custom/model-gateway",
                 "https://dashscope.aliyuncs.com/custom/model-gateway", id="official-host-custom-path"),
    pytest.param("qwen", "https://aliyuncs.com.example.test/custom",
                 "https://aliyuncs.com.example.test/custom", id="nonofficial-host-containing-text"),
    pytest.param("qwen", "https://model.example.test/aliyuncs.com/custom",
                 "https://model.example.test/aliyuncs.com/custom", id="nonofficial-path-containing-text"),
    pytest.param("qwen", "https://model.example.test/custom",
                 "https://model.example.test/custom", id="custom-endpoint"),
    pytest.param("qwen", "https://dashscope.aliyuncs.com:8443",
                 "https://dashscope.aliyuncs.com:8443", id="explicit-custom-port"),
    pytest.param("qwen", "https://dashscope.aliyuncs.com:443",
                 "https://dashscope.aliyuncs.com:443", id="explicit-default-port-is-not-legacy-alias"),
    pytest.param("qwen", "http://dashscope.aliyuncs.com",
                 "http://dashscope.aliyuncs.com", id="different-scheme-is-not-legacy-alias"),
    pytest.param("qwen", "  https://dashscope-intl.aliyuncs.com/custom/  ",
                 "https://dashscope-intl.aliyuncs.com/custom", id="regional-existing-slash-normalization"),
    pytest.param("qwen", "", QWEN_DEFAULT, id="qwen-empty-default"),
    pytest.param("qwen", " \t ", QWEN_DEFAULT, id="qwen-whitespace-default"),
    pytest.param("qwen", "https://dashscope.aliyuncs.com", QWEN_DEFAULT, id="legacy-official-root"),
    pytest.param("qwen", "https://dashscope.aliyuncs.com/", QWEN_DEFAULT, id="legacy-official-root-slash"),
    pytest.param("qwen", "https://dashscope.aliyuncs.com/compatible-mode", QWEN_DEFAULT,
                 id="legacy-official-compatible-root"),
    pytest.param("qwen", QWEN_DEFAULT, QWEN_DEFAULT, id="official-compatible-v1"),
    pytest.param("qwen", "https://dashscope-intl.aliyuncs.com/compatible-mode/v1",
                 "https://dashscope-intl.aliyuncs.com/compatible-mode/v1", id="regional-compatible-v1"),
    pytest.param("deepseek", "", "https://api.deepseek.com", id="deepseek-default"),
    pytest.param("openai", "", "https://api.openai.com/v1", id="openai-default"),
    pytest.param("ollama", "", "http://localhost:11434/v1", id="ollama-default"),
    pytest.param("ollama", "http://localhost", "http://localhost:11434/v1", id="ollama-implicit-port"),
    pytest.param("ollama", "http://localhost:8080", "http://localhost:8080/v1", id="ollama-custom-port"),
    pytest.param("ollama", "http://localhost:11434/v1", "http://localhost:11434/v1", id="ollama-existing-v1"),
    pytest.param("custom", "https://dashscope.aliyuncs.com", "https://dashscope.aliyuncs.com",
                 id="custom-provider-does-not-use-qwen-alias"),
]


@pytest.fixture
def model_calls(monkeypatch):
    calls = {"sampler": [], "agent": []}

    def resolve(_host, port, *_args, **_kwargs):
        # Exercise the real URL guard with deterministic public DNS, without I/O.
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("8.8.8.8", port or 443))]

    async def forbid_send(*_args, **_kwargs):
        pytest.fail("model configuration tests must not contact a real provider")

    class Stream:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def __aiter__(self):
            yield SimpleNamespace(choices=[SimpleNamespace(
                index=0, finish_reason="stop",
                delta=SimpleNamespace(content="review answer", tool_calls=None, function_call=None),
            )])

    class SamplingClient:
        def __init__(self, **kwargs):
            calls["sampler"].append(kwargs)
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def create(self, **kwargs):
            calls["sampler"][-1]["request"] = kwargs
            return Stream()

    def agent_model(**kwargs):
        calls["agent"].append(kwargs)
        return SimpleNamespace(**kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    monkeypatch.setattr(httpx2.AsyncHTTPTransport, "handle_async_request", forbid_send)
    monkeypatch.setattr(sampling, "AsyncOpenAI", SamplingClient)
    monkeypatch.setattr(model_streaming, "RobustStreamingOpenAIServerModel", agent_model)
    return calls


@pytest.mark.asyncio
@pytest.mark.parametrize("caller", ["sampler", "agent"])
@pytest.mark.parametrize("provider,configured_url,expected_url", URL_CASES)
async def test_actual_model_client_receives_configured_endpoint(model_calls, caller, provider, configured_url, expected_url):
    config = LLMConfig(provider=provider, base_url=configured_url, model_name="",
                       api_key="" if provider == "ollama" else "review-provider-key")
    if caller == "sampler":
        sampler = sampling.ConfiguredSampler(lambda: config)
        result = await sampler.sample({"messages": [{"role": "user", "content": "review prompt"}], "max_tokens": 8})
        assert result["text"] == "review answer"
        received, = model_calls["sampler"]
        actual_url = received["base_url"]
        model = received["request"]["model"]
    else:
        # create_model does not need the manager or the engine's persistent state.
        agent = engine.AgentEngine.__new__(engine.AgentEngine)
        agent.create_model(config)
        received, = model_calls["agent"]
        actual_url = received["api_base"]
        model = received["model_id"]
    assert actual_url == expected_url
    assert model == PROVIDER_DEFAULTS[provider]["default_model"]
    assert received["api_key"] == ("ollama" if provider == "ollama" else "review-provider-key")
