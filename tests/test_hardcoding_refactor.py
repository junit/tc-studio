"""Regressions covering the hardcoding & architecture refactoring batches."""

from __future__ import annotations

import ipaddress
import os
from types import SimpleNamespace

import pytest

from core.agent.bot_manager import BotManager
from core.agent.bot_profile import generate_bot_profile, infer_suggested_prompts
from core.agent.capabilities import load_capability_snapshot
from core.agent.commands import command_catalog
from core.agent.constants import PROVIDER_DEFAULTS, SUPPORTED_PROVIDERS
from core.agent.memory import HierarchicalMemoryManager
from core.agent.providers import (
    OFFICIAL_MODEL_HOSTS,
    PROVIDER_SPECS,
    get_provider_spec,
    model_discovery_urls,
    normalize_model_base_url,
)
from core.agent.questions import is_interview_command, missing_interview_context
from core.agent.risk import HIGH_RISK_CANONICAL_ACTIONS, is_high_risk_api
from core.agent.tools import CallAgentTool
from core.batch_presets import get_api_batch_guidance, parse_qps_limit
from core.extensions.bundles import parse_skill
from core.extensions.network import NetworkPolicy, NetworkPolicyError
from core.extensions.service import ExtensionService
from core.agent.web_policy import WebAccessError, public_address
from core.network_rules import is_blocked_public_ip
from core.registry import registry
from core.runtime_context import AuthScope, runtime_auth_scope
from core.service_registry import (
    default_version_for_service,
    get_service_descriptor,
    infer_default_service_from_config,
    is_rest_protocol,
)


def test_provider_ssot_consistency_and_custom_default_url():
    assert PROVIDER_DEFAULTS["custom"]["base_url"] == ""
    assert {p["id"] for p in SUPPORTED_PROVIDERS} >= {
        "deepseek",
        "qwen",
        "ollama",
        "openai",
        "moonshot",
        "siliconflow",
        "zhipu",
        "custom",
    }
    assert OFFICIAL_MODEL_HOSTS["deepseek"] == frozenset({"api.deepseek.com"})
    assert get_provider_spec("qwen").default_base_url == "https://dashscope.aliyuncs.com/compatible-mode/v1"
    assert normalize_model_base_url("qwen", "https://dashscope.aliyuncs.com/") == (
        "https://dashscope.aliyuncs.com/compatible-mode/v1"
    )
    assert normalize_model_base_url("ollama", "http://localhost:8080") == "http://localhost:8080/v1"
    urls = model_discovery_urls("custom", "http://localhost:11434/v1")
    assert "http://localhost:11434/v1/api/tags" in urls
    assert any(spec.id == "anthropic" and not spec.ui_visible for spec in PROVIDER_SPECS)


def test_risk_retires_opaque_ids_supports_metadata_and_tokenizes_custom_keywords():
    assert not any(action.startswith("tim_") for action in HIGH_RISK_CANONICAL_ACTIONS)

    # Declarative API metadata overrides
    risky_meta = SimpleNamespace(api_id="custom_op", command="custom_op", is_destructive=True)
    safe_meta = SimpleNamespace(api_id="custom_drop_preview", command="drop_preview", is_destructive=False)
    assert is_high_risk_api("custom_op", risky_meta) is True
    assert is_high_risk_api("custom_drop_preview", safe_meta) is False

    # Token-aware custom keyword: "ban" must not trigger on Bandwidth
    bw = registry.get_api("live_DescribePushBandwidthAndFluxList")
    assert bw is not None
    assert is_high_risk_api("live_DescribePushBandwidthAndFluxList", bw, keywords=["ban"]) is False
    ban_member = registry.get_api("v4/group_open_http_svc/ban_group_member")
    assert is_high_risk_api("v4/group_open_http_svc/ban_group_member", ban_member, keywords=["ban"]) is True

    # Catalog parity for previously tim_* entries now classified via canonical verb tokens
    for tid in ("tim_102309", "tim_103967", "tim_111053", "tim_94304"):
        api = registry.get_api(tid)
        assert api is not None and is_high_risk_api(tid, api) is True


