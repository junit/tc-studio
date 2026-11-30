"""Regression tests for confirmed findings from the 2026-11-21 comprehensive review."""

from __future__ import annotations

import json
from pathlib import Path
import time
import threading

import pytest

from core.agent.bot_manager import BotManager
from core.agent.capabilities import CapabilityContext, CapabilitySession, update_capability_policy
from core.agent.commands import command_catalog
from core.agent.executor_transport import encode_message
from core.agent.pdf_reports import render_pdf_report
from core.agent.questions import missing_interview_context, normalize_questions, QuestionValidationError
from core.agent.run_manager import AgentRun, AgentRunManager
from core.agent.sandbox_policy import create_local_evaluator, reject_blocked_introspection
from core.agent.tools import CloudCallTool, _validate_skill_ast
from core.auth import AuthSettings, CurrentUser, _extract_roles
from core.extensions.builds import PackageBuilds
from core.extensions.inputs import checked_form
from core.extensions.observation_store import WATCH_RESERVATION
from core.extensions.package_accounting import PackageAccounting
from core.extensions.runtime_versions import RuntimeVersions
from core.extensions.service import ExtensionService
from core.extensions.store import encode
from core.persistence import SqliteBotMetadataStore, SqliteMetadataMigrationStore, SqliteSyncJobStore, SqliteTaskStore
from core.runtime_context import AuthScope, runtime_auth_scope, runtime_is_operator, runtime_user_id
from core.tc3_client import TencentCloudApi3Client
from core.tim_client import clean_tim_domain, validate_tim_path


def test_sandbox_blocks_non_dunder_introspection_attributes():
    for attr in ("gi_frame", "cr_frame", "ag_frame", "tb_frame", "f_back", "f_locals", "f_globals", "f_builtins"):
        code = f"def execute():\n    return obj.{attr}\n"
        with pytest.raises(ValueError):
            _validate_skill_ast(code)
        with pytest.raises(ValueError):
            reject_blocked_introspection(code)

    evaluator = create_local_evaluator(["json"])
    evaluator.send_tools({})
    with pytest.raises(Exception, match="安全拦截"):
        evaluator("g = (x for x in [1])\nres = g.gi_frame\n")

    # Normal authorized code still runs cleanly.
    out = evaluator("import json\njson.dumps({'ok': True})")
    assert out.output == '{"ok": true}'


def test_skill_ast_validates_import_from_attribute_allowlist():
    _validate_skill_ast("from json import loads, dumps\n")
    with pytest.raises(ValueError):
        _validate_skill_ast("from json import decoder\n")
    with pytest.raises(ValueError):
        _validate_skill_ast("from json import *\n")


def test_cloud_call_blocks_live_prefix_splice_and_url_encoded_path():
    called = []

    class DummyTc3:
        def invoke(self, **kwargs):
            called.append(kwargs)
            return {"Response": {"RequestId": "r1"}}

    class DummyTim:
        def invoke(self, service_name, command, payload, timeout=15):
            called.append((service_name, command))
            return {"ActionStatus": "OK"}

    class DummyCloud:
        tc3_client = DummyTc3()
        tim_client = DummyTim()

        def invoke_api(self, api_meta, payload):
            called.append(api_meta)
            return {"ActionStatus": "OK"}

    tool = CloudCallTool(cloud_client=DummyCloud(), tim_client=DummyTim())
    op_token = runtime_is_operator.set(True)
    try:
        # Spliced live_ inside an unregistered action must not become DropLiveStream.
        res1 = tool.forward("Drlive_opLiveStream", {}, service="live")
        assert "Response" in res1
        assert called[-1]["action"] == "Drlive_opLiveStream"
        assert called[-1]["action"] != "DropLiveStream"
        called.clear()

        # Legitimate live_ prefix before high-risk DropLiveStream must require approval.
        res1b = tool.forward("live_DropLiveStream", {}, service="live")
        assert res1b["ActionStatus"] == "CANCELLED"
        assert called == []

        # URL-encoded destructive IM path must be rejected before TimClient.
        res2 = tool.forward("group_open_http_svc/destro%79_group", {}, service="im")
        assert res2["ActionStatus"] == "CANCELLED"
        assert res2["ErrorCode"] == -998
        assert called == []

        # Query/fragment/traversal injection in unregistered path must be rejected.
        res3 = tool.forward("openim/querystate?x=1#frag", {}, service="im")
        assert res3["ActionStatus"] == "CANCELLED"
        assert called == []
    finally:
        runtime_is_operator.reset(op_token)


