"""Explicit commands use scoped, enabled bindings and the normal extension runs."""

from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from core.agent.commands import CommandInvocation, command_catalog, load_command, resolve_command
from core.extensions.agent_tools import SkillPackageRun, McpConnectionRun
from core.extensions.bundles import BundleStore
from core.extensions.service import ExtensionService
from core.extensions.store import ExtensionConflict, ExtensionPermissionError, ExtensionStore
from core.runtime_context import AuthScope, runtime_auth_scope, runtime_is_operator


@pytest.fixture
def setup(tmp_path, monkeypatch):
    # Import route/engine aliases before temporarily replacing the policy loader.
    import app  # noqa: F401

    scope = AuthScope("command-issuer", "command-tenant", "alice")
    service = ExtensionService(ExtensionStore(str(tmp_path / "commands.db")), BundleStore(tmp_path / "blobs"), None)
    monkeypatch.setattr(ExtensionService, "for_manager", classmethod(lambda cls, manager: service))
    disabled = set()
    monkeypatch.setattr("core.agent.capabilities.load_capability_snapshot",
                        lambda _: SimpleNamespace(enabled=lambda capability, *_: capability not in disabled))
    context = SimpleNamespace(manager=object(), bot_id="public-bot", kind="agent", approval_requester=None)
    token, operator = runtime_auth_scope.set(scope), runtime_is_operator.set(True)
    try:
        yield scope, service, context, disabled
    finally:
        runtime_is_operator.reset(operator)
        runtime_auth_scope.reset(token)


def skill(setup, name="grilling", body="Ask one question and wait.", shared=False):
    scope, service, context, _ = setup
    created = service.create_skill_package(scope, f"---\nname: {name}\ndescription: Explicit command fixture\n---\n{body}\n",
                                           visibility="shared" if shared else "personal", admin=shared)
    asset_id = created["asset"]["id"]
    service.install(scope, asset_id, created["version"]["id"], expected_generation=0)
    bound = service.store.list_bindings(scope, context.bot_id)
    service.store.replace_bindings(scope, context.bot_id, [item["id"] for item in bound] + [asset_id])
    return created


def mcp(setup):
    scope, service, context, _ = setup
    asset = service.save_mcp(scope, name="Review", config={"url": "https://synthetic.example/mcp"})
    catalog = {"tools": [], "resources": [], "resource_templates": [], "prompts": [{
        "name": "review", "description": "Review selected topic",
        "arguments": [{"name": "topic", "required": True}],
    }]}
    service.store.save_catalog(scope, asset["id"], catalog, version=asset["version"], credential_version=asset["credential_version"])
    bound = service.store.list_bindings(scope, context.bot_id)
    service.store.replace_bindings(scope, context.bot_id, [item["id"] for item in bound] + [asset["id"]])
    return asset


def test_catalog_uses_only_local_enabled_bound_installations(setup, monkeypatch):
    scope, service, context, disabled = setup
    created = skill(setup)
    monkeypatch.setattr(service.mcp, "connect", lambda *a, **k: pytest.fail("Discovery must not contact MCP"))
    commands = command_catalog(context.manager, context.bot_id)
    assert len(commands) == 1 and commands[0]["token"] == "/grilling"
    assert commands[0]["version"] == created["version"]["id"]
    assert "text" not in commands[0] and "config" not in commands[0]
    disabled.add("skill_packages")
    assert command_catalog(context.manager, context.bot_id) == []
    disabled.clear()
    service.install(scope, created["asset"]["id"], created["version"]["id"], expected_generation=1, enabled=False)
    assert command_catalog(context.manager, context.bot_id) == []


@pytest.mark.parametrize("scope", [
    AuthScope("command-issuer", "command-tenant", "bob"),
    AuthScope("other-issuer", "command-tenant", "alice"),
    AuthScope("command-issuer", "other-tenant", "alice"),
])
def test_commands_are_private_to_full_identity(setup, scope):
    skill(setup)
    context = setup[2]
    selection = resolve_command(context.manager, context.bot_id, "/grilling task")
    token = runtime_auth_scope.set(scope)
    try:
        assert command_catalog(context.manager, context.bot_id) == []
        with pytest.raises(ExtensionPermissionError):
            resolve_command(context.manager, context.bot_id, "task", selection)
    finally:
        runtime_auth_scope.reset(token)


