"""Regression tests for Step 3 memory compaction fixes and Step 4 security hardening."""

from __future__ import annotations

from pathlib import Path
import time
from typing import Any

import pytest

from core import auth


def test_async_compaction_preserves_contextvars_and_tenant_scope(tmp_path: Path) -> None:
    from core.agent.bot_manager import BotManager
    from core.agent.memory import HierarchicalMemoryManager
    from core.agent.memory_compactor import compaction_scheduler
    from core.runtime_context import AuthScope, runtime_auth_scope, runtime_user_id

    captured: list[tuple[str, str, str]] = []

    class _RecordingModel:
        def __call__(self, messages: list[dict[str, Any]]):
            return self.generate(messages)

        def generate(self, messages: list[dict[str, Any]]):
            sc = runtime_auth_scope.get()
            captured.append((sc.issuer, sc.tenant_id, runtime_user_id.get()))
            return '{"goals":["目标A"],"decisions":[],"completed_actions":[],"open_items":[],"key_entities":{"groups":[],"apis":[],"identifiers":[]}}'

    mgr = BotManager(data_dir=str(tmp_path / "data"))
    mem = HierarchicalMemoryManager()
    history = [
        {"id": f"m-{i}", "role": "user" if i % 2 == 0 else "assistant", "content": f"消息 {i}"}
        for i in range(12)
    ]

    t1 = runtime_user_id.set("alice")
    t2 = runtime_auth_scope.set(AuthScope(issuer="https://idp.test", tenant_id="tenant-x", subject="alice"))
    try:
        bot = mgr.create_bot("Scope Compaction Bot", "test")
        for m in history:
            mgr.append_history(bot.id, m["role"], m["content"], metadata={"source": "test"})
        mem.on_turn_completed(
            bot.id,
            mgr._runtime_dir(bot.id),
            history,
            {},
            max_context_turns=4,
            manager=mgr,
            summary_model_factory=lambda: _RecordingModel(),
        )
        # Wait briefly for async compaction task to run
        deadline = time.time() + 5.0
        while not captured and time.time() < deadline:
            time.sleep(0.02)
        assert captured == [("https://idp.test", "tenant-x", "alice")]
        deadline = time.time() + 5.0
        saved = None
        while time.time() < deadline:
            saved = mem.get_session_summary(mgr._runtime_dir(bot.id), bot_id=bot.id, manager=mgr)
            if saved and saved.get("mode") == "llm":
                break
            time.sleep(0.02)
        assert saved is not None and saved.get("mode") == "llm"
    finally:
        runtime_auth_scope.reset(t2)
        runtime_user_id.reset(t1)


def test_topic_guard_at_epoch_zero_and_llm_cursor_separation(tmp_path: Path) -> None:
    from core.agent.bot_manager import BotManager
    from core.agent.memory import HierarchicalMemoryManager

    mgr = BotManager(data_dir=str(tmp_path / "data"))
    bot = mgr.create_bot("Topic Guard Bot", "test")
    mem = HierarchicalMemoryManager()

    # Insert >6 messages including an early topic_boundary in DB without incrementing epoch manually
    mgr.start_new_topic(bot.id, reason="manual")
    for i in range(8):
        mgr.append_history(bot.id, "user", f"新话题消息 {i}")

    # Simulate epoch reset to 0 while DB has >6 messages and a non-empty latest topic_id
    runtime_dir = mgr._runtime_dir(bot.id)
    mgr._history_clear_epochs[runtime_dir] = 0
    total, latest_tid = mgr.metadata_store.get_latest_topic_id(bot.id)
    assert total >= 9
    assert latest_tid.startswith("topic-")

    stale_payload = {"schema_version": 2, "mode": "llm", "summary": "旧话题摘要", "topic_id": "topic-old"}
    assert (
        mem._persist_summary_guarded(
            bot_id=bot.id,
            bot_dir=runtime_dir,
            payload=stale_payload,
            manager=mgr,
            start_clear_epoch=0,
            expected_topic_id="topic-old",
        )
        is False
    )

    # Separate LLM cursor vs fallback cursor: fallback must NOT advance last_llm_compacted_msg_id
    older = [
        {"id": f"m-{i}", "role": "user" if i % 2 == 0 else "assistant", "content": f"消息 {i}"}
        for i in range(6)
    ]
    llm_first = {
        "schema_version": 2,
        "mode": "llm",
        "topic_id": latest_tid,
        "summary": "s1",
        "state": {"goals": ["g1"], "decisions": [], "completed_actions": [], "open_items": [], "key_entities": {"groups": [], "apis": [], "identifiers": []}},
        "last_compacted_msg_id": "m-3",
        "last_llm_compacted_msg_id": "m-3",
        "llm_state": {"goals": ["g1"], "decisions": [], "completed_actions": [], "open_items": [], "key_entities": {"groups": [], "apis": [], "identifiers": []}},
    }
    mgr.metadata_store.upsert_summary(bot_id=bot.id, summary=llm_first)
    mem.build_or_update_session_summary(bot.id, runtime_dir, older, manager=mgr, topic_id=latest_tid)
    after_fallback = mem.get_session_summary(runtime_dir, bot_id=bot.id, manager=mgr)
    assert after_fallback is not None
    assert after_fallback["last_compacted_msg_id"] == "m-5"
    assert after_fallback["last_llm_compacted_msg_id"] == "m-3"

    delta, seed = mem._slice_delta(older, after_fallback, latest_tid, prefer_llm_cursor=True)
    assert [m["id"] for m in delta] == ["m-4", "m-5"]
    assert seed is not None and seed.get("goals") == ["g1"]


