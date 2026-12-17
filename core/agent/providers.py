"""Single source of truth for LLM provider presets, official hosts, and URL normalization."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import urlparse


@dataclass(frozen=True)
class ProviderSpec:
    """Declarative specification for an LLM provider."""

    id: str
    name: str
    default_base_url: str
    default_model: str
    models: tuple[str, ...] = ()
    official_hosts: frozenset[str] = frozenset()
    requires_api_key: bool = True
    append_v1_if_missing: bool = False
    legacy_base_urls: frozenset[str] = frozenset()
    discovery_style: Literal["openai", "ollama"] = "openai"
    ui_visible: bool = True

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "default_base_url": self.default_base_url,
            "default_model": self.default_model,
            "models": list(self.models),
        }


PROVIDER_SPECS: tuple[ProviderSpec, ...] = (
    ProviderSpec(
        id="deepseek",
        name="DeepSeek",
        default_base_url="https://api.deepseek.com",
        default_model="deepseek-chat",
        models=("deepseek-chat", "deepseek-reasoner", "deepseek-flash", "deepseek-v4-pro"),
        official_hosts=frozenset({"api.deepseek.com"}),
    ),
    ProviderSpec(
        id="qwen",
        name="通义千问 (DashScope)",
        default_base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        default_model="qwen-plus",
        models=(
            "qwen-max",
            "qwen-plus",
            "qwen-turbo",
            "qwen-long",
            "qwen2.5-coder-32b-instruct",
            "qwen2.5-72b-instruct",
        ),
        official_hosts=frozenset({"dashscope.aliyuncs.com"}),
        legacy_base_urls=frozenset(
            {
                "https://dashscope.aliyuncs.com",
                "https://dashscope.aliyuncs.com/compatible-mode",
            }
        ),
    ),
    ProviderSpec(
        id="ollama",
        name="Ollama (本地模型)",
        default_base_url="http://localhost:11434/v1",
        default_model="qwen2.5-coder:7b",
        models=("qwen2.5-coder:7b", "qwen2.5:7b", "llama3.1:8b", "deepseek-r1:8b"),
        requires_api_key=False,
        append_v1_if_missing=True,
        discovery_style="ollama",
    ),
    ProviderSpec(
        id="openai",
        name="OpenAI",
        default_base_url="https://api.openai.com/v1",
        default_model="gpt-4o",
        models=("gpt-4o", "gpt-4o-mini", "o1", "o3-mini", "gpt-4-turbo"),
        official_hosts=frozenset({"api.openai.com"}),
    ),
    ProviderSpec(
        id="moonshot",
        name="Moonshot AI (Kimi)",
        default_base_url="https://api.moonshot.cn/v1",
        default_model="moonshot-v1-8k",
        models=("moonshot-v1-8k", "moonshot-v1-32k", "moonshot-v1-128k"),
        official_hosts=frozenset({"api.moonshot.cn"}),
    ),
    ProviderSpec(
        id="siliconflow",
        name="硅基流动 (SiliconFlow)",
        default_base_url="https://api.siliconflow.cn/v1",
        default_model="deepseek-ai/DeepSeek-V3",
        models=(
            "deepseek-ai/DeepSeek-V3",
            "deepseek-ai/DeepSeek-R1",
            "Qwen/Qwen2.5-72B-Instruct",
        ),
        official_hosts=frozenset({"api.siliconflow.cn"}),
    ),
    ProviderSpec(
        id="zhipu",
        name="智谱 GLM",
        default_base_url="https://open.bigmodel.cn/api/paas/v4",
        default_model="glm-4-plus",
        models=("glm-4-plus", "glm-4-flash", "glm-4-long"),
        official_hosts=frozenset({"open.bigmodel.cn"}),
    ),
    ProviderSpec(
        id="custom",
        name="自定义 OpenAI 兼容接口",
        # Leave empty by default rather than hardcoding an unreachable/unpermitted local port.
        default_base_url="",
        default_model="custom-model",
        models=(),
    ),
    # Official hosts recognized by the SSRF guard even when not shown in the compact dropdown.
    ProviderSpec(
        id="anthropic",
        name="Anthropic",
        default_base_url="https://api.anthropic.com",
        default_model="claude-sonnet-4-20250514",
        official_hosts=frozenset({"api.anthropic.com"}),
        ui_visible=False,
    ),
    ProviderSpec(
        id="groq",
        name="Groq",
        default_base_url="https://api.groq.com/openai/v1",
        default_model="llama-3.3-70b-versatile",
        official_hosts=frozenset({"api.groq.com"}),
        ui_visible=False,
    ),
    ProviderSpec(
        id="mistral",
        name="Mistral",
        default_base_url="https://api.mistral.ai/v1",
        default_model="mistral-large-latest",
        official_hosts=frozenset({"api.mistral.ai"}),
        ui_visible=False,
    ),
)

PROVIDER_MAP: dict[str, ProviderSpec] = {spec.id: spec for spec in PROVIDER_SPECS}

DEFAULT_PROVIDER_ID: str = "deepseek"
DEFAULT_MODEL_NAME: str = PROVIDER_MAP[DEFAULT_PROVIDER_ID].default_model
DEFAULT_BASE_URL: str = PROVIDER_MAP[DEFAULT_PROVIDER_ID].default_base_url

SUPPORTED_PROVIDERS: list[dict[str, Any]] = [
    spec.to_public_dict() for spec in PROVIDER_SPECS if spec.ui_visible
]

PROVIDER_DEFAULTS: dict[str, dict[str, str]] = {
    spec.id: {
        "base_url": spec.default_base_url,
        "default_model": spec.default_model,
    }
    for spec in PROVIDER_SPECS
    if spec.ui_visible
}

OFFICIAL_MODEL_HOSTS: dict[str, frozenset[str]] = {
    spec.id: spec.official_hosts for spec in PROVIDER_SPECS if spec.official_hosts
}

TRUSTED_OFFICIAL_HOSTS: frozenset[str] = frozenset(
    host for spec in PROVIDER_SPECS for host in spec.official_hosts
)


def get_provider_spec(provider: str | None) -> ProviderSpec | None:
    """Return the ProviderSpec for a provider ID, or None if unknown."""
    key = (provider or "").strip().lower()
    return PROVIDER_MAP.get(key)


def normalize_model_base_url(provider: str | None, base_url: str | None) -> str | None:
    """Normalize a provider base URL using its declarative ProviderSpec rules."""
    spec = get_provider_spec(provider or "deepseek")
    cleaned = (base_url or "").strip().rstrip("/")
    if not cleaned:
        cleaned = (spec.default_base_url if spec else "").rstrip("/")
    if not cleaned:
        return None
    if spec is None:
        return cleaned
    if spec.append_v1_if_missing and not cleaned.endswith("/v1"):
        return f"{cleaned}/v1"
    if cleaned in spec.legacy_base_urls and spec.default_base_url:
        return spec.default_base_url.rstrip("/")
    return cleaned


def resolve_provider_connection(
    provider: str | None,
    base_url: str | None,
    model_name: str | None,
    api_key: str | None,
    *,
    allow_localhost_no_key: bool = False,
) -> tuple[str, str | None, str, str]:
    """Resolve provider defaults, normalized base URL, model name, and fallback key."""
    normalized_provider = (provider or "deepseek").strip().lower() or "deepseek"
    spec = get_provider_spec(normalized_provider)
    normalized_base = normalize_model_base_url(normalized_provider, base_url)
    resolved_model = (model_name or "").strip() or (
        spec.default_model if spec else "deepseek-chat"
    )
    resolved_key = (api_key or "").strip()
    if not resolved_key:
        is_no_key_provider = spec is not None and not spec.requires_api_key
        is_localhost = False
        if allow_localhost_no_key and normalized_base:
            hostname = (urlparse(normalized_base).hostname or "").lower()
            is_localhost = hostname == "localhost"
        if is_no_key_provider or is_localhost:
            resolved_key = "ollama"
    return normalized_provider, normalized_base, resolved_model, resolved_key


def model_discovery_urls(provider: str | None, normalized_base: str) -> list[str]:
    """Build candidate model listing endpoints from provider metadata and parsed port."""
    spec = get_provider_spec(provider)
    clean_base = normalized_base.rstrip("/")
    parsed_port = urlparse(clean_base).port
    if (spec and spec.discovery_style == "ollama") or parsed_port == 11434:
        return [
            f"{clean_base}/api/tags",
            f"{clean_base}/v1/models",
            f"{clean_base}/models",
        ]
    candidates = [f"{clean_base}/models"]
    if not clean_base.endswith("/v1"):
        candidates.append(f"{clean_base}/v1/models")
    else:
        candidates.append(f"{clean_base[:-3]}/models")
    return candidates
