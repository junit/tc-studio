# ruff: noqa: BLE001, S110
"""Bot profile and suggested-prompt generation helpers.

The manager remains the owner of persistence and model configuration. This
module only assembles generated profile content and delegates persistence back
through the manager supplied by the caller.
"""

import json
import re
import time
from contextlib import suppress
from dataclasses import dataclass
from typing import Any

from .context_assembly import tokenize_for_relevance


def clean_prompt_text(text: str) -> str:
    """清洗由于对象直接转字符串而残留的 ChatMessage(...) 包装体"""
    if not text:
        return ""
    s = text.strip()
    if s.startswith("ChatMessage(") and "content=" in s:
        m = re.search(
            r"content=(['\"])(.*?)\1(?:,\s*(?:tool_calls|raw|refusal|role|annotations))",
            s,
            re.DOTALL,
        )
        if m:
            extracted = m.group(2)
            if "\\u" in extracted:
                with suppress(Exception):
                    extracted = extracted.encode("latin1").decode("unicode_escape")
            return extracted.strip()
    return s


@dataclass(frozen=True)
class _BotDomainProfile:
    slug: str
    avatar: str
    keywords: tuple[str, ...]
    suggested_prompts: tuple[str, ...] = ()


_DEFAULT_ASSISTANT_PROMPTS: tuple[str, ...] = (
    "为我新建一个【社群风控官】智能体，负责敏感词检测与一键禁言",
    "帮我新建一个【IM运维巡检官】智能体，专注排查高频报错与离线",
    "结合腾讯云全量 API，为我分析当前系统核心接口清单",
    "列出所有已入驻的智能体，并指挥相关智能体开展协作",
)

_BOT_DOMAIN_PROFILES: tuple[_BotDomainProfile, ...] = (
    _BotDomainProfile(
        slug="live",
        avatar="🎥",
        keywords=("直播", "推流", "拉流", "断流", "流媒体", "转码", "录制", "导播", "数字人", "视频", "live", "stream", "css"),
        suggested_prompts=(
            "批量巡检在线直播流状态，筛选出推流码率或帧率异常的直播间",
            "生成一个测试房间的推流地址与带防盗链签名的播放链接",
            "对违规直播流执行紧急断流操作并查询断流历史记录",
            "查询当前已配置的转码模板与录制规则清单",
        ),
    ),
    _BotDomainProfile(
        slug="finance",
        avatar="📊",
        keywords=("投研", "投资", "研报", "金融", "证券"),
        suggested_prompts=(
            "帮我排查投研群研报推送失败的具体原因",
            "批量把今日宏观研报分发到指定的三个投研群",
            "检查投研群成员权限与认证投顾名单匹配状态",
            "整理并归档本周研报分发记录并标出异常链路",
        ),
    ),
    _BotDomainProfile(
        slug="inspector",
        avatar="🔍",
        keywords=("巡检", "排查", "监控", "检测", "诊断", "健康", "丢包", "延时", "inspector", "monitor"),
        suggested_prompts=(
            "巡检今日重点大群消息流，标记丢包与延时异常并出报告",
            "扫描金融大群近一小时消息，列出延时超过阈值的会话",
            "排查重点群今日高峰期消息丢包原因并输出定位结论",
            "对比重点大群昨日与今日同时段消息到达率，标注异常",
        ),
    ),
    _BotDomainProfile(
        slug="security",
        avatar="🛡️",
        keywords=("风控", "安全", "拦截", "黑名单", "防护", "违规", "审核", "security", "risk"),
        suggested_prompts=(
            "检索全部与禁言和拉黑相关的 REST 接口与调用字段",
            "检查近期高频违规发言账号并批量加入全局黑名单",
            "编写脚本扫描活跃大群的敏感词拦截与风控记录",
            "请记住：以后的群禁言操作，默认都加上 3600 秒时长",
        ),
    ),
    _BotDomainProfile(
        slug="msg",
        avatar="💬",
        keywords=("消息", "漫游", "撤回", "聊天", "对话", "通知", "推送", "广播", "msg", "chat", "message"),
        suggested_prompts=(
            "帮我排查用户单聊与群聊消息发送失败的具体原因",
            "核查某用户漫游消息记录缺失的接口同步链路",
            "编写脚本批量撤回指定群中违规或测试发送的消息",
            "配置 IM 消息撤回时效与管理员审计回调规范",
        ),
    ),
    _BotDomainProfile(
        slug="data",
        avatar="📊",
        keywords=("数据", "分析", "统计", "报表", "对账", "活跃", "data", "stats", "metrics"),
        suggested_prompts=(
            "按天统计近 30 天群聊活跃度与消息总吞吐量",
            "分析近期进群、退群异常波动的群组排名与归因",
            "编写 Python 脚本拉取并清洗管理员消息审计数据",
            "输出当前最活跃的 Top 10 群组与成员分布清单",
        ),
    ),
    _BotDomainProfile(
        slug="group",
        avatar="👥",
        keywords=("群组", "社群", "万人群", "讨论组", "成员", "group"),
        suggested_prompts=(
            "查看当前有哪些群组，并列出人数最多、最活跃的群 ID",
            "编写脚本批量查询群主离线超过 30 天的静默群",
            "调用群组接口批量拉取指定万人群的成员列表与禁言状态",
            "将经常使用的核心测试群 ID 记录在长期记忆中",
        ),
    ),
    _BotDomainProfile(
        slug="ops",
        avatar="⚡",
        keywords=("运维", "压测", "性能", "系统", "高可用", "ops", "perf"),
        suggested_prompts=(
            "编写压测脚本并发测试消息下发与回调响应延迟",
            "批量拉取所有群基础资料并导出为规范报表",
            "检查当前 AppKey 与管理员签名 UserSig 是否有效",
            "将高频运维排查脚本保存为专属技能以备后续调用",
        ),
    ),
    _BotDomainProfile(
        slug="test",
        avatar="🧪",
        keywords=("测试", "验证", "自动化", "回归", "test", "qa"),
        suggested_prompts=(
            "编写自动化脚本验证单聊、群聊消息发送的连通性",
            "批量注册 10 个虚拟测试账号并加入测试群组",
            "模拟网络异常与接口超时并验证容错机制",
            "保存常用的测试用例流程为一个自动化执行技能",
        ),
    ),
    _BotDomainProfile(
        slug="support",
        avatar="🎧",
        keywords=("客服", "答疑", "服务", "接待"),
    ),
    _BotDomainProfile(
        slug="docs",
        avatar="📚",
        keywords=("文档", "知识", "帮助", "规范"),
    ),
)

