"""Bounded MCP elicitation and explicit, guarded modern continuations."""

from __future__ import annotations

import asyncio

from contextlib import suppress
import time
import sqlite3
from typing import Callable

import anyio
from mcp import types

from core.runtime_context import AuthScope
from .inputs import INPUT_TTL, McpInputs
from .network import NetworkPolicy
from .config import McpConfig
from .quotas import ExtensionQuotaExceeded
from .sampling import OUTPUT_BYTES, SAMPLE_SECONDS, checked_sample, reserve_sample
from .secrets import SecretConfigurationError
from .store import ExtensionConflict, ExtensionPermissionError, encode
from .work_limits import work_slot

INTERACTION_SECONDS = 180
MAX_ROUNDS = 4
MAX_REQUESTS = 8


class McpInteraction:
    def __init__(self, inputs: McpInputs, scope: AuthScope, asset_id: str, context: dict,
                 check: Callable[[], None], cancelled: Callable[[], bool] | None = None, *,
                 config: McpConfig | None = None, sampler_factory=None):
        if not isinstance(context, dict) or set(context) != {"run_id", "bot_id"}:
            raise ValueError("MCP 用户交互缺少固定运行上下文")
        self.inputs, self.scope, self.asset_id = inputs, scope, asset_id
        self.context = dict(context)
        self.check, self.cancelled = check, cancelled
        self.started = False
        self.owner_task = None
        self.requests = 0
        self.waiting = False
        self.refused = False
        self.verifier = None
        self.config = config
        self.sampler_factory = sampler_factory
        self.samples = 0
        self.resource_check = None
        self.resource_failed = False
        self.resource_error = None
        self.deadline = time.monotonic() + INTERACTION_SECONDS

    def inactive(self):
        return not self.started or self.waiting or self.refused or self.owner_task and self.owner_task.cancelling()

    def fence(self):
        if self.resource_error is not None:
            raise self.resource_error
        if self.owner_task and self.owner_task.cancelling():
            raise ExtensionPermissionError("MCP 调用已取消")
        if self.cancelled and self.cancelled():
            raise ExtensionPermissionError("MCP 调用已取消")
        if time.monotonic() >= self.deadline:
            raise ExtensionPermissionError("MCP 用户交互已超时")
        self.check()
        if self.resource_check:
            self.resource_check()

    async def elicit(self, _context, params):
        # During discovery no active invocation is allowed to collect input.
        if self.inactive():
            return types.ErrorData(code=types.INVALID_REQUEST, message="No active user input context")
        self.fence()
        self.requests += 1
        if self.requests > MAX_REQUESTS:
            raise ExtensionPermissionError("MCP 用户输入次数超过限制")
        self.waiting = True
        try:
            encode(params.model_dump(mode="json", by_alias=True, exclude_none=True), limit=24 * 1024)
            if isinstance(params, types.ElicitRequestFormParams):
                arguments = {"schema": params.requested_schema}
            elif isinstance(params, types.ElicitRequestURLParams):
                # This is a browser link, never an authenticated host fetch.
                # Resolve it with the same deployment policy before display;
                # the user still opens it explicitly in a separate tab.
                if NetworkPolicy().validate_url(params.url)[0] != "https":
                    raise ValueError("MCP 外部交互只允许 HTTPS")
                await NetworkPolicy(scope=self.scope, database_path=self.inputs.store.path).resolve(params.url)
                arguments = {"url": params.url}
            else:
                raise ExtensionPermissionError("MCP 输入模式未受支持")
            # A reverse RPC can run on another SDK task while the original
            # send_request is draining its cancellation notification. Checking
            # only drive.finally leaves that cleanup window open. Recheck after
            # URL resolution too, before allocating a durable waiting record.
            return types.ElicitResult(**await self._wait(params.message, **arguments))
        except BaseException:
            self.refused = True
            raise
        finally:
            self.waiting = False

    async def _wait(self, message, **arguments):
        request, owner = None, None
        try:
            self.fence()
            ttl = min(INPUT_TTL, self.deadline - time.monotonic())
            request, owner = self.inputs.begin(self.scope, self.asset_id, **self.context, message=message, ttl=ttl, **arguments)
            with anyio.fail_after(ttl):
                while True:
                    self.fence()
                    answer = await anyio.to_thread.run_sync(self.inputs.take, self.scope, request["id"], owner)
                    if answer is not None:
                        self.fence()
                        if self.verifier:
                            await self.verifier()
                        if answer["action"] != "accept":
                            # A legacy peer may ask again inside its original
                            # RPC. Refusal ends this invocation's input scope;
                            # it must not recreate a form after user cancel.
                            self.refused = True
                        return answer
                    await anyio.sleep(0.1)
        except TimeoutError:
            self.refused = True
            raise ExtensionPermissionError("MCP 用户输入已超时，请启动新调用") from None
        except BaseException:
            self.refused = True
            raise
        finally:
            if request:
                # Cleanup must survive task cancellation without retaining
                # encrypted form values or a false successful continuation.
                with anyio.CancelScope(shield=True):
                    with suppress(ExtensionConflict, ValueError, PermissionError, sqlite3.Error, OSError):
                        self.inputs.close(self.scope, request["id"], owner)

    def preflight(self, request):
        if isinstance(request, types.ElicitRequest):
            return
        if isinstance(request, types.ListRootsRequest) and self.config and self.config.roots_enabled:
            return
        if isinstance(request, types.CreateMessageRequest) and self.config and self.config.sampling_enabled and self.sampler_factory:
            if self.samples >= 2:
                raise ExtensionPermissionError("本次调用最多允许两次模型请求")
            checked_sample(request.params, self.config.sampling_max_tokens)
            return
        raise ExtensionPermissionError("此连接未启用模型请求或工作区范围能力")

    async def _consent(self, mode, message, details):
        self.requests += 1
        if self.requests > MAX_REQUESTS:
            raise ExtensionPermissionError("MCP 用户输入次数超过限制")
        answer = await self._wait(message, capability=mode, details=details)
        if answer["action"] != "accept":
            self.refused = True
            raise ExtensionPermissionError("用户已拒绝或取消 MCP 资源权限请求")
        self.fence()

    def _resource_failure(self, exc, context):
        self.refused = True
        self.resource_failed = True
        errors = [exc]
        leaves = []
        while errors:
            error = errors.pop(0)
            if isinstance(error, BaseExceptionGroup):
                errors[0:0] = error.exceptions
            elif isinstance(error, (ExtensionConflict, ExtensionQuotaExceeded, SecretConfigurationError)):
                self.resource_error = error
                exc = error
                break
            else:
                leaves.append(error)
        if self.resource_error is None and len(leaves) == 1:
            exc = leaves[0]
        if context is not None and isinstance(exc, (ValueError, PermissionError, TimeoutError)):
            # The peer receives no host details. The invocation owner retains
            # the domain error so its status cannot become a permission denial.
            return types.ErrorData(code=types.INVALID_REQUEST, message="Resource request declined, invalid or no longer authorized")
        raise exc

    async def roots(self, _context):
        if self.inactive():
            return types.ErrorData(code=types.INVALID_REQUEST, message="No active resource context")
        self.waiting = True
        try:
            self.preflight(types.ListRootsRequest())
            roots = [root.model_dump() for root in self.config.roots]
            await self._consent("roots", "允许将以下工作区 URI 告知此外部服务？此操作不读取或挂载 TC Studio 宿主文件。", {"roots": roots})
            return types.ListRootsResult(roots=[types.Root(**root) for root in roots])
        except BaseException as exc:
            return self._resource_failure(exc, _context)
        finally:
            self.waiting = False

    async def sample(self, _context, params):
        if self.inactive():
            return types.ErrorData(code=types.INVALID_REQUEST, message="No active resource context")
        self.waiting = True
        try:
            self.preflight(types.CreateMessageRequest(params=params))
            self.fence()
            request = checked_sample(params, self.config.sampling_max_tokens)
            sampler = self.sampler_factory()
            self.resource_check = sampler.check
            await self._consent("sampling", "允许使用此模型处理外部服务提供的提示词？仅发送下列内容；不附带会话、知识库、其他服务上下文或工具。", {"model": sampler.model, **request})
            sampler.check()
            self.samples += 1
            store = self.inputs.store
            with work_slot(store, self.scope, "mcp-sampling", ttl=45) as lease_check:
                reserve_sample(store, self.scope)
                value = None
                async with anyio.create_task_group() as tasks:
                    async def watch():
                        while True:
                            await anyio.sleep(0.1)
                            self.fence()
                            lease_check()
                            sampler.check()
                    tasks.start_soon(watch)
                    try:
                        with anyio.fail_after(min(SAMPLE_SECONDS, self.deadline - time.monotonic())):
                            value = await sampler.sample(request)
                    finally:
                        tasks.cancel_scope.cancel()
            self.fence()
            sampler.check()
            if (not isinstance(value, dict) or set(value) != {"model", "text", "stop_reason"} or value["model"] != sampler.model
                    or not isinstance(value["text"], str) or not value["text"].strip() or len(value["text"].encode()) > OUTPUT_BYTES
                    or value["stop_reason"] not in {"endTurn", "maxTokens", "stopSequence"}):
                raise ValueError("模型返回值无效或超过大小限制")
            await self._consent("sampling-result", "以下是模型生成的内容。确认后才会发送给此外部服务。", {"model": sampler.model, "text": value["text"]})
            sampler.check()
            return types.CreateMessageResult(role="assistant", content=types.TextContent(type="text", text=value["text"]), model=value["model"], stop_reason=value["stop_reason"])
        except BaseException as exc:
            return self._resource_failure(exc, _context)
        finally:
            self.waiting = False
            self.resource_check = None

    async def drive(self, operation):
        """Call the public Session API, without SDK's automatic schema re-list.

        Both state-only retries and answered rounds pass through a fresh
        verifier. A changed remote definition requires a new human review.
        """
        self.started = True
        self.owner_task = asyncio.current_task()
        try:
            responses, request_state = None, None
            for round_no in range(MAX_ROUNDS + 1):
                self.fence()
                if self.verifier:
                    await self.verifier()
                result = await operation(responses, request_state)
                if not isinstance(result, types.InputRequiredResult):
                    self.fence()
                    return result
                if round_no == MAX_ROUNDS:
                    raise ExtensionPermissionError("MCP 补充输入轮次超过限制")
                encode(result.model_dump(mode="json", by_alias=True, exclude_none=True), limit=64 * 1024)
                if result.request_state is not None and len(result.request_state.encode()) > 16 * 1024:
                    raise ValueError("MCP 续传状态超过大小限制")
                requests = result.input_requests or {}
                if len(requests) > 4:
                    raise ValueError("每轮 MCP 补充输入最多 4 项")
                responses = {} if requests else None
                # Preflight all kinds before asking even the first question.
                if self.samples + sum(isinstance(request, types.CreateMessageRequest) for request in requests.values()) > 2:
                    raise ExtensionPermissionError("本次调用最多允许两次模型请求")
                for request in requests.values():
                    self.preflight(request)
                for key, request in requests.items():
                    if not isinstance(key, str) or not key or len(key) > 128:
                        raise ValueError("MCP 补充输入标识无效")
                    if isinstance(request, types.ElicitRequest):
                        response = await self.elicit(None, request.params)
                    elif isinstance(request, types.ListRootsRequest):
                        response = await self.roots(None)
                    else:
                        response = await self.sample(None, request.params)
                    if isinstance(response, types.ErrorData):
                        raise ExtensionPermissionError("MCP 输入请求缺少有效上下文")
                    if isinstance(response, types.ElicitResult) and response.action != "accept":
                        # No modern tool retry after explicit refusal/cancel.
                        raise ExtensionPermissionError("用户已拒绝或取消 MCP 补充输入")
                    responses[key] = response
                request_state = result.request_state
                if not requests:
                    await anyio.sleep(min(0.05 * 2 ** round_no, 0.25))
            raise AssertionError("unreachable")
        except Exception:
            if self.resource_error is not None:
                raise self.resource_error from None
            raise
        finally:
            self.started = False
            self.owner_task = None
