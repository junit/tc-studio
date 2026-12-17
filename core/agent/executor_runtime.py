"""Process and nsjail-backed Python execution boundaries."""

# ruff: noqa

from __future__ import annotations

import ctypes
import inspect
import json
import logging
import math
import multiprocessing
import os
import select
import shutil
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
from contextlib import contextmanager, suppress
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeoutError
from functools import wraps
from types import ModuleType
from typing import Any

import smolagents.local_python_executor as local_python_executor
from smolagents.local_python_executor import CodeOutput, PythonExecutor

from ..namespace import get_env
from ..runtime_context import capability_cancellation, runtime_capability_cancelled
from .capabilities import CapabilitySession
from .executor_transport import decode_message, encode_message
from .file_capabilities import FILE_OPERATION, FileCapabilityBroker, RemoteFile
from .sandbox_policy import (
    create_local_evaluator,
    harden_static_tools,
    split_shadowable_tools,
)

MAX_EXECUTOR_IPC_BYTES = 8 * 1024 * 1024
MAX_EXECUTOR_STATE_BYTES = 512 * 1024
DEFAULT_CODE_EXECUTION_TIMEOUT_SECONDS = 30.0
DEFAULT_NSJAIL_MAX_LIFETIME_SECONDS = 3600
MAX_SANDBOX_FOR_ITERATIONS = 100_000
MAX_STREAMED_STDOUT_CHARS = 16_000

_worker_stdout_state = threading.local()


class _BufferedStdoutEmitter:
    """Batch worker PrintContainer output into bounded IPC stdout_chunk frames."""

    def __init__(self, conn: Any, max_chars: int = MAX_STREAMED_STDOUT_CHARS) -> None:
        self._conn = conn
        self._max_chars = max_chars
        self._buf: list[str] = []
        self._buf_len = 0
        self._sent_chars = 0
        self._last_flush = time.monotonic()

    def write(self, text: str) -> None:
        if not text or self._sent_chars >= self._max_chars:
            return
        remaining = self._max_chars - self._sent_chars - self._buf_len
        if remaining <= 0:
            self.flush()
            return
        piece = text[:remaining]
        self._buf.append(piece)
        self._buf_len += len(piece)
        if "\n" in piece or self._buf_len >= 512 or (time.monotonic() - self._last_flush) >= 0.05:
            self.flush()

    def flush(self) -> None:
        if not self._buf:
            return
        payload = "".join(self._buf)
        self._buf.clear()
        self._buf_len = 0
        if not payload:
            return
        self._sent_chars += len(payload)
        self._last_flush = time.monotonic()
        with suppress(Exception):
            _executor_send(self._conn, {"kind": "stdout_chunk", "text": payload})


class _StreamingPrintContainer(local_python_executor.PrintContainer):
    """PrintContainer subclass installed inside child workers to forward stdout chunks live."""

    def append(self, text):
        super().append(text)
        emitter = getattr(_worker_stdout_state, "emitter", None)
        if emitter is not None and text:
            emitter.write(str(text))
        return self

    def __iadd__(self, other):
        chunk = str(other)
        self.value += chunk
        emitter = getattr(_worker_stdout_state, "emitter", None)
        if emitter is not None and chunk:
            emitter.write(chunk)
        return self


def _install_worker_print_container() -> None:
    if local_python_executor.PrintContainer is not _StreamingPrintContainer:
        local_python_executor.PrintContainer = _StreamingPrintContainer


def _install_local_executor_safety_limits() -> None:
    """Patch smolagents' cooperative evaluator without claiming hard isolation."""
    if not getattr(local_python_executor, "_tim_timeout_patched", False):

        def nonblocking_timeout(timeout_seconds: int):
            def decorator(func):
                @wraps(func)
                def wrapper(*args, **kwargs):
                    executor = ThreadPoolExecutor(max_workers=1)
                    future: Future = executor.submit(func, *args, **kwargs)
                    try:
                        return future.result(timeout=timeout_seconds)
                    except FuturesTimeoutError as exc:
                        future.cancel()
                        executor.shutdown(wait=False, cancel_futures=True)
                        raise local_python_executor.ExecutionTimeoutError(
                            "Code execution exceeded the maximum execution time "
                            f"of {timeout_seconds} seconds"
                        ) from exc
                    except BaseException:
                        executor.shutdown(wait=True, cancel_futures=True)
                        raise
                    else:
                        executor.shutdown(wait=True, cancel_futures=True)

                return wrapper

            return decorator

        local_python_executor.timeout = nonblocking_timeout
        local_python_executor._tim_timeout_patched = True

    if not getattr(local_python_executor, "_tim_for_loop_patched", False):

        def bounded_evaluate_for(
            for_loop,
            state,
            static_tools,
            custom_tools,
            authorized_imports,
        ):
            result = None
            iterator = local_python_executor.evaluate_ast(
                for_loop.iter,
                state,
                static_tools,
                custom_tools,
                authorized_imports,
            )
            for iteration, counter in enumerate(iterator, start=1):
                if iteration > MAX_SANDBOX_FOR_ITERATIONS:
                    raise local_python_executor.InterpreterError(
                        "Maximum number of "
                        f"{MAX_SANDBOX_FOR_ITERATIONS} for-loop iterations exceeded"
                    )
                local_python_executor.set_value(
                    for_loop.target,
                    counter,
                    state,
                    static_tools,
                    custom_tools,
                    authorized_imports,
                )
                for node in for_loop.body:
                    try:
                        line_result = local_python_executor.evaluate_ast(
                            node,
                            state,
                            static_tools,
                            custom_tools,
                            authorized_imports,
                        )
                        if line_result is not None:
                            result = line_result
                    except local_python_executor.BreakException:
                        return result
                    except local_python_executor.ContinueException:
                        break
            return result

        local_python_executor.evaluate_for = bounded_evaluate_for
        local_python_executor._tim_for_loop_patched = True

    if hasattr(local_python_executor, "MAX_WHILE_ITERATIONS"):
        local_python_executor.MAX_WHILE_ITERATIONS = min(
            local_python_executor.MAX_WHILE_ITERATIONS,
            MAX_SANDBOX_FOR_ITERATIONS,
        )


_install_local_executor_safety_limits()


def _install_sandbox_scope(agent: Any, scope: dict[str, Any]) -> None:
    """Install sandbox callables/constants through smolagents' supported channels."""
    executor = getattr(agent, "python_executor", None)
    if executor is None:
        raise RuntimeError("Agent 未初始化 Python executor")

    additional_functions = getattr(executor, "additional_functions", None)
    if not isinstance(additional_functions, dict):
        additional_functions = {}
        executor.additional_functions = additional_functions

    forbidden_names = {"cloud_client", "tim_client", "get_usersig"}
    function_scope = {
        name: value
        for name, value in scope.items()
        if name not in forbidden_names and inspect.isroutine(value)
    }
    state_scope = {
        name: value
        for name, value in scope.items()
        if name not in function_scope and name not in forbidden_names
    }
    for name in forbidden_names:
        agent.state.pop(name, None)
        additional_functions.pop(name, None)
    additional_functions.update(function_scope)
    agent.state.update(state_scope)


