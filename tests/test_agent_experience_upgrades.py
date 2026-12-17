"""End-to-end tests for zero-friction agent UX upgrades:
1. Live run_python stdout streaming (execution_chunk)
2. Zero-config deferred Tool Search
3. Native multimodal image attachments + text-only fallback
4. Real prompt_tokens auto-compact watermark
"""

from __future__ import annotations

import base64
import json
import os
import time
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image
from smolagents import Tool

from core.agent.context_runtime import AUTO_COMPACT_TOKEN_RATIO, estimate_model_context_window
from core.agent.executor_runtime import KillablePythonExecutor
from core.agent.memory import HierarchicalMemoryManager
from core.agent.model_streaming import NativeStreamDelta, NativeToolCallDelta, TokenUsage
from core.agent.multimodal import MAX_IMAGES_PER_TURN, build_image_content_parts, is_vision_unsupported_error
from core.agent.native_agent import (
    FinalAnswerEvent,
    NativeToolCallingAgent,
    ReasoningDelta,
    ToolCallOutputDelta,
    ToolCallResult,
    ToolCallStart,
)
from core.agent.run_manager import AgentRun


def _make_tool(name: str, desc: str = ""):
    class _DynTool(Tool):
        inputs = {"arg": {"type": "string", "description": "input", "nullable": True}}
        output_type = "string"

        def forward(self, arg: str | None = "") -> str:
            return f"{self.name}:{arg or ''}"

    _DynTool.name = name
    _DynTool.description = desc or f"Tool {name}"
    return _DynTool()


def test_live_python_stdout_streaming_and_run_manager_accumulation():
    executor = KillablePythonExecutor(["time"], force_spawn=True, timeout_seconds=10)
    try:
        class StreamingPyModel:
            def __init__(self):
                self.turns = 0

            def generate_native_stream(self, messages, **_kwargs):
                self.turns += 1
                if self.turns == 1:
                    yield NativeStreamDelta(
                        tool_calls=[
                            NativeToolCallDelta(
                                index=0,
                                id="call_live_py",
                                name="run_python",
                                arguments=json.dumps(
                                    {
                                        "code": (
                                            "import time\n"
                                            "print('chunk-one')\n"
                                            "time.sleep(0.18)\n"
                                            "print('chunk-two')\n"
                                        )
                                    }
                                ),
                            )
                        ]
                    )
                else:
                    yield NativeStreamDelta(content="流式输出完成")

        agent = NativeToolCallingAgent(
            tools=[],
            model=StreamingPyModel(),
            instructions="base",
            stream_outputs=True,
            executor=executor,
        )
        seen_events: list[tuple[str, float, str]] = []
        for event in agent.run("跑脚本", stream=True):
            now = time.monotonic()
            if isinstance(event, ToolCallOutputDelta):
                seen_events.append(("chunk", now, event.delta))
            elif isinstance(event, ToolCallResult):
                seen_events.append(("result", now, event.output))
            elif isinstance(event, FinalAnswerEvent):
                seen_events.append(("final", now, event.content))

        chunks = [item for item in seen_events if item[0] == "chunk"]
        result = next(item for item in seen_events if item[0] == "result")
        assert len(chunks) >= 2
        assert "chunk-one" in "".join(c[2] for c in chunks)
        assert chunks[0][1] < result[1], "execution_chunk must stream before final execution_result"
        assert "chunk-two" in result[2]
    finally:
        executor.close()

    # Verify AgentRun appends live execution_chunk with running status and finalizes on execution_result
    run = AgentRun("live-log-run", "default_assistant", "task")
    run.dispatch_event("code_start", {"step": 1, "code": "print(1)"})
    run.dispatch_event("execution_chunk", {"step": 1, "delta": "line 1\n"})
    run.dispatch_event("execution_chunk", {"step": 1, "delta": "line 2\n"})
    snap = run.to_dict()
    assert snap["execution_logs"] == [{"step": 1, "output": "line 1\nline 2\n", "status": "running"}]
    run.dispatch_event("execution_result", {"step": 1, "output": "```text\nline 1\nline 2\n```", "status": "success"})
    assert run.to_dict()["execution_logs"][0]["status"] == "success"