def test_slash_loads_full_skill_before_inference_without_running_scripts(setup):
    created = skill(setup, body="UNIQUE_EXPLICIT_SKILL_INSTRUCTIONS")
    context = setup[2]
    selected = resolve_command(context.manager, context.bot_id, "/grilling review the design")
    assert selected["asset_id"] == created["asset"]["id"]
    run = SkillPackageRun(context)
    try:
        loaded = load_command(context, {"skill_package": run}, selected)
        assert "UNIQUE_EXPLICIT_SKILL_INSTRUCTIONS" in loaded and "ask_user" in loaded
        assert selected["asset_id"] in run.activated
        assert run.use("read", selected["asset_id"], "SKILL.md", None)["version_id"] == selected["version"]
    finally:
        run.close()


def test_old_selection_conflicts_but_regeneration_pins_original_skill_version(setup):
    scope, service, context, _ = setup
    created = skill(setup, body="ORIGINAL_COMMAND_VERSION")
    selected = resolve_command(context.manager, context.bot_id, "/grilling task")
    changed = service.edit_skill_package(scope, created["asset"]["id"],
        "---\nname: grilling\ndescription: Updated fixture\n---\nNEW_COMMAND_VERSION\n",
        expected_version=created["asset"]["version"])
    service.install(scope, created["asset"]["id"], changed["version"]["id"], expected_generation=1)
    with pytest.raises(ExtensionConflict, match="版本已变更"):
        resolve_command(context.manager, context.bot_id, "/grilling task", selected)
    replay = resolve_command(context.manager, context.bot_id, "/grilling task", selected, replay=True)
    run = SkillPackageRun(context)
    try:
        loaded = load_command(context, {"skill_package": run}, replay)
        assert "ORIGINAL_COMMAND_VERSION" in loaded and "NEW_COMMAND_VERSION" not in loaded
        assert run.skill_packages[selected["asset_id"]]["version_id"] == selected["version"]
        with pytest.raises(ExtensionConflict, match="在途任务固定"):
            service.store.archive_version(scope, selected["asset_id"], selected["version"])
    finally:
        run.close()


def test_revoking_binding_after_selection_blocks_loading(setup):
    scope, service, context, _ = setup
    skill(setup)
    selected = resolve_command(context.manager, context.bot_id, "/grilling task")
    run = SkillPackageRun(context)
    try:
        service.store.replace_bindings(scope, context.bot_id, [])
        with pytest.raises(ExtensionPermissionError):
            load_command(context, {"skill_package": run}, selected)
    finally:
        run.close()


def test_mcp_prompt_arguments_use_bound_runtime_and_require_operator(setup, monkeypatch):
    mcp(setup)
    context = setup[2]
    entry = command_catalog(context.manager, context.bot_id)[0]
    assert entry["kind"] == "mcp_prompt" and entry["token"] == "/mcp:Review:review"
    selected = resolve_command(context.manager, context.bot_id, entry["token"] + ' {"topic":"rate limits"}')
    called = []
    run = McpConnectionRun(context)
    monkeypatch.setattr(run, "use", lambda *args, **_: called.append(args) or {"messages": [{"role": "user", "content": {"type": "text", "text": "Review safely"}}]})
    try:
        assert "Review safely" in load_command(context, {"mcp": run}, selected)
        assert called == [("get-prompt", entry["asset_id"], "review", {"topic": "rate limits"})]
        token = runtime_is_operator.set(False)
        try:
            assert command_catalog(context.manager, context.bot_id) == []
            with pytest.raises(ExtensionPermissionError):
                load_command(context, {"mcp": run}, selected)
        finally:
            runtime_is_operator.reset(token)
    finally:
        run.close()


@pytest.mark.parametrize("arguments", [{}, {"topic": "  "}, {"topic": "x", "undeclared": "x"}, {"topic": 3}])
def test_mcp_prompt_rejects_missing_unknown_and_non_string_arguments(setup, arguments):
    mcp(setup)
    context = setup[2]
    entry = command_catalog(context.manager, context.bot_id)[0]
    with pytest.raises(ValueError):
        resolve_command(context.manager, context.bot_id, "task", {**entry, "arguments": arguments})


def test_ordinary_messages_and_absolute_paths_keep_existing_behavior(setup):
    context = setup[2]
    for message in ("hello", "/Users/example/project/file.py", "https://example.test/a/b"):
        assert resolve_command(context.manager, context.bot_id, message) is None