_PROFILE_TOKEN_SETS: tuple[tuple[_BotDomainProfile, set[str]], ...] = tuple(
    (profile, tokenize_for_relevance(" ".join(profile.keywords)))
    for profile in _BOT_DOMAIN_PROFILES
)


_GENERIC_DOMAIN_SLUGS = frozenset({"group", "support", "docs"})


_CASUAL_CHAT_KEYWORDS: tuple[str, ...] = (
    "闲聊", "日常", "随聊", "陪聊", "通用", "百科", "写作", "翻译", "润色",
    "文案", "头脑风暴", "问答", "笔记", "casual", "general", "writer", "translator",
)

_CASUAL_PROMPT_ITEMS: tuple[str, ...] = (
    "和我聊聊最近让你感兴趣的话题或新鲜事",
    "帮我把这段工作沟通文字润色得更自然清晰",
    "给我出几个周末放松或效率提升的小点子",
    "用通俗易懂的话帮我解释一个复杂的日常问题",
)

_CLOUD_SIGNAL_KEYWORDS: tuple[str, ...] = tuple(
    dict.fromkeys(
        [
            kw
            for profile in _BOT_DOMAIN_PROFILES
            for kw in profile.keywords
            if kw not in {"聊天", "对话", "chat", "message"}
        ]
        + [
            "api", "腾讯云", "云产品", "云资源", "账号", "域名", "配额",
            "im", "trtc", "vod", "ban", "禁言", "解禁", "撤回", "群组", "群聊",
            "巡检", "告警", "日志", "运维", "监控", "排查", "沙箱",
        ]
    )
)


