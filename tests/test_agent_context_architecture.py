"""Architecture tests for protocol separation, intra-run folding, topic isolation, async semantic compaction, relevance recall, and sandbox pruning."""

from __future__ import annotations

import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from smolagents.memory import ActionStep, ChatMessage, MessageRole, SystemPromptStep, TaskStep


def test_wire_protocol_keeps_static_system_prefix_and_native_dialogue_turns():
    from core.agent.context_runtime import ConversationHistoryStep
    from core.agent.native_agent import NativeToolCallingAgent
    from smolagents import Tool

    class EchoTool(Tool):
        name = "echo"
        description = "Echo text"
        inputs = {"text": {"type": "string", "description": "text"}}
        output_type = "string"

        def forward(self, text: str) -> str:
            return text

    class DummyModel:
        model_id = "dummy"

        def generate_stream(self, *_args, **_kwargs):
            yield from ()

    agent = NativeToolCallingAgent(
        tools=[EchoTool()],
        model=DummyModel(),
        instructions="STATIC_SYSTEM_BASE_PROMPT",
        stream_outputs=True,
        max_steps=3,
    )
    agent.memory.steps.append(
        ConversationHistoryStep(
            background_summary="前序背景：已确定只读排查直播域名",
            messages=[
                {"role": "user", "content": "先看 play.test.com"},
                {"role": "assistant", "content": "已确认 play.test.com 正在推流。"},
            ],
        )
    )

    wire = agent.write_memory_to_messages("【用户当前需求】: 再查一下 push.test.com")
    assert wire[0]["role"] == "system"
    assert "STATIC_SYSTEM_BASE_PROMPT" in wire[0]["content"]

    # Adjacent USER history/task messages are ordered cleanly without repeating SYSTEM_PROMPT.
    non_system = wire[1:]
    assert non_system[0]["role"] == "user"
    assert "STATIC_SYSTEM_BASE_PROMPT" not in "".join(
        str(msg.get("content") or "") for msg in non_system
    )
    roles = [m["role"] for m in non_system]
    assert "assistant" in roles
    assert "push.test.com" in str(non_system[-1]["content"])


def test_pruning_code_agent_folds_stale_step_observations_on_wire_only():
    from core.agent.native_agent import NativeToolCallingAgent

    class DummyModel:
        model_id = "dummy"

        def generate_stream(self, *_args, **_kwargs):
            yield from ()

    agent = NativeToolCallingAgent(
        tools=[],
        model=DummyModel(),
        instructions="BASE",
        stream_outputs=True,
        max_steps=8,
    )

    long_obs_1 = "HEADER_ONE_" + ("A" * 1500) + "_TAIL_ONE"
    long_obs_4 = "RECENT_FOUR_" + ("B" * 1500) + "_TAIL_FOUR"
    rounds = []
    for idx in range(1, 6):
        rnd = {
            "step_number": idx,
            "assistant_message": {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": f"call_{idx}",
                        "type": "function",
                        "function": {"name": "run_python", "arguments": json.dumps({"code": f"print({idx})"})},
                    }
                ],
            },
            "tool_messages": [
                {
                    "role": "tool",
                    "tool_call_id": f"call_{idx}",
                    "content": long_obs_1 if idx <= 2 else long_obs_4,
                }
            ],
        }
        rounds.append(rnd)
    agent.memory.steps.extend(rounds)

    wire = agent.write_memory_to_messages("继续")
    obs_texts = [msg["content"] for msg in wire if msg.get("role") == "tool"]
    assert len(obs_texts) == 5
    # Steps 1 & 2 folded; steps 3, 4, 5 kept full.
    assert "已折叠早期第 1 步输出" in obs_texts[0]
    assert "HEADER_ONE_" in obs_texts[0] and "_TAIL_ONE" in obs_texts[0]
    assert len(obs_texts[0]) < len(long_obs_1)
    assert "已折叠早期第 2 步输出" in obs_texts[1]
    assert "B" * 1500 in obs_texts[2]
    assert "B" * 1500 in obs_texts[3]
    assert "B" * 1500 in obs_texts[4]
    # Raw memory rounds remain untouched for audit/UI.
    assert rounds[0]["tool_messages"][0]["content"] == long_obs_1


