"""Slow SSE readers recover authoritative state after bounded-queue overflow."""

import asyncio
import json

import pytest

from core.agent.run_manager import AgentRun


def test_paused_event_loop_does_not_accumulate_unbounded_delivery_callbacks(monkeypatch):
    run = AgentRun("paused-loop", "sample-bot", "task")
    loop = asyncio.new_event_loop()
    queue = asyncio.Queue(maxsize=2)
    subscriber, _ = run.register_subscriber(queue, loop)
    scheduled = []
    dispatch = loop.call_soon_threadsafe

    def schedule(callback, *args):
        scheduled.append(callback)
        return dispatch(callback, *args)

    monkeypatch.setattr(loop, "call_soon_threadsafe", schedule)
    try:
        # A stalled event loop cannot enforce the asyncio.Queue limit yet.
        # Exercise the producer side before any delivery callback can run.
        for _ in range(4096):
            run.dispatch_event("chunk", {"delta": "x"})
        run.dispatch_event("done", {"message_id": "paused-final"})
        assert len(scheduled) <= queue.maxsize, "The queue must also bound pending delivery callbacks"
        loop.run_until_complete(asyncio.sleep(0))
        assert queue.qsize() <= queue.maxsize
        assert subscriber.needs_sync
        snapshot = run.resync_subscriber(subscriber)
        assert snapshot["content"] == "x" * 4096
        assert snapshot["message_id"] == "paused-final"
        assert snapshot["status"] == "done"
        assert queue.empty()
    finally:
        run.unregister_subscriber(subscriber)
        loop.close()


@pytest.mark.asyncio
async def test_snapshot_before_pending_flush_discards_old_payloads_and_delivers_future_events():
    run = AgentRun("pending-flush", "sample-bot", "task")
    queue = asyncio.Queue(maxsize=2)
    subscriber, _ = run.register_subscriber(queue, asyncio.get_running_loop())
    try:
        for text in ["one ", "two ", "three "]:
            run.dispatch_event("chunk", {"delta": text})
        snapshot = run.resync_subscriber(subscriber)
        assert snapshot["content"] == "one two three "
        run.dispatch_event("chunk", {"delta": "four "})
        await asyncio.sleep(0)
        assert queue.get_nowait()["data"] == {"delta": "four "}
        assert queue.empty()
        assert not subscriber.needs_sync
    finally:
        run.unregister_subscriber(subscriber)


@pytest.mark.asyncio
async def test_a_stalled_subscriber_does_not_drop_a_healthy_subscribers_ordered_stream():
    run = AgentRun("two-readers", "sample-bot", "task")
    paused_loop = asyncio.new_event_loop()
    slow, _ = run.register_subscriber(asyncio.Queue(maxsize=2), paused_loop)
    queue = asyncio.Queue(maxsize=2)
    healthy, _ = run.register_subscriber(queue, asyncio.get_running_loop())
    received = []
    try:
        for index in range(200):
            text = str(index) + " "
            run.dispatch_event("chunk", {"delta": text})
            await asyncio.sleep(0)
            received.append(queue.get_nowait()["data"]["delta"])
        assert received == [str(index) + " " for index in range(200)]
        assert not healthy.needs_sync
        assert slow.needs_sync
        assert run.to_dict()["content"] == "".join(received)
    finally:
        run.unregister_subscriber(slow)
        run.unregister_subscriber(healthy)
        paused_loop.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal_is_dropped", [True, False])
async def test_overflowed_sse_reader_receives_final_snapshot_and_termination(monkeypatch, terminal_is_dropped):
    from apis import agent_chat_routes

    monkeypatch.setattr(agent_chat_routes, "MAX_EVENTS_PER_RUN", 2)
    run = AgentRun("overflow-run", "sample-bot", "task")
    stream = agent_chat_routes._stream_run_sse(run).body_iterator
    assert (await anext(stream)).startswith("event: sync\n")
    try:
        for text in ["first ", "second ", "third "]:
            run.dispatch_event("chunk", {"delta": text})
        await asyncio.sleep(0)  # The two-slot client queue now dropped a chunk.
        if not terminal_is_dropped:
            # A reader can free a queue slot immediately before the terminal
            # callback arrives, even though previous deltas were dropped.
            assert run.subscribers[0].queue.get_nowait()["event"] == "chunk"
        run.dispatch_event("done", {"message_id": "final-source", "status": "success"})
        await asyncio.sleep(0)
        async with asyncio.timeout(3):
            events = [event async for event in stream]
        assert any(event.startswith("event: done\n") for event in events), "Completion must survive overflow"
        snapshots = [json.loads(event.split("data: ", 1)[1])["run"] for event in events
                     if event.startswith("event: sync\n")]
        assert snapshots, "Dropped deltas must be replaced with an authoritative final snapshot"
        assert snapshots[-1]["content"] == "first second third "
        assert snapshots[-1]["message_id"] == "final-source"
        assert snapshots[-1]["status"] == "done"
    finally:
        await stream.aclose()
    assert run.subscribers == []


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["error", "stopped"])
async def test_overflow_recovers_terminal_question_and_execution_outcomes(monkeypatch, status):
    from apis import agent_chat_routes

    monkeypatch.setattr(agent_chat_routes, "MAX_EVENTS_PER_RUN", 2)
    run = AgentRun("terminal-overflow", "sample-bot", "task")
    stream = agent_chat_routes._stream_run_sse(run).body_iterator
    await anext(stream)
    try:
        run.dispatch_event("code_start", {"step": 1, "code": "synthetic_work()"})
        run.dispatch_event("question_required", {"question_id": "terminal-question", "questions": []})
        if status == "error":
            run.dispatch_event("error", {"error": "Synthetic failure"})
        else:
            run.request_stop()
        await asyncio.sleep(0)
        events = [event async for event in stream]
        snapshot = next(json.loads(event.split("data: ", 1)[1])["run"] for event in events
                        if event.startswith("event: sync\n"))
        assert snapshot["status"] == status
        assert snapshot["code_blocks"][0]["status"] == "error"
        assert snapshot["interactions"][0]["status"] == ("closed" if status == "error" else "cancelled")
        assert events[-1].startswith("event: error\n" if status == "error" else "event: done\n")
    finally:
        await stream.aclose()
    assert run.subscribers == []


