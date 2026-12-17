"""Local launcher/protocol tests. Fake Docker tests do not establish isolation."""

import base64
import json
import multiprocessing
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

import anyio
import pytest

pytestmark = pytest.mark.slow

from core.extensions.bundles import BundleStore
from core.extensions.script_runtime import ScriptProfile, _decode_result, execute_script, profile_for, profiles, runtime_catalog
from core.extensions.service import ExtensionService
from core.extensions.store import ExtensionConflict, ExtensionStore
from core.extensions.work_limits import work_slot
from core.runtime_context import AuthScope

SCOPE = AuthScope("synthetic-issuer", "synthetic-tenant", "alice")


def profile(**changes):
    return {"id": "bash", "label": "Bash synthetic", "image": "sha256:" + "a" * 64,
            "command": ["/bin/bash", "--noprofile", "--norc", "{script}"], "suffixes": [".sh"], "timeout": 2, **changes}


@pytest.fixture
def installed(tmp_path, monkeypatch):
    monkeypatch.setenv("TC_STUDIO_SKILL_DOCKER_ENABLED", "true")
    monkeypatch.setenv("TC_STUDIO_SKILL_RUNTIME_PROFILES", json.dumps([profile()]))
    service = ExtensionService(ExtensionStore(tmp_path / "facts.db"), BundleStore(tmp_path / "blobs"))
    result = service.import_files(SCOPE, [("SKILL.md", b"---\nname: synthetic\ndescription: script fixture\n---\nRun script\n"),
                                        ("scripts/report.sh", b"printf '{\"ok\":true}\\n'\nprintf 'synthetic' > \"$TC_STUDIO_OUTPUT_DIR/report.txt\"\n")])
    service.install(SCOPE, result["asset"]["id"], result["version"]["id"], expected_generation=0)
    return service, service.store.get_install(SCOPE, result["asset"]["id"])


def fake_docker(tmp_path, monkeypatch, mode="normal"):
    """Run only synthetic fixture scripts in an ordinary host subprocess."""
    program = tmp_path / "docker"
    audit = tmp_path / "docker-commands.jsonl"
    worker = Path(__file__).parents[1] / "core/extensions/script_worker.py"
    program.write_text(f"#!{sys.executable}\n" + f"""
import json, os, sys, time
from pathlib import Path
with open({str(audit)!r}, 'a') as stream:
    stream.write(json.dumps({{'args':sys.argv[1:], 'leaked': 'SYNTHETIC_PRIVATE_KEY' in os.environ}})+'\\n')
if sys.argv[1] == 'rm':
    sys.exit(0)
mode = {mode!r}
if sys.argv[1:3] == ['image', 'inspect']:
    print('{{"/unbounded": {{}}}}' if mode == 'volume' else 'null')
    sys.exit(0)
if mode == 'slow':
    time.sleep(20)
elif mode == 'overflow':
    sys.stdin.buffer.read()
    for i in range(2000): os.write(1, b'x'*4096)
elif mode == 'failed':
    print('synthetic daemon error', file=sys.stderr)
    sys.exit(125)
else:
    root = Path({str(tmp_path)!r}) / ('worker-' + str(os.getpid()))
    root.mkdir()
    os.execv(sys.executable, [sys.executable, '-I', '-S', {str(worker)!r}, str(root)])
""")
    program.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ.get("PATH", ""))
    monkeypatch.setenv("SYNTHETIC_PRIVATE_KEY", "must-not-reach-client-or-script")
    return audit


@pytest.mark.asyncio
async def test_local_bash_fixture_and_bounded_artifacts_use_fixed_command(installed, tmp_path, monkeypatch):
    service, install = installed
    audit = fake_docker(tmp_path, monkeypatch)
    result = await execute_script(service, SCOPE, install, "scripts/report.sh", {"value": 1}, profile_for("scripts/report.sh"), guard=lambda: None)
    assert result["result"] == {"ok": True} and result["artifacts"] == [("report.txt", b"synthetic")]
    calls = [json.loads(line) for line in audit.read_text().splitlines()]
    args = next(call["args"] for call in calls if call["args"][0] == "run")
    assert args[0] == "run" and "--network=none" in args and "--pull=never" in args
    assert "--cap-drop=ALL" in args and "--read-only" in args and "--user=65534:65534" in args
    assert "--entrypoint" in args and not any(arg in {"--env", "-v", "--volume", "--mount"} for arg in args)
    assert "--no-healthcheck" in args and "--log-driver=none" in args
    assert all(not call["leaked"] for call in calls) and calls[-1]["args"][:2] == ["rm", "-f"]
    with service.store.connection() as connection:
        assert connection.execute("SELECT count(*) FROM extension_leases WHERE purpose='skill-container'").fetchone()[0] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["slow", "overflow", "failed"])
