"""Independent Antigravity agent/persistence reproductions on synthetic data."""

from contextlib import ExitStack, contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock
import time
import threading
import sqlite3
import asyncio
import io
import zipfile

import pytest

from core.runtime_context import (
    AuthScope, runtime_agent_invocation, runtime_auth_scope,
    runtime_is_admin, runtime_user_id,
)


@contextmanager
def identity(subject="owner", issuer="https://issuer.example", tenant="tenant-a", admin=False):
    values = (
        (runtime_auth_scope, AuthScope(issuer, tenant, subject)),
        (runtime_user_id, subject),
        (runtime_is_admin, admin),
    )
    tokens = [(var, var.set(value)) for var, value in values]
    try:
        yield
    finally:
        for var, token in reversed(tokens):
            var.reset(token)


@pytest.fixture
def manager(tmp_path):
    from core.agent.bot_manager import BotManager
    return BotManager(data_dir=str(tmp_path / "data"))


@pytest.fixture
def agent_harness(manager, monkeypatch):
    import core.agent.engine as module
    from core.agent.memory import memory_manager

    monkeypatch.setattr(module, "UniversalCloudClient", MagicMock())
    engine = module.AgentEngine(manager)
    monkeypatch.setattr(engine, "create_model", MagicMock())
    monkeypatch.setattr(engine, "get_effective_llm_config", lambda bot: SimpleNamespace(
        model_name="synthetic-model", provider="openai", max_steps=1,
    ))
    monkeypatch.setattr(engine, "assemble_system_prompt", lambda bot, **kwargs: "Synthetic prompt")
    capabilities = SimpleNamespace(
        files=[], tools=[], scope={}, uploads_dir=manager._uploads_dir("default_assistant"),
        close=MagicMock(), prompt_description=lambda: "",
    )
    monkeypatch.setattr(module, "CapabilitySession", lambda *args, **kwargs: capabilities)
    executor = MagicMock()
    executor.state = {}
    monkeypatch.setattr(module, "_create_code_executor", lambda *args, **kwargs: executor)
    monkeypatch.setattr(module, "_install_sandbox_scope", lambda *args: None)
    monkeypatch.setattr(module.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(memory_manager, "build_hierarchical_context", lambda **kwargs: SimpleNamespace(task_prompt="task"))
    monkeypatch.setattr(memory_manager, "on_turn_completed", lambda **kwargs: None)
    agent = SimpleNamespace(
        state={}, python_executor=executor, memory=SimpleNamespace(steps=[]),
        run=MagicMock(),
    )
    monkeypatch.setattr(module, "CodeAgent", lambda **kwargs: agent)
    return engine, agent, executor


@pytest.mark.parametrize("exhausted", [False, True])
def test_final_answer_examples_are_never_rescue_executed(agent_harness, exhausted):
    from smolagents import AgentMaxStepsError
    from smolagents.memory import ActionStep, FinalAnswerStep, Timing, ToolCall

    engine, agent, executor = agent_harness
    error = AgentMaxStepsError("Reached max steps", MagicMock()) if exhausted else None
    step = ActionStep(step_number=1, timing=Timing(start_time=0.0), observations="ok", error=error)
    agent.memory.steps = [step]
    example = '示例仅供参考：\n```python\nprint("display code must never run")\n```'
    agent.run.return_value = iter([
        ToolCall(name="python_interpreter", arguments="print('real step')", id="one"),
        step, FinalAnswerStep(output=example),
    ])

    events = list(engine.run_agent_stream("default_assistant", "show an example"))

    executor.assert_not_called()
    assert [event["data"]["status"] for event in events if event["event"] == "done"] == [
        "max_steps_reached" if exhausted else "success"
    ]
    assert len([event for event in events if event["event"] == "code_start"]) == 1
    assert "display code must never run" in engine.manager.get_history("default_assistant")[-1]["content"]


def test_delegation_sets_child_invocation_and_restores_parent(agent_harness):
    engine, agent, _ = agent_harness
    seen = []
    agent.run.side_effect = lambda *args: seen.append(runtime_agent_invocation.get()) or "child result"
    parent = ("run-parent", "default_assistant")
    token = runtime_agent_invocation.set(parent)
    try:
        with ExitStack() as resources:
            assert engine._execute_subtask(
                "default_assistant", "css_live_operator", "task", resources=resources,
            ) == "child result"
        assert seen == [("run-parent", "css_live_operator")]
        assert runtime_agent_invocation.get() == parent
    finally:
        runtime_agent_invocation.reset(token)


def test_failed_delegation_pairs_user_with_error_history(agent_harness):
    engine, agent, _ = agent_harness
    agent.run.side_effect = RuntimeError("synthetic child failure")
    with pytest.raises(RuntimeError, match="synthetic child failure"), ExitStack() as resources:
        engine._execute_subtask("default_assistant", "css_live_operator", "task", resources=resources)
    history = engine.manager.get_history("css_live_operator")
    assert [item["role"] for item in history[-2:]] == ["user", "assistant"]
    assert "异常" in history[-1]["content"]


def test_failed_action_is_not_persisted_as_success(agent_harness):
    from smolagents import AgentExecutionError
    from smolagents.memory import ActionStep, FinalAnswerStep, Timing, ToolCall

    engine, agent, _ = agent_harness
    step = ActionStep(step_number=1, timing=Timing(start_time=0.0),
                      error=AgentExecutionError("synthetic action failed", MagicMock()))
    agent.memory.steps = [step]
    agent.run.return_value = iter([
        ToolCall(name="python_interpreter", arguments="raise ValueError('failed')", id="failed"),
        step, FinalAnswerStep(output="执行未成功"),
    ])
    events = list(engine.run_agent_stream("default_assistant", "task"))
    metadata = engine.manager.get_history("default_assistant")[-1]["metadata"]
    assert metadata["code_blocks"][0]["status"] == "error"
    assert any(event["event"] == "execution_result" and event["data"]["status"] == "error" for event in events)


def test_clear_history_cannot_be_undone_by_inflight_finalization(agent_harness, monkeypatch):
    import apis.agent as api
    from smolagents.memory import FinalAnswerStep

    engine, agent, _ = agent_harness
    manager = engine.manager
    agent.run.return_value = iter([FinalAnswerStep(output="old result")])
    finalizing, release, stopped = threading.Event(), threading.Event(), threading.Event()
    errors = []

    def record_stats(*args):
        finalizing.set()
        assert release.wait(5)

    def run():
        try:
            list(engine.run_agent_stream("default_assistant", "old task", stop_checker=stopped.is_set))
        except BaseException as exc:
            errors.append(exc)

    monkeypatch.setattr(manager, "record_run_stats", record_stats)
    monkeypatch.setattr(api, "bot_manager", manager)
    monkeypatch.setattr(api, "agent_run_manager", SimpleNamespace(stop_run=lambda *args: stopped.set()))
    user = SimpleNamespace(subject="local", issuer="", tenant_id="")
    worker = threading.Thread(target=run)
    worker.start()
    assert finalizing.wait(5)
    cleared = threading.Event()

    def clear():
        try:
            api.clear_bot_history("default_assistant", delete_files=False, user=user)
        except BaseException as exc:
            errors.append(exc)
        finally:
            cleared.set()

    mutation = threading.Thread(target=clear)
    mutation.start()
    # Before the fix, clear completes while the old finalizer can still append.
    cleared.wait(0.1)
    release.set()
    worker.join(5)
    mutation.join(5)
    assert not worker.is_alive() and not mutation.is_alive()
    assert not errors
    assert manager.get_history("default_assistant") == []


def test_private_owner_and_admin_run_share_conversation_slot(manager, monkeypatch):
    from core.agent.run_manager import AgentRunManager
    with identity():
        bot = manager.create_bot("private-review", "Private", owner_id="owner")
        assert manager._metadata_scope(bot.id, "owner") == manager._metadata_scope(bot.id, "admin")
    runs = AgentRunManager()
    monkeypatch.setattr("core.agent.run_manager.threading.Thread.start", lambda thread: None)
    first = runs.start_run(bot.id, "owner task", None, manager, user_id="owner", is_admin=False,
                           issuer=bot.issuer, tenant_id=bot.tenant_id)
    second = runs.start_run(bot.id, "admin task", None, manager, user_id="admin",
                            issuer=bot.issuer, tenant_id=bot.tenant_id)
    assert first.is_stopped
    assert runs.get_active_run(bot.id, "owner", bot.issuer, bot.tenant_id) is second
    assert runs.get_active_run(bot.id, "admin", bot.issuer, bot.tenant_id) is second
    assert runs.get_active_run(bot.id, "owner", bot.issuer, "tenant-b") is None


@pytest.mark.parametrize("change", [
    {"enabled_ids": "web_read"},
    {"disabled_ids": ""},
    {"enabled_ids": ["web_read"], "disabled_ids": ["web_read"]},
    {"extra_field": True},
    {"schema_version": 2.0},
    {"web_read": {}},
    {"enabled_ids": ["web_read", "web_read"]},
    {"disabled_ids": ["unknown_capability"]},
])
def test_persisted_policy_readers_reject_the_same_malformed_record(manager, change):
    from core.agent.capabilities import CapabilityPolicyError, POLICY_KEY, load_capability_snapshot
    from core.agent.web_policy import WebAccessError
    from core.network_settings import NetworkConfigurationError, extension_rules, web_request_policy

    policy = {"schema_version": 2, "enabled_ids": ["web_read"], "disabled_ids": [],
              "web_read": {"allowed_domains": ["pages.example.test"]}, **change}
    manager.settings_store.set(POLICY_KEY, policy)
    with pytest.raises(CapabilityPolicyError):
        load_capability_snapshot(manager)
    with pytest.raises(NetworkConfigurationError):
        extension_rules(AuthScope(), manager.settings_store)
    with pytest.raises(WebAccessError):
        web_request_policy(str(manager.database_path), AuthScope())


def test_web_worker_keeps_network_configuration_error(monkeypatch):
    import core.agent.web_access as web
    from core.agent.web_policy import WebReadPolicy
    from core.network_settings import NetworkConfigurationError

    def invalid_network(*args):
        raise NetworkConfigurationError("synthetic invalid deployment network")

    monkeypatch.setattr(web, "web_origin_approved", invalid_network)
    token = web._web_network_context.set(("synthetic.sqlite3", "", ""))
    try:
        with pytest.raises(NetworkConfigurationError, match="synthetic invalid deployment"):
            web._read_in_worker("https://pages.example.test", WebReadPolicy(), time.monotonic() + 3)
    finally:
        web._web_network_context.reset(token)


def test_deleting_missing_upload_removes_metadata_and_releases_quota(manager):
    bot_id = "default_assistant"
    manager.register_bot_file(bot_id, file_id="missing-file", original_name="report.txt",
                              stored_name="f_missing_report.txt", content_type="text/plain",
                              size_bytes=10, sha256=None)
    scope = manager._metadata_scope(bot_id)
    assert manager.metadata_store.find_file(bot_id, "report.txt", **scope)
    assert manager.delete_bot_file(bot_id, "report.txt")
    assert manager.metadata_store.find_file(bot_id, "report.txt", **scope) is None


def test_suffix_upload_deletion_cleans_metadata(manager):
    bot_id = "default_assistant"
    stored_name = "f_suffix_report.txt"
    path = Path(manager._uploads_dir(bot_id)) / stored_name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("synthetic")
    manager.register_bot_file(bot_id, file_id="suffix-file", original_name="different.txt",
                              stored_name=stored_name, content_type="text/plain", size_bytes=9, sha256=None)
    assert manager.delete_bot_file(bot_id, "report.txt")
    assert not path.exists()
    assert manager.metadata_store.list_files(bot_id, **manager._metadata_scope(bot_id)) == []


def legacy_rag_database(*, repaired=False):
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    key = "" if repaired else "PRIMARY KEY"
    connection.executescript(f"""
        CREATE TABLE bots (bot_id TEXT PRIMARY KEY);
        INSERT INTO bots VALUES ('a'), ('b');
        CREATE TABLE rag_documents (
            document_id TEXT {key}, bot_id TEXT NOT NULL, issuer TEXT, tenant_id TEXT,
            owner_subject TEXT, name TEXT, blob_uri TEXT, status TEXT, version INTEGER,
            metadata_json TEXT, created_at TEXT, updated_at TEXT
        );
        CREATE TABLE rag_chunks (
            document_id TEXT NOT NULL, chunk_index INTEGER, content TEXT,
            metadata_json TEXT, created_at TEXT,
            PRIMARY KEY (document_id, chunk_index)
        );
    """)
    return connection


def legacy_document(connection, doc_id, bot_id):
    connection.execute("INSERT INTO rag_documents VALUES (?, ?, 'issuer', 'tenant', 'owner', ?, NULL, 'ready', 1, '{}', 'now', 'now')",
                       (doc_id, bot_id, f"{doc_id}.txt"))


def test_supported_legacy_rag_schema_prevents_duplicate_ids_and_migrates_safely():
    from core.persistence import _migrate_rag_documents_to_scoped_keys
    with legacy_rag_database() as connection:
        legacy_document(connection, "shared-id", "a")
        with pytest.raises(sqlite3.IntegrityError):
            legacy_document(connection, "shared-id", "b")
        legacy_document(connection, "second-id", "b")
        connection.execute("INSERT INTO rag_chunks VALUES ('shared-id', 0, 'only a', '{}', 'now')")
        connection.execute("INSERT INTO rag_chunks VALUES ('second-id', 0, 'only b', '{}', 'now')")
        connection.commit()
        _migrate_rag_documents_to_scoped_keys(connection)
        _migrate_rag_documents_to_scoped_keys(connection)
        rows = connection.execute("SELECT d.bot_id, c.content FROM rag_documents d JOIN rag_chunks c USING(document_key) ORDER BY d.bot_id").fetchall()
        assert [tuple(row) for row in rows] == [("a", "only a"), ("b", "only b")]
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.parametrize("second_bot", ["a", "b"])
def test_ambiguous_repaired_legacy_rag_fails_without_reassigning_chunks(second_bot):
    from core.persistence import _migrate_rag_documents_to_scoped_keys
    with legacy_rag_database(repaired=True) as connection:
        legacy_document(connection, "shared-id", "a")
        legacy_document(connection, "shared-id", second_bot)
        connection.execute("INSERT INTO rag_chunks VALUES ('shared-id', 0, 'ambiguous ownership', '{}', 'now')")
        connection.commit()
        with pytest.raises(ValueError, match="重复文档标识"):
            _migrate_rag_documents_to_scoped_keys(connection)
        assert connection.execute("SELECT COUNT(*) FROM rag_documents").fetchone()[0] == 2
        assert connection.execute("SELECT content FROM rag_chunks").fetchone()[0] == "ambiguous ownership"
        assert not connection.execute("SELECT 1 FROM sqlite_master WHERE name LIKE '%_v2'").fetchall()


def test_zip_export_uses_published_files_and_original_names(manager, monkeypatch):
    import apis.agent as api

    bot_id = "default_assistant"
    uploads = Path(manager._uploads_dir(bot_id))
    uploads.mkdir(parents=True, exist_ok=True)
    published = [("f_123_0123456789ab_input.txt", "input.txt"),
                 ("g_" + "a" * 32 + "_report.txt", "report.txt")]
    for index, (stored, original) in enumerate(published):
        (uploads / stored).write_text("published")
        manager.register_bot_file(bot_id, file_id=f"published-{index}", original_name=original,
                                  stored_name=stored, content_type="text/plain", size_bytes=9, sha256=None)
    for name in [
        "g_" + "b" * 32 + "_unpublished.txt",
        "legacy-unpublished.txt",
        "scratch.tmp",
        "scratch.bin",
    ]:
        (uploads / name).write_text("unpublished working data")
    monkeypatch.setattr(api, "bot_manager", manager)
    monkeypatch.setattr(api, "_write_agent_audit", lambda *args, **kwargs: None)
    response = api.export_all_bot_files(bot_id, user=SimpleNamespace(subject="local", issuer="", tenant_id=""))

    async def body():
        return b"".join([chunk async for chunk in response.body_iterator])

    with zipfile.ZipFile(io.BytesIO(asyncio.run(body()))) as archive:
        assert set(archive.namelist()) == {"input.txt", "report.txt"}
        assert all(archive.read(name) == b"published" for name in archive.namelist())


def test_implicit_local_model_port_must_still_be_allowed(monkeypatch):
    from core.agent.model_url_guard import UnsafeModelUrlError, validate_model_base_url
    monkeypatch.setenv("TC_STUDIO_LOCAL_MODEL_ALLOWED_PORTS", "8080")
    with pytest.raises(UnsafeModelUrlError, match="端口"):
        validate_model_base_url("http://localhost")
    assert validate_model_base_url("http://localhost:8080") == "http://localhost:8080"


@pytest.mark.parametrize("address", ["169.254.170.2", "169.254.1.2", "fe80::1", "::ffff:a9fe:aa02"])
def test_approved_web_origin_cannot_reach_link_local_metadata(monkeypatch, address):
    import ipaddress
    import socket
    import core.agent.web_access as web
    from core.agent.web_policy import WebAccessError
    family = socket.AF_INET if ipaddress.ip_address(address).version == 4 else socket.AF_INET6
    monkeypatch.setattr(web.socket, "getaddrinfo", lambda *args, **kwargs: [
        (family, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (address, 443)),
    ])
    with pytest.raises(WebAccessError):
        web._resolve_public_addresses("pages.example.test", 443, approved=True)


def test_web_read_final_check_observes_private_origin_revocation(manager, monkeypatch):
    import core.agent.web_access as web
    from core.agent.capabilities import CapabilityContext, load_capability_snapshot, update_capability_policy
    from core.agent.web_policy import WebAccessError

    initial = load_capability_snapshot(manager)
    snapshot = update_capability_policy(manager, [], expected_version=0, catalog_version=initial.catalog_version,
                                        enabled_ids=["web_read"], web_read={"allowed_domains": ["pages.example.test"]})
    approved = [True]

    def finish_read(*args):
        approved[0] = False
        return {"bytes_read": 9, "status": 200, "text": "private data"}

    monkeypatch.setattr(web, "web_origin_approved", lambda *args: approved[0])
    monkeypatch.setattr(web, "_read_in_worker", finish_read)
    reader = web.bind_web_reader(CapabilityContext("default_assistant", manager, None, snapshot=snapshot))
    with pytest.raises(WebAccessError, match="撤销"):
        reader("https://pages.example.test")


def disabled_snapshot(manager):
    from core.agent.capabilities import POLICY_KEY, load_capability_snapshot
    manager.settings_store.set(POLICY_KEY, {"schema_version": 4, "disabled_ids": [
        "knowledge", "script_skills", "memory", "prompt", "bot_creation", "delegation", "pdf", "files", "cloud", "charts", "live_urls",
    ], "enabled_ids": [], "web_read": {}, "extension_network": {"mode": "all_public"}})
    return load_capability_snapshot(manager)


def test_system_prompt_respects_disabled_capabilities(manager, monkeypatch):
    import core.agent.engine as module
    from core.agent.rag_manager import rag_manager

    disabled_snapshot(manager)
    bot = manager.create_bot("prompt-review", "Plain", base_prompt="Be concise", owner_id="local")
    monkeypatch.setattr(module, "UniversalCloudClient", MagicMock())
    engine = module.AgentEngine(manager)
    memories = MagicMock(return_value=[SimpleNamespace(key="private", content="memory must stay hidden")])
    skills = MagicMock(return_value=[])
    documents = MagicMock(return_value=[])
    monkeypatch.setattr(manager, "list_memories", memories)
    monkeypatch.setattr(manager, "list_script_skills", skills)
    monkeypatch.setattr(rag_manager, "list_documents", documents)
    prompt = engine.assemble_system_prompt(bot)
    for tool in ["cloud_call", "save_file", "create_pdf_report", "save_script_skill", "save_memory", "enhance_self_prompt", "call_agent", "render_chart"]:
        assert tool not in prompt
    assert "memory must stay hidden" not in prompt
    memories.assert_not_called()
    skills.assert_not_called()
    documents.assert_not_called()


def test_disabled_knowledge_does_not_run_background_recall(manager, monkeypatch):
    from core.agent.memory import HierarchicalMemoryManager
    from core.agent.rag_manager import rag_manager

    disabled_snapshot(manager)
    bot = manager.create_bot("knowledge-review", "Plain", base_prompt="Be concise", owner_id="local")
    search = MagicMock(return_value=[])
    monkeypatch.setattr(rag_manager, "search", search)
    HierarchicalMemoryManager().build_hierarchical_context(
        bot.id, bot, "task", [], {}, [], "Be concise", manager, manager._uploads_dir(bot.id),
    )
    search.assert_not_called()


def test_memory_preview_keeps_latest_assistant_and_consistent_counts(manager, monkeypatch):
    import apis.agent as api
    import core.agent.engine as module

    monkeypatch.setattr(module, "UniversalCloudClient", MagicMock())
    engine = module.AgentEngine(manager)
    bot = manager.get_bot("default_assistant")
    manager.append_history(bot.id, "assistant", "latest reply must remain visible")
    monkeypatch.setattr(api, "bot_manager", manager)
    monkeypatch.setattr(api, "agent_engine", engine)
    preview = api._format_bot_response(bot)["hierarchical_memory"]
    assert preview is not None
    assert preview["working_memory_turns"] == 1
    assert preview["working_memory_chars"] > 0
    assert "latest reply must remain visible" in preview["assembled_task_prompt"]


@pytest.mark.parametrize("limits", [(1, 1024, 1), (4, 2048, 4), (None, None, None)])
def test_llm_config_preserves_valid_small_limits(manager, monkeypatch, limits):
    import apis.agent as api
    monkeypatch.setattr(api, "bot_manager", manager)
    steps, budget, turns = limits
    api.save_llm_config(api.LLMConfigPayload(provider="custom", model_name="test", max_steps=steps,
                                            context_budget=budget, max_context_turns=turns))
    config = manager.get_llm_config()
    assert (config.max_steps, config.context_budget, config.max_context_turns) == (
        steps if steps is not None else 30,
        budget if budget is not None else 32000,
        turns if turns is not None else 25,
    )


def test_existing_script_skill_has_a_version_without_prior_history(manager):
    bot_id = "default_assistant"
    manager.save_script_skill(bot_id, "existing", "legacy", "result = 1", {})
    with sqlite3.connect(manager.database_path) as connection:
        connection.execute("DELETE FROM bot_script_skill_versions")
    versions = manager.list_script_skill_versions(bot_id, "existing")
    assert len(versions) == 1 and versions[0]["revision"] == 1
    assert versions[0]["code_sha256"]


def test_skill_revision_number_is_not_a_lifetime_save_cap(manager):
    bot_id = "default_assistant"
    for revision in range(100):
        manager.save_script_skill(bot_id, "capped", "version", f"result = {revision}", {})
    with pytest.raises(ValueError, match="归档"):
        manager.save_script_skill(bot_id, "capped", "over quota", "result = 101", {}, expected_revision=100)
    with pytest.raises(ValueError, match="当前"):
        manager.archive_script_skill_version(bot_id, "capped", 100)
    manager.archive_script_skill_version(bot_id, "capped", 1)
    saved = manager.save_script_skill(bot_id, "capped", "new version", "result = 100", {}, expected_revision=100)
    assert saved.revision == 101
    versions = manager.list_script_skill_versions(bot_id, "capped")
    assert len(versions) == 100
