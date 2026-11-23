"""Cross-process leases keep immutable package versions alive for agent runs."""

from __future__ import annotations

from contextlib import suppress
import threading
import time
import uuid
import weakref

from .store import ExtensionConflict, scope_values


SCHEMA = """
CREATE TABLE IF NOT EXISTS extension_package_run_pins (
    run_id TEXT NOT NULL, version_id TEXT NOT NULL REFERENCES extension_versions(id),
    issuer TEXT NOT NULL, tenant_id TEXT NOT NULL, owner_subject TEXT NOT NULL,
    expires_at REAL NOT NULL, PRIMARY KEY(run_id,version_id)
);
CREATE INDEX IF NOT EXISTS idx_extension_package_run_pin_version
ON extension_package_run_pins(version_id,expires_at);
"""
LEASE_SECONDS = 90


def _release(store, run_id, stopped):
    stopped.set()
    with suppress(Exception), store.connection(write=True, accounting_only=True) as connection:
        connection.execute("DELETE FROM extension_package_run_pins WHERE run_id=?", (run_id,))


class PackageRunPin:
    def __init__(self, store, scope, installs):
        self.store, self.run_id = store, uuid.uuid4().hex
        self.stopped = threading.Event()
        self.failed = threading.Event()
        values = scope_values(scope)
        versions = [install["version_id"] for install in installs.values()]
        with store.connection(write=True, accounting_only=True) as connection:
            for version in versions:
                if not connection.execute("SELECT 1 FROM extension_versions WHERE id=?", (version,)).fetchone():
                    raise ExtensionConflict("技能包版本已归档，请启动新任务")
                connection.execute("INSERT INTO extension_package_run_pins VALUES(?,?,?,?,?,?)",
                                   (self.run_id, version, *values, time.time() + LEASE_SECONDS))
        # GC may run inside schema initialization or an active write. Never
        # open a database on that thread: wake the existing lease thread so
        # its finalizer can release the row after the owner drops its locks.
        self.finalizer = weakref.finalize(self, self.stopped.set)
        # The thread retains only lease data, never the run or its tool objects.
        stopped, failed, run_id = self.stopped, self.failed, self.run_id

        def heartbeat():
            try:
                while not stopped.wait(LEASE_SECONDS / 3):
                    with store.connection(write=True, accounting_only=True) as connection:
                        now = time.time()
                        count = connection.execute(
                            "UPDATE extension_package_run_pins SET expires_at=? WHERE run_id=? AND expires_at>?",
                            (now + LEASE_SECONDS, run_id, now),
                        ).rowcount
                    if count != len(versions):
                        failed.set()
                        return
            except Exception:
                failed.set()
            finally:
                _release(store, run_id, stopped)

        threading.Thread(target=heartbeat, name="skill-package-lease", daemon=True).start()

    def check(self):
        if self.stopped.is_set() or self.failed.is_set():
            raise ExtensionConflict("技能包版本固定已失效，请启动新任务")
        with self.store.connection() as connection:
            invalid = connection.execute(
                "SELECT count(*), min(expires_at) FROM extension_package_run_pins WHERE run_id=?", (self.run_id,),
            ).fetchone()
            if not invalid[0] or invalid[1] <= time.time():
                raise ExtensionConflict("技能包版本固定已过期，请启动新任务")

    def close(self):
        # Explicit run cleanup remains synchronous, so callers may archive a
        # version immediately after closing it. GC uses the lease thread.
        if self.finalizer.detach() is not None:
            _release(self.store, self.run_id, self.stopped)