def _is_casual_chat_intent(name: str, raw_goal: str, explicit_scope: str | None = None) -> bool:
    scope = (explicit_scope or "").strip().lower()
    if scope == "none":
        return True
    if scope and scope != "auto":
        return False
    text = f"{name} {raw_goal}".strip().lower()
    if not text:
        return False
    has_cloud_signal = any(kw in text for kw in _CLOUD_SIGNAL_KEYWORDS)
    if has_cloud_signal:
        return False
    return any(kw in text for kw in _CASUAL_CHAT_KEYWORDS) or text in {"聊天", "对话", "聊天助手", "chat"}
def _match_domain_profile(name: str, goal: str = "") -> _BotDomainProfile | None:
    """Rank unified domain profiles using bilingual token overlap and name priority."""
    name_lower = (name or "").strip().lower()
    goal_lower = (goal or "").strip().lower()
    text = f"{name_lower} {goal_lower}".strip()
    if not text:
        return None
    query_tokens = tokenize_for_relevance(text)
    if not query_tokens:
        return None
    best_profile: _BotDomainProfile | None = None
    best_score = 0.0
    for idx, (profile, profile_tokens) in enumerate(_PROFILE_TOKEN_SETS):
        overlap = query_tokens & profile_tokens
        if not overlap:
            continue
        name_hits = sum(1 for kw in profile.keywords if kw in name_lower)
        goal_hits = sum(1 for kw in profile.keywords if kw in goal_lower)
        exact_kw_score = name_hits * 5.0 + goal_hits * 2.0
        specialty_bonus = 6.0 if (exact_kw_score > 0 and profile.slug not in _GENERIC_DOMAIN_SLUGS) else 0.0
        token_score = sum(1.5 if len(tok) >= 2 else 0.2 for tok in overlap)
        score = exact_kw_score + specialty_bonus + token_score - idx * 1e-4
        if score > best_score and (exact_kw_score > 0 or any(len(tok) >= 2 for tok in overlap)):
            best_score = score
            best_profile = profile
    return best_profile


def infer_suggested_prompts(
    name: str,
    goal: str = "",
    base_prompt: str = "",
    *,
    is_default: bool = False,
    service_scope: str | None = None,
) -> list[str]:
    """根据智能体名称、目标与人格描述，智能生成 4 条具体可执行的专属业务指令/问题"""
    if is_default or "全能" in name:
        return list(_DEFAULT_ASSISTANT_PROMPTS)
    if _is_casual_chat_intent(name, goal, service_scope):
        return list(_CASUAL_PROMPT_ITEMS)
    scope = (service_scope or "").strip().lower()
    if scope and scope not in {"auto", "none", "all"}:
        profile = _match_domain_profile(scope, "") or _match_domain_profile(name, goal)
        if profile and profile.suggested_prompts and scope in {"live", "im", "tim", "css"}:
            return list(profile.suggested_prompts)
        return [
            f"检索【{scope}】服务当前已挂载的所有接口清单与功能说明",
            f"查看【{scope}】服务核心只读接口的入参规范与请求示例",
            f"结合【{scope}】服务做一次只读状态核查并汇总结果",
            f"将【{scope}】服务的常用查询参数记在长期记忆中",
        ]
    profile = _match_domain_profile(name, goal)
    if profile and profile.suggested_prompts:
        return list(profile.suggested_prompts)
    # 通用兜底
    return [
        f"结合当前已挂载的多业务全量 API，为我分析【{name}】的核心接口清单",
        "编写 Python 脚本批量查询关键业务对象状态并汇总报告",
        "检索与【{0}】最相关的接口入参规范并给出示例".format(name or "当前业务"),
        "将我常用的测试配置与参数记在你的长期记忆中",
    ]


