"""An unbound interview command must not resume a different bot's old task."""

from test_agent_task_boundaries import runtime as runtime


def test_unbound_grilling_continuation_rejects_unrelated_context_before_inference(runtime):
    from core.agent.commands import resolve_command
    from core.extensions.service import ExtensionService
    from core.runtime_context import runtime_auth_scope

    engine, manager, model = runtime
    service = ExtensionService.for_manager(manager)
    service.store.replace_bindings(runtime_auth_scope.get(), "default_assistant", [])
    manager.append_history("default_assistant", "user", "检查昨天的直播流情况")
    manager.append_history("default_assistant", "assistant", "昨日直播流巡检报告")
    message = "/grilling 根据我刚才的补答继续第二轮访谈"
    selected = resolve_command(manager, "default_assistant", message)
    assert selected is None, "An unbound skill must never be activated implicitly"

    events = list(engine.run_agent_stream("default_assistant", message, command=selected))
    assert model.calls == 0, "Unknown command fallback must not bypass the orphan interview boundary"
    assert not any(event["event"] == "code_start" for event in events)
    result = manager.get_history("default_assistant")[-1]
    assert result["metadata"]["execution_guard"]["reason"] == "missing_interview_context"
    assert "原访谈" in result["content"]