def _executor_wire_value(
    value: Any,
    *,
    depth: int = 0,
    budget: list[int] | None = None,
) -> Any:
    """Convert executor results/state to bounded JSON values before IPC."""
    if budget is None:
        budget = [MAX_EXECUTOR_STATE_BYTES]
    if budget[0] <= 0 or depth > 8:
        return "<value truncated>"
    if value is None or isinstance(value, (str, bool, int)):
        text_len = len(value.encode("utf-8")) if isinstance(value, str) else 8
        budget[0] -= text_len
        return value if budget[0] >= 0 else "<value truncated>"
    if isinstance(value, float):
        if not math.isfinite(value):
            return str(value)
        budget[0] -= 8
        return value if budget[0] >= 0 else "<value truncated>"
    if isinstance(value, (bytes, bytearray)):
        budget[0] -= min(len(value), 256)
        return f"<bytes:{len(value)}>"
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for index, (key, item) in enumerate(value.items()):
            if index >= 1000 or budget[0] <= 0:
                break
            result[str(key)] = _executor_wire_value(
                item,
                depth=depth + 1,
                budget=budget,
            )
        return result
    if isinstance(value, (list, tuple, set)):
        result = []
        for index, item in enumerate(value):
            if index >= 1000 or budget[0] <= 0:
                break
            result.append(
                _executor_wire_value(
                    item,
                    depth=depth + 1,
                    budget=budget,
                )
            )
        return result
    text = str(value)
    budget[0] -= len(text.encode("utf-8"))
    return text if budget[0] >= 0 else "<value truncated>"


def _executor_state_snapshot(state: dict[str, Any]) -> dict[str, Any]:
    """Return only bounded, non-callable user variables for parent sync."""
    snapshot: dict[str, Any] = {}
    budget = [MAX_EXECUTOR_STATE_BYTES]
    for key, value in state.items():
        key = str(key)
        if (
            key.startswith("_")
            or callable(value)
            or isinstance(value, ModuleType)
            or budget[0] <= 0
        ):
            continue
        snapshot[key] = _executor_wire_value(value, budget=budget)
    return snapshot


def _executor_send(conn: Any, message: dict[str, Any]) -> None:
    conn.send_bytes(encode_message(message, MAX_EXECUTOR_IPC_BYTES))


def _executor_recv(conn: Any) -> dict[str, Any]:
    payload = conn.recv_bytes(MAX_EXECUTOR_IPC_BYTES)
    return decode_message(payload, MAX_EXECUTOR_IPC_BYTES)


def _terminate_worker_group(
    _signum: int = signal.SIGTERM,
    _frame: Any = None,
) -> None:
    """Terminate the evaluator and every descendant in its private group."""
    if os.name == "posix" and os.getpgrp() == os.getpid():
        with suppress(OSError):
            os.killpg(os.getpgrp(), signal.SIGKILL)
    os._exit(128 + int(_signum))


def _set_linux_parent_death_signal() -> None:
    """Ask Linux to notify the worker when its parent disappears."""
    if sys.platform != "linux":
        return
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        prctl = libc.prctl
        prctl.argtypes = [ctypes.c_int, ctypes.c_ulong]
        prctl.restype = ctypes.c_int
        if prctl(1, int(signal.SIGTERM)) != 0:
            raise OSError(ctypes.get_errno(), "prctl(PR_SET_PDEATHSIG) failed")
    except Exception:
        logging.getLogger(__name__).warning(
            "无法设置 Linux PDEATHSIG",
            exc_info=True,
        )


def _watch_parent_liveness(liveness_conn: Any) -> None:
    """Kill this worker group when the parent closes its liveness pipe."""
    try:
        liveness_conn.recv_bytes()
    except (EOFError, OSError, BrokenPipeError):
        _terminate_worker_group(signal.SIGTERM)
    except Exception:
        _terminate_worker_group(signal.SIGTERM)


