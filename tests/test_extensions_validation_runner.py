import hashlib
import json
import multiprocessing
from pathlib import Path
import time

import pytest

pytestmark = pytest.mark.slow

from core.agent import tools
from core.extensions import validation_runner as runner


def case(name="synthetic", arguments=None, expected=None):
    return {"name": name, "arguments": {} if arguments is None else arguments, "expected": expected}


@pytest.fixture
def workers(monkeypatch):
    """Observe real spawn children and ensure every process handle is closed."""
    original_context = multiprocessing.get_context
    original_start = multiprocessing.process.BaseProcess.start
    created, owned, pids = [], [], []
    baseline = {child.pid for child in multiprocessing.active_children()}

    class ObservedContext:
        def __init__(self, context):
            self.context = context

        def Pipe(self, *args, **kwargs):
            return self.context.Pipe(*args, **kwargs)

        def Process(self, *args, **kwargs):
            process = self.context.Process(*args, **kwargs)
            created.append(process)
            if kwargs.get("target") is runner._validation_worker_entry:
                owned.append(process)
            return process

    def get_context(method):
        assert method == "spawn"
        return ObservedContext(original_context(method))

    def start(process):
        original_start(process)
        if process in created:
            pids.append(process.pid)

    monkeypatch.setattr(multiprocessing.process.BaseProcess, "start", start)
    monkeypatch.setattr(runner.multiprocessing, "get_context", get_context)
    yield created, pids
    assert {child.pid for child in multiprocessing.active_children()} <= baseline
    for process in owned:
        # contracts.validate_arguments owns its own validator processes, whose
        # lifecycle is already covered there; check our capability-free worker.
        with pytest.raises(ValueError, match="closed"):
            process.is_alive()


@pytest.mark.parametrize("cases", [
    None, {}, [], [case(str(i)) for i in range(6)], [case("")], [case(" " * 3)],
    [case("n" * 65)], [case("same"), case("same")], [case(arguments=[])],
    [{"name": "missing", "arguments": {}}], [{**case(), "unexpected": True}],
    [case(expected=float("nan"))], [case(expected=float("inf"))],
    [case(expected={1: "coerced-key"})], [case(expected=(1, 2))],
    [case(expected=b"binary")], [case(arguments={"value": float("inf")})],
    [case(expected="x" * (32 * 1024))],
    [case(str(i), expected="x" * 27000) for i in range(5)],
])
def test_validate_cases_rejects_invalid_batches(cases):
    with pytest.raises(ValueError, match="^invalid_validation_cases$"):
        runner.validate_cases(cases)


def test_validate_cases_snapshots_and_rejects_cycles():
    original = [case("n" * 64, {"value": [False, 1, 1.5, None]}, {"nested": {"ok": True}})]
    validated = runner.validate_cases(original)
    assert validated == original
    validated[0]["arguments"]["value"].append("separate")
    assert original[0]["arguments"]["value"] == [False, 1, 1.5, None]
    cycle = []
    cycle.append(cycle)
    with pytest.raises(ValueError, match="^invalid_validation_cases$"):
        runner.validate_cases([case(expected=cycle)])


def test_run_uses_separate_spawn_workers_and_reaps_them(workers):
    code = """counter = 0
def execute(value):
    global counter
    counter += 1
    return {"counter": counter, "value": value}
"""
    report = runner.run_validation(code, [case("one", {"value": 1}, {"value": 1, "counter": 1}),
                                          case("two", {"value": 2}, {"counter": 1, "value": 2})])
    assert report["status"] == "passed"
    assert len(set(workers[1])) == 2
    assert report["scope"] == "synthetic-only"
    assert all(item["error_code"] is None and item["duration_ms"] > 0 for item in report["cases"])
    assert all(len(item["actual_digest"]) == 64 for item in report["cases"])
    assert report["runtime"] == runner.runtime_fingerprint()


def test_async_and_legacy_description_are_supported(workers):
    report = runner.run_validation("async def execute(value):\n    return value + 1", [case(arguments={"value": 2}, expected=3)],
                                   schema={"value": "description only"})
    assert report["status"] == "passed"


def test_deep_finite_json_is_not_changed_by_the_rpc_transport(workers):
    expected = True
    for _ in range(40):
        expected = {"nested": [expected]}
    report = runner.run_validation("result = args['value']", [case(arguments={"value": expected}, expected=expected)])
    assert report["status"] == "passed"


def test_schema_validation_reports_invalid_arguments_without_details():
    report = runner.run_validation("def execute(value):\n    return value", [case("valid", {"value": 3}, 3),
                                                                          case("invalid", {"value": "SYNTHETIC-PRIVATE"}, 1)],
                                   schema={"type": "object", "properties": {"value": {"type": "integer"}}, "required": ["value"]},
                                   schema_format="json-schema-2020-12")
    assert [item["error_code"] for item in report["cases"]] == [None, "invalid_arguments"]
    assert "SYNTHETIC-PRIVATE" not in json.dumps(report)