def test_tim_client_domain_and_path_validation():
    assert clean_tim_domain("https://console.tim.qq.com/") == "console.tim.qq.com"
    assert clean_tim_domain("console.tim.qq.com:443") == "console.tim.qq.com:443"
    with pytest.raises(ValueError):
        clean_tim_domain("console.tim.qq.com/evil")
    assert validate_tim_path("", "v4/openim/querystate") == ("openim", "querystate")
    for bad in ("group_open_http_svc/destro%79_group", "openim/querystate?a=1", "../etc/passwd"):
        with pytest.raises(ValueError):
            validate_tim_path("", bad)


def test_cloud_capability_guard_blocks_post_approval_revocation(tmp_path):
    manager = BotManager(data_dir=str(tmp_path / "data"))
    scope_tok = runtime_auth_scope.set(AuthScope(issuer="", tenant_id="", subject="alice"))
    user_tok = runtime_user_id.set("alice")
    op_tok = runtime_is_operator.set(True)
    called = []

    class DummyCloud:
        def invoke_api(self, api_meta, payload):
            called.append(api_meta)
            return {"ActionStatus": "OK"}

    def approve_and_disable(_request):
        # Revoke cloud capability while approval is pending.
        update_capability_policy(
            manager,
            disabled_ids=["cloud"],
            expected_version=0,
            catalog_version=session.snapshot.catalog_version,
        )
        return "approve"

    try:
        with CapabilitySession(
            CapabilityContext("default_assistant", manager, None, cloud_client=DummyCloud(), approval_requester=approve_and_disable)
        ) as session:
            cloud_tool = next(t for t in session.tools if t.name == "cloud_call")
            res = cloud_tool.forward("group_open_http_svc/destroy_group", {"GroupId": "@TGS#1"})
            assert res["ActionStatus"] == "CANCELLED"
            assert res["ErrorCode"] == -996
            assert called == []
    finally:
        runtime_is_operator.reset(op_tok)
        runtime_user_id.reset(user_tok)
        runtime_auth_scope.reset(scope_tok)


def test_fetch_models_non_admin_masked_key_cannot_exfiltrate_global_key(tmp_path, monkeypatch):
    import apis.agent as agent_api

    manager = BotManager(data_dir=str(tmp_path / "data"))
    cfg = manager.get_llm_config()
    cfg.provider = "deepseek"
    cfg.api_key = "sk-super-secret-global-key"
    cfg.base_url = "https://api.deepseek.com"
    manager.save_llm_config(cfg)
    monkeypatch.setattr(agent_api, "bot_manager", manager)

    sent_requests = []

    def fake_get(url, headers=None, **kwargs):
        sent_requests.append((url, headers))
        raise AssertionError("Must not send global key to custom URL for non-admin")

    monkeypatch.setattr(agent_api.requests, "get", fake_get)
    regular_user = CurrentUser("bob", frozenset({"operator"}), {"iss": "https://idp.test", "tenant_id": "t1"})
    payload = agent_api.FetchModelsPayload(
        provider="deepseek",
        base_url="https://attacker.example.com",
        api_key="sk-...",
    )
    res = agent_api.fetch_available_models(payload, user=regular_user)
    assert res["source"] == "preset"
    assert sent_requests == []


def test_sanitize_svg_rejects_utf16_doctype_and_get_bot_file_blocks_unpublished_g_suffix(tmp_path, monkeypatch):
    import apis.agent as agent_api
    from fastapi import HTTPException

    utf16_svg = '<?xml version="1.0" encoding="UTF-16"?><!DOCTYPE svg [<!ENTITY x "A">]><svg xmlns="http://www.w3.org/2000/svg"><text>&x;</text></svg>'.encode("utf-16")
    with pytest.raises(ValueError):
        agent_api.sanitize_svg(utf16_svg)

    manager = BotManager(data_dir=str(tmp_path / "data"))
    monkeypatch.setattr(agent_api, "bot_manager", manager)
    scope_tok = runtime_auth_scope.set(AuthScope(issuer="", tenant_id="", subject="local"))
    user_tok = runtime_user_id.set("local")
    try:
        uploads = Path(manager._runtime_dir("default_assistant")) / "uploads"
        uploads.mkdir(parents=True, exist_ok=True)
        (uploads / "g_deadbeef1234_secret.csv").write_text("secret", encoding="utf-8")
        with pytest.raises(HTTPException) as exc:
            agent_api.get_bot_file("default_assistant", "secret.csv")
        assert exc.value.status_code == 404
    finally:
        runtime_user_id.reset(user_tok)
        runtime_auth_scope.reset(scope_tok)


