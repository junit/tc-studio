"""
智能体工具集定义：TIM 166 API 工具、提示词自我强化、记忆持久化、技能自沉淀与执行
"""

from __future__ import annotations

import ast
import asyncio
import base64
import hashlib
import inspect
import json
import multiprocessing
import os
import re
import secrets
import time
import weakref
from collections.abc import Coroutine
from contextlib import suppress
from typing import Any, cast
from urllib.parse import unquote

from smolagents import Tool

from ..runtime_context import (
    runtime_auth_scope,
    runtime_capability_cancelled,
    runtime_is_admin,
    runtime_is_operator,
    runtime_user_id,
)
from ..tim_client import TimClient, validate_tim_path
from .bot_manager import BotIdConflict, BotManager
from .constants import HIGH_RISK_API_KEYWORDS
from .risk import api_identities, is_high_risk_api, resolve_api
from .sandbox_policy import BLOCKED_INTROSPECTION_ATTRIBUTES, SKILL_IMPORTS, SKILL_MODULE_ATTRIBUTES
from .executor_transport import decode_message, encode_message
from .file_capabilities import FILE_OPERATION, FileCapabilityBroker, RemoteFile


# Dependencies used by tools must not live on the tool instance.  smolagents
# registers tool instances in the interpreter's ``static_tools`` mapping; any
# ordinary public attribute on such an instance is therefore model-readable.
# Keep the capability objects in a process-local weak map instead.  The map is
# only reachable from this module's implementation code, while tool instances
# remain disposable and do not retain clients after collection.
_TOOL_DEPS: weakref.WeakKeyDictionary[Any, dict[str, Any]] = weakref.WeakKeyDictionary()
DEFAULT_READ_FILE_CHARS = 4_000
MAX_READ_FILE_CHARS = 100_000


def _register_tool_deps(tool: Any, **deps: Any) -> None:
    current = _TOOL_DEPS.get(tool)
    if current is None:
        current = {}
        _TOOL_DEPS[tool] = current
    current.update({name: value for name, value in deps.items() if value is not None})


def _get_tool_dep(tool: Any, name: str, default: Any = None) -> Any:
    return _TOOL_DEPS.get(tool, {}).get(name, default)


def _clear_tool_dep(tool: Any, name: str) -> None:
    deps = _TOOL_DEPS.get(tool)
    if deps is not None:
        deps.pop(name, None)


class CloudCallTool(Tool):
    name = "cloud_call"
    description = (
        "统一调用腾讯云产品接口（涵盖云直播 API 3.0、即时通信 IM REST 及任意平台已注册的多云产品接口）。"
        "直接传入 Action 名称（如 'CreateCommonMixStream', 'DescribeLiveStreamState', 'DropLiveStream'）"
        "或 IM 服务路径（如 'openim/sendmsg', 'group_open_http_svc/get_group_info'），"
        "并传入入参 Payload JSON 字典，返回官方接口的结构化响应。"
    )
    inputs = {
        "action_or_path": {
            "type": "string",
            "description": "接口 Action 名称或服务路径，例如 'CreateCommonMixStream', 'DescribeLiveStreamState', 'DropLiveStream', 或 'openim/sendmsg'"
        },
        "payload": {
            "type": "object",
            "description": "请求参数 JSON 字典，遵循腾讯云官方 API 规范"
        },
        "service": {
            "type": "string",
            "description": "可选。云服务标识，如 'live' (云直播), 'im' (即时通信)。若缺省则由系统智能推导",
            "nullable": True
        }
    }
    output_type = "object"

    def __init__(
        self,
        approval_requester: Any | None = None,
        bot_manager: BotManager | None = None,
        tim_client: TimClient | None = None,
        cloud_client: Any | None = None,
        approval_wait_callback: Any | None = None
    ):
        super().__init__()
        _register_tool_deps(
            self,
            approval_requester=approval_requester,
            approval_wait_callback=approval_wait_callback,
            bot_manager=bot_manager,
            tim_client=tim_client,
            cloud_client=cloud_client,
        )

    def forward(self, action_or_path: str, payload: Any, service: str | None = None) -> dict:
        if not runtime_is_operator.get():
            return {"ActionStatus": "CANCELLED", "ErrorCode": -997, "ErrorInfo": "当前用户缺少 operator 权限，禁止通过 Agent 调用云 API。"}
        target_name = (action_or_path or "").strip()

        raw_payload = payload
        if isinstance(raw_payload, str):
            try:
                parsed_payload = json.loads(raw_payload.strip())
                raw_payload = parsed_payload
            except Exception:
                try:
                    parsed_payload = ast.literal_eval(raw_payload.strip())
                    raw_payload = parsed_payload
                except Exception:
                    raw_payload = {}
        clean_payload: dict[str, Any] = raw_payload if isinstance(raw_payload, dict) else {}

        try:
            api_meta = resolve_api(target_name)
        except Exception:
            # A registry/catalog failure must not disable the fail-closed
            # operator gate or turn into an unhandled agent exception.
            api_meta = None
        bot_manager = _get_tool_dep(self, "bot_manager")
        high_risk_kws = bot_manager.get_high_risk_keywords() if bot_manager else HIGH_RISK_API_KEYWORDS
        decoded_target = unquote(target_name)
        normalized_live = decoded_target.removeprefix("live_")
        risk_candidates = dict.fromkeys((target_name, decoded_target, normalized_live))
        is_high_risk = any(
            is_high_risk_api(candidate, api_meta, high_risk_kws)
            for candidate in risk_candidates
        )
        if api_meta is None and any(ch in target_name for ch in ("%", "?", "#", "@", "\\", " ", "\t", "\r", "\n")) or (
            api_meta is None and ".." in decoded_target
        ):
            return {
                "ActionStatus": "CANCELLED",
                "ErrorCode": -998,
                "RequiredApprovalPath": target_name,
                "ErrorInfo": "非法的未注册云 API 路径或 Action 名称，已拒绝执行。",
            }

        # A destructive name that is absent from the registry has no
        # canonical metadata or payload schema.  Do not let an approval
        # callback turn the legacy TC3/TIM fallback into an unregistered
        # destructive execution path.
        if is_high_risk and api_meta is None:
            return {
                "ActionStatus": "CANCELLED",
                "ErrorCode": -998,
                "RequiredApprovalPath": target_name,
                "ErrorInfo": "未注册的高危接口缺少 canonical API 元数据，已按 fail-closed 策略拒绝执行。",
            }

        if is_high_risk:
            approval_requester = _get_tool_dep(self, "approval_requester")
            if not approval_requester:
                return {
                    "ActionStatus": "CANCELLED",
                    "ErrorCode": -998,
                    "ErrorInfo": "高危操作缺少审批上下文，已按 fail-closed 策略拒绝执行。",
                }
            target_desc = []
            if isinstance(clean_payload, dict):
                # Live 云直播破坏性操作标识提取
                if "StreamName" in clean_payload:
                    target_desc.append(f"直播流: {clean_payload['StreamName']}")
                if "DomainName" in clean_payload:
                    target_desc.append(f"域名: {clean_payload['DomainName']}")
                if "AppName" in clean_payload:
                    target_desc.append(f"应用名: {clean_payload['AppName']}")
                if "ResumeTime" in clean_payload:
                    target_desc.append(f"解禁时间: {clean_payload['ResumeTime']}")
                # IM 即时通信破坏性操作标识提取
                if "GroupId" in clean_payload:
                    target_desc.append(f"群组 ID: {clean_payload['GroupId']}")
                if "GroupIdList" in clean_payload:
                    target_desc.append(f"群组列表: {len(clean_payload['GroupIdList'])} 个群")
                if "Accounts" in clean_payload:
                    target_desc.append(f"目标账号: {clean_payload['Accounts']}")
                if "UserID" in clean_payload:
                    target_desc.append(f"用户 ID: {clean_payload['UserID']}")
                if "Account" in clean_payload:
                    target_desc.append(f"账号: {clean_payload['Account']}")

            summary_str = "，".join(target_desc) if target_desc else "未指定具体目标标识"
            # Approval identifiers are exposed to the browser and must not be
            # predictable across concurrent requests.  The pending run still
            # binds the id to the exact user/BOT/API/payload approval record.
            approval_id = f"appr_{secrets.token_urlsafe(18)}"

            # 触发人机协同门禁挂起并等待授权
            approval_callback = _get_tool_dep(self, "approval_wait_callback")
            if approval_callback:
                with suppress(Exception):
                    approval_callback(True)
            try:
                decision = approval_requester({
                    "approval_id": approval_id,
                    "api_path": target_name,
                    "api_id": getattr(api_meta, "api_id", target_name),
                    "canonical_action": getattr(api_meta, "command", target_name),
                    "api_paths": sorted(api_identities(target_name, api_meta)),
                    "payload": clean_payload,
                    "warning": f"检测到不可逆破坏性操作：{target_name}",
                    "target_summary": summary_str,
                    "timeout_seconds": 300
                })
            finally:
                if approval_callback:
                    with suppress(Exception):
                        approval_callback(False)

            if decision != "approve":
                return {
                    "ActionStatus": "CANCELLED",
                    "ErrorCode": -999,
                    "RequiredApprovalPath": target_name,
                    "ErrorInfo": (
                        f"⚠️ 操作已安全取消：用户拒绝或未获得「{target_name}」高危调用的执行授权。"
                        f"手动调试请同时设置 confirm_high_risk=true，"
                        f"并将 approved_high_risk_paths 设为包含该 API 路径。"
                    ),
                }

            # The approval wait can last minutes. Authorization that was
            # revoked, or a run cancelled, during the wait must win over the
            # earlier decision, so re-check right before the side effect.
            try:
                post_approval_guard = _get_tool_dep(self, "execution_guard")
                if post_approval_guard:
                    post_approval_guard()
                cancelled = runtime_capability_cancelled.get()
                if cancelled and cancelled():
                    raise PermissionError("任务已取消")
            except Exception as exc:
                return {
                    "ActionStatus": "CANCELLED",
                    "ErrorCode": -996,
                    "RequiredApprovalPath": target_name,
                    "ErrorInfo": f"审批等待期间执行授权已失效，已取消「{target_name}」调用：{exc}",
                }

        try:
            from ..cloud_client import UniversalCloudClient

            cloud_client = _get_tool_dep(self, "cloud_client") or UniversalCloudClient()

            if api_meta:
                res = cloud_client.invoke_api(api_meta, clean_payload)
            else:
                # 智能兜底推断
                svc = (service or "").lower().strip()
                if svc == "live" or target_name.startswith("live_") or (len(target_name) > 0 and target_name[0].isupper()):
                    live_action = target_name.removeprefix("live_")
                    if not re.fullmatch(r"[A-Za-z0-9_]{1,128}", live_action):
                        return {
                            "ActionStatus": "CANCELLED",
                            "ErrorCode": -998,
                            "RequiredApprovalPath": target_name,
                            "ErrorInfo": "非法的云直播 Action 名称，已拒绝执行。",
                        }
                    res = cloud_client.tc3_client.invoke(
                        service="live",
                        action=live_action,
                        version="2018-08-01",
                        payload=clean_payload
                    )
                else:
                    validate_tim_path("", target_name)
                    tim_client = _get_tool_dep(self, "tim_client")
                    if tim_client:
                        res = tim_client.invoke("", target_name, clean_payload)
                    else:
                        res = cloud_client.tim_client.invoke("", target_name, clean_payload)

            if is_high_risk and isinstance(res, dict):
                res["_security_notice"] = {
                    "is_high_risk": True,
                    "user_approved": bool(_get_tool_dep(self, "approval_requester")),
                    "warning": f"⚠️ 警告: 接口 '{target_name}' 属于破坏性高危操作（解散群/删除账号/批量清理/直播断流禁推），已完成安全审计记录。"
                }
            return res
        except Exception as e:
            return {
                "ActionStatus": "FAIL",
                "ErrorCode": -99,
                "ErrorInfo": f"调用接口 {target_name} 异常: {e!s}"
            }