async def test_timeout_output_flood_and_start_failure_kill_client_and_release_slot(installed, tmp_path, monkeypatch, mode):
    service, install = installed
    audit = fake_docker(tmp_path, monkeypatch, mode)
    active = []
    original = anyio.open_process

    async def capture(*args, **kwargs):
        process = await original(*args, **kwargs)
        active.append(process)
        return process

    monkeypatch.setattr("core.extensions.script_runtime.anyio.open_process", capture)
    started = time.monotonic()
    with pytest.raises(ValueError):
        await execute_script(service, SCOPE, install, "scripts/report.sh", {}, profile_for("scripts/report.sh"), guard=lambda: None)
    assert time.monotonic() - started < 10
    assert all(process.returncode is not None for process in active)
    assert json.loads(audit.read_text().splitlines()[-1])["args"][:2] == ["rm", "-f"]
    with work_slot(service.store, SCOPE, "skill-container", ttl=120):
        pass


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["cancel", "revoke", "runtime"])
async def test_inflight_cancellation_revocation_and_profile_change_stop_without_retry(installed, tmp_path, monkeypatch, reason):
    service, install = installed
    audit = fake_docker(tmp_path, monkeypatch, "slow")
    revoked = False

    def guard():
        if revoked:
            raise ExtensionConflict("synthetic revoked")

    async def interrupt(scope):
        nonlocal revoked
        while not audit.exists() or not any(json.loads(line)["args"][0] == "run" for line in audit.read_text().splitlines()):
            await anyio.sleep(0.01)
        if reason == "cancel":
            scope.cancel()
        elif reason == "revoke":
            revoked = True
        else:
            monkeypatch.setenv("TC_STUDIO_SKILL_RUNTIME_PROFILES", json.dumps([profile(timeout=1)]))

    with anyio.fail_after(4):
        async with anyio.create_task_group() as tasks:
            with anyio.CancelScope() as cancel:
                tasks.start_soon(interrupt, cancel)
                if reason == "cancel":
                    await execute_script(service, SCOPE, install, "scripts/report.sh", {}, profile_for("scripts/report.sh"), guard=guard)
                else:
                    with pytest.raises(ValueError):
                        await execute_script(service, SCOPE, install, "scripts/report.sh", {}, profile_for("scripts/report.sh"), guard=guard)
    calls = [json.loads(line)["args"] for line in audit.read_text().splitlines()]
    assert sum(call[0] == "run" for call in calls) == 1 and calls[-1][:2] == ["rm", "-f"]
    with work_slot(service.store, SCOPE, "skill-container", ttl=120):
        pass


@pytest.mark.parametrize("changes", [
    {"image": "synthetic:latest"}, {"command": ["/bin/bash", "{script}", "{script}"]},
    {"command": ["/bin/bash", "-c", "{args}"]}, {"command": ["node", "{script}"]},
    {"suffixes": [".py"]}, {"suffixes": [".sh", ".sh"]}, {"suffixes": ["sh"]},
    {"timeout": 31}, {"timeout": True}, {"launcher": "../../python"}, {"network": "host"},
])
def test_runtime_profiles_are_deployment_owned_and_finite(changes):
    with pytest.raises(ValueError):
        ScriptProfile.model_validate(profile(**changes))


def test_disabled_unknown_and_ambiguous_profiles_fail_closed(monkeypatch):
    monkeypatch.delenv("TC_STUDIO_SKILL_DOCKER_ENABLED", raising=False)
    assert runtime_catalog()["profiles"] == []
    with pytest.raises(ValueError, match="未启用"):
        profile_for("scripts/report.sh")
    monkeypatch.setenv("TC_STUDIO_SKILL_DOCKER_ENABLED", "true")
    monkeypatch.setenv("TC_STUDIO_SKILL_RUNTIME_PROFILES", "{}")
    with pytest.raises(ValueError, match="部署"):
        profiles()
    monkeypatch.setenv("TC_STUDIO_SKILL_RUNTIME_PROFILES", json.dumps([profile(), profile(id="other")]))
    with pytest.raises(ValueError, match="部署"):
        profiles()
    monkeypatch.setenv("TC_STUDIO_SKILL_RUNTIME_PROFILES", json.dumps([profile()]))
    for path in ["scripts/../report.sh", "/scripts/report.sh", "assets/report.sh", "scripts/report.unknown"]:
        with pytest.raises(ValueError):
            profile_for(path)
    assert runtime_catalog()["profiles"][0]["suffixes"] == [".sh"]
    assert "image" not in runtime_catalog()["profiles"][0]