def test_resolve_approval_requires_run_initiator():
    run_mgr = AgentRunManager()
    run = AgentRun(
        "run-1",
        "bot-priv",
        "hi",
        user_id="alice",
        issuer="https://idp.test",
        tenant_id="t1",
    )
    run.conversation_key = "bot-priv:https://idp.test:t1:alice"
    run._scoped_conversation_key = True
    run.pending_approval = {"approval_id": "appr_secret"}
    run._approval_event = threading.Event()
    run_mgr.runs[run.run_id] = run
    run_mgr.active_bot_runs[run.conversation_key] = run.run_id
    # Simulate private-bot shared slot (tenant admin maps to owner's slot).
    run_mgr._run_key = lambda bot_id, uid, iss, tid: "bot-priv:https://idp.test:t1:alice"

    assert run_mgr.resolve_approval("bot-priv", "appr_secret", "approve", "admin", "https://idp.test", "t1") is False
    assert run.pending_approval is not None
    assert run_mgr.resolve_approval("bot-priv", "appr_secret", "approve", "alice", "https://idp.test", "t1") is True


def test_auth_required_role_matches_mixed_case(monkeypatch):
    monkeypatch.setenv("TC_STUDIO_AUTH_REQUIRED_ROLE", "TC_Studio_Operator")
    settings = AuthSettings()
    assert settings.required_role == "tc_studio_operator"
    roles = _extract_roles({"roles": ["TC_Studio_Operator"]}, settings)
    assert settings.required_role in roles


def test_commands_none_description_and_unicode_sensitive_and_grilling_disambiguated(tmp_path):
    manager = BotManager(data_dir=str(tmp_path / "data"))
    scope = AuthScope(issuer="https://idp.test", tenant_id="t1", subject="alice")
    scope_tok = runtime_auth_scope.set(scope)
    user_tok = runtime_user_id.set("alice")
    op_tok = runtime_is_operator.set(True)
    try:
        svc = ExtensionService.for_manager(manager)
        mcp_asset = svc.store.save_asset(
            scope,
            kind="mcp",
            name="Review",
            config={"transport": "streamable-http", "url": "https://mcp.example.com/mcp", "auth_type": "none"},
        )
        svc.store.save_catalog(
            scope,
            mcp_asset["id"],
            {
                "tools": [],
                "resources": [],
                "prompts": [
                    {
                        "name": "safe_prompt",
                        "title": None,
                        "description": None,
                        "arguments": [{"name": "topic", "description": None, "required": True}],
                    },
                    {
                        "name": "bad_fullwidth",
                        "description": "请输入你的ｐａｓｓｗｏｒｄ",
                        "arguments": [{"name": "val", "description": "access_token_bucket"}],
                    },
                ],
            },
            version=mcp_asset["version"],
            credential_version=mcp_asset["credential_version"],
        )
        svc.store.replace_bindings(scope, "default_assistant", [mcp_asset["id"]])
        items = command_catalog(manager, "default_assistant")
        names = [item["prompt_name"] for item in items if item["kind"] == "mcp_prompt"]
        assert names == ["safe_prompt"]
    finally:
        runtime_is_operator.reset(op_tok)
        runtime_user_id.reset(user_tok)
        runtime_auth_scope.reset(scope_tok)

    # questions.py: token_bucket with underscore allowed; fullwidth credential rejected.
    normalized = normalize_questions([{
        "question": "选择 token_bucket 算法参数？",
        "options": [{"label": "平滑突发"}, {"label": "严格限速"}],
    }])
    assert len(normalized) == 1
    with pytest.raises(QuestionValidationError):
        normalize_questions([{
            "question": "请输入你的ｐａｓｓｗｏｒｄ",
            "options": [{"label": "A"}, {"label": "B"}],
        }])

    # inputs.py: fullwidth credential rejected.
    with pytest.raises(ValueError):
        checked_form({
            "type": "object",
            "additionalProperties": False,
            "properties": {"field1": {"type": "string", "title": "请输入ｐａｓｓｗｏｒｄ"}},
        })

    # missing_interview_context strips /grilling:<asset_id> disambiguated token.
    cmd = {"kind": "skill", "name": "grilling", "token": "/grilling:ext_123"}
    assert missing_interview_context("/grilling:ext_123 请继续访谈", cmd, []) is True
    assert missing_interview_context("/grilling:ext_123 请继续访谈", None, []) is True