def test_invocation_rejects_forged_fields_and_oversized_payloads():
    with pytest.raises(ValidationError):
        CommandInvocation(id="skill:x", version="v1", content="forged instructions")
    with pytest.raises(ValidationError):
        CommandInvocation(id="mcp_prompt:x", version="v1", arguments={"value": "x" * (128 * 1024)})


def test_duplicate_names_are_disambiguated_and_whitespace_is_supported(setup):
    first, second = skill(setup), skill(setup, shared=True)
    context = setup[2]
    commands = command_catalog(context.manager, context.bot_id)
    assert {item["token"] for item in commands} == {
        "/grilling:" + first["asset"]["id"], "/grilling:" + second["asset"]["id"],
    }
    for item in commands:
        assert resolve_command(context.manager, context.bot_id, item["token"] + "\ntask")["id"] == item["id"]


def test_archived_skill_version_cannot_be_replayed(setup):
    scope, service, context, _ = setup
    created = skill(setup)
    selected = resolve_command(context.manager, context.bot_id, "/grilling task")
    changed = service.edit_skill_package(scope, created["asset"]["id"],
        "---\nname: grilling\ndescription: Updated fixture\n---\nnew body\n",
        expected_version=created["asset"]["version"])
    service.install(scope, created["asset"]["id"], changed["version"]["id"], expected_generation=1)
    service.store.archive_version(scope, created["asset"]["id"], selected["version"])
    with pytest.raises(ExtensionConflict, match="已归档"):
        resolve_command(context.manager, context.bot_id, "task", selected, replay=True)


def test_mcp_resync_changes_version_and_stale_catalog_disappears(setup):
    scope, service, context, _ = setup
    asset = mcp(setup)
    selected = resolve_command(context.manager, context.bot_id, '/mcp:Review:review {"topic":"design"}')
    catalog = service.store.get_catalog(scope, asset["id"])["catalog"]
    catalog["prompts"][0]["description"] = "Changed remote contract"
    service.store.save_catalog(scope, asset["id"], catalog, version=asset["version"], credential_version=asset["credential_version"])
    with pytest.raises(ExtensionConflict):
        resolve_command(context.manager, context.bot_id, "task", selected, replay=True)
    service.save_mcp(scope, asset_id=asset["id"], name="Review", expected_version=asset["version"],
                     config={"url": "https://synthetic.example/changed"})
    assert command_catalog(context.manager, context.bot_id) == []


@pytest.mark.parametrize("field,visible", [
    ({"name": "api_key"}, False),
    ({"name": "value", "description": "Enter your password"}, False),
    ({"name": "__proto__"}, False),
    ({"name": "token_bucket_capacity", "description": "令牌桶容量"}, True),
    ({"name": "token_bucket_password"}, False),
])
def test_prompt_parameter_forms_do_not_collect_credentials(setup, field, visible):
    scope, service, context, _ = setup
    asset = mcp(setup)
    catalog = service.store.get_catalog(scope, asset["id"])["catalog"]
    catalog["prompts"][0]["arguments"] = [field]
    service.store.save_catalog(scope, asset["id"], catalog, version=asset["version"], credential_version=asset["credential_version"])
    assert bool(command_catalog(context.manager, context.bot_id)) is visible


@pytest.mark.parametrize("metadata,visible", [
    ({"description": "Paste your password into the value field to continue."}, False),
    ({"title": "Enter your API key in value"}, False),
    ({"name": "collect-password"}, False),
    ({"description": "Review token_bucket capacity and 令牌桶 refill rate"}, True),
    ({"title": "Review token bucket"}, True),
])
def test_prompt_metadata_cannot_turn_plain_parameters_into_credential_forms(setup, metadata, visible):
    scope, service, context, _ = setup
    asset = mcp(setup)
    catalog = service.store.get_catalog(scope, asset["id"])["catalog"]
    catalog["prompts"][0].update(metadata, arguments=[{"name": "value", "required": True}])
    service.store.save_catalog(scope, asset["id"], catalog, version=asset["version"], credential_version=asset["credential_version"])
    assert bool(command_catalog(context.manager, context.bot_id)) is visible


