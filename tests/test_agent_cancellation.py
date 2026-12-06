"""Cancellation and approval races at real agent and capability boundaries."""

import asyncio
import threading
from types import SimpleNamespace

import pytest

from core.agent.run_manager import AgentRun, AgentRunSubscriber
from core.agent.tools import AskUserTool, CloudCallTool
from core.runtime_context import capability_cancellation


def _cloud_tool(run):
    calls = []

    def invoke(api, payload):
        calls.append((api, payload))
        return {"ActionStatus": "OK"}

    return CloudCallTool(
        approval_requester=run.request_approval,
        cloud_client=SimpleNamespace(invoke_api=invoke),
    ), calls


def _expire_before_relocking(monkeypatch, run, at_timeout):
    """Schedule a real decision after wait expires but before run-lock cleanup."""
    import core.agent.run_manager as module

    class ExpiringEvent(threading.Event):
        def wait(self, timeout=None):
            if self is run._approval_event:
                at_timeout()
                return False
            return super().wait(timeout)

    monkeypatch.setattr(module.threading, "Event", ExpiringEvent)


@pytest.mark.parametrize("decision", ["approve", "reject"])
def test_accepted_approval_wins_wait_timeout_boundary(monkeypatch, decision):
    run = AgentRun("approval-boundary", "bot", "task")
    tool, calls = _cloud_tool(run)
    accepted = []

    def answer():
        pending = run.to_dict()["pending_approval"]
        accepted.append(run.resolve_approval(pending["approval_id"], decision))

    _expire_before_relocking(monkeypatch, run, answer)
    result = tool.forward("DropLiveStream", {"StreamName": "synthetic-stream"})
    assert accepted == [True]
    assert run.events[-1]["data"]["decision"] == decision
    assert result["ActionStatus"] == ("OK" if decision == "approve" else "CANCELLED")
    assert len(calls) == (1 if decision == "approve" else 0)
    assert run.to_dict()["pending_approval"] is None


def test_stop_wins_accepted_approval_at_wait_timeout_boundary(monkeypatch):
    run = AgentRun("approval-stop-boundary", "bot", "task")
    tool, calls = _cloud_tool(run)

    def stop_after_answer():
        pending = run.to_dict()["pending_approval"]
        assert run.resolve_approval(pending["approval_id"], "approve")
        run.request_stop()

    _expire_before_relocking(monkeypatch, run, stop_after_answer)
    with capability_cancellation(lambda: run.is_stopped):
        result = tool.forward("DropLiveStream", {"StreamName": "synthetic-stream"})
    assert result["ActionStatus"] == "CANCELLED" and calls == []
    assert run.events[-1]["data"]["decision"] == "rejected"
    snapshot = run.to_dict()
    assert (snapshot["status"], snapshot["stream_status"]) == ("stopped", "done")


def test_stopped_run_refuses_approval_before_wait_or_display(monkeypatch):
    run = AgentRun("late-approval", "bot", "task")
    run.request_stop()
    tool, calls = _cloud_tool(run)

    def must_not_wait():
        pytest.fail("A stopped run entered a new approval wait")

    _expire_before_relocking(monkeypatch, run, must_not_wait)
    result = tool.forward("DropLiveStream", {"StreamName": "synthetic-stream"})
    assert result["ActionStatus"] == "CANCELLED" and calls == []
    assert [event["event"] for event in run.events] == ["done"]
    snapshot = run.to_dict()
    assert snapshot["pending_approval"] is None and snapshot["stream_status"] == "done"


def test_stop_wakes_pending_approval_without_reviving_snapshot(monkeypatch):
    run = AgentRun("waiting-approval", "bot", "task")
    tool, calls = _cloud_tool(run)
    waiting = threading.Event()
    dispatch = run.dispatch_event

    def observe_wait(name, data):
        dispatch(name, data)
        if name == "approval_required":
            waiting.set()

    monkeypatch.setattr(run, "dispatch_event", observe_wait)
    result = {}

    def call():
        with capability_cancellation(lambda: run.is_stopped):
            result["value"] = tool.forward("DropLiveStream", {"StreamName": "synthetic-stream"})

    worker = threading.Thread(target=call, daemon=True)
    worker.start()
    try:
        assert waiting.wait(3)
        run.request_stop()
        worker.join(timeout=3)
        assert not worker.is_alive()
        assert result["value"]["ActionStatus"] == "CANCELLED" and calls == []
        snapshot = run.to_dict()
        assert (snapshot["status"], snapshot["stream_status"]) == ("stopped", "done")
        assert snapshot["pending_approval"] is None
    finally:
        run.request_stop()
        worker.join(timeout=3)