def test_topic_boundary_and_idle_timeout_isolate_short_term_memory_and_sandbox(tmp_path):
    from core.agent.bot_manager import BotManager
    from core.agent.memory import (
        HierarchicalMemoryManager,
        should_auto_cutover_topic,
        split_active_topic,
    )

    mgr = BotManager(data_dir=str(tmp_path / "data"))
    bot = mgr.create_bot("topic_bot", "Topic Bot")
    mem = HierarchicalMemoryManager()

    # Record older topic dialogue involving a stale group ID.
    mgr.append_history(bot.id, "user", "排查群 @TGS#OLD999")
    mgr.append_history(bot.id, "assistant", "已排查群 @TGS#OLD999 完成。")
    old_history = mgr.get_history(bot.id, limit=50)

    # Active topic is fresh (just written) -> auto-cutover does NOT trigger.
    assert should_auto_cutover_topic(old_history, 240) is False

    # Stale timestamp (5 hours ago) triggers idle auto cutover.
    five_hours_ago = (datetime.now(timezone.utc) - timedelta(hours=5)).isoformat()
    stale_history = [{**m, "timestamp": five_hours_ago} for m in old_history]
    assert should_auto_cutover_topic(stale_history, 240) is True
    assert should_auto_cutover_topic(stale_history, 0) is False

    # Start a new manual topic and add a new message.
    marker = mgr.start_new_topic(bot.id, reason="manual")
    assert marker["role"] == "system"
    assert marker["metadata"]["kind"] == "topic_boundary"

    # Scrollable history still keeps all messages, while split_active_topic isolates after boundary.
    full = mgr.get_history(bot.id, limit=50)
    assert len(full) == 3
    topic_id, active_dialogue, has_boundary = split_active_topic(full)
    assert has_boundary is True
    assert topic_id == marker["metadata"]["topic_id"]
    assert active_dialogue == []
    assert mgr.get_last_user_message(bot.id) is None

    mgr.append_history(bot.id, "user", "看看直播推流 push.new.com")
    ctx = mem.build_hierarchical_context(
        bot_id=bot.id,
        bot=bot,
        user_message="看看直播推流 push.new.com",
        all_history=mgr.get_history(bot.id, limit=50),
        saved_state={},
        attachments=[],
        system_prompt="BASE",
        manager=mgr,
        uploads_dir=mgr._uploads_dir(bot.id),
    )
    assert "@TGS#OLD999" not in ctx.task_prompt
    assert "@TGS#OLD999" not in ctx.background_summary
    assert "@TGS#OLD999" not in str(ctx.working_messages)
    assert ctx.working_memory_turns == 0


def test_topic_endpoint_and_llm_config_persist_summary_and_timeout(tmp_path, monkeypatch):
    import app as app_module
    from apis import agent_dependencies
    from core.agent.bot_manager import BotManager
    from core.agent.engine import AgentEngine

    mgr = BotManager(data_dir=str(tmp_path / "data"))
    eng = AgentEngine(manager=mgr)
    monkeypatch.setattr(agent_dependencies, "bot_manager", mgr)
    monkeypatch.setattr(agent_dependencies, "agent_engine", eng)

    bot = mgr.create_bot("route_topic_bot", "Route Topic Bot")
    mgr.append_history(bot.id, "user", "旧话题问题")
    mgr.append_history(bot.id, "assistant", "旧话题结论")
    eng._remember_sandbox(eng._sandbox_key(bot.id), {"old_var": [1, 2, 3]})

    client = TestClient(app_module.app)
    resp = client.post(f"/api/agent/bots/{bot.id}/topics/new")
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["success"] is True
    assert payload["marker"]["role"] == "system"
    assert eng._get_sandbox(eng._sandbox_key(bot.id)) == {}

    cfg_resp = client.post(
        "/api/agent/config",
        json={
            "provider": "deepseek",
            "model_name": "deepseek-chat",
            "base_url": "https://api.deepseek.com",
            "temperature": 0.2,
            "summary_model_name": "deepseek-lite",
            "topic_idle_timeout_minutes": 120,
        },
    )
    assert cfg_resp.status_code == 200
    saved = mgr.get_llm_config()
    assert saved.summary_model_name == "deepseek-lite"
    assert saved.topic_idle_timeout_minutes == 120