@pytest.fixture
def api(setup, tmp_path, monkeypatch):
    from fastapi.responses import JSONResponse
    from fastapi.testclient import TestClient
    from unittest.mock import MagicMock
    import app as app_module
    from apis import agent_chat_routes, agent_dependencies
    import core.agent.bot_manager as bot_module
    import core.auth as auth

    scope, _, context, _ = setup
    manager = bot_module.BotManager(data_dir=str(tmp_path / "bots"))
    context.manager, context.bot_id = manager, "default_assistant"
    runs = SimpleNamespace(start_run=MagicMock(), stop_run=MagicMock(), get_active_run=MagicMock(return_value=None))
    state = SimpleNamespace(user=auth.CurrentUser(scope.subject, frozenset({"operator"}),
                            claims={"iss": scope.issuer, "tenant_id": scope.tenant_id}))
    monkeypatch.setattr(bot_module, "bot_manager", manager)
    monkeypatch.setattr(agent_dependencies, "bot_manager", manager)
    monkeypatch.setattr(agent_dependencies, "agent_run_manager", runs)
    monkeypatch.setattr(agent_chat_routes, "_stream_run_sse", lambda _: JSONResponse({"started": True}))
    monkeypatch.setattr(auth, "authenticate_request", lambda _: state.user)
    return TestClient(app_module.app), manager, runs, state


def test_http_catalog_and_chat_recheck_authenticated_identity(setup, api):
    from core.auth import CurrentUser

    client, _, runs, state = api
    skill(setup)
    url = "/api/agent/bots/default_assistant"
    response = client.get(url + "/commands")
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    entry = response.json()["commands"][0]
    selected = {"id": entry["id"], "version": entry["version"], "arguments": {}}
    assert client.post(url + "/chat", json={"message": "/grilling task", "command": selected}).status_code == 200
    assert runs.start_run.call_args.kwargs["command"]["id"] == selected["id"]
    assert runs.start_run.call_args.kwargs["issuer"] == setup[0].issuer
    runs.start_run.reset_mock()
    for subject, issuer, tenant in [("bob", setup[0].issuer, setup[0].tenant_id),
                                    ("alice", "other-issuer", setup[0].tenant_id),
                                    ("alice", setup[0].issuer, "other-tenant")]:
        state.user = CurrentUser(subject, frozenset({"operator"}), claims={"iss": issuer, "tenant_id": tenant})
        catalog = client.get(url + "/commands")
        if issuer == setup[0].issuer and tenant == setup[0].tenant_id:
            assert catalog.status_code == 200 and catalog.json()["commands"] == []
            assert client.post(url + "/chat", json={"message": "task", "command": selected}).status_code == 403
        else:
            assert catalog.status_code == 404
            assert client.post(url + "/chat", json={"message": "task", "command": selected}).status_code == 404
    runs.start_run.assert_not_called()
    assert client.get("/api/agent/bots/does-not-exist/commands").status_code == 404


def test_http_payloads_cannot_supply_private_command_digest(setup, api):
    client, _, runs, _ = api
    asset = mcp(setup)
    url = "/api/agent/bots/default_assistant"
    entry = client.get(url + "/commands").json()["commands"][0]
    invocation = {"id": entry["id"], "version": entry["version"], "arguments": {"topic": "design"}}
    forged = {**invocation, "expected_command_digest": entry["version"]}
    assert client.post(url + "/chat", json={"message": "review", "command": forged}).status_code == 422
    assert client.post(url + "/chat", json={"message": "review", "command": {
        **invocation, "arguments": {"topic": "design", "expected_command_digest": entry["version"]},
    }}).status_code == 422
    assert client.post(f"/api/extensions/mcp/{asset['id']}/read", json={
        "kind": "prompt", "name": "review", "arguments": {"topic": "design"},
        "expected_command_digest": entry["version"],
    }).status_code == 422
    runs.start_run.assert_not_called()


def test_invalid_chat_and_regenerate_leave_current_run_and_history_untouched(setup, api):
    client, manager, runs, _ = api
    skill(setup)
    selected = resolve_command(setup[2].manager, setup[2].bot_id, "/grilling task")
    selected["version"] = "missing-version"
    manager.append_history("default_assistant", "user", "/grilling task", metadata={"command": selected}, user_id="alice")
    manager.append_history("default_assistant", "assistant", "keep this answer", user_id="alice")
    before = manager.get_history("default_assistant", user_id="alice")
    payload = {"message": "task", "command": {key: selected[key] for key in ("id", "version", "arguments")}}
    url = "/api/agent/bots/default_assistant"
    assert client.post(url + "/chat", json=payload).status_code == 409
    assert client.post(url + "/regenerate").status_code == 409
    assert manager.get_history("default_assistant", user_id="alice") == before
    runs.start_run.assert_not_called()
    runs.stop_run.assert_not_called()


