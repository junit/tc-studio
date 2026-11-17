"""Cross-store/process admission and failure fencing, through the public coordinator."""

from dataclasses import replace
from contextlib import contextmanager
import multiprocessing
import time
from types import SimpleNamespace

import pytest

from core.extensions import admission as module
from core.extensions.admission import McpAdmission, McpBusy
from core.extensions.config import McpConfig
from core.extensions.observation_store import McpActivities
from core.extensions.secrets import SecretVault
from core.extensions.store import ExtensionConflict, ExtensionPermissionError, ExtensionStore
from core.runtime_context import AuthScope


@pytest.fixture
def budget(tmp_path, monkeypatch):
    store = ExtensionStore(str(tmp_path / "budget.db"))
    scope = AuthScope("issuer", "tenant", "alice")
    config = McpConfig(url="https://example.org/mcp", max_concurrency=1, queue_capacity=2)
    asset = store.save_asset(scope, kind="mcp", name="budget", config=config.model_dump())
    now = [1000.0]
    monkeypatch.setattr(module, "time", SimpleNamespace(time=lambda: now[0]))
    return store, scope, asset, config, now


def acquire(coordinator, scope, asset, config, *, remote=True, duration=20):
    ticket = coordinator.begin(scope, asset, config, duration=duration, remote=remote)
    generation = coordinator.claim(scope, asset, config, ticket, first=True)
    return ticket, generation


def test_fifo_cancel_expiry_and_zero_wait_have_no_background_replay(budget):
    store, scope, asset, config, now = budget
    one, two = McpAdmission(store), McpAdmission(ExtensionStore(store.path))
    active, generation = acquire(one, scope, asset, config)
    first, pending = acquire(two, scope, asset, config)
    assert pending is None
    second, pending = acquire(one, scope, asset, config)
    assert pending is None
    with pytest.raises(McpBusy, match="队列已满"):
        one.begin(scope, asset, config, duration=20)
    one.finish(scope, asset, config, active, generation, outcome="success")
    assert two.claim(scope, asset, config, second) is None
    two.finish(scope, asset, config, first, None)
    assert two.claim(scope, asset, config, second) is not None
    now[0] += 21
    assert one.view(scope, asset, config)["active"] == 0
    one.finish(scope, asset, config, second, 1, outcome="failure")
    assert one.view(scope, asset, config)["failures"] == 0
    zero = config.model_copy(update={"queue_timeout": 0, "queue_capacity": 0})
    active, generation = acquire(one, scope, asset, zero)
    assert generation is not None
    with pytest.raises(McpBusy) as caught:
        one.begin(scope, asset, zero, duration=20)
    assert caught.value.code == "capacity" and caught.value.status_code == 429
    one.finish(scope, asset, zero, active, generation)
    timed, _ = acquire(one, scope, asset, config)
    waiter = one.begin(scope, asset, config, duration=20)
    now[0] += 11
    with pytest.raises(McpBusy) as caught:
        one.claim(scope, asset, config, waiter)
    assert caught.value.code == "queue_timeout"
    one.finish(scope, asset, config, waiter, None)
    assert one.view(scope, asset, config)["waiting"] == 0
    one.finish(scope, asset, config, timed, 1)


def test_circuit_probe_generation_and_local_cancel_fences_stale_success(budget):
    store, scope, asset, config, now = budget
    config = config.model_copy(update={"max_concurrency": 4, "failure_threshold": 2, "recovery_timeout": 3})
    first, other = McpAdmission(store), McpAdmission(ExtensionStore(store.path))
    stale, stale_generation = acquire(first, scope, asset, config)
    ticket, generation = acquire(other, scope, asset, config)
    other.finish(scope, asset, config, ticket, generation, outcome="failure", retry_after=2)
    with pytest.raises(McpBusy) as caught:
        first.begin(scope, asset, config, duration=20)
    assert caught.value.code == "backoff" and caught.value.retry_after == 2
    now[0] += 2
    ticket, generation = acquire(first, scope, asset, config)
    first.finish(scope, asset, config, ticket, generation, outcome="failure")
    assert first.view(scope, asset, config)["state"] == "open"
    first.finish(scope, asset, config, stale, stale_generation, outcome="success")
    assert first.view(scope, asset, config)["state"] == "open"
    now[0] += 4
    probe, generation = acquire(first, scope, asset, config)
    assert other.view(scope, asset, config)["state"] == "probing"
    with pytest.raises(McpBusy) as caught:
        other.begin(scope, asset, config, duration=20)
    assert caught.value.code == "recovery_probe"
    first.finish(scope, asset, config, probe, generation)
    assert other.view(scope, asset, config)["state"] == "recovery_ready"
    probe, generation = acquire(other, scope, asset, config)
    other.finish(scope, asset, config, probe, generation, outcome="success")
    assert first.view(scope, asset, config)["state"] == "ready"
    assert first.view(scope, asset, config)["failures"] == 0