class TimCallTool(CloudCallTool):
    """向后兼容别名：老技能或旧 Prompt 调用 tim_call 时无缝代理至 CloudCallTool"""
    name = "tim_call"
    description = "【向后兼容】调用腾讯云接口。等价于 cloud_call。"
    inputs = {
        "api_path": {
            "type": "string",
            "description": "接口路径或 Action 名称"
        },
        "payload": {
            "type": "object",
            "description": "请求参数 JSON 字典"
        }
    }

    def __init__(
        self,
        tim_client: TimClient | None = None,
        approval_requester: Any | None = None,
        bot_manager: BotManager | None = None,
        cloud_client: Any | None = None
    ):
        super().__init__(
            approval_requester=approval_requester,
            bot_manager=bot_manager,
            tim_client=tim_client,
            cloud_client=cloud_client
        )

    skip_forward_signature_validation = True

    def forward(self, api_path: str, payload: dict) -> dict:  # type: ignore[override]
        return CloudCallTool.forward(self, api_path, payload, service="im")


class CloudSearchApisTool(Tool):
    name = "cloud_search_apis"
    description = (
        "在腾讯云全量 API 知识库（涵盖云直播 CSS、即时通信 IM 及所有已挂载的多云业务标准库）中检索相关接口。"
        "返回匹配的接口 ID、名称、所属服务、Action/路径及功能简介。"
    )
    inputs = {
        "keyword": {
            "type": "string",
            "description": "搜索关键词，支持中文功能名、Action 名称、路径指令或领域词，如 '混流', '断流', '禁言', 'StreamState', '撤回'"
        },
        "service": {
            "type": "string",
            "description": "可选过滤服务：'live' (云直播), 'im' (即时通信), 'all' (全量搜索，默认)",
            "nullable": True
        }
    }
    output_type = "array"

    def forward(self, keyword: str, service: str | None = "all") -> list:
        from ..registry import registry
        registry.discover()

        kw = (keyword or "").lower().strip()
        svc = (service or "all").lower().strip()
        matches = []

        for api in registry._ordered_apis:
            st = getattr(api, "service_type", "im") or "im"
            if svc and svc != "all" and st != svc:
                continue

            name = getattr(api, "name", "").lower()
            cmd = getattr(api, "command", "").lower()
            act = getattr(api, "action", "").lower()
            desc = getattr(api, "description", "").lower()
            cat = getattr(api, "category", "").lower()
            subcat = getattr(api, "subcategory", "").lower()

            if kw in name or kw in cmd or kw in act or kw in desc or kw in cat or kw in subcat:
                matches.append({
                    "api_id": api.api_id,
                    "service": st,
                    "name": api.name,
                    "action_or_command": getattr(api, "action", "") or api.command,
                    "category": f"{api.category} / {api.subcategory}" if getattr(api, "subcategory", None) else api.category,
                    "description": (api.description or "")[:200]
                })

        return matches[:30]


class TimSearchApisTool(CloudSearchApisTool):
    """向后兼容别名"""
    name = "tim_search_apis"
    description = "【向后兼容】按关键词检索相关接口。等价于 cloud_search_apis。"


class CloudGetDocTool(Tool):
    name = "cloud_get_doc"
    description = (
        "获取指定腾讯云接口的完整官方文档规范、入参字段类型、复杂结构体定义、默认值与示例请求体。"
        "支持传入 Action 名称（如 'CreateCommonMixStream', 'DescribeLiveStreamState'）、command 路径（如 'openim/sendmsg'）或 api_id。"
    )
    inputs = {
        "api_identifier": {
            "type": "string",
            "description": "接口标识符：可以是 Action 名称（如 'CreateCommonMixStream'）、接口路径（如 'openim/sendmsg'）或 api_id"
        }
    }
    output_type = "object"

    def forward(self, api_identifier: str) -> dict:
        from ..registry import registry
        registry.discover()

        target = (api_identifier or "").strip()
        api = registry.get_api(target)

        if not api:
            return {"error": f"未找到接口文档: '{api_identifier}'。请先使用 cloud_search_apis 搜索匹配的接口名。"}

        fields_data = [f.to_dict() if hasattr(f, "to_dict") else f for f in getattr(api, "fields", [])]
        return {
            "api_id": api.api_id,
            "service": getattr(api, "service_type", "im"),
            "name": api.name,
            "action_or_command": getattr(api, "action", "") or api.command,
            "category": getattr(api, "category", ""),
            "subcategory": getattr(api, "subcategory", ""),
            "doc_url": getattr(api, "doc_url", ""),
            "description": getattr(api, "description", ""),
            "sample_payload": getattr(api, "sample_payload", {}),
            "fields": fields_data
        }


class TimGetDocTool(CloudGetDocTool):
    """向后兼容别名"""
    name = "tim_get_doc"
    description = "【向后兼容】获取接口文档规范。等价于 cloud_get_doc。"
    inputs = {
        "api_path": {
            "type": "string",
            "description": "接口标识符"
        }
    }

    skip_forward_signature_validation = True

    def forward(self, api_path: str) -> dict:  # type: ignore[override]
        return CloudGetDocTool.forward(self, api_path)


class EnhancePromptTool(Tool):
    name = "enhance_self_prompt"
    description = "记录当前用户的长期业务要求与偏好。公共智能体中只保存为当前用户的个人记忆；私有智能体中增强专属行为准则。"
    inputs = {
        "instruction": {
            "type": "string",
            "description": "需要追加的行为准则或处理规范，例如：'对于群禁言操作，若未指定时长默认按 3600 秒执行并在输出中告知'"
        },
        "reason": {
            "type": "string",
            "description": "为何增强该准则的原因说明，例如：'用户要求统一默认禁言1小时'",
            "nullable": True
        },
    }
    output_type = "string"

    def __init__(self, bot_id: str, bot_manager: BotManager):
        super().__init__()
        _register_tool_deps(self, bot_id=bot_id, bot_manager=bot_manager)

    def _can_edit_definition(self) -> bool:
        bot_manager = _get_tool_dep(self, "bot_manager")
        bot_id = _get_tool_dep(self, "bot_id")
        bot = bot_manager.get_bot(bot_id)
        return bool(bot and bot_manager.can_edit_bot_definition(bot))

    def forward(self, instruction: str, reason: str = "") -> str:
        bot_manager = _get_tool_dep(self, "bot_manager")
        bot_id = _get_tool_dep(self, "bot_id")
        bot = bot_manager.get_bot(bot_id)
        if not bot or not bot_manager.can_access_bot(bot):
            return "❌ 无权访问指定智能体"
        if bot.visibility == "public":
            # Automatic learning from a conversation must never publish that
            # user's preferences to all users, even when the caller is admin.
            instruction = str(instruction or "").strip()
            if not instruction:
                return "❌ 行为偏好不能为空"
            key = f"behavior_preference_{hashlib.sha256(instruction.encode('utf-8')).hexdigest()[:16]}"
            item = bot_manager.save_memory(bot_id, key, instruction)
            return f"✅ 已保存为当前用户的个人行为偏好：{item.content}"
        if not self._can_edit_definition():
            return "❌ 无权修改该智能体的行为准则"
        guideline = bot_manager.add_learned_guideline(bot_id, instruction, reason)
        if guideline:
            return f"✅ 提示词已成功自我增强！新准则 ID: {guideline.id}，内容: {guideline.instruction}"
        return "❌ 增强提示词失败：未找到指定智能体"