def test_bot_manager_topology_and_append_history_do_not_deadlock(tmp_path):
    manager = BotManager(data_dir=str(tmp_path / "data"))
    scope_tok = runtime_auth_scope.set(AuthScope(issuer="", tenant_id="", subject="local"))
    user_tok = runtime_user_id.set("local")
    errors = []

    def writer():
        try:
            for i in range(25):
                manager.append_history("default_assistant", "user", f"msg {i}")
        except Exception as exc:
            errors.append(exc)

    def reader():
        try:
            for _ in range(25):
                topo = manager.get_orchestration_topology()
                assert "nodes" in topo
        except Exception as exc:
            errors.append(exc)

    try:
        t1 = threading.Thread(target=writer)
        t2 = threading.Thread(target=reader)
        t1.start()
        t2.start()
        t1.join(timeout=10)
        t2.join(timeout=10)
        assert not t1.is_alive() and not t2.is_alive()
        assert errors == []
    finally:
        runtime_user_id.reset(user_tok)
        runtime_auth_scope.reset(scope_tok)


def test_pdf_report_regex_linear_time_on_unclosed_brackets():
    t0 = time.perf_counter()
    pdf_bytes = render_pdf_report("标题", "[a" * 5000)
    elapsed = time.perf_counter() - t0
    assert pdf_bytes.startswith(b"%PDF-")
    assert elapsed < 3.0


def test_executor_transport_rejects_huge_integer():
    with pytest.raises(ValueError, match="整数位数"):
        encode_message({"n": 10**5000}, 1024 * 1024)


def test_package_accounting_orphan_stage_does_not_poison_canonical_digest(tmp_path):
    service = ExtensionService.for_manager(
        BotManager(data_dir=str(tmp_path / "data"))
    )
    digest = "a" * 64
    stage = service.blobs.root / f".stage-{digest}"
    stage.mkdir(parents=True)
    (stage / "partial.txt").write_bytes(b"123")
    accounting = PackageAccounting(service.store, service.blobs)
    accounting.ensure_accounted()
    # Canonical digest was not poisoned by the orphan partial stage.
    accounting.reserve(("https://idp.test", "t1", "alice"), digest, 5000)


def test_observation_watch_reservation_fits_two_copies_of_12k_uris():
    uris = [f"https://example.com/r/{i}/" + "a" * 1450 for i in range(8)]
    assert len(encode(uris, limit=12 * 1024)) <= 12 * 1024
    result = {
        "honored": {"resource_subscriptions": uris, "tools": True, "resources": True, "prompts": True},
        "resource_snapshots": [{"uri": u, "digest": "0" * 64, "bytes": 10, "updated_at": 1700000000.0} for u in uris],
        "catalog_snapshot": {"tools": 1, "resources": 8, "prompts": 0},
    }
    assert len(encode(result, limit=WATCH_RESERVATION)) <= WATCH_RESERVATION