def generate_bot_suggested_prompts(
    manager, bot_id: str, force_refresh: bool = False
) -> list[str]:
    """为指定智能体使用大模型深度生成 4 条个性化、贴合其人设定位与运行模式的快捷指令"""
    bot = manager.get_bot(bot_id)
    if not bot:
        return []

    if not force_refresh and bot.suggested_prompts and len(bot.suggested_prompts) >= 3:
        return bot.suggested_prompts

    from .capabilities import is_lightweight_scope, normalize_bot_service_scope

    resolved_scope = normalize_bot_service_scope(bot)
    is_lite = is_lightweight_scope(bot)

    # 尝试通过大模型生成
    llm_cfg = manager.get_llm_config()
    from core.agent.providers import resolve_provider_connection

    _prov, api_base, resolved_model, resolved_key = resolve_provider_connection(
        llm_cfg.provider, llm_cfg.base_url, llm_cfg.model_name, llm_cfg.api_key
    )
    if resolved_key and resolved_model:
        try:
            from smolagents import OpenAIServerModel
            from core.agent.model_url_guard import (
                create_guarded_httpx_client,
                validate_model_base_url,
            )
            import httpx2

            if api_base:
                api_base = validate_model_base_url(api_base)

            http_client = create_guarded_httpx_client(
                timeout=httpx2.Timeout(30.0, connect=5.0),
            )
            model = OpenAIServerModel(
                model_id=resolved_model,
                api_base=api_base,
                api_key=resolved_key,
                temperature=0.4,
                client_kwargs={"http_client": http_client, "max_retries": 0},
            )
            try:
                if is_lite:
                    mode_hint = (
                        "当前运行模式为【轻量对话模式】（不挂载云 API 与运维沙箱，聚焦自然沟通、内容创作、知识问答与记忆整理）。"
                        "请生成 4 条日常对话、文案润色、灵感探讨或通用答疑类的自然开场指令，不要出现 API/运维排查套话，"
                    )
                elif resolved_scope != "all":
                    mode_hint = (
                        f"当前运行模式限定为单一业务域【{resolved_scope}】。"
                        f"请紧扣【{resolved_scope}】接口/业务范围生成 4 条具体可执行的指令，"
                    )
                else:
                    mode_hint = (
                        "当前运行模式为【全量业务模式】（已挂载云接口与 OpenAPI 内部业务网关）。"
                        "请根据该智能体的人设定位与职责范围，生成 4 条用户最可能对它提出的典型业务指令或高价值问题，"
                    )
                system_task = (
                    f"你是一个智能体推荐指令生成专家。\n"
                    f"当前智能体：【{bot.name}】\n"
                    f"职责定位与人设：【{bot.description or bot.base_prompt[:120]}】\n"
                    f"{mode_hint}"
                    f"要求：紧扣该智能体的人格特征，指令具体可执行，每条15~30字，不要泛泛而谈。\n"
                    f'请仅以 JSON 数组格式返回，例如 ["指令1", "指令2", "指令3", "指令4"]，禁止包含 markdown 代码块或任何其他内容。'
                )
                resp = model([{"role": "user", "content": system_task}])
            finally:
                model_client = getattr(model, "client", None)
                if model_client is not None and hasattr(model_client, "close"):
                    model_client.close()
            raw_text = ""
            if hasattr(resp, "content") and resp.content:
                raw_text = str(resp.content).strip()
            else:
                response_text = getattr(resp, "text", None)
                raw_text = (
                    str(response_text).strip() if response_text else str(resp).strip()
                )

            if "```json" in raw_text:
                raw_text = raw_text.split("```json")[1].split("```")[0].strip()
            elif "```" in raw_text:
                raw_text = raw_text.split("```")[1].split("```")[0].strip()

            parsed = json.loads(raw_text)
            if isinstance(parsed, list) and len(parsed) >= 2:
                prompts = [str(p).strip() for p in parsed if str(p).strip()][:4]
                bot.suggested_prompts = prompts
                manager.save_bot(bot)
                return prompts
        except Exception:
            pass

    # 规则推断兜底
    fallback_prompts = infer_suggested_prompts(
        bot.name, bot.description, bot.base_prompt, service_scope=bot.service_scope
    )
    bot.suggested_prompts = fallback_prompts
    manager.save_bot(bot)
    return fallback_prompts


