"""Task context and repeated action boundaries use the real streaming agent."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    import core.agent.engine as module
    from core.agent.bot_manager import BotManager
    from core.agent.commands import resolve_command
    from core.agent.memory import memory_manager
    from core.extensions.bundles import BundleStore
    from core.extensions.service import ExtensionService
    from core.extensions.store import ExtensionStore
    from core.runtime_context import runtime_auth_scope
    from smolagents.models import ChatMessage, ChatMessageStreamDelta, MessageRole, Model, TokenUsage

    manager = BotManager(data_dir=str(tmp_path / "data"))
    monkeypatch.delenv("TC_STUDIO_CODE_EXECUTOR_MODE", raising=False)
    monkeypatch.delenv("TC_STUDIO_CODE_EXECUTOR_MODE", raising=False)
    monkeypatch.setattr(module, "UniversalCloudClient", MagicMock())
    engine = module.AgentEngine(manager)
    service = ExtensionService(ExtensionStore(str(tmp_path / "extensions.db")), BundleStore(tmp_path / "blobs"), None)
    monkeypatch.setattr(ExtensionService, "for_manager", classmethod(lambda cls, manager: service))
    scope = runtime_auth_scope.get()
    created = service.create_skill_package(scope, "---\nname: grilling\ndescription: Interview fixture\n---\nAsk one question and wait.\n")
    service.install(scope, created["asset"]["id"], created["version"]["id"], expected_generation=0)
    service.store.replace_bindings(scope, "default_assistant", [created["asset"]["id"]])

    import json as _json
    from core.agent.model_streaming import NativeModelResponse, NativeStreamDelta, NativeToolCall, NativeToolCallDelta, TokenUsage

    class RepeatingModel:
        def __init__(self):
            self.model_id = "scripted-task-boundary"
            self.calls = 0
            self.reply: Any = ""
            self.script: Any = None

        def _next_response(self, messages):
            self.calls += 1
            if callable(self.script):
                spec = self.script(self.calls, messages)
            elif isinstance(self.reply, NativeModelResponse):
                spec = self.reply
            elif callable(self.reply):
                spec = self.reply(self.calls, messages)
            else:
                spec = NativeModelResponse(
                    content=str(self.reply),
                    token_usage=TokenUsage(input_tokens=1, output_tokens=1),
                )
            return spec

        def generate_native(self, messages, **kwargs):
            return self._next_response(messages)

        def generate_native_stream(self, messages, **kwargs):
            resp = self._next_response(messages)
            if resp.reasoning:
                yield NativeStreamDelta(reasoning=resp.reasoning)
            if resp.tool_calls:
                yield NativeStreamDelta(
                    tool_calls=[
                        NativeToolCallDelta(index=i, id=tc.id, name=tc.name, arguments=tc.arguments)
                        for i, tc in enumerate(resp.tool_calls)
                    ],
                    token_usage=resp.token_usage,
                )
            else:
                yield NativeStreamDelta(content=resp.content, token_usage=resp.token_usage)

    model = RepeatingModel()
    model._python_call = lambda code, call_id="c1": NativeModelResponse(
        tool_calls=[NativeToolCall(id=call_id, name="run_python", arguments=_json.dumps({"code": code}))],
        token_usage=TokenUsage(input_tokens=1, output_tokens=1),
    )
    model.command = resolve_command(manager, "default_assistant", "/grilling 继续第二轮访谈")
    monkeypatch.setattr(engine, "create_model", lambda _: model)
    monkeypatch.setattr(engine, "get_effective_llm_config", lambda _: SimpleNamespace(
        model_name=model.model_id, provider="openai", max_steps=30))
    monkeypatch.setattr(engine, "assemble_system_prompt", lambda *args, **kwargs: "Synthetic prompt")
    monkeypatch.setattr(memory_manager, "build_hierarchical_context", lambda **kwargs: SimpleNamespace(task_prompt=kwargs["user_message"]))
    monkeypatch.setattr(memory_manager, "on_turn_completed", lambda **kwargs: None)
    return engine, manager, model


def test_orphan_interview_continuation_never_runs_old_cloud_task(runtime):
    engine, manager, model = runtime
    manager.append_history("default_assistant", "user", "检查昨天的直播流情况")
    manager.append_history("default_assistant", "assistant", "昨日直播流巡检报告")
    events = list(engine.run_agent_stream(
        "default_assistant", "/grilling 根据我刚才的补答继续第二轮访谈",
        command=model.command,
    ))
    assert model.calls == 0, "Missing interview context must be handled before inference or cloud tools"
    result = manager.get_history("default_assistant")[-1]
    assert "原访谈" in result["content"] and "切回" in result["content"]
    assert result["metadata"]["execution_guard"]["reason"] == "missing_interview_context"
    assert not any(event["event"] == "code_start" for event in events)
    done = next(event["data"] for event in events if event["event"] == "done")
    assert done["message_id"] == result["id"]


@pytest.mark.parametrize("mode", [
    "unchanged_python",
    "python_name_error",
    "invalid_tool_args",
])
def test_unchanged_actions_and_errors_stop_before_max_steps(runtime, mode):
    from core.agent.model_streaming import NativeModelResponse, NativeToolCall, TokenUsage

    engine, manager, model = runtime
    if mode == "unchanged_python":
        model.reply = model._python_call('print("unchanged unrelated cloud state")')
    elif mode == "python_name_error":
        model.reply = model._python_call('print(undefined_value)')
    else:
        model.reply = NativeModelResponse(
            tool_calls=[NativeToolCall(id="bad", name="run_python", arguments="{bad json")],
            token_usage=TokenUsage(input_tokens=1, output_tokens=1),
        )
    events = list(engine.run_agent_stream("default_assistant", "查询一次当前状态"))
    assert model.calls == 3, "Three identical outcomes must stop without another model fallback"
    result = manager.get_history("default_assistant")[-1]
    assert "重复" in result["content"] and "停止" in result["content"]
    assert result["metadata"]["execution_guard"]["reason"] == "repeated_action"
    assert "直接回复继续操作" not in result["content"]
    assert next(event["data"] for event in events if event["event"] == "done")["status"] == "guard_stopped"


def test_same_code_with_changing_observations_can_complete(runtime):
    from core.agent.model_streaming import NativeModelResponse, TokenUsage

    engine, manager, model = runtime
    engine._remember_sandbox(engine._sandbox_key("default_assistant"), {"counter": 0})
    def script(call_num, _messages):
        if call_num < 5:
            return model._python_call("counter = counter + 1\nprint(counter)", call_id=f"c{call_num}")
        return NativeModelResponse(content="完成五步", token_usage=TokenUsage(input_tokens=1, output_tokens=1))

    model.script = script
    list(engine.run_agent_stream("default_assistant", "执行五步计数"))
    assert model.calls == 5
    assert manager.get_history("default_assistant")[-1]["content"] == "完成五步"


def test_repeated_interview_validation_failure_also_stops(runtime):
    engine, manager, model = runtime
    model.reply = "❓ **Q1** 下一步怎么做？"
    list(engine.run_agent_stream(
        "default_assistant", "/grilling 评审会议直播方案", command=model.command,
        question_requester=lambda _: {"status": "unavailable"},
    ))
    assert model.calls == 3
    result = manager.get_history("default_assistant")[-1]
    assert result["metadata"]["execution_guard"]["reason"] == "repeated_action"
    assert "❓" not in result["content"]


@pytest.mark.parametrize(("message", "history", "attachments", "missing"), [
    ("/grilling 根据我刚才的补答继续第二轮访谈", [], False, True),
    ("/grilling 继续访谈", [], False, True),
    ("/grilling 评审如何继续开展用户访谈", [], False, False),
    ("/grilling 继续第二轮访谈，主题：会议直播，补答：采用 CSS", [], False, False),
    ("/grilling 继续第二轮访谈", [], True, False),
    ("/grilling 继续第二轮访谈", [{"role": "assistant", "metadata": {
        "command": {"kind": "skill", "name": "grilling"},
        "interactions": [{"kind": "question", "questions": [{"question": "直播如何承载？"}]}],
    }}], False, False),
    ("/grilling 根据我刚才的补答继续第二轮访谈", [{"role": "assistant", "metadata": {
        "command": {"kind": "skill", "name": "grilling"}, "interactions": [],
    }, "content": "访谈尚未完成：本次未能将下一批问题提交为选项卡片。"}], False, True),
    ("/grilling 继续第二轮访谈", [{"role": "assistant", "metadata": {
        "command": {"kind": "skill", "name": "grilling"},
        "execution_guard": {"reason": "missing_interview_context"},
    }}], False, True),
    ("/grilling 继续第二轮访谈", [
        {"role": "assistant", "metadata": {"command": {"kind": "skill", "name": "grilling"}}},
        {"role": "assistant", "content": "后来执行了另一项云巡检任务"},
    ], False, True),
])
def test_interview_context_is_current_and_allows_explicit_replacement(message, history, attachments, missing):
    from core.agent.questions import missing_interview_context

    assert missing_interview_context(message, {"kind": "skill", "name": "grilling"}, history,
                                     has_attachments=attachments) is missing


@pytest.mark.parametrize(("message", "command", "attachments"), [
    ("/grilling 继续第二轮访谈，背景：会议直播承载十万人", None, False),
    ("/grilling 继续第二轮访谈", None, True),
    ("/grilling 评审如何继续开展用户访谈", None, False),
    ("/grilling/notes 根据刚才补答继续第二轮访谈", None, False),
    ("/grilling.md 根据刚才补答继续第二轮访谈", None, False),
    ("/grilling-backup 根据刚才补答继续第二轮访谈", None, False),
    ("/tmp/grilling 根据刚才补答继续第二轮访谈", None, False),
    ("/unknown 根据刚才补答继续第二轮访谈", None, False),
    ("根据刚才补答继续第二轮访谈", None, False),
    ("/grilling 根据刚才补答继续第二轮访谈", {"kind": "skill", "name": "review"}, False),
    ("/grilling 根据刚才补答继续第二轮访谈", {"kind": "mcp_prompt", "name": "grilling"}, False),
])
def test_unbound_continuation_guard_preserves_new_tasks_paths_and_other_commands(message, command, attachments):
    from core.agent.questions import missing_interview_context

    assert not missing_interview_context(message, command, [], has_attachments=attachments)


def test_repetition_fingerprint_ignores_comments_but_not_changed_results():
    from core.agent.execution_guard import RepeatedActionGuard

    guard = RepeatedActionGuard()
    for index in range(3):
        step = SimpleNamespace(code_action=f"# rewrite {index}\nprint(1)", observations="same", error=None)
        assert guard.observe(step) is (index == 2)
    guard = RepeatedActionGuard()
    for index in range(6):
        step = SimpleNamespace(code_action="print(counter)", observations=str(index), error=None)
        assert not guard.observe(step)


def test_guard_stop_completes_run_manager_and_persists_reason(runtime):
    import time
    from core.agent.run_manager import AgentRunManager

    engine, manager, model = runtime
    runs = AgentRunManager()
    run = runs.start_run("default_assistant", "/grilling 根据我刚才的补答继续第二轮访谈",
                         engine, manager, command=model.command)
    try:
        deadline = time.monotonic() + 10
        while run.status == "running" and time.monotonic() < deadline:
            time.sleep(0.01)
        assert run.status == "done", run.error
        assert model.calls == 0
        assert run.to_dict()["code_blocks"] == []
        assert manager.get_history("default_assistant")[-1]["metadata"]["execution_guard"]["reason"] == "missing_interview_context"
    finally:
        if run.status == "running":
            run.request_stop()


def test_worker_closes_stream_before_restoring_identity():
    from core.agent.run_manager import AgentRun, AgentRunManager
    from core.runtime_context import AuthScope, runtime_auth_scope, runtime_agent_invocation

    closed = []

    class Engine:
        def run_agent_stream(self, *args, **kwargs):
            try:
                yield {"event": "done", "data": {"status": "success"}}
            finally:
                closed.append((runtime_auth_scope.get(), runtime_agent_invocation.get()))

    run = AgentRun("cleanup-run", "sample-bot", "task", user_id="alice", issuer="issuer", tenant_id="tenant")
    AgentRunManager()._execute_run_worker(run, Engine(), object())
    assert closed == [(AuthScope("issuer", "tenant", "alice"), ("cleanup-run", "sample-bot"))]


def test_real_agent_cannot_reask_after_question_timeout(runtime, monkeypatch):
    import threading
    import core.agent.questions as questions
    from core.agent.run_manager import AgentRunManager

    from core.agent.model_streaming import NativeModelResponse, TokenUsage

    engine, manager, model = runtime
    monkeypatch.setattr(questions, "DEFAULT_QUESTION_TIMEOUT_SECONDS", 0.001)
    model.script = lambda call_num, messages: (
        model._python_call(
            'first = ask_user(questions=[{"question": "选择哪个环境？", "options": ["测试", "预发"]}])\n'
            'second = ask_user(questions=[{"question": "选择哪个报告？", "options": ["日报", "周报"]}])\n'
            'print(first["status"] + "/" + second["status"])'
        )
        if call_num == 1
        else NativeModelResponse(content=messages[-1]["content"], token_usage=TokenUsage(input_tokens=1, output_tokens=1))
    )
    finished = threading.Event()
    original_stream = engine.run_agent_stream

    def stream(*args, **kwargs):
        try:
            yield from original_stream(*args, **kwargs)
        finally:
            finished.set()

    monkeypatch.setattr(engine, "run_agent_stream", stream)
    runs = AgentRunManager()
    run = runs.start_run("default_assistant", "先问环境再问报告", engine, manager)
    try:
        assert finished.wait(10), run.to_dict()
        snapshot = run.to_dict()
        assert snapshot["status"] == "done", snapshot
        assert snapshot["content"] == "timeout/unavailable"
        assert len([event for event in run.events if event["event"] == "question_required"]) == 1
        saved = manager.get_history("default_assistant")[-1]
        assert saved["metadata"]["interactions"][0]["status"] == "timeout"
        assert len(saved["metadata"]["interactions"]) == 1
        assert snapshot["message_id"] == saved["id"]
    finally:
        run.request_stop()
        assert finished.wait(5)


@pytest.mark.parametrize("boundary", ["executor_entry", "capability_dispatch"])
@pytest.mark.parametrize("stop", [True, False], ids=["cancelled", "normal"])
def test_stop_blocks_cloud_calls_at_execution_boundaries(runtime, monkeypatch, boundary, stop):
    import threading
    import core.agent.executor_runtime as module
    from core.agent.run_manager import AgentRunManager

    engine, manager, model = runtime
    calls = []

    def invoke(*args, **kwargs):
        calls.append((args, kwargs))
        return {"ActionStatus": "OK"}

    from core.agent.model_streaming import NativeModelResponse, TokenUsage

    engine.cloud_client = SimpleNamespace(invoke_api=invoke, tc3_client=SimpleNamespace(invoke=invoke))
    model.script = lambda call_num, _msgs: (
        model._python_call('cloud_call("live_DescribeLiveStreamOnlineList", {})')
        if call_num == 1
        else NativeModelResponse(content="查询完成", token_usage=TokenUsage(input_tokens=1, output_tokens=1))
    )
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    method = "__call__" if boundary == "executor_entry" else "_dispatch_child_tool_request"
    original_call = getattr(module.KillablePythonExecutor, method)

    def pause(self, *args, **kwargs):
        entered.set()
        assert release.wait(5)
        return original_call(self, *args, **kwargs)

    monkeypatch.setattr(module.KillablePythonExecutor, method, pause)
    original_stream = engine.run_agent_stream

    def stream(*args, **kwargs):
        try:
            yield from original_stream(*args, **kwargs)
        finally:
            finished.set()

    monkeypatch.setattr(engine, "run_agent_stream", stream)
    runs = AgentRunManager()
    run = runs.start_run("default_assistant", "查询一次直播状态", engine, manager)
    try:
        assert entered.wait(5), run.to_dict()
        if stop:
            assert runs.stop_run("default_assistant")
        release.set()
        assert finished.wait(10), run.to_dict()
        snapshot = run.to_dict()
        assert len(calls) == (0 if stop else 1), "A capability started after stop was acknowledged"
        assert snapshot["status"] == ("stopped" if stop else "done"), snapshot
        if stop:
            assert not any(item["role"] == "assistant" for item in manager.get_history("default_assistant"))
        else:
            assert snapshot["message_id"] == manager.get_history("default_assistant")[-1]["id"]
    finally:
        release.set()
        run.request_stop()
        assert finished.wait(5)


def test_stop_during_worker_restart_cannot_publish_a_live_worker(runtime, monkeypatch):
    import multiprocessing.process
    import threading
    import core.agent.executor_runtime as module
    from core.agent.run_manager import AgentRunManager

    engine, manager, model = runtime
    calls = []
    from core.agent.model_streaming import NativeModelResponse, TokenUsage

    engine.cloud_client = SimpleNamespace(invoke_api=lambda *args, **kwargs: calls.append(args))
    model.script = lambda call_num, _msgs: (
        model._python_call('cloud_call("live_DescribeLiveStreamOnlineList", {})')
        if call_num == 1
        else NativeModelResponse(content="完成", token_usage=TokenUsage(input_tokens=1, output_tokens=1))
    )
    restarting, starting, release = threading.Event(), threading.Event(), threading.Event()
    cancelling, finished = threading.Event(), threading.Event()
    processes = []
    original_start = multiprocessing.process.BaseProcess.start

    def pause_start(process):
        original_start(process)
        processes.append(process)
        if restarting.is_set():
            starting.set()
            assert release.wait(5)

    monkeypatch.setattr(multiprocessing.process.BaseProcess, "start", pause_start)
    original_call = module.KillablePythonExecutor.__call__

    def restart_then_execute(self, code):
        # A normal step timeout/lifetime expiry requires a fresh worker. Pause
        # the real OS process start before the executor publishes its handle.
        self._terminate_process()
        restarting.set()
        return original_call(self, code)

    monkeypatch.setattr(module.KillablePythonExecutor, "__call__", restart_then_execute)
    original_terminate = module.KillablePythonExecutor.terminate

    def observe_cancel(self):
        cancelling.set()
        original_terminate(self)

    monkeypatch.setattr(module.KillablePythonExecutor, "terminate", observe_cancel)
    original_stream = engine.run_agent_stream

    def stream(*args, **kwargs):
        try:
            yield from original_stream(*args, **kwargs)
        finally:
            finished.set()

    monkeypatch.setattr(engine, "run_agent_stream", stream)
    runs = AgentRunManager()
    run = runs.start_run("default_assistant", "查询一次直播状态", engine, manager)
    result = {}
    stopper = threading.Thread(target=lambda: result.update(stopped=runs.stop_run("default_assistant")), daemon=True)
    try:
        assert starting.wait(5), run.to_dict()
        stopper.start()
        assert cancelling.wait(3)
        release.set()
        stopper.join(timeout=5)
        assert not stopper.is_alive() and result == {"stopped": True}
        assert finished.wait(10), run.to_dict()
        assert calls == []
        assert all(not process.is_alive() for process in processes)
        assert run.to_dict()["status"] == "stopped"
    finally:
        release.set()
        run.request_stop()
        if stopper.ident is not None:
            stopper.join(timeout=5)
        assert finished.wait(5)


def test_stop_interrupts_running_python_before_its_next_cloud_call(runtime, monkeypatch):
    import threading
    import core.agent.executor_runtime as module
    from core.agent.run_manager import AgentRunManager

    engine, manager, model = runtime
    entered, finished = threading.Event(), threading.Event()
    calls = []
    engine.cloud_client = SimpleNamespace(invoke_api=lambda *args, **kwargs: calls.append(args))
    create_executor = module._create_code_executor

    def executor(*args, **kwargs):
        value = create_executor(*args, **kwargs)
        value.additional_functions["execution_entered"] = entered.set
        return value

    from core.agent.model_streaming import NativeModelResponse, TokenUsage

    monkeypatch.setattr(module, "_create_code_executor", executor)
    model.script = lambda call_num, _msgs: (
        model._python_call('execution_entered()\nimport time\ntime.sleep(30)\ncloud_call("live_DescribeLiveStreamOnlineList", {})')
        if call_num == 1
        else NativeModelResponse(content="完成", token_usage=TokenUsage(input_tokens=1, output_tokens=1))
    )
    original_stream = engine.run_agent_stream

    def stream(*args, **kwargs):
        try:
            yield from original_stream(*args, **kwargs)
        finally:
            finished.set()

    monkeypatch.setattr(engine, "run_agent_stream", stream)
    runs = AgentRunManager()
    run = runs.start_run("default_assistant", "查询一次直播状态", engine, manager)
    try:
        assert entered.wait(5), run.to_dict()
        assert runs.stop_run("default_assistant")
        assert finished.wait(5), run.to_dict()
        assert calls == []
        assert run.to_dict()["status"] == "stopped"
    finally:
        run.request_stop()
        assert finished.wait(5)


def test_stop_between_worker_stop_check_and_dispatch_keeps_terminal_snapshot(runtime, monkeypatch):
    import threading
    from core.agent.run_manager import AgentRun, AgentRunManager

    engine, manager, model = runtime
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    calls = []
    from core.agent.model_streaming import NativeModelResponse, TokenUsage

    engine.cloud_client = SimpleNamespace(invoke_api=lambda *args, **kwargs: calls.append(args))
    model.script = lambda call_num, _msgs: (
        model._python_call('cloud_call("live_DescribeLiveStreamOnlineList", {})')
        if call_num == 1
        else NativeModelResponse(content="完成", token_usage=TokenUsage(input_tokens=1, output_tokens=1))
    )
    dispatch = AgentRun.dispatch_event

    def pause_dispatch(run, name, data):
        if name == "code_start":
            entered.set()
            assert release.wait(5)
        dispatch(run, name, data)

    monkeypatch.setattr(AgentRun, "dispatch_event", pause_dispatch)
    original_stream = engine.run_agent_stream

    def stream(*args, **kwargs):
        try:
            yield from original_stream(*args, **kwargs)
        finally:
            finished.set()

    monkeypatch.setattr(engine, "run_agent_stream", stream)
    runs = AgentRunManager()
    run = runs.start_run("default_assistant", "查询一次直播状态", engine, manager)
    try:
        assert entered.wait(5), run.to_dict()
        assert runs.stop_run("default_assistant")
        release.set()
        assert finished.wait(5), run.to_dict()
        snapshot = run.to_dict()
        assert (snapshot["status"], snapshot["stream_status"]) == ("stopped", "done")
        assert not any(block["status"] == "running" for block in snapshot["code_blocks"])
        assert run.events[-1]["event"] == "done"
        assert calls == []
    finally:
        release.set()
        run.request_stop()
        assert finished.wait(5)


@pytest.mark.parametrize("command", [None, {"kind": "skill", "name": "grilling"}])
def test_continuation_accepts_real_question_context_without_a_slash_command(command):
    from core.agent.questions import missing_interview_context

    history = [{"role": "assistant", "metadata": {"interactions": [{
        "kind": "question", "questions": [{"question": "直播如何承载？"}], "status": "answered",
    }]}}]
    assert not missing_interview_context("/grilling 根据刚才回答继续第二轮访谈",
                                         command, history)


@pytest.mark.parametrize("status", ["error", "success", None])
def test_execution_status_survives_live_snapshot_and_completion(status):
    from core.agent.run_manager import AgentRun

    run = AgentRun("status-run", "sample-bot", "task")
    run.dispatch_event("code_start", {"step": 1, "code": "print(unknown)"})
    result = {"step": 1, "output": "execution output"}
    if status is not None:
        result["status"] = status
    run.dispatch_event("execution_result", result)
    for event in [None, "answer_start", "done"]:
        if event:
            run.dispatch_event(event, {})
        snapshot = run.to_dict()
        assert snapshot["execution_logs"][0]["status"] == (status or "success")
        assert snapshot["code_blocks"][0]["status"] == (status or "success")


def test_completed_snapshot_keeps_resolved_questions_and_persisted_message_reference():
    from core.agent.run_manager import AgentRun
    from core.agent.questions import normalize_questions

    run = AgentRun("snapshot-run", "sample-bot", "task")
    questions = normalize_questions([{"question": "采用哪种直播方式？", "options": ["CSS", "图文"]}])
    run.dispatch_event("question_required", {"run_id": run.run_id, "question_id": "first-question", "questions": questions})
    run.dispatch_event("question_resolved", {"question_id": "first-question", "status": "timeout", "answers": []})
    run.dispatch_event("message", {"content": "待确认草案"})
    run.dispatch_event("done", {"message_id": "persisted-answer", "status": "success"})
    snapshot = run.to_dict()
    assert snapshot.get("message_id") == "persisted-answer"
    assert snapshot.get("interactions") == [{"kind": "question", "question_id": "first-question",
                                           "questions": questions, "status": "timeout", "answers": [], "text": None}]


def test_stopped_snapshot_does_not_describe_unfinished_code_as_success():
    from core.agent.run_manager import AgentRun

    run = AgentRun("stopped-run", "sample-bot", "task")
    run.dispatch_event("code_start", {"step": 1, "code": "do_work()"})
    run.request_stop()
    assert run.to_dict()["code_blocks"][0]["status"] == "error"


def test_snapshot_recovers_actual_question_timeout_and_is_independent_of_client_mutations():
    from core.agent.run_manager import AgentRun
    from core.agent.questions import normalize_questions

    run = AgentRun("timeout-run", "sample-bot", "task")
    questions = normalize_questions([{"question": "采用哪种直播方式？", "options": ["CSS", "图文"]}])
    assert run.request_question({"question_id": "timeout-question", "questions": questions,
                                 "timeout_seconds": 0.001}) == {"status": "timeout"}
    snapshot = run.to_dict()
    assert snapshot["pending_question"] is None
    assert snapshot["interactions"][0]["status"] == "timeout"
    snapshot["interactions"][0]["questions"][0]["options"][0]["label"] = "Mutated client copy"
    assert run.to_dict()["interactions"][0]["questions"] == questions


@pytest.mark.parametrize(("event", "payload", "question_status"), [
    ("done", {"status": "stopped"}, "cancelled"),
    ("error", {"error": "Failed work"}, "closed"),
])
def test_terminal_snapshots_close_pending_questions_and_unfinished_code(event, payload, question_status):
    from core.agent.run_manager import AgentRun

    run = AgentRun("terminal-run", "sample-bot", "task")
    run.dispatch_event("question_required", {"question_id": "question", "questions": []})
    run.dispatch_event("code_start", {"step": 1, "code": "do_work()"})
    run.dispatch_event(event, payload)
    snapshot = run.to_dict()
    assert snapshot["interactions"][0]["status"] == question_status
    assert snapshot["code_blocks"][0]["status"] == "error"


@pytest.mark.asyncio
async def test_terminal_sse_sync_keeps_question_outcomes_and_persisted_message_id():
    import json
    from apis.agent_chat_routes import _stream_run_sse
    from core.agent.run_manager import AgentRun

    run = AgentRun("terminal-sse-run", "sample-bot", "task")
    run.dispatch_event("question_required", {"question_id": "question", "questions": []})
    run.dispatch_event("question_resolved", {"question_id": "question", "status": "timeout"})
    run.dispatch_event("done", {"message_id": "persisted-source"})
    response = _stream_run_sse(run)
    events = [event async for event in response.body_iterator]
    assert len(events) == 2
    for event in events:
        payload = json.loads(event.split("data: ", 1)[1])["run"]
        assert payload["message_id"] == "persisted-source"
        assert payload["interactions"][0]["status"] == "timeout"