def test_signature_errors_are_not_confused_with_errors_inside_the_function(workers):
    report = runner.run_validation("def execute(value):\n    return value + {}", [
        case("missing"), case("extra", {"value": 1, "extra": 2}), case("internal", {"value": 1}),
    ])
    assert [item["error_code"] for item in report["cases"]] == ["invalid_arguments", "invalid_arguments", "runtime_error"]


def test_json_equality_distinguishes_booleans_and_ignores_object_order(workers):
    report = runner.run_validation("result = args['value']", [
        case("bool-int", {"value": True}, 1),
        case("int-bool", {"value": 1}, True),
        case("nested", {"value": {"items": [False]}}, {"items": [0]}),
        case("number", {"value": 1.0}, 1),
        case("ordered", {"value": {"b": 2, "a": 1}}, {"a": 1, "b": 2}),
    ])
    assert [item["error_code"] for item in report["cases"]] == ["result_mismatch"] * 3 + [None, None]
    assert report["status"] == "failed"


def test_results_and_exception_messages_never_appear_in_reports_or_logs(capfd, workers):
    private = "SYNTHETIC-PRIVATE-PAYLOAD"
    report = runner.run_validation("print(args['value'])\nraise ValueError(args['value'])", [case(arguments={"value": private}, expected=private)])
    assert report["cases"][0]["error_code"] == "runtime_error"
    rendered = json.dumps(report)
    assert private not in rendered
    assert set(report["cases"][0]) == {"name", "status", "error_code", "duration_ms"}
    assert private not in "".join(capfd.readouterr())
    mismatch = runner.run_validation("result = args['value']", [case(arguments={"value": private}, expected="SYNTHETIC-EXPECTED")])
    assert mismatch["cases"][0]["error_code"] == "result_mismatch"
    assert mismatch["cases"][0]["actual_digest"] == hashlib.sha256(json.dumps(private).encode()).hexdigest()
    assert private not in json.dumps(mismatch)
    assert "SYNTHETIC-EXPECTED" not in json.dumps(mismatch)


def test_unsupported_outputs_are_checked_before_lossy_ipc_conversion(workers):
    code = """def execute(kind):
    if kind == 'tuple': return (1, 2)
    if kind == 'bytes': return b'binary'
    if kind == 'keys': return {1: 'value'}
    if kind == 'set': return {1, 2}
    return float('nan')
"""
    report = runner.run_validation(code, [case(kind, {"kind": kind}) for kind in ["tuple", "bytes", "keys", "set", "nan"]])
    assert [item["error_code"] for item in report["cases"]] == ["unsupported_result"] * 5
    assert all("actual_digest" not in item for item in report["cases"])


def test_oversized_and_cyclic_outputs_are_unsupported(workers):
    code = """def execute(kind):
    if kind == 'size': return 'x' * 40000
    value = []
    value.append(value)
    return value
"""
    report = runner.run_validation(code, [case(kind, {"kind": kind}) for kind in ["size", "cycle"]])
    assert [item["error_code"] for item in report["cases"]] == ["unsupported_result"] * 2


def test_no_host_file_or_cloud_capabilities_are_injected(tmp_path, workers):
    outside = tmp_path / "synthetic-host.txt"
    outside.write_text("SYNTHETIC-HOST-CONTENT")
    code = """def execute(kind, path):
    if kind == 'read': return open(path).read()
    if kind == 'write': return open(path, 'w').write('changed')
    if kind == 'rpc': return cloud_call('synthetic', {})
    if kind == 'client': return tim_client.call('synthetic', {})
    return search_apis('synthetic')
"""
    report = runner.run_validation(code, [case(kind, {"kind": kind, "path": str(outside)})
                                          for kind in ["read", "write", "rpc", "client", "search"]])
    assert [item["error_code"] for item in report["cases"]] == ["runtime_error"] * 5
    assert outside.read_text() == "SYNTHETIC-HOST-CONTENT"
    assert "SYNTHETIC-HOST-CONTENT" not in json.dumps(report)


@pytest.mark.parametrize("code", ["import socket\nresult = socket.socket()", "import os\nresult = os.environ", "result = ().__class__", "def broken(:"])
def test_ast_rejects_network_host_and_reflection_before_spawning(code, workers):
    report = runner.run_validation(code, [case()])
    assert report["cases"][0]["error_code"] == "invalid_code"
    assert workers[1] == []


