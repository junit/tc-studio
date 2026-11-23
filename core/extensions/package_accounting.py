"""Charge retained package bytes before I/O; reconcile old data only once."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import stat
import time

from .bundles import BundleStore, MAX_EXPANDED, MAX_MEMBER, MAX_MEMBERS
from .store import ExtensionStore

BLOB_INVENTORY_KEY = "blob-inventory-v1"
BLOB_SCAN_CURSOR_KEY = "package_blob_scan_cursor_v1"


def manifest_size(value: object) -> int:
    if not isinstance(value, dict) or not isinstance(value.get("files"), dict) or not 1 <= len(value["files"]) <= MAX_MEMBERS:
        raise ValueError("技能包清单损坏，已停止写入和回收")
    size = 0
    for entry in value["files"].values():
        if not isinstance(entry, dict) or type(entry.get("size")) is not int or not 0 <= entry["size"] <= MAX_MEMBER:
            raise ValueError("技能包清单损坏，已停止写入和回收")
        size += entry["size"]
    if size > MAX_EXPANDED:
        raise ValueError("技能包清单损坏，已停止写入和回收")
    return size


def referenced_sql(key: str, *, owner: bool = False) -> str:
    # Callers supply only internal aliases. Keep the predicates identical to
    # referenced_blob_digests; personal charges may end while another owner
    # keeps the same physical object alive.
    identity = " AND a.issuer=o.issuer AND a.tenant_id=o.tenant_id AND a.owner_subject=o.owner_subject" if owner else ""
    return (f"(EXISTS(SELECT 1 FROM extension_versions v JOIN extension_assets a ON a.id=v.asset_id "
            f"WHERE v.digest={key} AND (a.deleted=0 OR a.updated_at>=:cutoff){identity}) "
            "OR EXISTS(SELECT 1 FROM extension_jobs j JOIN extension_assets a ON a.id=j.asset_id "
            "WHERE a.deleted=0 AND j.operation='import' AND j.state IN ('queued','running') AND j.cancel_requested=0 "
            f"AND json_extract(j.payload_json,'$.digest')={key}{identity}))")


def directory_size(path: Path) -> int:
    def unreadable(error: OSError):
        raise error

    size = 0
    for parent, children, files in os.walk(path, followlinks=False, onerror=unreadable):
        children[:] = [name for name in children if not (Path(parent) / name).is_symlink()]
        for name in files:
            entry = (Path(parent) / name).lstat()
            if stat.S_ISREG(entry.st_mode):
                size += entry.st_size
    return size


class PackageAccounting:
    def __init__(self, store: ExtensionStore, blobs: BundleStore):
        self.store, self.blobs = store, blobs

    def ensure_accounted(self) -> None:
        with self.blobs.locked():
            with self.store.connection() as connection:
                current = connection.execute("SELECT value FROM extension_storage_meta WHERE key=?", (BLOB_INVENTORY_KEY,)).fetchone()
                if current:
                    if current[0] != str(self.blobs.root):
                        raise ValueError("扩展数据库与技能包目录不匹配，已停止写入和回收")
                    return
                versions = connection.execute(
                    "SELECT v.digest,v.manifest_json,a.issuer,a.tenant_id,a.owner_subject FROM extension_versions v "
                    "JOIN extension_assets a ON a.id=v.asset_id",
                ).fetchall()
                jobs = connection.execute(
                    "SELECT j.payload_json,a.issuer,a.tenant_id,a.owner_subject FROM extension_jobs j "
                    "JOIN extension_assets a ON a.id=j.asset_id WHERE j.operation='import'",
                ).fetchall()
            objects = {}
            owners = set()
            for row in versions:
                if not re.fullmatch(r"[0-9a-f]{64}", row["digest"]):
                    raise ValueError("技能包引用损坏，已停止文件回收")
                manifest = json.loads(row["manifest_json"])
                size = manifest_size(manifest)
                objects[row["digest"]] = max(size, objects.get(row["digest"], 0))
                owners.add((row["digest"], row["issuer"], row["tenant_id"], row["owner_subject"]))
            for row in jobs:
                payload = json.loads(row["payload_json"])
                digest = payload.get("digest") if isinstance(payload, dict) else None
                if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
                    raise ValueError("技能包引用损坏，已停止文件回收")
                size = manifest_size(payload.get("manifest"))
                objects[digest] = max(size, objects.get(digest, 0))
                owners.add((digest, row["issuer"], row["tenant_id"], row["owner_subject"]))
            with os.scandir(self.blobs.root) as entries:
                for entry in entries:
                    if not entry.is_dir(follow_symlinks=False):
                        continue
                    if not re.fullmatch(r"[0-9a-f]{64}", entry.name) and not entry.name.startswith(".stage-"):
                        continue
                    # Merge a modern .stage-<digest> into its canonical digest
                    # only when a published version or live import job already
                    # established the authoritative manifest size. Orphan
                    # stages stay under their literal directory name so partial
                    # bytes never poison a later valid import of that digest.
                    match = re.fullmatch(r"\.stage-([0-9a-f]{64})", entry.name)
                    key = match[1] if match and match[1] in objects and not (self.blobs.root / match[1]).exists() else entry.name
                    objects[key] = max(objects.get(key, 0), directory_size(Path(entry.path)))
            now = time.time()
            with self.store.connection(write=True, accounting_only=True) as connection:
                for key, size in objects.items():
                    connection.execute("INSERT OR IGNORE INTO extension_blob_objects(object_key,size_bytes,created_at) VALUES(?,?,?)", (key, size, now))
                for digest, issuer, tenant, subject in owners:
                    connection.execute(
                        "INSERT OR IGNORE INTO extension_blob_owners(object_key,issuer,tenant_id,owner_subject,size_bytes,created_at) "
                        "SELECT object_key,?,?,?,size_bytes,? FROM extension_blob_objects WHERE object_key=?",
                        (issuer, tenant, subject, now, digest),
                    )
                connection.execute("INSERT INTO extension_storage_meta(key,value) VALUES(?,?)", (BLOB_INVENTORY_KEY, str(self.blobs.root)))

    def reserve(self, identity: tuple[str, str, str], digest: str, size: int) -> None:
        self.ensure_accounted()
        with self.store.connection(write=True) as connection:
            existing = connection.execute("SELECT size_bytes FROM extension_blob_objects WHERE object_key=?", (digest,)).fetchone()
            if existing and existing[0] != size:
                raise ValueError("技能包内容与已登记大小不一致")
            now = time.time()
            connection.execute("INSERT OR IGNORE INTO extension_blob_objects(object_key,size_bytes,created_at) VALUES(?,?,?)", (digest, size, now))
            connection.execute(
                "INSERT OR IGNORE INTO extension_blob_owners(object_key,issuer,tenant_id,owner_subject,size_bytes,created_at) VALUES(?,?,?,?,?,?)",
                (digest, *identity, size, now),
            )

    def release_unpublished(self, identity: tuple[str, str, str], digest: str) -> None:
        """Compensate a failed import under the publication lock.

        Published versions (including retained deleted assets) and another live
        import keep their owner's charge. Physical orphan bytes remain in the
        global inventory until normal bounded GC removes them.
        """
        with self.store.connection(write=True, accounting_only=True) as connection:
            connection.execute(
                "DELETE FROM extension_blob_owners WHERE rowid IN (SELECT o.rowid FROM extension_blob_owners o "
                "WHERE o.object_key=:digest AND o.issuer=:issuer AND o.tenant_id=:tenant AND o.owner_subject=:subject "
                "AND NOT " + referenced_sql("o.object_key", owner=True) + ")",
                {"digest": digest, "issuer": identity[0], "tenant": identity[1], "subject": identity[2], "cutoff": 0},
            )

    def release_collected(self, protected: set[str], *, cutoff: float, collected: list[str], limit: int) -> dict:
        """Called after physical deletion under the publication lock.

        Collected objects, crash reservations and owner-only releases share
        the batch allowance; object deletion includes its cascading owners.
        """
        removed_keys = set(collected)
        removed_keys.update(name.removeprefix(".stage-") for name in collected if re.fullmatch(r"\.stage-[0-9a-f]{64}", name))
        with self.store.connection() as connection:
            keys = {row[0] for row in connection.execute(
                "SELECT object_key FROM extension_blob_objects WHERE object_key IN (SELECT value FROM json_each(?))",
                (json.dumps(sorted(removed_keys)),),
            )}
            # Reconcile pre-I/O crash reservations in bounded batches. Objects
            # actually removed this round release immediately, even if their
            # legacy inventory row was only created during this collection.
            cursor = connection.execute("SELECT value FROM extension_storage_meta WHERE key=?", (BLOB_SCAN_CURSOR_KEY,)).fetchone()
            after = json.loads(cursor[0]) if cursor else [0, ""]
            query = ("SELECT b.object_key,b.created_at FROM extension_blob_objects b WHERE b.created_at<:cutoff AND NOT "
                     + referenced_sql("b.object_key")
                     + " AND (b.created_at,b.object_key)>(:after_time,:after_key) ORDER BY b.created_at,b.object_key LIMIT :limit")
            scan_limit = max(0, limit - len(keys))
            arguments = {"cutoff": cutoff, "limit": scan_limit, "after_time": after[0], "after_key": after[1]}
            scanned = connection.execute(query, arguments).fetchall() if scan_limit else []
            if scan_limit and not scanned and cursor:
                # Rotate only after reaching the end. Present files must not
                # monopolize every bounded reconciliation batch indefinitely.
                arguments.update(after_time=0, after_key="")
                scanned = connection.execute(query, arguments).fetchall()
            keys.update(row[0] for row in scanned)
        absent = [key for key in keys if key not in protected and not os.path.lexists(self.blobs.root / key)
                  and not os.path.lexists(self.blobs.root / (".stage-" + key))]
        with self.store.connection(write=True) as connection:
            next_cursor = after
            if scan_limit:
                next_cursor = [scanned[-1][1], scanned[-1][0]] if scanned else [0, ""]
            connection.execute("INSERT INTO extension_storage_meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                               (BLOB_SCAN_CURSOR_KEY, json.dumps(next_cursor)))
            for key in absent:
                connection.execute("DELETE FROM extension_blob_objects WHERE object_key=?", (key,))
            released = connection.execute(
                "DELETE FROM extension_blob_owners WHERE rowid IN (SELECT o.rowid FROM extension_blob_owners o "
                "WHERE o.created_at<:cutoff AND NOT " + referenced_sql("o.object_key", owner=True)
                + " ORDER BY o.created_at,o.rowid LIMIT :limit)",
                {"cutoff": cutoff, "limit": max(0, limit - len(absent))},
            ).rowcount
        return {"released_reservations": len(absent), "released_owner_charges": released}
