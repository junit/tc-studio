"""Run leases must clean up without doing database I/O inside GC callbacks."""

import gc
import threading
import time
import weakref

from core.extensions.bundles import BundleStore
from core.extensions.package_pins import PackageRunPin
from core.extensions.service import ExtensionService
from core.extensions.store import ExtensionStore
from core.runtime_context import AuthScope


def test_collected_pin_never_reenters_database_on_gc_thread(tmp_path, monkeypatch):
    from core import persistence

    store = ExtensionStore(str(tmp_path / "extensions.db"))
    service = ExtensionService(store, BundleStore(tmp_path / "blobs"), None)
    scope = AuthScope("pin-issuer", "pin-tenant", "alice")
    created = service.create_skill_package(scope, "---\nname: sample\ndescription: Fixture\n---\nReview.\n")
    pin = PackageRunPin(store, scope, {"sample": {"version_id": created["version"]["id"]}})
    run_id = pin.run_id
    reference = weakref.ref(pin)
    owner_thread = threading.get_ident()
    same_thread_database_calls = []
    original = store.connection

    def checked_connection(**kwargs):
        if threading.get_ident() == owner_thread:
            same_thread_database_calls.append(True)
            # Do not deadlock this test: a real call here would wait forever
            # for the initialization lock already held by this GC thread.
            raise RuntimeError("GC attempted to reenter schema initialization")
        return original(**kwargs)

    monkeypatch.setattr(store, "connection", checked_connection)
    with persistence._initialization_lock:
        del pin
        gc.collect()
        assert reference() is None
        assert same_thread_database_calls == []
    monkeypatch.setattr(store, "connection", original)
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        with store.connection() as connection:
            remaining = connection.execute("SELECT count(*) FROM extension_package_run_pins WHERE run_id=?", (run_id,)).fetchone()[0]
        if remaining == 0:
            break
        time.sleep(0.01)
    assert remaining == 0


def test_explicit_close_removes_lease_before_returning(tmp_path):
    store = ExtensionStore(str(tmp_path / "extensions.db"))
    service = ExtensionService(store, BundleStore(tmp_path / "blobs"), None)
    scope = AuthScope("pin-issuer", "pin-tenant", "alice")
    created = service.create_skill_package(scope, "---\nname: sample\ndescription: Fixture\n---\nReview.\n")
    pin = PackageRunPin(store, scope, {"sample": {"version_id": created["version"]["id"]}})
    pin.close()
    pin.close()
    with store.connection() as connection:
        assert connection.execute("SELECT count(*) FROM extension_package_run_pins WHERE run_id=?", (pin.run_id,)).fetchone()[0] == 0