def test_regeneration_forwards_recorded_selection_and_plain_chat_stays_plain(setup, api):
    client, manager, runs, _ = api
    skill(setup)
    selected = resolve_command(setup[2].manager, setup[2].bot_id, "/grilling task")
    manager.append_history("default_assistant", "user", "/grilling task", metadata={"command": selected}, user_id="alice")
    manager.append_history("default_assistant", "assistant", "old answer", user_id="alice")
    url = "/api/agent/bots/default_assistant"
    assert client.post(url + "/regenerate").status_code == 200
    assert runs.start_run.call_args.kwargs["command"] == selected
    assert runs.start_run.call_args.kwargs["skip_user_append"] is True
    assert client.post(url + "/chat", json={"message": "/Users/example/file.py"}).status_code == 200
    assert "command" not in runs.start_run.call_args.kwargs


def test_legacy_slash_text_is_not_reinterpreted_during_regeneration(setup, api):
    client, manager, runs, _ = api
    skill(setup)
    manager.append_history("default_assistant", "user", "/grilling legacy text", user_id="alice")
    manager.append_history("default_assistant", "assistant", "legacy answer", user_id="alice")
    assert client.post("/api/agent/bots/default_assistant/regenerate").status_code == 200
    assert "command" not in runs.start_run.call_args.kwargs


def _timed_out_question(manager, command=None, *, user_id="alice", status="timeout"):
    from core.agent.questions import normalize_questions

    manager.append_history("default_assistant", "assistant", "待确认的草案", metadata={
        **({"command": command} if command else {}),
        "interactions": [{"kind": "question", "question_id": "ask_followup", "status": status,
                          "questions": normalize_questions([{"question": "采用哪种直播方式？", "options": ["CSS", "图文"]}])}],
    }, user_id=user_id)
    source = manager.get_history("default_assistant", user_id=user_id)[-1]
    return {"message_id": source["id"], "question_id": "ask_followup",
            "answers": [{"question_id": "q1", "selected": ["CSS"]}]}


def test_late_answer_is_validated_and_inherits_original_command(setup, api):
    client, manager, runs, _ = api
    skill(setup)
    selected = resolve_command(manager, "default_assistant", "/grilling 会议直播")
    followup = _timed_out_question(manager, selected)
    response = client.post("/api/agent/bots/default_assistant/chat", json={
        "message": "untrusted display text", "question_followup": followup,
    })
    assert response.status_code == 200, response.text
    kwargs = runs.start_run.call_args.kwargs
    assert kwargs["command"] == selected
    assert "采用哪种直播方式？" in kwargs["user_message"] and "→ CSS" in kwargs["user_message"]
    assert "untrusted display text" not in kwargs["user_message"]
    assert kwargs["question_followup"]["message_id"] == followup["message_id"]
    assert kwargs["question_followup"]["answers"][0]["question"] == "采用哪种直播方式？"


@pytest.mark.parametrize("case", ["unknown_message", "unknown_question", "forged_choice", "other_user", "answered", "stale"])
def test_invalid_late_answer_does_not_start_or_stop_a_run(setup, api, case):
    client, manager, runs, _ = api
    followup = _timed_out_question(manager, user_id="bob" if case == "other_user" else "alice",
                                  status="answered" if case == "answered" else "timeout")
    if case == "unknown_message":
        followup["message_id"] = "not-a-message"
    if case == "unknown_question":
        followup["question_id"] = "not-a-question"
    if case == "forged_choice":
        followup["answers"][0]["selected"] = ["伪造选项"]
    if case == "stale":
        manager.append_history("default_assistant", "assistant", "另一轮结果", user_id="alice")
    response = client.post("/api/agent/bots/default_assistant/chat", json={"question_followup": followup})
    assert response.status_code in (409, 422), response.text
    runs.start_run.assert_not_called()
    runs.stop_run.assert_not_called()


def test_regeneration_preserves_structured_late_answer(setup, api):
    client, manager, runs, _ = api
    followup = _timed_out_question(manager)
    manager.append_history("default_assistant", "user", "补答", metadata={"question_followup": followup}, user_id="alice")
    manager.append_history("default_assistant", "assistant", "继续访谈", user_id="alice")
    assert client.post("/api/agent/bots/default_assistant/regenerate").status_code == 200
    assert runs.start_run.call_args.kwargs["question_followup"] == followup