def test_migration_session_id_and_local_owner_match_runtime(tmp_path):
    from scripts.migrate_json_metadata_to_sqlite import migrate

    data_root = tmp_path / "data"
    bot_dir = data_root / "bots" / "local-bot"
    bot_dir.mkdir(parents=True)
    (bot_dir / "bot.json").write_text(
        json.dumps({
            "id": "local-bot",
            "name": "Local Bot",
            "owner_id": "local",
            "visibility": "private",
            "learned_guidelines": [{"id": "g1", "instruction": "Always verify", "reason": "test"}],
        }),
        encoding="utf-8",
    )
    (bot_dir / "history.json").write_text(
        json.dumps([{"id": "m1", "role": "user", "content": "hello migrated"}]),
        encoding="utf-8",
    )
    db_path = tmp_path / "studio.sqlite3"
    migrate(data_root=data_root, store=SqliteMetadataMigrationStore(str(db_path)), apply=True, partition_map={})

    runtime_store = SqliteBotMetadataStore(str(db_path))
    bot = runtime_store.get_bot("local-bot")
    assert bot is not None
    assert [g["id"] for g in bot.get("learned_guidelines", [])] == ["g1"]
    conv = runtime_store.read_conversation(bot_id="local-bot", limit=20, issuer="", tenant_id="", owner_subject="")
    assert [m["content"] for m in conv["history"]] == ["hello migrated"]


def test_sync_job_stale_pending_does_not_permanently_wedge(tmp_path):
    store = SqliteSyncJobStore(str(tmp_path / "studio.sqlite3"))
    first = store.reserve(
        task_id="job-1", kind="docs_tree", issuer="", tenant_id="",
        owner_subject="alice", idempotency_key=None, is_admin=True,
    )
    assert first["status"] == "started"
    # Age the PENDING row past lease expiry.
    conn = store._open()
    try:
        conn.execute("UPDATE sync_jobs SET created_at = ? WHERE task_id = 'job-1'", (time.time() - 3600,))
        conn.commit()
    finally:
        conn.close()
    second = store.reserve(
        task_id="job-2", kind="docs_tree", issuer="", tenant_id="",
        owner_subject="alice", idempotency_key=None, is_admin=True,
    )
    assert second["status"] == "started"


def test_backup_sqlite_rejects_missing_source_and_tc3_does_not_fallback_to_im_secret(tmp_path):
    from scripts.backup_sqlite import create_backup

    missing = tmp_path / "missing.sqlite3"
    with pytest.raises(FileNotFoundError):
        create_backup(str(missing), tmp_path / "out.sqlite3")
    assert not missing.exists()

    client = TencentCloudApi3Client(config={"tc_secret_id": "AKID123", "tc_secret_key": "", "secret_key": "im_usersig_secret"})
    with pytest.raises(ValueError):
        client._get_credentials()


def test_batch_in_process_idempotent_replay_and_scoped_history(tmp_path):
    import core.task_runner as tr

    old_db = tr.IDEMPOTENCY_DB_PATH
    old_results = tr.RESULTS_DIR
    old_history = tr.HISTORY_PATH
    db_file = str(tmp_path / "batch.sqlite3")
    tr.IDEMPOTENCY_DB_PATH = db_file
    tr.RESULTS_DIR = str(tmp_path / "results")
    tr.HISTORY_PATH = str(tmp_path / "history.json")
    try:
        runner = tr.TaskRunner()
        task1 = runner.create_task(
            "openim_sendmsg", [{"To_Account": "u1"}], delay_sec=0.5, dry_run=True,
            idempotency_key="idem-same-proc", owner_id="alice", issuer="iss", tenant_id="t1",
        )
        task1.status = "RUNNING"
        task1._started = True
        replay = runner.create_task(
            "openim_sendmsg", [{"To_Account": "u1"}], delay_sec=0.5, dry_run=True,
            idempotency_key="idem-same-proc", owner_id="alice", issuer="iss", tenant_id="t1",
        )
        assert replay is task1
        assert replay.idempotent_replay is True
        assert runner.start_task(replay.task_id, recover_reserved=True) is True

        # Scoped load_history isolates tenants before LIMIT 50.
        store = SqliteTaskStore(db_file)
        store.create_batch_task({
            "task_id": "tenant-b-old", "issuer": "iss", "tenant_id": "t2",
            "owner_subject": "bob", "api_id": "a1", "status": "COMPLETED", "total": 1,
        })
        for i in range(55):
            store.create_batch_task({
                "task_id": f"tenant-a-{i}", "issuer": "iss", "tenant_id": "t1",
                "owner_subject": "alice", "api_id": "a1", "status": "COMPLETED", "total": 1,
            })
        bob_history = tr.load_history(issuer="iss", tenant_id="t2", owner_subject="bob", include_all=False)
        assert [row["task_id"] for row in bob_history] == ["tenant-b-old"]
    finally:
        tr.IDEMPOTENCY_DB_PATH = old_db
        tr.RESULTS_DIR = old_results
        tr.HISTORY_PATH = old_history