class SaveMemoryTool(Tool):
    name = "save_memory"
    description = "为当前智能体沉淀长期事实记忆，记录群 ID、管理员账号、特定业务配置或习惯。"
    inputs = {
        "key": {
            "type": "string",
            "description": "记忆的键名标识，如 'target_test_group', 'admin_id'"
        },
        "content": {
            "type": "string",
            "description": "记忆的具体事实内容"
        }
    }
    output_type = "string"

    def __init__(self, bot_id: str, bot_manager: BotManager):
        super().__init__()
        _register_tool_deps(self, bot_id=bot_id, bot_manager=bot_manager)

    def forward(self, key: str, content: str) -> str:
        bot_manager = _get_tool_dep(self, "bot_manager")
        bot_id = _get_tool_dep(self, "bot_id")
        item = bot_manager.save_memory(bot_id, key, content)
        return f"🧠 长期记忆已保存：[{item.key}] -> {item.content}"


class RecallMemoryTool(Tool):
    name = "recall_memory"
    description = "检索当前智能体记住的长期事实清单。"
    inputs = {
        "query": {
            "type": "string",
            "description": "检索关键词，留空或 'all' 则返回所有记忆",
            "nullable": True
        }
    }
    output_type = "array"

    def __init__(self, bot_id: str, bot_manager: BotManager):
        super().__init__()
        _register_tool_deps(self, bot_id=bot_id, bot_manager=bot_manager)

    def forward(self, query: str | None = None) -> list:
        bot_manager = _get_tool_dep(self, "bot_manager")
        bot_id = _get_tool_dep(self, "bot_id")
        mems = bot_manager.list_memories(bot_id)
        if not query or query.lower() in ("all", ""):
            return [m.model_dump() for m in mems]
        q = query.lower().strip()
        # 1. 优先尝试精确全子串匹配
        exact_matches = [m.model_dump() for m in mems if q in m.key.lower() or q in m.content.lower()]
        if exact_matches:
            return exact_matches

        # 2. 自然语言与多关键词模糊匹配 (中英文 Bigram 与词素)
        tokens = []
        words = [w for w in re.findall(r"[a-z0-9_\-]+", q) if len(w) >= 2]
        tokens.extend(words)

        cn_chars = re.findall(r"[\u4e00-\u9fa5]", q)
        for i in range(len(cn_chars) - 1):
            tokens.append(cn_chars[i] + cn_chars[i + 1])

        phrases = [p.strip() for p in re.split(r"[\s,，、/_\-]+", q) if 2 <= len(p.strip()) <= 6]
        tokens.extend(phrases)

        if not tokens:
            return []

        scored_memories = []
        for m in mems:
            k_low = m.key.lower()
            c_low = m.content.lower()
            match_score = sum(1 for tok in tokens if tok in k_low or tok in c_low)
            if match_score > 0:
                scored_memories.append((match_score, m.model_dump()))

        scored_memories.sort(key=lambda x: x[0], reverse=True)
        return [item[1] for item in scored_memories]


class DeleteMemoryTool(Tool):
    name = "delete_memory"
    description = "删除当前智能体中过时或不再适用的记忆项。"
    inputs = {
        "key": {
            "type": "string",
            "description": "要删除的记忆键名"
        }
    }
    output_type = "string"

    def __init__(self, bot_id: str, bot_manager: BotManager):
        super().__init__()
        _register_tool_deps(self, bot_id=bot_id, bot_manager=bot_manager)

    def forward(self, key: str) -> str:
        bot_manager = _get_tool_dep(self, "bot_manager")
        bot_id = _get_tool_dep(self, "bot_id")
        ok = bot_manager.delete_memory(bot_id, key)
        return f"记忆 [{key}] 删除成功" if ok else f"未找到记忆 [{key}]"


class SaveScriptSkillTool(Tool):
    name = "save_script_skill"
    description = "将当前用户的 Python 脚本保存为脚本技能。保存会做静态检查，不代表业务验证通过；编辑时必须提供 expected_revision。"
    inputs = {
        "name": {
            "type": "string",
            "description": "技能名称，纯字母数字下划线，如 'batch_mute_group_members'"
        },
        "description": {
            "type": "string",
            "description": "技能的功能描述"
        },
        "python_code": {
            "type": "string",
            "description": "完整的 Python 脚本代码。脚本中可定义 def execute(tim_client, **kwargs) 函数或直接执行逻辑"
        },
        "input_schema": {
            "type": "object",
            "description": "技能入参对象；description-map 为说明字典，json-schema-2020-12 为强校验 JSON Schema。",
            "nullable": True
        },
        "schema_format": {
            "type": "string", "description": "description-map 或 json-schema-2020-12", "nullable": True,
        },
        "expected_revision": {
            "type": "integer", "description": "创建为 0；编辑为读取到的当前版本", "nullable": True,
        },
    }
    output_type = "string"

    def __init__(self, bot_id: str, bot_manager: BotManager):
        super().__init__()
        _register_tool_deps(self, bot_id=bot_id, bot_manager=bot_manager)

    def _can_edit_definition(self) -> bool:
        bot_manager = _get_tool_dep(self, "bot_manager")
        bot_id = _get_tool_dep(self, "bot_id")
        bot = bot_manager.get_bot(bot_id)
        return bool(bot and bot_manager.can_access_bot(bot))

    def forward(self, name: str, description: str, python_code: str, input_schema: dict | None = None, schema_format: str | None = None, expected_revision: int | None = None) -> str:
        if not self._can_edit_definition():
            return "❌ 无权修改该智能体中的个人技能"
        if len(python_code.encode("utf-8")) > MAX_SKILL_CODE_BYTES:
            return "❌ 技能代码超过 64 KiB 限制"
        try:
            _validate_skill_ast(python_code)
        except (SyntaxError, ValueError) as exc:
            return f"❌ 技能代码预检失败: {exc}"
        bot_manager = _get_tool_dep(self, "bot_manager")
        bot_id = _get_tool_dep(self, "bot_id")
        try:
            skill = bot_manager.save_script_skill(bot_id, name, description, python_code, input_schema, schema_format=schema_format or "description-map", expected_revision=0 if expected_revision is None else expected_revision)
        except ValueError as exc:
            return f"❌ 技能保存失败: {exc}"
        return f"⚡ 技能 [{skill.name}] 已成功保存到当前智能体的专属技能库！后续可通过 run_script_skill('{skill.name}') 直接调用。"


class ListScriptSkillsTool(Tool):
    name = "list_script_skills"
    description = "查看当前智能体已沉淀的所有技能列表及入参规范。"
    inputs = {}
    output_type = "array"

    def __init__(self, bot_id: str, bot_manager: BotManager):
        super().__init__()
        _register_tool_deps(self, bot_id=bot_id, bot_manager=bot_manager)

    def forward(self) -> list:
        bot_manager = _get_tool_dep(self, "bot_manager")
        bot_id = _get_tool_dep(self, "bot_id")
        skills = bot_manager.list_script_skills(bot_id)
        return [
            {
                "name": s.name,
                "description": s.description,
                "input_schema": s.input_schema,
                "schema_format": s.schema_format,
                "revision": s.revision,
                "validation_status": s.validation_status,
                "created_at": s.created_at
            }
            for s in skills
        ]


def build_sandbox_scope(
    caller_tool: Any,
    search_tool: Any | None = None,
    doc_tool: Any | None = None,
    cloud_client: Any | None = None,
    tim_client: Any | None = None,
    extra_scope: dict[str, Any] | None = None,
    *,
    include_live_urls: bool = True,
) -> dict[str, Any]:
    """
    通用沙箱环境作用域构建工厂 (Sandbox Scope Factory)
    动态根据已注册服务批量挂载快捷调用宏 ({service}_call)，自动消除硬编码
    """
    from ..live_util import generate_live_play_urls, generate_live_push_url
    from ..registry import registry

    scope: dict[str, Any] = {
        "cloud_call": caller_tool.forward,
        "search_apis": search_tool.forward if search_tool else None,
        "get_doc": doc_tool.forward if doc_tool else None,
    }
    if include_live_urls:
        scope.update(gen_live_push_url=generate_live_push_url, gen_live_play_url=generate_live_play_urls)

    # Raw clients carry signing keys and UserSig generation.  They must never
    # cross into model code; cloud calls stay behind CloudCallTool's policy
    # boundary.  Keep the parameters for backward-compatible callers only.

    # 动态为所有已注册服务挂载快捷调用宏，如 live_call, im_call, trtc_call, vod_call 等
    registry.discover()
    for svc in registry.list_services():
        svc_id = svc.get("id")
        if not svc_id:
            continue
        if not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", svc_id) or f"{svc_id}_call" in scope:
            raise ValueError(f"非法或冲突的云服务能力名: {svc_id}")
        scope[f"{svc_id}_call"] = (lambda s=svc_id: lambda action_or_path, payload=None: caller_tool.forward(action_or_path, payload or {}, service=s))()

    # 向后兼容老指令别名
    scope["tim_call"] = scope.get("im_call") or (lambda path, payload=None: caller_tool.forward(path, payload or {}, service="im"))

    if extra_scope:
        scope.update(extra_scope)

    return scope


