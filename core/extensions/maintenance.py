"""Reference-aware local blob collection; no user secrets or provider requests."""

from __future__ import annotations

import argparse
import json
import logging
import math
import os
from pathlib import Path
import sqlite3
import time

import anyio

from .bundles import BundleStore
from .package_accounting import PackageAccounting
from .retention import collect_records
from .store import ExtensionConflict, ExtensionStore

DEFAULT_GRACE_HOURS = 7 * 24
logger = logging.getLogger(__name__)


def configured_grace_hours() -> int:
    try:
        hours = int(os.getenv("TC_STUDIO_EXTENSION_GC_GRACE_HOURS", str(DEFAULT_GRACE_HOURS)))
    except ValueError:
        raise ValueError("TC_STUDIO_EXTENSION_GC_GRACE_HOURS 必须为 1–8760 的整数") from None
    if not 1 <= hours <= 8760:
        raise ValueError("TC_STUDIO_EXTENSION_GC_GRACE_HOURS 必须为 1–8760 的整数")
    return hours


def collect_blobs(
    store: ExtensionStore, blobs: BundleStore, *, dry_run: bool = True,
    grace_hours: int | None = None, limit: int = 100, now: float | None = None,
) -> dict:
    hours = configured_grace_hours() if grace_hours is None else grace_hours
    if type(hours) is not int or not 1 <= hours <= 8760 or type(limit) is not int or not 1 <= limit <= 1000:
        raise ValueError("回收保留期必须为 1–8760 小时，批次上限必须为 1–1000")
    instant = time.time() if now is None else now
    if not isinstance(instant, (float, int)) or not math.isfinite(instant):
        raise ValueError("回收时钟无效")
    cutoff = instant - hours * 3600
    # Lock order is always file-store lock -> short SQL transaction. Collection
    # never holds a SQLite transaction while walking or deleting directories.
    with blobs.locked():
        accounting = PackageAccounting(store, blobs)
        accounting.ensure_accounted()
        protected = store.referenced_blob_digests(deleted_after=cutoff)
        result = blobs.collect_unreferenced(protected, older_than=cutoff, dry_run=dry_run, limit=limit)
        if not dry_run:
            result.update(accounting.release_collected(protected, cutoff=cutoff,
                                                       collected=[entry["name"] for entry in result["entries"]], limit=limit))
    # Terminal jobs, audits and leases have no filesystem publication boundary.
    # Their bounded SQL cleanup must not keep importers behind the blob lock.
    result["records"] = collect_records(store, dry_run=dry_run, limit=limit, blob_cutoff=cutoff, now=instant)
    return {**result, "grace_hours": hours}


async def blob_janitor(store: ExtensionStore, blobs: BundleStore) -> None:
    """A bounded batch per hour; every worker uses the same publication lock."""
    hours = configured_grace_hours()
    while True:
        try:
            result = await anyio.to_thread.run_sync(
                lambda: collect_blobs(store, blobs, dry_run=False, grace_hours=hours),
            )
            if result["removed"]:
                logger.info("Collected %d extension blob directories (%d bytes)", result["removed"], result["removed_bytes"])
        except ExtensionConflict:
            pass  # An active publisher is preferable to delaying user work.
        except (OSError, ValueError, sqlite3.Error):
            logger.error("Extension blob collection stopped; check storage availability and references")
        await anyio.sleep(3600)


def main() -> None:
    parser = argparse.ArgumentParser(description="检查或回收无引用的技能包；默认只预览")
    parser.add_argument("--database", help="当前 TC Studio SQLite 数据库路径；默认采用部署配置")
    parser.add_argument("--apply", action="store_true", help="实际删除超过保留期的无引用包")
    parser.add_argument("--grace-hours", type=int, default=None)
    parser.add_argument("--limit", type=int, default=100)
    args = parser.parse_args()
    store = ExtensionStore(args.database)
    result = collect_blobs(store, BundleStore(Path(store.path).parent / "extension-blobs"),
                           dry_run=not args.apply, grace_hours=args.grace_hours, limit=args.limit)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