def test_only_remote_grants_spend_start_rate_and_versions_fence_queued_work(budget):
    store, scope, asset, config, now = budget
    config = config.model_copy(update={"starts_per_minute": 1})
    coordinator = McpAdmission(store)
    ticket, generation = acquire(coordinator, scope, asset, config, remote=False)
    coordinator.finish(scope, asset, config, ticket, generation)
    ticket, generation = acquire(coordinator, scope, asset, config)
    coordinator.finish(scope, asset, config, ticket, generation)
    assert coordinator.view(scope, asset, config)["state"] == "rate_limited"
    with pytest.raises(McpBusy) as caught:
        coordinator.begin(scope, asset, config, duration=20)
    assert caught.value.code == "rate_limit" and caught.value.retry_after == 60
    now[0] += 60
    waiter = coordinator.begin(scope, asset, config, duration=20)
    current = store.save_asset(scope, kind="mcp", name="budget", config=config.model_dump(), asset_id=asset["id"], expected_version=asset["version"])
    with pytest.raises(ExtensionConflict):
        coordinator.claim(scope, asset, config, waiter)
    coordinator.finish(scope, asset, config, waiter, None)
    assert coordinator.view(scope, current, config)["state"] == "ready"
    config = config.model_copy(update={"failure_threshold": 1, "recovery_timeout": 1})
    failed, generation = acquire(coordinator, scope, current, config)
    coordinator.finish(scope, current, config, failed, generation, outcome="failure")
    now[0] += 2
    # A cooled circuit cannot probe while its independent start-rate window
    # remains exhausted. The UI must display the same gate as begin().
    assert coordinator.view(scope, current, config)["state"] == "rate_limited"
    with pytest.raises(McpBusy) as caught:
        coordinator.begin(scope, current, config, duration=20)
    assert caught.value.code == "rate_limit"
    now[0] += 59
    assert coordinator.view(scope, current, config)["state"] == "recovery_ready"


def test_identity_limits_and_personal_queue_are_shared_across_connections(budget):
    store, scope, asset, config, _now = budget
    config = config.model_copy(update={"max_concurrency": 4, "queue_capacity": 16})
    coordinator = McpAdmission(store)
    held = [acquire(coordinator, scope, asset, config) for _ in range(4)]
    another = store.save_asset(scope, kind="mcp", name="another", config=config.model_dump())
    queued = [coordinator.begin(scope, another, config, duration=20) for _ in range(8)]
    with pytest.raises(McpBusy) as caught:
        coordinator.begin(scope, asset, config, duration=20)
    assert caught.value.code == "queue_full"
    for other_scope in (AuthScope("other", "tenant", "alice"), AuthScope("issuer", "other", "alice"), AuthScope("issuer", "tenant", "bob")):
        other = store.save_asset(other_scope, kind="mcp", name="own", config=config.model_dump())
        ticket, generation = acquire(coordinator, other_scope, other, config)
        assert generation is not None
        assert coordinator.view(other_scope, other, config)["personal_waiting"] == 0
        coordinator.finish(other_scope, other, config, ticket, generation)
    for ticket, generation in held:
        coordinator.finish(scope, asset, config, ticket, generation)
    for ticket in queued:
        coordinator.finish(scope, another, config, ticket, None)


