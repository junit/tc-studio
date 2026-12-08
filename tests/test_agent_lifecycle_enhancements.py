from __future__ import annotations

import hashlib
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from apis import agent
from apis import agent_dependencies
import core.agent.bot_manager as bot_manager_module
from core.agent.bot_manager import BotManager, ResourceQuotaExceeded
from core.agent.capabilities import CAPABILITY_CATALOG, _read_tools, _skill_tools
from core.agent.context_assembly import (
    MAX_INJECTED_GUIDELINES,
    MAX_INJECTED_MEMORIES,
    MAX_INJECTED_SCRIPT_SKILLS,
    build_persistent_context,
)
from core.agent.models import LearnedGuideline, MemoryItem, ScriptSkillItem
from core.agent.tools import (
    CloudCallTool,
    DeleteLearnedGuidelineTool,
    DeleteScriptSkillTool,
    ListFilesTool,
    ListLearnedGuidelinesTool,
    ReadScriptSkillTool,
    ReplaceLearnedGuidelineTool,
    _register_tool_deps,
)
from core.tim_client import TimClient


def test_new_read_tools_are_declared_by_their_capabilities():
    definitions = {item.id: item for item in CAPABILITY_CATALOG.definitions()}

    assert "read_script_skill" in definitions["script_skills"].tool_names
    assert "delete_script_skill" in definitions["script_skills"].tool_names
    assert {
        "list_learned_guidelines",
        "replace_learned_guideline",
        "delete_learned_guideline",
    } <= set(definitions["prompt"].tool_names)
    assert {"read_file", "list_files"} <= set(definitions["files"].tool_names)


def test_new_read_tools_are_built_by_their_capability_factories(tmp_path):
    manager = BotManager(data_dir=str(tmp_path / "data"))
    context = SimpleNamespace(
        bot_id="default_assistant",
        manager=manager,
        tim_client=TimClient(),
        cloud_client=None,
        approval_requester=None,
        snapshot=None,
    )

    assert {"read_script_skill", "delete_script_skill"} <= {
        tool.name for tool in _skill_tools(context)
    }
    assert {"read_file", "list_files"} == {
        tool.name for tool in _read_tools(context)
    }


def test_read_script_skill_returns_source_and_revision(tmp_path):
    manager = BotManager(data_dir=str(tmp_path / "data"))
    bot = manager.create_bot("read-skill", "Read skill")
    code = "def execute(**kwargs):\n    return {'ok': True}\n"
    saved = manager.save_script_skill(bot.id, "report", "report skill", code)

    result = ReadScriptSkillTool(bot.id, manager).forward("report")

    assert result["success"] is True
    assert result["python_code"] == code
    assert result["revision"] == saved.revision
    assert result["input_schema"] == {}


def test_list_files_returns_scoped_metadata_without_host_paths(tmp_path):
    manager = BotManager(data_dir=str(tmp_path / "data"))
    bot = manager.create_bot("list-files", "List files")
    uploads_dir = Path(manager._uploads_dir(bot.id))
    uploads_dir.mkdir(parents=True, exist_ok=True)
    file_path = uploads_dir / "report.txt"
    file_path.write_text("report", encoding="utf-8")
    manager.register_bot_file(
        bot.id,
        file_id=hashlib.sha256(b"report.txt").hexdigest(),
        original_name="report.txt",
        stored_name="report.txt",
        content_type="text/plain",
        size_bytes=file_path.stat().st_size,
        sha256=hashlib.sha256(file_path.read_bytes()).hexdigest(),
    )

    result = ListFilesTool(bot.id, manager).forward()

    assert len(result) == 1
    assert result[0]["name"] == "report.txt"
    assert result[0]["size"] == 6
    assert result[0]["type"] == "txt"
    assert "url" not in result[0]
    assert all("path" not in item for item in result)