@pytest.mark.parametrize("payload", [
    [], {"error": "synthetic"}, {"result": float("nan"), "artifacts": []},
    {"result": True, "artifacts": [{"name": "../secret", "content": "eA=="}]},
    {"result": True, "artifacts": [{"name": ".hidden", "content": "eA=="}]},
    {"result": True, "artifacts": [{"name": "a", "content": "?"}]},
    {"result": True, "artifacts": [{"name": "A", "content": "eA=="}, {"name": "a", "content": "eA=="}]},
    {"result": "x" * (128 * 1024 + 1), "artifacts": []},
])
def test_host_rechecks_untrusted_result_and_artifact_names(payload):
    with pytest.raises(ValueError):
        _decode_result(json.dumps(payload).encode())


@pytest.mark.parametrize("kind", ["node", "symlink", "stderr", "stdout", "nonjson", "unread-input"])
def test_trusted_launcher_local_protocol_and_file_checks(tmp_path, kind):
    worker = Path(__file__).parents[1] / "core/extensions/script_worker.py"
    root = tmp_path / "work"
    root.mkdir()
    if kind == "node":
        node = shutil.which("node")
        if not node:
            pytest.skip("Node interpreter unavailable for local protocol probe")
        command = [node, "{script}"]
        code = b"let data=''; process.stdin.on('data', b=>data+=b); process.stdin.on('end',()=>console.log(JSON.stringify({value:JSON.parse(data).value})));"
    else:
        command = ["/bin/bash", "{script}"]
        code = {"symlink": b"ln -s /etc/hosts \"$TC_STUDIO_OUTPUT_DIR/leak.txt\"; printf '{}\\n'",
                "stderr": b"head -c 40000 /dev/zero >&2; printf '{}\\n'", "stdout": b"head -c 140000 /dev/zero",
                "nonjson": b"printf 'not json'", "unread-input": b"sleep 10"}[kind]
    payload = {"files": {"scripts/probe": base64.b64encode(code).decode()}, "script": "scripts/probe", "command": command,
               "arguments": {"value": "x" * 128 * 1024 if kind == "unread-input" else 7}, "timeout": 1 if kind == "unread-input" else 2}
    result = subprocess.run([sys.executable, "-I", "-S", str(worker), str(root)], input=json.dumps(payload).encode(),
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=6)
    if kind == "node":
        assert result.returncode == 0 and _decode_result(result.stdout)["result"] == {"value": 7}
    else:
        assert result.returncode == 1 and json.loads(result.stdout) == {"error": "script_failed_or_limit_exceeded"}
        assert not result.stderr


def _compete(path, gate, output):
    store = ExtensionStore(path)
    output.put("ready")
    gate.wait(timeout=5)
    try:
        with work_slot(store, SCOPE, "skill-container", ttl=120):
            output.put("acquired")
            time.sleep(0.5)
    except ExtensionConflict:
        output.put("busy")


def test_two_real_processes_share_one_personal_execution_slot(tmp_path):
    path = str(tmp_path / "facts.db")
    ExtensionStore(path)
    context = multiprocessing.get_context("spawn")
    gate, output = context.Event(), context.Queue()
    children = [context.Process(target=_compete, args=(path, gate, output)) for _ in range(2)]
    try:
        for child in children:
            child.start()
        assert [output.get(timeout=8) for _ in children] == ["ready", "ready"]
        gate.set()
        assert sorted(output.get(timeout=8) for _ in children) == ["acquired", "busy"]
        for child in children:
            child.join(timeout=5)
            assert child.exitcode == 0
    finally:
        for child in children:
            if child.is_alive():
                child.kill()
                child.join(timeout=2)


