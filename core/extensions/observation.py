"""Version-aware MCP observation; network objects belong to one leased worker."""

from __future__ import annotations

import hashlib
import sqlite3
import time
import warnings
from contextlib import AsyncExitStack, suppress

import anyio
from mcp import MCPDeprecationWarning, types
from mcp.client.subscriptions import (
    ListenNotSupportedError,
    PromptsListChanged,
    ResourcesListChanged,
    ResourceUpdated,
    SubscriptionLost,
    ToolsListChanged,
)

from .admission import McpBusy
from .contracts import validate_schema
from .mcp_runtime import McpRuntime, UpstreamError, bounded_result
from .oauth import AuthorizationRequired
from .observation_store import McpObservations
from .store import ExtensionConflict, ExtensionPermissionError, encode

LEGACY_PING_SECONDS = 10
LEGACY_SNAPSHOT_SECONDS = 30


class WatchDisconnected(ConnectionError):
    pass


class WatchUnsupported(ExtensionPermissionError):
    pass


def _watch_error(error):
    """Flatten bounded task-group leaves without turning revocation into retry."""
    pending, leaves, visited = [error], [], 0
    while pending and visited < 128:
        current = pending.pop()
        visited += 1
        if isinstance(current, BaseExceptionGroup):
            pending.extend(reversed(current.exceptions))
        else:
            leaves.append(current)
    if pending or not leaves:
        return error
    if all(isinstance(leaf, (WatchDisconnected, SubscriptionLost, UpstreamError)) for leaf in leaves):
        return WatchDisconnected()
    for kind in (AuthorizationRequired, WatchUnsupported, ListenNotSupportedError, ExtensionConflict,
                 ExtensionPermissionError, ValueError, sqlite3.Error, OSError):
        for leaf in leaves:
            if isinstance(leaf, kind) and not isinstance(leaf, (WatchDisconnected, SubscriptionLost, UpstreamError)):
                return leaf
    return leaves[0] if len(leaves) == 1 else error


