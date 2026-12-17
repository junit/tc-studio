"""Comprehensive tests for NativeToolCallingAgent, RunPythonTool, and native model streaming."""

from __future__ import annotations

import json
import threading
from types import SimpleNamespace

import httpx
import pytest
from openai import OpenAI
from smolagents import Tool

from core.agent.engine import AgentEngine
from core.agent.execution_guard import RepeatedActionGuard
from core.agent.executor_runtime import KillablePythonExecutor
from core.agent.model_streaming import (
    NativeModelResponse,
    NativeStreamDelta,
    NativeToolCall,
    NativeToolCallDelta,
    RobustStreamingOpenAIServerModel,
    TokenUsage,
)
from core.agent.native_agent import (
    AnswerDelta,
    AnswerStart,
    FinalAnswerEvent,
    NativeToolCallingAgent,
    ReasoningDelta,
    RunPythonTool,
    StepCompleted,
    ToolCallResult,
    ToolCallStart,
    tool_to_openai_schema,
)
from core.runtime_context import capability_cancellation


def _sse_body(chunks: list[dict]) -> str:
    return "".join(f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n" for chunk in chunks) + "data: [DONE]\n\n"


def test_tool_to_openai_schema_normalizes_all_registered_tools():
    from core.agent import tool_cloud, tool_memory, tools, web_access
    from core.extensions import agent_tools
    import inspect

    checked = 0
    for mod in (tool_cloud, tool_memory, tools, web_access, agent_tools):
        for _name, cls in inspect.getmembers(mod, inspect.isclass):
            if issubclass(cls, Tool) and cls is not Tool:
                schema = tool_to_openai_schema(cls)
                params = schema["function"]["parameters"]
                assert params["type"] == "object"
                for prop_name, prop_spec in params["properties"].items():
                    assert "nullable" not in prop_spec, f"{cls.name}.{prop_name} leaked nullable"
                    assert prop_spec.get("type") != "any", f"{cls.name}.{prop_name} has raw 'any'"
                    if prop_spec.get("type") == "array":
                        assert "items" in prop_spec, f"{cls.name}.{prop_name} missing items"
                checked += 1

    py_schema = tool_to_openai_schema(RunPythonTool)
    assert py_schema["function"]["name"] == "run_python"
    assert py_schema["function"]["parameters"]["required"] == ["code"]
    assert checked >= 15


def test_native_agent_direct_markdown_answer_with_nested_fences_quotes_and_code_tag():
    tricky_markdown = (
        "排查完成！以下是完整 Markdown 报告：\n"
        '"""三引号说明与引号测试"""\n'
        "```bash\n"
        "curl -s https://example.test/api\n"
        "```\n"
        "内联示例 <code>demo</code> 以及闭合标签测试。"
    )

    class StreamMockModel:
        def generate_native_stream(self, messages, **kwargs):
            assert kwargs.get("tool_choice") == "auto"
            yield NativeStreamDelta(reasoning="只需直接文字回复。")
            half = len(tricky_markdown) // 2
            yield NativeStreamDelta(content=tricky_markdown[:half])
            yield NativeStreamDelta(
                content=tricky_markdown[half:],
                token_usage=TokenUsage(input_tokens=12, output_tokens=34),
            )

    agent = NativeToolCallingAgent(
        tools=[],
        model=StreamMockModel(),
        instructions="你是助手",
        stream_outputs=True,
    )
    events = list(agent.run("给个报告模板", stream=True))
    deltas = "".join(e.delta for e in events if isinstance(e, AnswerDelta))
    assert deltas == tricky_markdown
    final = next(e for e in events if isinstance(e, FinalAnswerEvent))
    assert final.streamed is True
    assert final.content == tricky_markdown
    assert not any(isinstance(e, ToolCallStart) for e in events)
    usage = agent.monitor.get_total_token_counts()
    assert (usage.input_tokens, usage.output_tokens) == (12, 34)


def test_native_agent_direct_tool_call_skips_sandbox_worker_and_streams_answer():
    class EchoTool(Tool):
        name = "lookup_stream"
        description = "Lookup stream state"
        inputs = {"domain": {"type": "string", "description": "domain"}}
        output_type = "string"

        def forward(self, domain: str) -> dict:
            return {"domain": domain, "status": "active"}

    class FakeExecutor:
        def __init__(self):
            self.called = False

        def send_tools(self, _tools):
            self.called = True

        def __call__(self, _code):
            self.called = True

    class MockModel:
        def __init__(self):
            self.turns = 0

        def generate_native_stream(self, messages, **_kwargs):
            self.turns += 1
            if self.turns == 1:
                yield NativeStreamDelta(
                    tool_calls=[
                        NativeToolCallDelta(
                            index=0,
                            id="call_lookup_1",
                            name="lookup_stream",
                            arguments='{"domain": "play.test.com"}',
                        )
                    ]
                )
            else:
                tool_msg = next(m for m in reversed(messages) if m.get("role") == "tool")
                data = json.loads(tool_msg["content"])
                yield NativeStreamDelta(content=f"域名 {data['domain']} 当前状态：{data['status']}")

    executor = FakeExecutor()
    agent = NativeToolCallingAgent(
        tools=[EchoTool()],
        model=MockModel(),
        instructions="助手",
        stream_outputs=True,
        executor=executor,
    )
    events = list(agent.run("查流状态", stream=True))
    assert not executor.called, "Direct tool calls must not spawn or invoke run_python executor"
    starts = [e for e in events if isinstance(e, ToolCallStart)]
    results = [e for e in events if isinstance(e, ToolCallResult)]
    assert len(starts) == 1 and starts[0].tool_name == "lookup_stream"
    assert len(results) == 1 and '"status": "active"' in results[0].output
    final = next(e for e in events if isinstance(e, FinalAnswerEvent))
    assert final.content == "域名 play.test.com 当前状态：active"


def test_native_agent_run_python_executes_real_sandbox_and_persists_state():
    executor = KillablePythonExecutor(["json"], timeout_seconds=5)
    try:
        class MockModel:
            def __init__(self):
                self.turns = 0

            def generate_native_stream(self, messages, **_kwargs):
                self.turns += 1
                if self.turns == 1:
                    yield NativeStreamDelta(
                        tool_calls=[
                            NativeToolCallDelta(
                                index=0,
                                id="call_py_1",
                                name="run_python",
                                arguments=json.dumps(
                                    {"code": "```python\ncounter = counter + 2\nprint('SUM=', counter)\n```"}
                                ),
                            )
                        ]
                    )
                else:
                    tool_msg = next(m for m in reversed(messages) if m.get("role") == "tool")
                    yield NativeStreamDelta(content=f"计算完成：{tool_msg['content']}")

        agent = NativeToolCallingAgent(
            tools=[],
            model=MockModel(),
            instructions="助手",
            stream_outputs=True,
            executor=executor,
        )
        agent.state["counter"] = 40
        events = list(agent.run("累加", stream=True))
        assert agent.state["counter"] == 42
        final = next(e for e in events if isinstance(e, FinalAnswerEvent))
        assert "SUM= 42" in final.content
    finally:
        executor.close()


def test_native_agent_resets_preamble_and_recovers_malformed_json_args():
    class EchoTool(Tool):
        name = "ping_service"
        description = "Ping"
        inputs = {"name": {"type": "string", "description": "name"}}
        output_type = "string"

        def forward(self, name: str) -> str:
            return f"pong:{name}"

    class MockModel:
        def __init__(self):
            self.turns = 0

        def generate_native_stream(self, messages, **_kwargs):
            self.turns += 1
            if self.turns == 1:
                yield NativeStreamDelta(content="我先调用工具检查。")
                yield NativeStreamDelta(
                    tool_calls=[
                        NativeToolCallDelta(index=0, id="bad_1", name="ping_service", arguments="{broken json")
                    ]
                )
            elif self.turns == 2:
                assert "JSON 参数解析失败" in messages[-1]["content"]
                yield NativeStreamDelta(
                    tool_calls=[
                        NativeToolCallDelta(index=0, id="good_2", name="ping_service", arguments='{"name": "im"}')
                    ]
                )
            else:
                yield NativeStreamDelta(content="服务健康：" + messages[-1]["content"])

    agent = NativeToolCallingAgent(tools=[EchoTool()], model=MockModel(), stream_outputs=True)
    events = list(agent.run("健康检查", stream=True))
    starts = [e for e in events if isinstance(e, AnswerStart)]
    assert [s.reset for s in starts] == [False, True]
    results = [e for e in events if isinstance(e, ToolCallResult)]
    assert results[0].is_error is True
    assert results[1].is_error is False and results[1].output == "pong:im"
    assert next(e for e in events if isinstance(e, FinalAnswerEvent)).content == "服务健康：pong:im"


def test_native_agent_max_steps_summary_and_guard_and_final_answer_checks():
    class AlwaysToolModel:
        def __init__(self):
            self.calls = 0

        def generate_native_stream(self, messages, tools=None, **_kwargs):
            self.calls += 1
            if tools is None:
                yield NativeStreamDelta(content="步数已达上限，已汇总已获取日志。")
            else:
                yield NativeStreamDelta(
                    tool_calls=[
                        NativeToolCallDelta(index=0, id=f"c{self.calls}", name="ping_service", arguments='{"name": "live"}')
                    ]
                )

    class PingTool(Tool):
        name = "ping_service"
        description = "Ping"
        inputs = {"name": {"type": "string", "description": "name"}}
        output_type = "string"

        def forward(self, name: str) -> str:
            return f"ok:{name}"

    agent = NativeToolCallingAgent(tools=[PingTool()], model=AlwaysToolModel(), max_steps=2, stream_outputs=True)
    events = list(agent.run("循环任务", stream=True))
    final = next(e for e in events if isinstance(e, FinalAnswerEvent))
    assert final.is_max_steps_reached is True
    assert "汇总" in final.content

    # RepeatedActionGuard catches 3 identical direct tool calls
    guard = RepeatedActionGuard(limit=3)
    steps = [e for e in events if isinstance(e, StepCompleted)]
    assert not guard.observe(steps[0])
    assert not guard.observe(steps[1])
    assert guard.observe(steps[1])

    # final_answer_checks rejects and injects feedback
    class CheckedModel:
        def __init__(self):
            self.calls = 0
            self.seen_messages = []

        def generate_native_stream(self, messages, **_kwargs):
            self.calls += 1
            self.seen_messages.append(messages)
            if self.calls == 1:
                yield NativeStreamDelta(content="REJECT_ME")
            else:
                assert "REJECT_REASON" in str(messages[-1])
                yield NativeStreamDelta(content="APPROVED_ANSWER")

    checked = NativeToolCallingAgent(
        tools=[],
        model=CheckedModel(),
        stream_outputs=True,
        final_answer_checks=[lambda ans, _mem, agent=None: (_ for _ in ()).throw(ValueError("REJECT_REASON")) if ans == "REJECT_ME" else True],
    )
    checked_events = list(checked.run("校验测试", stream=True))
    assert next(e for e in checked_events if isinstance(e, FinalAnswerEvent)).content == "APPROVED_ANSWER"


def test_robust_streaming_native_http_roundtrip_and_cancellation():
    seen_payloads: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen_payloads.append(body)
        if body.get("stream"):
            sse = _sse_body([
                {"choices": [{"index": 0, "delta": {"reasoning_content": "先想一步。"}}]},
                {"choices": [{"index": 0, "delta": {"content": "<thi"}}]},
                {"choices": [{"index": 0, "delta": {"content": "nk>行内思考</th"}}]},
                {"choices": [{"index": 0, "delta": {"content": "ink>最终正文！```bash\necho ok\n```"}}]},
                {"choices": [{"index": 0, "delta": {}}], "usage": {"prompt_tokens": 5, "completion_tokens": 9}},
            ])
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=sse)
        return httpx.Response(
            200,
            json={
                "id": "cmp-1",
                "object": "chat.completion",
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": "<think>隐藏思考</think>回复完成",
                            "tool_calls": [
                                {"id": "call_1", "type": "function", "function": {"name": "ping", "arguments": "{}"}}
                            ],
                        },
                    }
                ],
                "usage": {"prompt_tokens": 3, "completion_tokens": 4},
            },
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as http_client:
        client = OpenAI(api_key="test-key", base_url="http://offline.invalid/v1", max_retries=0, http_client=http_client)
        model = RobustStreamingOpenAIServerModel(model_id="deepseek-chat", client=client, retry=False)

        tools = [tool_to_openai_schema(RunPythonTool)]
        messages = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "hi"},
            {
                "role": "assistant",
                "content": "<think>drop</think>",
                "tool_calls": [{"id": "old", "type": "function", "function": {"name": "run_python", "arguments": "{}"}}],
            },
            {"role": "tool", "tool_call_id": "old", "content": "ok"},
        ]
        deltas = list(model.generate_native_stream(messages, tools=tools))
        assert "".join(d.reasoning for d in deltas) == "先想一步。行内思考"
        assert "".join(d.content for d in deltas) == "最终正文！```bash\necho ok\n```"
        assert "stop" not in seen_payloads[0]
        assert seen_payloads[0]["tool_choice"] == "auto"
        assert seen_payloads[0]["messages"][-1] == {"role": "tool", "tool_call_id": "old", "content": "ok"}
        assert seen_payloads[0]["messages"][2]["tool_calls"][0]["id"] == "old"

        non_stream = model.generate_native(messages, tools=tools)
        assert non_stream.reasoning == "隐藏思考"
        assert non_stream.content == "回复完成"
        assert non_stream.tool_calls[0].name == "ping"

        stopped = threading.Event()
        stopped.set()
        with capability_cancellation(stopped.is_set):
            with pytest.raises(RuntimeError, match="已取消"):
                list(model.generate_native_stream(messages, tools=tools))