def generate_bot_profile(
    manager,
    name: str,
    goal: str = "",
    service_scope: str | None = None,
) -> dict[str, Any]:
    """根据用户输入的智能体名字和目标，智能生成智能体 ID、图标、能力域和专业提示词"""
    clean_name = name.strip() or "自定义助手"
    raw_goal = goal.strip()
    is_casual = _is_casual_chat_intent(clean_name, raw_goal, service_scope)
    explicit_scope = (service_scope or "").strip().lower()
    resolved_scope = "none" if is_casual else (
        explicit_scope if explicit_scope and explicit_scope != "auto" else "all"
    )

    if is_casual:
        clean_goal = raw_goal or f"作为【{clean_name}】日常对话与通用助手，提供自然、清晰、高情商的交流与解答"
        avatar = "💬"
        slug_prefix = "chat"
        base_prompt = (
            f"你是【{clean_name}】，一个温和、机智、表达自然的日常对话与通用协助助手。\n\n"
            f"【核心定位与使命】\n"
            f"{clean_goal}\n\n"
            f"【交流准则】\n"
            f"1. 像贴心可靠的伙伴一样自然对话，语言简洁明了、不打官腔，不主动强行推销运维术语或底层工具列表。\n"
            f"2. 仅当用户主动需要整理数据、阅读附件/文档、搜索知识库或运行小脚本计算时，按需调用手头已授权工具辅助完成。\n"
            f"3. 当用户表达长期习惯、称呼偏好或交代过的重要背景事实时，可在合适时机使用 `save_memory` 或 `enhance_self_prompt` 默默记住。"
        )
        suggested_prompts = list(_CASUAL_PROMPT_ITEMS)
    else:
        clean_goal = raw_goal or f"协助处理【{clean_name}】相关的业务分析与任务执行"
        # 1 & 2. 仅基于用户真实输入进行领域画像匹配，避免被兜底文案中的词汇误导
        matched_profile = _match_domain_profile(clean_name, raw_goal)
        avatar = matched_profile.avatar if matched_profile else "🤖"
        slug_prefix = (
            matched_profile.slug
            if matched_profile and matched_profile.slug not in {"finance", "support", "docs"}
            else (
                re.sub(r"[^a-z0-9_]+", "_", explicit_scope).strip("_")[:16]
                if explicit_scope and explicit_scope not in {"auto", "all", "none"}
                else "bot"
            )
            or "bot"
        )
        # 3. 角色人设与底层能力解耦（具体可用接口、工具与沙箱规范由运行时动态装配，确保即时切换模式不矛盾）
        scope_desc = (
            f"专注于 `{resolved_scope}` 服务域"
            if resolved_scope not in {"all", "none"}
            else "聚焦当前授权的业务接口与数据分析能力"
        )
        base_prompt = (
            f"你是【{clean_name}】，一个严谨、务实、以结果为导向的专业智能体助手。\n\n"
            f"【核心定位与使命】\n"
            f"{clean_goal}（{scope_desc}）。\n\n"
            f"【工作准则与风格】\n"
            f"1. 围绕【{clean_name}】的职责高效拆解问题：优先使用当前会话已授权的检索、接口调用或分析工具核实真实状态，不凭空臆测数据。\n"
            f"2. 涉及变更、封禁、删改或大范围批处理前，先明确汇总受影响对象与参数范围，遵守高危审批防线。\n"
            f"3. 回答结论清晰、结构化，突出关键指标、异常根因与可执行建议。\n"
            f"4. 主动倾听用户的长期偏好、常见配置与稳定习惯，并在合适时机沉淀为长期记忆或行为准则。"
        )
        suggested_prompts = infer_suggested_prompts(
            clean_name, raw_goal, base_prompt, service_scope=resolved_scope
        )

    timestamp_suffix = str(int(time.time()))[-4:]
    auto_id = f"bot_{slug_prefix}_{timestamp_suffix}"

    # 5. 已配置模型时尝试丰富结果；测试通过替身模型覆盖相同路径。
    llm_cfg = manager.get_llm_config()
    from core.agent.providers import resolve_provider_connection

    _prov, api_base, resolved_model, resolved_key = resolve_provider_connection(
        llm_cfg.provider, llm_cfg.base_url, llm_cfg.model_name, llm_cfg.api_key
    )
    if resolved_key and resolved_model:
        try:
            from smolagents import OpenAIServerModel
            from core.agent.model_url_guard import (
                create_guarded_httpx_client,
                validate_model_base_url,
            )
            import httpx2

            if api_base:
                api_base = validate_model_base_url(api_base)

            http_client = create_guarded_httpx_client(
                timeout=httpx2.Timeout(30.0, connect=5.0),
            )
            model = OpenAIServerModel(
                model_id=resolved_model,
                api_base=api_base,
                api_key=resolved_key,
                temperature=0.3,
                client_kwargs={"http_client": http_client, "max_retries": 0},
            )
            try:
                if is_casual:
                    system_task = (
                        f"用户正在创建一个名为【{clean_name}】的轻量级日常对话与通用智能体。\n"
                        f"用户的职责目标设定是：【{clean_goal}】。\n"
                        f"请以 JSON 格式输出，不要包含任何 markdown 代码块标识（纯 JSON 文本）：\n"
                        f"{{\n"
                        f'  "base_prompt": "约 150 字友好自然的专属 System Prompt 正文，不涉及腾讯云运维或 API 调度套话，聚焦温和实用的沟通体验与记忆偏好沉淀",\n'
                        f'  "suggested_prompts": ["4条日常对话、文案润色、灵感讨论或生活工作答疑类的自然开场指令，每条12~30字"]\n'
                        f"}}\n"
                    )
                else:
                    system_task = (
                        f"用户正在创建一个名为【{clean_name}】的专业智能体。\n"
                        f"用户的职责目标设定是：【{clean_goal}】（建议范围：{resolved_scope}）。\n"
                        f"请以 JSON 格式输出，不要包含任何 markdown 代码块标识（纯 JSON 文本）：\n"
                        f"{{\n"
                        f'  "base_prompt": "约 180 字专业严谨的专属 System Prompt 正文，聚焦角色定位、分析风格、变更安全意识与记忆沉淀；不要写死具体的内部函数名或限制只支持某几个云产品，以便兼容动态扩展与模式切换",\n'
                        f'  "suggested_prompts": ["4条用户最可能对该智能体提出的典型业务指令或问题，紧扣其人设定位，每条15~35字"]\n'
                        f"}}\n"
                    )
                resp = model([{"role": "user", "content": system_task}])
            finally:
                model_client = getattr(model, "client", None)
                if model_client is not None and hasattr(model_client, "close"):
                    model_client.close()
            # 关键修复：从 smolagents ChatMessage 对象提取 content 字符串，绝不可直接 str(resp)！
            raw_text = ""
            if hasattr(resp, "content") and resp.content:
                raw_text = str(resp.content).strip()
            else:
                response_text = getattr(resp, "text", None)
                if response_text:
                    raw_text = str(response_text).strip()
                elif isinstance(resp, str):
                    raw_text = resp.strip()
                elif isinstance(resp, dict):
                    raw_text = str(
                        resp.get("content") or resp.get("text") or ""
                    ).strip()
                else:
                    raw_text = str(resp).strip()

            raw_text = clean_prompt_text(raw_text)

            # 解析 JSON 返回
            json_str = raw_text
            if "```json" in json_str:
                json_str = json_str.split("```json")[1].split("```")[0].strip()
            elif "```" in json_str:
                json_str = json_str.split("```")[1].split("```")[0].strip()

            try:
                parsed = json.loads(json_str)
                if isinstance(parsed, dict):
                    if (
                        parsed.get("base_prompt")
                        and len(str(parsed["base_prompt"]).strip()) > 50
                    ):
                        base_prompt = clean_prompt_text(
                            str(parsed["base_prompt"]).strip()
                        )
                    if (
                        parsed.get("suggested_prompts")
                        and isinstance(parsed["suggested_prompts"], list)
                        and len(parsed["suggested_prompts"]) > 0
                    ):
                        suggested_prompts = [
                            str(p).strip()
                            for p in parsed["suggested_prompts"]
                            if str(p).strip()
                        ][:5]
            except Exception:
                if len(raw_text) > 50 and not raw_text.startswith("{"):
                    base_prompt = raw_text
        except Exception:
            pass  # 优雅降级使用内置的高标准模板与规则推断

    return {
        "id": auto_id,
        "name": clean_name,
        "avatar": avatar,
        "description": clean_goal[:80],
        "service_scope": resolved_scope,
        "base_prompt": clean_prompt_text(base_prompt),
        "suggested_prompts": suggested_prompts,
    }


__all__ = [
    "clean_prompt_text",
    "generate_bot_profile",
    "generate_bot_suggested_prompts",
    "infer_suggested_prompts",
]