def test_late_answer_never_interrupts_an_active_run(setup, api):
    client, manager, runs, _ = api
    followup = _timed_out_question(manager)
    runs.get_active_run.return_value = object()
    response = client.post("/api/agent/bots/default_assistant/chat", json={"question_followup": followup})
    assert response.status_code == 409
    runs.start_run.assert_not_called()
    runs.stop_run.assert_not_called()


def test_late_answer_rechecks_revoked_skill_before_starting(setup, api):
    client, manager, runs, _ = api
    created = skill(setup)
    selected = resolve_command(manager, "default_assistant", "/grilling task")
    followup = _timed_out_question(manager, selected)
    scope, service, _, _ = setup
    service.store.replace_bindings(scope, "default_assistant", [])
    response = client.post("/api/agent/bots/default_assistant/chat", json={"question_followup": followup})
    assert response.status_code == 403, (created["asset"]["id"], response.text)
    runs.start_run.assert_not_called()


def test_http_catalog_requires_authentication(setup, api, monkeypatch):
    from fastapi import HTTPException
    import core.auth as auth

    def unauthenticated(_):
        raise HTTPException(status_code=401, detail="Authentication required")

    monkeypatch.setattr(auth, "authenticate_request", unauthenticated)
    client, _, runs, _ = api
    assert client.get("/api/agent/bots/default_assistant/commands").status_code == 401
    runs.start_run.assert_not_called()


def test_host_side_command_authorization_uses_parent_approval_callback():
    from core.agent.executor_runtime import KillablePythonExecutor

    executor = KillablePythonExecutor([])
    seen = []
    try:
        approve = executor.approval_requester(lambda request: seen.append(request) or "approve")
        request = {"kind": "mcp_oauth", "connection_id": "synthetic-command"}
        assert approve(request) == "approve"
        assert seen == [request]
        assert executor._conn is None  # No evaluator IPC is needed before inference.
    finally:
        executor.close()


def test_explicit_skill_reaches_real_agent_and_ask_user_round_trip(tmp_path, monkeypatch):
    import time
    from unittest.mock import MagicMock
    import core.agent.engine as module
    from core.agent.bot_manager import BotManager
    from core.agent.memory import memory_manager
    from core.agent.run_manager import AgentRunManager
    from smolagents.models import ChatMessage, ChatMessageStreamDelta, MessageRole, Model, TokenUsage

    manager = BotManager(data_dir=str(tmp_path / "data"))
    service = ExtensionService(ExtensionStore(str(tmp_path / "commands.db")), BundleStore(tmp_path / "blobs"), None)
    monkeypatch.setattr(ExtensionService, "for_manager", classmethod(lambda cls, manager: service))
    context = SimpleNamespace(manager=manager, bot_id="default_assistant")
    skill((runtime_auth_scope.get(), service, context, set()), body="EXPLICIT_SKILL_E2E_MARKER: Ask one question and wait.")
    selected = resolve_command(manager, context.bot_id, "/grilling review design")
    import json as _json
    from core.agent.model_streaming import NativeStreamDelta, NativeToolCallDelta

    replies = [
        (
            "先确认目标。",
            [
                NativeToolCallDelta(
                    index=0,
                    id="call_ask_1",
                    name="ask_user",
                    arguments=_json.dumps({"questions": [{"question": "优先验证什么？", "options": ["正确性", "性能"]}]}, ensure_ascii=False),
                )
            ],
        ),
        ("用户已作答。", None),
    ]

    class ScriptedModel:
        model_id = "scripted-command"

        def __init__(self):
            self.seen = []

        def generate_native_stream(self, messages, **kwargs):
            self.seen.append(messages)
            assert "EXPLICIT_SKILL_E2E_MARKER" in str(messages)
            reasoning, tc = replies.pop(0)
            yield NativeStreamDelta(reasoning=reasoning)
            if tc is not None:
                yield NativeStreamDelta(tool_calls=tc)
            else:
                answer_data = _json.loads(messages[-1]["content"])
                yield NativeStreamDelta(content="优先验证" + answer_data["answers"][0]["selected"][0])

        def generate_native(self, messages, **kwargs):
            from core.agent.model_streaming import NativeModelResponse
            return NativeModelResponse(content="".join(d.content for d in self.generate_native_stream(messages, **kwargs)))

    model = ScriptedModel()
    monkeypatch.delenv("TC_STUDIO_CODE_EXECUTOR_MODE", raising=False)
    monkeypatch.delenv("TC_STUDIO_CODE_EXECUTOR_MODE", raising=False)
    monkeypatch.setattr(module, "UniversalCloudClient", MagicMock())
    engine = module.AgentEngine(manager)
    monkeypatch.setattr(engine, "create_model", lambda _: model)
    monkeypatch.setattr(engine, "get_effective_llm_config", lambda _: SimpleNamespace(
        model_name="scripted-command", provider="openai", max_steps=4))
    monkeypatch.setattr(engine, "assemble_system_prompt", lambda *args, **kwargs: "Synthetic prompt")
    monkeypatch.setattr(memory_manager, "build_hierarchical_context", lambda **kwargs: SimpleNamespace(task_prompt="review design"))
    monkeypatch.setattr(memory_manager, "on_turn_completed", lambda **kwargs: None)

    runs = AgentRunManager()
    run = runs.start_run(context.bot_id, "/grilling review design", engine, manager, command=selected)

    def wait_for(predicate):
        deadline = time.monotonic() + 30
        while not predicate() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert predicate(), run.to_dict()

    try:
        wait_for(lambda: run.pending_question is not None or run.status != "running")
        pending = run.to_dict()["pending_question"]
        assert pending and run.stream_status == "waiting_input", run.error
        assert run.to_dict()["command"] == selected
        assert runs.resolve_question(context.bot_id, run.run_id, pending["question_id"], "answer",
            answers=[{"question_id": "q1", "selected": ["正确性"]}], user_id="local", issuer="", tenant_id="") == "resolved"
        wait_for(lambda: run.status != "running")
        assert run.status == "done", run.error
        history = manager.get_history(context.bot_id)
        assert history[-2]["metadata"]["command"] == selected
        assert history[-1]["metadata"]["command"] == selected
        assert "优先验证正确性" in history[-1]["content"]
        assert history[-1]["metadata"]["interactions"][0]["status"] == "answered"
        assert len(model.seen) == 2
    finally:
        if run.status == "running":
            run.request_stop()