def _windows_assign_kill_on_close_job(pid: int) -> int | None:
    """Put a spawn worker tree in a Windows Job Object."""
    if os.name != "nt":
        return None
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateJobObjectW.argtypes = [
            ctypes.c_void_p,
            ctypes.c_wchar_p,
        ]
        kernel32.CreateJobObjectW.restype = ctypes.c_void_p
        kernel32.SetInformationJobObject.argtypes = [
            ctypes.c_void_p,
            ctypes.c_int,
            ctypes.c_void_p,
            ctypes.c_ulong,
        ]
        kernel32.SetInformationJobObject.restype = ctypes.c_bool
        kernel32.OpenProcess.argtypes = [
            ctypes.c_ulong,
            ctypes.c_bool,
            ctypes.c_ulong,
        ]
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.AssignProcessToJobObject.argtypes = [
            ctypes.c_void_p,
            ctypes.c_void_p,
        ]
        kernel32.AssignProcessToJobObject.restype = ctypes.c_bool
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel32.CloseHandle.restype = ctypes.c_bool
        handle = kernel32.CreateJobObjectW(None, None)
        if not handle:
            raise ctypes.WinError(ctypes.get_last_error())

        class _BasicLimit(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_longlong),
                ("PerJobUserTimeLimit", ctypes.c_longlong),
                ("LimitFlags", ctypes.c_ulong),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", ctypes.c_ulong),
                ("Affinity", ctypes.c_void_p),
                ("PriorityClass", ctypes.c_ulong),
                ("SchedulingClass", ctypes.c_ulong),
            ]

        class _IoCounters(ctypes.Structure):
            _fields_ = [
                (name, ctypes.c_ulonglong)
                for name in (
                    "ReadOperationCount",
                    "WriteOperationCount",
                    "OtherOperationCount",
                    "ReadTransferCount",
                    "WriteTransferCount",
                    "OtherTransferCount",
                )
            ]

        class _ExtendedLimit(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", _BasicLimit),
                ("IoInfo", _IoCounters),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        info = _ExtendedLimit()
        info.BasicLimitInformation.LimitFlags = 0x2000
        if not kernel32.SetInformationJobObject(
            handle,
            9,
            ctypes.byref(info),
            ctypes.sizeof(info),
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        process_handle = kernel32.OpenProcess(
            0x0200 | 0x0001,
            False,
            int(pid),
        )
        if not process_handle:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            if not kernel32.AssignProcessToJobObject(handle, process_handle):
                raise ctypes.WinError(ctypes.get_last_error())
        finally:
            kernel32.CloseHandle(process_handle)
        return int(handle)
    except Exception:
        with suppress(Exception):
            kernel32.CloseHandle(handle)
        logging.getLogger(__name__).warning(
            "无法将 Windows executor 放入 kill-on-close Job Object",
            exc_info=True,
        )
        return None


def _windows_close_job(handle: int | None) -> None:
    if handle and os.name == "nt":
        with suppress(Exception):
            ctypes.WinDLL(
                "kernel32",
                use_last_error=True,
            ).CloseHandle(handle)


def _prepare_worker_lifecycle(
    liveness_conn: Any | None,
    expected_parent_pid: int | None,
    inherited_liveness_writer: Any | None = None,
) -> int | None:
    process_group = None
    if os.name == "posix":
        try:
            os.setsid()
            process_group = os.getpgrp()
            if process_group != os.getpid():
                process_group = None
        except OSError:
            process_group = None
    if inherited_liveness_writer is not None:
        with suppress(Exception):
            inherited_liveness_writer.close()
    signal.signal(signal.SIGTERM, _terminate_worker_group)
    _set_linux_parent_death_signal()
    if expected_parent_pid is not None and os.getppid() != expected_parent_pid:
        _terminate_worker_group(signal.SIGTERM)
    if liveness_conn is not None:
        threading.Thread(
            target=_watch_parent_liveness,
            args=(liveness_conn,),
            name="tim-code-executor-parent-watch",
            daemon=True,
        ).start()
    return process_group


class _ChildRpcProxy:
    """Callable capability proxy used by spawn workers."""

    def __init__(self, conn: Any, name: str):
        self._conn = conn
        self._name = name

    def __getattribute__(self, name: str) -> Any:
        if name.startswith("_") and name != "__class__":
            raise AttributeError(name)
        return object.__getattribute__(self, name)

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        conn = object.__getattribute__(self, "_conn")
        name = object.__getattribute__(self, "_name")
        _executor_send(
            conn,
            {
                "kind": "tool_request",
                "name": name,
                "args": list(args),
                "kwargs": kwargs,
            },
        )
        while True:
            if not conn.poll(0.2):
                continue
            try:
                message = _executor_recv(conn)
            except (EOFError, OSError, ValueError, RuntimeError) as exc:
                raise RuntimeError("Python 执行器进程意外退出") from exc
            kind = message.get("kind")
            if kind == "tool_response":
                if message.get("ok"):
                    result = message.get("result")
                    if name == "open":
                        return RemoteFile(
                            _ChildRpcProxy(conn, FILE_OPERATION),
                            result,
                        )
                    return result
                raise RuntimeError(
                    str(message.get("error") or "工具调用失败"),
                )
            if kind == "stop":
                raise RuntimeError("Python 执行器已停止")


def _spawn_executor_worker(
    conn: Any,
    additional_authorized_imports: list[str],
    max_print_outputs_length: int | None,
    tool_names: list[str],
    function_names: list[str],
    liveness_conn: Any | None,
    inherited_liveness_writer: Any | None,
    expected_parent_pid: int,
) -> None:
    """Spawn-safe evaluator. Capabilities are dispatched by the parent."""
    process_group = _prepare_worker_lifecycle(
        liveness_conn,
        expected_parent_pid,
        inherited_liveness_writer,
    )
    try:
        local = create_local_evaluator(
            additional_authorized_imports,
            max_print_outputs_length=max_print_outputs_length,
            timeout_seconds=None,
        )
        _install_worker_print_container()
        base_tools = getattr(local_python_executor, "BASE_PYTHON_TOOLS", {})
        static_map, custom_map = split_shadowable_tools(
            {
                **dict(base_tools),
                **{name: _ChildRpcProxy(conn, name) for name in tool_names},
                **{name: _ChildRpcProxy(conn, name) for name in function_names},
            },
            local.custom_tools,
        )
        local.static_tools = static_map
        local.custom_tools = custom_map
        with suppress(Exception):
            _executor_send(
                conn,
                {"kind": "ready", "process_group": process_group},
            )
        while True:
            try:
                message = _executor_recv(conn)
            except (EOFError, OSError, ValueError, RuntimeError):
                return
            kind = message.get("kind")
            if kind == "close":
                return
            if kind == "variables":
                variables = message.get("variables")
                if isinstance(variables, dict):
                    local.state.update(variables)
                continue
            if kind != "execute":
                continue
            emitter = _BufferedStdoutEmitter(conn)
            _worker_stdout_state.emitter = emitter
            try:
                result = local(str(message.get("code", "")))
                emitter.flush()
                _executor_send(
                    conn,
                    {
                        "kind": "result",
                        "output": _executor_wire_value(result.output),
                        "logs": result.logs,
                        "is_final_answer": result.is_final_answer,
                        "state": _executor_state_snapshot(local.state),
                    },
                )
            except BaseException as exc:
                emitter.flush()
                with suppress(Exception):
                    _executor_send(
                        conn,
                        {
                            "kind": "error",
                            "error_type": type(exc).__name__,
                            "error": str(exc),
                            "state": _executor_state_snapshot(local.state),
                        },
                    )
            finally:
                _worker_stdout_state.emitter = None
    finally:
        with suppress(Exception):
            conn.close()
        if liveness_conn is not None:
            with suppress(Exception):
                liveness_conn.close()


def _killable_executor_worker(
    conn: Any,
    executor: "KillablePythonExecutor",
    liveness_conn: Any | None = None,
    inherited_liveness_writer: Any | None = None,
    expected_parent_pid: int | None = None,
) -> None:
    """Run one persistent evaluator in a child process."""
    executor._conn = conn
    executor._in_worker = True
    try:
        process_group = _prepare_worker_lifecycle(
            liveness_conn,
            expected_parent_pid,
            inherited_liveness_writer,
        )
        local = create_local_evaluator(
            executor.additional_authorized_imports,
            max_print_outputs_length=executor.max_print_outputs_length,
            timeout_seconds=None,
        )
        _install_worker_print_container()
        local.state = executor.state
        local.static_tools = executor.static_tools
        local.custom_tools = executor.custom_tools
        with suppress(Exception):
            _executor_send(
                conn,
                {"kind": "ready", "process_group": process_group},
            )
        while True:
            try:
                message = _executor_recv(conn)
            except (EOFError, OSError, ValueError, RuntimeError):
                return
            kind = message.get("kind")
            if kind == "close":
                return
            if kind == "variables":
                variables = message.get("variables")
                if isinstance(variables, dict):
                    local.state.update(variables)
                continue
            if kind != "execute":
                continue
            emitter = _BufferedStdoutEmitter(conn)
            _worker_stdout_state.emitter = emitter
            try:
                result = local(str(message.get("code", "")))
                emitter.flush()
                _executor_send(
                    conn,
                    {
                        "kind": "result",
                        "output": _executor_wire_value(result.output),
                        "logs": result.logs,
                        "is_final_answer": result.is_final_answer,
                        "state": _executor_state_snapshot(local.state),
                    },
                )
            except BaseException as exc:
                emitter.flush()
                with suppress(Exception):
                    _executor_send(
                        conn,
                        {
                            "kind": "error",
                            "error_type": type(exc).__name__,
                            "error": str(exc),
                            "state": _executor_state_snapshot(local.state),
                        },
                    )
            finally:
                _worker_stdout_state.emitter = None
    finally:
        with suppress(Exception):
            conn.close()


def _executor_cancelled(executor) -> bool:
    cancelled = runtime_capability_cancelled.get()
    return executor._closed or bool(cancelled and cancelled())


class _ProcessApprovalRequester:
    """Tool callback proxy that routes approval requests to the parent."""

    def __init__(self, executor: "KillablePythonExecutor"):
        self._executor = executor

    def __call__(self, request: dict[str, Any]) -> str:
        if (
            not self._executor._in_worker
            or self._executor._handling_child_tool_request
        ):
            callback = self._executor._approval_callback
            if callback is None:
                return "reject"
            try:
                return str(callback(request) or "reject")
            except Exception:
                return "reject"
        return self._executor._request_approval_from_child(request)


class _ProcessOrchestrationRecorder:
    """Forward nested-agent records to the parent execution thread."""

    def __init__(self, executor: "KillablePythonExecutor"):
        self._executor = executor

    def __call__(self, record: dict[str, Any]) -> None:
        if self._executor._handling_child_tool_request:
            callback = self._executor._orchestration_callback
            if callback:
                with suppress(Exception):
                    callback(record)
            return
        self._executor._send_orchestration_record(record)


class KillablePythonExecutor(PythonExecutor):
    """A process-bound CodeAgent executor with a real wall-clock deadline."""

    def __init__(
        self,
        additional_authorized_imports: list[str],
        max_print_outputs_length: int | None = None,
        timeout_seconds: float | None = DEFAULT_CODE_EXECUTION_TIMEOUT_SECONDS,
        *,
        force_spawn: bool = False,
    ):
        methods = multiprocessing.get_all_start_methods()
        if "fork" not in methods and "spawn" not in methods:
            raise RuntimeError("Python 执行器缺少 fork/spawn 进程边界")
        self.additional_authorized_imports = list(additional_authorized_imports)
        self.max_print_outputs_length = max_print_outputs_length
        self.timeout_seconds = timeout_seconds
        self.force_spawn = force_spawn
        self.state: dict[str, Any] = {"__name__": "__main__"}
        self.static_tools: dict[str, Any] | None = None
        self.custom_tools: dict[str, Any] = {}
        self.additional_functions: dict[str, Any] = {}
        self._fork_ctx = (
            multiprocessing.get_context("fork") if "fork" in methods else None
        )
        self._spawn_ctx = (
            multiprocessing.get_context("spawn") if "spawn" in methods else None
        )
        self._conn: Any | None = None
        self._process: Any | None = None
        self._process_group_id: int | None = None
        self._windows_job_handle: int | None = None
        self._liveness_conn: Any | None = None
        self._spawn_worker = False
        self._child_tool_names: list[str] = []
        self._child_function_names: list[str] = []
        self._lifecycle_lock = threading.RLock()
        self._closed = False
        self._approval_callback: Any | None = None
        self._orchestration_callback: Any | None = None
        self._stdout_callback: Any | None = None
        self._in_worker = False
        self._handling_child_tool_request = False
        self._file_broker = FileCapabilityBroker()

    @contextmanager
    def stream_stdout(self, callback: Any | None):
        previous = self._stdout_callback
        self._stdout_callback = callback
        try:
            yield
        finally:
            self._stdout_callback = previous

    def approval_requester(self, callback: Any | None) -> Any | None:
        self._approval_callback = callback
        return _ProcessApprovalRequester(self) if callback else None

    def orchestration_recorder(self, callback: Any | None) -> Any | None:
        self._orchestration_callback = callback
        return _ProcessOrchestrationRecorder(self) if callback else None

    def send_variables(self, variables: dict[str, Any]) -> None:
        self.state.update(variables)
        if (
            self._conn is not None
            and self._process is not None
            and self._process.is_alive()
        ):
            _executor_send(
                self._conn,
                {
                    "kind": "variables",
                    "variables": _executor_state_snapshot(variables),
                },
            )

    def send_tools(self, tools: dict[str, Any]) -> None:
        base_tools = getattr(local_python_executor, "BASE_PYTHON_TOOLS", {})
        static_map, custom_map = split_shadowable_tools(
            {
                **dict(base_tools),
                **tools,
                **self.additional_functions,
            },
            self.custom_tools,
        )
        self.static_tools = static_map
        self.custom_tools = custom_map
        self._child_tool_names = list(tools)
        self._child_function_names = list(self.additional_functions)
        self._ensure_worker()

    def _ensure_worker(self) -> None:
        with self._lifecycle_lock:
            self._start_worker()
            if _executor_cancelled(self):
                self._terminate_process()
                raise RuntimeError("Python 执行器已关闭或任务已取消")

    def _start_worker(self) -> None:
        if _executor_cancelled(self):
            raise RuntimeError("Python 执行器已关闭")
        if self._process is not None and self._process.is_alive():
            return
        if self._conn is not None:
            with suppress(Exception):
                self._conn.close()
        if self._liveness_conn is not None:
            with suppress(Exception):
                self._liveness_conn.close()
        has_external_capabilities = bool(
            self._child_tool_names or self._child_function_names
        )
        use_fork = (
            not self.force_spawn
            and self._fork_ctx is not None
            and os.name == "posix"
            and not sys.platform.startswith("darwin")
            and threading.active_count() == 1
            and not has_external_capabilities
        )
        if not use_fork and self._spawn_ctx is None:
            raise RuntimeError("当前平台多线程执行缺少 spawn 进程边界")
        ctx = self._fork_ctx if use_fork else self._spawn_ctx
        self._spawn_worker = not use_fork
        self._process_group_id = None
        parent_conn, child_conn = ctx.Pipe(duplex=True)
        liveness_read, liveness_write = ctx.Pipe(duplex=False)
        self._conn = parent_conn
        self._liveness_conn = liveness_write
        if self._spawn_worker:
            target = _spawn_executor_worker
            args = (
                child_conn,
                self.additional_authorized_imports,
                self.max_print_outputs_length,
                self._child_tool_names,
                self._child_function_names,
                liveness_read,
                liveness_write,
                os.getpid(),
            )
        else:
            target = _killable_executor_worker
            args = (child_conn, self, liveness_read, liveness_write, os.getpid())
        process = ctx.Process(
            target=target,
            args=args,
            name="tim-code-executor",
        )
        process.daemon = False
        try:
            process.start()
        except BaseException:
            with suppress(Exception):
                child_conn.close()
            with suppress(Exception):
                liveness_read.close()
            with suppress(Exception):
                liveness_write.close()
            self._conn = None
            self._liveness_conn = None
            raise
        self._windows_job_handle = _windows_assign_kill_on_close_job(process.pid)
        with suppress(Exception):
            child_conn.close()
        with suppress(Exception):
            liveness_read.close()
        self._process = process
        if self._spawn_worker:
            _executor_send(
                self._conn,
                {
                    "kind": "variables",
                    "variables": _executor_state_snapshot(self.state),
                },
            )
        try:
            if not self._conn.poll(5.0):
                raise RuntimeError("Python 执行器进程启动超时")
            ready = _executor_recv(self._conn)
            if ready.get("kind") != "ready":
                raise RuntimeError("Python 执行器握手失败")
            process_group_id = ready.get("process_group")
            if isinstance(process_group_id, int) and process_group_id > 1:
                self._process_group_id = process_group_id
        except BaseException:
            self._terminate_process()
            raise

    def _apply_state(self, snapshot: Any) -> None:
        if isinstance(snapshot, dict):
            self.state.update(snapshot)

    def _request_approval_from_child(self, request: dict[str, Any]) -> str:
        conn = self._conn
        if conn is None:
            return "reject"
        _executor_send(conn, {"kind": "approval_request", "request": request})
        while True:
            if not conn.poll(0.2):
                if (
                    not self._in_worker
                    and (self._process is None or not self._process.is_alive())
                ):
                    return "reject"
                continue
            try:
                message = _executor_recv(conn)
            except (EOFError, OSError, ValueError, RuntimeError):
                return "reject"
            if message.get("kind") == "approval_response":
                return str(message.get("decision") or "reject")
            if message.get("kind") == "stop":
                return "reject"

    def _send_orchestration_record(self, record: dict[str, Any]) -> None:
        conn = self._conn
        if conn is None:
            return
        with suppress(Exception):
            _executor_send(conn, {"kind": "orchestration", "record": record})

    def _dispatch_child_tool_request(self, message: dict[str, Any], conn: Any) -> None:
        name = str(message.get("name") or "")
        target = (
            self._file_broker.call
            if name == FILE_OPERATION
            else self.additional_functions.get(name)
        )
        if target is None and self.static_tools is not None:
            target = self.static_tools.get(name)
        if not callable(target):
            _executor_send(
                conn,
                {
                    "kind": "tool_response",
                    "ok": False,
                    "error": "工具不存在",
                },
            )
            return
        args = message.get("args")
        kwargs = message.get("kwargs")
        if not isinstance(args, list) or not isinstance(kwargs, dict):
            _executor_send(
                conn,
                {
                    "kind": "tool_response",
                    "ok": False,
                    "error": "工具参数无效",
                },
            )
            return
        self._handling_child_tool_request = True
        active_process = self._process
        try:
            with capability_cancellation(
                lambda: self._closed
                or active_process is None
                or self._process is not active_process,
            ):
                if _executor_cancelled(self):
                    raise RuntimeError("Python 执行器已关闭或任务已取消")
                result = target(*args, **kwargs)
            if name == "open":
                result = self._file_broker.register(result)
            _executor_send(
                conn,
                {"kind": "tool_response", "ok": True, "result": result},
            )
        except BaseException as exc:
            with suppress(Exception):
                _executor_send(
                    conn,
                    {
                        "kind": "tool_response",
                        "ok": False,
                        "error": f"{type(exc).__name__}: {exc}",
                    },
                )
        finally:
            self._handling_child_tool_request = False

    def _terminate_process(self) -> None:
        with self._lifecycle_lock:
            self._stop_worker()

    def _stop_worker(self) -> None:
        self._file_broker.close_all()
        process = self._process
        self._process = None
        process_group_id = self._process_group_id
        self._process_group_id = None
        windows_job_handle = self._windows_job_handle
        self._windows_job_handle = None
        conn = self._conn
        self._conn = None
        liveness_conn = self._liveness_conn
        self._liveness_conn = None
        if liveness_conn is not None:
            with suppress(Exception):
                liveness_conn.close()
        _windows_close_job(windows_job_handle)
        if conn is not None:
            with suppress(Exception):
                conn.close()
        if process is None:
            return
        if process.is_alive():
            if process_group_id and os.name == "posix":
                with suppress(OSError):
                    os.killpg(process_group_id, signal.SIGTERM)
            elif os.name == "nt":
                with suppress(Exception):
                    subprocess.run(
                        ["taskkill", "/PID", str(int(process.pid)), "/T", "/F"],
                        check=False,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
            process.terminate()
            process.join(timeout=0.5)
            if process.is_alive() and hasattr(process, "kill"):
                if process_group_id and os.name == "posix":
                    with suppress(OSError):
                        os.killpg(process_group_id, signal.SIGKILL)
                process.kill()
                process.join(timeout=0.5)
        else:
            process.join(timeout=0.1)

    def terminate(self) -> None:
        self.close()

    def __call__(self, code_action: str) -> CodeOutput:
        self._ensure_worker()
        if _executor_cancelled(self):
            raise RuntimeError("Python 执行器已关闭或任务已取消")
        conn = self._conn
        if conn is None:
            raise RuntimeError("Python 执行器 IPC 未初始化")
        _executor_send(conn, {"kind": "execute", "code": code_action})
        deadline = (
            None
            if self.timeout_seconds is None
            else time.monotonic() + float(self.timeout_seconds)
        )
        while True:
            if deadline is None:
                wait_seconds = 0.2
            else:
                wait_seconds = min(0.2, deadline - time.monotonic())
                if wait_seconds <= 0:
                    self._terminate_process()
                    raise local_python_executor.ExecutionTimeoutError(
                        f"Code execution exceeded the maximum execution time of {self.timeout_seconds} seconds"
                    )
            if not conn.poll(wait_seconds):
                if self._process is None or not self._process.is_alive():
                    self._terminate_process()
                    raise RuntimeError("Python 执行器进程意外退出")
                continue
            try:
                message = _executor_recv(conn)
            except (EOFError, OSError, ValueError, RuntimeError) as exc:
                self._terminate_process()
                raise RuntimeError("Python 执行器进程意外退出") from exc
            kind = message.get("kind")
            if kind == "ready":
                process_group_id = message.get("process_group")
                if isinstance(process_group_id, int) and process_group_id > 1:
                    self._process_group_id = process_group_id
                continue
            if kind == "approval_request":
                callback = self._approval_callback
                decision = (
                    callback(message.get("request") or {})
                    if callback
                    else "reject"
                )
                _executor_send(
                    conn,
                    {"kind": "approval_response", "decision": decision},
                )
                if self.timeout_seconds is not None:
                    deadline = time.monotonic() + float(self.timeout_seconds)
                continue
            if kind == "tool_request":
                tool_started = time.monotonic()
                self._dispatch_child_tool_request(message, conn)
                if deadline is not None:
                    deadline += max(0.0, time.monotonic() - tool_started)
                continue
            if kind == "stdout_chunk":
                cb = self._stdout_callback
                if cb:
                    with suppress(Exception):
                        cb(str(message.get("text") or ""))
                continue
            if kind == "orchestration":
                callback = self._orchestration_callback
                if callback:
                    with suppress(Exception):
                        callback(message.get("record") or {})
                continue
            if kind == "result":
                self._apply_state(message.get("state"))
                return CodeOutput(
                    output=message.get("output"),
                    logs=str(message.get("logs") or ""),
                    is_final_answer=bool(message.get("is_final_answer")),
                )
            if kind == "error":
                self._apply_state(message.get("state"))
                error_type = str(message.get("error_type") or "RuntimeError")
                error_class = getattr(
                    local_python_executor,
                    error_type,
                    RuntimeError,
                )
                if not isinstance(error_class, type) or not issubclass(
                    error_class,
                    Exception,
                ):
                    error_class = RuntimeError
                raise error_class(str(message.get("error") or "Python 执行失败"))

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._terminate_process()


def _nsjail_send(sock: socket.socket, message: dict[str, Any]) -> None:
    payload = encode_message(message, MAX_EXECUTOR_IPC_BYTES)
    sock.sendall(struct.pack("!I", len(payload)) + payload)


def _nsjail_read_exact(
    sock: socket.socket,
    size: int,
    deadline: float | None = None,
) -> bytes:
    chunks: list[bytes] = []
    remaining = size
    while remaining:
        if deadline is not None:
            wait = deadline - time.monotonic()
            if wait <= 0:
                raise TimeoutError("nsjail worker RPC 读取超时")
            readable, _, _ = select.select([sock], [], [], wait)
            if not readable:
                raise TimeoutError("nsjail worker RPC 读取超时")
        chunk = sock.recv(remaining)
        if not chunk:
            raise EOFError("nsjail worker 已断开 RPC")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _nsjail_recv(
    sock: socket.socket,
    timeout: float | None = None,
) -> dict[str, Any] | None:
    deadline = None
    if timeout is not None:
        wait = max(0.0, timeout)
        readable, _, _ = select.select([sock], [], [], wait)
        if not readable:
            return None
        deadline = time.monotonic() + max(wait, 5.0)
    header = _nsjail_read_exact(sock, 4, deadline=deadline)
    size = struct.unpack("!I", header)[0]
    if size > MAX_EXECUTOR_IPC_BYTES:
        raise RuntimeError("nsjail worker IPC 消息超过安全上限")
    return decode_message(
        _nsjail_read_exact(sock, size, deadline=deadline),
        MAX_EXECUTOR_IPC_BYTES,
    )


def _nsjail_lifetime_seconds(step_timeout_seconds: float | None) -> int:
    raw = get_env(
        "NSJAIL_MAX_LIFETIME_SECONDS",
        default=str(DEFAULT_NSJAIL_MAX_LIFETIME_SECONDS),
    )
    try:
        value = int(str(raw).strip())
    except ValueError:
        raise RuntimeError(
            "TC_STUDIO_NSJAIL_MAX_LIFETIME_SECONDS 必须是整数秒",
        ) from None
    minimum = (
        int(
            math.ceil(
                float(
                    step_timeout_seconds
                    or DEFAULT_CODE_EXECUTION_TIMEOUT_SECONDS,
                ),
            ),
        )
        + 5
    )
    if value < minimum:
        raise RuntimeError(
            "TC_STUDIO_NSJAIL_MAX_LIFETIME_SECONDS 不能小于单步执行上限加 5 秒"
            f"（{minimum} 秒）",
        )
    return value


class NsJailPythonExecutor(PythonExecutor):
    """Run the AST evaluator in a separate nsjail process with RPC tools."""

    def __init__(
        self,
        additional_authorized_imports: list[str],
        max_print_outputs_length: int | None = None,
        timeout_seconds: float | None = DEFAULT_CODE_EXECUTION_TIMEOUT_SECONDS,
    ):
        if os.name != "posix" or not sys.platform.startswith("linux"):
            raise RuntimeError("nsjail 执行器只支持 Linux 部署")
        self.nsjail_path = get_env("NSJAIL_BIN") or shutil.which("nsjail")
        if not self.nsjail_path:
            raise RuntimeError("未找到 nsjail；生产环境拒绝回退到进程内执行器")
        self.rootfs = get_env("NSJAIL_ROOT")
        if not self.rootfs or not os.path.isdir(self.rootfs):
            raise RuntimeError(
                "TC_STUDIO_NSJAIL_ROOT 未配置或目录不存在，拒绝启动 nsjail worker",
            )
        self.seccomp_policy = get_env("NSJAIL_SECCOMP_POLICY")
        if not self.seccomp_policy or not os.path.isfile(self.seccomp_policy):
            raise RuntimeError(
                "TC_STUDIO_NSJAIL_SECCOMP_POLICY 未配置，拒绝启动无 seccomp 的 worker",
            )
        self.additional_authorized_imports = list(additional_authorized_imports)
        self.max_print_outputs_length = max_print_outputs_length
        self.timeout_seconds = timeout_seconds
        self.lifetime_seconds = _nsjail_lifetime_seconds(timeout_seconds)
        self.state: dict[str, Any] = {"__name__": "__main__"}
        self.static_tools: dict[str, Any] | None = None
        self.custom_tools: dict[str, Any] = {}
        self.additional_functions: dict[str, Any] = {}
        self._tools: dict[str, Any] = {}
        self._process: subprocess.Popen[bytes] | None = None
        self._socket: socket.socket | None = None
        self._lifecycle_lock = threading.RLock()
        self._closed = False
        self._approval_callback: Any | None = None
        self._orchestration_callback: Any | None = None
        self._file_broker = FileCapabilityBroker()

    def approval_requester(self, callback: Any | None) -> Any | None:
        self._approval_callback = callback
        return callback

    def orchestration_recorder(self, callback: Any | None) -> Any | None:
        self._orchestration_callback = callback
        return callback

    def send_variables(self, variables: dict[str, Any]) -> None:
        self.state.update(variables)
        if (
            self._socket is not None
            and self._process is not None
            and self._process.poll() is None
        ):
            _nsjail_send(
                self._socket,
                {
                    "kind": "variables",
                    "variables": _executor_state_snapshot(variables),
                },
            )

    def send_tools(self, tools: dict[str, Any]) -> None:
        self._tools = dict(tools)
        self.static_tools = {**tools, **self.additional_functions}
        if self._process is not None and self._process.poll() is None:
            self._send_init()
        else:
            self._ensure_worker()

    def _send_init(self) -> None:
        if self._socket is None:
            raise RuntimeError("nsjail worker RPC 未初始化")
        _nsjail_send(
            self._socket,
            {
                "kind": "init",
                "tool_names": list(self._tools),
                "function_names": list(self.additional_functions),
                "state": _executor_state_snapshot(self.state),
            },
        )
        ready = _nsjail_recv(self._socket, timeout=5.0)
        if not ready or ready.get("kind") != "initialized":
            self._terminate_process()
            raise RuntimeError("nsjail worker 初始化失败")

    def _nsjail_command(self, child_fd: int, repo_root: str) -> list[str]:
        python_path = get_env("NSJAIL_PYTHON", default="/usr/bin/python3")
        lifetime = str(self.lifetime_seconds)
        return [
            self.nsjail_path,
            "--mode",
            "o",
            "--quiet",
            "--pass_fd",
            str(child_fd),
            "--iface_no_lo",
            "--disable_proc",
            "--time_limit",
            lifetime,
            "--rlimit_cpu",
            lifetime,
            "--rlimit_as",
            get_env("NSJAIL_RLIMIT_AS_MB", default="1024"),
            "--rlimit_nofile",
            get_env("NSJAIL_RLIMIT_NOFILE", default="256"),
            "--rlimit_nproc",
            get_env("NSJAIL_RLIMIT_NPROC", default="32"),
            "--tmpfsmount",
            "/tmp",
            "--seccomp_policy",
            self.seccomp_policy,
            "--chroot",
            self.rootfs,
            "--tmpfsmount",
            "/app",
            "--bindmount_ro",
            f"{os.path.join(repo_root, 'core', 'agent')}:/app/core/agent",
            "--cwd",
            "/app",
            "--env",
            "PYTHONPATH=/app",
            "--env",
            "PYTHONUNBUFFERED=1",
            "--",
            python_path,
            "-m",
            "core.agent.nsjail_worker",
            "--fd",
            str(child_fd),
            "--imports-json",
            json.dumps(self.additional_authorized_imports, ensure_ascii=False),
        ]

    def _ensure_worker(self) -> None:
        with self._lifecycle_lock:
            self._start_worker()
            if _executor_cancelled(self):
                self._terminate_process()
                raise RuntimeError(
                    "nsjail Python 执行器已关闭或任务已取消",
                )

    def _start_worker(self) -> None:
        if _executor_cancelled(self):
            raise RuntimeError("nsjail Python 执行器已关闭")
        if self._process is not None and self._process.poll() is None:
            return
        repo_root = os.path.abspath(
            os.path.join(os.path.dirname(__file__), "..", ".."),
        )
        child, parent = socket.socketpair()
        child_fd = child.fileno()
        child.set_inheritable(True)
        command = self._nsjail_command(child_fd, repo_root)
        try:
            process = subprocess.Popen(
                command,
                cwd=repo_root,
                env={
                    "PATH": os.environ.get("PATH", ""),
                    "PYTHONPATH": repo_root,
                    "PYTHONUNBUFFERED": "1",
                },
                pass_fds=(child_fd,),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except Exception:
            child.close()
            parent.close()
            raise
        child.close()
        self._socket = parent
        self._process = process
        try:
            ready = _nsjail_recv(parent, timeout=5.0)
            if not ready or ready.get("kind") != "ready":
                raise RuntimeError("nsjail worker 未就绪")
            if self.static_tools is not None:
                self._send_init()
        except Exception:
            self._terminate_process()
            raise

    def _dispatch_capability(self, message: dict[str, Any]) -> Any:
        if _executor_cancelled(self):
            raise RuntimeError(
                "nsjail Python 执行器已关闭或任务已取消",
            )
        name = str(message.get("name") or "")
        args = message.get("args") or []
        kwargs = message.get("kwargs") or {}
        if not isinstance(args, list) or not isinstance(kwargs, dict):
            raise ValueError("RPC capability 参数格式无效")
        kind = message.get("kind")
        if kind == "function_call" and name == FILE_OPERATION:
            return self._file_broker.call(*args, **kwargs)
        if kind == "function_call" and name in self.additional_functions:
            active_process = getattr(self, "_process", None)
            with capability_cancellation(
                lambda: getattr(self, "_closed", True)
                or getattr(self, "_process", None) is not active_process,
            ):
                value = self.additional_functions[name](*args, **kwargs)
            return self._file_broker.register(value) if name == "open" else value
        if kind == "tool_call" and name in self._tools:
            tool = self._tools[name]
            active_process = getattr(self, "_process", None)
            with capability_cancellation(
                lambda: getattr(self, "_closed", True)
                or getattr(self, "_process", None) is not active_process,
            ):
                return tool(*args, **kwargs)
        raise RuntimeError(
            f"nsjail worker 请求了未注册能力或类型不匹配: {name}",
        )

    def _terminate_process(self) -> None:
        with self._lifecycle_lock:
            self._stop_worker()

    def _stop_worker(self) -> None:
        self._file_broker.close_all()
        process = self._process
        self._process = None
        sock = self._socket
        self._socket = None
        if sock is not None:
            with suppress(Exception):
                sock.close()
        if process is None:
            return
        if process.poll() is None:
            with suppress(OSError):
                os.killpg(process.pid, signal.SIGTERM)
            with suppress(Exception):
                process.terminate()
            try:
                process.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                with suppress(OSError):
                    os.killpg(process.pid, signal.SIGKILL)
                with suppress(Exception):
                    process.kill()
                with suppress(Exception):
                    process.wait(timeout=0.5)
        else:
            with suppress(Exception):
                process.wait(timeout=0.1)

    def terminate(self) -> None:
        self.close()

    def __call__(self, code_action: str) -> CodeOutput:
        self._ensure_worker()
        if _executor_cancelled(self):
            raise RuntimeError(
                "nsjail Python 执行器已关闭或任务已取消",
            )
        if self._socket is None:
            raise RuntimeError("nsjail worker RPC 未初始化")
        _nsjail_send(
            self._socket,
            {"kind": "execute", "code": code_action},
        )
        deadline = (
            None
            if self.timeout_seconds is None
            else time.monotonic() + float(self.timeout_seconds)
        )
        while True:
            if deadline is None:
                wait = 0.2
            else:
                wait = min(0.2, deadline - time.monotonic())
                if wait <= 0:
                    self._terminate_process()
                    raise local_python_executor.ExecutionTimeoutError(
                        f"Code execution exceeded the maximum execution time of {self.timeout_seconds} seconds",
                    )
            try:
                message = _nsjail_recv(self._socket, timeout=wait)
            except (EOFError, OSError, TimeoutError, ValueError, RuntimeError) as exc:
                self._terminate_process()
                if isinstance(exc, TimeoutError):
                    raise local_python_executor.ExecutionTimeoutError(
                        f"Code execution exceeded the maximum execution time of {self.timeout_seconds} seconds",
                    ) from exc
                raise RuntimeError(
                    "nsjail worker 进程通信异常或意外退出",
                ) from exc
            if message is None:
                if self._process is None or self._process.poll() is not None:
                    self._terminate_process()
                    raise RuntimeError("nsjail worker 进程意外退出")
                continue
            kind = message.get("kind")
            if kind in {"tool_call", "function_call"}:
                tool_started = time.monotonic()
                try:
                    response = {
                        "kind": "response",
                        "ok": True,
                        "value": self._dispatch_capability(message),
                    }
                except Exception as exc:
                    response = {
                        "kind": "response",
                        "ok": False,
                        "error": str(exc),
                    }
                finally:
                    if deadline is not None:
                        deadline += max(
                            0.0,
                            time.monotonic() - tool_started,
                        )
                sock = self._socket
                try:
                    if sock is None:
                        raise BrokenPipeError("nsjail worker RPC 已关闭")
                    try:
                        _nsjail_send(sock, response)
                    except ValueError as exc:
                        _nsjail_send(
                            sock,
                            {
                                "kind": "response",
                                "ok": False,
                                "error": str(exc),
                            },
                        )
                except (OSError, ValueError) as exc:
                    self._terminate_process()
                    name = str(message.get("name") or "")
                    raise RuntimeError(
                        f"代码沙箱在能力调用「{name}」返回结果前已退出，"
                        "下一步会自动重启；该调用可能已经执行，"
                        "不要直接重试写操作，请先查询确认结果。",
                    ) from exc
                continue
            if kind == "result":
                self._apply_state(message.get("state"))
                return CodeOutput(
                    output=message.get("output"),
                    logs=str(message.get("logs") or ""),
                    is_final_answer=bool(message.get("is_final_answer")),
                )
            if kind == "error":
                self._apply_state(message.get("state"))
                error_type = str(message.get("error_type") or "RuntimeError")
                error_class = getattr(
                    local_python_executor,
                    error_type,
                    RuntimeError,
                )
                if not isinstance(error_class, type) or not issubclass(
                    error_class,
                    Exception,
                ):
                    error_class = RuntimeError
                raise error_class(str(message.get("error") or "Python 执行失败"))

    def _apply_state(self, snapshot: Any) -> None:
        if isinstance(snapshot, dict):
            self.state.update(snapshot)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if (
            self._socket is not None
            and self._process is not None
            and self._process.poll() is None
        ):
            with suppress(Exception):
                _nsjail_send(self._socket, {"kind": "close"})
        self._terminate_process()


def _create_code_executor(
    additional_authorized_imports: list[str],
    *,
    max_print_outputs_length: int | None = None,
    timeout_seconds: float | None = DEFAULT_CODE_EXECUTION_TIMEOUT_SECONDS,
) -> PythonExecutor:
    """Select the execution boundary without silently weakening production."""
    mode = (
        get_env("CODE_EXECUTOR_MODE", default="fork") or "fork"
    ).strip().lower()
    app_env = (
        get_env("APP_ENV", default="development") or "development"
    ).strip().lower()
    production = app_env in {"production", "prod", "staging"}
    linux_host = os.name == "posix" and sys.platform.startswith("linux")
    if mode not in {"fork", "spawn", "nsjail"}:
        raise RuntimeError(
            "TC_STUDIO_CODE_EXECUTOR_MODE 必须为 fork 或 nsjail；非 Linux 可额外使用 spawn",
        )
    allow_unconfined = (
        get_env("ALLOW_UNCONFINED_CODE_EXECUTOR", default="") or ""
    ).strip().lower() in {"1", "true", "yes", "on"}
    if production and linux_host and mode != "nsjail" and not allow_unconfined:
        raise RuntimeError(
            "Linux 生产环境必须设置 TC_STUDIO_CODE_EXECUTOR_MODE=nsjail "
            "，或显式设置 TC_STUDIO_ALLOW_UNCONFINED_CODE_EXECUTOR=true",
        )
    if production and mode in {"fork", "spawn"} and (
        not linux_host or allow_unconfined
    ):
        logging.getLogger(__name__).warning(
            "生产环境使用受控 spawn/RPC executor；该路径不提供 nsjail 的 OS 级隔离，"
            "仅适用于已评估风险的受信部署，不得将其宣称为 seccomp、namespace 或 rootfs 沙箱",
        )
    executor_type = (
        NsJailPythonExecutor if mode == "nsjail" else KillablePythonExecutor
    )
    executor_kwargs: dict[str, Any] = {
        "max_print_outputs_length": max_print_outputs_length,
        "timeout_seconds": timeout_seconds,
    }
    if mode in {"fork", "spawn"}:
        executor_kwargs["force_spawn"] = mode == "spawn" or (
            production and (not linux_host or allow_unconfined)
        )
    return executor_type(additional_authorized_imports, **executor_kwargs)


__all__ = [
    "DEFAULT_CODE_EXECUTION_TIMEOUT_SECONDS",
    "DEFAULT_NSJAIL_MAX_LIFETIME_SECONDS",
    "KillablePythonExecutor",
    "MAX_EXECUTOR_IPC_BYTES",
    "MAX_EXECUTOR_STATE_BYTES",
    "NsJailPythonExecutor",
    "_ChildRpcProxy",
    "_create_code_executor",
    "_executor_cancelled",
    "_executor_recv",
    "_executor_send",
    "_executor_state_snapshot",
    "_executor_wire_value",
    "_install_local_executor_safety_limits",
    "_install_sandbox_scope",
    "_killable_executor_worker",
    "_nsjail_lifetime_seconds",
    "_nsjail_read_exact",
    "_nsjail_recv",
    "_nsjail_send",
    "_prepare_worker_lifecycle",
    "_set_linux_parent_death_signal",
    "_spawn_executor_worker",
    "_terminate_worker_group",
    "_watch_parent_liveness",
    "_windows_assign_kill_on_close_job",
    "_windows_close_job",
    "MAX_SANDBOX_FOR_ITERATIONS",
]