def test_memory_hole_fixed_when_char_budget_evicts_recent_turns_and_truncate_clears_summary(tmp_path: Path) -> None:
    from core.agent.bot_manager import BotManager
    from core.agent.memory import HierarchicalMemoryManager

    mgr = BotManager(data_dir=str(tmp_path / "data"))
    bot = mgr.create_bot("Hole Bot", "test")
    mem = HierarchicalMemoryManager()
    runtime_dir = mgr._runtime_dir(bot.id)

    # 6 messages within max_context_turns=10, but message 0/1 exceed small char budget and are evicted
    history = [
        {"id": "h-0", "role": "user", "content": "CRITICAL_EARLY_FACT " + ("x" * 150)},
        {"id": "h-1", "role": "assistant", "content": "ack early " + ("y" * 150)},
        {"id": "h-2", "role": "user", "content": "recent question"},
        {"id": "h-3", "role": "assistant", "content": "recent answer"},
    ]
    ctx = mem.build_hierarchical_context(
        bot_id=bot.id,
        bot=bot,
        user_message="now",
        all_history=history,
        saved_state={},
        attachments=[],
        system_prompt="SYS",
        manager=mgr,
        uploads_dir=runtime_dir,
        context_budget=80,
        max_context_turns=10,
    )
    assert ctx.compacted_history_count >= 2
    assert "CRITICAL_EARLY_FACT" in ctx.background_summary

    # truncate_history bumps clear epoch & clears stale session summary
    mgr.append_history(bot.id, "user", "keep me")
    keep_id = mgr.get_history(bot.id)[-1]["id"]
    mgr.append_history(bot.id, "assistant", "drop me")
    mgr.metadata_store.upsert_summary(bot_id=bot.id, summary={"summary": "stale summary"})
    epoch_before = mgr.history_clear_epoch(bot.id)
    assert mgr.truncate_history(bot.id, keep_id) is True
    assert mgr.history_clear_epoch(bot.id) > epoch_before
    cleared = mgr.metadata_store.get_summary(bot.id)
    assert cleared is not None and cleared.get("_cleared") is True


def test_step4_extensions_tim_domain_and_common_specs_hardening(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from apis import agent_dependencies
    from app import app
    from core.agent.bot_manager import BotManager
    from core.agent.capabilities import CAPABILITY_CATALOG, update_capability_policy
    from core.common_specs_syncer import CommonSpecsManager
    from core.extensions.observation import McpObserver
    from core.runtime_context import AuthScope
    from core.tim_client import clean_tim_domain
    from fastapi.testclient import TestClient

    # 1. clean_tim_domain restricts to official Tencent IM hosts & optional :443
    assert clean_tim_domain("console.tim.qq.com") == "console.tim.qq.com"
    assert clean_tim_domain("adminapisgp.im.qcloud.com:443") == "adminapisgp.im.qcloud.com:443"
    for bad in ("127.0.0.1", "169.254.169.254:80", "localhost", "evil.example.com", "console.tim.qq.com:8443"):
        with pytest.raises(ValueError):
            clean_tim_domain(bad)

    # 2. lookup_error / get_struct never trigger blocking network sync
    monkeypatch.setattr("core.common_specs_syncer.SPECS_CACHE_PATH", str(tmp_path / "missing_specs.json"))
    specs_mgr = CommonSpecsManager()
    monkeypatch.setattr(specs_mgr, "sync_all", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("should not sync")))
    assert specs_mgr.lookup_error("NonExistentErrorXYZ") is None
    assert specs_mgr.lookup_error("FailedOperation.Test") is not None
    assert specs_mgr.get_struct("NonExistentStructXYZ") is None

    # 3. McpObserver._require_mcp_enabled honors CAPABILITY_POLICY_KEY and market/mcp/add uses require_mcp_enabled
    db_file = tmp_path / "ext_policy.db"
    monkeypatch.setenv("TC_STUDIO_SQLITE_PATH", str(db_file))
    monkeypatch.setenv("TC_STUDIO_SQLITE_PATH", str(db_file))
    monkeypatch.setenv("TC_STUDIO_AUTH_ENABLED", "false")
    auth.reload_auth_settings()
    try:
        mgr = BotManager(data_dir=str(tmp_path / "data"))
        monkeypatch.setattr(agent_dependencies, "bot_manager", mgr)
        monkeypatch.setattr("apis.extensions.bot_manager", mgr)
        update_capability_policy(
            mgr,
            ["mcp"],
            expected_version=0,
            catalog_version=CAPABILITY_CATALOG.version,
        )

        class _FakeRuntime:
            store = type("_S", (), {"path": mgr.metadata_store.path})()

        observer = McpObserver(_FakeRuntime())  # type: ignore[arg-type]
        with pytest.raises(PermissionError, match="MCP"):
            observer._require_mcp_enabled(AuthScope(issuer="", tenant_id="", subject="local"))

        client = TestClient(app)
        resp = client.post(
            "/api/extensions/market/mcp/add",
            json={"name": "test-mcp", "version": "1.0.0", "option_id": "0" * 64},
        )
        assert resp.status_code == 403
    finally:
        monkeypatch.undo()
        auth.reload_auth_settings()