def test_dynamic_tool_search_defers_non_core_tools_and_activates_on_query():
    many_tools = [
        _make_tool("cloud_call", "Call Tencent Cloud API"),
        _make_tool("cloud_search_apis", "Search cloud APIs"),
        _make_tool("ask_user", "Ask user questions"),
        _make_tool("save_memory", "Save persistent memory"),
        _make_tool("recall_memory", "Search saved memory"),
        _make_tool("create_bot", "Create a new sub bot"),
        _make_tool("use_mcp_connection", "Invoke external MCP tool"),
    ] + [_make_tool(f"extra_tool_{i}", f"Auxiliary utility {i}") for i in range(14)]

    seen_tool_names: list[list[str]] = []

    class SearchAwareModel:
        def __init__(self):
            self.turns = 0

        def generate_native_stream(self, messages, tools=None, **_kwargs):
            self.turns += 1
            names = [t["function"]["name"] for t in (tools or [])]
            seen_tool_names.append(names)
            if self.turns == 1:
                assert "search_tools" in names
                assert "save_memory" not in names
                assert "create_bot" not in names
                yield NativeStreamDelta(
                    tool_calls=[
                        NativeToolCallDelta(
                            index=0,
                            id="c_search",
                            name="search_tools",
                            arguments='{"query": "memory"}',
                        )
                    ]
                )
            elif self.turns == 2:
                assert "save_memory" in names and "recall_memory" in names
                assert "create_bot" not in names
                yield NativeStreamDelta(
                    tool_calls=[
                        NativeToolCallDelta(
                            index=0,
                            id="c_direct",
                            name="create_bot",
                            arguments='{"arg": "direct-call-ok"}',
                        )
                    ]
                )
            else:
                assert "create_bot" in names
                yield NativeStreamDelta(content=messages[-1]["content"])

    agent = NativeToolCallingAgent(
        tools=many_tools,
        model=SearchAwareModel(),
        stream_outputs=True,
        deferred_tool_threshold=10,
    )
    events = list(agent.run("保存记忆并建助手", stream=True))
    final = next(e for e in events if isinstance(e, FinalAnswerEvent))
    assert final.content == "create_bot:direct-call-ok"
    assert len(seen_tool_names) == 3


def test_multimodal_image_builder_containment_resize_and_vision_fallback(tmp_path):
    uploads = tmp_path / "uploads"
    uploads.mkdir()
    outside = tmp_path / "secret.png"
    img = Image.new("RGB", (2600, 1200), color=(20, 120, 220))
    img.save(outside, format="PNG")
    img.save(uploads / "big_shot.png", format="PNG")
    for idx in range(5):
        Image.new("RGB", (32, 32), color=(idx * 30, 10, 10)).save(uploads / f"shot_{idx}.jpg", format="JPEG")

    parts = build_image_content_parts(
        [
            {"name": "secret.png", "saved_name": "../secret.png", "category": "image"},
            {"name": "big_shot.png", "saved_name": "big_shot.png", "category": "image"},
            {"name": "notes.txt", "saved_name": "notes.txt", "category": "document"},
            *[{"name": f"shot_{i}.jpg", "saved_name": f"shot_{i}.jpg", "category": "image"} for i in range(5)],
        ],
        str(uploads),
    )
    assert len(parts) == MAX_IMAGES_PER_TURN
    assert parts[0]["type"] == "image_url"
    first_b64 = parts[0]["image_url"]["url"].split(",", 1)[1]
    resized = Image.open(BytesIO(base64.b64decode(first_b64)))
    assert max(resized.size) <= 1920

    # Vision fallback test: provider rejects multipart image_url on turn 1 -> retries cleanly with text + notice
    seen_payloads: list[object] = []

    class VisionRejectOnceModel:
        def generate_native_stream(self, messages, **_kwargs):
            user_content = next(m["content"] for m in reversed(messages) if m.get("role") == "user")
            seen_payloads.append(user_content)
            if isinstance(user_content, list):
                err = RuntimeError("Error code: 400 - model does not support image_url multipart content")
                err.status_code = 400  # type: ignore[attr-defined]
                raise err
            yield NativeStreamDelta(content="已按 OCR 文本摘要排查完成。")

    agent = NativeToolCallingAgent(tools=[], model=VisionRejectOnceModel(), stream_outputs=True)
    agent.current_turn_images = parts[:1]
    events = list(agent.run("看看报错截图", stream=True))
    assert isinstance(seen_payloads[0], list) and seen_payloads[0][1]["type"] == "image_url"
    assert isinstance(seen_payloads[1], str) and "不支持原生图片视觉输入" in seen_payloads[1]
    assert any(isinstance(e, ReasoningDelta) and "不支持原生图片视觉输入" in e.delta for e in events)
    assert next(e for e in events if isinstance(e, FinalAnswerEvent)).content == "已按 OCR 文本摘要排查完成。"
    assert is_vision_unsupported_error(RuntimeError("expected a string, received array for image_url"))


