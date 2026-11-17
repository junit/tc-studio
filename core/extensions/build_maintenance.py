"""Reference-aware build cache collection; Docker I/O is outside SQL writers."""

from contextlib import suppress
from bisect import bisect_right
import hashlib
import json
import logging
import os
import re
import time

import anyio

from .builds import BuildCancelled, PackageBuilds
from .build_recipes import BuildFailure, docker_command

logger = logging.getLogger(__name__)


async def collect_build_cache(store):
    builds = PackageBuilds(store)
    reserved = await anyio.to_thread.run_sync(builds.reserve_collection)
    removed = 0
    if reserved:
        for runtime, manifest in reserved["artifacts"]:
            tag = manifest.get("image_tag", "")
            instance = hashlib.sha256(
                os.path.realpath(store.path).encode()
            ).hexdigest()[:12]
            if not re.fullmatch(
                r"tc-studio-mcp-build-" + instance + r":[0-9a-f]{32}", tag
            ):
                # Never remove an arbitrary deployment-provided image reference.
                continue
            try:
                await docker_command(["image", "inspect", tag])
            except BuildFailure:
                continue  # Previously removed or a crash after successful rm.
            await docker_command(["image", "rm", tag])  # No --force against live users.
            removed += 1
        await anyio.to_thread.run_sync(builds.collected, reserved)
    # A crash between commit and SQL publication can leave a tag without a DB
    # artifact. Labels + the absolute build deadline make those identifiable.
    instance = hashlib.sha256(os.path.realpath(store.path).encode()).hexdigest()
    listed = await docker_command(
        [
            "image",
            "ls",
            "--filter",
            "label=tc-studio.build-lease",
            "--filter",
            "label=tc-studio.instance=" + instance,
            "--format",
            "{{.Repository}}:{{.Tag}}",
        ],
        output=True,
    )
    tags = sorted(set(listed.decode().splitlines()))
    # Referenced legacy images may still carry the old build label. Advance a
    # durable bounded window so they cannot starve later orphan tags, including
    # across worker restarts. New runtime images retain the build lease label
    # solely to make a crash before SQL publication recoverable.
    cursor_key = "build-image-scan:" + instance
    with store.connection(write=True, accounting_only=True) as connection:
        row = connection.execute("SELECT value FROM extension_storage_meta WHERE key=?", (cursor_key,)).fetchone()
        start = bisect_right(tags, row[0]) if row else 0
        ordered = tags[start:] + tags[:start]
        batch = ordered[:32]
        if batch:
            connection.execute(
                "INSERT INTO extension_storage_meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (cursor_key, batch[-1]),
            )
    for tag in batch:
        if not re.fullmatch(
            r"tc-studio-mcp-build-" + instance[:12] + r":[0-9a-f]{32}", tag
        ):
            continue
        detail = json.loads(
            await docker_command(["image", "inspect", tag], output=True)
        )[0]
        labels = detail["Config"].get("Labels") or {}
        if (
            labels.get("tc-studio.instance") != instance
            or float(labels.get("tc-studio.expires-at", "inf")) >= time.time()
        ):
            continue
        with store.connection() as connection:
            referenced = connection.execute(
                "SELECT 1 FROM extension_build_artifacts WHERE json_extract(runtime_json,'$.image')=? LIMIT 1",
                (detail["Id"],),
            ).fetchone()
        if not referenced:
            with suppress(BuildFailure):
                await docker_command(["image", "rm", tag])
                removed += 1
    return removed


async def build_cache_janitor(store):
    while True:
        try:
            with anyio.move_on_after(90):
                await collect_build_cache(store)
        except (BuildFailure, BuildCancelled, OSError, ValueError):
            pass
        except Exception:
            logger.warning("MCP cache collection unavailable; HTTP service continues")
        await anyio.sleep(300)