def test_service_registry_descriptors_and_inference():
    assert is_rest_protocol("im") is True
    assert is_rest_protocol("live") is False
    assert default_version_for_service("live") == "2018-08-01"
    assert default_version_for_service("trtc") == "2019-07-22"
    assert default_version_for_service("vod") == "2018-07-17"
    unknown = get_service_descriptor("billing")
    assert unknown.id == "billing"
    assert unknown.protocol == "api3"
    assert infer_default_service_from_config({"tc_secret_id": "id", "tc_secret_key": "k"}) == "live"
    assert infer_default_service_from_config({"sdkappid": 1400, "secret_key": "k"}) == "im"


def test_bot_config_declarative_flags_drive_behavior(tmp_path):
    mgr = BotManager(data_dir=str(tmp_path / "data"))
    default_bot = mgr.get_bot("default_assistant")
    live_bot = mgr.get_bot("css_live_operator")
    assert default_bot is not None and live_bot is not None
    assert default_bot.is_builtin is True and default_bot.is_default is True
    assert default_bot.readonly_definition is True and default_bot.can_create_bots is True
    assert default_bot.builtin_revision >= mgr.DEFAULT_BUILTIN_REVISION
    assert live_bot.is_builtin is True and live_bot.is_default is False
    assert live_bot.service_scope == "live" and live_bot.can_create_bots is False

    custom = mgr.create_bot("custom_helper", "自定义助手", is_builtin=False, is_default=False, can_create_bots=True)
    assert custom.can_create_bots is True
    assert mgr.delete_bot("default_assistant") is False
    assert mgr.delete_bot("custom_helper") is True

    prompts = infer_suggested_prompts("任何自定义名称", "", "", is_default=True)
    assert any("create_bot" in p or "新建" in p for p in prompts)


def test_skill_interaction_mode_frontmatter_generalizes_interview_checks(tmp_path):
    md = b"---\nname: design-interview\ndescription: Custom interview\ninteraction_mode: interview\n---\nAsk deeply.\n"
    parsed = parse_skill(md)
    assert parsed["interaction_mode"] == "interview"

    mgr = BotManager(data_dir=str(tmp_path / "data"))
    scope = AuthScope("test-issuer", "test-tenant", "alice")
    token = runtime_auth_scope.set(scope)
    try:
        ext = ExtensionService.for_manager(mgr)
        created = ext.create_skill_package(scope, md.decode("utf-8"))
        ext.install(scope, created["asset"]["id"], created["version"]["id"], expected_generation=0, enabled=True)
        ext.store.replace_bindings(scope, "default_assistant", [created["asset"]["id"]])
        cmds = command_catalog(mgr, "default_assistant")
        assert len(cmds) == 1
        assert cmds[0]["interaction_mode"] == "interview"
        assert is_interview_command(cmds[0]) is True
        assert missing_interview_context("/design-interview 继续第二轮访谈", cmds[0], []) is True
        assert missing_interview_context("/design-interview 主题：架构设计，继续访谈", cmds[0], []) is False
    finally:
        runtime_auth_scope.reset(token)


def test_shared_network_rules_block_metadata_and_transition_ips():
    for addr in ("168.63.129.16", "169.254.169.254", "::ffff:127.0.0.1", "2002:7f00:1::", "64:ff9b::127.0.0.1"):
        assert is_blocked_public_ip(ipaddress.ip_address(addr)) is True
        with pytest.raises(WebAccessError):
            public_address(addr)

    with pytest.raises(NetworkPolicyError):
        NetworkPolicy._check_address("168.63.129.16", ("https", "example.com", 443), set())
    with pytest.raises(NetworkPolicyError):
        NetworkPolicy._check_address("2002:7f00:1::", ("https", "example.com", 443), set())