def test_real_prompt_tokens_watermark_triggers_force_compaction(tmp_path):
    from core.agent.bot_manager import BotManager
    import core.agent.engine as engine_module
    from core.agent.memory import memory_manager

    assert estimate_model_context_window("deepseek-chat", "deepseek") == 128_000
    assert estimate_model_context_window("local-qwen", "ollama") == 32_000
    assert estimate_model_context_window("custom-unknown", "custom") == 64_000

    manager = BotManager(data_dir=str(tmp_path / "bots"))
    bot = manager.get_bot("default_assistant")
    assert bot is not None
    # Fewer than max_context_turns (e.g. 4 messages vs limit 12), yet high token ratio must compact
    for i in range(2):
        manager.append_history(bot.id, "user", f"问题 {i}")
        manager.append_history(bot.id, "assistant", f"回答 {i}")

    recorded_force_flags: list[bool] = []
    orig_on_turn = memory_manager.on_turn_completed

    def spy_on_turn_completed(*args, **kwargs):
        recorded_force_flags.append(bool(kwargs.get("force_compact")))
        return orig_on_turn(*args, **kwargs)

    engine = engine_module.AgentEngine(manager)

    class HighTokenModel:
        def generate_native_stream(self, messages, **_kwargs):
            yield NativeStreamDelta(
                content="已分析完毕。",
                token_usage=TokenUsage(input_tokens=96_000, output_tokens=200),
            )

    orig_build_ctx = HierarchicalMemoryManager.build_hierarchical_context
    try:
        memory_manager.on_turn_completed = spy_on_turn_completed  # type: ignore[method-assign]
        engine.create_model = lambda _cfg: HighTokenModel()  # type: ignore[method-assign]
        engine.get_effective_llm_config = lambda _b: SimpleNamespace(  # type: ignore[method-assign]
            model_name="deepseek-chat",
            provider="deepseek",
            max_steps=4,
            max_context_turns=12,
            context_budget=12000,
            topic_idle_timeout_minutes=0,
            api_key="",
        )
        events = list(engine.run_agent_stream(bot.id, "最新提问"))
        done = next(e["data"] for e in events if e["event"] == "done")
        ctx_usage = done["metrics"]["context_usage"]
        assert ctx_usage["prompt_tokens"] == 96_000
        assert ctx_usage["context_window"] == 128_000
        assert ctx_usage["ratio"] >= AUTO_COMPACT_TOKEN_RATIO
        assert recorded_force_flags == [True]
        # Verify background summary was written synchronously by force_compact even though len(active_history) == 6 < 12!
        summary = manager.metadata_store.get_summary(bot.id, **manager._metadata_scope(bot.id))
        assert summary is not None and summary.get("summary")
    finally:
        memory_manager.on_turn_completed = orig_on_turn  # type: ignore[method-assign]
        HierarchicalMemoryManager.build_hierarchical_context = orig_build_ctx  # type: ignore[method-assign]