def test_build_require_runtime_survives_candidate_discard_when_another_asset_uses_artifact(tmp_path):
    service = ExtensionService.for_manager(
        BotManager(data_dir=str(tmp_path / "data"))
    )
    scope = AuthScope(issuer="https://idp.test", tenant_id="t1", subject="alice")
    builds = PackageBuilds(service.store)
    versions = RuntimeVersions(service)
    now = time.time()
    runtime_json = encode({"image": "tc-studio-mcp-build-test@sha256:" + "a" * 64, "command": ["/bin/true"], "secret_env_names": [], "network": "none"})
    art1 = "1" * 64
    art2 = "2" * 64
    with service.store.connection(write=True) as conn:
        for idx, (bid, aid, iid) in enumerate([("b1", art1, "int1"), ("b2", art2, "cand2")], start=1):
            conn.execute(
                "INSERT INTO extension_package_builds(id,issuer,tenant_id,spec_json,profile_json,state,artifact_id,created_at,updated_at) VALUES(?,?,?,?,?,'succeeded',?,?,?)",
                (bid, scope.issuer, scope.tenant_id, "{}", "{}", aid, now, now),
            )
            conn.execute(
                "INSERT INTO extension_build_artifacts(id,build_id,runtime_json,manifest_json,created_at) VALUES(?,?,?,?,?)",
                (aid, bid, runtime_json, "{}", now),
            )
            conn.execute(
                "INSERT INTO extension_build_intents(id,issuer,tenant_id,owner_subject,build_id,name,state,intent_kind,created_at,updated_at) VALUES(?,?,?,?,?,?,'installed',?,?,?)",
                (iid, scope.issuer, scope.tenant_id, scope.subject, bid, f"pkg{idx}", "candidate" if idx == 2 else "install", now, now),
            )
    m1 = service.store.save_asset(scope, kind="mcp", name="M1", config={"transport": "stdio", "build_artifact_id": art1, "auth_type": "none"})
    service.store.save_asset(scope, kind="mcp", name="M2", config={"transport": "stdio", "build_artifact_id": art2, "auth_type": "none"})
    with service.store.connection(write=True) as conn:
        conn.execute(
            "INSERT INTO extension_runtime_versions(id,issuer,tenant_id,owner_subject,asset_id,artifact_id,source_version,state,created_at,updated_at) VALUES(?,?,?,?,?,?,?,'candidate',?,?)",
            ("cand2", scope.issuer, scope.tenant_id, scope.subject, m1["id"], art2, m1["version"], now, now),
        )
    versions.discard(scope, m1["id"], "cand2", m1["version"])
    # M2 still references art2; public_assets and require_runtime must continue succeeding.
    assert builds.runtime(scope, art2)["command"] == ["/bin/true"]
    assert len(service.public_assets(scope)) == 2


def test_code_parsing_error_prompt_and_friendly_observation(tmp_path):
    from types import SimpleNamespace
    from smolagents.utils import AgentParsingError
    from core.agent.engine import AgentEngine, format_execution_observation

    manager = BotManager(data_dir=str(tmp_path / "data"))
    engine = AgentEngine(manager)
    bot = manager.get_bot("default_assistant")
    assert bot is not None
    prompt = engine.assemble_system_prompt(bot)
    assert "<code>" in prompt and "final_answer(" in prompt

    dummy_logger = SimpleNamespace(log_error=lambda _msg: None)
    err = AgentParsingError(
        "Error in code parsing:\nYour code snippet is invalid, because the regex pattern <code>(.*?)</code> was not found in it.\n你好！",
        dummy_logger,
    )
    rendered = format_execution_observation(err, 1)
    assert "模型输出格式纠错重试" in rendered
    assert "regex pattern" not in rendered

    run = AgentRun("parse-retry-run", "default_assistant", "你好")
    run.dispatch_event("execution_result", {"step": 1, "output": rendered, "status": "error", "kind": "format_retry"})
    snapshot = run.to_dict()
    assert snapshot["execution_logs"][0]["kind"] == "format_retry"
    assert snapshot["execution_logs"][0]["status"] == "error"
    assert "严禁导入 `os`" in prompt


