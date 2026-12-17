"""Thin MCP SDK adapter. Live clients and all credentials stay in the host process."""

from __future__ import annotations

from contextlib import AsyncExitStack, asynccontextmanager
import asyncio
import hashlib
import logging
import threading
import time
import uuid
from typing import Any, Callable

import anyio
import httpx2
from mcp import Client, types
from pydantic import TypeAdapter
from mcp.client.sse import sse_client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.uri_template import UriTemplate

from core.runtime_context import AuthScope
from .config import McpConfig, OAUTH_TYPES
from .admission import McpAdmission
from .contracts import validate_arguments, validate_schema
from .inputs import McpInputs
from .activity import tracked_activity
from .interaction import INTERACTION_SECONDS, McpInteraction
from .network import GuardedTransport, NetworkPolicy, NetworkPolicyError, NetworkResolutionError, WebsitePolicyError, origin
from .mcp_failures import McpFeedback, remote_deadline
from .oauth import AuthorizationRequired, DurableProvider, TokenStorage
from .machine_auth import machine_provider
from .quotas import ExtensionQuotaExceeded
from .secrets import SecretConfigurationError, SecretVault
from .stdio import StdioUnavailable, open_stdio
from .store import ExtensionConflict, ExtensionPermissionError, ExtensionStore, encode


class UpstreamError(ValueError):
    """Safe public error; upstream exception text can contain OAuth response bodies."""


def _network_failure_message(error: BaseException) -> str | None:
    """Recover local denial types from SDK task groups without echoing details."""
    pending, visited = [error], 0
    while pending and visited < 128:
        current = pending.pop()
        visited += 1
        if isinstance(current, BaseExceptionGroup):
            pending.extend(current.exceptions[:128])
        elif isinstance(current, WebsitePolicyError):
            return "此 MCP 地址被网站规则阻止，请在「配置 → 网络访问」检查扩展访问范围和拒绝域名。"
        elif isinstance(current, NetworkPolicyError):
            return "此 MCP 连接被部署网络策略阻止。若域名经代理解析为内部地址，请管理员在「配置 → 网络访问 → 部署级私网例外」核对并批准该服务的准确来源。"
        elif isinstance(current, NetworkResolutionError):
            return "此 MCP 服务的域名 DNS 解析失败，请检查部署 DNS／代理配置后重新读取工具。"
    return None


async def _settled_local(operation):
    """Finish bounded local work before its cancelled caller releases capacity.

    AnyIO shielding handles structured cancellation, but a direct native
    Task.cancel() can still interrupt a to_thread result handoff. Shield a
    separate task and drain the local SQL/validator work before releasing
    ownership. SQL callbacks publish their ticket before returning, and schema
    workers enforce their own hard deadline and process cleanup. No network
    work is ever shielded by this helper.
    """
    worker = asyncio.create_task(anyio.to_thread.run_sync(operation))
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        with anyio.CancelScope(shield=True):
            while not worker.done():
                try:
                    await asyncio.shield(worker)
                except asyncio.CancelledError:
                    continue
                except Exception:
                    break
        if not worker.cancelled():
            worker.exception()  # Retrieve a local failure even if cancel won.
        raise


class _OAuthLogFilter(logging.Filter):
    def filter(self, record):
        # Keep normal SDK diagnostics useful. Only warning/error records, or
        # records carrying exception details, cross the redaction boundary.
        if record.levelno < logging.WARNING and not record.exc_info and not record.exc_text:
            return True
        event = "failed" if record.levelno >= logging.ERROR or record.exc_info else "warning"
        record.msg, record.args, record.exc_info, record.exc_text = f"MCP OAuth {event}; details withheld", (), None, None
        record.stack_info = None
        return True


def definition_digest(definition: dict[str, Any]) -> str:
    return hashlib.sha256(encode(definition).encode()).hexdigest()


def bounded_result(result: Any) -> dict[str, Any]:
    value = result.model_dump(mode="json", by_alias=True, exclude_none=True)
    encode(value, limit=2 * 1024 * 1024)
    return value