class McpObserver:
    def __init__(self, runtime: McpRuntime):
        self.runtime = runtime
        self.observations = McpObservations(runtime.store)

    def _require_mcp_enabled(self, scope) -> None:
        from core.agent.capabilities import CAPABILITY_CATALOG, parse_capability_policy
        from core.network_rules import CAPABILITY_POLICY_KEY
        from core.persistence import SqliteAppSettingsStore

        row = SqliteAppSettingsStore(self.runtime.store.path).get(
            CAPABILITY_POLICY_KEY,
            issuer=scope.issuer,
            tenant_id=scope.tenant_id,
        )
        disabled, _enabled, _web_read, _ext_net = parse_capability_policy(
            row["value"] if row else None,
            CAPABILITY_CATALOG,
        )
        if "mcp" in disabled:
            raise ExtensionPermissionError("管理员已关闭 MCP 连接能力")

    async def _snapshot(self, client, uris, config, check):
        with anyio.fail_after(config.call_timeout):
            capabilities = client.server_capabilities
            catalog = {}
            for field, method, enabled in [
                ("tools", client.list_tools, capabilities.tools),
                ("resources", client.list_resources, capabilities.resources),
                ("resource_templates", client.list_resource_templates, capabilities.resources),
                ("prompts", client.list_prompts, capabilities.prompts),
            ]:
                check()
                catalog[field] = await self.runtime._pages(method, field, guard=check) if enabled else []
                check()
            for definition in catalog["tools"]:
                await anyio.to_thread.run_sync(validate_schema, definition["inputSchema"], "json-schema-2020-12")
                if definition.get("outputSchema"):
                    await anyio.to_thread.run_sync(validate_schema, definition["outputSchema"], "json-schema-2020-12")
            text = encode(catalog, limit=2 * 1024 * 1024).encode()
            summary = {"digest": hashlib.sha256(text).hexdigest(), "updated_at": time.time(),
                       **{field: len(values) for field, values in catalog.items()},
                       "tools_digest": hashlib.sha256(encode(catalog["tools"], limit=2 * 1024 * 1024).encode()).hexdigest()}
            resources = []
            known = {item["uri"] for item in catalog["resources"]}
            for uri in uris:
                check()
                if uri not in known:
                    raise ExtensionConflict("监听资源已离开远端目录，请重新同步")
                # Explicitly selected reads only; bodies are bounded then
                # reduced to a digest. No implicit input, file or URL access.
                value = bounded_result(await client.session.read_resource(uri))
                check()
                text = encode(value, limit=2 * 1024 * 1024).encode()
                resources.append({"uri": uri, "digest": hashlib.sha256(text).hexdigest(), "bytes": len(text), "updated_at": time.time()})
            return summary, resources

    async def _connection(self, scope, job_id, owner, result, *, on_connected=None):
        observations = self.observations
        payload = await anyio.to_thread.run_sync(observations.check, scope, job_id, owner)
        asset_id = (await anyio.to_thread.run_sync(observations.store.get_job, scope, job_id))["asset_id"]
        pending, lost, initialized, cleanup = set(), False, False, False
        result["honored"] = None

        def check():
            # OAuth listeners retain a frozen token while any sibling may
            # refresh. Explicit edits change config version and remain fenced.
            # Cleanup may run after the owner has been stopped. Keep the
            # asset and transport fences active for the final unsubscribe
            # request, but do not let the already-cancelled observation job
            # block its own remote cleanup.
            if not cleanup:
                self._require_mcp_enabled(scope)
                observations.check(scope, job_id, owner, credentials=initialized)
            self.runtime.asset(scope, asset_id)

        async def notify(message):
            nonlocal lost
            if isinstance(message, Exception):
                lost = True
                return
            kind = {
                "notifications/tools/list_changed": "tools",
                "notifications/resources/list_changed": "resources",
                "notifications/prompts/list_changed": "prompts",
            }.get(message.method)
            honored = result.get("honored") or {}
            if kind and honored.get(kind + "_list_changed"):
                pending.add((kind, ""))
            elif isinstance(message, types.ResourceUpdatedNotification):
                # Count each coalesced notice once, independently of how many
                # resources are subscribed. Refetch still uses only the exact
                # approved URI set, never this server-supplied URI.
                if str(message.params.uri) in honored.get("resource_subscriptions", []):
                    pending.add(("resource", str(message.params.uri)))

        async with self.runtime.connect(scope, asset_id, lifetime=max(1, payload["expires_at"] - time.time()),
                                        message_handler=notify, guard=check) as (client, _http, _storage, _asset, config):
            initialized = True
            await anyio.to_thread.run_sync(lambda: observations.check(scope, job_id, owner))
            if on_connected:
                on_connected()
            result["protocol"] = client.protocol_version
            clean_end = False
            async with AsyncExitStack() as stack:
                capabilities = client.server_capabilities
                if client.protocol_version == "2026-07-28":
                    if not any(cap and cap.list_changed for cap in (capabilities.tools, capabilities.resources, capabilities.prompts)) and not (
                        payload["resource_uris"] and capabilities.resources and capabilities.resources.subscribe
                    ):
                        raise WatchUnsupported("服务未声明任何监听能力")
                    subscription = await stack.enter_async_context(client.listen(
                        tools_list_changed=True, resources_list_changed=True, prompts_list_changed=True,
                        resource_subscriptions=payload["resource_uris"],
                    ))
                    result["honored"] = subscription.honored.model_dump(mode="json", by_alias=False, exclude_none=True)
                    if not any(result["honored"].values()):
                        raise WatchUnsupported("服务未接受任何监听范围")
                    honored_uris = set(result["honored"].get("resource_subscriptions", []))
                    if not honored_uris.issubset(set(payload["resource_uris"])):
                        raise WatchUnsupported("服务确认了未请求的资源")
                else:
                    subscription = None
                    result["honored"] = {
                        "tools_list_changed": bool(capabilities.tools and capabilities.tools.list_changed),
                        "resources_list_changed": bool(capabilities.resources and capabilities.resources.list_changed),
                        "prompts_list_changed": bool(capabilities.prompts and capabilities.prompts.list_changed),
                        "resource_subscriptions": [],
                    }
                    if payload["resource_uris"] and not (capabilities.resources and capabilities.resources.subscribe):
                        raise WatchUnsupported("历史服务未声明资源订阅能力")
                    for uri in payload["resource_uris"]:
                        with warnings.catch_warnings():
                            warnings.simplefilter("ignore", MCPDeprecationWarning)
                            await client.session.subscribe_resource(uri)
                        result["honored"]["resource_subscriptions"].append(uri)
                        async def unsubscribe(uri=uri):
                            nonlocal cleanup
                            cleanup = True
                            # Legacy SSE POSTs use a background writer. Keep
                            # cleanup enabled through client close so its
                            # unsubscribe can pass the final transport guard.
                            # The RPC awaits a reply, but cancellation may stop
                            # the writer before remote acknowledgement.
                            with anyio.CancelScope(shield=True):
                                with anyio.move_on_after(2):
                                    with suppress(Exception), warnings.catch_warnings():
                                        warnings.simplefilter("ignore", MCPDeprecationWarning)
                                        await client.session.unsubscribe_resource(uri)
                        stack.push_async_callback(unsubscribe)
                    if not any(result["honored"].values()):
                        raise WatchUnsupported("历史服务未声明任何变化通知能力")

                # Open the listener before refetching. A concurrent notice is
                # queued and processed after this baseline, not silently lost.
                active_uris = result["honored"].get("resource_subscriptions", [])
                summary, resources = await self._snapshot(client, active_uris, config, check)
                approved = await anyio.to_thread.run_sync(self.runtime.store.get_catalog, scope, asset_id)
                approved_catalog = {
                    field: approved["catalog"].get(field, [])
                    for field in ("tools", "resources", "resource_templates", "prompts")
                }
                approved_text = encode(approved_catalog, limit=2 * 1024 * 1024).encode()
                catalog_changed = hashlib.sha256(approved_text).hexdigest() != summary["digest"]
                result.update(catalog_snapshot=summary, resource_snapshots=resources)
                await anyio.to_thread.run_sync(
                    lambda: observations.record(
                        scope, job_id, owner, result, invalidate=catalog_changed, disable_tools=catalog_changed
                    )
                )

                async def modern_events():
                    nonlocal lost, clean_end
                    try:
                        async for event in subscription:
                            if isinstance(event, ToolsListChanged):
                                pending.add(("tools", ""))
                            elif isinstance(event, ResourcesListChanged):
                                pending.add(("resources", ""))
                            elif isinstance(event, PromptsListChanged):
                                pending.add(("prompts", ""))
                            elif isinstance(event, ResourceUpdated):
                                if event.uri in honored_uris:
                                    pending.add(("resource", event.uri))
                        clean_end = True
                    except SubscriptionLost:
                        lost = True

                last_ping, last_snapshot = time.monotonic(), time.monotonic()
                async with anyio.create_task_group() as tasks:
                    if subscription:
                        tasks.start_soon(modern_events)
                    try:
                        while True:
                            await anyio.sleep(0.25)
                            await anyio.to_thread.run_sync(check)
                            if pending:
                                batch = set(pending)
                                pending.clear()
                                result["event_count"] += len(batch)
                                if result["event_count"] > 1000:
                                    raise WatchUnsupported("监听通知超过预算")
                                changed_catalog = any(kind != "resource" for kind, _ in batch)
                                # Persist the final notice before honoring a
                                # graceful close or reconnecting a lost stream.
                                await anyio.to_thread.run_sync(
                                    lambda: observations.record(
                                        scope,
                                        job_id,
                                        owner,
                                        result,
                                        invalidate=changed_catalog,
                                        disable_tools=any(kind == "tools" for kind, _ in batch),
                                    )
                                )
                                if not lost and not clean_end:
                                    previous = result["catalog_snapshot"]
                                    summary, resources = await self._snapshot(client, active_uris, config, check)
                                    catalog_changed = summary["digest"] != previous["digest"]
                                    tools_changed = summary["tools_digest"] != previous.get("tools_digest")
                                    result.update(catalog_snapshot=summary, resource_snapshots=resources)
                                    await anyio.to_thread.run_sync(
                                        lambda: observations.record(
                                            scope,
                                            job_id,
                                            owner,
                                            result,
                                            invalidate=catalog_changed,
                                            disable_tools=tools_changed,
                                        )
                                    )
                                    last_snapshot = time.monotonic()
                            if lost or clean_end:
                                raise WatchDisconnected()
                            if not subscription and time.monotonic() - last_ping >= LEGACY_PING_SECONDS:
                                await anyio.to_thread.run_sync(check)
                                with anyio.fail_after(min(3, config.call_timeout)):
                                    await client.session.send_ping()
                                last_ping = time.monotonic()
                            if not subscription and time.monotonic() - last_snapshot >= LEGACY_SNAPSHOT_SECONDS:
                                # Legacy GET may silently reconnect inside the
                                # SDK. Reconcile persistent changes; this does
                                # not promise zero missed transient events.
                                summary, resources = await self._snapshot(client, active_uris, config, check)
                                previous = result["catalog_snapshot"]
                                changed_catalog = summary["digest"] != previous["digest"]
                                changed_tools = summary["tools_digest"] != previous.get("tools_digest")
                                result.update(catalog_snapshot=summary, resource_snapshots=resources)
                                await anyio.to_thread.run_sync(
                                    lambda: observations.record(
                                        scope,
                                        job_id,
                                        owner,
                                        result,
                                        invalidate=changed_catalog,
                                        disable_tools=changed_tools,
                                    )
                                )
                                last_snapshot = time.monotonic()
                    finally:
                        tasks.cancel_scope.cancel()
                if lost:
                    raise WatchDisconnected()
                if clean_end:
                    return

    async def _attempt(self, scope, job_id, owner, result):
        # Keep ownership while connect/list/read are awaiting; a lease renewed
        # only by the event consumer can expire during a slow initial snapshot.
        owner_error, done, initialized = None, False, False

        def connected():
            nonlocal initialized
            initialized = True

        async def heartbeat(cancel_scope):
            nonlocal owner_error
            while True:
                await anyio.sleep(3)
                try:
                    # Connection admission checks the initial credentials.
                    # Afterwards OAuth refreshes may advance their generation;
                    # explicit edits/revocation always bump asset.version.
                    await anyio.to_thread.run_sync(lambda: self.observations.check(scope, job_id, owner, renew=True, credentials=initialized))
                except (PermissionError, ValueError, sqlite3.Error, OSError) as exc:
                    owner_error = exc
                    cancel_scope.cancel()
                    return
        try:
            async with anyio.create_task_group() as tasks:
                tasks.start_soon(heartbeat, tasks.cancel_scope)
                try:
                    while True:
                        try:
                            initialized = False
                            await self._connection(scope, job_id, owner, result, on_connected=connected)
                            break
                        except McpBusy as busy:
                            # Only reconnect this bounded listener; never replay
                            # a tool invocation. Heartbeat and owner/cancel/config
                            # checks continue throughout admission cooldown.
                            await anyio.to_thread.run_sync(self.observations.check, scope, job_id, owner)
                            await anyio.sleep(min(1, busy.retry_after))
                    done = True
                finally:
                    tasks.cancel_scope.cancel()
        except BaseExceptionGroup as group:
            if owner_error:
                raise owner_error
            error = group
            while isinstance(error, BaseExceptionGroup) and len(error.exceptions) == 1:
                error = error.exceptions[0]
            raise error from None
        if owner_error:
            raise owner_error
        if not done:
            raise ExtensionPermissionError("监听 owner 失效")

    async def run(self, scope, job_id, owner):
        succeeded, code = False, "interrupted"
        try:
            job = await anyio.to_thread.run_sync(self.observations.store.get_job, scope, job_id)
            previous = job["result"] or {}
            result = {"event_count": previous.get("event_count", 0), "reconnects": previous.get("reconnects", 0),
                      "protocol": previous.get("protocol"), "honored": previous.get("honored")}
            if result["protocol"]:
                if result["reconnects"] >= 3:
                    code = "reconnect_exhausted"
                    return
                result["reconnects"] += 1
                await anyio.to_thread.run_sync(
                    lambda: self.observations.record(
                        scope, job_id, owner, result, state="reconnecting", invalidate=True, disable_tools=True
                    )
                )
            while True:
                try:
                    await self._attempt(scope, job_id, owner, result)
                    succeeded, code = True, None
                    break
                except BaseExceptionGroup as group:
                    error = _watch_error(group)
                    if isinstance(error, (WatchDisconnected, SubscriptionLost, UpstreamError)):
                        pass
                    else:
                        raise error from None
                except (WatchDisconnected, SubscriptionLost, UpstreamError):
                    pass
                result["reconnects"] += 1
                if result["reconnects"] > 3:
                    code = "reconnect_exhausted"
                    break
                await anyio.to_thread.run_sync(
                    lambda: self.observations.record(
                        scope, job_id, owner, result, state="reconnecting", invalidate=True, disable_tools=True
                    )
                )
                await anyio.sleep(0.25 * 2 ** (result["reconnects"] - 1))
        except AuthorizationRequired:
            code = "authorization_required"
        except (WatchUnsupported, ListenNotSupportedError):
            code = "unsupported_or_budget"
        except ExtensionConflict:
            code = "connection_changed"
        except ExtensionPermissionError:
            code = "stopped_or_expired"
        except (ValueError, sqlite3.Error, OSError):
            code = "storage_or_contract_error"
        except Exception:  # noqa: BLE001 - normalize peer failures without persisting details
            # A broken peer must not terminate the application's worker group.
            # Never persist raw exception text (it may contain auth bodies).
            code = "protocol_error"
        finally:
            with suppress(sqlite3.Error, OSError):
                with anyio.CancelScope(shield=True):
                    await anyio.to_thread.run_sync(
                        lambda: self.observations.finish(
                            scope, job_id, owner, error_code=code, succeeded=succeeded
                        )
                    )


async def observation_worker(store, vault):
    observer = McpObserver(McpRuntime(store, vault))
    running = set()

    async def run(scope, job_id, owner):
        from core.network_settings import network_context

        try:
            with network_context(scope, store.path):
                await observer.run(scope, job_id, owner)
        except Exception:  # noqa: BLE001 - isolate one failed listener from sibling workers
            # One failed initial read or final write must not cancel sibling
            # listeners or the application's lifespan group. The lease and
            # absolute deadline enable later bounded recovery.
            return
        finally:
            running.discard(job_id)

    async with anyio.create_task_group() as tasks:
        try:
            while True:
                try:
                    candidates = await anyio.to_thread.run_sync(observer.observations.candidates)
                    for scope, job_id in candidates:
                        if job_id not in running:
                            owner = await anyio.to_thread.run_sync(observer.observations.claim, scope, job_id)
                            if owner:
                                running.add(job_id)
                                tasks.start_soon(run, scope, job_id, owner)
                except (sqlite3.Error, OSError, ValueError):
                    # No raw DB path, credentials or remote bodies in logs.
                    pass
                await anyio.sleep(1)
        finally:
            tasks.cancel_scope.cancel()