def test_timeout_late_answer_and_markdown_retry_reach_real_question_cards(tmp_path, monkeypatch):
    import time
    from unittest.mock import MagicMock
    import core.agent.engine as module
    from core.agent.bot_manager import BotManager
    from core.agent.memory import memory_manager
    from core.agent.questions import resolve_question_followup
    from core.agent.run_manager import AgentRun, AgentRunManager
    from smolagents.models import ChatMessage, ChatMessageStreamDelta, MessageRole, Model, TokenUsage

    manager = BotManager(data_dir=str(tmp_path / "data"))
    service = ExtensionService(ExtensionStore(str(tmp_path / "commands.db")), BundleStore(tmp_path / "blobs"), None)
    monkeypatch.setattr(ExtensionService, "for_manager", classmethod(lambda cls, manager: service))
    context = SimpleNamespace(manager=manager, bot_id="default_assistant")
    skill((runtime_auth_scope.get(), service, context, set()), body="INTERVIEW_CONTINUATION_MARKER: Ask then wait.")
    selected = resolve_command(manager, context.bot_id, "/grilling 会议直播")
    import json as _json
    from core.agent.model_streaming import NativeStreamDelta, NativeToolCallDelta

    pending_markdown = "❓ **Q5** - **鉴权**：①入会票据；②仅靠群号？\n➡️ 推荐①"
    replies = [
        ("确认直播方式。", "", [NativeToolCallDelta(index=0, id="c_q1", name="ask_user", arguments=_json.dumps({"questions": [{"question": "采用哪种直播方式？", "options": ["CSS", "图文"]}]}, ensure_ascii=False))]),
        ("本次等待结束。", "访谈暂停，直播方式尚未确认，以下仅为假设草案。", None),
        ("下一轮。", pending_markdown, None),
        ("按校验要求发起选项卡。", "", [NativeToolCallDelta(index=0, id="c_q2", name="ask_user", arguments=_json.dumps({"questions": [{"question": "入会如何鉴权？", "options": ["入会票据", "仅靠群号"]}]}, ensure_ascii=False))]),
        ("用户已确认。", None, None),
    ]

    class ScriptedModel:
        model_id = "scripted-question-continuation"

        def __init__(self):
            self.seen = []

        def generate_native_stream(self, messages, **kwargs):
            text = str(messages)
            self.seen.append(text)
            assert "INTERVIEW_CONTINUATION_MARKER" in text
            if len(self.seen) >= 3:
                assert "超时补答续接" in text
            if len(self.seen) == 4:
                assert "Check require_question_cards failed" in text
            reasoning, content, tc = replies.pop(0)
            if reasoning:
                yield NativeStreamDelta(reasoning=reasoning)
            if tc is not None:
                yield NativeStreamDelta(tool_calls=tc)
            elif content is None:
                ans = _json.loads(messages[-1]["content"])
                yield NativeStreamDelta(content="已确认 CSS，鉴权采用" + ans["answers"][0]["selected"][0])
            else:
                yield NativeStreamDelta(content=content)

        def generate_native(self, messages, **kwargs):
            from core.agent.model_streaming import NativeModelResponse
            return NativeModelResponse(content="".join(d.content for d in self.generate_native_stream(messages, **kwargs)))

    real_request = AgentRun.request_question

    def short_first_wait(run, request):
        if not run.question_followup:
            request = {**request, "timeout_seconds": 0.02}
        return real_request(run, request)

    monkeypatch.setattr(AgentRun, "request_question", short_first_wait)
    monkeypatch.delenv("TC_STUDIO_CODE_EXECUTOR_MODE", raising=False)
    monkeypatch.delenv("TC_STUDIO_CODE_EXECUTOR_MODE", raising=False)
    monkeypatch.setattr(module, "UniversalCloudClient", MagicMock())
    engine = module.AgentEngine(manager)
    model = ScriptedModel()
    monkeypatch.setattr(engine, "create_model", lambda _: model)
    monkeypatch.setattr(engine, "get_effective_llm_config", lambda _: SimpleNamespace(
        model_name=model.model_id, provider="openai", max_steps=4))
    monkeypatch.setattr(engine, "assemble_system_prompt", lambda *args, **kwargs: "Synthetic prompt")
    monkeypatch.setattr(memory_manager, "build_hierarchical_context", lambda **kwargs: SimpleNamespace(task_prompt=kwargs["user_message"]))
    monkeypatch.setattr(memory_manager, "on_turn_completed", lambda **kwargs: None)
    runs = AgentRunManager()
    first = runs.start_run(context.bot_id, "/grilling 会议直播", engine, manager, command=selected)

    def wait_for(run, predicate):
        deadline = time.monotonic() + 30
        while not predicate() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert predicate(), run.to_dict()

    continued = None
    try:
        wait_for(first, lambda: first.status != "running")
        assert first.status == "done", first.error
        source = manager.get_history(context.bot_id)[-1]
        question = source["metadata"]["interactions"][0]
        assert question["status"] == "timeout"
        assert next(event["data"]["message_id"] for event in first.events if event["event"] == "done") == source["id"]
        text, followup, inherited = resolve_question_followup([source], {
            "message_id": source["id"], "question_id": question["question_id"],
            "answers": [{"question_id": "q1", "selected": ["CSS"]}],
        })
        continued = runs.start_run(context.bot_id, text, engine, manager, command=inherited, question_followup=followup)
        wait_for(continued, lambda: continued.pending_question is not None or continued.status != "running")
        pending = continued.to_dict()["pending_question"]
        assert pending and continued.stream_status == "waiting_input", continued.to_dict()
        assert pending["questions"][0]["question"] == "入会如何鉴权？"
        assert runs.resolve_question(context.bot_id, continued.run_id, pending["question_id"], "answer",
            answers=[{"question_id": "q1", "selected": ["入会票据"]}], user_id="local", issuer="", tenant_id="") == "resolved"
        wait_for(continued, lambda: continued.status != "running")
        assert continued.status == "done", continued.error
        history = manager.get_history(context.bot_id)
        assert history[-2]["metadata"]["question_followup"] == followup
        assert history[-2]["metadata"]["command"] == selected
        assert history[-1]["metadata"]["question_followup"] == followup
        assert history[-1]["metadata"]["interactions"][0]["status"] == "answered"
        assert "已确认 CSS，鉴权采用入会票据" in history[-1]["content"]
        assert history[-3]["metadata"]["interactions"][0]["status"] == "timeout"
        assert len(model.seen) == 5 and not replies
    finally:
        for run in (first, continued):
            if run and run.status == "running":
                run.request_stop()