class McpRuntime:
    def __init__(self, store: ExtensionStore, vault: SecretVault | None):
        self.store, self.vault = store, vault
        self.admission = McpAdmission(store)
        self.sampler_factory = None
        # Filters attach to the emitting logger, not to its ancestors. Cover
        # the pinned SDK providers explicitly without changing other loggers.
        for name in ("mcp.client.auth.oauth2", "mcp.client.auth.extensions.client_credentials",
                     "mcp.client.auth.extensions.identity_assertion"):
            logger = logging.getLogger(name)
            if not any(isinstance(item, _OAuthLogFilter) for item in logger.filters):
                logger.addFilter(_OAuthLogFilter())

    def asset(self, scope: AuthScope, asset_id: str) -> tuple[dict[str, Any], McpConfig]:
        asset = self.store.get_asset(scope, asset_id)
        if asset["kind"] != "mcp" or not asset["enabled"]:
            raise ExtensionPermissionError("MCP 连接已停用或不存在")
        config = McpConfig.model_validate(asset["config"])
        if config.transport == "stdio" and config.build_artifact_id:
            from .stdio import resolve_stdio
            resolve_stdio(self.store, scope, artifact_id=config.build_artifact_id)
        elif config.transport == "stdio":
            template = self.store.get_asset(scope, config.stdio_template_id)
            if not template["enabled"] or template["kind"] != "stdio_template" or template["version"] != config.stdio_template_version:
                raise ExtensionConflict("stdio 执行模板已停用或变更，请重新选择模板")
        if config.template_id:
            template = self.store.get_asset(scope, config.template_id)
            if not template["enabled"] or template["visibility"] != "shared" or template["kind"] != "mcp" or template["version"] != config.template_version:
                raise ExtensionConflict("共享模板已停用或变更，请重新创建个人连接")
        return asset, config

    @asynccontextmanager
    async def _slot(self, scope: AuthScope, asset: dict[str, Any], config: McpConfig, *, user_wait: bool = False,
                    lifetime: float = 0, remote: bool = False, guard=None, cancelled=None):
        duration = config.connect_timeout + config.call_timeout + 30 + (INTERACTION_SECONDS if user_wait else 0) + lifetime
        ticket, generation, outcome = None, None, None
        feedback = McpFeedback()

        def begin():
            nonlocal ticket, generation
            ticket = self.admission.begin(scope, asset, config, duration=duration, remote=remote)
            generation = ticket.generation

        def claim(first):
            nonlocal generation
            generation = self.admission.claim(scope, asset, config, ticket, first=first)

        def check(*, waiting=False):
            current, _ = self.asset(scope, asset["id"])
            # Explicit credential edits bump config version. A live OAuth
            # owner may refresh while this check runs on another thread;
            # its token writes have their own lease/version bridge.
            if current["version"] != asset["version"] or (waiting or config.auth_type not in OAUTH_TYPES) and current["credential_version"] != asset["credential_version"]:
                raise ExtensionConflict("等待期间 MCP 连接或凭据已变更")
            if cancelled and cancelled():
                raise ExtensionPermissionError("任务已取消")
            # The caller's invocation/watch guards fence active operations;
            # here the external guard fences the owner before promotion.
            if waiting and guard:
                guard()

        try:
            await anyio.to_thread.run_sync(lambda: check(waiting=True))
            await _settled_local(begin)
            await anyio.to_thread.run_sync(lambda: check(waiting=True))
            first = True
            while generation is None:
                await anyio.to_thread.run_sync(lambda: check(waiting=True))
                await _settled_local(lambda: claim(first))
                first = False
                if generation is None:
                    await anyio.sleep(0.2)
            fenced, caught = [], []
            async with anyio.create_task_group() as tasks:
                async def watch():
                    renewed = time.monotonic()
                    while True:
                        await anyio.sleep(0.25)
                        try:
                            await anyio.to_thread.run_sync(check)
                            renew = time.monotonic() - renewed >= 3
                            await anyio.to_thread.run_sync(lambda: self.admission.check(scope, asset, ticket, credentials=config.auth_type not in OAUTH_TYPES, renew=renew))
                            if renew:
                                renewed = time.monotonic()
                        except Exception as exc:
                            fenced.append(exc)
                            tasks.cancel_scope.cancel()
                            return
                tasks.start_soon(watch)
                try:
                    yield ticket, feedback
                except BaseException as exc:
                    caught.append(exc)
                finally:
                    tasks.cancel_scope.cancel()
            if fenced:
                raise fenced[0]
            if caught:
                raise caught[0]
            outcome = "success" if remote else None
        except BaseException:
            outcome = "failure" if feedback.failed else None
            raise
        finally:
            if ticket:
                with anyio.CancelScope(shield=True):
                    await _settled_local(lambda: self.admission.finish(scope, asset, config, ticket, generation,
                                                                      outcome=outcome, retry_after=feedback.retry_after))

    def _static_headers(self, scope: AuthScope, asset_id: str, config: McpConfig) -> dict[str, str]:
        headers = {}
        if config.auth_type != "none" and not self.vault:
            raise SecretConfigurationError("部署尚未配置扩展主密钥")
        if config.auth_type == "bearer":
            token = self.vault.get(scope, asset_id, "token")
            if not token:
                raise AuthorizationRequired("请先设置此个人连接的 Bearer Token")
            headers["Authorization"] = "Bearer " + token
        elif config.auth_type == "api-key":
            token = self.vault.get(scope, asset_id, "api_key")
            if not token:
                raise AuthorizationRequired("请先设置此个人连接的 API Key")
            headers[config.api_key_header] = token
        elif config.auth_type == "headers":
            for name in config.secret_header_names:
                value = self.vault.get(scope, asset_id, "header." + name)
                if not value:
                    raise AuthorizationRequired("此连接缺少必需的个人请求头凭据")
                headers[name] = value
        if any("\r" in value or "\n" in value or len(value) > 8192 for value in headers.values()):
            raise ValueError("扩展凭据不能包含换行且必须小于 8 KiB")
        return headers

    @asynccontextmanager
    async def connect(self, scope: AuthScope, asset_id: str, *, allow_authorization: bool = False, interaction: McpInteraction | None = None,
                      lifetime: float = 0, message_handler=None, guard=None, cancelled=None, _candidate_artifact_id: str = "",
                      binding_nonce: str | None = None):
        asset, config = self.asset(scope, asset_id)
        if _candidate_artifact_id:
            if config.transport != "stdio" or not config.build_artifact_id or config.template_id:
                raise ExtensionPermissionError("只有独立的自动构建连接可以验证候选运行版本")
            from .builds import PackageBuilds
            PackageBuilds(self.store).runtime(scope, _candidate_artifact_id)
            config = config.model_copy(update={"build_artifact_id": _candidate_artifact_id})
        if asset["visibility"] != "personal":
            raise AuthorizationRequired("请先从共享模板创建个人连接")
        oauth_lease = None
        oauth_state_lock = threading.Lock()

        def release_oauth_lease_locked() -> None:
            nonlocal oauth_lease
            with oauth_state_lock:
                lease_to_release = oauth_lease
                oauth_lease = None
                if lease_to_release is not None:
                    self.store.release_lease(
                        scope, asset_id, "oauth", lease_to_release["lease_id"]
                    )

        if not 0 <= lifetime <= 900:
            raise ValueError("连接生命周期无效")
        budget = config.connect_timeout + config.call_timeout + (INTERACTION_SECONDS if interaction else 0) + lifetime
        async with self._slot(scope, asset, config, user_wait=interaction is not None, lifetime=lifetime,
                              remote=not _candidate_artifact_id, guard=guard, cancelled=cancelled) as (ticket, feedback):
            for attempt in (0, 1):
                allow_optimistic_freeze = attempt == 0
                used_optimistic_freeze = False
                saw_init_401 = False
                ready = False
                try:
                    async with AsyncExitStack() as stack:
                        stack.enter_context(remote_deadline(budget))
                        if config.transport == "stdio":
                            transport = open_stdio(self.store, self.vault, scope, asset_id, config.stdio_template_id,
                                                   artifact_id=config.build_artifact_id, operation_timeout=budget)
                            http, storage = None, None
                        else:
                            headers = self._static_headers(scope, asset_id, config)
                            auth, storage = None, None
                            if config.auth_type in OAUTH_TYPES:
                                if not self.vault or asset["visibility"] != "personal":
                                    raise AuthorizationRequired("请先从模板创建个人连接并配置扩展主密钥")
                                if attempt > 0:
                                    current_asset, _ = self.asset(scope, asset_id)
                                    if current_asset["version"] != asset["version"]:
                                        raise ExtensionConflict("重试期间连接或凭据已变更")
                                oauth_lease = self.store.acquire_lease(scope, asset_id, "oauth", ttl=budget + 30)
                                if oauth_lease is None:
                                    raise ExtensionConflict("此连接正在处理另一项授权或刷新")
                                storage = TokenStorage(
                                    self.store, self.vault, scope, asset_id, lease_id=oauth_lease["lease_id"], expected_version=asset["version"], config=config,
                                    on_refresh=lambda current: self.admission.refreshed(scope, asset, ticket, current, oauth_lease["lease_id"]),
                                )
                                if config.auth_type == "oauth" and not allow_authorization and await storage.get_tokens() is None:
                                    raise AuthorizationRequired()
                                auth = (DurableProvider(storage, config, allow_authorization=allow_authorization, binding_nonce=binding_nonce) if config.auth_type == "oauth"
                                        else machine_provider(storage, config))
                            def check_request():
                                with oauth_state_lock:
                                    active_lease = oauth_lease
                                    if storage and active_lease is not None:
                                        storage.check()
                                current, _ = self.asset(scope, asset_id)
                                credential_version = storage.credential_version if storage else asset["credential_version"]
                                if current["version"] != asset["version"] or (config.auth_type not in OAUTH_TYPES or active_lease is not None) and current["credential_version"] != credential_version:
                                    raise ExtensionConflict("发送请求前连接或凭据已变更")
                                if cancelled and cancelled():
                                    raise ExtensionPermissionError("任务已取消")
                                if guard:
                                    guard()

                            async def before_request(_request):
                                await anyio.to_thread.run_sync(check_request)
                                if allow_optimistic_freeze:
                                    await freeze_oauth(_request)

                            async def track_init_401(response):
                                nonlocal saw_init_401
                                if not ready and response.status_code == 401:
                                    saw_init_401 = True

                            async def freeze_oauth(request=None):
                                nonlocal oauth_lease, used_optimistic_freeze
                                with oauth_state_lock:
                                    current_lease = oauth_lease
                                if not storage or not current_lease or http is None:
                                    return
                                token = await storage.get_tokens()
                                if not token or token.expires_in is not None and token.expires_in <= 0:
                                    return
                                authorization = "Bearer " + token.access_token
                                if request is not None and (
                                    request.url.copy_with(query=None) != httpx2.URL(config.url).copy_with(query=None)
                                    or request.headers.get("Authorization") != authorization
                                ):
                                    return
                                # Token acquisition is complete. Release before the
                                # MCP handshake/RPC, retaining one fixed token and
                                # never replaying a write after a late 401.
                                http.auth = None
                                http.headers["Authorization"] = authorization

                                async def same_origin_only(request):
                                    if origin(str(request.url)) != origin(config.url):
                                        raise ExtensionPermissionError("禁止向其他来源转发个人凭据")

                                http.event_hooks["request"].append(same_origin_only)
                                if allow_optimistic_freeze and not ready:
                                    used_optimistic_freeze = True
                                await anyio.to_thread.run_sync(release_oauth_lease_locked)

                            # HTTP hooks run before DNS. Recheck at the actual send
                            # boundary too, including static credentials and SSE.
                            provider_auth, static_headers, http = auth, headers, None

                            def factory(headers=None, timeout=None, auth=None):
                                nonlocal http
                                http = httpx2.AsyncClient(
                                    headers={**static_headers, **(headers or {})}, auth=auth if auth is not None else provider_auth,
                                    timeout=timeout if timeout is not None else httpx2.Timeout(config.stream_timeout, connect=config.connect_timeout),
                                    trust_env=False, follow_redirects=False,
                                    event_hooks={"response": [track_init_401, feedback.response], "request": [before_request]},
                                    transport=GuardedTransport(NetworkPolicy(scope=scope, database_path=self.store.path), resource_url=config.url,
                                                               secret_headers=set(static_headers), request_guard=check_request),
                                )
                                return http

                            if config.transport == "sse":
                                # SDK owns the one client created by this factory.
                                transport = sse_client(config.url, timeout=config.connect_timeout, sse_read_timeout=config.stream_timeout,
                                                       httpx_client_factory=factory, auth=auth)
                            else:
                                http = await stack.enter_async_context(factory())
                                transport = streamable_http_client(config.url, http_client=http, max_sse_event_size=256 * 1024)
                                if allow_optimistic_freeze:
                                    await freeze_oauth()
                        # Some stdio MCP servers close the pipe when they receive
                        # the SDK's auto-discovery probe. Keep HTTP auto-negotiation,
                        # while using the stable initialize flow for an unspecified
                        # stdio mode. An explicit 2026 mode remains authoritative.
                        client_mode = (
                            "legacy"
                            if config.transport == "stdio" and config.mode == "auto"
                            else config.mode
                        )
                        client = await stack.enter_async_context(Client(
                            transport, mode=client_mode, cache=None, read_timeout_seconds=config.call_timeout,
                            elicitation_callback=interaction.elicit if interaction else None,
                            list_roots_callback=interaction.roots if interaction and config.roots_enabled else None,
                            sampling_callback=interaction.sample if interaction and config.sampling_enabled and interaction.sampler_factory else None,
                            message_handler=message_handler,
                        ))
                        if storage and http and oauth_lease:
                            # OAuth had to refresh or re-authorize during init.
                            # Freeze the resulting token before yielding so
                            # concurrent calls do not wait on the refresh lease.
                            token = await storage.get_tokens()
                            if not token:
                                raise AuthorizationRequired()
                            await freeze_oauth()
                            if oauth_lease:
                                raise AuthorizationRequired("OAuth 令牌已到期，请重试连接")
                        ready = True
                        yield client, http, storage, asset, config
                        return
                except (AuthorizationRequired, ExtensionConflict, ExtensionPermissionError, SecretConfigurationError, ExtensionQuotaExceeded, StdioUnavailable):
                    raise
                except ExceptionGroup as group:
                    # Preserve SDK task-group wrapped domain errors; discard raw bodies.
                    def find(error):
                        if isinstance(error, (AuthorizationRequired, ExtensionConflict, ExtensionPermissionError, SecretConfigurationError, ExtensionQuotaExceeded, StdioUnavailable)):
                            return error
                        if isinstance(error, BaseExceptionGroup):
                            return next((item for child in error.exceptions if (item := find(child)) is not None), None)
                        return None
                    domain = find(group)
                    if domain:
                        raise domain from None
                    if interaction and interaction.resource_failed:
                        raise ExtensionPermissionError("MCP 输入或资源权限请求已被拒绝、取消或失效") from None
                    if not ready and attempt == 0 and used_optimistic_freeze and saw_init_401:
                        continue
                    if not _candidate_artifact_id:
                        feedback.record(group, connecting=not ready)
                    raise UpstreamError(_network_failure_message(group) or "MCP 连接中断或服务响应无效，请检查连接并重试") from None
                except Exception as exc:
                    if interaction and interaction.resource_failed:
                        raise ExtensionPermissionError("MCP 输入或资源权限请求已被拒绝、取消或失效") from None
                    if not ready and attempt == 0 and used_optimistic_freeze and saw_init_401:
                        continue
                    if not _candidate_artifact_id:
                        feedback.record(exc, connecting=not ready)
                    raise UpstreamError(_network_failure_message(exc) or "MCP 连接失败或请求超时，请检查连接和个人授权") from None
                finally:
                    release_oauth_lease_locked()

    @staticmethod
    async def _pages(method, field: str, *, guard: Callable[[], None] | None = None) -> list[dict[str, Any]]:
        values, cursors, cursor = [], set(), None
        for _ in range(32):
            if guard:
                guard()
            page = await method(cursor=cursor)
            if guard:
                guard()
            values.extend(item.model_dump(mode="json", by_alias=True, exclude_none=True) for item in getattr(page, field))
            if len(values) > 512:
                raise ValueError("MCP 目录条目超过 512")
            cursor = page.next_cursor
            if not cursor:
                names = [item.get("name", item.get("uri", item.get("uriTemplate"))) for item in values]
                if len(set(names)) != len(names):
                    raise ValueError("MCP 目录存在重复标识")
                return values
            if cursor in cursors or len(cursor) > 2048:
                raise ValueError("MCP 目录分页游标异常")
            cursors.add(cursor)
        raise ValueError("MCP 目录分页超过上限")

    async def discover(self, scope: AuthScope, asset_id: str, *, persist: bool = True, allow_authorization: bool = False,
                       _candidate_artifact_id: str = "", binding_nonce: str | None = None) -> dict[str, Any]:
        if _candidate_artifact_id and persist:
            raise ValueError("候选版本目录不能覆盖当前连接目录")
        revision = await anyio.to_thread.run_sync(lambda: self.store.catalog_revision(scope, asset_id))
        async with self.connect(scope, asset_id, allow_authorization=allow_authorization, binding_nonce=binding_nonce, **({"_candidate_artifact_id": _candidate_artifact_id} if _candidate_artifact_id else {})) as (client, _http, _storage, asset, config):
            with remote_deadline(config.call_timeout):
                capabilities = client.server_capabilities
                tools = await self._pages(client.list_tools, "tools") if capabilities.tools else []

                def validate_tools():
                    for tool in tools:
                        validate_schema(tool["inputSchema"], "json-schema-2020-12")
                        if tool.get("outputSchema"):
                            validate_schema(tool["outputSchema"], "json-schema-2020-12")

                await _settled_local(validate_tools)
                resources = await self._pages(client.list_resources, "resources") if capabilities.resources else []
                templates = await self._pages(client.list_resource_templates, "resource_templates") if capabilities.resources else []
                prompts = await self._pages(client.list_prompts, "prompts") if capabilities.prompts else []
                catalog = {"protocol_version": client.protocol_version, "server": client.server_info.model_dump(mode="json"),
                           "tools": tools, "resources": resources, "resource_templates": templates, "prompts": prompts}

                def publish():
                    encode(catalog, limit=2 * 1024 * 1024)
                    latest = self.store.get_asset(scope, asset_id)
                    if latest["version"] != asset["version"] or not latest["enabled"]:
                        raise ExtensionConflict("连接已变更，丢弃目录响应")
                    if persist:
                        self.store.save_catalog(scope, asset_id, catalog, version=asset["version"], credential_version=latest["credential_version"], revision=revision)
                    else:
                        with self.store.connection(write=True) as connection:
                            self.store._audit(connection, scope, asset_id, "connection.test")

                await _settled_local(publish)
                return catalog

    async def call_tool(self, scope: AuthScope, asset_id: str, name: str, arguments: dict[str, Any], *,
                        expected_digest: str, approval_requester: Callable | None = None, cancelled: Callable[[], bool] | None = None,
                        guard: Callable[[], None] | None = None, input_context: dict | None = None, sampler_factory=None) -> dict[str, Any]:
        async with tracked_activity(self.store, scope, asset_id, "tool", name, input_context) as (progress, activity_check, status):
            def check():
                activity_check()
                if guard:
                    guard()
            result = await self._call_tool(scope, asset_id, name, arguments, expected_digest=expected_digest,
                                           approval_requester=approval_requester, cancelled=cancelled, guard=check,
                                           input_context=input_context, progress=progress, sampler_factory=sampler_factory)
            status["remote_error"] = bool(result.get("isError"))
            return result

    async def _call_tool(self, scope: AuthScope, asset_id: str, name: str, arguments: dict[str, Any], *,
                         expected_digest: str, approval_requester: Callable | None = None, cancelled: Callable[[], bool] | None = None,
                         guard: Callable[[], None] | None = None, input_context: dict | None = None, progress=None, sampler_factory=None) -> dict[str, Any]:
        asset, config = self.asset(scope, asset_id)
        snapshot = self.store.get_catalog(scope, asset_id)
        if snapshot["stale"]:
            raise ExtensionConflict("请先同步此连接的工具目录")
        definition = next((item for item in snapshot["catalog"]["tools"] if item["name"] == name), None)
        policy = self.store.tool_policy(scope, asset_id, name)
        if not definition or not policy or not policy["enabled"] or policy["schema_digest"] != expected_digest or definition_digest(definition) != expected_digest:
            raise ExtensionPermissionError("此工具未获授权或定义已变更，请重新审核")
        # Acquire the cross-worker budget before spawning a schema worker, and
        # keep its bounded CPU work off the HTTP event loop.
        async with self._slot(scope, asset, config, guard=guard, cancelled=cancelled):
            await _settled_local(lambda: validate_arguments(definition["inputSchema"], "json-schema-2020-12", arguments))
        if policy["require_approval"]:
            if not approval_requester:
                raise ExtensionPermissionError("此工具必须逐次确认，当前调用缺少审批上下文")
            approval = {
                "approval_id": "appr_" + uuid.uuid4().hex, "api_path": f"mcp:{asset_id}:{name}",
                "api_id": f"mcp:{asset_id}:{name}", "canonical_action": name,
                "payload": arguments, "warning": f"确认调用外部工具 {asset['name']} / {name}",
                "target_summary": asset["name"], "timeout_seconds": 300,
            }
            decision = await anyio.to_thread.run_sync(approval_requester, approval)
            if decision != "approve":
                raise ExtensionPermissionError("用户已取消此工具调用")
        if cancelled and cancelled():
            raise ExtensionPermissionError("任务已取消")
        if guard:
            guard()

        def queued_guard():
            active, _ = self.asset(scope, asset_id)
            if active["version"] != asset["version"] or self.store.tool_policy(scope, asset_id, name) != policy:
                raise ExtensionConflict("等待期间连接或工具策略已变更")
            if guard:
                guard()

        def check_current():
            active, _ = self.asset(scope, asset_id)
            credential_version = storage.credential_version if storage else asset["credential_version"]
            if active["version"] != asset["version"] or config.auth_type not in OAUTH_TYPES and active["credential_version"] != credential_version or self.store.tool_policy(scope, asset_id, name) != policy:
                raise ExtensionConflict("等待期间连接、凭据或工具策略已变更")
            if cancelled and cancelled():
                raise ExtensionPermissionError("任务已取消")
            if guard:
                guard()

        interaction = McpInteraction(McpInputs(self.store, self.vault), scope, asset_id, input_context, check_current, cancelled,
                                     config=config, sampler_factory=sampler_factory or self.sampler_factory) if input_context else None
        async with self.connect(scope, asset_id, interaction=interaction, guard=queued_guard, cancelled=cancelled) as (client, http, storage, current, live_config):
            # Bound preflight and all RPC rounds together. Expiry is a typed
            # request timeout; ordinary local timeouts remain distinct.
            with remote_deadline(max(INTERACTION_SECONDS, config.connect_timeout + config.call_timeout) if interaction else config.connect_timeout + config.call_timeout):
                # Revalidate after human/network waits, including remote schema drift.
                latest = self.store.get_asset(scope, asset_id)
                live_policy = self.store.tool_policy(scope, asset_id, name)
                if latest["version"] != asset["version"] or not latest["enabled"] or live_policy != policy:
                    raise ExtensionConflict("等待期间连接或工具策略已变更")
                live = next((item for item in await self._pages(client.list_tools, "tools") if item["name"] == name), None)
                if not live or definition_digest(live) != expected_digest:
                    raise ExtensionConflict("远端工具定义已变更，请重新同步并审核")
                active, _ = self.asset(scope, asset_id)
                if active["version"] != asset["version"] or self.store.tool_policy(scope, asset_id, name) != policy:
                    raise ExtensionConflict("等待期间连接或工具策略已变更")
                if guard:
                    guard()

                async def verify_continuation():
                    check_current()
                    live = next((item for item in await self._pages(client.list_tools, "tools") if item["name"] == name), None)
                    if not live or definition_digest(live) != expected_digest:
                        raise ExtensionConflict("远端工具定义已变更，请重新同步并审核")
                    check_current()

                if interaction:
                    interaction.verifier = verify_continuation
                # connect() froze the token and released its refresh lease;
                # every RPC keeps the same origin guard without auth replay.
                if cancelled and cancelled():
                    raise ExtensionPermissionError("任务已取消")
                fenced_error = None
                async def watch_revocation(cancel_scope):
                    nonlocal fenced_error
                    while True:
                        await anyio.sleep(0.25)
                        try:
                            await anyio.to_thread.run_sync(check_current)
                            revoked = False
                        except (ExtensionConflict, ExtensionPermissionError, ValueError) as exc:
                            fenced_error = exc
                            revoked = True
                        if revoked or cancelled and cancelled():
                            cancel_scope.cancel()
                            return
                value = None
                async with anyio.create_task_group() as tasks:
                    tasks.start_soon(watch_revocation, tasks.cancel_scope)
                    try:
                        if interaction:
                            async def operation(responses, state):
                                callback, close = await progress()
                                try:
                                    return await client.session.call_tool(
                                        name, arguments, read_timeout_seconds=max(INTERACTION_SECONDS, config.call_timeout), progress_callback=callback,
                                        input_responses=responses, request_state=state, allow_input_required=True,
                                    )
                                finally:
                                    await close()
                            value = bounded_result(await interaction.drive(operation))
                        else:
                            # Use Session's explicit operation: high-level
                            # Client.call_tool can re-list and retry a changed
                            # modern schema without a new local review.
                            callback, close = await progress()
                            try:
                                value = bounded_result(await client.session.call_tool(name, arguments, read_timeout_seconds=config.call_timeout, progress_callback=callback))
                            finally:
                                await close()
                    finally:
                        tasks.cancel_scope.cancel()
                if fenced_error:
                    raise fenced_error
                if value is None:
                    raise ExtensionPermissionError("任务已取消或连接权限已撤销；远端副作用请核对服务端结果")
                if definition.get("outputSchema") and value.get("structuredContent") is not None:
                    await _settled_local(lambda: validate_arguments(
                        definition["outputSchema"], "json-schema-2020-12", value["structuredContent"],
                        max_bytes=2 * 1024 * 1024, label="MCP 工具输出",
                    ))
                # RPC completion and local validation can outlast the watcher.
                # Accept the result only under the original, still-current grant.
                check_current()
                with self.store.connection(write=True) as connection:
                    self.store._audit(connection, scope, asset_id, "tool.call:" + hashlib.sha256(name.encode()).hexdigest()[:16])
                return value

    async def read(self, scope: AuthScope, asset_id: str, kind: str, name: str, arguments: dict[str, str] | None = None, *,
                   input_context: dict | None = None, guard: Callable[[], None] | None = None,
                   cancelled: Callable[[], bool] | None = None, sampler_factory=None,
                   expected_command_digest: str | None = None) -> dict[str, Any]:
        async with tracked_activity(self.store, scope, asset_id, kind, name, input_context) as (progress, activity_check, _status):
            def check():
                activity_check()
                if guard:
                    guard()
            return await self._read(scope, asset_id, kind, name, arguments, input_context=input_context, guard=check,
                                    cancelled=cancelled, progress=progress, sampler_factory=sampler_factory,
                                    expected_command_digest=expected_command_digest)

    async def _read(self, scope: AuthScope, asset_id: str, kind: str, name: str, arguments: dict[str, str] | None = None, *,
                    input_context: dict | None = None, guard: Callable[[], None] | None = None,
                    cancelled: Callable[[], bool] | None = None, progress=None, sampler_factory=None,
                    expected_command_digest: str | None = None) -> dict[str, Any]:
        snapshot = self.store.get_catalog(scope, asset_id)
        if snapshot["stale"]:
            raise ExtensionConflict("请先同步资源和提示目录")
        field, identity = ("resources", "uri") if kind == "resource" else ("prompts", "name")
        matched = any(item.get(identity) == name for item in snapshot["catalog"][field])
        if kind == "resource" and not matched:
            matched = any(UriTemplate.parse(item["uriTemplate"]).match(name) is not None for item in snapshot["catalog"].get("resource_templates", []))
        if kind not in {"resource", "prompt"} or not matched:
            raise ExtensionPermissionError("此资源或提示不在已批准连接目录中")
        asset, _config = self.asset(scope, asset_id)

        def check_command_pin(active, catalog=None):
            if expected_command_digest is None:
                return
            current = catalog if catalog is not None else self.store.get_catalog(scope, asset_id)
            selected = next((item for item in (current["catalog"] or {}).get("prompts", []) if item["name"] == name), None)
            if (kind != "prompt" or current["stale"] or selected is None
                    or definition_digest({"connection_version": active["version"], "prompt": selected}) != expected_command_digest):
                raise ExtensionConflict("命令版本已变更，请重新选择后发送")

        check_command_pin(asset, snapshot)

        def queued_guard():
            active, _ = self.asset(scope, asset_id)
            if active["version"] != asset["version"]:
                raise ExtensionConflict("等待期间连接已变更")
            check_command_pin(active)
            if guard:
                guard()

        def check_current():
            active, _ = self.asset(scope, asset_id)
            credential_version = _storage.credential_version if _storage else asset["credential_version"]
            # Any leased OAuth refresh may advance credentials while this RPC
            # keeps its frozen token. Explicit edits/revocation bump version.
            if active["version"] != asset["version"] or _config.auth_type not in OAUTH_TYPES and active["credential_version"] != credential_version:
                raise ExtensionConflict("等待期间连接或授权已变更")
            check_command_pin(active)
            if cancelled and cancelled():
                raise ExtensionPermissionError("任务已取消")
            if guard:
                guard()

        interaction = McpInteraction(McpInputs(self.store, self.vault), scope, asset_id, input_context, check_current, cancelled,
                                     config=_config, sampler_factory=sampler_factory or self.sampler_factory) if input_context else None
        async with self.connect(scope, asset_id, interaction=interaction, guard=queued_guard, cancelled=cancelled) as (client, _http, _storage, _asset, config):
            with remote_deadline(max(INTERACTION_SECONDS, config.connect_timeout + config.call_timeout) if interaction else config.connect_timeout + config.call_timeout):
                async def verify_continuation():
                    check_current()
                    if kind == "resource":
                        current_resources = await self._pages(client.list_resources, "resources")
                        current_templates = await self._pages(client.list_resource_templates, "resource_templates")
                        unchanged = (current_resources == snapshot["catalog"]["resources"] and current_templates == snapshot["catalog"].get("resource_templates", []))
                    else:
                        unchanged = await self._pages(client.list_prompts, "prompts") == snapshot["catalog"]["prompts"]
                    if not unchanged:
                        raise ExtensionConflict("远端资源或提示目录已变更，请重新同步")
                    check_current()

                if interaction:
                    interaction.verifier = verify_continuation
                else:
                    await verify_continuation()

                async def operation(responses=None, state=None):
                    # Public send_request exposes progress for methods whose
                    # convenience verbs do not accept a progress callback.
                    if kind == "resource":
                        request = types.ReadResourceRequest(params=types.ReadResourceRequestParams(uri=name, input_responses=responses, request_state=state))
                        adapter = TypeAdapter(types.ReadResourceResult | types.InputRequiredResult)
                    else:
                        request = types.GetPromptRequest(params=types.GetPromptRequestParams(name=name, arguments=arguments, input_responses=responses, request_state=state))
                        adapter = TypeAdapter(types.GetPromptResult | types.InputRequiredResult)
                    callback, close = await progress()
                    try:
                        result = await client.session.send_request(
                            request, adapter, progress_callback=callback,
                            request_read_timeout_seconds=max(INTERACTION_SECONDS, config.call_timeout) if interaction else config.call_timeout,
                        )
                    finally:
                        await close()
                    if isinstance(result, types.InputRequiredResult) and interaction is None:
                        raise ExtensionPermissionError("此调用没有用户输入上下文")
                    return result

                value = None
                fenced_error = None
                async with anyio.create_task_group() as tasks:
                    async def watch():
                        nonlocal fenced_error
                        while True:
                            await anyio.sleep(0.25)
                            try:
                                await anyio.to_thread.run_sync(check_current)
                            except (ValueError, PermissionError) as exc:
                                fenced_error = exc
                                tasks.cancel_scope.cancel()
                                return
                    tasks.start_soon(watch)
                    try:
                        value = await interaction.drive(operation) if interaction else await operation()
                    finally:
                        tasks.cancel_scope.cancel()
                if fenced_error:
                    raise fenced_error
                if value is None:
                    raise ExtensionPermissionError("任务已取消或连接权限已撤销")
                check_current()
                return bounded_result(value)

    async def complete(self, scope: AuthScope, asset_id: str, kind: str, name: str, argument_name: str, value: str,
                       context: dict[str, str] | None = None) -> dict[str, Any]:
        from mcp.types import ResourceTemplateReference, PromptReference
        snapshot = self.store.get_catalog(scope, asset_id)
        if snapshot["stale"]:
            raise ExtensionConflict("请先同步资源和提示目录")
        if kind == "resource-template" and any(item["uriTemplate"] == name for item in snapshot["catalog"]["resource_templates"]):
            ref = ResourceTemplateReference(type="ref/resource", uri=name)
        elif kind == "prompt" and any(item["name"] == name for item in snapshot["catalog"]["prompts"]):
            ref = PromptReference(type="ref/prompt", name=name)
        else:
            raise ExtensionPermissionError("参数补全目标不在已同步目录中")
        async with self.connect(scope, asset_id) as (client, _http, storage, asset, config):
            def check_current():
                current, _ = self.asset(scope, asset_id)
                credential_version = storage.credential_version if storage else asset["credential_version"]
                if current["version"] != asset["version"] or config.auth_type not in OAUTH_TYPES and current["credential_version"] != credential_version:
                    raise ExtensionConflict("补全期间连接或凭据已变更")

            field, method = (("resource_templates", client.list_resource_templates) if kind == "resource-template"
                             else ("prompts", client.list_prompts))
            with remote_deadline(config.call_timeout):
                live = await self._pages(method, field, guard=check_current)
                if live != snapshot["catalog"][field]:
                    raise ExtensionConflict("远端资源或提示目录已变更，请重新同步")
            # The SDK owns this single RPC's deadline. A competing identical
            # outer timer can mask REQUEST_TIMEOUT as a local cancellation.
            return bounded_result(await client.complete(ref, {"name": argument_name, "value": value}, context))