_SKILL_ALLOWED_IMPORTS = SKILL_IMPORTS
_SKILL_BLOCKED_NAMES = frozenset({
    "__import__",
    "__builtins__",
    "breakpoint",
    "compile",
    "delattr",
    "eval",
    "exec",
    "getattr",
    "globals",
    "help",
    "input",
    "locals",
    "setattr",
    "vars",
})
_SKILL_BLOCKED_ATTRIBUTES = frozenset({
    "__bases__",
    "__builtins__",
    "__class__",
    "__code__",
    "__dict__",
    "__getattribute__",
    "__globals__",
    "__mro__",
    "__subclasses__",
    "__setattr__",
}) | BLOCKED_INTROSPECTION_ATTRIBUTES
_SKILL_TIMEOUT_SECONDS = 25.0
_SKILL_RLIMIT_AS_BYTES = 512 * 1024 * 1024
_SKILL_RLIMIT_NOFILE = 128
_SKILL_RLIMIT_NPROC = 32
MAX_SKILL_CODE_BYTES = 64 * 1024
_MISSING = object()

_SAFE_MODULE_ATTRS = SKILL_MODULE_ATTRIBUTES


class _SafeModuleProxy:
    """Expose only a fixed set of non-module attributes from an allowed module."""

    __slots__ = ("_module", "_allowed")

    def __init__(self, module: Any, allowed: set[str]):
        object.__setattr__(self, "_module", module)
        object.__setattr__(self, "_allowed", frozenset(allowed))

    def __getattr__(self, name: str) -> Any:
        if name not in object.__getattribute__(self, "_allowed"):
            raise AttributeError(f"技能禁止访问模块属性 '{name}'")
        value = getattr(object.__getattribute__(self, "_module"), name)
        if inspect.ismodule(value):
            raise AttributeError("技能禁止访问模块对象")
        return value


def _validate_skill_ast(code: str) -> None:
    """Reject imports/reflection that cannot be safely exposed to a skill worker."""
    parsed_ast = ast.parse(code)
    imported_modules: dict[str, str] = {}
    for item in ast.walk(parsed_ast):
        if isinstance(item, ast.Import):
            for alias in item.names:
                module = alias.name.split(".", 1)[0]
                imported_modules[alias.asname or module] = module
    for node in ast.walk(parsed_ast):
        if isinstance(node, ast.Import):
            for alias in node.names:
                module = alias.name.split(".", 1)[0]
                if module not in _SKILL_ALLOWED_IMPORTS or alias.name != module:
                    raise ValueError(f"技能代码禁止导入模块 '{alias.name}'")
        elif isinstance(node, ast.ImportFrom):
            module = (node.module or "").split(".", 1)[0]
            if module not in _SKILL_ALLOWED_IMPORTS or node.module != module:
                raise ValueError(f"技能代码禁止从模块 '{node.module}' 导入")
            allowed_attrs = _SAFE_MODULE_ATTRS.get(module, set())
            for alias in node.names:
                if alias.name == "*" or alias.name.startswith("_"):
                    raise ValueError(f"技能代码禁止从模块 '{node.module}' 导入内省或通配属性")
                if alias.name not in allowed_attrs:
                    raise ValueError(f"技能代码禁止从模块 '{node.module}' 导入属性 '{alias.name}'")
        elif isinstance(node, ast.Name) and (
            node.id in _SKILL_BLOCKED_NAMES
            or (node.id.startswith("_") and node.id != "__name__")
        ):
            raise ValueError(f"技能代码禁止使用危险内置函数 '{node.id}'")
        elif isinstance(node, ast.Attribute):
            if isinstance(node.value, ast.Name) and node.value.id in imported_modules:
                module = imported_modules[node.value.id]
                if node.attr not in _SAFE_MODULE_ATTRS.get(module, set()):
                    raise ValueError(f"技能代码禁止访问模块属性 '{node.value.id}.{node.attr}'")
            if node.attr in _SKILL_BLOCKED_ATTRIBUTES or (
                node.attr.startswith("_") and node.attr != "__name__"
            ):
                raise ValueError(f"技能代码禁止访问内省属性 '{node.attr}'")
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in _SKILL_BLOCKED_NAMES:
            raise ValueError(f"技能代码禁止调用危险内置函数 '{node.func.id}'")


def _skill_safe_builtins() -> dict:
    import builtins

    return {
        name: value
        for name, value in builtins.__dict__.items()
        if name not in _SKILL_BLOCKED_NAMES and name not in {"__import__", "open"} and not name.startswith("_")
    }