def test_global_limits_apply_across_distinct_identities(budget):
    store, _scope, _asset, config, _now = budget
    config = config.model_copy(update={"max_concurrency": 4})
    coordinator, held = McpAdmission(store), []
    for index in range(8):
        scope = AuthScope("issuer", "tenant", f"user-{index}")
        asset = store.save_asset(scope, kind="mcp", name="own", config=config.model_dump())
        held.extend((scope, asset, *acquire(coordinator, scope, asset, config)) for _ in range(4))
    queued = []
    config = config.model_copy(update={"queue_capacity": 8})
    for index in range(8):
        other = AuthScope("issuer", "tenant", f"waiting-{index}")
        asset = store.save_asset(other, kind="mcp", name="own", config=config.model_dump())
        queued.extend((other, asset, coordinator.begin(other, asset, config, duration=20)) for _ in range(8))
    ninth = AuthScope("issuer", "tenant", "ninth")
    asset = store.save_asset(ninth, kind="mcp", name="own", config=config.model_dump())
    with pytest.raises(McpBusy) as caught:
        coordinator.begin(ninth, asset, config, duration=20)
    assert caught.value.code == "queue_full"
    waiting_scope, waiting_asset, ticket = queued.pop(0)
    scope, active_asset, active, active_generation = held.pop()
    coordinator.finish(scope, active_asset, config, active, active_generation)
    generation = coordinator.claim(waiting_scope, waiting_asset, config, ticket)
    assert generation is not None
    coordinator.finish(waiting_scope, waiting_asset, config, ticket, generation)
    for waiting_scope, waiting_asset, ticket in queued:
        coordinator.finish(waiting_scope, waiting_asset, config, ticket, None)
    for scope, active_asset, active, active_generation in held:
        coordinator.finish(scope, active_asset, config, active, active_generation)


@pytest.mark.parametrize("probe", [False, True])
def test_short_lease_renewal_stops_at_absolute_deadline_and_fences_expired_owner(budget, probe):
    store, scope, asset, config, now = budget
    coordinator = McpAdmission(store)
    config = config.model_copy(update={"failure_threshold": 1, "recovery_timeout": 1})
    if probe:
        old, generation = acquire(coordinator, scope, asset, config)
        coordinator.finish(scope, asset, config, old, generation, outcome="failure")
        now[0] += 2
    started = now[0]
    ticket, generation = acquire(coordinator, scope, asset, config, duration=45)
    assert ticket.active_until == started + 45
    for offset in (15, 29, 43):
        now[0] = started + offset
        coordinator.check(scope, asset, ticket, renew=True)
        with store.connection() as sql:
            expires = sql.execute("SELECT expires_at FROM extension_leases WHERE lease_id=?", (ticket.token,)).fetchone()[0]
            assert expires == min(now[0] + module.ACTIVE_TTL, started + 45)
            if probe:
                assert sql.execute("SELECT probe_until FROM extension_mcp_health").fetchone()[0] == expires
    now[0] = started + 45
    with pytest.raises(ExtensionPermissionError):
        coordinator.check(scope, asset, ticket, renew=True)
    replacement, replacement_generation = acquire(coordinator, scope, asset, config)
    coordinator.finish(scope, asset, config, ticket, generation, outcome="failure")
    view = coordinator.view(scope, asset, config)
    assert view["active"] == 1 and view["failures"] == int(probe)
    assert view["state"] == ("probing" if probe else "ready")
    coordinator.finish(scope, asset, config, replacement, replacement_generation, outcome="success")


@pytest.mark.parametrize("action", ["renew", "finish", "claim"])
def test_writer_lock_wait_cannot_revive_owner_or_promote_expired_waiter(budget, monkeypatch, action):
    store, scope, asset, config, now = budget
    coordinator = McpAdmission(store)
    ticket, generation = acquire(coordinator, scope, asset, config, duration=300)
    if action == "claim":
        ticket, generation = acquire(coordinator, scope, asset, config)
        assert generation is None
    original = store.connection

    @contextmanager
    def delayed(**kwargs):
        with original(**kwargs) as sql:
            # Model the time consumed acquiring BEGIN IMMEDIATE, without a
            # twenty-second sleep or weakening production TTL.
            now[0] += 25
            yield sql
    monkeypatch.setattr(store, "connection", delayed)
    if action == "renew":
        with pytest.raises(ExtensionPermissionError):
            coordinator.check(scope, asset, ticket, renew=True)
    elif action == "claim":
        with pytest.raises(McpBusy) as caught:
            coordinator.claim(scope, asset, config, ticket)
        assert caught.value.code == "queue_timeout"
    else:
        coordinator.finish(scope, asset, config, ticket, generation, outcome="failure")
        monkeypatch.setattr(store, "connection", original)
        assert coordinator.view(scope, asset, config)["failures"] == 0


