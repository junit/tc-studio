"""Regression tests for Batch 2: event-loop unblocking, SQLite contention, batch recovery & OAuth refresh."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from core import auth
from tests.test_extensions_machine_auth import (  # noqa: F401 -- pytest fixtures
    connection as machine_connection,
    extensions,
    identity,
    peer as machine_peer,
)


@pytest.mark.asyncio
async def test_auth_middleware_offloads_oidc_blocking_work(monkeypatch: pytest.MonkeyPatch) -> None:
    from core.auth import AuthenticationMiddleware, CurrentUser

    async def _down_app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    monkeypatch.setattr(auth._settings, "enabled", True)
    caller_threads: list[int] = []

    def _slow_auth(_req):
        caller_threads.append(threading.get_ident())
        time.sleep(0.15)
        return CurrentUser(subject="alice", roles=frozenset({"admin", "operator"}))

    monkeypatch.setattr(auth, "authenticate_request", _slow_auth)
    mw = AuthenticationMiddleware(_down_app)

    ticks = 0

    async def _heartbeat():
        nonlocal ticks
        for _ in range(10):
            await asyncio.sleep(0.01)
            ticks += 1

    scope = {
        "type": "http",
        "method": "GET",
        "path": "/api/ping",
        "headers": [],
        "query_string": b"",
    }
    sent: list[dict[str, Any]] = []

    async def _receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def _send(msg):
        sent.append(msg)

    loop_tid = threading.get_ident()
    await asyncio.gather(mw(scope, _receive, _send), _heartbeat())
    assert ticks >= 5
    assert sent[0]["status"] == 200
    assert caller_threads and caller_threads[0] != loop_tid


@pytest.mark.asyncio
async def test_bounded_stream_and_network_policy_offload_and_throttle_guard() -> None:
    import httpx2
    from core.extensions.network import NetworkPolicy, _BoundedStream

    loop_tid = threading.get_ident()
    guard_threads: list[int] = []

    def _guard() -> None:
        guard_threads.append(threading.get_ident())

    class _FakeSource(httpx2.AsyncByteStream):
        async def __aiter__(self):
            for i in range(20):
                yield f"chunk-{i}-".encode()

        async def aclose(self):
            return None

    stream = _BoundedStream(_FakeSource(), limit=4096, guard=_guard)
    chunks = [chunk async for chunk in stream]
    assert len(chunks) == 20
    assert len(guard_threads) >= 20
    assert all(tid != loop_tid for tid in guard_threads)

    policy = NetworkPolicy(approved_origins=["https://localhost:443"])
    check_threads: list[int] = []
    orig_check = policy.check_resolved

    def _wrapped_check(url: str, address: str | None = None):
        check_threads.append(threading.get_ident())
        return orig_check(url, address)

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(policy, "check_resolved", _wrapped_check)
    try:
        key, _addr = await policy.resolve("https://localhost:443/mcp")
        assert key == ("https", "localhost", 443)
        assert check_threads and check_threads[0] != loop_tid
    finally:
        monkeypatch.undo()


def test_sqlite_read_paths_skip_begin_immediate_and_indexes_and_timeouts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from core.agent.durable_approvals import SqliteDurableApprovalStore
    from core.persistence import (
        SqliteSyncJobStore,
        SqliteWebRequestLimiter,
        initialize_database,
        open_database,
    )

    db_file = str(tmp_path / "batch2_reads.db")
    initialize_database(db_file)

    # Verify all 6 composite indexes exist
    conn = open_database(db_file)
    try:
        indexes = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index'"
            ).fetchall()
        }
    finally:
        conn.close()
    expected_indexes = {
        "idx_audit_events_issuer_tenant_created",
        "idx_audit_events_created_at",
        "idx_sync_jobs_scope_created",
        "idx_sync_jobs_status_lease",
        "idx_batch_task_tombstones_deleted_at",
        "idx_durable_approvals_status_updated",
    }
    assert expected_indexes.issubset(indexes)

    # Verify SqliteWebRequestLimiter raises busy_timeout >= 2000
    limiter = SqliteWebRequestLimiter(db_file)
    pragmas: list[str] = []
    orig_open_db = __import__("core.persistence", fromlist=["open_database"]).open_database

    def _traced_open(path=None):
        c = orig_open_db(path)
        c.set_trace_callback(lambda sql: pragmas.append(sql))
        return c

    monkeypatch.setattr("core.persistence.open_database", _traced_open)
    lease_id = limiter.acquire(
        issuer="", tenant_id="", subject="alice", concurrency=2, per_minute=10, lifetime=5
    )
    limiter.release(lease_id)
    assert any("busy_timeout = 2000" in s for s in pragmas)
    assert any("busy_timeout = 5000" in s for s in pragmas)

    # Active unexpired reads must NOT execute BEGIN IMMEDIATE
    sync_store = SqliteSyncJobStore(db_file)
    sync_store.reserve(
        task_id="sync-live",
        kind="docs",
        owner_subject="alice",
        idempotency_key="k1",
        is_admin=True,
    )
    sync_store.claim("sync-live", "w1", lease_seconds=60)

    approval_store = SqliteDurableApprovalStore(db_file)
    approval_store.create_pending(
        approval_id="appr-live",
        bot_id="b1",
        run_id="r1",
        owner_subject="alice",
        api_id="live_DropLiveStream",
        ttl_hours=24,
    )

    pragmas.clear()
    monkeypatch.setattr(sync_store, "_open", lambda: _traced_open(sync_store.path))
    got = sync_store.get("sync-live")
    latest = sync_store.latest("docs", owner_subject="alice")
    assert got is not None and got["status"] == "RUNNING"
    assert latest is not None and latest["task_id"] == "sync-live"
    assert not any("BEGIN IMMEDIATE" in sql.upper() for sql in pragmas)

    pragmas.clear()
    monkeypatch.setattr("core.agent.durable_approvals.open_database", _traced_open)
    listed = approval_store.list_for_bot("b1", owner_subject="alice")
    assert len(listed) == 1
    assert not any("BEGIN IMMEDIATE" in sql.upper() for sql in pragmas)

    # Expired rows still transition on read!
    raw_conn = orig_open_db(db_file)
    try:
        raw_conn.execute("UPDATE sync_jobs SET lease_until = ? WHERE task_id = 'sync-live'", (time.time() - 5,))
        raw_conn.execute("UPDATE durable_approvals SET expires_at = ? WHERE approval_id = 'appr-live'", (time.time() - 5,))
        raw_conn.commit()
    finally:
        raw_conn.close()

    expired_job = sync_store.get("sync-live")
    assert expired_job is not None and expired_job["status"] == "UNKNOWN"
    assert approval_store.list_for_bot("b1", owner_subject="alice") == []
    assert approval_store.get("appr-live")["status"] == "EXPIRED"


def test_startup_reconciliation_and_retention_gc(tmp_path: Path) -> None:
    from core.agent.durable_approvals import SqliteDurableApprovalStore
    from core.persistence import (
        SqliteAuditStore,
        SqliteSyncJobStore,
        SqliteTaskStore,
        cleanup_retention_records,
        open_database,
    )

    db_file = str(tmp_path / "batch2_gc.db")
    task_store = SqliteTaskStore(db_file)
    sync_store = SqliteSyncJobStore(db_file)
    approval_store = SqliteDurableApprovalStore(db_file)
    audit_store = SqliteAuditStore(db_file)

    now = time.time()
    # 1. Batch task startup reconciliation: expired RUNNING -> UNKNOWN, stale RESERVED -> FAILED, fresh RUNNING untouched
    task_store.create_batch_task(
        {
            "task_id": "t-expired-run",
            "api_id": "live_DescribeLiveStreamState",
            "status": "RUNNING",
            "total": 1,
            "dry_run": False,
            "items_json": '[{"StreamName":"s1"}]',
        }
    )
    task_store.create_batch_task(
        {
            "task_id": "t-stale-res",
            "api_id": "live_DescribeLiveStreamState",
            "status": "RESERVED",
            "total": 1,
            "dry_run": False,
            "items_json": '[{"StreamName":"s2"}]',
        }
    )
    task_store.create_batch_task(
        {
            "task_id": "t-fresh-run",
            "api_id": "live_DescribeLiveStreamState",
            "status": "RUNNING",
            "total": 1,
            "dry_run": False,
            "items_json": '[{"StreamName":"s3"}]',
        }
    )
    conn = open_database(db_file)
    try:
        conn.execute("UPDATE batch_tasks SET lease_until = ? WHERE task_id = 't-expired-run'", (now - 10,))
        conn.execute("UPDATE batch_tasks SET created_at = ? WHERE task_id = 't-stale-res'", (now - 500,))
        conn.execute("UPDATE batch_tasks SET lease_until = ? WHERE task_id = 't-fresh-run'", (now + 300,))
        conn.commit()
    finally:
        conn.close()

    changed_tasks = task_store.reconcile_orphaned_on_startup(reserved_timeout_seconds=60)
    assert changed_tasks == 2
    assert task_store.get_batch_task("t-expired-run")["status"] == "UNKNOWN"
    assert task_store.get_batch_task("t-expired-run")["items_json"] is None
    assert task_store.get_batch_task("t-stale-res")["status"] == "FAILED"
    assert task_store.get_batch_task("t-stale-res")["items_json"] is None
    assert task_store.get_batch_task("t-fresh-run")["status"] == "RUNNING"

    # 2. Sync job startup reconciliation
    sync_store.reserve(task_id="s-stale-pend", kind="docs", owner_subject="a", idempotency_key="ik1", is_admin=True)
    sync_store.reserve(task_id="s-exp-run", kind="live", owner_subject="a", idempotency_key="ik2", is_admin=True)
    sync_store.claim("s-exp-run", "w1", lease_seconds=60)
    sync_store.reserve(task_id="s-fresh-pend", kind="specs", owner_subject="a", idempotency_key="ik3", is_admin=True)
    conn = open_database(db_file)
    try:
        conn.execute("UPDATE sync_jobs SET created_at = ? WHERE task_id = 's-stale-pend'", (now - 500,))
        conn.execute("UPDATE sync_jobs SET lease_until = ? WHERE task_id = 's-exp-run'", (now - 10,))
        conn.commit()
    finally:
        conn.close()

    assert sync_store.reconcile_orphaned_on_startup(pending_timeout_seconds=60) == 2
    assert sync_store.get("s-stale-pend")["status"] == "UNKNOWN"
    assert sync_store.get("s-exp-run")["status"] == "UNKNOWN"
    assert sync_store.get("s-fresh-pend")["status"] == "PENDING"

    # 3. Retention GC prunes old terminal records and tombstones while keeping active/recent rows
    old_audit = audit_store.append(action="a", resource_type="r", outcome="SUCCESS")
    fresh_audit = audit_store.append(action="a", resource_type="r", outcome="SUCCESS")
    approval_store.create_pending(
        approval_id="appr-old-term",
        bot_id="b1",
        run_id="r1",
        owner_subject="alice",
        api_id="live_DropLiveStream",
    )
    approval_store.mark_execution_result("appr-old-term", status="EXECUTED", execution_result={"ok": True})
    approval_store.create_pending(
        approval_id="appr-old-susp",
        bot_id="b1",
        run_id="r2",
        owner_subject="alice",
        api_id="live_DropLiveStream",
        ttl_hours=0,
    )
    approval_store.mark_suspended("appr-old-susp")

    old_ts = now - 120 * 86400.0
    conn = open_database(db_file)
    try:
        conn.execute("UPDATE audit_events SET created_at = ? WHERE event_id = ?", (old_ts, old_audit))
        conn.execute("UPDATE sync_jobs SET updated_at = ? WHERE task_id = 's-exp-run'", (old_ts,))
        conn.execute("UPDATE durable_approvals SET updated_at = ? WHERE approval_id IN ('appr-old-term', 'appr-old-susp')", (old_ts,))
        conn.execute("INSERT INTO batch_task_tombstones (task_id, deleted_at) VALUES ('dead-old', ?)", (old_ts,))
        conn.execute("INSERT INTO batch_task_tombstones (task_id, deleted_at) VALUES ('dead-fresh', ?)", (now,))
        conn.commit()
    finally:
        conn.close()

    gc = cleanup_retention_records(db_file)
    assert gc["audit_events"] == 1
    assert gc["sync_jobs"] == 1
    assert gc["durable_approvals"] == 1
    assert gc["batch_task_tombstones"] == 1
    assert approval_store.get("appr-old-susp") is not None
    assert sync_store.get("s-fresh-pend") is not None
    assert len(audit_store.list_recent()) == 1 and audit_store.list_recent()[0]["event_id"] == fresh_audit


def test_batch_pause_stop_partial_results_cache_eviction_and_deleted_env_hydration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from core import task_runner as tr
    from core.config import save_config
    from core.persistence import SqliteTaskStore

    db_file = str(tmp_path / "batch_ops.db")
    env_file = str(tmp_path / "envs.json")
    results_dir = tmp_path / "batch_results"
    results_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("TC_STUDIO_SQLITE_PATH", db_file)
    monkeypatch.setenv("TC_STUDIO_SQLITE_PATH", db_file)
    monkeypatch.setattr(tr, "IDEMPOTENCY_DB_PATH", db_file)
    monkeypatch.setattr(tr, "RESULTS_DIR", str(results_dir))
    monkeypatch.setattr("core.config.CONFIG_PATH", env_file)

    save_config({"active_env_id": "env_a", "environments": [{"id": "env_a", "name": "A"}]})

    runner = tr.TaskRunner()
    store = runner._store()

    # 1. refresh_from_store requests include_items=False
    calls: list[bool] = []
    orig_get = store.get_batch_task

    def _spy_get(tid, *, reconcile_expired=True, include_items=True):
        calls.append(include_items)
        return orig_get(tid, reconcile_expired=reconcile_expired, include_items=include_items)

    monkeypatch.setattr(store, "get_batch_task", _spy_get)
    task_obj = tr.BatchTask("t-spy", "api", [], persistent=True, database_path_override=db_file)
    task_obj._store = store
    store.create_batch_task(
        {"task_id": "t-spy", "api_id": "api", "status": "RUNNING", "total": 1, "dry_run": False, "items_json": "[{}]"}
    )
    task_obj.refresh_from_store()
    assert calls == [False]

    # 2. /stop preserves partial result_location and clears items_json
    partial_path = tr.task_results_path("t-stop-res")
    Path(partial_path).write_text('{"idx":1}\n', encoding="utf-8")
    store.create_batch_task(
        {
            "task_id": "t-stop-res",
            "api_id": "live_DescribeLiveStreamState",
            "status": "RUNNING",
            "total": 5,
            "dry_run": False,
            "items_json": '[{"a":1}]',
        }
    )
    stopped_rec = runner.control_task("t-stop-res", "stop")
    assert stopped_rec is not None
    assert stopped_rec["status"] == "CANCELLED"
    assert stopped_rec["result_location"] == partial_path
    assert stopped_rec["items_json"] is None

    store.create_batch_task(
        {
            "task_id": "t-unk-res",
            "api_id": "live_DescribeLiveStreamState",
            "status": "UNKNOWN",
            "total": 5,
            "dry_run": False,
            "items_json": '[{"a":2}]',
        }
    )
    assert store.attach_result_location("t-unk-res", partial_path) is True
    unk = store.get_batch_task("t-unk-res")
    assert unk is not None and unk["result_location"] == partial_path and unk["items_json"] is None

    # 3. Cross-worker observed replay_only entries do not block create_task with 429 cache full
    for i in range(tr.MAX_CACHED_TASKS):
        foreign = tr.BatchTask(
            f"foreign-{i}",
            "live_DescribeLiveStreamState",
            [],
            replay_only=True,
            persistent=True,
            database_path_override=db_file,
        )
        foreign.status = "RUNNING"
        foreign._local_execution = False
        runner._cache_task(foreign)
    assert len(runner.tasks) == tr.MAX_CACHED_TASKS
    new_task = runner.create_task("live_DescribeLiveStreamState", [{"DomainName": "a.test"}], dry_run=True)
    assert new_task.task_id in runner.tasks

    # 4. Deleted environment: COMPLETED replay_only hydrates with {}, runnable RESERVED fails closed
    completed_row = {
        "task_id": "hist-del-env",
        "api_id": "live_DescribeLiveStreamState",
        "status": "COMPLETED",
        "items_json": "[]",
        "environment_id": "env_deleted",
        "total": 0,
    }
    hydrated = runner._hydrate_task(completed_row)
    assert hydrated.replay_only is True
    assert hydrated.config_snapshot == {}

    reserved_row = {**completed_row, "task_id": "res-del-env", "status": "RESERVED"}
    with pytest.raises(RuntimeError, match="已不存在"):
        runner._hydrate_task(reserved_row, replay_only=False)


@pytest.mark.asyncio
async def test_oauth_unexpired_token_401_refreshes_during_init_then_freezes_before_yield(
    machine_peer, extensions, identity
) -> None:
    _base, events = machine_peer
    saved = machine_connection(extensions, identity, machine_peer, "client-credentials")
    await extensions.mcp.discover(identity, saved["id"])
    assert len(events["grants"]) == 1

    # Simulate server-side token revocation while client cache still has expires_in > 0
    events["tokens"].clear()

    async with extensions.mcp.connect(identity, saved["id"]) as (client, http, _storage, _asset, _config):
        tools = await client.list_tools()
        assert tools.tools
        assert len(events["grants"]) == 2
        assert http.auth is None
        with extensions.store.connection() as sql:
            active_leases = sql.execute(
                "SELECT COUNT(*) FROM extension_leases WHERE resource = ? AND purpose = 'oauth' AND expires_at > ?",
                (saved["id"], time.time()),
            ).fetchone()[0]
        assert active_leases == 0
