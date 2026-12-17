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

from ..cloud_policy import (
    CloudAccessPolicy,
    evaluate_api_access,
    query_cloud_common_specs,
    redact_cloud_preview,
    resolve_cloud_api,
)
from ..runtime_context import runtime_capability_cancelled, runtime_is_operator
from ..tim_client import TimClient, validate_tim_path
from .bot_manager import BotManager
from .constants import HIGH_RISK_API_KEYWORDS
from .risk import api_identities, is_high_risk_api, resolve_api
from .tool_runtime import _get_tool_dep, _register_tool_deps


def _format_summary_value(label: str, value: Any) -> str:
    if isinstance(value, list):
        return f"{label}: {len(value)} 项 ({value[:3]})" if len(value) > 3 else f"{label}: {value}"
    return f"{label}: {value}"


def _build_target_summary(
    payload: Any,
    api_meta: Any | None,
    explicit_service: str | None = None,
) -> list[str]:
    """Derive human-readable target summary from service descriptor and API field metadata."""
    if not isinstance(payload, dict) or not payload:
        return []
    from ..service_registry import SERVICE_DESCRIPTORS, get_service_descriptor

    service_type = (
        getattr(api_meta, "service_type", None)
        or explicit_service
        or ""
    ).strip().lower()
    seen_keys: set[str] = set()
    summary: list[str] = []

    descriptors = (
        [get_service_descriptor(service_type)]
        if service_type
        else list(SERVICE_DESCRIPTORS)
    )
    for desc in descriptors:
        for key, label in desc.summary_fields:
            if key in payload and key not in seen_keys and payload[key] not in (None, ""):
                seen_keys.add(key)
                val = payload[key]
                if key == "GroupIdList" and isinstance(val, list):
                    summary.append(f"{label}: {len(val)} 个群")
                else:
                    summary.append(_format_summary_value(label, val))

    if api_meta is not None:
        for field in getattr(api_meta, "fields", None) or ():
            fname = getattr(field, "name", "")
            if not fname or fname in seen_keys or fname not in payload:
                continue
            val = payload[fname]
            if val in (None, "") or isinstance(val, dict):
                continue
            if getattr(field, "required", False) or fname.endswith(("Id", "ID", "Name", "Account")):
                seen_keys.add(fname)
                label = getattr(field, "label", "") or fname
                summary.append(_format_summary_value(label, val))
            if len(summary) >= 6:
                break

    return summary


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
        cloud_policy: CloudAccessPolicy | Any | None = None,
        allow_durable_approval: bool = True,
    ):
        super().__init__()
        _register_tool_deps(
            self,
            approval_requester=approval_requester,
            approval_wait_callback=approval_wait_callback,
            bot_manager=bot_manager,
            tim_client=tim_client,
            cloud_client=cloud_client,
            cloud_policy=cloud_policy,
            allow_durable_approval=bool(allow_durable_approval),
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

        raw_policy = _get_tool_dep(self, "cloud_policy")
        if raw_policy is not None:
            active_policy = raw_policy() if callable(raw_policy) else raw_policy
            if active_policy is not None:
                if not isinstance(active_policy, CloudAccessPolicy):
                    active_policy = CloudAccessPolicy.model_validate(active_policy)
                policy_decision = evaluate_api_access(
                    active_policy,
                    target_name,
                    api_meta,
                    service=service,
                    confirm_high_risk=True,
                )
                if not policy_decision.allowed:
                    return {
                        "ActionStatus": "CANCELLED",
                        "ErrorCode": -997,
                        "PolicyBlocked": True,
                        "MatchedRule": policy_decision.matched_rule,
                        "RequiredApprovalPath": target_name,
                        "ErrorInfo": policy_decision.reason,
                    }
                if active_policy.dry_run_only and api_meta is not None:
                    from ..cloud_client import UniversalCloudClient

                    preview_client = _get_tool_dep(self, "cloud_client") or UniversalCloudClient()
                    built = api_meta.build_payload(clean_payload)
                    return {
                        "ActionStatus": "OK",
                        "dry_run": True,
                        "api_id": api_meta.api_id,
                        "preview": redact_cloud_preview(
                            preview_client.generate_preview(api_meta, built)
                        ),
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
            target_desc = _build_target_summary(clean_payload, api_meta, service)
            summary_str = "，".join(target_desc) if target_desc else "未指定具体目标标识"
            approval_id = f"appr_{secrets.token_urlsafe(18)}"
            resolved_service = str(
                getattr(api_meta, "service_type", None) or service or "im"
            )
            bound_client = _get_tool_dep(self, "cloud_client")
            locked_env_id = ""
            if bound_client is not None and isinstance(getattr(bound_client, "config", None), dict):
                locked_env_id = str(
                    bound_client.config.get("active_env_id")
                    or bound_client.config.get("id")
                    or ""
                )
            else:
                with suppress(Exception):
                    from ..config import load_config

                    locked_env_id = str(load_config().get("active_env_id") or "")

            approval_callback = _get_tool_dep(self, "approval_wait_callback")
            if approval_callback:
                with suppress(Exception):
                    approval_callback(True)
            try:
                decision = approval_requester(
                    {
                        "approval_id": approval_id,
                        "kind": "cloud_api",
                        "durable_supported": _get_tool_dep(self, "allow_durable_approval") is not False,
                        "api_path": target_name,
                        "api_id": getattr(api_meta, "api_id", target_name),
                        "canonical_action": getattr(api_meta, "command", target_name),
                        "service": resolved_service,
                        "api_paths": sorted(api_identities(target_name, api_meta)),
                        "payload": clean_payload,
                        "environment_id": locked_env_id,
                        "warning": f"检测到不可逆破坏性操作：{target_name}",
                        "target_summary": summary_str,
                    }
                )
            finally:
                if approval_callback:
                    with suppress(Exception):
                        approval_callback(False)

            if decision == "suspended":
                return {
                    "ActionStatus": "SUSPENDED",
                    "ErrorCode": 0,
                    "ApprovalId": approval_id,
                    "DurablePending": True,
                    "RequiredApprovalPath": target_name,
                    "Message": (
                        f"审批单 {approval_id} 已转入持久化异步等待状态（当前线程已安全挂起释放）。"
                        "请告知用户可随时在卡片上点击批准并继续，系统将自动执行已锁定操作并唤醒智能体收尾；请勿重复调用该高危接口。"
                    ),
                }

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
                from ..service_registry import infer_api3_service_from_target

                api3_resolved = infer_api3_service_from_target(target_name, service)
                if api3_resolved is not None:
                    svc_desc, api3_action = api3_resolved
                    if not re.fullmatch(r"[A-Za-z0-9_]{1,128}", api3_action):
                        return {
                            "ActionStatus": "CANCELLED",
                            "ErrorCode": -998,
                            "RequiredApprovalPath": target_name,
                            "ErrorInfo": f"非法的 {svc_desc.short_name} Action 名称，已拒绝执行。",
                        }
                    result = cloud_client.tc3_client.invoke(
                        service=svc_desc.id,
                        action=api3_action,
                        version=svc_desc.default_version,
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
        target = (api_identifier or "").strip()
        api = resolve_cloud_api(target)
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


def _coerce_payload_dict(payload: Any) -> dict[str, Any]:
    if payload is None:
        return {}
    if isinstance(payload, dict):
        return dict(payload)
    if isinstance(payload, str):
        try:
            parsed = json.loads(payload.strip())
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            try:
                parsed = ast.literal_eval(payload.strip())
                if isinstance(parsed, dict):
                    return parsed
            except Exception:
                return {}
    return {}


class CloudPreviewTool(Tool):
    name = "cloud_preview"
    description = (
        "在不发送真实网络请求的前提下，按官方目录组装签名参数并生成脱敏后的请求预览 URL 与 cURL 命令，"
        "适用于写操作与高危操作前的演练确认。"
    )
    inputs = {
        "action_or_path": {
            "type": "string",
            "description": "接口 Action 名称、路径或带服务前缀标识（如 'live/DescribeLiveStreamState' 或 'openim/sendmsg'）",
        },
        "payload": {
            "type": "object",
            "description": "可选请求参数 JSON 字典",
            "nullable": True,
        },
        "service": {
            "type": "string",
            "description": "可选云服务标识（如 'live', 'im'）",
            "nullable": True,
        },
    }
    output_type = "object"

    def __init__(self, cloud_client: Any | None = None):
        super().__init__()
        _register_tool_deps(self, cloud_client=cloud_client)

    def forward(
        self,
        action_or_path: str,
        payload: Any = None,
        service: str | None = None,
    ) -> dict[str, Any]:
        target = (action_or_path or "").strip()
        if not target:
            return {"ok": False, "error": "action_or_path 不能为空"}
        api_meta = resolve_cloud_api(target, service=service)
        if api_meta is None:
            return {
                "ok": False,
                "error": f"未在官方目录中找到 `{target}`，无法生成结构化预览。",
            }

        from ..cloud_client import UniversalCloudClient

        client = _get_tool_dep(self, "cloud_client") or UniversalCloudClient()
        built_payload = api_meta.build_payload(_coerce_payload_dict(payload))
        return {
            "ok": True,
            "api_id": api_meta.api_id,
            "service": getattr(api_meta, "service_type", service or "im"),
            "preview": redact_cloud_preview(client.generate_preview(api_meta, built_payload)),
        }


class CloudCommonSpecsTool(Tool):
    name = "cloud_get_common_specs"
    description = (
        "查询腾讯云产品的公共规范（公共请求结构 invocation、复杂数据结构 structs、官方错误码 errors 与附录 mappings）。"
    )
    inputs = {
        "service": {
            "type": "string",
            "description": "云服务标识，如 'live' 或 'im'（默认 'live'）",
            "nullable": True,
        },
        "section": {
            "type": "string",
            "description": "查询分段：summary | invocation | structs | errors | mappings（默认 summary）",
            "nullable": True,
        },
        "query": {
            "type": "string",
            "description": "可选筛选关键词（用于检索 structs 结构体名或 errors 错误码/解决方案）",
            "nullable": True,
        },
        "limit": {
            "type": "integer",
            "description": "返回条目上限（1-100，默认 30）",
            "nullable": True,
        },
    }
    output_type = "object"

    def forward(
        self,
        service: str | None = "live",
        section: str | None = "summary",
        query: str | None = "",
        limit: int | None = 30,
    ) -> dict[str, Any]:
        return query_cloud_common_specs(
            service=service or "live",
            section=section or "summary",
            query=query or "",
            limit=30 if limit is None else int(limit),
        )


def build_sandbox_scope(
    caller_tool: Any,
    search_tool: Any | None = None,
    doc_tool: Any | None = None,
    cloud_client: Any | None = None,
    tim_client: Any | None = None,
    extra_scope: dict[str, Any] | None = None,
    *,
    include_live_urls: bool = True,
    preview_tool: Any | None = None,
    common_specs_tool: Any | None = None,
) -> dict[str, Any]:
    """Build the RPC-backed scope exposed to a script skill."""
    from ..live_util import generate_live_play_urls, generate_live_push_url
    from ..registry import registry

    search_fn = search_tool.forward if search_tool else None
    doc_fn = doc_tool.forward if doc_tool else None
    preview_fn = preview_tool.forward if preview_tool else None
    specs_fn = common_specs_tool.forward if common_specs_tool else None

    scope: dict[str, Any] = {
        "cloud_call": caller_tool.forward,
        "search_apis": search_fn,
        "cloud_search_apis": search_fn,
        "get_doc": doc_fn,
        "cloud_get_doc": doc_fn,
        "preview_api": preview_fn,
        "cloud_preview": preview_fn,
        "get_common_specs": specs_fn,
        "cloud_get_common_specs": specs_fn,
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
