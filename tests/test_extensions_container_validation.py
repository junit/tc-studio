"""Real local protocol/process checks, not a claim of Docker isolation."""

from concurrent.futures import ThreadPoolExecutor
import json
import multiprocessing
import os
import shutil
import time

import pytest

from core.extensions import container_validation as runner
from core.extensions.bundles import BundleStore
from core.extensions.service import ExtensionService
from core.extensions.skill_review import skill_package_target
from core.extensions.store import ExtensionConflict, ExtensionNotFound, ExtensionPermissionError, ExtensionStore
from core.extensions.validations import SkillValidations
from core.runtime_context import AuthScope
from test_extensions_script_runtime import fake_docker, profile

ALICE = AuthScope("https://issuer.test", "tenant", "alice")
CASES = [{"name": "synthetic", "arguments": {}, "expected": {"ok": True}}]


@pytest.fixture
def checks(tmp_path, monkeypatch):
    monkeypatch.setenv("TC_STUDIO_SKILL_DOCKER_ENABLED", "true")
    monkeypatch.setenv("TC_STUDIO_SKILL_RUNTIME_PROFILES", json.dumps([profile(timeout=20)]))
    service = ExtensionService(ExtensionStore(tmp_path / "facts.db"), BundleStore(tmp_path / "blobs"))
    imported = service.import_files(ALICE, [
        ("SKILL.md", b"---\nname: synthetic\ndescription: container checks\n---\nInstructions\n"),
        ("scripts/run.sh", b"read -r input\nprintf '{\"ok\":true}\\n'\nprintf 'synthetic' > \"$TC_STUDIO_OUTPUT_DIR/private.txt\"\n"),
        ("scripts/next.sh", b"printf '2\\n'\n"),
        ("scripts/invalid.sh", b"printf 'not-json\\n'\n"),
        ("scripts/other.py", b"result = 1\n"),
        ("scripts/outside.xyz", b"unconfigured"),
        ("references/data.txt", b"synthetic"),
    ])
    asset, version = imported["asset"], imported["version"]
    target, source, _schema, _format = skill_package_target(service, ALICE, asset["id"], version["id"], "scripts/run.sh")
    return service, SkillValidations(service.store), target, source


def execute(checks, cases=CASES, *, job=None, check=lambda: None):
    service, validations, target, _source = checks
    job = job or validations.begin(ALICE, target, cases)

    def resolve(expected):
        current = skill_package_target(service, ALICE, expected["asset_id"], expected["version_id"], expected["script"])
        if current[0] != expected:
            raise ExtensionConflict("target changed")
        return current[1:]

    return validations.execute(ALICE, job["id"], cases, resolve=resolve, check=check,
                               runtime_confirmation=job["confirmation_digest"],
                               run_container=lambda source, checked, cancelled, runtime: runner.run_validation(
                                   service, ALICE, source, target["script"], checked, runtime=runtime, cancelled=cancelled))


def commands(audit):
    return [json.loads(line)["args"] for line in audit.read_text().splitlines()] if audit.exists() else []


def test_registration_does_not_execute_and_confirmation_is_per_job_suite_and_runtime(checks, tmp_path, monkeypatch):
    _service, validations, target, source = checks
    audit = fake_docker(tmp_path, monkeypatch)
    job = validations.begin(ALICE, target, CASES)
    assert job["confirmation_digest"] and commands(audit) == []
    assert job["runtime"]["profile"] == "bash"
    for token in (None, "0" * 64):
        with pytest.raises(ExtensionPermissionError, match="确认"):
            validations.execute(ALICE, job["id"], CASES, resolve=lambda _: (source, {}, "container-stdio-json-v1"),
                                check=lambda: None, runtime_confirmation=token, run_container=lambda *_: pytest.fail("must not execute"))
    with pytest.raises(ValueError, match="用例"):
        execute(checks, [{**CASES[0], "expected": 2}], job=job)
    validations.cancel(ALICE, job["id"])
    second = validations.begin(ALICE, target, CASES)
    assert second["confirmation_digest"] != job["confirmation_digest"]
    assert commands(audit) == []