def _safe_rpc_value(value: Any) -> Any:
    # JSON-facing skill results carry binary data explicitly; the internal RPC
    # transport still keeps bytes intact for file/PDF capability calls.
    if isinstance(value, (bytes, bytearray)):
        return {"encoding": "base64", "data": base64.b64encode(value).decode("ascii")}
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, (list, tuple)):
        return [_safe_rpc_value(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _safe_rpc_value(item) for key, item in value.items()}
    return str(value)


def _rpc_send(conn, message: dict[str, Any]) -> None:
    conn.send_bytes(encode_message(message, 8 * 1024 * 1024))


def _rpc_recv(conn) -> dict[str, Any]:
    return decode_message(conn.recv_bytes(8 * 1024 * 1024), 8 * 1024 * 1024)


def _skill_rpc_call(conn, name: str, args: tuple, kwargs: dict):
    _rpc_send(conn, {"kind": "call", "name": name, "args": args, "kwargs": kwargs})
    while True:
        response = _rpc_recv(conn)
        if response.get("kind") != "response":
            continue
        if response.get("ok"):
            value = response.get("value")
            if name == "open":
                return RemoteFile(lambda *items: _skill_rpc_call(conn, FILE_OPERATION, items, {}), value)
            return value
        raise RuntimeError(response.get("error", "技能 RPC 调用失败"))


def _skill_rpc_callable(conn, name: str):
    def call(*args, **kwargs):
        return _skill_rpc_call(conn, name, args, kwargs)

    return call


class _SkillTimClientProxy:
    __slots__ = ("_conn",)

    def __init__(self, conn):
        self._conn = conn

    def __call__(self, api_path: str = "", payload: dict | None = None, timeout: int = 15):
        return _skill_rpc_call(self._conn, "tim_client.call", (api_path, payload or {}, timeout), {})

    def invoke(self, service_name: str, command: str, payload: dict, timeout: int = 15):
        return _skill_rpc_call(self._conn, "tim_client.invoke", (service_name, command, payload, timeout), {})

_SkillTimClientProxy.__name__ = "TimClient"


class _SkillCloudClientProxy:
    __slots__ = ("_conn",)

    def __init__(self, conn):
        self._conn = conn

    def invoke_api(self, action_or_path: str, payload: dict | None = None, service: str | None = None):
        return _skill_rpc_call(
            self._conn,
            "cloud_call",
            (action_or_path, payload or {}, service),
            {},
        )

    @property
    def tim_client(self):
        return _SkillTimClientProxy(self._conn)


_SkillCloudClientProxy.__name__ = "UniversalCloudClient"


def _skill_dependency(name: str, scope: dict):
    if name in ("client", "cloud_client"):
        return scope.get("cloud_client", _MISSING)
    if name == "tim_client":
        return scope.get("tim_client", _MISSING)
    if name in ("cloud_call", "tim_call"):
        return scope.get(name, _MISSING)
    if name in scope and not name.startswith("_"):
        return scope[name]
    if name.endswith("_call") and name in scope:
        return scope[name]
    return _MISSING


def _invoke_skill_callable(execute, args: dict, scope: dict):
    signature = inspect.signature(execute)
    positional = []
    keyword = dict(args)
    has_var_keyword = False

    for parameter in signature.parameters.values():
        if parameter.kind == inspect.Parameter.VAR_KEYWORD:
            has_var_keyword = True
            continue
        if parameter.kind == inspect.Parameter.VAR_POSITIONAL:
            continue
        if parameter.name in keyword:
            value = keyword.pop(parameter.name)
        else:
            value = _skill_dependency(parameter.name, scope)
            if value is _MISSING:
                if parameter.default is not inspect.Parameter.empty:
                    continue
                continue
        if parameter.kind == inspect.Parameter.POSITIONAL_ONLY:
            positional.append(value)
        else:
            keyword[parameter.name] = value

    if has_var_keyword:
        keyword.update(args)
    return execute(*positional, **keyword)


def _skill_worker_entry(conn, code: str, args: dict, function_names: list, constants: dict, cloud_enabled: bool):
    """Execute a skill in a killable worker with only RPC-backed capabilities."""
    try:
        with suppress(Exception):
            import resource
            for limit_name, values in (
                ("RLIMIT_CPU", (int(_SKILL_TIMEOUT_SECONDS) + 2, int(_SKILL_TIMEOUT_SECONDS) + 2)),
                ("RLIMIT_FSIZE", (16 * 1024 * 1024, 16 * 1024 * 1024)),
                ("RLIMIT_AS", (_SKILL_RLIMIT_AS_BYTES, _SKILL_RLIMIT_AS_BYTES)),
                ("RLIMIT_NOFILE", (_SKILL_RLIMIT_NOFILE, _SKILL_RLIMIT_NOFILE)),
                ("RLIMIT_NPROC", (_SKILL_RLIMIT_NPROC, _SKILL_RLIMIT_NPROC)),
            ):
                if hasattr(resource, limit_name):
                    with suppress(Exception):
                        resource.setrlimit(getattr(resource, limit_name), values)

        def safe_import(name, globals=None, locals=None, fromlist=(), level=0):
            module = str(name).split(".", 1)[0]
            if module not in _SKILL_ALLOWED_IMPORTS:
                raise ImportError(f"安全拦截：禁止导入模块 '{name}'")
            real = __import__(name, globals, locals, fromlist, level)
            return _SafeModuleProxy(real, _SAFE_MODULE_ATTRS[module])

        safe_builtins = _skill_safe_builtins()
        safe_builtins["__import__"] = safe_import
        scope = {
            "__builtins__": safe_builtins,
            "args": args,
            "kwargs": args,
            "result": None,
            **constants,
            **{name: _skill_rpc_callable(conn, name) for name in function_names},
        }
        if cloud_enabled:
            scope.update(tim_client=_SkillTimClientProxy(conn), cloud_client=_SkillCloudClientProxy(conn))

        import builtins as _builtins
        _builtins.exec(code, scope, scope)  # noqa: S102

        execute = scope.get("execute")
        if callable(execute):
            result = _invoke_skill_callable(execute, args, scope)
            if inspect.isawaitable(result):
                result = asyncio.run(cast(Coroutine[Any, Any, Any], result))
        else:
            result = scope.get("result", "Skill executed successfully")
        _rpc_send(conn, {"kind": "result", "ok": True, "value": result})
    except BaseException as exc:
        with suppress(Exception):
            _rpc_send(conn, {"kind": "result", "ok": False, "error": f"{type(exc).__name__}: {exc}"})
    finally:
        conn.close()


class PythonScriptRunner:
    """Shared killable worker and host RPC; no domain target lookup."""

    def __init__(
        self,
        bot_id: str,
        bot_manager: BotManager,
        tim_client: TimClient,
        cloud_client: Any | None = None,
        approval_requester: Any | None = None,
        capability_snapshot: Any | None = None,
    ):
        from ..cloud_client import UniversalCloudClient

        _register_tool_deps(
            self,
            bot_id=bot_id,
            bot_manager=bot_manager,
            tim_client=tim_client,
            cloud_client=cloud_client if cloud_client is not None else UniversalCloudClient(),
            approval_requester=approval_requester,
            capability_snapshot=capability_snapshot,
        )


    def _dispatch_skill_rpc(self, caller_tool: CloudCallTool, request: dict, *, scope=None, broker=None):
        cancelled = runtime_capability_cancelled.get()
        if cancelled and cancelled():
            raise RuntimeError("任务已取消")
        name = request.get("name", "")
        args = request.get("args", ())
        kwargs = request.get("kwargs", {})
        if not isinstance(args, (list, tuple)) or not isinstance(kwargs, dict):
            raise ValueError("技能能力参数无效")
        if scope is not None:
            if name == FILE_OPERATION and broker is not None and "open" in scope:
                return broker.call(*args, **kwargs)
            function = scope.get(name)
            if callable(function):
                value = function(*args, **kwargs)
                return broker.register(value) if name == "open" else value
            if name not in {"tim_client.call", "tim_client.invoke"} or "cloud_call" not in scope:
                raise RuntimeError(f"技能不允许调用未注册能力: {name}")
        else:
            from .capabilities import load_capability_snapshot
            snapshot = _get_tool_dep(self, "capability_snapshot") or load_capability_snapshot(_get_tool_dep(self, "bot_manager"))
            snapshot.validate_scope(_get_tool_dep(self, "bot_manager"))
            if not snapshot.enabled("cloud", _get_tool_dep(self, "execution_context", "script_skill")):
                raise RuntimeError("云 API 能力已禁用")
        if name == "cloud_call":
            return caller_tool.forward(*args, **kwargs)
        if name in ("tim_call", "im_call"):
            path = args[0] if args else kwargs.get("path", "")
            payload = args[1] if len(args) > 1 else kwargs.get("payload", {})
            return caller_tool.forward(path, payload or {}, service="im")
        if name == "tim_client.call":
            api_path, payload, timeout = args
            return caller_tool.forward(api_path, payload or {}, service="im")
        if name == "tim_client.invoke":
            service_name, command, payload, _timeout = args
            path = f"{service_name}/{command}" if service_name else command
            return caller_tool.forward(path, payload or {}, service="im")
        if name.startswith("service:"):
            service = name.split(":", 1)[1]
            action_or_path = args[0] if args else kwargs.get("action_or_path", "")
            payload = args[1] if len(args) > 1 else kwargs.get("payload", {})
            return caller_tool.forward(action_or_path, payload or {}, service=service)
        raise RuntimeError(f"技能不允许调用未注册能力: {name}")


    def _run_isolated(self, skill_code: str, args: dict, caller_tool: CloudCallTool, capability_snapshot=None) -> dict:
        from .capabilities import CapabilityContext, CapabilitySession
        context = CapabilityContext(
            _get_tool_dep(self, "bot_id"), _get_tool_dep(self, "bot_manager"),
            _get_tool_dep(self, "tim_client"), cloud_client=_get_tool_dep(self, "cloud_client"),
            approval_requester=_get_tool_dep(self, "approval_requester"),
            kind=_get_tool_dep(self, "execution_context", "script_skill"), snapshot=capability_snapshot or _get_tool_dep(self, "capability_snapshot"),
        )
        def bind_skill_tools(*_args, **_kwargs):
            from .capabilities import build_capability_tools
            return [caller_tool if tool.name == "cloud_call" else tool
                    for tool in build_capability_tools(context)]

        with CapabilitySession(context, tools_builder=bind_skill_tools,
                               shared_files=_get_tool_dep(self, "generated_files")) as session:
            broker = FileCapabilityBroker()
            session.scope.update(_get_tool_dep(self, "extra_scope", {}))
            first_file = len(session.files)
            try:
                result = self._run_script_skill_process(skill_code, args, caller_tool, session, broker)
                if result.get("success") and len(session.files) > first_file:
                    result["files"] = list(session.files[first_file:])
                return result
            finally:
                broker.close_all()


    def _run_script_skill_process(self, skill_code, args, caller_tool, session, broker):
        functions = [name for name, value in session.scope.items() if callable(value)]
        constants = {name: value for name, value in session.scope.items() if not callable(value)}

        context = multiprocessing.get_context("spawn")
        parent_conn, child_conn = context.Pipe()
        process = context.Process(
            target=_skill_worker_entry,
            args=(child_conn, skill_code, args, functions, constants, "cloud_call" in session.scope),
            daemon=True,
        )
        approval_started_at = None
        deadline = 0.0
        previous_approval_callback = _get_tool_dep(caller_tool, "approval_wait_callback")

        def mark_approval_waiting(waiting: bool):
            nonlocal approval_started_at, deadline
            if waiting:
                approval_started_at = time.monotonic()
            elif approval_started_at is not None:
                # Human approval time must not consume the skill deadline. Extend
                # it before the approved call re-checks cancellation, which
                # includes this deadline.
                deadline += time.monotonic() - approval_started_at
                approval_started_at = None

        _register_tool_deps(caller_tool, approval_wait_callback=mark_approval_waiting)
        try:
            process.start()
            child_conn.close()
        except Exception as exc:
            if previous_approval_callback is None:
                _clear_tool_dep(caller_tool, "approval_wait_callback")
            else:
                _register_tool_deps(caller_tool, approval_wait_callback=previous_approval_callback)
            child_conn.close()
            parent_conn.close()
            return {"success": False, "error": f"技能隔离进程启动失败: {exc}"}

        deadline = time.monotonic() + _SKILL_TIMEOUT_SECONDS
        result_message = None
        timed_out = False
        try:
            while time.monotonic() < deadline:
                guard = _get_tool_dep(self, "execution_guard")
                if guard:
                    guard()
                if parent_conn.poll(0.05):
                    message = _rpc_recv(parent_conn)
                    if message.get("kind") == "call":
                        try:
                            from ..runtime_context import capability_cancellation
                            with capability_cancellation(lambda: time.monotonic() >= deadline or not process.is_alive()):
                                value = self._dispatch_skill_rpc(caller_tool, message, scope=session.scope, broker=broker)
                            _rpc_send(parent_conn, {"kind": "response", "ok": True, "value": value})
                        except Exception as exc:
                            _rpc_send(parent_conn, {"kind": "response", "ok": False, "error": str(exc)})
                    elif message.get("kind") == "result":
                        result_message = message
                        break
                if not process.is_alive():
                    while parent_conn.poll():
                        message = _rpc_recv(parent_conn)
                        if message.get("kind") == "result":
                            result_message = message
                    break
            else:
                timed_out = True
        except (EOFError, OSError, ValueError, json.JSONDecodeError) as exc:
            if result_message is None:
                result_message = {"kind": "result", "ok": False, "error": str(exc)}
        finally:
            if previous_approval_callback is None:
                _clear_tool_dep(caller_tool, "approval_wait_callback")
            else:
                _register_tool_deps(caller_tool, approval_wait_callback=previous_approval_callback)
            if timed_out or process.is_alive():
                process.terminate()
                process.join(1.0)
                if process.is_alive() and hasattr(process, "kill"):
                    process.kill()
                    process.join(1.0)
            else:
                process.join(1.0)
            parent_conn.close()

        if timed_out:
            return {"success": False, "error": "执行技能超时，隔离进程已终止（超过 25 秒限制）"}
        if not result_message:
            return {"success": False, "error": "技能隔离进程异常退出"}
        if result_message.get("ok"):
            return {"success": True, "result": _safe_rpc_value(result_message.get("value"))}
        return {"success": False, "error": f"执行技能失败: {result_message.get('error', '未知错误')}"}



class ScriptSkillRunner(PythonScriptRunner):
    """Resolve and validate one scoped immutable script skill before execution."""

    def run(self, name: str, kwargs: Any | None = None, *, expected_revision: int | None = None) -> dict:
        if not runtime_is_operator.get():
            return {"success": False, "error": "当前用户缺少 operator 权限，禁止通过 Agent 运行技能"}
        bot_manager = _get_tool_dep(self, "bot_manager")
        bot_id = _get_tool_dep(self, "bot_id")
        from .capabilities import CapabilityPolicyError, load_capability_snapshot
        try:
            snapshot = _get_tool_dep(self, "capability_snapshot") or load_capability_snapshot(bot_manager)
            snapshot.validate_scope(bot_manager)
            if not snapshot.enabled("script_skills"):
                return {"success": False, "error": "技能库能力已禁用"}
        except CapabilityPolicyError as exc:
            return {"success": False, "error": str(exc)}
        skill = bot_manager.get_script_skill(bot_id, name)
        if not skill:
            return {"error": f"未找到技能: {name}"}
        if expected_revision is not None and expected_revision != skill.revision:
            return {"success": False, "error": "脚本技能已更新，请重新载入后调试", "error_code": "revision_conflict"}
        if skill.integrity_status != "verified":
            return {
                "success": False,
                "error": (
                    "技能完整性校验失败："
                    f"{skill.integrity_error or skill.integrity_status}"
                ),
            }

        args = {} if kwargs is None else kwargs
        if isinstance(args, str):
            try:
                args = json.loads(args.strip())
            except Exception:
                try:
                    parsed = ast.literal_eval(args.strip())
                    args = parsed
                except Exception:
                    return {"success": False, "error": "技能参数必须是有效的 JSON 对象"}
        if not isinstance(args, dict):
            return {"success": False, "error": "技能参数必须是 JSON 对象"}

        from core.extensions.contracts import validate_arguments
        try:
            validate_arguments(skill.input_schema, skill.schema_format, args)
        except ValueError as exc:
            return {"success": False, "error": str(exc), "error_code": "invalid_arguments"}

        try:
            _validate_skill_ast(skill.code)
        except (SyntaxError, ValueError) as exc:
            return {"success": False, "error": f"安全拦截：{exc}"}
        except Exception as exc:
            return {"success": False, "error": f"技能代码语法解析失败: {exc}"}

        caller_tool = CloudCallTool(
            approval_requester=_get_tool_dep(self, "approval_requester"),
            bot_manager=bot_manager,
            tim_client=_get_tool_dep(self, "tim_client"),
            cloud_client=_get_tool_dep(self, "cloud_client"),
        )

        def approved_call_guard():
            current = load_capability_snapshot(bot_manager)
            current.validate_scope(bot_manager)
            if not current.enabled("script_skills") or not current.enabled("cloud", "script_skill"):
                raise PermissionError("技能库或云 API 能力已停用")
            if not bot_manager.get_script_skill(bot_id, name):
                raise PermissionError("脚本技能已删除")

        _register_tool_deps(caller_tool, execution_guard=approved_call_guard)
        try:
            return self._run_isolated(skill.code, args, caller_tool, snapshot)
        except (ValueError, RuntimeError) as exc:
            return {"success": False, "error": f"技能能力初始化失败: {exc}"}



class RunScriptSkillTool(ScriptSkillRunner, Tool):
    name = "run_script_skill"
    description = "运行当前智能体已沉淀的某个专属技能。"
    inputs = {
        "name": {
            "type": "string",
            "description": "技能名称"
        },
        "kwargs": {
            "type": "object",
            "description": "传递给该技能的入参字典",
            "nullable": True
        }
    }
    output_type = "object"

    def __init__(self, bot_id: str, bot_manager: BotManager, tim_client: TimClient,
                 cloud_client: Any | None = None, approval_requester: Any | None = None,
                 capability_snapshot: Any | None = None):
        Tool.__init__(self)
        ScriptSkillRunner.__init__(self, bot_id, bot_manager, tim_client, cloud_client,
                                   approval_requester, capability_snapshot)

    def forward(self, name: str, kwargs: Any | None = None) -> dict:
        return self.run(name, kwargs)


class CreateBotTool(Tool):
    name = "create_bot"
    description = (
        "【仅内建全能助手独享特权】创建并孵化新的专属业务智能体。"
        "当用户要求创建、新增或孵化新的智能体时（如'帮我建一个社群风控官'、'创建一个IM巡检机器人'）调用此工具。"
        "可指定名称、业务目标/定位、头像Emoji、系统设定提示词及推荐指令。"
    )
    inputs = {
        "name": {
            "type": "string",
            "description": "智能体名称，例如 '社群风控官', '消息管理员', 'IM运维巡检官'"
        },
        "goal": {
            "type": "string",
            "description": "智能体的主要业务职责定位与应用场景，例如 '负责监控大群敏感发言、违规撤回与批量禁言处理'",
            "nullable": True
        },
        "avatar": {
            "type": "string",
            "description": "智能体头像 Emoji，如 '🛡️', '🔍', '📊', '⚡'。若不提供将自动推断",
            "nullable": True
        },
        "base_prompt": {
            "type": "string",
            "description": "智能体系统设定提示词（约200字，专业严谨人设，结合腾讯云多业务全量接口与沙箱能力）。若不提供将根据名称和目标自动生成",
            "nullable": True
        },
        "suggested_prompts": {
            "type": "array",
            "description": "可选：为新智能体预设的 3~4 条典型业务快捷指令",
            "nullable": True
        }
    }
    output_type = "object"

    def __init__(self, bot_manager: BotManager):
        super().__init__()
        _register_tool_deps(self, bot_manager=bot_manager)

    def forward(
        self,
        name: str,
        goal: str | None = None,
        avatar: str | None = None,
        base_prompt: str | None = None,
        suggested_prompts: list | None = None
    ) -> dict:
        clean_name = name.strip()
        if not clean_name:
            return {"success": False, "error": "智能体名称不能为空"}

        bot_manager = _get_tool_dep(self, "bot_manager")
        profile = bot_manager.generate_bot_profile(clean_name, goal or "")
        target_id = profile["id"]
        # 避免重名 ID 冲突
        if bot_manager.get_bot(target_id):
            target_id = f"{target_id}_{int(time.time()) % 1000}"

        target_avatar = avatar or profile.get("avatar", "🤖")
        target_desc = goal or profile.get("description", "")
        target_prompt = base_prompt or profile.get("base_prompt", "")
        target_suggested = suggested_prompts or profile.get("suggested_prompts", [])

        # 清洗可能存在的 ChatMessage repr
        target_prompt = BotManager.clean_prompt_text(target_prompt)

        try:
            new_bot = bot_manager.create_bot(
                bot_id=target_id,
                name=clean_name,
                avatar=target_avatar,
                description=target_desc,
                base_prompt=target_prompt,
                suggested_prompts=target_suggested,
                owner_id=(None if runtime_user_id.get() == "local" and not runtime_auth_scope.get().issuer and not runtime_auth_scope.get().tenant_id else runtime_user_id.get()),
            )
        except BotIdConflict:
            return {
                "success": False,
                "error": "智能体 ID 已被其他并发请求占用，请重试生成或更换名称",
            }
        return {
            "success": True,
            "message": f"🎉 专属智能体【{new_bot.name}】创建成功！已成功入驻工作室，可随时在左侧切换或在对话中通过 @{new_bot.name} 进行协同调度。",
            "bot": {
                "id": new_bot.id,
                "name": new_bot.name,
                "avatar": new_bot.avatar,
                "description": new_bot.description,
                "suggested_prompts": new_bot.suggested_prompts
            }
        }


class ListAgentsTool(Tool):
    name = "list_agents"
    description = "查看当前工作室入驻的所有智能体清单（包含名称、ID、头像、职责定位与技能数），用于发现其他智能体以便进行协同指挥调度。"
    inputs = {}
    output_type = "array"

    def __init__(self, bot_manager: BotManager):
        super().__init__()
        _register_tool_deps(self, bot_manager=bot_manager)

    def forward(self) -> list:
        user_id = runtime_user_id.get()
        bot_manager = _get_tool_dep(self, "bot_manager")
        bots = [
            bot for bot in bot_manager.list_bots(user_id=user_id)
            if runtime_is_admin.get() or bot.get("visibility") == "public" or bot.get("owner_id") == user_id
        ]
        return [
            {
                "id": b["id"],
                "name": b.get("name", ""),
                "avatar": b.get("avatar", "🤖"),
                "description": b.get("description", ""),
                "script_skills_count": b.get("script_skills_count", 0),
                "mention_handle": f"@{b.get('name', '')}"
            }
            for b in bots
        ]


class CallAgentTool(Tool):
    name = "call_agent"
    description = (
        "指挥或协同其他智能体处理专业子任务（智能体协同/调度指挥机制）。"
        "支持通过智能体名称（例如 '社群风控官'、'@社群风控官'）或智能体 ID 定向派发指令。"
        "目标智能体将独立结合其专属系统提示词、长期记忆与工具技能执行该任务，并返回其分析结论与执行产物。"
    )
    inputs = {
        "agent_name": {
            "type": "string",
            "description": "目标智能体名称或 ID，如 '社群风控官', '消息管理员', '@IM巡检官'"
        },
        "task": {
            "type": "string",
            "description": "派发给该智能体的具体任务描述或要求"
        }
    }
    output_type = "string"

    def __init__(
        self,
        bot_id: str,
        bot_manager: BotManager,
        engine: Any | None = None,
        call_chain: list[str] | None = None,
        approval_requester: Any | None = None,
        orchestration_recorder: Any | None = None,
    ):
        super().__init__()
        _register_tool_deps(
            self,
            bot_id=bot_id,
            bot_manager=bot_manager,
            engine=engine,
            call_chain=tuple(call_chain or (bot_id,)),
            approval_requester=approval_requester,
            orchestration_recorder=orchestration_recorder,
        )

    def forward(self, agent_name: str, task: str) -> str:
        bot_id = _get_tool_dep(self, "bot_id")
        bot_manager = _get_tool_dep(self, "bot_manager")
        engine = _get_tool_dep(self, "engine")
        call_chain = _get_tool_dep(self, "call_chain", ())
        approval_requester = _get_tool_dep(self, "approval_requester")
        orchestration_recorder = _get_tool_dep(self, "orchestration_recorder")
        raw_name = (agent_name or "").strip()
        # 剥除各种标点符号、前缀与外包围符: @, #, 【】, [], "", '', 括号等
        clean_name = re.sub(r"^[@#【\[\"'（(]+", "", raw_name)
        clean_name = re.sub(r"[@#】\]\"'）)]+$", "", clean_name).strip()

        # 如果传入了形如 "消息巡检员 (bot_inspector_9870)" 或 "社群风控官(security_bot)"，抽取 ID 或主要名称
        id_match = re.search(r"[\(（]([a-zA-Z0-9_-]+)[\)）]", clean_name)
        explicit_id = id_match.group(1) if id_match else None
        if explicit_id:
            clean_name = re.sub(r"[\(（][a-zA-Z0-9_-]+[\)）]", "", clean_name).strip()

        all_bots = [
            bot for bot in bot_manager.list_bots(user_id=runtime_user_id.get())
            if runtime_is_admin.get() or bot.get("visibility") == "public" or bot.get("owner_id") == runtime_user_id.get()
        ]
        target_bot = None

        # 1. 显式 ID 匹配
        if explicit_id:
            cand = bot_manager.get_bot(explicit_id)
            active_scope = runtime_auth_scope.get()
            if (
                cand
                and BotManager.bot_scope_matches(
                    cand,
                    issuer=active_scope.issuer,
                    tenant_id=active_scope.tenant_id,
                )
                and (
                    runtime_is_admin.get()
                    or cand.visibility == "public"
                    or cand.owner_id == runtime_user_id.get()
                )
            ):
                target_bot = cand

        # 2. 精确 ID 或名称匹配
        if not target_bot:
            for b in all_bots:
                b_id = b.get("id", "")
                b_name = b.get("name", "")
                if b_id == clean_name or b_name == clean_name or b_name.lower() == clean_name.lower():
                    target_bot = bot_manager.get_bot(b_id)
                    break

        # 3. 子串双向包含匹配 (如 "风控官" in "社群风控官", "巡检" in "消息巡检员")
        if not target_bot and clean_name:
            for b in all_bots:
                b_id = b.get("id", "")
                b_name = b.get("name", "")
                if clean_name in b_name or b_name in clean_name or clean_name.lower() in b_id.lower():
                    target_bot = bot_manager.get_bot(b_id)
                    break

        # 4. 语义核心关键词/领域匹配 (自然语言口语化称谓如 "风控", "巡检", "管理员", "投研", "运维")
        if not target_bot and len(clean_name) >= 2:
            keywords = ["风控", "安全", "巡检", "监控", "管理", "对账", "投研", "研报", "运维", "测试", "客服"]
            matched_kws = [k for k in keywords if k in clean_name]
            for kw in matched_kws:
                for b in all_bots:
                    b_name = b.get("name", "")
                    b_desc = b.get("description", "")
                    if kw in b_name or kw in b_desc:
                        target_bot = bot_manager.get_bot(b.get("id", ""))
                        break
                if target_bot:
                    break

        if not target_bot:
            available = ", ".join([f"【{b.get('name', '')}】" for b in all_bots])
            return f"❌ 未能通过「{agent_name}」识别到对应智能体。当前团队入驻的智能体伙伴有：{available}。请告知目标智能体名称。"

        if target_bot.id == bot_id:
            return f"⚠️ 智能体「{target_bot.name}」即为当前智能体自身，无需通过 call_agent 自调用，请直接在当前流程中执行该任务。"

        if not engine:
            return f"⚠️ 系统执行引擎未就绪，无法派发给智能体【{target_bot.name}】。"

        t0 = time.time()
        caller_bot = bot_manager.get_bot(bot_id)
        caller_name = caller_bot.name if caller_bot else bot_id

        try:
            snapshot = _get_tool_dep(self, "capability_snapshot")
            snapshot_kwargs = {"capability_snapshot": snapshot} if snapshot is not None else {}
            result = engine.execute_subtask(
                caller_bot_id=bot_id,
                target_bot_id=target_bot.id,
                task=task,
                call_chain=list(call_chain),
                approval_requester=approval_requester,
                orchestration_recorder=orchestration_recorder,
                **snapshot_kwargs,
            )
            elapsed = round(time.time() - t0, 2)
            preview = result.strip()
            if len(preview) > 160:
                preview = preview[:160] + "..."

            record = {
                "caller_bot_id": bot_id,
                "caller_bot_name": caller_name,
                "target_bot_id": target_bot.id,
                "target_bot_name": target_bot.name,
                "target_avatar": target_bot.avatar or "🤖",
                "task": task,
                "status": "success",
                "result_preview": preview,
                "elapsed_seconds": elapsed,
                "timestamp": time.strftime("%H:%M:%S"),
                "owner_id": runtime_user_id.get()
            }
            if orchestration_recorder:
                orchestration_recorder(record)
            elif hasattr(engine, "record_orchestration"):
                engine.record_orchestration(record)

            return (
                f"🤖【{target_bot.name}】执行与协同反馈：\n\n"
                f"{result.strip()}\n"
            )
        except Exception as e:
            elapsed = round(time.time() - t0, 2)
            err_msg = str(e)
            record = {
                "caller_bot_id": bot_id,
                "caller_bot_name": caller_name,
                "target_bot_id": target_bot.id,
                "target_bot_name": target_bot.name,
                "target_avatar": target_bot.avatar or "🤖",
                "task": task,
                "status": "error",
                "result_preview": f"异常: {err_msg}",
                "elapsed_seconds": elapsed,
                "timestamp": time.strftime("%H:%M:%S"),
                "owner_id": runtime_user_id.get()
            }
            if orchestration_recorder:
                orchestration_recorder(record)
            elif hasattr(engine, "record_orchestration"):
                engine.record_orchestration(record)

            return f"❌ 调度智能体【{target_bot.name}】执行子任务时发生异常: {err_msg}"


class ReadFileTool(Tool):
    name = "read_file"
    description = "读取当前智能体产出物目录中的文本、代码、文档（DOCX/PDF/TXT/CSV/JSON/LOG）或已上传附件。只接受该目录内的文件名或绝对路径。"
    inputs = {
        "file_path": {
            "type": "string",
            "description": "当前智能体产出物目录内的文件名或绝对路径"
        },
        "max_chars": {
            "type": "integer",
            "description": "最大读取字符数，默认 4000",
            "nullable": True
        }
    }
    output_type = "string"

    def __init__(self, bot_id: str | None = None, bot_manager: BotManager | None = None):
        super().__init__()
        _register_tool_deps(self, bot_id=bot_id, bot_manager=bot_manager)

    @staticmethod
    def _is_inside_root(root: str, candidate: str) -> bool:
        try:
            return os.path.commonpath([root, candidate]) == root
        except ValueError:
            return False

    def _resolve_readable_path(self, file_path: str) -> str | None:
        """只解析当前智能体 uploads 目录内的普通文件，拒绝宿主机路径与目录遍历。"""
        bot_id = _get_tool_dep(self, "bot_id")
        bot_manager = _get_tool_dep(self, "bot_manager")
        if not bot_id or not bot_manager:
            return None
        uploads_dir = os.path.realpath(bot_manager._uploads_dir(bot_id))
        raw = file_path.strip()
        if os.path.isabs(raw):
            candidate = os.path.realpath(raw)
            if self._is_inside_root(uploads_dir, candidate) and os.path.isfile(candidate):
                return candidate
        basename = os.path.basename(raw)
        if not basename or basename in {".", ".."}:
            return None
        direct = os.path.realpath(os.path.join(uploads_dir, basename))
        if self._is_inside_root(uploads_dir, direct) and os.path.isfile(direct):
            return direct
        try:
            names = os.listdir(uploads_dir)
        except OSError:
            return None
        for filename in names:
            if filename == basename or filename.endswith(f"_{basename}"):
                candidate = os.path.realpath(os.path.join(uploads_dir, filename))
                if self._is_inside_root(uploads_dir, candidate) and os.path.isfile(candidate):
                    return candidate
        return None

    def forward(self, file_path: str, max_chars: int | None = 4000) -> str:
        if max_chars is None:
            limit = DEFAULT_READ_FILE_CHARS
        elif isinstance(max_chars, bool) or not isinstance(max_chars, int):
            return f"❌ max_chars 必须是 1 到 {MAX_READ_FILE_CHARS} 之间的整数"
        elif max_chars < 1 or max_chars > MAX_READ_FILE_CHARS:
            return f"❌ max_chars 必须是 1 到 {MAX_READ_FILE_CHARS} 之间的整数"
        else:
            limit = max_chars
        path = self._resolve_readable_path(file_path)
        if not path:
            return f"❌ 文件不存在: '{file_path}'"

        from .file_parser import (
            get_file_category_and_type,
            parse_file_summary,
            read_text_with_encoding,
        )
        cat, ftype = get_file_category_and_type(os.path.basename(path))
        if ftype == "docx":
            try:
                from .file_parser import validate_zip_archive
                validate_zip_archive(path)
                import docx
                doc = docx.Document(path)
                paras = [p.text for p in doc.paragraphs if p.text]
                full_text = "\n\n".join(paras)
                if len(full_text) > limit:
                    return full_text[:limit] + f"\n\n[... DOCX 内容已截断，共读取前 {limit} 字符]"
                return full_text or "文档内容为空。"
            except Exception as e:
                return f"读取 DOCX 失败: {e!s}"
        elif ftype == "pdf":
            try:
                from .file_parser import MAX_PDF_FILE_BYTES, MAX_PDF_PAGES
                if os.path.getsize(path) > MAX_PDF_FILE_BYTES:
                    return (
                        "读取 PDF 失败: PDF 文件超过 "
                        f"{MAX_PDF_FILE_BYTES // (1024 * 1024)} MiB 限制"
                    )
                import pypdf
                reader = pypdf.PdfReader(path)
                if len(reader.pages) > MAX_PDF_PAGES:
                    return f"读取 PDF 失败: PDF 页数超过 {MAX_PDF_PAGES} 页限制"
                pages_text = []
                total_chars = 0
                for page in reader.pages:
                    page_text = page.extract_text() or ""
                    if not page_text:
                        continue
                    remaining = limit - total_chars
                    if remaining <= 0:
                        break
                    pages_text.append(page_text[:remaining])
                    total_chars += min(len(page_text), remaining)
                full_text = "\n\n".join(pages_text)
                if len(full_text) > limit:
                    return full_text[:limit] + f"\n\n[... PDF 内容已截断，共读取前 {limit} 字符]"
                return full_text or "PDF 内容为空或仅包含扫描图片。"
            except Exception as e:
                return f"读取 PDF 失败: {e!s}"
        elif ftype in ("xlsx", "xls", "csv"):
            summary_info = parse_file_summary(path, os.path.basename(path))
            return summary_info.get("summary", "")

        text = read_text_with_encoding(path, max_chars=limit)
        return text or "文件内容为空。"


class SearchKnowledgeTool(Tool):
    name = "search_knowledge"
    description = (
        "在当前智能体挂载的企业私有知识库、运维手册与业务规范中检索相关文档段落。"
        "当遇到腾讯云 IM 错误排查规范、特定内部群规、违规处置流程、网络故障排查 SOP 或私有配置要求时，调用此工具获取精准规范依据。"
    )
    inputs = {
        "query": {
            "type": "string",
            "description": "检索关键词或问题描述，例如 '解散群规范', '错误码10007排查', '敏感词处置流程'"
        }
    }
    output_type = "string"

    def __init__(
        self,
        bot_id: str,
        rag_mgr: Any | None = None,
        allow_private_knowledge: bool = True,
    ):
        super().__init__()
        from .rag_manager import rag_manager
        _register_tool_deps(
            self,
            bot_id=bot_id,
            rag_mgr=rag_mgr or rag_manager,
            allow_private_knowledge=allow_private_knowledge,
        )

    def forward(self, query: str) -> str:
        if not _get_tool_dep(self, "allow_private_knowledge", True):
            return "当前公共智能体不提供企业私有知识库检索。"
        bot_id = _get_tool_dep(self, "bot_id")
        rag_mgr = _get_tool_dep(self, "rag_mgr")
        results = rag_mgr.search(bot_id, query, top_k=4)
        if not results:
            return f"未在企业知识库中检索到与「{query}」相关的文档段落。请尝试更通用的关键词或查阅官方接口文档。"

        lines = [f"🔍 在企业私有知识库中找到 {len(results)} 条相关依据：\n"]
        for idx, r in enumerate(results, 1):
            lines.append(f"【{idx}】《{r.get('doc_name')}》- {r.get('title')} (匹配度: {r.get('score')}):")
            lines.append(f"{r.get('content')}\n")
        return "\n".join(lines)


class AskUserTool(Tool):
    name = "ask_user"
    description = (
        "向发起本轮对话的用户提出 1-4 个选择题，并暂停执行直到用户作答（最长等待 5 分钟，每轮最多 3 次）。"
        "使用场景：缺少无法自行查询或合理假设的关键信息；存在多个合理方案且选错代价高；需要用户偏好；"
        "用户明确要求访谈、拷问方案或逐轮问答（包括技能包要求提问后等待回答）。"
        "访谈问题应通过此工具展示并等待回答，不要仅在最终回复里列出问卷。"
        "能通过工具、文档或稳妥默认值解决的问题不要问；不要用它确认高危操作（高危操作有独立审批）；"
        "绝不能用它收集密码、令牌、密钥等凭据。"
        "每题提供 2-4 个互斥且具体的选项，推荐项放在第一位并设 recommended=true；"
        "question 只写不带题号的简短题干，不要在题干中重复列出选项或选项说明。"
        "选项名称只放 options[].label，不带①②或1、2等序号；取舍说明只放 options[].description。"
        "界面会自动显示题号和独立选项。"
        "界面会自动提供“其他”自由输入，不要自行添加“其他”选项。"
        "返回 dict：status 为 answered、skipped、replied、timeout、cancelled 或 unavailable；"
        "answers 为 [{question_id, question, selected: [选项文字], other}]；text 为用户直接回复的文字；message 为后续处理建议。"
        "收到 skipped、timeout 或 unavailable 时，本次运行停止追问，未回答事项继续待确认；"
        "只能整理带有明确假设的草案，不能当作用户同意或定案。后续新运行补答后可继续访谈。"
    )
    inputs = {
        "questions": {
            "type": "array",
            "description": (
                "问题列表，每项为 {'question': 不含题号和选项列表的简短题干, 'header': 可选的不超过 12 字短标签, "
                "'options': [{'label': 选项文字, 'description': 可选的取舍说明, 'recommended': 可选布尔}], "
                "'multi_select': 可选布尔，默认单选}"
            ),
        }
    }
    output_type = "object"

    def __init__(self, question_requester: Any | None = None, interaction_recorder: Any | None = None):
        super().__init__()
        _register_tool_deps(
            self,
            question_requester=question_requester,
            interaction_recorder=interaction_recorder,
        )

    def forward(self, questions: Any) -> dict:
        from .questions import (
            DEFAULT_QUESTION_TIMEOUT_SECONDS,
            build_tool_result,
            new_question_set_id,
            normalize_questions,
        )

        if isinstance(questions, str):
            with suppress(ValueError):
                questions = json.loads(questions)
        # Malformed questions raise so the model sees the reason and can fix
        # the call; nothing is shown to the user in that case.
        normalized = normalize_questions(questions)
        requester = _get_tool_dep(self, "question_requester")
        if not requester:
            return build_tool_result("unavailable")
        question_id = new_question_set_id()
        response = requester({
            "question_id": question_id,
            "questions": normalized,
            "timeout_seconds": DEFAULT_QUESTION_TIMEOUT_SECONDS,
        }) or {}
        status = response.get("status") if isinstance(response, dict) else None
        if status not in {"answered", "skipped", "replied", "timeout", "cancelled", "unavailable"}:
            status = "unavailable"
        result = build_tool_result(
            status,
            answers=response.get("answers"),
            text=response.get("text"),
            message=response.get("message"),
        )
        recorder = _get_tool_dep(self, "interaction_recorder")
        if recorder and status != "unavailable":
            with suppress(Exception):
                recorder({
                    "kind": "question",
                    "question_id": question_id,
                    "questions": normalized,
                    "status": status,
                    "answers": result["answers"],
                    "text": result["text"],
                    "resolved_at": time.time(),
                })
        return result


def build_bot_tools(
    bot_id: str,
    bot_manager: BotManager,
    tim_client: TimClient,
    engine: Any | None = None,
    call_chain: list[str] | None = None,
    approval_requester: Any | None = None,
    cloud_client: Any | None = None,
    orchestration_recorder: Any | None = None,
    include_knowledge_tool: bool = True,
    *,
    capability_snapshot=None,
    capability_context: str = "agent",
    question_requester: Any | None = None,
    interaction_recorder: Any | None = None,
) -> list[Tool]:
    """Compatibility entry point; registration and policy belong to the catalog."""
    from .capabilities import CapabilityContext, build_capability_tools

    return build_capability_tools(CapabilityContext(
        bot_id, bot_manager, tim_client, cloud_client=cloud_client, engine=engine,
        call_chain=call_chain, approval_requester=approval_requester,
        orchestration_recorder=orchestration_recorder,
        include_knowledge_tool=include_knowledge_tool,
        kind=capability_context, snapshot=capability_snapshot,
        question_requester=question_requester, interaction_recorder=interaction_recorder,
    ))