def test_guidelines_are_deduplicated_and_scoped_quota_is_enforced(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(bot_manager_module, "MAX_GUIDELINES_PER_SCOPE", 2)
    manager = BotManager(data_dir=str(tmp_path / "data"))
    bot = manager.create_bot("guideline-quota", "Guideline quota")

    first = manager.add_learned_guideline(bot.id, "Always verify inputs", "first")
    duplicate = manager.add_learned_guideline(bot.id, "  always   verify inputs  ", "second")
    second = manager.add_learned_guideline(bot.id, "Keep output concise", "third")

    assert duplicate.id == first.id
    assert len(manager.get_bot(bot.id).learned_guidelines) == 2
    assert second.instruction == "Keep output concise"
    with pytest.raises(ResourceQuotaExceeded, match="最多保存 2 条"):
        manager.add_learned_guideline(bot.id, "A third rule", "quota")


def test_memories_allow_updates_but_bound_new_keys(tmp_path, monkeypatch):
    monkeypatch.setattr(bot_manager_module, "MAX_MEMORIES_PER_SCOPE", 1)
    manager = BotManager(data_dir=str(tmp_path / "data"))
    bot = manager.create_bot("memory-quota", "Memory quota")

    manager.save_memory(bot.id, "region", "ap-guangzhou")
    manager.save_memory(bot.id, "region", "ap-shanghai")

    with pytest.raises(ResourceQuotaExceeded, match="最多保存 1 条"):
        manager.save_memory(bot.id, "owner", "alice")

    memories = manager.list_memories(bot.id)
    assert [(item.key, item.content) for item in memories] == [
        ("region", "ap-shanghai")
    ]


def test_private_bot_creation_is_bounded_per_scope(tmp_path, monkeypatch):
    monkeypatch.setattr(bot_manager_module, "MAX_BOTS_PER_SCOPE", 1)
    manager = BotManager(data_dir=str(tmp_path / "data"))

    manager.create_bot("private-one", "Private one")

    with pytest.raises(ResourceQuotaExceeded, match="最多创建 1 个"):
        manager.create_bot("private-two", "Private two")


def test_cloud_call_rechecks_revocation_before_invoke(tmp_path):
    class FakeCloudClient:
        def __init__(self):
            self.invocations = 0

        def invoke_api(self, *_args, **_kwargs):
            self.invocations += 1
            return {"ok": True}

    cloud_client = FakeCloudClient()
    tool = CloudCallTool(cloud_client=cloud_client)

    def revoked():
        raise PermissionError("云 API 能力已停用")

    _register_tool_deps(tool, execution_guard=revoked)
    result = tool.forward("probe", {})

    assert result["ActionStatus"] == "CANCELLED"
    assert result["ErrorCode"] == -996
    assert cloud_client.invocations == 0


def test_guidelines_can_be_listed_replaced_and_deleted_with_compare_and_swap(
    tmp_path,
):
    manager = BotManager(data_dir=str(tmp_path / "data"))
    bot = manager.create_bot("guideline-lifecycle", "Guideline lifecycle")
    created = manager.add_learned_guideline(bot.id, "Use the official source", "initial")

    listed = ListLearnedGuidelinesTool(bot.id, manager).forward()
    assert listed[0]["id"] == created.id

    replaced = ReplaceLearnedGuidelineTool(bot.id, manager).forward(
        created.id,
        "Use the verified official source",
        "updated",
        expected_instruction="Use the official source",
    )
    assert "已替换" in replaced
    assert manager.get_bot(bot.id).learned_guidelines[0].instruction == (
        "Use the verified official source"
    )

    stale = ReplaceLearnedGuidelineTool(bot.id, manager).forward(
        created.id,
        "Overwrite from stale state",
        expected_instruction="Use the official source",
    )
    assert "已变更" in stale

    deleted = DeleteLearnedGuidelineTool(bot.id, manager).forward(created.id)
    assert "已删除" in deleted
    assert manager.list_learned_guidelines(bot.id) == []


def test_script_skill_delete_requires_current_revision(tmp_path):
    manager = BotManager(data_dir=str(tmp_path / "data"))
    bot = manager.create_bot("delete-skill", "Delete skill")
    saved = manager.save_script_skill(bot.id, "old_report", "old", "result = 1")
    tool = DeleteScriptSkillTool(bot.id, manager)

    missing_revision = tool.forward("old_report")
    assert missing_revision["requires_revision"] is True
    assert manager.get_script_skill(bot.id, "old_report") is not None

    deleted = tool.forward("old_report", expected_revision=saved.revision)
    assert deleted["success"] is True
    assert manager.get_script_skill(bot.id, "old_report") is None


def test_guideline_and_script_skill_lifecycle_http(tmp_path, monkeypatch):
    manager = BotManager(data_dir=str(tmp_path / "data"))
    bot = manager.create_bot("http-lifecycle", "HTTP lifecycle")
    monkeypatch.setattr(agent_dependencies, "bot_manager", manager)

    api_app = FastAPI()
    api_app.include_router(agent.router)

    with TestClient(api_app) as client:
        created_guideline = client.post(
            f"/api/agent/bots/{bot.id}/guidelines",
            json={
                "instruction": "Use the verified official source",
                "reason": "HTTP test",
            },
        )
        assert created_guideline.status_code == 200
        guideline = created_guideline.json()["guideline"]

        listed_guidelines = client.get(
            f"/api/agent/bots/{bot.id}/guidelines"
        )
        assert listed_guidelines.status_code == 200
        assert listed_guidelines.json()["guidelines"][0]["id"] == guideline["id"]

        replaced_guideline = client.put(
            f"/api/agent/bots/{bot.id}/guidelines/{guideline['id']}",
            json={
                "instruction": "Use the verified primary source",
                "reason": "HTTP replacement",
                "expected_instruction": guideline["instruction"],
            },
        )
        assert replaced_guideline.status_code == 200
        assert (
            replaced_guideline.json()["guideline"]["instruction"]
            == "Use the verified primary source"
        )

        stale_guideline = client.put(
            f"/api/agent/bots/{bot.id}/guidelines/{guideline['id']}",
            json={
                "instruction": "Overwrite from stale state",
                "expected_instruction": guideline["instruction"],
            },
        )
        assert stale_guideline.status_code == 409

        deleted_guideline = client.delete(
            f"/api/agent/bots/{bot.id}/guidelines/{guideline['id']}"
        )
        assert deleted_guideline.status_code == 200
        assert deleted_guideline.json()["success"] is True

        created_skill = client.post(
            f"/api/agent/bots/{bot.id}/script-skills",
            json={
                "name": "http_report",
                "description": "HTTP test skill",
                "python_code": "result = {'ok': True}",
            },
        )
        assert created_skill.status_code == 200
        skill = created_skill.json()["skill"]

        read_skill = client.get(
            f"/api/agent/bots/{bot.id}/script-skills/http_report"
        )
        assert read_skill.status_code == 200
        assert read_skill.json()["skill"]["code"] == "result = {'ok': True}"
        assert read_skill.json()["skill"]["revision"] == skill["revision"]

        stale_delete = client.delete(
            f"/api/agent/bots/{bot.id}/script-skills/http_report",
            params={"expected_revision": skill["revision"] + 1},
        )
        assert stale_delete.status_code == 409

        deleted_skill = client.delete(
            f"/api/agent/bots/{bot.id}/script-skills/http_report",
            params={"expected_revision": skill["revision"]},
        )
        assert deleted_skill.status_code == 200
        assert deleted_skill.json()["success"] is True


def test_agent_route_modules_keep_their_public_paths():
    api_app = FastAPI()
    api_app.include_router(agent.router)

    paths = api_app.openapi()["paths"]

    assert {
        "/api/agent/capabilities",
        "/api/agent/config",
        "/api/agent/models",
        "/api/agent/bots",
        "/api/agent/bots/generate-preview",
        "/api/agent/bots/{bot_id}",
        "/api/agent/bots/{bot_id}/history",
        "/api/agent/bots/{bot_id}/ownership",
        "/api/agent/active-runs",
        "/api/agent/bots/{bot_id}/chat",
        "/api/agent/bots/{bot_id}/chat/stream",
        "/api/agent/bots/{bot_id}/approvals/{approval_id}",
        "/api/agent/bots/{bot_id}/questions/{question_id}",
    } <= paths.keys()

    file_path = "/api/agent/bots/{bot_id}/files/{filename}"
    assert {"get", "head", "delete"} <= paths[file_path].keys()
    assert "/api/agent/files/{bot_id}/{filename}" not in paths
    operation_ids = [operation["operationId"] for methods in paths.values() for operation in methods.values()]
    assert len(operation_ids) == len(set(operation_ids))


def test_persistent_context_renderer_has_one_shared_injection_policy():
    memories = [
        MemoryItem(key=f"memory-{index}", content=str(index))
        for index in range(MAX_INJECTED_MEMORIES + 1)
    ]
    guidelines = [
        LearnedGuideline(id=f"g-{index}", instruction=f"rule-{index}")
        for index in range(MAX_INJECTED_GUIDELINES + 1)
    ]
    skills = [
        ScriptSkillItem(name=f"skill_{index}", description=str(index), code="")
        for index in range(MAX_INJECTED_SCRIPT_SKILLS + 1)
    ]

    rendered = build_persistent_context(
        memories=memories,
        guidelines=guidelines,
        skills=skills,
    )

    assert "memory-0" in rendered
    assert f"memory-{MAX_INJECTED_MEMORIES}" not in rendered
    assert "rule-0" not in rendered
    assert f"rule-{MAX_INJECTED_GUIDELINES}" in rendered
    assert "skill_0" in rendered
    assert f"skill_{MAX_INJECTED_SCRIPT_SKILLS}" not in rendered