def test_local_containers_get_fresh_workspaces_and_private_bounded_summaries(checks, tmp_path, monkeypatch, capfd):
    service, validations, target, _source = checks
    audit = fake_docker(tmp_path, monkeypatch)
    cases = [{**CASES[0], "name": f"case-{i}", "arguments": {"private": "SYNTHETIC-PRIVATE-INPUT"}} for i in range(2)]
    job = validations.begin(ALICE, target, cases)
    result = execute(checks, cases, job=job)
    assert result["state"] == "succeeded" and result["result"]["status"] == "passed"
    assert [item["artifacts"] for item in result["result"]["cases"]] == [{"count": 1, "bytes": 9}] * 2
    calls = commands(audit)
    runs = [call for call in calls if call[0] == "run"]
    assert len(runs) == 2 and len({call[call.index("--name") + 1] for call in runs}) == 2
    assert all("--network=none" in call and "--read-only" in call and "--pull=never" in call for call in runs)
    assert len([call for call in calls if call[:2] == ["rm", "-f"]]) == 2
    with pytest.raises(ExtensionConflict):
        execute(checks, cases, job=job)
    with pytest.raises(ExtensionNotFound):
        service.store.get_install(ALICE, target["asset_id"])
    stored = service.store.get_job(ALICE, job["id"])
    serialized = json.dumps(stored)
    for private in ("SYNTHETIC-PRIVATE-INPUT", "private.txt", "arguments", "expected", "stdout", "stderr"):
        assert private not in serialized
    assert "SYNTHETIC-PRIVATE-INPUT" not in capfd.readouterr().out
    assert validations.history(ALICE, target)["records"][0]["matches_runtime"]
    with service.store.connection() as connection:
        assert connection.execute("SELECT count(*) FROM extension_leases WHERE purpose='skill-container'").fetchone()[0] == 0


@pytest.mark.parametrize("reason", ["profile", "disabled", "source"])
def test_changes_before_execution_never_start_a_process_and_disabled_history_stays_readable(checks, tmp_path, monkeypatch, reason):
    service, validations, target, source = checks
    audit = fake_docker(tmp_path, monkeypatch)
    job = validations.begin(ALICE, target, CASES)
    if reason == "profile":
        monkeypatch.setenv("TC_STUDIO_SKILL_RUNTIME_PROFILES", json.dumps([profile(timeout=21)]))
    elif reason == "disabled":
        monkeypatch.setenv("TC_STUDIO_SKILL_DOCKER_ENABLED", "false")
    else:
        (service.blobs.root / source["digest"] / target["script"]).write_bytes(b"tampered")
    with pytest.raises((ValueError, ExtensionConflict)):
        execute(checks, job=job)
    assert commands(audit) == []
    if reason != "source":
        history = validations.history(ALICE, target)
        assert history["records"][0]["matches_target"] and not history["records"][0]["matches_runtime"]


def test_mixed_history_checks_each_script_runtime_and_full_identity(checks, monkeypatch):
    service, validations, target, _source = checks
    shell = validations.begin(ALICE, target, CASES)
    validations.cancel(ALICE, shell["id"])
    py = skill_package_target(service, ALICE, target["asset_id"], target["version_id"], "scripts/other.py")[0]
    python_job = validations.begin(ALICE, py, CASES)
    validations.cancel(ALICE, python_job["id"])
    records = validations.history(ALICE, target)["records"]
    assert len(records) == 2 and all(item["matches_runtime"] for item in records)
    assert sum(item["matches_target"] for item in records) == 1
    monkeypatch.setenv("TC_STUDIO_SKILL_DOCKER_ENABLED", "false")
    records = validations.history(ALICE, target)["records"]
    assert records[0]["matches_runtime"] and not records[1]["matches_runtime"]
    for scope in (AuthScope("other", ALICE.tenant_id, ALICE.subject), AuthScope(ALICE.issuer, "other", ALICE.subject),
                  AuthScope(ALICE.issuer, ALICE.tenant_id, "bob")):
        assert validations.history(scope, target)["records"] == []
        with pytest.raises(ExtensionNotFound):
            validations.cancel(scope, shell["id"])


