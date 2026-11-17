"""SQLite-coordinated worker: every HTTP process may run one on a single host."""

import logging

import anyio

from core.network_settings import network_context
from core.runtime_context import AuthScope
from .builds import BuildCancelled, BuildStateError, PackageBuilds
from .build_recipes import BuildFailure, build_package
from .network import NetworkPolicyError, NetworkResolutionError
from .quotas import ExtensionQuotaExceeded

logger = logging.getLogger(__name__)


async def run_build(builds, job):
    lost = False
    with network_context(job["scope"], builds.store.path):
        async with anyio.create_task_group() as tasks:

            async def heartbeat():
                nonlocal lost
                while True:
                    await anyio.sleep(1)
                    try:
                        await anyio.to_thread.run_sync(builds.heartbeat, job)
                    except BuildCancelled:
                        lost = True
                        tasks.cancel_scope.cancel()
                        return

            tasks.start_soon(heartbeat)
            try:
                await build_package(builds.store, builds, job)
            except BuildCancelled:
                lost = True
            except (BuildFailure, BuildStateError, ExtensionQuotaExceeded, NetworkPolicyError, NetworkResolutionError) as exc:
                await anyio.to_thread.run_sync(builds.fail, job, str(exc))
            except Exception:
                # Exception/log strings from package managers are deliberately
                # withheld; structured host-owned errors above are safe to show.
                logger.warning("MCP package build failed; details withheld")
                await anyio.to_thread.run_sync(
                    builds.fail, job, "构建未完成，请检查部署网络与 Docker 服务后重试"
                )
            finally:
                tasks.cancel_scope.cancel()
    return not lost


async def publish_ready(builds):
    for pending in await anyio.to_thread.run_sync(builds.pending_publications):
        try:
            with network_context(
                AuthScope(
                    pending["issuer"], pending["tenant_id"], pending["owner_subject"]
                ),
                builds.store.path,
            ):
                await anyio.to_thread.run_sync(builds.publish, pending)
        except (ValueError, PermissionError):
            await anyio.to_thread.run_sync(
                builds.publication_failed,
                pending["id"],
                "连接创建失败，请检查当前网络策略与扩展容量后重试",
            )


async def build_worker(store):
    builds = await anyio.to_thread.run_sync(PackageBuilds, store)
    while True:
        try:
            await publish_ready(builds)
            job = await anyio.to_thread.run_sync(builds.claim)
            if job:
                await run_build(builds, job)
                continue
        except Exception:
            logger.warning(
                "MCP build worker unavailable; retrying without stopping HTTP service"
            )
        await anyio.sleep(1)
