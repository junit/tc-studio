import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fastapi.testclient import TestClient

from app import app
from core.agent.bot_manager import BotManager
from core.agent.bot_profile import generate_bot_profile
from core.agent.capabilities import (
    CapabilityContext,
    CapabilitySession,
    _scope_capability_snapshot_for_bot,
    load_capability_snapshot,
)
from core.agent.engine import AgentEngine
from core.agent.executor_runtime import KillablePythonExecutor
from core.agent.memory import HierarchicalMemoryManager
from core.agent.native_agent import NativeToolCallingAgent, RunPythonTool
from core.agent.sandbox_policy import AGENT_IMPORTS, create_local_evaluator
from core.agent.tool_cloud import CloudCallTool, CloudSearchApisTool
from core.tc3_client import TencentCloudApi3Client
from core.tim_client import TimClient


def test_sandbox_try_break_continue_and_finally():
    evaluator = create_local_evaluator(AGENT_IMPORTS)
    evaluator.send_tools({})
    res = evaluator(
        """
logs = []
for i in range(5):
    try:
        if i == 1:
            continue
        if i == 3:
            break
        logs.append(("ok", i))
    except Exception as e:
        logs.append(("caught", type(e).__name__, i))
    finally:
        logs.append(("fin", i))
logs
"""
    )
    assert res.output == [
        ("ok", 0),
        ("fin", 0),
        ("fin", 1),
        ("ok", 2),
        ("fin", 2),
        ("fin", 3),
    ]


def test_sandbox_shadowable_math_and_builtins_allow_assignment(tmp_path):
    evaluator = create_local_evaluator(AGENT_IMPORTS)
    evaluator.send_tools({})
    # Math and shadowable builtins work before assignment and can be shadowed afterwards.
    res = evaluator(
        """
before_sqrt = sqrt(9)
before_fmt = format(255, 'x')
before_min = min(3, 1, 2)
exp = sorted([3, 1, 2])
log = ["entry"]
format = "markdown"
filter = {"status": "ok"}
type = "daily"
min = 10
max = 99
(before_sqrt, before_fmt, before_min, exp, log, format, filter, type, min, max)
"""
    )
    assert res.output == (3.0, "ff", 1, [1, 2, 3], ["entry"], "markdown", {"status": "ok"}, "daily", 10, 99)

    # Protected security functions and injected tools remain immutable.
    import pytest
    from smolagents.local_python_executor import InterpreterError

    evaluator.send_tools({"cloud_call": lambda *_a, **_kw: None})
    for forbidden_target in ("getattr", "setattr", "cloud_call"):
        with pytest.raises(InterpreterError, match="Cannot assign to name"):
            evaluator(f"{forbidden_target} = 1")

    # Also verify spawn worker path allows `exp`/`log` assignment + `break` inside `try`.
    executor = KillablePythonExecutor(AGENT_IMPORTS, timeout_seconds=10, force_spawn=True)
    try:
        executor.send_tools({"cloud_call": lambda *_a, **_kw: {"ActionStatus": "OK"}})
        spawn_res = executor(
            """
hits = []
for n in [1, 2, 3]:
    try:
        if n == 2:
            break
        exp = n * 10
        hits.append(exp)
    except Exception as e:
        hits.append(str(e))
hits
"""
        )
        assert spawn_res.output == [10]
    finally:
        executor.close()


def test_create_pdf_report_two_and_three_args_and_run_python_output(tmp_path):
    manager = BotManager(data_dir=str(tmp_path / "data"))
    with CapabilitySession(CapabilityContext("default_assistant", manager, TimClient())) as session:
        fn = session.scope["create_pdf_report"]
        two_arg = fn("daily_summary", "# 今日巡检结论\n\n一切正常。")
        assert two_arg["published"] is True
        assert two_arg["filename"] == "daily_summary.pdf"
        assert two_arg["size"] > 100

        three_arg = fn("explicit.pdf", "显式标题", "正文内容")
        assert three_arg["published"] is True
        assert three_arg["filename"] == "explicit.pdf"
        assert three_arg["size"] > 100

    # RunPythonTool suppresses redundant `返回值:` after printed `for` loop, keeps bare expr return,
    # and injects concise signatures into run_python schema description.
    class _DummyModel:
        pass

    evaluator = create_local_evaluator(AGENT_IMPORTS)
    agent = NativeToolCallingAgent(
        tools=[],
        model=_DummyModel(),
        executor=evaluator,
    )
    agent._sandbox_tools = {
        "create_pdf_report": lambda *a, **kw: {},
        "search_apis": lambda *a, **kw: [],
    }
    tool = RunPythonTool(agent)

    loop_out = tool.forward("for item in [{'a': 1}, {'a': 2}]:\n    print(item['a'])")
    assert loop_out == "1\n2"
    assert "返回值:" not in loop_out

    expr_out = tool.forward("x = 2 + 3\nx")
    assert "返回值:\n5" in expr_out

    schemas = agent._build_tool_schemas()
    run_py_desc = next(s["function"]["description"] for s in schemas if s["function"]["name"] == "run_python")
    assert "create_pdf_report(filename, title, content)" in run_py_desc
    assert "search_apis(keyword, service='all')" in run_py_desc


