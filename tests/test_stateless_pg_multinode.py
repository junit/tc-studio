"""Multi-node stateless architecture tests: PG LISTEN/NOTIFY bus, cross-node SSE, remote control, shared DB blobs, and startup safety."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import threading
import time

from fastapi.testclient import TestClient
import pytest

from apis.agent_chat_routes import _stream_remote_run_sse
from core.agent.bot_manager import BotManager
from core.agent.durable_approvals import SqliteDurableApprovalStore
from core.agent.questions import QuestionValidationError
from core.agent.rag_manager import RagManager
from core.agent.run_manager import AgentRunManager
from core.agent.run_state_store import (
    RUN_STATE_SCHEMA_SQL,
    AgentRunStateStore,
    reset_run_state_schema_cache,
)
from core.blob_store import (
    BLOB_STORE_SCHEMA_SQL,
    SharedBlobStore,
    reset_blob_store_schema_cache,
)
from core.db_backend import split_sql_statements, translate_sqlite_sql_to_postgres
from core.db_pubsub import (
    CHANNEL_RUN_EVENTS,
    _compact_notify_payload,
    close_all_notification_hubs,
    get_notification_hub,
)
from core.persistence import SqliteBotMetadataStore


@pytest.fixture()
def isolated_db(tmp_path: Path, monkeypatch):
    db_file = tmp_path / "shared_cluster.sqlite3"
    monkeypatch.setenv("TC_STUDIO_SQLITE_PATH", str(db_file))
    reset_run_state_schema_cache()
    reset_blob_store_schema_cache()
    yield db_file
    close_all_notification_hubs()


def _drain_async_sse(async_resp) -> list[tuple[str, dict]]:
    async def _collect():
        events: list[tuple[str, dict]] = []
        buf = ""
        async for chunk in async_resp.body_iterator:
            text = chunk.decode("utf-8") if isinstance(chunk, (bytes, bytearray)) else str(chunk)
            buf += text
            while "\n\n" in buf:
                frame, buf = buf.split("\n\n", 1)
                frame = frame.strip()
                if not frame or frame.startswith(":"):
                    continue
                ev_name = "message"
                data_raw = "{}"
                for line in frame.splitlines():
                    if line.startswith("event:"):
                        ev_name = line[len("event:") :].strip()
                    elif line.startswith("data:"):
                        data_raw = line[len("data:") :].strip()
                events.append((ev_name, json.loads(data_raw)))
        return events

    return asyncio.run(_collect())


def test_cross_node_run_discovery_and_remote_sse_replay(isolated_db, tmp_path):
    data_a = tmp_path / "node_a_data"
    data_b = tmp_path / "node_b_data"
    bm_a = BotManager(data_dir=str(data_a), database_url=str(isolated_db))
    bm_b = BotManager(data_dir=str(data_b), database_url=str(isolated_db))
    node_a = AgentRunManager(db_path=str(isolated_db))
    node_b = AgentRunManager(db_path=str(isolated_db))
    node_b._bot_manager = bm_b

    started = threading.Event()
    release_finish = threading.Event()

    class _FakeEngine:
        def run_agent_stream(self, bot_id, user_message, **_kwargs):
            yield {"event": "thought_chunk", "data": {"delta": "思考中..."}}
            yield {"event": "code_start", "data": {"step": 1, "code": "print(1)"}}
            yield {"event": "answer_start", "data": {"reset": True}}
            yield {"event": "chunk", "data": {"delta": "前半句-"}}
            yield {"event": "chunk", "data": {"delta": " throttled后半句"}}
            started.set()
            assert release_finish.wait(timeout=5.0)
            yield {"event": "execution_result", "data": {"step": 1, "output": "1", "status": "success"}}
            yield {"event": "message", "data": {"content": "跨节点输出完成"}}
            yield {"event": "done", "data": {"status": "done"}}

    run = node_a.start_run("default_assistant", "你好", _FakeEngine(), bm_a, user_id="alice")
    assert started.wait(timeout=5.0)

    # Node B has ZERO local runs in memory yet must see Node A's active run
    assert node_b.runs == {}
    active_map = node_b.list_active_runs(user_id="alice")
    assert "default_assistant" in active_map
    assert active_map["default_assistant"]["run_id"] == run.run_id

    snap = node_b.get_active_run_snapshot("default_assistant", user_id="alice")
    assert snap is not None
    assert snap["run_id"] == run.run_id
    assert "思考中" in snap["thought"]

    remote = node_b.get_remote_active_run_info("default_assistant", user_id="alice")
    assert remote is not None

    # Allow Node A to emit tail events shortly after Node B connects to remote SSE
    threading.Timer(0.15, release_finish.set).start()
    sse_resp = _stream_remote_run_sse(remote["run_id"], remote["db_path"])
    events = _drain_async_sse(sse_resp)
    names = [e[0] for e in events]
    assert names[0] == "sync"
    # Snapshot + replayed post-snapshot chunks must preserve every token without gap
    sync_content = str((events[0][1].get("run") or {}).get("content") or "")
    replayed_chunks = "".join(e[1].get("delta", "") for e in events if e[0] == "chunk")
    assert (sync_content + replayed_chunks) == "前半句- throttled后半句"
    assert "execution_result" in names
    assert "message" in names
    assert names[-1] == "done"
    msg_ev = next(e[1] for e in events if e[0] == "message")
    assert msg_ev["content"] == "跨节点输出完成"


def test_cross_node_stop_run(isolated_db, tmp_path):
    bm_a = BotManager(data_dir=str(tmp_path / "a"), database_url=str(isolated_db))
    bm_b = BotManager(data_dir=str(tmp_path / "b"), database_url=str(isolated_db))
    node_a = AgentRunManager(db_path=str(isolated_db))
    node_b = AgentRunManager(db_path=str(isolated_db))
    node_b._bot_manager = bm_b

    entered = threading.Event()
    stopped_observed = threading.Event()

    class _LongEngine:
        def run_agent_stream(self, bot_id, user_message, **kwargs):
            stop_checker = kwargs["stop_checker"]
            yield {"event": "thought_chunk", "data": {"delta": "开始长任务"}}
            entered.set()
            deadline = time.time() + 5.0
            while time.time() < deadline:
                if stop_checker():
                    stopped_observed.set()
                    return
                time.sleep(0.05)

    run = node_a.start_run("default_assistant", "长期任务", _LongEngine(), bm_a, user_id="bob")
    assert entered.wait(timeout=5.0)

    # Stop command arrives at Node B (different instance)
    assert node_b.stop_run("default_assistant", user_id="bob") is True
    assert stopped_observed.wait(timeout=5.0)

    # Wait briefly for terminal status sync
    deadline = time.time() + 3.0
    while time.time() < deadline and run.status == "running":
        time.sleep(0.05)
    row = AgentRunStateStore(str(isolated_db)).get_run_row(run.run_id)
    assert row is not None
    assert row["status"] == "stopped"


def test_cross_node_inline_approval_and_question_resolution(isolated_db, tmp_path):
    bm_a = BotManager(data_dir=str(tmp_path / "a"), database_url=str(isolated_db))
    bm_b = BotManager(data_dir=str(tmp_path / "b"), database_url=str(isolated_db))
    node_a = AgentRunManager(db_path=str(isolated_db))
    node_b = AgentRunManager(db_path=str(isolated_db))
    node_b._bot_manager = bm_b

    approval_asked = threading.Event()
    question_asked = threading.Event()
    results: dict[str, object] = {}

    class _InteractiveEngine:
        def run_agent_stream(self, bot_id, user_message, **kwargs):
            q_req = kwargs["question_requester"]
            a_req = kwargs["approval_requester"]

            # 1. Question phase
            q_thread = threading.Timer(0.01, question_asked.set)
            q_thread.start()
            q_res = q_req({
                "question_id": "q_multi_1",
                "timeout_seconds": 10,
                "questions": [{
                    "id": "q1",
                    "question": "选择环境",
                    "multi_select": False,
                    "allow_other": True,
                    "options": [{"label": "DEV"}, {"label": "PROD"}],
                }],
            })
            results["question"] = q_res

            # 2. Inline approval phase
            a_thread = threading.Timer(0.01, approval_asked.set)
            a_thread.start()
            a_res = a_req({
                "approval_id": "appr_multi_1",
                "kind": "cloud_api",
                "durable_supported": True,
                "api_path": "openim/destroy_group",
                "api_id": "destroy_group",
                "service": "im",
                "payload": {"GroupId": "@G1"},
                "timeout_seconds": 10,
            })
            results["approval"] = a_res
            yield {"event": "done", "data": {"status": "done"}}

    run = node_a.start_run("default_assistant", "交互测试", _InteractiveEngine(), bm_a, user_id="carol")
    assert question_asked.wait(timeout=5.0)
    # Wait until pending_question appears in shared DB snapshot
    store = AgentRunStateStore(str(isolated_db))
    deadline = time.time() + 4.0
    while time.time() < deadline:
        r = store.get_run_row(run.run_id)
        if r and (r["snapshot"] or {}).get("pending_question"):
            break
        time.sleep(0.05)

    # Wrong user rejected remotely
    assert node_b.resolve_question(
        "default_assistant", run.run_id, "q_multi_1", "answer",
        answers=[{"question_id": "q1", "selected": ["DEV"]}],
        user_id="mallory",
    ) == "forbidden"

    # Invalid action raises QuestionValidationError on Node B before enqueuing
    with pytest.raises(QuestionValidationError):
        node_b.resolve_question(
            "default_assistant", run.run_id, "q_multi_1", "invalid_action", user_id="carol"
        )

    # Valid answer from Node B wakes Node A
    assert node_b.resolve_question(
        "default_assistant", run.run_id, "q_multi_1", "answer",
        answers=[{"question_id": "q1", "selected": ["DEV"]}],
        user_id="carol",
    ) == "resolved"

    assert approval_asked.wait(timeout=5.0)
    deadline = time.time() + 4.0
    while time.time() < deadline:
        r = store.get_run_row(run.run_id)
        if r and (r["snapshot"] or {}).get("pending_approval"):
            break
        time.sleep(0.05)

    # Wrong initiator rejected remotely
    assert node_b.resolve_approval("default_assistant", "appr_multi_1", "approve", user_id="mallory") is False
    # Initiator approves on Node B -> wakes Node A
    assert node_b.resolve_approval("default_assistant", "appr_multi_1", "approve", user_id="carol") is True

    deadline = time.time() + 5.0
    while time.time() < deadline and run.status == "running":
        time.sleep(0.05)

    assert results["question"] == {
        "status": "answered",
        "answers": [
            {
                "question_id": "q1",
                "question": "选择环境",
                "selected": ["DEV"],
                "other": None,
            }
        ],
    }
    assert results["approval"] == "approve"


def test_stale_heartbeat_reconciliation_and_multinode_startup_safety(isolated_db, tmp_path):
    store = AgentRunStateStore(str(isolated_db))
    store.register_run(
        run_id="run_dead_node",
        bot_id="default",
        run_key="default:local",
        issuer="",
        tenant_id="",
        user_id="local",
        worker_id="node-dead-999",
        user_message="orphaned",
        snapshot={"run_id": "run_dead_node", "bot_id": "default", "status": "running"},
        start_time=time.time() - 200.0,
    )
    # Age heartbeat artificially
    from core.persistence import open_database

    conn = open_database(str(isolated_db))
    try:
        conn.execute(
            "UPDATE agent_runs SET heartbeat_at = ? WHERE run_id = ?",
            (time.time() - 120.0, "run_dead_node"),
        )
        conn.commit()
    finally:
        conn.close()

    assert store.list_active_run_rows() == []
    assert store.reconcile_stale_runs() == 1
    dead_row = store.get_run_row("run_dead_node")
    assert dead_row is not None
    assert dead_row["status"] == "error"

    # Fresh RAG INDEXING + fresh PENDING approval preserved when min_age / stale_seconds > 0
    meta = SqliteBotMetadataStore(str(isolated_db))
    meta.replace_rag_document(
        bot_id="default",
        document={
            "id": "doc_fresh",
            "name": "fresh.txt",
            "stored_name": "doc_fresh_fresh.txt",
            "file_type": "txt",
            "size": 12,
            "size_formatted": "12 B",
            "chunks_count": 0,
            "enabled": False,
            "status": "INDEXING",
            "index_status": "indexing",
            "created_at": datetime.now(timezone.utc).isoformat(),
        },
        chunks=[],
    )
    assert meta.reconcile_orphaned_rag_indexing(min_age_seconds=300.0) == 0
    assert meta.get_rag_document("default", "doc_fresh")["status"] == "INDEXING"

    approvals = SqliteDurableApprovalStore(str(isolated_db))
    approvals.create_pending(
        approval_id="appr_fresh_node_a",
        bot_id="default",
        run_id="run_a",
        issuer="",
        tenant_id="",
        owner_subject="alice",
        kind="cloud_api",
        api_path="openim/destroy",
        api_id="destroy",
        canonical_action="openim/destroy",
        service="im",
        payload={"a": 1},
        environment_id="",
        warning="danger",
        target_summary="group",
        original_prompt="do",
        context_summary="ctx",
        ttl_hours=24,
    )
    # Booting Node B with 600s guard must NOT clobber Node A's fresh inline approval
    assert approvals.reconcile_orphaned_pending_on_startup(stale_seconds=600.0) == 0
    assert approvals.get("appr_fresh_node_a")["status"] == "PENDING"
    # Genuine stale startup (0s) does promote it
    assert approvals.reconcile_orphaned_pending_on_startup(stale_seconds=0.0) == 1
    assert approvals.get("appr_fresh_node_a")["status"] == "SUSPENDED"


def test_cross_node_shared_blob_hydration_without_nfs(isolated_db, tmp_path, monkeypatch):
    monkeypatch.setenv("TC_STUDIO_BLOB_STORE", "db")
    dir_a = tmp_path / "node_a"
    dir_b = tmp_path / "node_b"
    bm_a = BotManager(data_dir=str(dir_a), database_url=str(isolated_db))
    bm_b = BotManager(data_dir=str(dir_b), database_url=str(isolated_db))
    rag_a = RagManager(data_root=str(dir_a / "bots"), database_url=str(isolated_db))
    rag_b = RagManager(data_root=str(dir_b / "bots"), database_url=str(isolated_db))

    # 1. Script skill written on Node A, read & verified on Node B with completely empty disk
    code = "def run(x: int) -> dict:\n    return {'doubled': x * 2}\n"
    bm_a.save_script_skill("default_assistant", "double_val", "加倍工具", code)
    loaded_on_b = bm_b.get_script_skill("default_assistant", "double_val")
    assert loaded_on_b is not None
    assert loaded_on_b.integrity_status == "verified"
    assert "x * 2" in loaded_on_b.code

    # 2. Bot uploaded/generated file registered on Node A, hydrated on Node B
    up_a = Path(bm_a._uploads_dir("default_assistant"))
    up_a.mkdir(parents=True, exist_ok=True)
    raw_bytes = b"PNG-BINARY-SAMPLE-12345"
    (up_a / "f1_report.png").write_bytes(raw_bytes)
    bm_a.register_bot_file(
        "default_assistant",
        file_id="f1",
        original_name="report.png",
        stored_name="f1_report.png",
        content_type="image/png",
        size_bytes=len(raw_bytes),
        sha256=hashlib.sha256(raw_bytes).hexdigest(),
    )
    files_on_b = bm_b.list_bot_files("default_assistant")
    assert len(files_on_b) == 1
    assert files_on_b[0]["name"] == "f1_report.png"
    assert (Path(bm_b._uploads_dir("default_assistant")) / "f1_report.png").read_bytes() == raw_bytes

    # Deleting from Node B removes shared blob as well
    blob_store = SharedBlobStore(str(isolated_db))
    assert bm_b.delete_bot_file("default_assistant", "f1_report.png") is True
    assert blob_store.get_bytes("local://default_assistant/uploads/f1_report.png") is None

    # 3. RAG document enqueued on Node A, retried cleanly on Node B using DB blob
    doc_meta = rag_a.enqueue_document(
        "default_assistant",
        "ops_guide.md",
        "# 重启手册\n当节点重启时通过 PostgreSQL 共享文档恢复索引。".encode("utf-8"),
    )
    rag_a.wait_for_indexing(doc_meta["id"], timeout=5.0)
    # Remove Node B's local copy (none existed) and simulate retry from Node B
    bm_b.metadata_store.replace_rag_document(
        bot_id="default_assistant",
        document={**doc_meta, "status": "FAILED", "index_status": "failed", "enabled": False},
        chunks=[],
        blob_uri=rag_a._document_blob_uri("default_assistant", doc_meta["stored_name"]),
    )
    retried = rag_b.retry_document("default_assistant", doc_meta["id"])
    assert retried is not None
    rag_b.wait_for_indexing(doc_meta["id"], timeout=5.0)
    final_doc = rag_b.get_document("default_assistant", doc_meta["id"])
    assert final_doc is not None
    assert final_doc["index_status"] == "ready"
    hits = rag_b.search("default_assistant", "PostgreSQL 共享文档")
    assert len(hits) >= 1


def test_postgres_sql_translation_pubsub_compaction_and_healthz(isolated_db):
    for script in (RUN_STATE_SCHEMA_SQL, BLOB_STORE_SCHEMA_SQL):
        for stmt in split_sql_statements(script):
            pg_sql = translate_sqlite_sql_to_postgres(stmt)
            assert "?" not in pg_sql
            assert "AUTOINCREMENT" not in pg_sql.upper()

    big_payload = {"run_id": "run_1", "seq": 9, "blob": "x" * 9000}
    compacted = json.loads(_compact_notify_payload(big_payload))
    assert compacted == {"run_id": "run_1", "seq": 9}

    # Notification hub wildcard delivery works in-process
    received: list[dict] = []
    hub = get_notification_hub(str(isolated_db))
    unsub = hub.subscribe(CHANNEL_RUN_EVENTS, "r_test", lambda p: received.append(p))
    hub.dispatch_local(CHANNEL_RUN_EVENTS, {"run_id": "r_test", "seq": 1})
    unsub()
    assert received == [{"run_id": "r_test", "seq": 1}]

    import app as app_module

    with TestClient(app_module.app) as client:
        hz = client.get("/healthz").json()
        assert hz["status"] == "ok"
        assert hz["storage_backend"] == "sqlite"
        assert hz["stateless_cluster_ready"] is False
