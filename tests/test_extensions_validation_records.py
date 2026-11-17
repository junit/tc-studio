import multiprocessing
import time

import pytest

from core.extensions.store import ExtensionConflict, ExtensionNotFound, ExtensionStore
from core.extensions.validations import SkillValidations
from core.runtime_context import AuthScope


ALICE = AuthScope("https://issuer.test", "tenant", "alice")
CASES = [{"name": "synthetic", "arguments": {}, "expected": 1}]


def _begin_competing(path, target, ready, go, results):
    validations = SkillValidations(ExtensionStore(path))
    ready.put(True)
    if not go.wait(15):
        raise RuntimeError("coordination timeout")
    try:
        validations.begin(ALICE, target, CASES)
        results.put("created")
    except ExtensionConflict:
        results.put("busy")


@pytest.fixture
def records(tmp_path):
    store = ExtensionStore(str(tmp_path / "facts.db"))
    asset = store.save_asset(ALICE, kind="skill_package", name="shared", config={}, visibility="shared", admin=True)
    target = {"kind": "skill_package", "asset_id": asset["id"], "version_id": "synthetic-version", "digest": "a" * 64,
              "script": "scripts/run.py", "code_digest": "b" * 64}
    return store, SkillValidations(store), target


def test_real_process_validation_capacity_is_reserved_once_per_identity(records):
    store, _validations, target = records
    context = multiprocessing.get_context("spawn")
    ready, results, go = context.Queue(), context.Queue(), context.Event()
    workers = [context.Process(target=_begin_competing, args=(store.path, target, ready, go, results)) for _ in range(2)]
    try:
        for worker in workers:
            worker.start()
        assert ready.get(timeout=15) and ready.get(timeout=15)
        go.set()
        assert sorted([results.get(timeout=15), results.get(timeout=15)]) == ["busy", "created"]
        for worker in workers:
            worker.join(10)
            assert worker.exitcode == 0
    finally:
        go.set()
        for worker in workers:
            if worker.is_alive():
                worker.kill()
            worker.join(5)


def test_shared_skill_validation_history_remains_private_and_version_runtime_bound(records, monkeypatch):
    store, validations, target = records
    job = validations.begin(ALICE, target, CASES)
    assert validations.history(ALICE, target)["records"][0]["matches_target"]
    changed = {**target, "script": "scripts/other.py"}
    assert not validations.history(ALICE, changed)["records"][0]["matches_target"]
    for scope in [AuthScope(ALICE.issuer, ALICE.tenant_id, "bob"), AuthScope("other", ALICE.tenant_id, ALICE.subject), AuthScope(ALICE.issuer, "other", ALICE.subject)]:
        assert validations.history(scope, target)["records"] == []
        with pytest.raises(ExtensionNotFound):
            validations.cancel(scope, job["id"])
    import core.extensions.validation_runner as runner
    runtime = {**runner.runtime_fingerprint(), "policy_digest": "c" * 64}
    monkeypatch.setattr(runner, "runtime_fingerprint", lambda: runtime)
    assert not validations.history(ALICE, target)["records"][0]["matches_runtime"]
    before = store.storage_usage(ALICE)["personal"]["metadata_bytes"]
    validations.cancel(ALICE, job["id"])
    assert store.storage_usage(ALICE)["personal"]["metadata_bytes"] < before - 32000


def test_expired_validation_does_not_execute_or_hold_capacity_and_old_lease_is_fenced(records):
    store, validations, target = records
    job = validations.begin(ALICE, target, CASES)
    lease = store.claim_job(ALICE, job["id"], ttl=1)
    with store.connection(write=True) as connection:
        connection.execute("UPDATE extension_jobs SET lease_until=? WHERE id=?", (time.time() - 1, job["id"]))
    assert validations.history(ALICE, target)["records"][0]["state"] == "interrupted"
    next_job = validations.begin(ALICE, target, CASES)
    assert next_job["id"] != job["id"]
    expired = store.get_job(ALICE, job["id"])
    assert expired["state"] == "failed" and expired["result"] is None
    with pytest.raises(ExtensionConflict):
        store.finish_job(ALICE, job["id"], lease, result={"status": "passed"})


def test_validation_cannot_begin_at_quota_limit_before_any_worker_runs(records):
    from dataclasses import replace
    from core.extensions.quotas import ExtensionQuotaExceeded

    store, validations, target = records
    store.quota_policy = replace(store.quota_policy, personal_metadata_bytes=1024)
    with pytest.raises(ExtensionQuotaExceeded):
        validations.begin(ALICE, target, CASES)
    assert validations.history(ALICE, target)["records"] == []


def test_expiry_during_resolution_is_checked_in_the_claim_transaction(records, monkeypatch):
    store, validations, target = records
    job = validations.begin(ALICE, target, CASES)

    def resolve(_target):
        with store.connection(write=True) as connection:
            connection.execute("UPDATE extension_jobs SET lease_until=? WHERE id=?", (time.time() - 1, job["id"]))
        return "result = 1", {}, "description-map"

    def unexpected(*_args, **_kwargs):
        pytest.fail("expired validation must not start a worker")

    monkeypatch.setattr("core.extensions.validation_runner.run_validation", unexpected)
    with pytest.raises(ExtensionConflict, match="过期"):
        validations.execute(ALICE, job["id"], CASES, resolve=resolve, check=lambda: None)
    assert validations.history(ALICE, target)["records"][0]["state"] == "interrupted"