@pytest.mark.parametrize("purpose", ["oauth", "watch"])
def test_shared_oauth_and_watch_leases_use_post_lock_time_when_renewing(budget, monkeypatch, purpose):
    from core.extensions import observation_store, store as store_module
    store, scope, asset, _config, now = budget
    clock = SimpleNamespace(time=lambda: now[0])
    monkeypatch.setattr(store_module, "time", clock)
    monkeypatch.setattr(observation_store, "time", clock)
    if purpose == "oauth":
        lease = store.acquire_lease(scope, asset["id"], "oauth", ttl=20)
    else:
        observations = observation_store.McpObservations(store)
        store.save_catalog(scope, asset["id"], {"tools": [], "resources": [], "resource_templates": [], "prompts": []},
                           version=asset["version"], credential_version=asset["credential_version"])
        job = observations.begin(scope, asset["id"], [])
        owner = observations.claim(scope, job["id"])
        assert owner
    original = store.connection

    @contextmanager
    def delayed(**kwargs):
        with original(**kwargs) as sql:
            now[0] += 25
            yield sql
    monkeypatch.setattr(store, "connection", delayed)
    if purpose == "oauth":
        assert not store.renew_lease(scope, asset["id"], "oauth", lease["lease_id"], ttl=20)
    else:
        with pytest.raises(ExtensionPermissionError):
            observations.check(scope, job["id"], owner, renew=True)


def test_finish_and_health_updates_work_at_exact_quota_and_upgrade_recounts(budget):
    store, scope, asset, config, _now = budget
    coordinator = McpAdmission(store)
    ticket, generation = acquire(coordinator, scope, asset, config)
    used = store.storage_usage(scope, admin=True)
    store.quota_policy = replace(store.quota_policy,
        personal_metadata_bytes=used["personal"]["metadata_bytes"], global_metadata_bytes=used["deployment"]["metadata_bytes"],
        personal_records=used["personal"]["records"], global_records=used["deployment"]["records"])
    coordinator.finish(scope, asset, config, ticket, generation, outcome="failure")
    assert coordinator.view(scope, asset, config)["failures"] == 1
    before = store.storage_usage(scope)
    with store.connection(write=True) as sql:
        sql.execute("UPDATE extension_storage_meta SET value='1.4' WHERE key='accounting-version'")
    upgraded = ExtensionStore(store.path)
    assert upgraded.storage_usage(scope)["personal"] == before["personal"]
    # Warm construction must remain a read while another process owns writes.
    with store.connection(write=True):
        assert ExtensionStore(store.path).storage_usage(scope)["personal"] == before["personal"]


def test_activity_reservations_cover_active_plus_waiting_without_exceeding_global_bound(budget):
    store, scope, asset, config, _now = budget
    activities = McpActivities(store)
    jobs = [activities.begin(scope, asset["id"], "tool", "write", {}) for _ in range(12)]
    with pytest.raises(McpBusy) as caught:
        activities.begin(scope, asset["id"], "tool", "write", {})
    assert caught.value.code == "queue_full"
    for index in range(7):
        other = AuthScope("issuer", f"tenant-{index}", "alice")
        saved = store.save_asset(other, kind="mcp", name="other", config=config.model_dump())
        jobs.extend(activities.begin(other, saved["id"], "tool", "write", {}) for _ in range(12))
    assert len(jobs) == module.GLOBAL_ACTIVE + module.GLOBAL_WAITING
    other = AuthScope("different-issuer", "tenant", "alice")
    saved = store.save_asset(other, kind="mcp", name="last", config=config.model_dump())
    with pytest.raises(McpBusy):
        activities.begin(other, saved["id"], "tool", "write", {})


def test_only_owned_live_oauth_refresh_can_bridge_and_preserves_rate(budget):
    store, scope, asset, config, _now = budget
    coordinator = McpAdmission(store)
    ticket, generation = acquire(coordinator, scope, asset, config)
    lease = store.acquire_lease(scope, asset["id"], "oauth", ttl=60)
    vault = SecretVault(store, key=b"k" * 32)
    current = vault.put(scope, asset["id"], {"oauth.tokens": "synthetic"}, expected_version=asset["version"], invalidate_config=False,
                        lease=("oauth", lease["lease_id"]))
    with pytest.raises(ExtensionConflict):
        coordinator.refreshed(scope, asset, ticket, current, "wrong-owner")
    coordinator.refreshed(scope, asset, ticket, current, lease["lease_id"])
    coordinator.check(scope, asset, ticket)
    coordinator.finish(scope, asset, config, ticket, generation, outcome="failure")
    assert coordinator.view(scope, asset, config)["failures"] == 1
    with store.connection() as sql:
        assert sql.execute("SELECT starts FROM extension_mcp_health").fetchone()[0] == 1


