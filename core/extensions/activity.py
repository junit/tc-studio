"""One invocation's numeric progress and cancellation, shared through SQLite."""

from contextlib import asynccontextmanager, suppress
import sqlite3
import time

import anyio

from .observation_store import McpActivities
from .store import ExtensionPermissionError


def _primary_error(group):
    leaves = []

    def collect(error):
        if isinstance(error, BaseExceptionGroup):
            for child in error.exceptions:
                collect(child)
        else:
            leaves.append(error)

    collect(group)
    if len(leaves) == 1:
        return leaves[0]
    # Preserve an actionable domain error accompanied only by I/O teardown
    # failures. Multiple independent failures and BaseException control signals
    # must retain their group rather than being silently discarded.
    primary = [error for error in leaves if isinstance(error, (ValueError, PermissionError))]
    if len(primary) == 1 and all(error is primary[0] or isinstance(error, (OSError, EOFError)) for error in leaves):
        return primary[0]
    return group


@asynccontextmanager
async def tracked_activity(store, scope, asset_id, kind, name, context):
    # Imported lazily because McpRuntime itself uses this context manager.
    from .mcp_runtime import _settled_local

    activities = McpActivities(store)
    job_id = None
    completed, status, current_leg = False, {"remote_error": False}, 0

    def begin():
        nonlocal job_id
        job_id = activities.begin(scope, asset_id, kind, name, context)

    def fence():
        activities.check(scope, job_id)

    async def open_leg():
        nonlocal current_leg
        current_leg += 1
        leg, last_progress, terminal_sent = current_leg, 0.0, False
        await anyio.to_thread.run_sync(activities.open_leg, scope, job_id, leg)

        async def progress(value, total=None, _message=None):
            nonlocal last_progress, terminal_sent
            now = time.monotonic()
            terminal = type(value) in {int, float} and type(total) in {int, float} and 0 <= value == total <= 1e15
            if leg != current_leg or now - last_progress < 0.25 and not (terminal and not terminal_sent):
                return
            last_progress = now
            # A late old-leg callback is also fenced by the SQLite leg number,
            # including one whose thread was scheduled before the leg closed.
            with suppress(ValueError):
                await anyio.to_thread.run_sync(activities.progress, scope, job_id, value, total, leg)
                terminal_sent = terminal_sent or terminal

        async def close_leg():
            nonlocal current_leg
            if current_leg == leg:
                current_leg += 1
            with anyio.CancelScope(shield=True):
                await _settled_local(lambda: activities.close_leg(scope, job_id, leg))
        return progress, close_leg

    async def heartbeat(cancel_scope):
        last_renew = 0.0
        while True:
            await anyio.sleep(0.25)
            try:
                renew = time.monotonic() - last_renew >= 3
                await anyio.to_thread.run_sync(lambda: activities.check(scope, job_id, renew=renew))
                if renew:
                    last_renew = time.monotonic()
            except (PermissionError, ValueError, sqlite3.Error, OSError):
                cancel_scope.cancel()
                return

    try:
        await _settled_local(begin)
        try:
            async with anyio.create_task_group() as tasks:
                tasks.start_soon(heartbeat, tasks.cancel_scope)
                yield open_leg, fence, status
                completed = True
                tasks.cancel_scope.cancel()
        except BaseExceptionGroup as group:
            completed = False
            raise _primary_error(group) from None
        except BaseException:
            completed = False
            raise
        if not completed:
            raise ExtensionPermissionError("MCP 调用已取消或活动 owner 失效；请核对远端结果")
    finally:
        if job_id is not None:
            with anyio.CancelScope(shield=True):
                with suppress(sqlite3.Error, OSError):
                    await _settled_local(lambda: activities.finish(
                        scope, job_id, succeeded=completed and not status["remote_error"],
                        error_code="remote_error" if status["remote_error"] else None if completed else "interrupted"))