@pytest.mark.parametrize("terminate_error", [False, True])
def test_timeout_terminates_worker_and_escalates_to_kill(monkeypatch, workers, terminate_error):
    monkeypatch.setattr(runner, "_CASE_TIMEOUT_SECONDS", 1.5)
    # Exercise the kill fallback with a real process, even on platforms where
    # ordinary SIGTERM would have ended it immediately.
    def failed_terminate(self):
        if terminate_error:
            raise OSError("synthetic terminate failure")

    monkeypatch.setattr(multiprocessing.process.BaseProcess, "terminate", failed_terminate)
    started = time.monotonic()
    report = runner.run_validation("import time\ntime.sleep(30)", [case()])
    assert report["cases"][0]["error_code"] == "timeout"
    assert len(workers[1]) == 1
    assert time.monotonic() - started < 5


def test_total_budget_marks_unstarted_cases_without_spawning_them(monkeypatch, workers):
    monkeypatch.setattr(runner, "_TOTAL_TIMEOUT_SECONDS", 0.25)
    report = runner.run_validation("import time\ntime.sleep(30)", [case("first"), case("second")])
    assert [item["error_code"] for item in report["cases"]] == ["timeout", "timeout"]
    assert len(workers[1]) == 1
    assert report["cases"][1]["duration_ms"] == 0


def test_cancellation_stops_a_real_worker_and_marks_remaining_cases(workers):
    spawned_at = None

    def cancelled():
        nonlocal spawned_at
        if workers[1] and spawned_at is None:
            spawned_at = time.monotonic()
        return spawned_at is not None and time.monotonic() - spawned_at > 0.4

    report = runner.run_validation("import time\ntime.sleep(30)", [case("running"), case("pending")], cancelled=cancelled)
    assert report["status"] == "cancelled"
    assert [item["error_code"] for item in report["cases"]] == ["cancelled", "cancelled"]
    assert len(workers[1]) == 1


def test_cancelled_before_start_and_broken_callbacks_fail_closed(workers):
    assert runner.run_validation("result = 1", [case()], cancelled=lambda: True)["status"] == "cancelled"

    def broken():
        raise RuntimeError("SYNTHETIC-PRIVATE-CANCELLATION")

    report = runner.run_validation("result = 1", [case()], cancelled=broken)
    assert report["cases"][0]["error_code"] == "runtime_error"
    assert "SYNTHETIC-PRIVATE" not in json.dumps(report)
    assert workers[1] == []


def _rpc_attempt_worker(connection, code, arguments):
    try:
        tools._rpc_send(connection, {"kind": "call", "name": "cloud_call", "args": [], "kwargs": {}})
        tools._rpc_recv(connection)
        tools._rpc_send(connection, {"kind": "result", "ok": True, "value": None})
    finally:
        connection.close()


def test_any_rpc_request_is_denied_even_if_worker_would_recover(monkeypatch, workers):
    monkeypatch.setattr(runner, "_validation_worker_entry", _rpc_attempt_worker)
    original_send, replies = tools._rpc_send, []

    def record_send(connection, message):
        replies.append(message)
        original_send(connection, message)

    monkeypatch.setattr(tools, "_rpc_send", record_send)
    report = runner.run_validation("result = None", [case()])
    assert report["cases"][0]["error_code"] == "runtime_error"
    assert replies == [{"kind": "response", "ok": False, "error": "validation_capability_denied"}]
    assert len(workers[1]) == 1


def test_startup_error_closes_pipes_and_has_no_exception_details(monkeypatch):
    context = multiprocessing.get_context("spawn")
    connections = []

    class BrokenContext:
        def Pipe(self):
            pair = context.Pipe()
            connections.extend(pair)
            return pair

        def Process(self, **kwargs):
            raise OSError("SYNTHETIC-PRIVATE-STARTUP")

    monkeypatch.setattr(runner.multiprocessing, "get_context", lambda method: BrokenContext())
    report = runner.run_validation("result = 1", [case(expected=1)])
    assert report["cases"][0]["error_code"] == "runtime_error"
    assert all(connection.closed for connection in connections)
    assert "SYNTHETIC-PRIVATE" not in json.dumps(report)


def test_fingerprint_covers_actual_tools_source_and_live_allowlists(monkeypatch):
    original = runner.runtime_fingerprint()
    assert original["sandbox"] == "controlled-python-no-capabilities-v1"
    assert original["python"] and original["implementation"]
    assert len(original["policy_digest"]) == 64
    monkeypatch.setattr(tools, "_SKILL_BLOCKED_NAMES", tools._SKILL_BLOCKED_NAMES | {"synthetic_policy_change"})
    changed = runner.runtime_fingerprint()
    assert changed["policy_digest"] != original["policy_digest"]
    actual_read = Path.read_bytes

    def changed_source(path):
        data = actual_read(path)
        return data + b"\n# synthetic policy source change\n" if path == Path(tools.__file__) else data

    monkeypatch.setattr(Path, "read_bytes", changed_source)
    assert runner.runtime_fingerprint()["policy_digest"] != changed["policy_digest"]