def test_sandbox_introspection_guide_and_live_symbol_schema(tmp_path):
    from core.agent.bot_manager import BotManager
    from core.agent.memory import memory_manager

    manager = BotManager(data_dir=str(tmp_path / "bots"))
    engine = AgentEngine(manager)
    bot = manager.get_bot("default_assistant")
    assert bot is not None
    prompt = engine.assemble_system_prompt(bot)
    assert "dir()" in prompt and "globals()" in prompt and "禁止内省" in prompt

    many_vars = {f"var_{i}": i for i in range(60)}
    inspect_block, _ = memory_manager.inspect_sandbox_variables(many_vars)
    assert "globals()" in inspect_block
    assert "禁用 globals()/dir()" in inspect_block

    executor = KillablePythonExecutor(["json"], timeout_seconds=5)
    executor.additional_functions["live_call"] = lambda *a, **k: {"ok": True}
    try:
        seen_descriptions: list[str] = []

        class ProbeModel:
            def __init__(self):
                self.turns = 0

            def generate_native_stream(self, messages, tools=None, **_kwargs):
                self.turns += 1
                py_schema = next(t for t in (tools or []) if t["function"]["name"] == "run_python")
                seen_descriptions.append(py_schema["function"]["description"])
                if self.turns == 1:
                    yield NativeStreamDelta(
                        tool_calls=[
                            NativeToolCallDelta(index=0, id="probe_dir", name="run_python", arguments='{"code": "print(dir())"}')
                        ]
                    )
                else:
                    tool_msg = messages[-1]["content"]
                    assert "当前沙箱可用函数" in tool_msg and "live_call" in tool_msg and "cached_rows" in tool_msg
                    yield NativeStreamDelta(content="已直接识别可用符号。")

        agent = NativeToolCallingAgent(
            tools=[],
            model=ProbeModel(),
            instructions="base",
            stream_outputs=True,
            executor=executor,
        )
        agent.state["cached_rows"] = [1, 2, 3]
        events = list(agent.run("检查可用工具", stream=True))
        assert "live_call" in seen_descriptions[0] and "cached_rows" in seen_descriptions[0]
        assert any(isinstance(e, ToolCallResult) and e.is_error and "live_call" in e.output for e in events)
        assert next(e for e in events if isinstance(e, FinalAnswerEvent)).content == "已直接识别可用符号。"
    finally:
        executor.close()


def test_agent_run_reset_and_dict_tool_arguments_serialization():
    from core.agent.run_manager import AgentRun

    run = AgentRun("reset-run", "default_assistant", "task")
    run.dispatch_event("answer_start", {"reset": False})
    run.dispatch_event("chunk", {"delta": "先查询"})
    assert run.content == "先查询"
    run.dispatch_event("answer_start", {"reset": True})
    assert run.content == ""
    run.dispatch_event("chunk", {"delta": "最终报告"})
    assert run.content == "最终报告"

    extracted = RobustStreamingOpenAIServerModel._extract_native_tool_calls(
        [{"id": "c1", "function": {"name": "cloud_call", "arguments": {"DomainName": "中文.test", "Count": 2}}}]
    )
    assert len(extracted) == 1
    assert json.loads(extracted[0].arguments) == {"DomainName": "中文.test", "Count": 2}
