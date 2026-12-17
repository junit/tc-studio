from __future__ import annotations

import pytest
from pydantic import ValidationError


def test_memory_and_guideline_payloads_reject_unbounded_text():
    from apis.agent_schemas import GuidelineCreatePayload, MemoryPayload

    with pytest.raises(ValidationError):
        MemoryPayload(key="x", content="x" * 16_385)
    with pytest.raises(ValidationError):
        GuidelineCreatePayload(instruction="x" * 16_385)
    with pytest.raises(ValidationError):
        GuidelineCreatePayload(instruction="ok", reason="x" * 4_097)
    with pytest.raises(ValidationError):
        GuidelineCreatePayload(
            instruction="ok",
            expected_instruction="old",
        )


def test_bot_payload_rejects_large_prompt_and_model_override():
    from apis.agent_schemas import CreateBotPayload, GeneratePreviewPayload, UpdateBotPayload

    with pytest.raises(ValidationError):
        CreateBotPayload(name="bot", base_prompt="x" * 65_537)
    with pytest.raises(ValidationError):
        UpdateBotPayload(model_override={"payload": "x" * (32 * 1024)})
    with pytest.raises(ValidationError):
        CreateBotPayload(name="bot", model_override={"max_steps": 99999})
    with pytest.raises(ValidationError):
        UpdateBotPayload(model_override={"context_budget": 100_000_000})
    with pytest.raises(ValidationError):
        GeneratePreviewPayload(name="x" * 200, goal="ok")
    with pytest.raises(ValidationError):
        GeneratePreviewPayload(name="ok", goal="x" * 5000)


def test_knowledge_query_and_top_k_are_bounded():
    from apis.agent_schemas import SearchKnowledgePayload

    with pytest.raises(ValidationError):
        SearchKnowledgePayload(query="x" * 4_097)
    with pytest.raises(ValidationError):
        SearchKnowledgePayload(query="ok", top_k=51)


def test_base_tim_api_build_payload_coercion_and_consumed_keys():
    from apis.base import BaseTimApi, Field

    class DemoApi(BaseTimApi):
        api_id = "demo"
        name = "Demo"
        category = "Demo"
        subcategory = "Demo"
        service_name = "openim"
        command = "demo"
        fields = [
            Field("Limit", "上限", type="int", required=False),
            Field("Offset", "偏移", type="int", required=False, default=0),
            Field("Enabled", "开关", type="bool", required=False),
            Field("To_Account", "账号", type="string", aliases=["to_account"]),
        ]

    payload = DemoApi().build_payload({
        "Limit": "",
        "Offset": "+5",
        "Enabled": "true",
        "to_account": "u1",
    })
    assert "Limit" not in payload
    assert payload["Offset"] == 5
    assert payload["Enabled"] is True
    assert payload["To_Account"] == "u1"
    assert "to_account" not in payload