@pytest.mark.asyncio
async def test_live_overflow_restores_a_real_waiting_question_and_accepts_its_answer(monkeypatch):
    from apis import agent_chat_routes
    import threading
    from core.agent.questions import normalize_questions

    monkeypatch.setattr(agent_chat_routes, "MAX_EVENTS_PER_RUN", 2)
    run = AgentRun("question-overflow", "sample-bot", "task")
    stream = agent_chat_routes._stream_run_sse(run).body_iterator
    await anext(stream)
    asked = threading.Event()
    dispatch = run.dispatch_event

    def publish(event, payload):
        dispatch(event, payload)
        if event == "question_required":
            asked.set()

    monkeypatch.setattr(run, "dispatch_event", publish)
    task = None
    try:
        for text in ["one ", "two ", "three "]:
            run.dispatch_event("chunk", {"delta": text})
        questions = normalize_questions([{"question": "Choose a stream", "options": ["CSS", "IM"]}])
        task = asyncio.create_task(asyncio.to_thread(run.request_question, {
            "question_id": "live-question", "questions": questions, "timeout_seconds": 5,
        }))
        assert await asyncio.to_thread(asked.wait, 2)
        event = await anext(stream)
        snapshot = json.loads(event.split("data: ", 1)[1])["run"]
        assert snapshot["pending_question"]["question_id"] == "live-question"
        assert snapshot["pending_question"]["questions"] == questions
        assert snapshot["interactions"][0]["status"] == "pending"
        assert run.resolve_question("live-question", "answer", answers=[{"question_id": "q1", "selected": ["CSS"]}])
        assert (await asyncio.wait_for(task, 2))["status"] == "answered"
        run.dispatch_event("done", {"message_id": "answered-source"})
        events = [event async for event in stream]
        assert any(event.startswith("event: done\n") for event in events)
        assert run.to_dict()["interactions"][0]["answers"][0]["selected"] == ["CSS"]
    finally:
        run.request_stop()
        if task is not None:
            await asyncio.wait_for(task, 2)
        await stream.aclose()
    assert run.subscribers == []


@pytest.mark.asyncio
async def test_running_overflow_resync_drops_already_scheduled_callbacks_then_continues(monkeypatch):
    from apis import agent_chat_routes

    monkeypatch.setattr(agent_chat_routes, "MAX_EVENTS_PER_RUN", 2)
    run = AgentRun("live-overflow", "sample-bot", "task")
    stream = agent_chat_routes._stream_run_sse(run).body_iterator
    await anext(stream)
    try:
        for text in ["one ", "two ", "three "]:
            run.dispatch_event("chunk", {"delta": text})
        await asyncio.sleep(0)
        # These callbacks have not entered the queue, but their state belongs
        # in the snapshot. They must not be replayed again as future deltas.
        run.dispatch_event("chunk", {"delta": "four "})
        sync = await anext(stream)
        assert sync.startswith("event: sync\n")
        assert json.loads(sync.split("data: ", 1)[1])["run"]["content"] == "one two three four "
        run.dispatch_event("chunk", {"delta": "five "})
        run.dispatch_event("done", {"message_id": "final-live", "status": "success"})
        events = [event async for event in stream]
        assert len(events) == 2
        assert json.loads(events[0].split("data: ", 1)[1])["delta"] == "five "
        assert events[1].startswith("event: done\n")
        assert run.to_dict()["content"] == "one two three four five "
    finally:
        await stream.aclose()
    assert run.subscribers == []
