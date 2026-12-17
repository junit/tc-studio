"""Agent questions to the run initiator: validation, run slot, API and executors."""

from __future__ import annotations

import os
import socket
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

from fastapi.testclient import TestClient
import pytest

from core.agent.questions import (
    MAX_QUESTIONS_PER_RUN,
    QuestionValidationError,
    build_tool_result,
    normalize_questions,
    summarize_interaction,
    validate_answers,
)
from core.agent.run_manager import AgentRun, AgentRunManager


def _question(text="要在哪个环境执行？", **extra):
    item = {
        "question": text,
        "header": "环境",
        "options": [
            {"label": "测试环境", "description": "影响最小", "recommended": True},
            {"label": "生产环境"},
        ],
    }
    item.update(extra)
    return item


def _wait_for(predicate, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


def _ask_in_thread(run, questions=None, timeout_seconds=5.0):
    result = {}

    def target():
        result["value"] = run.request_question({
            "question_id": "ask_test",
            "questions": questions or normalize_questions([_question()]),
            "timeout_seconds": timeout_seconds,
        })

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    assert _wait_for(lambda: run.pending_question is not None or "value" in result)
    return thread, result


# ---------------------------------------------------------------- validation


def test_normalize_questions_assigns_ids_and_defaults():
    questions = normalize_questions([
        _question(),
        {"question": "需要哪些报表？", "options": ["日报", "周报", "月报"], "multi_select": True},
    ])
    assert [item["id"] for item in questions] == ["q1", "q2"]
    assert questions[0]["allow_other"] is True and questions[0]["multi_select"] is False
    assert questions[0]["options"][0] == {"label": "测试环境", "description": "影响最小", "recommended": True}
    assert questions[1]["options"][2] == {"label": "月报", "description": "", "recommended": False}
    # A single question object is accepted for model convenience.
    assert normalize_questions(_question())[0]["id"] == "q1"


@pytest.mark.parametrize("raw, message", [
    ([], "1-4"),
    ([_question(f"问题{i}？") for i in range(5)], "最多"),
    ([_question(options=["只有一个"])], "2-4"),
    ([_question(options=["A", "B", "C", "D", "E"])], "2-4"),
    ([_question(options=["Same", "same"])], "不能重复"),
    ([_question(), _question()], "不能重复"),
    ([_question(header="这是一个超过十二个字符的很长标签")], "12"),
    ([_question(options=[{"label": "A", "recommended": True}, {"label": "B", "recommended": True}])], "推荐"),
    ([_question(options=[{"label": "A", "recommended": "yes"}, {"label": "B"}])], "布尔"),
    ([_question("请告诉我数据库密码")], "凭据"),
    ([_question("Which API key should I use?")], "凭据"),
    ([_question("")], "不能为空"),
    (["not an object"], "对象"),
])
def test_normalize_questions_rejects_malformed_or_sensitive_questions(raw, message):
    with pytest.raises(QuestionValidationError, match=message):
        normalize_questions(raw)


def test_normalize_questions_accepts_grilling_rate_limit_question():
    question = {
        "question": "Q15 限速与配额：①按 IM 官方频率限制自适应（令牌桶+429/错误码退避）②固定 QPS 硬限 ③不限速靠重试兜底？",
        "header": "限速配额",
        "options": [
            {"label": "①令牌桶 + 官方错误码自适应退避", "recommended": True},
            {"label": "②固定 QPS 硬限"},
            {"label": "③不限速靠重试兜底"},
        ],
    }
    normalized = normalize_questions([question])
    assert normalized[0]["question"] == question["question"]
    assert normalized[0]["options"][0]["label"] == question["options"][0]["label"]


@pytest.mark.parametrize("field", ["question", "header"])
@pytest.mark.parametrize("term", ["令牌桶", "token bucket", "Token-Bucket", "TokenBucket"])
def test_normalize_questions_accepts_token_bucket_terminology(field, term):
    question = _question(**{field: term}) if field == "header" else _question(term)
    assert normalize_questions([question])[0][field] == term


@pytest.mark.parametrize("text", [
    "请提供令牌桶服务的访问令牌",
    "令牌桶限速服务的数据库密码是什么？",
    "请在其他选项填写令牌桶服务的 API key",
    "Which API key should the token bucket service use?",
    "Provide the token bucket service's access token.",
    "Paste the private key for the TokenBucket service.",
    "Token-Bucket password?",
])
def test_token_bucket_terminology_does_not_hide_credential_requests(text):
    with pytest.raises(QuestionValidationError, match="凭据"):
        normalize_questions([_question(text)])


def test_token_bucket_terminology_does_not_hide_sensitive_headers():
    with pytest.raises(QuestionValidationError, match="凭据"):
        normalize_questions([_question(header="令牌桶 密钥")])


@pytest.mark.parametrize("field", ["label", "description"])
def test_ask_user_rejects_credential_requests_in_options_before_display(field):
    from core.agent.tools import AskUserTool

    displayed = []
    tool = AskUserTool(question_requester=lambda request: displayed.append(request))
    option = {"label": "继续", "description": "使用当前授权"}
    option[field] = "请在其他输入框粘贴生产 API token 和 secret key"
    with pytest.raises(QuestionValidationError, match="凭据"):
        tool.forward([_question("下一步如何继续？", options=[option, {"label": "取消"}])])
    assert displayed == []


@pytest.mark.parametrize("field", ["label", "description"])
def test_question_options_accept_token_bucket_without_credentials(field):
    option = {"label": "自适应限速", "description": "按官方错误码退避"}
    option[field] = "令牌桶 / Token-Bucket 自适应限速"
    question = normalize_questions([_question(options=[option, {"label": "固定速率"}])])[0]
    assert question["options"][0][field] == option[field]


def test_multi_select_question_may_recommend_several_options():
    questions = normalize_questions([_question(
        multi_select=True,
        options=[{"label": "A", "recommended": True}, {"label": "B", "recommended": True}],
    )])
    assert [option["recommended"] for option in questions[0]["options"]] == [True, True]


def test_validate_answers_checks_against_asked_questions():
    questions = normalize_questions([
        _question(),
        {"question": "需要哪些报表？", "options": ["日报", "周报", "月报"], "multi_select": True, "allow_other": False},
    ])
    answers = validate_answers(questions, [
        {"question_id": "q2", "selected": ["月报", "日报"]},
        {"question_id": "q1", "selected": [], "other": "  预发环境  "},
    ])
    # Answers follow question order and option order, not submission order.
    assert answers == [
        {"question_id": "q1", "question": "要在哪个环境执行？", "selected": [], "other": "预发环境"},
        {"question_id": "q2", "question": "需要哪些报表？", "selected": ["日报", "月报"], "other": None},
    ]
    invalid = [
        [{"question_id": "q1", "selected": ["测试环境", "生产环境"]}, {"question_id": "q2", "selected": ["日报"]}],
        [{"question_id": "q1", "selected": ["测试环境"], "other": "也行"}, {"question_id": "q2", "selected": ["日报"]}],
        [{"question_id": "q1", "selected": ["不存在"]}, {"question_id": "q2", "selected": ["日报"]}],
        [{"question_id": "q1", "selected": ["测试环境"]}],
        [{"question_id": "q1", "selected": ["测试环境"]}, {"question_id": "q2", "other": "季报"}],
        [{"question_id": "q1", "selected": ["测试环境"]}, {"question_id": "q1", "selected": ["生产环境"]}],
        [{"question_id": "q9", "selected": ["测试环境"]}],
        [{"question_id": "q1", "selected": []}, {"question_id": "q2", "selected": ["日报"]}],
        "not a list",
    ]
    for payload in invalid:
        with pytest.raises(QuestionValidationError):
            validate_answers(questions, payload)


def test_tool_result_and_summary_only_carry_fields_for_their_status():
    answered = build_tool_result("answered", answers=[{"question": "环境？", "selected": ["测试"], "other": "灰度"}], text="ignored")
    assert answered["answers"] and answered["text"] is None and answered["message"]
    replied = build_tool_result("replied", answers=[{"x": 1}], text="先别执行")
    assert replied == {**replied, "answers": [], "text": "先别执行"}
    assert build_tool_result("timeout")["answers"] == [] and "不要再次提问" in build_tool_result("timeout")["message"]
    with pytest.raises(ValueError):
        build_tool_result("bogus")
    assert summarize_interaction({"status": "answered", "answers": answered["answers"]}) == "环境？ → 测试、其他：灰度"
    assert summarize_interaction({"status": "replied", "text": "先别执行"}) == "用户直接回复：先别执行"
    assert summarize_interaction({"status": "timeout"}) == "提问超时未作答"


def test_memory_distillation_notes_question_outcome():
    from core.agent.memory import memory_manager

    note = memory_manager.distill_assistant_turn("已在测试环境执行。", {"interactions": [{
        "kind": "question", "status": "answered",
        "answers": [{"question": "要在哪个环境执行？", "selected": ["测试环境"], "other": None}],
    }]}, 200)
    assert "向用户提问: 要在哪个环境执行？ → 测试环境" in note


# ---------------------------------------------------------------- run slot


def test_answer_wakes_agent_and_first_submission_wins():
    run = AgentRun("run-q", "default_assistant", "task")
    thread, result = _ask_in_thread(run)
    snapshot = run.to_dict()
    assert run.stream_status == "waiting_input"
    pending = snapshot["pending_question"]
    assert pending["run_id"] == "run-q" and pending["question_id"] == "ask_test"
    assert 0 < pending["remaining_seconds"] <= pending["timeout_seconds"] == 5.0
    assert "expires_at" not in pending

    assert run.resolve_question("ask_test", "answer", answers=[{"question_id": "q1", "selected": ["测试环境"]}])
    # Replays and late skips cannot replace the accepted answer.
    assert not run.resolve_question("ask_test", "skip")
    assert not run.resolve_question("ask_test", "answer", answers=[{"question_id": "q1", "selected": ["生产环境"]}])
    thread.join(timeout=5)
    assert result["value"]["status"] == "answered"
    assert result["value"]["answers"][0]["selected"] == ["测试环境"]
    assert run.pending_question is None and run.to_dict()["pending_question"] is None
    assert run.stream_status == "executing"
    names = [event["event"] for event in run.events]
    assert names == ["question_required", "question_resolved"]
    assert run.events[1]["data"]["status"] == "answered"


def test_invalid_answer_does_not_consume_the_question():
    run = AgentRun("run-q", "default_assistant", "task")
    thread, result = _ask_in_thread(run)
    with pytest.raises(QuestionValidationError):
        run.resolve_question("ask_test", "answer", answers=[{"question_id": "q1", "selected": ["不存在"]}])
    with pytest.raises(QuestionValidationError):
        run.resolve_question("ask_test", "reply", text="   ")
    with pytest.raises(QuestionValidationError):
        run.resolve_question("ask_test", "approve")
    assert not run.resolve_question("other-question", "skip")
    assert run.pending_question is not None
    assert run.resolve_question("ask_test", "reply", text="先在预发验证")
    thread.join(timeout=5)
    assert result["value"] == {"status": "replied", "text": "先在预发验证"}


def test_skip_and_timeout_resolve_without_answers():
    run = AgentRun("run-q", "default_assistant", "task")
    thread, result = _ask_in_thread(run)
    assert run.resolve_question("ask_test", "skip")
    thread.join(timeout=5)
    assert result["value"] == {"status": "skipped"}

    run = AgentRun("run-timeout", "default_assistant", "next task")
    started = time.monotonic()
    timed_out = run.request_question({
        "question_id": "ask_timeout", "questions": normalize_questions([_question()]), "timeout_seconds": 0.2,
    })
    assert timed_out == {"status": "timeout"}
    assert time.monotonic() - started < 2
    assert run.pending_question is None
    assert not run.resolve_question("ask_timeout", "skip")
    assert run.events[-1]["data"] == {"question_id": "ask_timeout", "status": "timeout", "answers": [], "text": None}


def test_answer_accepted_as_the_wait_expires_is_not_reported_as_timeout(monkeypatch):
    import core.agent.run_manager as module

    run = AgentRun("run-q", "default_assistant", "task")

    class ExpiringEvent(threading.Event):
        def wait(self, timeout=None):
            # The user's submission lands between the wait expiring and the
            # agent thread reacquiring the run lock.
            assert run.resolve_question("ask_late", "skip")
            return False

    monkeypatch.setattr(module.threading, "Event", ExpiringEvent)
    result = run.request_question({
        "question_id": "ask_late", "questions": normalize_questions([_question()]), "timeout_seconds": 0.1,
    })
    assert result == {"status": "skipped"}
    assert run.events[-1]["data"]["status"] == "skipped"


def test_stop_wakes_pending_question_as_cancelled():
    run = AgentRun("run-q", "default_assistant", "task")
    thread, result = _ask_in_thread(run, timeout_seconds=30)
    started = time.monotonic()
    run.request_stop()
    thread.join(timeout=5)
    assert not thread.is_alive() and time.monotonic() - started < 2
    assert result["value"] == {"status": "cancelled"}
    assert run.pending_question is None
    assert run.request_question({"question_id": "after-stop", "questions": [], "timeout_seconds": 1}) == {"status": "cancelled"}


@pytest.mark.parametrize("outcome", ["timeout", "skipped"])
def test_terminal_question_outcome_closes_only_this_runs_question_channel(monkeypatch, outcome):
    from core.agent.tools import AskUserTool

    def make_tool(run):
        dispatch = run.dispatch_event

        def observe(name, data):
            dispatch(name, data)
            if name == "question_required" and outcome == "skipped":
                assert run.resolve_question(data["question_id"], "skip")

        monkeypatch.setattr(run, "dispatch_event", observe)
        return AskUserTool(question_requester=lambda request: run.request_question({
            **request, "timeout_seconds": 0.001,
        }))

    run = AgentRun("closed-questions", "default_assistant", "task")
    tool = make_tool(run)
    assert tool.forward([_question()])["status"] == outcome
    assert tool.forward([_question("需要哪些报告？")])["status"] == "unavailable"
    assert len([event for event in run.events if event["event"] == "question_required"]) == 1
    assert run.pending_question is None

    # A later follow-up is a fresh run and can ask its own questions.
    next_run = AgentRun("new-questions", "default_assistant", "follow-up")
    assert make_tool(next_run).forward([_question()])["status"] == outcome
    assert len([event for event in next_run.events if event["event"] == "question_required"]) == 1


def test_question_budget_and_concurrent_approval_make_asking_unavailable():
    run = AgentRun("run-q", "default_assistant", "task")
    for index in range(MAX_QUESTIONS_PER_RUN):
        thread, result = _ask_in_thread(run)
        assert run.resolve_question("ask_test", "answer", answers=[{"question_id": "q1", "selected": ["测试环境"]}])
        thread.join(timeout=5)
        assert result["value"]["status"] == "answered", index
    events_before = len(run.events)
    over_budget = run.request_question({"question_id": "ask_extra", "questions": [], "timeout_seconds": 1})
    assert over_budget["status"] == "unavailable" and "上限" in over_budget["message"]
    assert len(run.events) == events_before

    other = AgentRun("run-a", "default_assistant", "task")
    other.pending_approval = {"approval_id": "approval-1"}
    assert other.request_question({"question_id": "ask_x", "questions": [], "timeout_seconds": 1})["status"] == "unavailable"


@pytest.fixture
def bot_manager(tmp_path):
    from core.agent.bot_manager import BotManager

    return BotManager(data_dir=str(tmp_path / "data"))


def _register(runs, run, key_user, issuer, tenant):
    runs.runs[run.run_id] = run
    runs.active_bot_runs[runs._run_key("default_assistant", key_user, issuer, tenant)] = run.run_id


def test_manager_resolves_only_for_the_initiator_of_the_active_run(bot_manager):
    runs = AgentRunManager()
    runs._bot_manager = bot_manager
    issuer, tenant = "https://issuer-a", "tenant-a"
    run = AgentRun("run-alice", "default_assistant", "task", user_id="alice", issuer=issuer, tenant_id=tenant)
    _register(runs, run, "alice", issuer, tenant)
    # Private BOT runs fold every same-tenant caller into the owner's key;
    # model that by making bob's lookup land on alice's run.
    _register(runs, run, "bob", issuer, tenant)
    thread, result = _ask_in_thread(run)
    answers = [{"question_id": "q1", "selected": ["测试环境"]}]

    def resolve(run_id="run-alice", user="alice", tenant_id=tenant, question_id="ask_test"):
        return runs.resolve_question(
            "default_assistant", run_id, question_id, "answer", answers=answers,
            user_id=user, issuer=issuer, tenant_id=tenant_id,
        )

    assert resolve(run_id="run-stale") == "not_found"
    assert resolve(tenant_id="tenant-b") == "not_found"
    assert resolve(user="bob") == "forbidden"
    assert run.pending_question is not None
    assert resolve(question_id="ask_other") == "conflict"
    assert resolve() == "resolved"
    assert resolve() == "conflict"
    thread.join(timeout=5)
    assert result["value"]["status"] == "answered"


# ---------------------------------------------------------------- HTTP API


def _identity(subject, issuer="https://issuer-a", tenant="tenant-a"):
    from core.auth import CurrentUser

    return CurrentUser(subject, frozenset({"operator"}), claims={"iss": issuer, "tenant_id": tenant})


@pytest.fixture
def api(bot_manager, monkeypatch):
    import app as app_module
    from apis import agent_dependencies
    import core.agent.bot_manager as bot_module
    import core.auth as auth

    runs = AgentRunManager()
    runs._bot_manager = bot_manager
    monkeypatch.setattr(bot_module, "bot_manager", bot_manager)
    monkeypatch.setattr(agent_dependencies, "bot_manager", bot_manager)
    monkeypatch.setattr(agent_dependencies, "agent_run_manager", runs)
    state = SimpleNamespace(user=_identity("alice"))
    monkeypatch.setattr(auth, "authenticate_request", lambda _request: state.user)
    return TestClient(app_module.app), runs, state


def test_question_api_maps_outcomes_to_status_codes(api):
    client, runs, state = api
    alice = state.user
    run = AgentRun("run-alice", "default_assistant", "task", user_id="alice", issuer=alice.issuer, tenant_id=alice.tenant_id)
    _register(runs, run, "alice", alice.issuer, alice.tenant_id)
    _register(runs, run, "bob", alice.issuer, alice.tenant_id)
    thread, result = _ask_in_thread(run)
    url = "/api/agent/bots/default_assistant/questions/ask_test"
    body = {"run_id": "run-alice", "action": "answer", "answers": [{"question_id": "q1", "selected": ["测试环境"]}]}

    assert client.post(url, json={**body, "unexpected": True}).status_code == 422
    assert client.post(url, json={**body, "answers": [{"question_id": "q1", "selected": ["不存在"]}]}).status_code == 422
    assert client.post(url, json={**body, "run_id": "run-old"}).status_code == 404
    state.user = _identity("bob")
    forbidden = client.post(url, json=body)
    assert forbidden.status_code == 403, forbidden.text
    state.user = alice
    assert run.pending_question is not None
    accepted = client.post(url, json=body)
    assert accepted.status_code == 200, accepted.text
    assert accepted.json() == {"success": True, "question_id": "ask_test", "action": "answer"}
    assert client.post(url, json={"run_id": "run-alice", "action": "skip"}).status_code == 409
    thread.join(timeout=5)
    assert result["value"]["answers"][0]["selected"] == ["测试环境"]


# ---------------------------------------------------------------- tool and catalog


def test_catalog_exposes_ask_user_only_to_interactive_agent_runs(bot_manager):
    from core.agent.capabilities import CAPABILITY_CATALOG, CapabilityContext, build_capability_tools
    from core.tim_client import TimClient

    definition = next(item for item in CAPABILITY_CATALOG.definitions() if item.id == "ask_user")
    assert definition.contexts == ("agent",) and definition.default_enabled
    for kind, expected in (("agent", True), ("delegate", False)):
        tools = build_capability_tools(CapabilityContext("default_assistant", bot_manager, TimClient(), kind=kind))
        assert ("ask_user" in {tool.name for tool in tools}) is expected, kind


@pytest.mark.parametrize("kind, has_requester, disabled, interactive", [
    ("agent", True, False, True),
    ("agent", False, False, False),
    ("agent", True, True, False),
    ("delegate", True, False, False),
])
def test_skill_interview_guidance_requires_an_available_question_channel(
    bot_manager, kind, has_requester, disabled, interactive,
):
    from core.agent.capabilities import (
        CapabilityContext, CapabilitySession, load_capability_snapshot, update_capability_policy,
    )
    from core.tim_client import TimClient

    if disabled:
        snapshot = load_capability_snapshot(bot_manager)
        update_capability_policy(
            bot_manager, ["ask_user"], expected_version=snapshot.version,
            catalog_version=snapshot.catalog_version,
        )
    context = CapabilityContext(
        "default_assistant", bot_manager, TimClient(), kind=kind,
        question_requester=(lambda request: {"status": "skipped"}) if has_requester else None,
    )
    with CapabilitySession(context) as session:
        prompt = session.prompt_description()
        if interactive:
            assert "## 用户交互" in prompt
            assert "技能包" in prompt and "ask_user" in prompt
            assert "最终回复正文" in prompt
            assert "1-4" in prompt and "未回答" in prompt
        else:
            assert "## 用户交互" not in prompt


def test_ask_user_tool_without_requester_is_unavailable_and_validates_first():
    from core.agent.tools import AskUserTool

    recorded = []
    tool = AskUserTool(None, recorded.append)
    assert tool(questions=[_question()])["status"] == "unavailable"
    assert recorded == []
    with pytest.raises(QuestionValidationError):
        tool(questions=[_question(options=["only"])])


def test_ask_user_tool_forwards_normalized_questions_and_records_outcome():
    from core.agent.tools import AskUserTool

    requests, recorded = [], []

    def requester(request):
        requests.append(request)
        return {"status": "answered", "answers": [{"question_id": "q1", "question": "要在哪个环境执行？", "selected": ["测试环境"], "other": None}]}

    tool = AskUserTool(requester, recorded.append)
    result = tool(questions='[{"question": "要在哪个环境执行？", "options": ["测试环境", "生产环境"]}]')
    assert result["status"] == "answered" and result["answers"][0]["selected"] == ["测试环境"]
    assert requests[0]["question_id"].startswith("ask_") and requests[0]["timeout_seconds"] == 300.0
    assert requests[0]["questions"][0]["options"][1]["label"] == "生产环境"
    assert recorded[0]["question_id"] == requests[0]["question_id"]
    assert recorded[0]["status"] == "answered" and recorded[0]["questions"] == requests[0]["questions"]

    garbage = AskUserTool(lambda _request: {"status": "approve"}, recorded.append)
    assert garbage(questions=[_question()])["status"] == "unavailable"
    assert len(recorded) == 1


def test_engine_question_requester_refuses_forked_evaluator(monkeypatch, bot_manager):
    import core.agent.engine as module
    import core.agent.executor_runtime as executor_module
    from core.agent.memory import memory_manager

    monkeypatch.setattr(module, "UniversalCloudClient", MagicMock())
    engine = module.AgentEngine(bot_manager)
    monkeypatch.setattr(engine, "create_model", MagicMock())
    monkeypatch.setattr(engine, "get_effective_llm_config", lambda bot: SimpleNamespace(model_name="m", provider="openai", max_steps=1))
    monkeypatch.setattr(engine, "assemble_system_prompt", lambda bot, **kwargs: "prompt")
    contexts = []

    def session(context, **_kwargs):
        contexts.append(context)
        return SimpleNamespace(files=[], tools=[], scope={}, uploads_dir=bot_manager._uploads_dir("default_assistant"),
                               close=MagicMock(), prompt_description=lambda: "")

    monkeypatch.setattr(module, "CapabilitySession", session)
    executor = MagicMock()
    executor.state = {}
    executor._in_worker = False
    monkeypatch.setattr(executor_module, "_create_code_executor", lambda *args, **kwargs: executor)
    monkeypatch.setattr(executor_module, "_install_sandbox_scope", lambda *args: None)
    monkeypatch.setattr(memory_manager, "build_hierarchical_context", lambda **kwargs: SimpleNamespace(task_prompt="task"))
    monkeypatch.setattr(memory_manager, "on_turn_completed", lambda **kwargs: None)
    from core.agent.native_agent import FinalAnswerEvent
    agent = SimpleNamespace(state={}, python_executor=executor, memory=SimpleNamespace(steps=[]),
                            run=MagicMock(return_value=iter([FinalAnswerEvent(content="done")])))
    monkeypatch.setattr(module, "NativeToolCallingAgent", lambda **kwargs: agent)
    seen = []

    list(engine.run_agent_stream("default_assistant", "task", question_requester=lambda request: seen.append(request) or {"status": "skipped"}))
    requester = contexts[0].question_requester
    assert requester({"question_id": "a"}) == {"status": "skipped"} and seen == [{"question_id": "a"}]
    executor._in_worker = True
    assert requester({"question_id": "b"}) == {"status": "unavailable"} and len(seen) == 1
    assert bot_manager.get_history("default_assistant")[-1]["metadata"]["interactions"] == []


# ---------------------------------------------------------------- executors


def test_spawn_executor_does_not_charge_question_wait_to_code_budget():
    from core.agent.executor_runtime import KillablePythonExecutor
    from core.agent.tools import AskUserTool

    def slow_user(_request):
        time.sleep(2.0)
        return {"status": "answered", "answers": [{"question_id": "q1", "question": "要在哪个环境执行？", "selected": ["测试环境"], "other": None}]}

    executor = KillablePythonExecutor(["time"], force_spawn=True, timeout_seconds=1)
    try:
        executor.send_tools({"ask_user": AskUserTool(slow_user)})
        started = time.monotonic()
        output = executor(
            "reply = ask_user(questions=[{'question': '要在哪个环境执行？', 'options': ['测试环境', '生产环境']}])\n"
            "print(reply['status'], reply['answers'][0]['selected'][0])"
        )
        assert time.monotonic() - started >= 2.0
        assert output.logs.strip() == "answered 测试环境"
        # The budget still applies to the model's own code after the answer.
        with pytest.raises(Exception, match="maximum execution time"):
            executor("import time\ntime.sleep(3)")
    finally:
        executor.close()


class _FakeJail:
    def __init__(self):
        self.alive = True
        self.pid = -1

    def poll(self):
        return None if self.alive else 0

    def wait(self, timeout=None):
        return 0

    def terminate(self):
        self.alive = False

    def kill(self):
        self.alive = False


def _bare_nsjail_executor(**overrides):
    from core.agent.executor_runtime import NsJailPythonExecutor
    from core.agent.file_capabilities import FileCapabilityBroker

    executor = NsJailPythonExecutor.__new__(NsJailPythonExecutor)
    values = dict(
        nsjail_path="/usr/bin/nsjail", rootfs="/srv/rootfs", seccomp_policy="/srv/policy.kafel",
        additional_authorized_imports=[], max_print_outputs_length=None, timeout_seconds=30,
        lifetime_seconds=3600, state={"__name__": "__main__"}, static_tools=None, custom_tools={},
        additional_functions={}, _tools={}, _process=None, _socket=None, _closed=False,
        _lifecycle_lock=threading.RLock(),
        _approval_callback=None, _orchestration_callback=None, _file_broker=FileCapabilityBroker(),
    )
    values.update(overrides)
    for key, value in values.items():
        setattr(executor, key, value)
    return executor


def test_nsjail_lifetime_is_independent_of_step_budget(monkeypatch):
    from core.agent.executor_runtime import (
        DEFAULT_NSJAIL_MAX_LIFETIME_SECONDS,
        _nsjail_lifetime_seconds,
    )

    monkeypatch.delenv("TC_STUDIO_NSJAIL_MAX_LIFETIME_SECONDS", raising=False)
    assert _nsjail_lifetime_seconds(30) == DEFAULT_NSJAIL_MAX_LIFETIME_SECONDS == 3600
    monkeypatch.setenv("TC_STUDIO_NSJAIL_MAX_LIFETIME_SECONDS", "900")
    assert _nsjail_lifetime_seconds(30) == 900
    for value in ("20", "abc"):
        monkeypatch.setenv("TC_STUDIO_NSJAIL_MAX_LIFETIME_SECONDS", value)
        with pytest.raises(RuntimeError, match="TC_STUDIO_NSJAIL_MAX_LIFETIME_SECONDS"):
            _nsjail_lifetime_seconds(30)

    command = _bare_nsjail_executor()._nsjail_command(7, "/app-src")
    assert command[command.index("--time_limit") + 1] == "3600"
    assert command[command.index("--rlimit_cpu") + 1] == "3600"
    assert command[command.index("--bindmount_ro") + 1] == "/app-src/core/agent:/app/core/agent"
    assert "/app-src:/app" not in command


def test_nsjail_restarted_worker_receives_tool_proxies_again(monkeypatch):
    import core.agent.executor_runtime as module

    workers = []

    def fake_popen(command, **kwargs):
        fd = int(command[command.index("--fd") + 1])
        assert kwargs["pass_fds"] == (fd,)
        worker_socket = socket.socket(fileno=os.dup(fd))
        received = []

        def serve():
            with worker_socket:
                module._nsjail_send(worker_socket, {"kind": "ready"})
                while True:
                    try:
                        message = module._nsjail_recv(worker_socket, timeout=5)
                    except (EOFError, OSError):
                        return
                    if message is None:
                        return
                    received.append(message)
                    if message.get("kind") == "init":
                        module._nsjail_send(worker_socket, {"kind": "initialized"})

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        process = _FakeJail()
        workers.append((process, received, thread))
        return process

    monkeypatch.setattr(module.subprocess, "Popen", fake_popen)
    executor = _bare_nsjail_executor()
    try:
        executor.send_tools({"ask_user": object()})
        assert len(workers) == 1
        assert _wait_for(lambda: [m["kind"] for m in workers[0][1]] == ["init"])
        assert workers[0][1][0]["tool_names"] == ["ask_user"]

        # Lifetime expiry or a step timeout kills the jail; the next step
        # starts a fresh worker that must be initialized before executing.
        workers[0][0].alive = False
        executor._ensure_worker()
        assert len(workers) == 2
        assert _wait_for(lambda: [m["kind"] for m in workers[1][1]] == ["init"])
        assert workers[1][1][0]["tool_names"] == ["ask_user"]
    finally:
        for process, _received, _thread in workers:
            process.alive = False
        executor.close()
        for _process, _received, thread in workers:
            thread.join(timeout=5)


@pytest.mark.parametrize("cancel_source", ["terminate", "inherited"])
def test_cancelled_nsjail_executor_cannot_restart_or_dispatch(monkeypatch, cancel_source):
    import core.agent.executor_runtime as module
    from core.runtime_context import capability_cancellation

    def must_not_start(*args, **kwargs):
        pytest.fail("A cancelled jail attempted to start a new worker")

    monkeypatch.setattr(module.subprocess, "Popen", must_not_start)
    calls = []
    executor = _bare_nsjail_executor(_tools={"cloud_call": lambda: calls.append("called")})
    if cancel_source == "terminate":
        executor.terminate()
    try:
        with capability_cancellation(lambda: cancel_source == "inherited"):
            with capability_cancellation(lambda: False):
                with pytest.raises(RuntimeError, match="已关闭|已取消"):
                    executor("cloud_call()")
                with pytest.raises(RuntimeError, match="已关闭|已取消"):
                    executor._dispatch_capability({"kind": "tool_call", "name": "cloud_call"})
    finally:
        executor.close()
    assert calls == []


def test_nsjail_reports_lost_capability_result_without_hiding_the_side_effect():
    from core.agent.executor_runtime import _nsjail_recv, _nsjail_send

    parent, worker = socket.socketpair()
    process = _FakeJail()
    calls = []

    def write_tool(**kwargs):
        calls.append(kwargs)
        # The jail dies while the parent is still executing the capability.
        worker.close()
        process.alive = False
        return {"ok": True}

    executor = _bare_nsjail_executor(_process=process, _socket=parent, _tools={"write_tool": write_tool}, timeout_seconds=5)
    executed = {}

    def jailed_code():
        executed["request"] = _nsjail_recv(worker, timeout=5)
        _nsjail_send(worker, {"kind": "tool_call", "name": "write_tool", "args": [], "kwargs": {"value": 1}})

    thread = threading.Thread(target=jailed_code, daemon=True)
    thread.start()
    try:
        with pytest.raises(RuntimeError, match="write_tool.*返回结果前已退出.*不要直接重试写操作"):
            executor("write_tool(value=1)")
    finally:
        thread.join(timeout=5)
        executor.close()
    assert executed["request"]["kind"] == "execute"
    assert calls == [{"value": 1}]
    assert executor._socket is None and executor._process is None


# ---------------------------------------------------------------- end to end


def test_real_code_agent_question_round_trip_persists_interaction(bot_manager, monkeypatch):
    import core.agent.engine as module
    from core.agent.memory import memory_manager
    from smolagents.models import ChatMessage, ChatMessageStreamDelta, MessageRole, Model, TokenUsage

    import json as _json
    from core.agent.model_streaming import NativeModelResponse, NativeToolCall

    replies = [
        NativeModelResponse(
            reasoning="需要确认执行环境。",
            tool_calls=[
                NativeToolCall(
                    id="call_ask_1",
                    name="ask_user",
                    arguments=_json.dumps({
                        "questions": [{
                            "question": "要在哪个环境执行？",
                            "header": "环境",
                            "options": [{"label": "测试环境", "recommended": True}, {"label": "生产环境"}],
                        }]
                    }, ensure_ascii=False),
                )
            ],
        ),
        None,
    ]

    class ScriptedModel:
        model_id = "scripted"

        def generate_native_stream(self, messages, **kwargs):
            from core.agent.model_streaming import NativeStreamDelta, NativeToolCallDelta

            item = replies.pop(0)
            if item is None:
                tool_output = _json.loads(messages[-1]["content"])
                selected = tool_output["answers"][0]["selected"][0]
                yield NativeStreamDelta(content=f"将在{selected}执行")
            else:
                yield NativeStreamDelta(reasoning=item.reasoning)
                yield NativeStreamDelta(
                    tool_calls=[
                        NativeToolCallDelta(index=0, id=item.tool_calls[0].id, name=item.tool_calls[0].name, arguments=item.tool_calls[0].arguments)
                    ]
                )

        def generate_native(self, messages, **kwargs):
            return NativeModelResponse(content="".join(d.content for d in self.generate_native_stream(messages, **kwargs)))

    monkeypatch.delenv("TC_STUDIO_CODE_EXECUTOR_MODE", raising=False)
    monkeypatch.delenv("TC_STUDIO_CODE_EXECUTOR_MODE", raising=False)
    monkeypatch.setattr(module, "UniversalCloudClient", MagicMock())
    engine = module.AgentEngine(bot_manager)
    monkeypatch.setattr(engine, "create_model", lambda cfg: ScriptedModel())
    monkeypatch.setattr(engine, "get_effective_llm_config", lambda bot: SimpleNamespace(
        model_name="scripted", provider="openai", max_steps=4))
    monkeypatch.setattr(engine, "assemble_system_prompt", lambda bot, **kwargs: "Synthetic prompt")
    monkeypatch.setattr(memory_manager, "build_hierarchical_context", lambda **kwargs: SimpleNamespace(task_prompt="部署服务"))
    monkeypatch.setattr(memory_manager, "on_turn_completed", lambda **kwargs: None)

    runs = AgentRunManager()
    run = runs.start_run("default_assistant", "部署服务", engine, bot_manager)
    assert _wait_for(lambda: run.pending_question is not None or run.status != "running", timeout=60), run.to_dict()
    pending = run.to_dict()["pending_question"]
    assert pending, run.to_dict()
    assert run.stream_status == "waiting_input"
    assert pending["questions"][0]["options"][0]["recommended"] is True
    outcome = runs.resolve_question(
        "default_assistant", run.run_id, pending["question_id"], "answer",
        answers=[{"question_id": "q1", "selected": ["测试环境"], "other": None}],
        user_id="local", issuer="", tenant_id="",
    )
    assert outcome == "resolved"
    assert _wait_for(lambda: run.status != "running", timeout=60)
    assert run.status == "done", run.error
    names = [event["event"] for event in run.events]
    assert names.index("question_required") < names.index("question_resolved") < names.index("done")

    last = bot_manager.get_history("default_assistant")[-1]
    assert last["role"] == "assistant" and "将在测试环境执行" in last["content"]
    interactions = last["metadata"]["interactions"]
    assert len(interactions) == 1
    assert interactions[0]["question_id"] == pending["question_id"]
    assert interactions[0]["status"] == "answered"
    assert interactions[0]["answers"][0]["selected"] == ["测试环境"]


def test_timeout_preserves_unconfirmed_decisions_and_limits_no_reask_to_current_run():
    message = build_tool_result("timeout")["message"]
    assert "本次运行" in message and "草案" in message and "不能" in message
    assert "定案" in message and "补答" in message


def test_interview_check_rejects_markdown_questions_but_allows_terminal_summaries():
    from core.agent.questions import check_interview_answer

    pending = "第 2 轮：\n❓ **Q5** - **鉴权**：①入会票据；②仅靠群号？\n➡️ 推荐①\n请回复你的选择。"
    with pytest.raises(ValueError, match="ask_user"):
        check_interview_answer(pending, [])
    assert check_interview_answer("已确认采用 CSS，访谈完成。", []) is True
    assert check_interview_answer(pending, [{"kind": "question", "status": "timeout"}]) is True
    assert check_interview_answer(pending, [{"kind": "question", "status": "skipped"}]) is True
    with pytest.raises(ValueError, match="ask_user"):
        check_interview_answer(pending, [{"kind": "question", "status": "answered"}])