def test_call_agent_tool_uses_tokenized_relevance_without_unrelated_false_match(tmp_path):
    mgr = BotManager(data_dir=str(tmp_path / "data"))
    mgr.create_bot(
        bot_id="billing_guard",
        name="账单稽核专员",
        description="核查云消费明细与账单异常波动",
        visibility="public",
    )
    tool = CallAgentTool(bot_id="default_assistant", bot_manager=mgr, engine=None)
    # Positive overlap with 账单稽核专员 -> resolves to billing_guard (then stops at engine=None message)
    res_match = tool.forward("找账单稽核助手看下", "核查费用")
    assert "账单稽核专员" in res_match
    # Unrelated query -> must NOT falsely route to billing_guard
    res_none = tool.forward("完全不相关的宇宙飞船设计师", "任务")
    assert "未能通过" in res_none


def test_memory_entity_extraction_and_reserved_state_names(tmp_path):
    mgr = BotManager(data_dir=str(tmp_path / "data"))
    mem = HierarchicalMemoryManager()
    snapshot = load_capability_snapshot(mgr)

    entities = mem.extract_entities_from_messages(
        [
            {"content": "排查群 @TGS#2A 房间 LIVE_8899 调用 DescribeLiveStreamState 与 v4/timpush/push"},
        ]
    )
    assert "@TGS#2A" in entities["groups"]
    assert "LIVE_8899" in entities["groups"]
    assert "DescribeLiveStreamState" in entities["apis"]
    assert "v4/timpush/push" in entities["apis"]

    state = {name: "reserved" for name in list(snapshot.reserved_state_names)[:3]}
    state["live_streams"] = [{"StreamName": "s1"}]
    block, summaries = mem.inspect_sandbox_variables(state, reserved_names=snapshot.reserved_state_names)
    assert "live_streams" in summaries
    assert all(name not in summaries for name in snapshot.reserved_state_names)
    assert "live_streams" in block


def test_qps_limit_parsing_and_unified_bot_profile(tmp_path):
    assert parse_qps_limit("默认限频 15 次/秒") == 15.0
    assert parse_qps_limit("Rate limit: 50 QPS") == 50.0
    assert parse_qps_limit("无限制") is None
    guidance = get_api_batch_guidance("tim_111048")
    assert guidance["risk_level"] == "HIGH_RISK"

    profile = generate_bot_profile(BotManager(data_dir=str(tmp_path / "data")), "视频转码与推流顾问", "负责直播断流")
    assert profile["avatar"] == "🎥"
    assert profile["id"].startswith("bot_live_")


def test_config_and_runtime_paths_share_ssot_defaults():
    from core.agent.models import LLMConfig
    from core.agent.providers import DEFAULT_BASE_URL, DEFAULT_MODEL_NAME, DEFAULT_PROVIDER_ID
    from core.config import (
        DEFAULT_ADMIN_USER,
        DEFAULT_ENV,
        DEFAULT_SDK_APP_ID,
        DEFAULT_TC_REGION,
        DEFAULT_TIM_DOMAIN,
    )
    from core.runtime_paths import catalog_filename

    assert DEFAULT_ENV["sdkappid"] == DEFAULT_SDK_APP_ID
    assert DEFAULT_ENV["domain"] == DEFAULT_TIM_DOMAIN
    assert DEFAULT_ENV["tc_region"] == DEFAULT_TC_REGION
    assert DEFAULT_ENV["admin_user"] == DEFAULT_ADMIN_USER

    llm = LLMConfig()
    assert llm.provider == DEFAULT_PROVIDER_ID
    assert llm.model_name == DEFAULT_MODEL_NAME
    assert llm.base_url == DEFAULT_BASE_URL

    assert catalog_filename("im") == "tim_full_catalog.json"
    assert catalog_filename("live") == "live_full_catalog.json"
    assert catalog_filename("trtc") == "trtc_full_catalog.json"
