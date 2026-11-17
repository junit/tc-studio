"""Private, fenced synthetic test records over immutable skill versions.

Creating a record does not run code. Execution is an explicit second request;
only the case digest is persisted, and supplied cases must match that digest.
"""

from __future__ import annotations

import hashlib
import json
import time
from typing import Any, Callable
import uuid

from core.runtime_context import AuthScope
from .store import ExtensionConflict, ExtensionNotFound, ExtensionPermissionError, ExtensionStore, encode, scope_values

RESERVATION_BYTES = 32 * 1024
RUN_TTL = 90


def digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def resource_key(target: dict) -> str:
    if target["kind"] == "skill_package":
        return digest(["skill_package", target["asset_id"]])
    return digest(["script_skill", target["bot_id"], target["name"]])


def runtime_for(target: dict) -> dict:
    if target.get("executor") == "container":
        from .container_validation import runtime_fingerprint
        return runtime_fingerprint(target["script"])
    from .validation_runner import runtime_fingerprint
    return runtime_fingerprint()


def confirmation_digest(job: dict) -> str:
    payload = job["payload"]
    return digest([job["id"], payload["target"], payload["suite_digest"], payload["runtime"]])


def public_record(job: dict) -> dict:
    payload = job["payload"]
    state = job["state"]
    if state in {"queued", "running"} and (job["lease_until"] or 0) <= time.time():
        state = "interrupted"
    result = job.get("result") if state in {"succeeded", "failed"} else None
    return {"id": job["id"], "state": state, "target": payload["target"], "suite_digest": payload["suite_digest"],
            "runtime": payload["runtime"], "created_at": job["created_at"], "updated_at": job["updated_at"],
            "result": result if isinstance(result, dict) and "status" in result else None,
            "confirmation_digest": confirmation_digest(job) if payload["target"].get("executor") == "container" and state == "queued" else None,
             "can_cancel": state in {"queued", "running"}, "naming_migration": bool(payload.get("naming_migration")),
             "scope": "synthetic"}


