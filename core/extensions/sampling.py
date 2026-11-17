"""Host-only, text-only sampling. No Agent state, tools, retries or credentials on the wire."""

from __future__ import annotations

import hashlib
import ipaddress
import math
import socket
import ssl
import time
import uuid

import anyio
import httpx2
from openai import AsyncOpenAI

from .network import GuardedTransport, origin
from .store import ExtensionConflict, ExtensionPermissionError, encode, scope_values

INPUT_BYTES = 12 * 1024
OUTPUT_BYTES = 8 * 1024
SAMPLE_SECONDS = 30


class _ModelPolicy:
    """Pin model traffic under the existing model policy, without MCP grants."""

    def __init__(self, base_url):
        self.origin = origin(base_url)

    @staticmethod
    def deployment():
        # Sampling has never used extension proxies or extension client certs.
        return {"extension_proxy_url": None}

    def _addresses(self, addresses):
        from core.agent import model_url_guard as guard
        host, port = self.origin[1:]
        if host in guard.LOCAL_MODEL_HOSTS:
            if port not in guard._local_model_allowed_ports() or not all(address.is_loopback for address in addresses):
                raise guard.UnsafeModelUrlError("本地模型解析到了未授权地址或端口")
        elif not (guard._is_configured_private_host(host, addresses) or guard._is_trusted_official_model_host(host, addresses)):
            # Match the model guard's public-address rule. Revalidating a
            # rewritten numeric URL would incorrectly give an untrusted DNS
            # name the local-host or literal-CIDR exception of that new URL.
            if any(address.is_private or address.is_loopback or address.is_link_local or address.is_reserved
                   or address.is_multicast or address.is_unspecified for address in addresses):
                raise guard.UnsafeModelUrlError("禁止访问内网、环回、链路本地或保留地址")

    def check_resolved(self, url, address=None):
        if origin(url) != self.origin:
            raise ExtensionPermissionError("禁止向其他来源转发模型凭据")
        if address is not None:
            self._addresses({ipaddress.ip_address(address)})
        return self.origin

    async def resolve(self, url):
        self.check_resolved(url)
        with anyio.fail_after(5):
            records = await anyio.getaddrinfo(self.origin[1], self.origin[2], type=socket.SOCK_STREAM)
        addresses = {ipaddress.ip_address(record[4][0]) for record in records}
        if not addresses or len(addresses) > 32:
            raise ValueError("模型域名未解析到有效地址")
        self._addresses(addresses)
        return self.origin, sorted(str(address) for address in addresses)[0]


def checked_sample(params, max_tokens: int) -> dict:
    from mcp import types
    if (params.model_extra or params.include_context not in {None, "none"} or params.tools is not None
            or params.tool_choice is not None or params.metadata is not None or params.task is not None
            or params.meta is not None or not params.messages or len(params.messages) > 16
            or type(params.max_tokens) is not int or not 1 <= params.max_tokens <= max_tokens):
        raise ExtensionPermissionError("仅支持预算内的纯文本模型请求；上下文、工具、元数据和任务扩展未授权")
    if params.temperature is not None and (not math.isfinite(params.temperature) or not 0 <= params.temperature <= 2):
        raise ValueError("模型采样温度无效")
    messages = []
    if params.system_prompt is not None:
        messages.append({"role": "system", "content": params.system_prompt})
    for message in params.messages:
        blocks = message.content if isinstance(message.content, list) else [message.content]
        if (message.model_extra or message.role not in {"user", "assistant"} or not blocks
                or any(not isinstance(block, types.TextContent) or block.model_extra or block.annotations is not None or block.meta is not None for block in blocks)):
            raise ExtensionPermissionError("模型请求只支持无附加信息的文本消息")
        messages.append({"role": message.role, "content": "\n".join(block.text for block in blocks)})
    stops = params.stop_sequences
    if stops is not None and (len(stops) > 4 or any(not stop or len(stop) > 128 for stop in stops)):
        raise ValueError("模型停止序列无效")
    result = {"messages": messages, "max_tokens": params.max_tokens}
    if params.temperature is not None:
        result["temperature"] = params.temperature
    if stops is not None:
        result["stop"] = stops
    encode(result, limit=INPUT_BYTES)
    return result


