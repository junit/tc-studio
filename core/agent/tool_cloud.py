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
from ..runtime_context import (
    runtime_auth_scope,
    runtime_capability_cancelled,
    runtime_is_operator,
    runtime_openapi_env_pins,
)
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
        "统一调用平台已挂载的业务接口（涵盖腾讯云直播 API 3.0、即时通信 IM REST 及所有已导入的 OpenAPI 内部业务服务）。"
        "直接传入 Action 名称（如 'CreateCommonMixStream', 'DescribeLiveStreamState'）、"
        "IM 路径（如 'openim/sendmsg'）或 OpenAPI 接口标识/operationId，并提供入参 Payload 字典，"
        "即可自动路由协议、完成鉴权并执行返回结构化响应。"
    )
    inputs = {
        "action_or_path": {
            "type": "string",
            "description": "接口 Action 名称、IM 服务路径或 OpenAPI operationId/api_id（建议配合 cloud_search_apis 查询）",
        },
        "payload": {
            "type": "object",
            "description": "请求参数 JSON 字典，遵循目标接口的入参规范",
        },
        "service": {
            "type": "string",
            "description": "可选。业务服务标识（如 'live'、'im' 或已导入 OpenAPI 的 service_id）；多服务并存同名接口时建议显式传入",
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
        allowed_services: tuple[str, ...] | list[str] | None = None,
    ):
        super().__init__()
        normalized_allowed = (
            tuple(str(s).strip().lower() for s in allowed_services if str(s).strip())
            if allowed_services is not None
            else None
        )
        _register_tool_deps(
            self,
            approval_requester=approval_requester,
            approval_wait_callback=approval_wait_callback,
            bot_manager=bot_manager,
            tim_client=tim_client,
            cloud_client=cloud_client,
            cloud_policy=cloud_policy,
            allow_durable_approval=bool(allow_durable_approval),
            allowed_services=normalized_allowed,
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

        allowed_services = _get_tool_dep(self, "allowed_services", None)
        effective_service = (service or "").strip().lower() or None
        if effective_service is None and allowed_services is not None and len(allowed_services) == 1:
            effective_service = allowed_services[0]

        try:
            api_meta = resolve_cloud_api(target_name, service=effective_service)
        except Exception:
            api_meta = None

        if allowed_services is not None:
            resolved_svc = str(
                getattr(api_meta, "service_type", None) or effective_service or ""
            ).strip().lower()
            if not resolved_svc or resolved_svc not in allowed_services:
                return {
                    "ActionStatus": "CANCELLED",
                    "ErrorCode": -997,
                    "RequiredApprovalPath": target_name,
                    "ErrorInfo": (
                        f"当前智能体能力范围仅限 {list(allowed_services)}，"
                        f"禁止调用服务 '{resolved_svc or target_name}'。"
                    ),
                }
        effective_service_for_call = effective_service or (
            str(getattr(api_meta, "service_type", "") or "").strip().lower() or None
        )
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
                    service=effective_service_for_call,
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
            target_desc = _build_target_summary(clean_payload, api_meta, effective_service_for_call)
            approval_id = f"appr_{secrets.token_urlsafe(18)}"
            resolved_service = str(
                getattr(api_meta, "service_type", None) or effective_service_for_call or "im"
            )
            bound_client = _get_tool_dep(self, "cloud_client")
            locked_env_id = ""
            if getattr(api_meta, "protocol", "") == "openapi":
                with suppress(Exception):
                    from ..openapi_store import OpenApiServiceStore

                    pinned_map = runtime_openapi_env_pins.get() or {}
                    oa_rec = OpenApiServiceStore().get_service_environment_runtime(
                        resolved_service,
                        env_id=pinned_map.get(resolved_service.lower()),
                        scope=runtime_auth_scope.get(),
                        include_secrets=False,
                    )
                    if oa_rec is not None:
                        locked_env_id = str(oa_rec.get("env_id") or oa_rec.get("active_env_id") or "")
                        env_tag = str(oa_rec.get("env_tag") or oa_rec.get("active_env_tag") or "").strip()
                        env_name = str(oa_rec.get("env_name") or oa_rec.get("active_env_name") or "").strip()
                        if env_tag or env_name:
                            label = f"[{env_tag}] {env_name}".strip() if env_tag else env_name
                            target_desc = [f"目标环境: {label}", *target_desc]
            elif bound_client is not None and isinstance(getattr(bound_client, "config", None), dict):
                locked_env_id = str(
                    bound_client.config.get("active_env_id")
                    or bound_client.config.get("id")
                    or ""
                )
            else:
                with suppress(Exception):
                    from ..config import load_config

                    locked_env_id = str(load_config().get("active_env_id") or "")

            summary_str = "，".join(target_desc) if target_desc else "未指定具体目标标识"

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

                api3_resolved = infer_api3_service_from_target(target_name, effective_service_for_call)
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
                result = {
                    **result,
                    "_security_notice": {
                        "is_high_risk": True,
                        "user_approved": bool(_get_tool_dep(self, "approval_requester")),
                        "warning": f"⚠️ 警告: 接口 '{target_name}' 属于破坏性高危操作（解散群/删除账号/批量清理/直播断流禁推），已完成安全审计记录。",
                    },
                }
            if isinstance(result, dict) and "_raw" in result:
                result = {k: v for k, v in result.items() if k != "_raw"}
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
        "在全量业务接口目录（涵盖腾讯云直播 CSS、即时通信 IM 及所有已导入的 OpenAPI 内部业务服务）中检索匹配接口。"
        "返回接口 ID、所属 service 标识、Action/路径、协议类型及功能简介。"
    )
    inputs = {
        "keyword": {
            "type": "string",
            "description": "搜索关键词，支持中文功能名、Action 名称、OpenAPI 路径/operationId 或关键词；传空字符串可列出当前服务目录",
        },
        "service": {
            "type": "string",
            "description": "可选过滤服务：如 'live'、'im'、已导入的 OpenAPI service_id，或 'all' (默认)",
            "nullable": True,
        },
    }
    output_type = "array"

    def __init__(self, allowed_services: tuple[str, ...] | list[str] | None = None):
        super().__init__()
        normalized_allowed = (
            tuple(str(s).strip().lower() for s in allowed_services if str(s).strip())
            if allowed_services is not None
            else None
        )
        _register_tool_deps(self, allowed_services=normalized_allowed)

    def forward(self, keyword: str, service: str | None = "all") -> list:
        from ..registry import registry
        from .context_assembly import tokenize_for_relevance

        registry.discover()
        allowed_services = _get_tool_dep(self, "allowed_services", None)
        query = (keyword or "").lower().strip()
        service_name = (service or "all").lower().strip()
        terms = [tok for tok in re.split(r"[\s,/|、，；;]+", query) if tok]
        q_tokens = tokenize_for_relevance(query)
        q_multi_tokens = {tok for tok in q_tokens if len(tok) >= 2}

        scored_matches: list[tuple[float, int, str, dict[str, Any]]] = []
        for api in registry.iter_apis():
            service_type = str(getattr(api, "service_type", "im") or "im").lower()
            if allowed_services is not None and service_type not in allowed_services:
                continue
            if service_name and service_name != "all" and service_type != service_name:
                continue

            api_id_str = str(getattr(api, "api_id", "") or "")
            api_id_l = api_id_str.lower()
            name_raw = str(getattr(api, "name", "") or "")
            name_l = name_raw.lower()
            command_raw = str(getattr(api, "command", "") or "")
            command_l = command_raw.lower()
            action_raw = str(getattr(api, "action", "") or "")
            action_l = action_raw.lower()
            desc_raw = str(getattr(api, "description", "") or "")
            desc_l = desc_raw.lower()
            cat_raw = str(getattr(api, "category", "") or "")
            cat_l = cat_raw.lower()
            subcat_raw = str(getattr(api, "subcategory", "") or "")
            subcat_l = subcat_raw.lower()
            fields_l = " ".join(
                f"{getattr(f, 'name', '')} {getattr(f, 'help_text', '')}"
                for f in (getattr(api, "fields", None) or ())
            ).lower()

            if not query:
                score = 1.0
                term_hits = 1
            else:
                score = 0.0
                term_hits = 0
                if query in action_l or query in command_l or query in api_id_l:
                    score += 100.0
                if query in name_l:
                    score += 60.0
                if query in subcat_l or query in cat_l or query in desc_l:
                    score += 20.0

                for term in terms:
                    hit = False
                    if term in action_l or term in command_l or term in api_id_l:
                        score += 25.0
                        hit = True
                    if term in name_l:
                        score += 18.0
                        hit = True
                    if term in subcat_l or term in cat_l:
                        score += 8.0
                        hit = True
                    if term in desc_l:
                        score += 4.0
                        hit = True
                    if term in fields_l:
                        score += 3.0
                        hit = True
                    if hit:
                        term_hits += 1

                if score == 0.0 and q_tokens:
                    api_tokens = tokenize_for_relevance(
                        f"{name_l} {action_l} {command_l} {subcat_l} {cat_l} {desc_l}"
                    )
                    overlap = q_tokens & api_tokens
                    multi_overlap = q_multi_tokens & api_tokens
                    if multi_overlap or (len(q_tokens) >= 2 and len(overlap) / len(q_tokens) >= 0.5):
                        score = sum(3.0 if len(tok) >= 2 else 0.4 for tok in overlap)
                        term_hits = len(multi_overlap)

            if score <= 0.0:
                continue

            entry = {
                "api_id": api_id_str,
                "service": service_type,
                "protocol": str(getattr(api, "protocol", "") or ""),
                "name": name_raw,
                "action_or_command": action_raw or command_raw,
                "category": f"{cat_raw} / {subcat_raw}" if subcat_raw else cat_raw,
                "description": desc_raw[:200],
            }
            scored_matches.append((score, term_hits, api_id_str, entry))

        scored_matches.sort(key=lambda row: (-row[0], -row[1], row[2]))
        return [row[3] for row in scored_matches[:30]]


class CloudGetDocTool(Tool):
    name = "cloud_get_doc"
    description = (
        "获取指定业务接口的完整入参字段定义、类型规范、默认值与示例请求体（同时支持腾讯云与已导入的 OpenAPI 内部服务）。"
        "支持传入 Action 名称、IM 路径、OpenAPI operationId 或 api_id。"
    )
    inputs = {
        "api_identifier": {
            "type": "string",
            "description": "接口标识符：可以是 Action 名称（如 'CreateCommonMixStream'）、接口路径、OpenAPI operationId 或 api_id",
        },
        "service": {
            "type": "string",
            "description": "可选服务标识（如 'live', 'im' 或已导入 OpenAPI 的 service_id）",
            "nullable": True,
        },
    }
    output_type = "object"

    def __init__(self, allowed_services: tuple[str, ...] | list[str] | None = None):
        super().__init__()
        normalized_allowed = (
            tuple(str(s).strip().lower() for s in allowed_services if str(s).strip())
            if allowed_services is not None
            else None
        )
        _register_tool_deps(self, allowed_services=normalized_allowed)

    def forward(self, api_identifier: str, service: str | None = None) -> dict:
        target = (api_identifier or "").strip()
        allowed_services = _get_tool_dep(self, "allowed_services", None)
        effective_service = (service or "").strip().lower() or None
        if effective_service is None and allowed_services is not None and len(allowed_services) == 1:
            effective_service = allowed_services[0]
        api = resolve_cloud_api(target, service=effective_service)
        if not api:
            return {
                "error": f"未找到接口文档: '{api_identifier}'。请先使用 cloud_search_apis 搜索匹配的接口名。"
            }
        resolved_svc = str(getattr(api, "service_type", "im") or "im").lower()
        if allowed_services is not None and resolved_svc not in allowed_services:
            return {
                "error": f"当前智能体能力范围仅限 {list(allowed_services)}，无权读取服务 '{resolved_svc}' 的接口文档。"
            }

        fields_data = [
            field.to_dict() if hasattr(field, "to_dict") else field
            for field in getattr(api, "fields", [])
        ]
        return {
            "api_id": api.api_id,
            "service": resolved_svc,
            "protocol": str(getattr(api, "protocol", "") or ""),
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

    def __init__(
        self,
        cloud_client: Any | None = None,
        allowed_services: tuple[str, ...] | list[str] | None = None,
    ):
        super().__init__()
        normalized_allowed = (
            tuple(str(s).strip().lower() for s in allowed_services if str(s).strip())
            if allowed_services is not None
            else None
        )
        _register_tool_deps(self, cloud_client=cloud_client, allowed_services=normalized_allowed)

    def forward(
        self,
        action_or_path: str,
        payload: Any = None,
        service: str | None = None,
    ) -> dict[str, Any]:
        target = (action_or_path or "").strip()
        if not target:
            return {"ok": False, "error": "action_or_path 不能为空"}
        allowed_services = _get_tool_dep(self, "allowed_services", None)
        effective_service = (service or "").strip().lower() or None
        if effective_service is None and allowed_services is not None and len(allowed_services) == 1:
            effective_service = allowed_services[0]
        api_meta = resolve_cloud_api(target, service=effective_service)
        if api_meta is None:
            return {
                "ok": False,
                "error": f"未在目录中找到 `{target}`，无法生成结构化预览。",
            }
        resolved_svc = str(
            getattr(api_meta, "service_type", effective_service or "im") or "im"
        ).lower()
        if allowed_services is not None and resolved_svc not in allowed_services:
            return {
                "ok": False,
                "error": f"当前智能体能力范围仅限 {list(allowed_services)}，禁止预览服务 '{resolved_svc}'。",
            }

        from ..cloud_client import UniversalCloudClient

        client = _get_tool_dep(self, "cloud_client") or UniversalCloudClient()
        built_payload = api_meta.build_payload(_coerce_payload_dict(payload))
        return {
            "ok": True,
            "api_id": api_meta.api_id,
            "service": resolved_svc,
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
    allowed_services: tuple[str, ...] | list[str] | None = None,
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

    allowed_set = (
        {str(s).strip().lower() for s in allowed_services if str(s).strip()}
        if allowed_services is not None
        else None
    )
    registry.discover()
    for service in registry.list_services():
        service_id = str(service.get("id") or "").strip().lower()
        if not service_id:
            continue
        if allowed_set is not None and service_id not in allowed_set:
            continue
        if not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", service_id):
            continue
        alias_base = re.sub(r"-+", "_", service_id).strip("_")
        if not alias_base or not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", alias_base):
            continue
        macro_name = f"{alias_base}_call"
        if macro_name in scope:
            continue
        scope[macro_name] = (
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