@pytest.mark.parametrize("interaction", ["question", "approval"])
def test_stop_before_required_dispatch_never_publishes_a_late_pending_card(monkeypatch, interaction):
    run = AgentRun("required-dispatch-gap", "bot", "task")
    cloud_tool, calls = _cloud_tool(run)
    question_tool = AskUserTool(question_requester=run.request_question)
    required_entered = threading.Event()
    release_required = threading.Event()
    resolved_entered = threading.Event()
    release_resolved = threading.Event()
    dispatch = run.dispatch_event
    result = {}
    loop = asyncio.new_event_loop()
    queue = asyncio.Queue()
    subscriber, _ = run.register_subscriber(queue, loop)

    def gated_dispatch(name, data):
        if name == f"{interaction}_required":
            required_entered.set()
            assert release_required.wait(3)
        elif name == f"{interaction}_resolved":
            resolved_entered.set()
            assert release_resolved.wait(3)
        dispatch(name, data)

    monkeypatch.setattr(run, "dispatch_event", gated_dispatch)

    def invoke():
        with capability_cancellation(lambda: run.is_stopped):
            if interaction == "approval":
                result["value"] = cloud_tool.forward("DropLiveStream", {"StreamName": "synthetic-stream"})
            else:
                result["value"] = question_tool.forward({
                    "question": "采用哪种直播方式？", "options": ["CSS", "图文"],
                })

    worker = threading.Thread(target=invoke, daemon=True)
    worker.start()
    try:
        assert required_entered.wait(3)
        assert run.to_dict()[f"pending_{interaction}"] is not None
        run.request_stop()
        release_required.set()
        assert resolved_entered.wait(3)
        # Reconnect before the waiter can send its final resolved cleanup.
        reconnect, snapshot = run.register_subscriber(asyncio.Queue(), loop)
        run.unregister_subscriber(reconnect)
        loop.run_until_complete(asyncio.sleep(0))
        events = []
        while not queue.empty():
            events.append(queue.get_nowait()["event"])
        assert (snapshot["status"], snapshot["stream_status"]) == ("stopped", "done")
        assert snapshot["pending_question"] is None and snapshot["pending_approval"] is None
        assert not any(item["status"] == "pending" for item in snapshot["interactions"])
        assert events == ["done"]
        assert [event["event"] for event in run.events] == ["done"]
        release_resolved.set()
        worker.join(timeout=3)
        assert not worker.is_alive()
        assert calls == []
        if interaction == "approval":
            assert result["value"]["ActionStatus"] == "CANCELLED"
        else:
            assert result["value"]["status"] == "cancelled"
        assert [event["event"] for event in run.events] == ["done", f"{interaction}_resolved"]
        assert run.to_dict()["stream_status"] == "done"
    finally:
        release_required.set()
        release_resolved.set()
        run.request_stop()
        worker.join(timeout=3)
        run.unregister_subscriber(subscriber)
        loop.close()


def test_stop_closes_reconnect_snapshot_before_waiting_for_executor_teardown(monkeypatch):
    run = AgentRun("slow-executor-stop", "bot", "task")
    tool = AskUserTool(question_requester=run.request_question)
    required = threading.Event()
    terminating = threading.Event()
    release_terminator = threading.Event()
    release_resolved = threading.Event()
    dispatch = run.dispatch_event
    loop = asyncio.new_event_loop()

    def gated_dispatch(name, data):
        if name == "question_resolved":
            assert release_resolved.wait(3)
        dispatch(name, data)
        if name == "question_required":
            required.set()

    def slow_terminator():
        terminating.set()
        assert release_terminator.wait(3)

    monkeypatch.setattr(run, "dispatch_event", gated_dispatch)
    run.set_execution_terminator(slow_terminator)
    run.dispatch_event("code_start", {"step": 1, "code": "answer = ask_user(...)"})
    worker = threading.Thread(target=lambda: tool.forward({
        "question": "采用哪种直播方式？", "options": ["CSS", "图文"],
    }), daemon=True)
    stopper = threading.Thread(target=run.request_stop, daemon=True)
    worker.start()
    try:
        assert required.wait(3)
        stopper.start()
        assert terminating.wait(3)
        subscriber, snapshot = run.register_subscriber(asyncio.Queue(), loop)
        run.unregister_subscriber(subscriber)
        assert (snapshot["status"], snapshot["stream_status"]) == ("stopped", "done")
        assert snapshot["pending_question"] is None and snapshot["pending_approval"] is None
        assert snapshot["interactions"][0]["status"] == "cancelled"
        assert snapshot["code_blocks"][0]["status"] == "error"
    finally:
        release_resolved.set()
        release_terminator.set()
        if stopper.ident is not None:
            stopper.join(timeout=3)
        run.request_stop()
        worker.join(timeout=3)
        loop.close()
    assert not worker.is_alive() and not stopper.is_alive()


