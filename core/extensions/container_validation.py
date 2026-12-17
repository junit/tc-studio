"""Synthetic JSON checks through the deployment-owned container executor.

This module never publishes artifacts, installs a skill or grants Agent consent.
Only bounded summaries are returned; cases, output and errors remain ephemeral.
"""

from __future__ import annotations

from functools import lru_cache
import hashlib
from pathlib import Path
import platform
import time

import anyio

from . import script_runtime
from .validation_runner import _case_result, _cancel_error, _json_bytes, _json_equal, validate_cases

CASE_TIMEOUT = 5.0
TOTAL_TIMEOUT = 18.0
RESULT_BYTES = 32 * 1024
SANDBOX = "controlled-container-synthetic-v1"


@lru_cache(maxsize=1)
def _container_source_digest() -> bytes:
    policy = hashlib.sha256()
    for name in ("container_validation.py", "validation_runner.py", "script_runtime.py", "script_worker.py",
                 "validations.py", "skill_review.py", "bundles.py", "work_limits.py", "stdio.py"):
        data = Path(__file__).with_name(name).read_bytes()
        policy.update(name.encode() + b"\0" + str(len(data)).encode() + b"\0" + data)
    return policy.digest()


def runtime_fingerprint(script: str) -> dict:
    profile = script_runtime.profile_for(script)
    policy = hashlib.sha256(_container_source_digest())
    limits = [CASE_TIMEOUT, TOTAL_TIMEOUT, RESULT_BYTES, script_runtime.MAX_PACKAGE, script_runtime.MAX_WIRE]
    policy.update(_json_bytes([profile.fingerprint(), limits], 4096))
    return {"sandbox": SANDBOX, "python": platform.python_version(), "implementation": platform.python_implementation(),
            "profile": profile.id, "label": profile.label, "profile_fingerprint": profile.fingerprint(),
            "policy_digest": policy.hexdigest(), "script_timeout_seconds": profile.timeout,
            "case_timeout_seconds": CASE_TIMEOUT, "total_timeout_seconds": TOTAL_TIMEOUT}


def run_validation(service, scope, version: dict, script: str, cases: list[dict], *, runtime: dict, cancelled) -> dict:
    """Each case gets a fresh container and the Agent's shared execution budget.

    The 5s case / 18s scheduling budget includes inspect/start. Executor cleanup
    is shielded and bounded separately (up to 12s); no subsequent case starts
    after the scheduling deadline. A failure never triggers a retry.
    """
    checked = validate_cases(cases)
    profile = script_runtime.profile_for(script)
    started = time.monotonic()
    deadline = started + TOTAL_TIMEOUT

    def stopped():
        if _cancel_error(cancelled):
            return True
        try:
            return runtime_fingerprint(script) != runtime
        except (ValueError, OSError):
            return True

    def guard():
        if stopped():
            raise PermissionError("合成验证已取消或执行权限已变更")

    async def execute():
        results = []
        for case in checked:
            at = time.monotonic()
            remaining = deadline - at
            error = "cancelled" if stopped() else "timeout" if remaining <= 0 else None
            actual_digest, artifacts = None, None
            if error is None:
                try:
                    with anyio.fail_after(min(CASE_TIMEOUT, remaining)):
                        output = await script_runtime.execute_script(
                            service, scope, version, script, case["arguments"], profile, guard=guard,
                        )
                    guard()
                    try:
                        payload = _json_bytes(output["result"], RESULT_BYTES)
                        matched = _json_equal(output["result"], case["expected"])
                    except (ValueError, TypeError, OverflowError, RecursionError, UnicodeError, MemoryError):
                        error = "unsupported_result"
                    else:
                        actual_digest = hashlib.sha256(payload).hexdigest()
                        error = None if matched else "result_mismatch"
                        artifacts = {"count": len(output["artifacts"]), "bytes": sum(len(data) for _, data in output["artifacts"])}
                    # Do not retain names, contents or stdout between cases.
                    del output
                except TimeoutError:
                    error = "timeout"
                except Exception:
                    error = "runtime_error"
                if stopped():
                    error, actual_digest, artifacts = "cancelled", None, None
            item = _case_result(case["name"], error, at, actual_digest)
            if artifacts is not None:
                item["artifacts"] = artifacts
            results.append(item)
        status = "cancelled" if any(item["status"] == "cancelled" for item in results) else (
            "passed" if all(item["status"] == "passed" for item in results) else "failed")
        return {"status": status, "cases": results, "runtime": runtime, "scope": "synthetic-only",
                "duration_ms": max(0, round((time.monotonic() - started) * 1000))}

    return anyio.run(execute)