@pytest.mark.parametrize("mode", ["failed", "overflow"])
def test_process_errors_are_redacted_not_retried_and_reclaim_slots(checks, tmp_path, monkeypatch, mode):
    service, _validations, _target, _source = checks
    audit = fake_docker(tmp_path, monkeypatch, mode)
    result = execute(checks)
    assert result["state"] == "failed" and result["result"]["cases"][0]["error_code"] == "runtime_error"
    assert "synthetic daemon error" not in json.dumps(result)
    assert len([call for call in commands(audit) if call[0] == "run"]) == 1
    assert commands(audit)[-1][:2] == ["rm", "-f"]
    with service.store.connection() as connection:
        assert connection.execute("SELECT count(*) FROM extension_leases WHERE purpose='skill-container'").fetchone()[0] == 0


def test_case_and_total_deadlines_reap_client_and_never_start_remaining_cases(checks, tmp_path, monkeypatch):
    audit = fake_docker(tmp_path, monkeypatch, "slow")
    monkeypatch.setattr(runner, "CASE_TIMEOUT", 2.0)
    monkeypatch.setattr(runner, "TOTAL_TIMEOUT", 1.5)
    cases = [CASES[0], {**CASES[0], "name": "unstarted"}]
    result = execute(checks, cases)
    assert [item["error_code"] for item in result["result"]["cases"]] == ["timeout", "timeout"]
    assert len([call for call in commands(audit) if call[0] == "run"]) == 1
    assert commands(audit)[-1][:2] == ["rm", "-f"]


@pytest.mark.parametrize("reason", ["cancel", "permission", "profile", "lease", "replaced"])
def test_inflight_cross_store_cancel_revocation_and_expiry_withhold_results(checks, tmp_path, monkeypatch, reason):
    service, validations, target, _source = checks
    audit = fake_docker(tmp_path, monkeypatch, "slow")
    other = ExtensionStore(service.store.path)
    job = validations.begin(ALICE, target, CASES)
    allowed = True

    def check():
        if not allowed:
            raise ExtensionPermissionError("SYNTHETIC-PRIVATE-REVOKED")

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(execute, checks, job=job, check=check)
        deadline = time.monotonic() + 10
        while not any(call[0] == "run" for call in commands(audit)):
            assert time.monotonic() < deadline and not future.done()
            time.sleep(0.01)
        if reason == "cancel":
            other.cancel_job(ALICE, job["id"])
        elif reason == "permission":
            allowed = False
        elif reason == "profile":
            monkeypatch.setenv("TC_STUDIO_SKILL_RUNTIME_PROFILES", json.dumps([profile(timeout=22)]))
        elif reason == "lease":
            with other.connection(write=True) as connection:
                connection.execute("UPDATE extension_jobs SET lease_until=? WHERE id=?", (time.time() - 1, job["id"]))
        else:
            with other.connection(write=True) as connection:
                connection.execute("UPDATE extension_jobs SET lease_id='replacement-owner',lease_until=? WHERE id=?", (time.time() + 90, job["id"]))
        result = future.result(timeout=10)
    if reason == "replaced":
        current = other.get_job(ALICE, job["id"])
        assert current["state"] == "running" and current["lease_id"] == "replacement-owner" and not current["cancel_requested"]
        assert result["result"] is None
        other.cancel_job(ALICE, job["id"])
    else:
        assert result["state"] == "cancelled" and result["result"] is None
        assert other.get_job(ALICE, job["id"])["result"] is None
    assert len([call for call in commands(audit) if call[0] == "run"]) == 1
    assert commands(audit)[-1][:2] == ["rm", "-f"]