def test_sandbox_preloads_authorized_safe_modules_without_widening_or_leaking_state():
    from core.agent.constants import AUTHORIZED_IMPORTS
    from core.agent.engine import KillablePythonExecutor

    # Authorized evaluator preloads json and still blocks os and allows variable rebinding.
    ev = create_local_evaluator(AUTHORIZED_IMPORTS)
    ev.send_tools({})
    assert ev('json.dumps({"ok": True})').output == '{"ok": true}'
    assert ev('time = "10:00"\ntime').output == "10:00"
    with pytest.raises(Exception, match="not allowed"):
        ev("import os")

    # Low-level evaluator without json authorization does not preload json.
    restricted = create_local_evaluator([])
    restricted.send_tools({})
    with pytest.raises(Exception, match="not defined"):
        restricted('json.dumps({"ok": True})')

    # KillablePythonExecutor works across steps and never serializes modules as strings into state.
    executor = KillablePythonExecutor(AUTHORIZED_IMPORTS, force_spawn=True, timeout_seconds=5)
    try:
        executor.send_tools({})
        out1 = executor('res = {"k": "中文"}\njson.dumps(res, ensure_ascii=False)')
        assert out1.output == '{"k": "中文"}'
        assert "json" not in executor.state
        assert executor.state["res"] == {"k": "中文"}
        out2 = executor('print(json.dumps(res, ensure_ascii=False))')
        assert '{"k": "中文"}' in out2.logs
    finally:
        executor.close()


def test_sandbox_coding_rules_respect_capability_toggles(tmp_path):
    from core.agent.capabilities import POLICY_KEY, load_capability_snapshot
    from core.agent.engine import AgentEngine

    manager = BotManager(data_dir=str(tmp_path / "data"))
    engine = AgentEngine(manager)
    bot = manager.create_bot("cap-prompt-test", "Plain", base_prompt="Be concise", owner_id="local")

    # Disable all file/cloud/web/mcp tools: protocol & import prohibitions remain, tool names must be absent.
    manager.settings_store.set(
        POLICY_KEY,
        {
            "schema_version": 4,
            "disabled_ids": ["files", "pdf", "cloud", "live_urls", "mcp"],
            "enabled_ids": [],
            "web_read": {},
            "extension_network": {"mode": "all_public"},
        },
    )
    snap_none = load_capability_snapshot(manager)
    prompt_none = engine.assemble_system_prompt(bot, capability_snapshot=snap_none)
    assert "<code>" in prompt_none and "final_answer(" in prompt_none
    assert "严禁导入 `os`" in prompt_none
    for forbidden in ("read_file", "save_file", "publish_file", "cloud_call", "im_call", "live_call", "read_web_page", "use_mcp_connection"):
        assert forbidden not in prompt_none

    # Enable files only: file tools appear, cloud/web/mcp tools stay absent.
    manager.settings_store.set(
        POLICY_KEY,
        {
            "schema_version": 4,
            "disabled_ids": ["pdf", "cloud", "live_urls", "mcp"],
            "enabled_ids": [],
            "web_read": {},
            "extension_network": {"mode": "all_public"},
        },
    )
    snap_files = load_capability_snapshot(manager)
    prompt_files = engine.assemble_system_prompt(bot, capability_snapshot=snap_files)
    assert "read_file" in prompt_files and "save_file" in prompt_files and "publish_file" in prompt_files
    for forbidden in ("cloud_call", "im_call", "live_call", "read_web_page", "use_mcp_connection"):
        assert forbidden not in prompt_files

    # Enable cloud only: cloud tools appear, file/web/mcp tools stay absent.
    manager.settings_store.set(
        POLICY_KEY,
        {
            "schema_version": 4,
            "disabled_ids": ["files", "pdf", "live_urls", "mcp"],
            "enabled_ids": [],
            "web_read": {},
            "extension_network": {"mode": "all_public"},
        },
    )
    snap_cloud = load_capability_snapshot(manager)
    prompt_cloud = engine.assemble_system_prompt(bot, capability_snapshot=snap_cloud)
    assert "cloud_call" in prompt_cloud and "im_call" in prompt_cloud and "live_call" in prompt_cloud
    for forbidden in ("read_file", "save_file", "publish_file", "read_web_page", "use_mcp_connection"):
        assert forbidden not in prompt_cloud