def test_compact_with_llm_overwrites_outdated_decisions_and_scheduler_honors_clear_epoch(tmp_path):
    from core.agent.bot_manager import BotManager
    from core.agent.memory import HierarchicalMemoryManager
    from core.agent.memory_compactor import compact_with_llm

    class FakeCompactorModel:
        def __call__(self, _messages):
            return SimpleNamespace(
                content=json.dumps(
                    {
                        "goals": ["发布直播监控报表"],
                        "decisions": ["默认环境改为生产 ap-shanghai"],
                        "completed_actions": ["已完成昨日异常流统计"],
                        "open_items": [],
                        "key_entities": {
                            "groups": ["@TGS#1"],
                            "apis": ["live/DescribeLiveStreamState"],
                            "identifiers": ["play.prod.com"],
                        },
                    },
                    ensure_ascii=False,
                )
            )

    delta = [
        {"id": "m1", "role": "user", "content": "我们改用生产 ap-shanghai，旧测试环境不要再提了"},
        {"id": "m2", "role": "assistant", "content": "好的，已切换到生产环境 ap-shanghai 并完成统计。"},
    ]
    seed = {
        "goals": ["测试环境调试"],
        "decisions": ["使用测试环境 ap-guangzhou"],
        "completed_actions": [],
        "open_items": ["待切换环境"],
        "key_entities": {"groups": [], "apis": [], "identifiers": []},
    }
    res = compact_with_llm(FakeCompactorModel(), delta, seed, total_compacted=12, topic_id="topic-1")
    assert res["schema_version"] == 2
    assert res["mode"] == "llm"
    assert "ap-shanghai" in res["summary"]
    assert "ap-guangzhou" not in res["summary"]

    mgr = BotManager(data_dir=str(tmp_path / "data"))
    bot = mgr.create_bot("compact_bot", "Compact Bot")
    mem = HierarchicalMemoryManager()
    history = [{"id": f"m-{i}", "role": "user" if i % 2 == 0 else "assistant", "content": f"分析任务 {i} 内容详情"} for i in range(12)]
    mgr.append_history(bot.id, "user", "保留消息")
    clear_epoch_before = mgr.history_clear_epoch(bot.id)
    assert mem._persist_summary_guarded(
        bot_id=bot.id,
        bot_dir=mgr._runtime_dir(bot.id),
        payload=res,
        manager=mgr,
        start_clear_epoch=clear_epoch_before,
    ) is True

    # Simulate concurrent clear: stale compaction payload with old epoch must be rejected.
    mgr.clear_history(bot.id)
    assert mem._persist_summary_guarded(
        bot_id=bot.id,
        bot_dir=mgr._runtime_dir(bot.id),
        payload=res,
        manager=mgr,
        start_clear_epoch=clear_epoch_before,
    ) is False


def test_relevance_recall_keeps_static_prompt_compact_and_injects_matched_items(tmp_path):
    from core.agent.bot_manager import BotManager
    from core.agent.context_assembly import CORE_SKILLS_STATIC, build_persistent_context
    from core.agent.memory import HierarchicalMemoryManager

    mgr = BotManager(data_dir=str(tmp_path / "data"))
    bot = mgr.create_bot("recall_bot", "Recall Bot")
    for idx in range(20):
        name = f"skill_live_audit_{idx}" if idx == 17 else f"skill_generic_{idx}"
        desc = "巡检直播推流帧率与断流恢复" if idx == 17 else f"通用日常操作编号 {idx}"
        mgr.save_script_skill(bot.id, name, desc, f"def execute():\n    return {idx}\n")

    skills = mgr.list_script_skills(bot.id)
    static_text = build_persistent_context(memories=[], guidelines=[], skills=skills)
    assert f"仅常驻前 {CORE_SKILLS_STATIC} 项" in static_text

    mem = HierarchicalMemoryManager()
    ctx = mem.build_hierarchical_context(
        bot_id=bot.id,
        bot=bot,
        user_message="请巡检直播推流帧率与断流恢复情况",
        all_history=[],
        saved_state={},
        attachments=[],
        system_prompt="BASE",
        manager=mgr,
        uploads_dir=mgr._uploads_dir(bot.id),
    )
    assert "skill_live_audit_17" in ctx.task_prompt
    assert "动态上下文按需召回" in ctx.task_prompt


def test_sandbox_pruning_drops_loop_vars_oversized_objects_and_bounds_inspect():
    from core.agent.context_runtime import prune_sandbox_state
    from core.agent.memory import HierarchicalMemoryManager

    raw_state = {
        "i": 99,
        "tmp": "discard",
        "_hidden": 1,
        "giant_blob": "X" * 5000,
    }
    for idx in range(28):
        raw_state[f"metric_{idx:02d}"] = {"count": idx}

    pruned = prune_sandbox_state(raw_state, max_vars=20, max_var_bytes=2000, max_total_bytes=100000)
    assert "i" not in pruned
    assert "tmp" not in pruned
    assert "_hidden" not in pruned
    assert "giant_blob" not in pruned
    assert len(pruned) == 20
    # Oldest dropped, newest retained.
    assert "metric_00" not in pruned
    assert "metric_27" in pruned

    mem = HierarchicalMemoryManager()
    big_map = {f"var_{idx:02d}": f"payload_{idx}_" + ("Z" * 80) for idx in range(25)}
    block, summaries = mem.inspect_sandbox_variables(big_map)
    assert len(summaries) <= 20
    assert len(block) <= 2800
    assert "较早活跃变量未全量展开" in block