def test_boolean_mismatch_oversize_and_invalid_json_are_not_certified(checks, tmp_path, monkeypatch):
    service, validations, target, source = checks
    audit = fake_docker(tmp_path, monkeypatch)
    cases = [{**CASES[0], "expected": {"ok": 1}}]
    result = execute(checks, cases)
    assert result["result"]["cases"][0]["error_code"] == "result_mismatch"
    alternate = skill_package_target(service, ALICE, target["asset_id"], target["version_id"], "scripts/invalid.sh")
    result = execute((service, validations, alternate[0], alternate[1]))
    assert result["result"]["cases"][0]["error_code"] == "runtime_error"
    monkeypatch.setattr(runner, "RESULT_BYTES", 8)
    result = execute(checks)
    assert result["result"]["cases"][0]["error_code"] == "unsupported_result"
    assert len([call for call in commands(audit) if call[0] == "run"]) == 3


def _claim_competing(path, blobs, target, cases, confirmation, ready, start, results):
    service = ExtensionService(ExtensionStore(path), BundleStore(blobs))
    validations = SkillValidations(service.store)
    ready.put(True)
    start.wait(10)
    try:
        result = execute((service, validations, target, {}), cases, job=confirmation)
        results.put(result["state"])
    except ExtensionConflict:
        results.put("conflict")


def test_two_independent_processes_execute_a_confirmed_job_once(checks, tmp_path, monkeypatch):
    service, validations, target, _source = checks
    audit = fake_docker(tmp_path, monkeypatch)
    job = validations.begin(ALICE, target, CASES)
    context = multiprocessing.get_context("spawn")
    ready, results, start = context.Queue(), context.Queue(), context.Event()
    workers = [context.Process(target=_claim_competing,
        args=(service.store.path, str(service.blobs.root), target, CASES, job, ready, start, results)) for _ in range(2)]
    try:
        for worker in workers:
            worker.start()
        assert ready.get(timeout=20) and ready.get(timeout=20)
        start.set()
        assert sorted([results.get(timeout=20), results.get(timeout=20)]) == ["conflict", "succeeded"]
        for worker in workers:
            worker.join(10)
            assert worker.exitcode == 0
    finally:
        start.set()
        for worker in workers:
            if worker.is_alive():
                worker.kill()
            worker.join(5)
    assert len([call for call in commands(audit) if call[0] == "run"]) == 1


def test_actual_node_launcher_is_used_when_profile_provides_it(checks, tmp_path, monkeypatch):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node executable unavailable")
    monkeypatch.setenv("TC_STUDIO_SKILL_RUNTIME_PROFILES", json.dumps([profile(id="node", label="Node", command=[node, "{script}"], suffixes=[".mjs"])]))
    service, validations, _target, _source = checks
    imported = service.import_files(ALICE, [
        ("SKILL.md", b"---\nname: node\ndescription: synthetic\n---\nRun\n"),
        ("scripts/run.mjs", b"import fs from 'node:fs'; const input=JSON.parse(fs.readFileSync(0,'utf8')); console.log(JSON.stringify({ok:input.ok}));"),
    ])
    target, source, _, _ = skill_package_target(service, ALICE, imported["asset"]["id"], imported["version"]["id"], "scripts/run.mjs")
    fake_docker(tmp_path, monkeypatch)
    cases = [{**CASES[0], "arguments": {"ok": True}}]
    assert execute((service, validations, target, source), cases)["result"]["status"] == "passed"


def test_real_container_validation_records_opt_in(checks, monkeypatch):
    image = os.getenv("TC_STUDIO_TEST_SKILL_IMAGE")
    if not image:
        pytest.skip("requires an explicitly provided Python3/Bash synthetic runtime image")
    monkeypatch.setenv("TC_STUDIO_SKILL_RUNTIME_PROFILES", json.dumps([profile(image=image, timeout=10)]))
    service, validations, target, _source = checks
    result = execute(checks)
    assert result["state"] == "succeeded" and result["result"]["status"] == "passed"
    assert result["result"]["cases"][0]["artifacts"] == {"count": 1, "bytes": 9}
    assert validations.history(ALICE, target)["records"][0]["matches_runtime"]
    with service.store.connection() as connection:
        assert connection.execute("SELECT count(*) FROM extension_leases WHERE purpose='skill-container'").fetchone()[0] == 0