class SkillValidations:
    def __init__(self, store: ExtensionStore):
        self.store = store

    def begin(self, scope: AuthScope, target: dict, cases: list[dict]) -> dict:
        from .validation_runner import validate_cases

        checked = validate_cases(cases)
        payload = {"target": target, "resource_key": resource_key(target), "suite_digest": digest(checked),
                   "runtime": runtime_for(target)}
        job_id = uuid.uuid4().hex
        # A fixed bounded result reservation guarantees a completed test can be
        # recorded at the metadata limit. It contains no user cases or secrets.
        reservation = encode({"reservation": " " * RESERVATION_BYTES})
        with self.store.connection(write=True) as connection:
            now = time.time()
            connection.execute(
                "UPDATE extension_jobs SET state='failed',result_json=NULL,error_code='worker_lost',updated_at=? "
                "WHERE operation='validation' AND state IN ('queued','running') AND lease_until<=?", (now, now),
            )
            total = connection.execute("SELECT count(*) FROM extension_jobs WHERE operation='validation' AND state IN ('queued','running')").fetchone()[0]
            personal = connection.execute(
                "SELECT count(*) FROM extension_jobs WHERE operation='validation' AND state IN ('queued','running') "
                "AND issuer=? AND tenant_id=? AND owner_subject=?", scope_values(scope),
            ).fetchone()[0]
            if total >= 8 or personal >= 1:
                raise ExtensionConflict("已有合成验证正在等待或执行，请取消或等待完成")
            connection.execute(
                "INSERT INTO extension_jobs(id,issuer,tenant_id,owner_subject,asset_id,operation,state,payload_json,result_json,lease_until,created_at,updated_at) "
                "VALUES(?,?,?,?,?,'validation','queued',?,?,?,?,?)",
                (job_id, *scope_values(scope), target.get("asset_id"), encode(payload), reservation, now + RUN_TTL, now, now),
            )
        return public_record(self.store.get_job(scope, job_id))

    def job(self, scope: AuthScope, job_id: str) -> dict:
        job = self.store.get_job(scope, job_id)
        if job["operation"] != "validation":
            raise ExtensionNotFound("技能验证记录不存在")
        return job

    def cancel(self, scope: AuthScope, job_id: str) -> dict:
        self.job(scope, job_id)
        self.store.cancel_job(scope, job_id)
        return public_record(self.job(scope, job_id))

    def history(self, scope: AuthScope, target: dict) -> dict:
        with self.store.connection() as connection:
            ids = [row[0] for row in connection.execute(
                "SELECT id FROM extension_jobs WHERE issuer=? AND tenant_id=? AND owner_subject=? "
                "AND operation='validation' AND json_extract(payload_json,'$.resource_key')=? "
                "ORDER BY created_at DESC,id DESC LIMIT 20", (*scope_values(scope), resource_key(target)),
            )]
        runtime_snapshots = {}

        def available_runtime(value):
            # One read-only history response uses one snapshot per executor
            # profile. Execution's live revocation/fingerprint checks below
            # remain fresh on every bounded poll.
            key = (value.get("executor", "python"), value.get("script") if value.get("executor") == "container" else None)
            if key in runtime_snapshots:
                return runtime_snapshots[key]
            try:
                current = runtime_for(value)
            except (ValueError, OSError):
                current = None
            runtime_snapshots[key] = current
            return current

        runtime = available_runtime(target)
        records = [public_record(self.job(scope, job_id)) for job_id in ids]
        for record in records:
            record["matches_target"] = not record["naming_migration"] and record["target"] == target
            record["matches_runtime"] = not record["naming_migration"] and record["runtime"] == available_runtime(record["target"])
        return {"records": records, "runtime": runtime, "limit": 20}

    def execute(self, scope: AuthScope, job_id: str, cases: list[dict],
                resolve: Callable[[dict], tuple[str | dict, dict, str]], check: Callable[[], None],
                runtime_confirmation: str | None = None, run_container: Callable | None = None) -> dict:
        from .validation_runner import run_validation, validate_cases

        checked = validate_cases(cases)
        job = self.job(scope, job_id)
        if job["state"] != "queued" or job["cancel_requested"] or (job["lease_until"] or 0) <= time.time():
            raise ExtensionConflict("验证已经执行、取消或过期，请创建新的验证")
        if digest(checked) != job["payload"]["suite_digest"]:
            raise ValueError("执行用例与已登记的验证不一致")
        container = job["payload"]["target"].get("executor") == "container"
        if container and (runtime_confirmation != confirmation_digest(job) or run_container is None):
            raise ExtensionPermissionError("容器合成验证需要确认本次版本、用例和运行时")
        check()
        code, schema, schema_format = resolve(job["payload"]["target"])
        if runtime_for(job["payload"]["target"]) != job["payload"]["runtime"]:
            raise ExtensionConflict("执行器已变更，请重新登记验证")
        # Imports may be resumed after a crash; synthetic executions may not.
        # Check expiry and queued state in the same write transaction as claim,
        # including time spent resolving/fingerprinting after the first check.
        lease = uuid.uuid4().hex
        with self.store.connection(write=True) as connection:
            now = time.time()
            claimed = connection.execute(
                "UPDATE extension_jobs SET state='running',lease_id=?,lease_until=?,updated_at=? WHERE id=? "
                "AND issuer=? AND tenant_id=? AND owner_subject=? AND operation='validation' "
                "AND state='queued' AND cancel_requested=0 AND lease_until>?",
                (lease, now + RUN_TTL, now, job_id, *scope_values(scope), now),
            )
            if not claimed.rowcount:
                raise ExtensionConflict("验证已执行、取消或过期，请创建新的验证")
        next_check = 0.0
        revoked = False

        def cancelled(*, force=False):
            nonlocal next_check, revoked
            if revoked:
                return True
            if not force and time.monotonic() < next_check:
                return False
            next_check = time.monotonic() + 0.1
            current = self.job(scope, job_id)
            if (current["cancel_requested"] or current["state"] != "running" or current["lease_id"] != lease
                    or (current["lease_until"] or 0) <= time.time()):
                revoked = True
                return True
            try:
                check()
                resolve(job["payload"]["target"])
                if runtime_for(job["payload"]["target"]) != job["payload"]["runtime"]:
                    revoked = True
            except (ValueError, PermissionError):
                revoked = True
            return revoked

        def stop_owned():
            # A stale worker must not cancel or clear a replacement owner's
            # result. An expired lease may only stop its own execution.
            with self.store.connection(write=True) as connection:
                connection.execute(
                    "UPDATE extension_jobs SET state='cancelled',cancel_requested=1,result_json=NULL,lease_until=NULL,updated_at=? "
                    "WHERE id=? AND issuer=? AND tenant_id=? AND owner_subject=? AND operation='validation' "
                    "AND state='running' AND lease_id=?", (time.time(), job_id, *scope_values(scope), lease),
                )

        try:
            if container:
                result = run_container(code, checked, cancelled, job["payload"]["runtime"])
            else:
                result = run_validation(code, checked, schema=schema, schema_format=schema_format, cancelled=cancelled)
            # A last check fences a deletion/revocation after the last worker
            # response. Results never certify a now-inaccessible target.
            if cancelled(force=True) or revoked or result["status"] == "cancelled":
                stop_owned()
            else:
                self.store.finish_job(scope, job_id, lease, result=result,
                                      error_code=None if result["status"] == "passed" else "validation_failed")
        except BaseException:
            current = self.job(scope, job_id)
            if current["state"] == "running" and current["lease_id"] == lease:
                if (current["lease_until"] or 0) <= time.time():
                    stop_owned()
                else:
                    try:
                        self.store.finish_job(scope, job_id, lease, result={"status": "failed", "cases": []}, error_code="execution_failed")
                    except ExtensionConflict:
                        pass
            raise
        return public_record(self.job(scope, job_id))