def test_subscriber_receives_required_before_a_concurrent_stop(monkeypatch):
    run = AgentRun("subscriber-order", "bot", "task")
    tool = AskUserTool(question_requester=run.request_question)
    publishing = threading.Event()
    release_publish = threading.Event()
    stop_entered = threading.Event()
    stop_finished = threading.Event()
    loop = asyncio.new_event_loop()
    queue = asyncio.Queue()
    subscriber, _ = run.register_subscriber(queue, loop)
    publish = AgentRunSubscriber.put_event

    def gated_publish(sub, name, data):
        if sub is subscriber and name == "question_required":
            publishing.set()
            assert release_publish.wait(3)
        publish(sub, name, data)

    monkeypatch.setattr(AgentRunSubscriber, "put_event", gated_publish)

    def stop():
        stop_entered.set()
        run.request_stop()
        stop_finished.set()

    worker = threading.Thread(target=lambda: tool.forward({
        "question": "采用哪种直播方式？", "options": ["CSS", "图文"],
    }), daemon=True)
    stopper = threading.Thread(target=stop, daemon=True)
    worker.start()
    try:
        assert publishing.wait(3)
        stopper.start()
        assert stop_entered.wait(3)
        # Give stop the delivery gap. With ordered publication it must wait
        # for the earlier required event; without it done overtakes the card.
        stop_finished.wait(0.5)
        release_publish.set()
        worker.join(timeout=3)
        stopper.join(timeout=3)
        assert not worker.is_alive() and not stopper.is_alive()
        loop.run_until_complete(asyncio.sleep(0))
        events = []
        while not queue.empty():
            name = queue.get_nowait()["event"]
            if name in {"question_required", "done"}:
                events.append(name)
        assert events == ["question_required", "done"]
        snapshot = run.to_dict()
        assert snapshot["stream_status"] == "done"
        assert snapshot["interactions"][0]["status"] == "cancelled"
    finally:
        release_publish.set()
        if stopper.ident is not None:
            stopper.join(timeout=3)
        run.request_stop()
        worker.join(timeout=3)
        run.unregister_subscriber(subscriber)
        loop.close()


def test_step_timeout_can_recover_but_explicit_cancellation_cannot():
    from core.agent.executor_runtime import KillablePythonExecutor
    from smolagents.local_python_executor import ExecutionTimeoutError

    executor = KillablePythonExecutor([], force_spawn=True, timeout_seconds=0.1)
    try:
        executor.send_tools({})
        with pytest.raises(ExecutionTimeoutError):
            executor("while True:\n    pass")
        assert "recovered" in executor('print("recovered")').logs
        executor.terminate()
        with pytest.raises(RuntimeError, match="已关闭|已取消"):
            executor('print("must not restart")')
    finally:
        executor.close()


def test_worker_rpc_keeps_parent_cancellation_when_cloud_tool_starts():
    from core.agent.executor_runtime import KillablePythonExecutor

    cancelled = threading.Event()
    calls = []
    tool = CloudCallTool(
        approval_requester=lambda _: "approve",
        cloud_client=SimpleNamespace(invoke_api=lambda *args: calls.append(args)),
    )

    def cancel_before_cloud_call():
        # This runs inside the real worker RPC cancellation context. The
        # inherited parent stop must remain visible to the final cloud tool.
        cancelled.set()
        return tool.forward("DropLiveStream", {"StreamName": "synthetic-stream"})

    executor = KillablePythonExecutor([], force_spawn=True, timeout_seconds=5)
    try:
        with capability_cancellation(cancelled.is_set):
            executor.send_tools({"cancel_before_cloud_call": cancel_before_cloud_call})
            result = executor('print(cancel_before_cloud_call()["ActionStatus"])')
        assert "CANCELLED" in result.logs
        assert calls == []
    finally:
        executor.close()