def reserve_sample(store, scope):
    """Consume a 60-second rolling attempt budget, including failed/cancelled calls.

    Kept after completion: restarting a worker or changing connection/run cannot
    refund a possibly billable request. No prompt/output enters these rows.
    """
    with store.connection(write=True) as connection:
        now = time.time()
        connection.execute("DELETE FROM extension_leases WHERE purpose='sampling-window' AND expires_at<=?", (now,))
        total = connection.execute("SELECT count(*) FROM extension_leases WHERE purpose='sampling-window'").fetchone()[0]
        personal = connection.execute(
            "SELECT count(*) FROM extension_leases WHERE purpose='sampling-window' AND issuer=? AND tenant_id=? AND owner_subject=?", scope_values(scope),
        ).fetchone()[0]
        if total >= 64 or personal >= 8:
            raise ExtensionConflict("模型请求已达到每分钟预算，请稍后重试")
        owner = uuid.uuid4().hex
        connection.execute(
            "INSERT INTO extension_leases(issuer,tenant_id,owner_subject,resource,purpose,lease_id,generation,expires_at) VALUES(?,?,?,?,'sampling-window',?,1,?)",
            (*scope_values(scope), owner, owner, now + 60),
        )


class ConfiguredSampler:
    """An async provider client, using only the configuration explicitly reviewed.

    The getter is host-owned. Its snapshot never enters tools, SQLite consent
    payloads or provider parameters. Config changes fence an in-flight request.
    """
    def __init__(self, getter):
        self.getter = getter
        self.config = getter().model_dump()
        self.digest = hashlib.sha256(encode(self.config).encode()).digest()
        from core.agent.constants import PROVIDER_DEFAULTS
        provider = (self.config.get("provider") or "deepseek").lower()
        defaults = PROVIDER_DEFAULTS.get(provider, {})
        self.model = (self.config.get("model_name") or "").strip() or defaults.get("default_model", "deepseek-chat")
        self.base_url = (self.config.get("base_url") or "").strip() or defaults.get("base_url")
        if self.base_url:
            self.base_url = self.base_url.rstrip("/")
            if provider == "ollama" and not self.base_url.endswith("/v1"):
                self.base_url += "/v1"
            elif provider == "qwen" and self.base_url in {
                "https://dashscope.aliyuncs.com", "https://dashscope.aliyuncs.com/compatible-mode",
            }:
                # Only expand known legacy endpoints; preserve regional/custom URLs.
                self.base_url = defaults["base_url"]
        self.key = (self.config.get("api_key") or "").strip()
        if not self.key and provider == "ollama":
            self.key = "ollama"
        if not self.key or not self.base_url or not isinstance(self.model, str) or not 1 <= len(self.model) <= 128 or any(ord(c) < 32 for c in self.model):
            raise ExtensionPermissionError("尚未配置可用于此请求的模型")

    def check(self):
        if hashlib.sha256(encode(self.getter().model_dump()).encode()).digest() != self.digest:
            raise ExtensionConflict("模型配置已变更，请重新发起请求")

    async def sample(self, request):
        from core.agent.model_url_guard import validate_model_base_url
        self.check()
        try:
            base_url = await anyio.to_thread.run_sync(validate_model_base_url, self.base_url)
            transport = GuardedTransport(_ModelPolicy(base_url), resource_url=base_url,
                                         verify=ssl.create_default_context(), request_guard=self.check)
            async with httpx2.AsyncClient(transport=transport, trust_env=False, follow_redirects=False, timeout=SAMPLE_SECONDS) as http:
                async with AsyncOpenAI(api_key=self.key, base_url=base_url, http_client=http, max_retries=0, timeout=SAMPLE_SECONDS) as client:
                    stream = await client.chat.completions.create(model=self.model, stream=True, **request)
                    text, size, reason, finished = [], 0, "endTurn", False
                    async with stream:
                        async for chunk in stream:
                            self.check()
                            if not chunk.choices:
                                continue
                            if len(chunk.choices) != 1 or chunk.choices[0].index != 0:
                                raise ValueError("模型返回了额外的候选结果")
                            choice = chunk.choices[0]
                            if choice.delta.tool_calls or choice.delta.function_call:
                                raise ExtensionPermissionError("模型返回了未授权的工具调用")
                            content = choice.delta.content or ""
                            if finished:
                                if content or choice.finish_reason is not None or any(
                                    value is not None for key, value in choice.delta.model_dump().items() if key != "content"
                                ):
                                    raise ValueError("模型在结束后返回了额外内容")
                                continue
                            size += len(content.encode())
                            if size > OUTPUT_BYTES:
                                raise ValueError("模型输出超过 8 KiB")
                            text.append(content)
                            if choice.finish_reason is not None:
                                if choice.finish_reason not in {"stop", "length", "stop_sequence"}:
                                    raise ValueError("模型未正常结束文本生成")
                                finished = True
                            if choice.finish_reason == "length":
                                reason = "maxTokens"
                            elif choice.finish_reason == "stop_sequence":
                                reason = "stopSequence"
            self.check()
            if not finished or not text or not "".join(text).strip():
                raise ValueError("模型未返回文本")
            return {"text": "".join(text), "model": self.model, "stop_reason": reason}
        except (ExtensionConflict, ExtensionPermissionError):
            raise
        except Exception:
            raise ValueError("模型调用失败、超时或输出超限；本次请求不会自动重试") from None