def test_slots_separate_full_identity_and_enforce_global_limit(tmp_path):
    from contextlib import ExitStack
    store = ExtensionStore(tmp_path / "facts.db")
    scopes = [SCOPE, AuthScope("other-issuer", SCOPE.tenant_id, SCOPE.subject),
              AuthScope(SCOPE.issuer, "other-tenant", SCOPE.subject), AuthScope(SCOPE.issuer, SCOPE.tenant_id, "bob")]
    with ExitStack() as stack:
        for scope in scopes:
            stack.enter_context(work_slot(store, scope, "skill-container", ttl=120))
        with pytest.raises(ExtensionConflict):
            with work_slot(store, AuthScope("issuer", "tenant", "fifth"), "skill-container", ttl=120):
                pytest.fail("global cap bypassed")
    with work_slot(store, SCOPE, "skill-container", ttl=120) as check:
        check()


def test_expired_slot_is_reclaimed_and_old_owner_cannot_erase_new_work(tmp_path):
    store = ExtensionStore(tmp_path / "facts.db")
    old_context = work_slot(store, SCOPE, "skill-container", ttl=120)
    old = old_context.__enter__()
    try:
        with store.connection(write=True) as connection:
            connection.execute("UPDATE extension_leases SET expires_at=0 WHERE purpose='skill-container'")
        with pytest.raises(ExtensionConflict):
            old()
        with work_slot(store, SCOPE, "skill-container", ttl=120) as current:
            old_context.__exit__(None, None, None)
            current()
    finally:
        old_context.__exit__(None, None, None)
    with work_slot(store, SCOPE, "skill-container", ttl=120):
        pass


@pytest.mark.asyncio
async def test_janitor_selects_only_owned_expired_extension_containers(tmp_path, monkeypatch):
    import hashlib
    from core.extensions.stdio import reap_expired_containers
    store = ExtensionStore(tmp_path / "facts.db")
    instance = hashlib.sha256(os.path.realpath(store.path).encode()).hexdigest()
    names = ["tc-studio-skill-package-" + "a" * 32, "tc-studio-skill-package-" + "b" * 32, "tc-studio-mcp-" + "c" * 32,
             "tc-studio-skill-package-" + "d" * 32, "unrelated"]
    removed = []

    async def docker(argv, **kwargs):
        if argv[1] == "ps":
            assert "label=tc-studio.extension" in argv
            return subprocess.CompletedProcess(argv, 0, "\n".join(names).encode())
        if argv[1] == "inspect":
            name = argv[2]
            labels = {"tc-studio.instance": "other" if name == names[1] else instance,
                      "tc-studio.extension": "mcp" if name == names[2] else "skill_package",
                      "tc-studio.expires-at": time.time() + 120 if name == names[3] else 0}
            return subprocess.CompletedProcess(argv, 0, json.dumps(labels).encode())
        removed.append(argv[-1])
        return subprocess.CompletedProcess(argv, 0, b"")

    monkeypatch.setattr("core.extensions.stdio.shutil.which", lambda _: "/synthetic/docker")
    monkeypatch.setattr("core.extensions.stdio.anyio.run_process", docker)
    assert await reap_expired_containers(store) == 2
    assert removed == [names[0], names[2]]


@pytest.mark.asyncio
async def test_cancel_during_client_creation_keeps_handle_for_cleanup(installed, tmp_path, monkeypatch):
    service, install = installed
    audit = fake_docker(tmp_path, monkeypatch, "slow")
    started = anyio.Event()
    processes = []
    original = anyio.open_process

    async def create(*args, **kwargs):
        process = await original(*args, **kwargs)
        processes.append(process)
        if args[0][1] != "run":
            return process
        started.set()
        # Deterministic handoff window after actual spawn, before the runtime
        # receives the process handle. No untrusted script runs in this probe.
        await anyio.sleep(0.15)
        return process

    monkeypatch.setattr("core.extensions.script_runtime.anyio.open_process", create)

    async def cancel_after_start(scope):
        await started.wait()
        scope.cancel()

    with anyio.fail_after(3):
        async with anyio.create_task_group() as tasks:
            with anyio.CancelScope() as cancel:
                tasks.start_soon(cancel_after_start, cancel)
                await execute_script(service, SCOPE, install, "scripts/report.sh", {}, profile_for("scripts/report.sh"), guard=lambda: None)
    assert all(process.returncode is not None for process in processes)
    # The two independently starting CLI processes can flush audit lines in
    # either order during this deliberately early cancellation window.
    assert any(json.loads(line)["args"][:2] == ["rm", "-f"] for line in audit.read_text().splitlines())