def test_cloud_search_apis_tokenized_and_strip_raw_response(monkeypatch):
    search_tool = CloudSearchApisTool()
    screenshot_audit = search_tool.forward("截图 审核", service="live")
    assert any("Snapshot" in item["action_or_command"] or "Audit" in item["action_or_command"] for item in screenshot_audit)

    quality = search_tool.forward("帧率 码率", service="live")
    assert len(quality) > 0

    history = search_tool.forward("推流历史", service="live")
    assert len(history) > 0

    # Verify TC3Client and CloudCallTool do not emit duplicate `_raw` payload.
    class _FakeResp:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return b'{"Response":{"DomainList":[{"Name":"a.com"}],"RequestId":"req-1"}}'

    monkeypatch.setenv("TENCENTCLOUD_SECRET_ID", "id_test")
    monkeypatch.setenv("TENCENTCLOUD_SECRET_KEY", "key_test")
    monkeypatch.setattr("core.tc3_client._NO_REDIRECT_OPENER.open", lambda *_a, **_kw: _FakeResp())
    tc3_res = TencentCloudApi3Client(
        config={"tc_secret_id": "id_test", "tc_secret_key": "key_test", "tc_region": "ap-guangzhou"}
    ).invoke("live", "DescribeLiveDomains", "2018-08-01", {})
    assert tc3_res["ActionStatus"] == "OK"
    assert "_raw" not in tc3_res

    class _FakeCloudClient:
        config = {}

        def invoke_api(self, api_meta, payload):
            return {"ActionStatus": "OK", "ErrorCode": 0, "Response": {"Ok": True}, "_raw": {"Response": {"Ok": True}}}

    from core.runtime_context import runtime_is_operator

    token = runtime_is_operator.set(True)
    try:
        call_res = CloudCallTool(cloud_client=_FakeCloudClient()).forward("DescribeLiveDomains", {}, service="live")
    finally:
        runtime_is_operator.reset(token)
    assert call_res["ActionStatus"] == "OK"
    assert "_raw" not in call_res


def test_distill_assistant_turn_distinguishes_python_and_other_tools(tmp_path):
    mem = HierarchicalMemoryManager()
    # Non-python tool_name in code_blocks must NOT be reported as Python script execution.
    note = mem.distill_assistant_turn(
        "已查清域名列表。",
        {
            "code_blocks": [
                {"step": 1, "tool_name": "cloud_call", "code": "cloud_call(...)"},
                {"step": 2, "tool_name": "ask_user", "code": "ask_user(...)"},
            ],
            "tool_calls": [
                {"name": "cloud_call", "step": 1},
                {"name": "ask_user", "step": 2},
            ],
        },
        max_len=200,
    )
    assert "Python 脚本" not in note
    assert "调用工具: cloud_call, ask_user" in note

    # Actual run_python (and legacy dicts without tool_name) still count as Python scripts.
    py_note = mem.distill_assistant_turn(
        "完成巡检。",
        {
            "code_blocks": [
                {"step": 1, "tool_name": "cloud_call", "code": "..."},
                {"step": 2, "tool_name": "run_python", "code": "print(1)"},
            ],
            "tool_calls": [
                {"name": "cloud_call", "step": 1},
                {"name": "run_python", "step": 2},
            ],
        },
        max_len=200,
    )
    assert "执行了 1 段 Python 脚本" in py_note
    assert "cloud_call" in py_note


def test_casual_bot_profile_lightweight_scope_and_routes(tmp_path):
    manager = BotManager(data_dir=str(tmp_path / "data"))
    profile = generate_bot_profile(manager, "日常闲聊", "")
    assert profile["id"].startswith("bot_chat_")
    assert not profile["id"].startswith("bot_inspector_")
    assert profile["service_scope"] == "none"
    assert profile["avatar"] == "💬"
    assert "腾讯云多业务全量接口" not in profile["base_prompt"]
    assert all("API" not in p and "巡检" not in p for p in profile["suggested_prompts"])

    # Engine & CapabilitySession exclude heavy cloud tools/prompt for service_scope == "none".
    casual_bot = manager.create_bot(
        bot_id="bot_chat_test",
        name="日常闲聊",
        service_scope="none",
        base_prompt=profile["base_prompt"],
    )
    base_snapshot = load_capability_snapshot(manager)
    narrowed = _scope_capability_snapshot_for_bot(base_snapshot, casual_bot)
    assert narrowed.enabled("cloud", "agent") is False
    assert narrowed.enabled("memory", "agent") is True

    with CapabilitySession(
        CapabilityContext("bot_chat_test", manager, TimClient(), snapshot=narrowed)
    ) as session:
        tool_names = {t.name for t in session.tools}
        assert "cloud_call" not in tool_names
        assert "cloud_search_apis" not in tool_names
        assert "save_memory" in tool_names

    engine = AgentEngine(manager=manager)
    casual_prompt = engine.assemble_system_prompt(casual_bot)
    assert "cloud_call" not in casual_prompt
    full_prompt = engine.assemble_system_prompt(manager.get_bot("default_assistant"))
    assert len(casual_prompt) < len(full_prompt) - 1000

    # REST API create/preview/update round-trip for service_scope
    client = TestClient(app)
    preview = client.post("/api/agent/bots/generate-preview", json={"name": "日常闲聊", "goal": ""})
    assert preview.status_code == 200
    assert preview.json()["profile"]["service_scope"] == "none"

    created = client.post("/api/agent/bots", json={"name": "日常闲聊", "goal": "", "service_scope": "auto"})
    assert created.status_code == 200
    created_bot = created.json()["bot"]
    assert created_bot["service_scope"] == "none"
    assert created_bot["id"].startswith("bot_chat_")

    updated = client.put(f"/api/agent/bots/{created_bot['id']}", json={"service_scope": "all"})
    assert updated.status_code == 200
    assert updated.json()["bot"]["service_scope"] == "all"

    deleted = client.delete(f"/api/agent/bots/{created_bot['id']}")
    assert deleted.status_code == 200