def _compete(path, scope, asset_id, ready, go, release, output):
    store = ExtensionStore(path)
    coordinator = McpAdmission(store)
    asset = store.get_asset(scope, asset_id)
    config = McpConfig.model_validate(asset["config"])
    ready.put(True)
    if not go.wait(10):
        raise RuntimeError("synthetic budget race timed out")
    ticket, generation = None, None
    try:
        ticket, generation = acquire(coordinator, scope, asset, config)
        output.put("active" if generation is not None else "waiting")
        if not release.wait(10):
            raise RuntimeError("synthetic budget cleanup timed out")
    except McpBusy as exc:
        output.put(exc.code)
    finally:
        if ticket:
            coordinator.finish(scope, asset, config, ticket, generation)


@pytest.mark.parametrize("recovery", [False, True])
def test_spawned_processes_share_last_slot_queue_and_single_recovery_probe(tmp_path, recovery):
    store = ExtensionStore(str(tmp_path / "process.db"))
    scope = AuthScope("issuer", "tenant", "alice")
    config = McpConfig(url="https://example.org/mcp", max_concurrency=1, queue_capacity=1, failure_threshold=1, recovery_timeout=1)
    asset = store.save_asset(scope, kind="mcp", name="process", config=config.model_dump())
    if recovery:
        coordinator = McpAdmission(store)
        ticket, generation = acquire(coordinator, scope, asset, config)
        coordinator.finish(scope, asset, config, ticket, generation, outcome="failure")
        time.sleep(1.05)
    context = multiprocessing.get_context("spawn")
    ready, output, go, release = context.Queue(), context.Queue(), context.Event(), context.Event()
    children = [context.Process(target=_compete, args=(store.path, scope, asset["id"], ready, go, release, output)) for _ in range(3)]
    try:
        for child in children:
            child.start()
        for _ in children:
            assert ready.get(timeout=15)
        go.set()
        expected = ["active", "recovery_probe", "recovery_probe"] if recovery else ["active", "queue_full", "waiting"]
        assert sorted(output.get(timeout=15) for _ in children) == expected
    finally:
        release.set()
        for child in children:
            child.join(5)
            if child.is_alive():
                child.kill()
                child.join(5)
            assert child.exitcode == 0
            child.close()
        ready.close(); output.close()
    assert McpAdmission(store).view(scope, asset, config)["active"] == 0
    assert McpAdmission(store).view(scope, asset, config)["waiting"] == 0


def _crash_owner(path, scope, asset_id, ready):
    # Accelerate the TTL only in this synthetic child. The HTTP worker test
    # separately exercises the production twenty-second lease.
    module.ACTIVE_TTL = 2
    store = ExtensionStore(path)
    asset = store.get_asset(scope, asset_id)
    ticket, generation = acquire(McpAdmission(store), scope, asset, McpConfig.model_validate(asset["config"]), duration=900)
    ready.put((ticket.token, generation))
    multiprocessing.Event().wait(30)


def test_killed_owner_releases_long_operation_by_short_lease_without_cleanup(tmp_path):
    store = ExtensionStore(str(tmp_path / "crash.db"))
    scope = AuthScope("issuer", "tenant", "alice")
    config = McpConfig(url="https://example.org/mcp", max_concurrency=1, queue_capacity=0)
    asset = store.save_asset(scope, kind="mcp", name="crash", config=config.model_dump())
    context = multiprocessing.get_context("spawn")
    ready = context.Queue()
    child = context.Process(target=_crash_owner, args=(store.path, scope, asset["id"], ready))
    child.start()
    try:
        ready.get(timeout=15)
        child.kill()
        child.join(5)
        coordinator = McpAdmission(ExtensionStore(store.path))
        with pytest.raises(McpBusy):
            coordinator.begin(scope, asset, config, duration=20)
        time.sleep(2.05)
        ticket, generation = acquire(coordinator, scope, asset, config)
        assert coordinator.view(scope, asset, config)["active"] == 1
        assert coordinator.view(scope, asset, config)["failures"] == 0
        coordinator.finish(scope, asset, config, ticket, generation)
    finally:
        if child.is_alive():
            child.kill()
            child.join(5)
        child.close()
        ready.close()