@pytest.mark.asyncio
async def test_image_declared_volume_is_rejected_before_any_container_start(installed, tmp_path, monkeypatch):
    service, install = installed
    audit = fake_docker(tmp_path, monkeypatch, "volume")
    with pytest.raises(ValueError, match="VOLUME"):
        await execute_script(service, SCOPE, install, "scripts/report.sh", {}, profile_for("scripts/report.sh"), guard=lambda: None)
    assert [json.loads(line)["args"][:2] for line in audit.read_text().splitlines()] == [["image", "inspect"]]
    with work_slot(service.store, SCOPE, "skill-container", ttl=120):
        pass


def test_skill_only_lifespan_runs_and_stops_container_janitor(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    import app as application
    from core.agent.bot_manager import BotManager
    manager = BotManager(data_dir=str(tmp_path / "data"))
    monkeypatch.setattr("core.agent.bot_manager.bot_manager", manager)
    monkeypatch.setenv("TC_STUDIO_SKILL_DOCKER_ENABLED", "true")
    monkeypatch.setenv("TC_STUDIO_EXTENSION_DOCKER_ENABLED", "false")
    monkeypatch.setenv("TC_STUDIO_EXTENSION_GC_ENABLED", "false")
    monkeypatch.setenv("TC_STUDIO_EXTENSION_OBSERVATION_ENABLED", "false")
    monkeypatch.setattr(application, "check_model_runtime", lambda: None)
    monkeypatch.setattr(application, "check_pdf_runtime", lambda: None)
    states = []

    async def janitor(_store):
        states.append("started")
        try:
            await anyio.sleep_forever()
        finally:
            states.append("stopped")

    monkeypatch.setattr("core.extensions.stdio.container_janitor", janitor)
    app = FastAPI(lifespan=application.lifespan)
    with TestClient(app) as http:
        assert http.get("/openapi.json").status_code == 200
        assert states == ["started"]
    assert states == ["started", "stopped"]


@pytest.mark.asyncio
async def test_real_skill_container_limits_and_cleanup_opt_in(tmp_path, monkeypatch):
    image = os.getenv("TC_STUDIO_TEST_SKILL_IMAGE")
    if not image:
        pytest.skip("requires an explicitly provided Python3/Bash synthetic runtime image")
    monkeypatch.setenv("TC_STUDIO_SKILL_DOCKER_ENABLED", "true")
    monkeypatch.setenv("TC_STUDIO_SKILL_RUNTIME_PROFILES", json.dumps([profile(image=image, timeout=10)]))
    service = ExtensionService(ExtensionStore(tmp_path / "facts.db"), BundleStore(tmp_path / "blobs"))
    script = b'''set -eu
test "$(id -u)" = 65534
test ! -e /var/run/docker.sock
test ! -e /app/config.json
test ! -e /app/data
if touch /tc-studio-readonly-probe 2>/dev/null; then exit 1; fi
printf 'synthetic report' > "$TC_STUDIO_OUTPUT_DIR/report.txt"
sleep 1
printf '{"uid":65534,"readonly":true}\\n'
'''
    imported = service.import_files(SCOPE, [("SKILL.md", b"---\nname: synthetic\ndescription: Docker fixture\n---\nRun\n"), ("scripts/probe.sh", script)])
    service.install(SCOPE, imported["asset"]["id"], imported["version"]["id"], expected_generation=0)
    install = service.store.get_install(SCOPE, imported["asset"]["id"])
    seen = []

    def guard():
        if seen:
            return
        instance = __import__("hashlib").sha256(os.path.realpath(service.store.path).encode()).hexdigest()
        names = subprocess.check_output(["docker", "ps", "--filter", "label=tc-studio.instance=" + instance, "--format", "{{.Names}}"], text=True).splitlines()
        if not names:
            return
        info = json.loads(subprocess.check_output(["docker", "inspect", names[0], "--format", "{{json .HostConfig}}"], text=True))
        assert info["NetworkMode"] == "none" and info["ReadonlyRootfs"]
        assert info["Memory"] == 512 * 1024 * 1024 and info["PidsLimit"] == 32
        assert not info.get("Binds") and not info.get("Mounts")
        seen.extend(names)

    result = await execute_script(service, SCOPE, install, "scripts/probe.sh", {}, profile_for("scripts/probe.sh"), guard=guard)
    assert result["result"] == {"uid": 65534, "readonly": True}
    assert result["artifacts"] == [("report.txt", b"synthetic report")]
    assert seen, "container limits were not inspected during the live operation"
    for name in seen:
        assert subprocess.run(["docker", "inspect", name], capture_output=True).returncode != 0
