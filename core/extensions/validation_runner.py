"""Synthetic checks in disposable Python workers, without product capabilities.

Passing these checks proves only the supplied examples under this policy. It is
not a cloud/API, business correctness, or operating-system sandbox certification.
No arguments, expectations, outputs, or exception messages belong in the report.
"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import redirect_stderr, redirect_stdout, suppress
import hashlib
import inspect
import json
import math
import multiprocessing
import os
from pathlib import Path
import platform
import time
from typing import Any

from core.agent import executor_transport, sandbox_policy, tools

from . import contracts

__all__ = ["validate_cases", "runtime_fingerprint", "run_validation"]

_CASE_BYTES = 32 * 1024
_TOTAL_BYTES = 128 * 1024
_RESULT_BYTES = 32 * 1024
# Include interpreter/import and argument-validator startup in the wall clock.
# The shared tools module imports smolagents, so a cold spawn needs some margin.
_CASE_TIMEOUT_SECONDS = 5.0
_TOTAL_TIMEOUT_SECONDS = 18.0
_POLL_SECONDS = 0.025
_SANDBOX = "controlled-python-no-capabilities-v1"


def _json_bytes(value: Any, limit: int) -> bytes:
    """Bounded, lossless JSON only: no coercion of keys, tuples, or subclasses."""
    stack = [(value, False)]
    active: set[int] = set()
    nodes = 0
    while stack:
        item, leaving = stack.pop()
        if leaving:
            active.remove(id(item))
            continue
        nodes += 1
        if nodes > limit:
            raise ValueError("invalid_json")
        kind = type(item)
        if kind is str and len(item) > limit:
            raise ValueError("invalid_json")
        if item is None or kind in (bool, int, str):
            continue
        if kind is float:
            if not math.isfinite(item):
                raise ValueError("invalid_json")
        elif kind in (list, dict):
            if id(item) in active or len(item) > limit:
                raise ValueError("invalid_json")
            active.add(id(item))
            stack.append((item, True))
            if kind is dict:
                if any(type(key) is not str or len(key) > limit for key in item):
                    raise ValueError("invalid_json")
                stack.extend((child, False) for child in item.values())
            else:
                stack.extend((child, False) for child in item)
        else:
            raise ValueError("invalid_json")
    output = bytearray()
    encoder = json.JSONEncoder(ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))
    for part in encoder.iterencode(value):
        output.extend(part.encode("utf-8"))
        if len(output) > limit:
            raise ValueError("invalid_json")
    return bytes(output)


def validate_cases(cases: list[dict]) -> list[dict]:
    """Return an independent JSON snapshot, or raise ValueError without data.

    Require 1..5 exact {name, arguments, expected} objects, unique nonblank
    1..64-character names, JSON-object arguments and finite JSON expectations.
    Compact UTF-8 JSON limits include all fields: 32 KiB/case, 128 KiB/list.
    """
    try:
        if type(cases) is not list or not 1 <= len(cases) <= 5:
            raise ValueError
        names = set()
        for case in cases:
            if type(case) is not dict or set(case) != {"name", "arguments", "expected"}:
                raise ValueError
            name = case["name"]
            if type(name) is not str or not 1 <= len(name) <= 64 or not name.strip() or name in names:
                raise ValueError
            names.add(name)
            if type(case["arguments"]) is not dict:
                raise ValueError
            _json_bytes(case, _CASE_BYTES)
        return json.loads(_json_bytes(cases, _TOTAL_BYTES))
    except (ValueError, TypeError, OverflowError, RecursionError, UnicodeError):
        raise ValueError("invalid_validation_cases") from None


def _python_source_digest(paths: tuple[tuple[str, Path], ...]) -> bytes:
    digest = hashlib.sha256()
    for name, source in paths:
        data = source.read_bytes()
        digest.update(name.encode() + b"\0" + str(len(data)).encode() + b"\0" + data)
    return digest.digest()


def runtime_fingerprint() -> dict:
    """Fingerprint actual policy sources, live allowlists, limits and Python."""
    sources = (
        ("contracts", Path(contracts.__file__)),
        ("executor_transport", Path(executor_transport.__file__)),
        ("sandbox_policy", Path(sandbox_policy.__file__)),
        ("tools", Path(tools.__file__)),
        ("validation_runner", Path(__file__)),
    )
    digest = hashlib.sha256(_python_source_digest(sources))
    policy = {
        "imports": sorted(tools._SKILL_ALLOWED_IMPORTS),
        "attributes": {name: sorted(attrs) for name, attrs in tools._SAFE_MODULE_ATTRS.items()},
        "blocked_names": sorted(tools._SKILL_BLOCKED_NAMES),
        "blocked_attributes": sorted(tools._SKILL_BLOCKED_ATTRIBUTES),
        "builtins": sorted(tools._skill_safe_builtins()),
        "resources": [tools._SKILL_TIMEOUT_SECONDS, tools._SKILL_RLIMIT_AS_BYTES,
                      tools._SKILL_RLIMIT_NOFILE, tools._SKILL_RLIMIT_NPROC],
        "limits": [_CASE_BYTES, _TOTAL_BYTES, _RESULT_BYTES, _CASE_TIMEOUT_SECONDS, _TOTAL_TIMEOUT_SECONDS],
    }
    digest.update(_json_bytes(policy, _TOTAL_BYTES))
    return {
        "python": platform.python_version(),
        "implementation": platform.python_implementation(),
        "sandbox": _SANDBOX,
        "policy_digest": digest.hexdigest(),
    }


def _validation_worker_entry(connection, code: str, arguments: dict) -> None:
    # _rpc_send normally normalizes tuples/keys. Validate before that conversion
    # and discard exception text before anything crosses the worker boundary.
    original_send = tools._rpc_send
    original_invoke = tools._invoke_skill_callable
    argument_error = False

    def checked_invoke(execute, args, scope):
        signature = inspect.signature(execute)

        def checked_call(*values, **keywords):
            nonlocal argument_error
            try:
                signature.bind(*values, **keywords)
            except TypeError:
                argument_error = True
                raise
            return execute(*values, **keywords)

        checked_call.__signature__ = signature
        return original_invoke(checked_call, args, scope)

    def checked_send(channel, message):
        if message.get("kind") != "result":
            original_send(channel, message)
            return
        if message.get("ok") is not True:
            original_send(channel, {"kind": "result", "ok": False,
                                    "error_code": "invalid_arguments" if argument_error else "runtime_error"})
            return
        try:
            payload = _json_bytes(message.get("value"), _RESULT_BYTES)
        except (ValueError, TypeError, OverflowError, RecursionError, UnicodeError, MemoryError):
            original_send(channel, {"kind": "result", "ok": False, "error_code": "unsupported_result"})
            return
        # Carry checked JSON as text so the shared IPC's own nesting limit and
        # tuple/key normalization cannot change a valid, deeply nested result.
        original_send(channel, {"kind": "result", "ok": True, "value_json": payload.decode("utf-8")})

    tools._rpc_send = checked_send
    tools._invoke_skill_callable = checked_invoke
    try:
        # print()/tracebacks from supplied code must not leak into server logs.
        with open(os.devnull, "w") as sink, redirect_stdout(sink), redirect_stderr(sink):
            tools._skill_worker_entry(connection, code, arguments, [], {}, False)
    except BaseException:
        with suppress(Exception):
            original_send(connection, {"kind": "result", "ok": False, "error_code": "runtime_error"})
    finally:
        tools._rpc_send = original_send
        tools._invoke_skill_callable = original_invoke
        connection.close()


def _cancel_error(cancelled: Callable[[], bool] | None) -> str | None:
    try:
        return "cancelled" if cancelled is not None and cancelled() else None
    except KeyboardInterrupt:
        return "cancelled"
    except Exception:
        # A broken cancellation store must not silently authorize execution.
        return "runtime_error"


def _json_equal(actual: Any, expected: Any) -> bool:
    # JSON numbers compare numerically; booleans are a distinct JSON type.
    if type(actual) in (int, float) and type(expected) in (int, float):
        return actual == expected
    if type(actual) is not type(expected):
        return False
    if type(actual) is dict:
        return actual.keys() == expected.keys() and all(_json_equal(actual[key], expected[key]) for key in actual)
    if type(actual) is list:
        return len(actual) == len(expected) and all(_json_equal(a, b) for a, b in zip(actual, expected))
    return actual == expected


def _dispose(process) -> None:
    try:
        if process.pid is not None:
            with suppress(Exception):
                process.join(0.05)
            if process.is_alive():
                with suppress(Exception):
                    process.terminate()
                with suppress(Exception):
                    process.join(0.2)
            if process.is_alive():
                with suppress(Exception):
                    process.kill()
                with suppress(Exception):
                    process.join(1.0)
            if process.is_alive():
                raise RuntimeError("validation_worker_not_reaped")
    finally:
        if not process.is_alive():
            process.close()


def _case_result(name: str, error: str | None, started: float, digest: str | None = None) -> dict:
    result = {
        "name": name,
        "status": "cancelled" if error == "cancelled" else "failed" if error else "passed",
        "error_code": error,
        "duration_ms": max(0, round((time.monotonic() - started) * 1000)),
    }
    if digest is not None:
        result["actual_digest"] = digest
    return result


def _run_case(code: str, case: dict, schema: dict, schema_format: str,
              deadline: float, cancelled: Callable[[], bool] | None) -> dict:
    started = time.monotonic()
    deadline = min(deadline, started + _CASE_TIMEOUT_SECONDS)
    process = parent = child = None
    error, actual_digest = "runtime_error", None
    try:
        try:
            contracts.validate_arguments(schema, schema_format, case["arguments"])
        except (ValueError, TypeError, RecursionError):
            return _case_result(case["name"], "invalid_arguments", started)
        cancellation = _cancel_error(cancelled)
        if cancellation:
            return _case_result(case["name"], cancellation, started)
        if time.monotonic() >= deadline:
            return _case_result(case["name"], "timeout", started)
        context = multiprocessing.get_context("spawn")
        parent, child = context.Pipe()
        process = context.Process(target=_validation_worker_entry, args=(child, code, case["arguments"]), daemon=True)
        process.start()
        child.close()
        while True:
            cancellation = _cancel_error(cancelled)
            if cancellation:
                error = cancellation
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                error = "timeout"
                break
            if parent.poll(min(_POLL_SECONDS, remaining)):
                message = tools._rpc_recv(parent)
                cancellation = _cancel_error(cancelled)
                if cancellation:
                    error = cancellation
                    break
                if time.monotonic() >= deadline:
                    error = "timeout"
                    break
                if message.get("kind") == "call":
                    # Fail this case even if the worker catches the rejection.
                    tools._rpc_send(parent, {"kind": "response", "ok": False, "error": "validation_capability_denied"})
                    break
                if message.get("kind") != "result":
                    break
                if message.get("ok") is not True:
                    if message.get("error_code") in {"unsupported_result", "invalid_arguments"}:
                        error = message["error_code"]
                    break
                if set(message) != {"kind", "ok", "value_json"} or type(message["value_json"]) is not str:
                    break
                try:
                    if len(message["value_json"].encode("utf-8")) > _RESULT_BYTES:
                        raise ValueError
                    actual = json.loads(message["value_json"])
                    payload = _json_bytes(actual, _RESULT_BYTES)
                    matched = _json_equal(actual, case["expected"])
                except (ValueError, TypeError, OverflowError, RecursionError, UnicodeError, MemoryError):
                    error = "unsupported_result"
                    break
                actual_digest = hashlib.sha256(payload).hexdigest()
                error = None if matched else "result_mismatch"
                break
            if not process.is_alive():
                # Poll once more before declaring an abnormal exit: the final
                # frame may have arrived after the previous poll.
                if parent.poll():
                    continue
                break
    except KeyboardInterrupt:
        error = "cancelled"
    except Exception:
        error = "runtime_error"
    finally:
        if process is not None:
            try:
                _dispose(process)
            except Exception:
                error, actual_digest = "runtime_error", None
        for connection in (parent, child):
            if connection is not None:
                with suppress(Exception):
                    connection.close()
    return _case_result(case["name"], error, started, actual_digest)


def run_validation(code: str, cases: list[dict], *, schema: dict | None = None,
                   schema_format: str = "description-map",
                   cancelled: Callable[[], bool] | None = None) -> dict:
    """Run sequential synthetic cases and return only persistable summaries.

    Malformed case batches/noncallable cancellation hooks raise generic
    ValueError before execution. Bad code yields invalid_code; schema or
    contract/signature failures yield invalid_arguments. Other error codes are
    runtime_error, result_mismatch, timeout, cancelled and unsupported_result.

    Each case has a 5s wall budget including spawn; total scheduling is 18s.
    The shared argument validator may need 4s plus its own bounded cleanup
    before cancellation/deadline checks; our terminate/kill/join adds up to
    1.25s. The remaining margin keeps this within the synchronous 25s target.
    Cancellation hooks are trusted host callbacks and must return promptly.
    """
    cases = validate_cases(cases)
    if cancelled is not None and not callable(cancelled):
        raise ValueError("invalid_validation_cancellation")
    started = time.monotonic()
    runtime = runtime_fingerprint()
    preflight_error = None
    try:
        if type(code) is not str or len(code.encode("utf-8")) > tools.MAX_SKILL_CODE_BYTES:
            raise ValueError
        tools._validate_skill_ast(code)
    except (SyntaxError, ValueError, TypeError, RecursionError, UnicodeError):
        preflight_error = "invalid_code"
    try:
        schema = json.loads(_json_bytes({} if schema is None else schema, 32 * 1024))
        if type(schema) is not dict:
            raise ValueError
    except (ValueError, TypeError, OverflowError, RecursionError, UnicodeError):
        schema, preflight_error = {}, preflight_error or "invalid_arguments"
    results = []
    stop_error = None
    deadline = started + _TOTAL_TIMEOUT_SECONDS
    for case in cases:
        stop_error = stop_error or _cancel_error(cancelled)
        error = stop_error or preflight_error or ("timeout" if time.monotonic() >= deadline else None)
        if error:
            results.append(_case_result(case["name"], error, time.monotonic()))
            continue
        result = _run_case(code, case, schema, schema_format, deadline, cancelled)
        results.append(result)
        if result["error_code"] == "cancelled":
            stop_error = "cancelled"
    status = "passed" if all(item["status"] == "passed" for item in results) else "failed"
    if any(item["status"] == "cancelled" for item in results):
        status = "cancelled"
    return {
        "status": status,
        "cases": results,
        "runtime": runtime,
        "duration_ms": max(0, round((time.monotonic() - started) * 1000)),
        "scope": "synthetic-only",
    }
