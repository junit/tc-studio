"""Cloud API, API search, and documentation tools."""

from __future__ import annotations

import ast
import json
import re
import secrets
from contextlib import suppress
from typing import Any
from urllib.parse import unquote

from smolagents import Tool

from ..runtime_context import runtime_capability_cancelled, runtime_is_operator
from ..tim_client import TimClient, validate_tim_path
from .bot_manager import BotManager
from .constants import HIGH_RISK_API_KEYWORDS
from .risk import api_identities, is_high_risk_api, resolve_api
from .tool_runtime import _get_tool_dep, _register_tool_deps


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
            "description": "接口 Action 名称或服务路径，例如 'CreateCommonMixStream', 'DescribeLiveStreamState', 'DropLiveStream', 或 'openim/sendmsg'",
        },
        "payload": {
            "type": "object",
            "description": "请求参数 JSON 字典，遵循腾讯云官方 API 规范",
        },
        "service": {
            "type": "string",
            "description": "可选。云服务标识，如 'live' (云直播), 'im' (即时通信)。若缺省则由系统智能推导",
            "nullable": True,
        },
    }
    output_type = "object"

    def __init__(
        self,
        approval_requester: Any | None = None,
        bot_manager: BotManager | None = None,
        tim_client: TimClient | None = None,
        cloud_client: Any | None = None,
        approval_wait_callback: Any | None = None,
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
            return {
                "ActionStatus": "CANCELLED",
                "ErrorCode": -997,
                "ErrorInfo": "当前用户缺少 operator 权限，禁止通过 Agent 调用云 API。",
            }
        target_name = (action_or_path or "").strip()

        raw_payload = payload
        if isinstance(raw_payload, str):
            try:
                raw_payload = json.loads(raw_payload.strip())
            except Exception:
                try:
                    raw_payload = ast.literal_eval(raw_payload.strip())
                except Exception:
                    raw_payload = {}
        clean_payload: dict[str, Any] = raw_payload if isinstance(raw_payload, dict) else {}

        try:
            api_meta = resolve_api(target_name)
        except Exception:
            api_meta = None
        bot_manager = _get_tool_dep(self, "bot_manager")
        high_risk_kws = (
            bot_manager.get_high_risk_keywords()
            if bot_manager
            else HIGH_RISK_API_KEYWORDS
        )
        decoded_target = unquote(target_name)
        normalized_live = decoded_target.removeprefix("live_")
        risk_candidates = dict.fromkeys((target_name, decoded_target, normalized_live))
        is_high_risk = any(
            is_high_risk_api(candidate, api_meta, high_risk_kws)
            for candidate in risk_candidates
        )
        if (
            api_meta is None
            and any(ch in target_name for ch in ("%", "?", "#", "@", "\\", " ", "\t", "\r", "\n"))
        ) or (api_meta is None and ".." in decoded_target):
            return {
                "ActionStatus": "CANCELLED",
                "ErrorCode": -998,
                "RequiredApprovalPath": target_name,
                "ErrorInfo": "非法的未注册云 API 路径或 Action 名称，已拒绝执行。",
            }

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
                if "StreamName" in clean_payload:
                    target_desc.append(f"直播流: {clean_payload['StreamName']}")
                if "DomainName" in clean_payload:
                    target_desc.append(f"域名: {clean_payload['DomainName']}")
                if "AppName" in clean_payload:
                    target_desc.append(f"应用名: {clean_payload['AppName']}")
                if "ResumeTime" in clean_payload:
                    target_desc.append(f"解禁时间: {clean_payload['ResumeTime']}")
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
            approval_id = f"appr_{secrets.token_urlsafe(18)}"

            approval_callback = _get_tool_dep(self, "approval_wait_callback")
            if approval_callback:
                with suppress(Exception):
                    approval_callback(True)
            try:
                decision = approval_requester(
                    {
                        "approval_id": approval_id,
                        "api_path": target_name,
                        "api_id": getattr(api_meta, "api_id", target_name),
                        "canonical_action": getattr(api_meta, "command", target_name),
                        "api_paths": sorted(api_identities(target_name, api_meta)),
                        "payload": clean_payload,
                        "warning": f"检测到不可逆破坏性操作：{target_name}",
                        "target_summary": summary_str,
                        "timeout_seconds": 300,
                    }
                )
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
            try:
                execution_guard = _get_tool_dep(self, "execution_guard")
                if execution_guard:
                    execution_guard()
                cancelled = runtime_capability_cancelled.get()
                if cancelled and cancelled():
                    raise PermissionError("任务已取消")
            except Exception as exc:
                return {
                    "ActionStatus": "CANCELLED",
                    "ErrorCode": -996,
                    "RequiredApprovalPath": target_name,
                    "ErrorInfo": f"执行前能力或取消状态校验失败，已取消「{target_name}」调用：{exc}",
                }

            if api_meta:
                result = cloud_client.invoke_api(api_meta, clean_payload)
            else:
                service_name = (service or "").lower().strip()
                if (
                    service_name == "live"
                    or target_name.startswith("live_")
                    or (len(target_name) > 0 and target_name[0].isupper())
                ):
                    live_action = target_name.removeprefix("live_")
                    if not re.fullmatch(r"[A-Za-z0-9_]{1,128}", live_action):
                        return {
                            "ActionStatus": "CANCELLED",
                            "ErrorCode": -998,
                            "RequiredApprovalPath": target_name,
                            "ErrorInfo": "非法的云直播 Action 名称，已拒绝执行。",
                        }
                    result = cloud_client.tc3_client.invoke(
                        service="live",
                        action=live_action,
                        version="2018-08-01",
                        payload=clean_payload,
                    )
                else:
                    validate_tim_path("", target_name)
                    tim_client = _get_tool_dep(self, "tim_client")
                    if tim_client:
                        result = tim_client.invoke("", target_name, clean_payload)
                    else:
                        result = cloud_client.tim_client.invoke("", target_name, clean_payload)

            if is_high_risk and isinstance(result, dict):
                result["_security_notice"] = {
                    "is_high_risk": True,
                    "user_approved": bool(_get_tool_dep(self, "approval_requester")),
                    "warning": f"⚠️ 警告: 接口 '{target_name}' 属于破坏性高危操作（解散群/删除账号/批量清理/直播断流禁推），已完成安全审计记录。",
                }
            return result
        except Exception as exc:
            return {
                "ActionStatus": "FAIL",
                "ErrorCode": -99,
                "ErrorInfo": f"调用接口 {target_name} 异常: {exc!s}",
            }


class CloudSearchApisTool(Tool):
    name = "cloud_search_apis"
    description = (
        "在腾讯云全量 API 知识库（涵盖云直播 CSS、即时通信 IM 及所有已挂载的多云业务标准库）中检索相关接口。"
        "返回匹配的接口 ID、名称、所属服务、Action/路径及功能简介。"
    )
    inputs = {
        "keyword": {
            "type": "string",
            "description": "搜索关键词，支持中文功能名、Action 名称、路径指令或领域词，如 '混流', '断流', '禁言', 'StreamState', '撤回'",
        },
        "service": {
            "type": "string",
            "description": "可选过滤服务：'live' (云直播), 'im' (即时通信), 'all' (全量搜索，默认)",
            "nullable": True,
        },
    }
    output_type = "array"

    def forward(self, keyword: str, service: str | None = "all") -> list:
        from ..registry import registry

        registry.discover()
        query = (keyword or "").lower().strip()
        service_name = (service or "all").lower().strip()
        matches = []
        for api in registry._ordered_apis:
            service_type = getattr(api, "service_type", "im") or "im"
            if service_name and service_name != "all" and service_type != service_name:
                continue

            name = getattr(api, "name", "").lower()
            command = getattr(api, "command", "").lower()
            action = getattr(api, "action", "").lower()
            description = getattr(api, "description", "").lower()
            category = getattr(api, "category", "").lower()
            subcategory = getattr(api, "subcategory", "").lower()
            if query in name or query in command or query in action or query in description or query in category or query in subcategory:
                matches.append(
                    {
                        "api_id": api.api_id,
                        "service": service_type,
                        "name": api.name,
                        "action_or_command": getattr(api, "action", "") or api.command,
                        "category": (
                            f"{api.category} / {api.subcategory}"
                            if getattr(api, "subcategory", None)
                            else api.category
                        ),
                        "description": (api.description or "")[:200],
                    }
                )
        return matches[:30]


class CloudGetDocTool(Tool):
    name = "cloud_get_doc"
    description = (
        "获取指定腾讯云接口的完整官方文档规范、入参字段类型、复杂结构体定义、默认值与示例请求体。"
        "支持传入 Action 名称（如 'CreateCommonMixStream', 'DescribeLiveStreamState'）、command 路径（如 'openim/sendmsg'）或 api_id。"
    )
    inputs = {
        "api_identifier": {
            "type": "string",
            "description": "接口标识符：可以是 Action 名称（如 'CreateCommonMixStream'）、接口路径（如 'openim/sendmsg'）或 api_id",
        }
    }
    output_type = "object"

    def forward(self, api_identifier: str) -> dict:
        from ..registry import registry

        registry.discover()
        target = (api_identifier or "").strip()
        api = registry.get_api(target)
        if not api:
            return {
                "error": f"未找到接口文档: '{api_identifier}'。请先使用 cloud_search_apis 搜索匹配的接口名。"
            }

        fields_data = [
            field.to_dict() if hasattr(field, "to_dict") else field
            for field in getattr(api, "fields", [])
        ]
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
            "fields": fields_data,
        }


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
    """Build the RPC-backed scope exposed to a script skill."""
    from ..live_util import generate_live_play_urls, generate_live_push_url
    from ..registry import registry

    scope: dict[str, Any] = {
        "cloud_call": caller_tool.forward,
        "search_apis": search_tool.forward if search_tool else None,
        "get_doc": doc_tool.forward if doc_tool else None,
    }
    if include_live_urls:
        scope.update(
            gen_live_push_url=generate_live_push_url,
            gen_live_play_url=generate_live_play_urls,
        )

    registry.discover()
    for service in registry.list_services():
        service_id = service.get("id")
        if not service_id:
            continue
        if (
            not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", service_id)
            or f"{service_id}_call" in scope
        ):
            raise ValueError(f"非法或冲突的云服务能力名: {service_id}")
        scope[f"{service_id}_call"] = (
            lambda current_service=service_id: lambda action_or_path, payload=None:
            caller_tool.forward(
                action_or_path,
                payload or {},
                service=current_service,
            )
        )()

    if extra_scope:
        scope.update(extra_scope)
    return scope
