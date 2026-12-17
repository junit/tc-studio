"""Agent-independent MCP Server wrapping TC Studio cloud APIs and catalogs."""

from __future__ import annotations

from contextlib import suppress
import json
import re
import threading
from typing import Any, Callable

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

from core.agent.context_assembly import tokenize_for_relevance
from core.cloud_client import UniversalCloudClient
from core.cloud_policy import (
    query_cloud_common_specs,
    redact_cloud_preview,
    resolve_cloud_api,
)
from core.persistence import SqliteAuditStore
from core.registry import registry
from core.runtime_context import runtime_auth_scope, runtime_is_operator
from core.service_registry import infer_api3_service_from_target, is_rest_protocol
from core.tim_client import validate_tim_path

from .policy import (
    CloudMcpPolicy,
    classify_api_access,
    direct_tool_name_for_api,
    evaluate_api_access,
    resolve_direct_tool_apis,
    summarize_policy_coverage,
)

_redact_preview = redact_cloud_preview


class CloudMcpGateway:
    """Pure cloud-API execution & discovery gateway enforced by CloudMcpPolicy."""

    def __init__(
        self,
        policy_provider: Callable[[], CloudMcpPolicy],
        *,
        enforce_operator_role: bool = False,
        cloud_client_factory: Callable[[dict[str, Any] | None], UniversalCloudClient] | None = None,
    ) -> None:
        self.policy_provider = policy_provider
        self.enforce_operator_role = enforce_operator_role
        self._client_factory = cloud_client_factory or (
            lambda cfg: UniversalCloudClient(config=cfg)
        )

    def _current_policy(self) -> CloudMcpPolicy:
        return self.policy_provider()

    def _check_gateway_access(
        self,
        policy: CloudMcpPolicy,
        *,
        require_enabled: bool = True,
    ) -> dict[str, Any] | None:
        if self.enforce_operator_role and not runtime_is_operator.get():
            return {
                "ok": False,
                "blocked": True,
                "error": "当前用户缺少 operator 权限，禁止访问云调用 MCP 网关",
            }
        if require_enabled and not policy.enabled:
            return {
                "ok": False,
                "blocked": True,
                "error": "MCP 云调用网关已停用，请在配置中开启 enabled=true。",
            }
        return None

    def _resolve_cloud_client(
        self, policy: CloudMcpPolicy, env_id: str | None = None
    ) -> UniversalCloudClient:
        requested = (env_id or "").strip()
        if requested:
            if policy.allowed_env_ids and requested not in policy.allowed_env_ids:
                raise PermissionError(
                    f"环境 `{requested}` 不在 MCP 策略允许的环境列表 ({', '.join(policy.allowed_env_ids)}) 内"
                )
            if (
                not policy.allowed_env_ids
                and policy.env_id
                and requested != policy.env_id
            ):
                raise PermissionError(
                    f"MCP 策略已锁定环境 `{policy.env_id}`，禁止切换到 `{requested}`"
                )

        effective_env_id = requested or (policy.env_id or "").strip()
        if not effective_env_id:
            return self._client_factory(None)

        from core.config import load_config_for_env

        cfg = load_config_for_env(effective_env_id)
        return self._client_factory(cfg)

    @staticmethod
    def _record_invoke_audit(
        *,
        policy: CloudMcpPolicy,
        target: str,
        api_id: str | None,
        service: str | None,
        access_level: str,
        matched_rule: str,
        outcome: str,
        dry_run: bool,
        env_id: str | None,
    ) -> None:
        """Write bounded metadata-only MCP invocation audit event (no secrets/payload)."""
        with suppress(Exception):
            scope = runtime_auth_scope.get()
            actor = (scope.subject or "").strip() or "standalone-mcp"
            SqliteAuditStore().append(
                action="mcp_server.cloud.invoke",
                resource_type="cloud_api",
                resource_id=api_id or target,
                outcome=outcome,
                actor_subject=actor,
                issuer=scope.issuer,
                tenant_id=scope.tenant_id,
                metadata={
                    "service": service or "",
                    "access_level": access_level,
                    "matched_rule": matched_rule,
                    "dry_run": bool(dry_run),
                    "env_id": (env_id or policy.env_id or "") or None,
                    "mode": policy.mode,
                },
            )

    def list_cloud_environments(self) -> dict[str, Any]:
        """List non-secret environment metadata and MCP selectability."""
        from core.config import get_environments_payload

        policy = self._current_policy()
        if (denied := self._check_gateway_access(policy)) is not None:
            return denied
        raw = get_environments_payload(mask=True)
        active_id = str(raw.get("active_env_id") or "")
        allowed_set = set(policy.allowed_env_ids)
        items: list[dict[str, Any]] = []
        for env in raw.get("environments") or []:
            eid = str(env.get("id") or "")
            if not eid:
                continue
            if allowed_set:
                selectable = eid in allowed_set
            elif policy.env_id:
                selectable = eid == policy.env_id
            else:
                selectable = True
            configured = []
            if env.get("has_secret"):
                configured.append("im")
            if env.get("has_tc_secret"):
                configured.append("tc_api3")
            if env.get("has_live_push_key"):
                configured.append("live_push")
            if env.get("has_live_play_key"):
                configured.append("live_play")
            items.append(
                {
                    "id": eid,
                    "name": str(env.get("name") or eid),
                    "tags": list(env.get("tags") or []),
                    "is_active": eid == active_id,
                    "is_policy_default": bool(policy.env_id and eid == policy.env_id),
                    "selectable": selectable,
                    "configured_services": configured,
                }
            )
        return {
            "ok": True,
            "active_env_id": active_id,
            "policy_default_env_id": policy.env_id,
            "allowed_env_ids": list(policy.allowed_env_ids),
            "environments": items,
        }

    def policy_snapshot(self) -> dict[str, Any]:
        policy = self._current_policy()
        if (denied := self._check_gateway_access(policy, require_enabled=False)) is not None:
            return denied
        return {
            "policy": policy.model_dump(mode="json"),
            "coverage": summarize_policy_coverage(policy),
        }

    def policy_resource_json(self) -> str:
        return json.dumps(self.policy_snapshot(), ensure_ascii=False, indent=2)

    def list_cloud_services(self) -> dict[str, Any]:
        policy = self._current_policy()
        if (denied := self._check_gateway_access(policy)) is not None:
            return denied
        services = registry.list_services()
        coverage = summarize_policy_coverage(policy)
        allowed_services = set(policy.allowed_services)
        enriched = []
        for srv in services:
            sid = str(srv.get("id") or "")
            svc_stats = coverage["by_service"].get(sid, {"total": 0, "allowed": 0})
            enriched.append(
                {
                    **srv,
                    "policy_enabled": policy.enabled
                    and (not allowed_services or sid.lower() in allowed_services),
                    "allowed_api_count": svc_stats["allowed"],
                }
            )
        return {
            "ok": True,
            "policy_mode": policy.mode,
            "dry_run_only": policy.dry_run_only,
            "services": enriched,
        }

    def search_cloud_apis(
        self,
        query: str = "",
        service: str = "",
        access_level: str = "",
        include_blocked: bool = False,
        limit: int = 25,
    ) -> dict[str, Any]:
        policy = self._current_policy()
        if (denied := self._check_gateway_access(policy)) is not None:
            return denied
        registry.discover()
        clamped_limit = max(1, min(int(limit or 25), 100))
        service_filter = (service or "").strip().lower()
        level_filter = (access_level or "").strip().lower()
        q = (query or "").strip()
        q_lower = q.lower()
        q_tokens = tokenize_for_relevance(q) if q else set()

        scored: list[tuple[float, dict[str, Any]]] = []
        ordered = registry.iter_apis(
            service_type=(service_filter if service_filter and service_filter != "all" else None)
        )

        for api in ordered:
            st = str(getattr(api, "service_type", "im") or "im").lower()
            if service_filter and service_filter != "all" and st != service_filter:
                continue

            api_id = str(getattr(api, "api_id", "") or "")
            decision = evaluate_api_access(
                policy, api_id, api, confirm_high_risk=True
            )
            if level_filter and decision.access_level != level_filter:
                continue
            if not include_blocked and not decision.allowed:
                continue

            cmd = str(getattr(api, "action", "") or getattr(api, "command", "") or "")
            name = str(getattr(api, "name", "") or "")
            cat = str(getattr(api, "category", "") or "")
            sub = str(getattr(api, "subcategory", "") or "")
            desc = str(getattr(api, "description", "") or "")

            score = 0.0
            if q:
                ident_blob = f"{api_id} {cmd} {getattr(api, 'full_command', '')}".lower()
                text_blob = f"{name} {cat} {sub} {desc}".lower()
                if q_lower == api_id.lower() or q_lower == cmd.lower():
                    score = 100.0
                elif q_lower in ident_blob:
                    score = 40.0
                elif q_lower in text_blob:
                    score = 25.0
                else:
                    overlap = q_tokens & tokenize_for_relevance(f"{ident_blob} {text_blob}")
                    if not overlap:
                        continue
                    score = sum(2.0 if len(tok) >= 2 else 0.5 for tok in overlap)
                    if score < 1.0:
                        continue
            else:
                score = 1.0

            scored.append(
                (
                    score,
                    {
                        "api_id": api_id,
                        "name": name,
                        "service": st,
                        "command": cmd,
                        "category": f"{cat}/{sub}" if sub and sub != cat else cat,
                        "access_level": decision.access_level,
                        "allowed_by_policy": decision.allowed,
                        "matched_rule": decision.matched_rule,
                    },
                )
            )

        scored.sort(key=lambda item: (-item[0], item[1]["api_id"]))
        items = [row for _score, row in scored[:clamped_limit]]
        return {
            "ok": True,
            "query": q,
            "total_matched": len(scored),
            "returned": len(items),
            "policy_mode": policy.mode,
            "apis": items,
        }

    def get_cloud_api_doc(self, action_or_path: str) -> dict[str, Any]:
        policy = self._current_policy()
        if (denied := self._check_gateway_access(policy)) is not None:
            return denied
        api_meta = resolve_cloud_api(action_or_path)
        if api_meta is None:
            return {
                "ok": False,
                "error": f"未在官方目录中找到接口 `{action_or_path}`，请先调用 search_cloud_apis 检索。",
            }

        meta = api_meta.to_metadata()
        decision = evaluate_api_access(
            policy, action_or_path, api_meta, confirm_high_risk=True
        )
        doc_detail: dict[str, Any] | None = None
        doc_id = getattr(api_meta, "doc_id", 0)
        if doc_id:
            try:
                from core.doc_syncer import get_doc_by_id

                doc_detail = get_doc_by_id(doc_id)
            except Exception:
                doc_detail = None

        return {
            "ok": True,
            "api": {
                **meta,
                "access_level": decision.access_level,
                "allowed_by_policy": decision.allowed,
                "policy_rule": decision.matched_rule,
                "policy_reason": decision.reason,
            },
            "doc_detail": doc_detail,
        }

    def get_cloud_common_specs(
        self,
        service: str = "live",
        section: str = "summary",
        query: str = "",
        limit: int = 30,
    ) -> dict[str, Any]:
        policy = self._current_policy()
        if (denied := self._check_gateway_access(policy)) is not None:
            return denied
        svc = (service or "live").strip().lower()
        if policy.allowed_services and svc not in policy.allowed_services:
            return {
                "ok": False,
                "blocked": True,
                "error": f"云服务 `{svc}` 不在允许服务列表 ({', '.join(policy.allowed_services)}) 内。",
            }
        return query_cloud_common_specs(
            service=svc,
            section=section,
            query=query,
            limit=limit,
        )

    def preview_cloud_api(
        self,
        action_or_path: str,
        payload: dict[str, Any] | None = None,
        service: str | None = None,
        env_id: str | None = None,
    ) -> dict[str, Any]:
        policy = self._current_policy()
        if (denied := self._check_gateway_access(policy)) is not None:
            return denied
        target = (action_or_path or "").strip()
        if not target:
            return {"ok": False, "error": "action_or_path 不能为空"}

        api_meta = resolve_cloud_api(target, service=service)
        raw_payload = dict(payload or {})
        if api_meta is None:
            return {
                "ok": False,
                "error": f"未在官方目录中找到 `{target}`，无法生成结构化预览。",
            }

        built_payload = api_meta.build_payload(raw_payload)
        try:
            client = self._resolve_cloud_client(policy, env_id=env_id)
        except (PermissionError, RuntimeError, ValueError) as exc:
            return {"ok": False, "blocked": True, "error": str(exc)}
        preview = redact_cloud_preview(client.generate_preview(api_meta, built_payload))
        decision = evaluate_api_access(
            policy, target, api_meta, service=service, confirm_high_risk=False
        )
        return {
            "ok": True,
            "api_id": api_meta.api_id,
            "access_level": decision.access_level,
            "allowed_by_policy": decision.allowed,
            "policy_rule": decision.matched_rule,
            "env_id": (env_id or "").strip() or policy.env_id,
            "preview": preview,
        }

    def invoke_cloud_api(
        self,
        action_or_path: str,
        payload: dict[str, Any] | None = None,
        service: str | None = None,
        dry_run: bool = False,
        confirm_high_risk: bool = False,
        env_id: str | None = None,
    ) -> dict[str, Any]:
        policy = self._current_policy()
        target = (action_or_path or "").strip()
        if not target:
            return {"ok": False, "error": "action_or_path 不能为空"}

        api_meta = resolve_cloud_api(target, service=service)
        resolved_api_id = getattr(api_meta, "api_id", None) if api_meta is not None else None
        resolved_service = (
            getattr(api_meta, "service_type", None) if api_meta is not None else service
        )
        effective_dry_run = bool(dry_run or policy.dry_run_only)

        if self.enforce_operator_role and not runtime_is_operator.get():
            access_level = classify_api_access(target, api_meta)
            self._record_invoke_audit(
                policy=policy,
                target=target,
                api_id=resolved_api_id,
                service=resolved_service,
                access_level=access_level,
                matched_rule="operator_role_required",
                outcome="BLOCKED",
                dry_run=effective_dry_run,
                env_id=env_id,
            )
            return {
                "ok": False,
                "blocked": True,
                "access_level": access_level,
                "error": "当前用户缺少 operator 权限，禁止访问云调用 MCP 网关",
            }

        decision = evaluate_api_access(
            policy,
            target,
            api_meta,
            service=service,
            confirm_high_risk=confirm_high_risk,
            dry_run=effective_dry_run,
        )
        if not decision.allowed:
            self._record_invoke_audit(
                policy=policy,
                target=target,
                api_id=resolved_api_id,
                service=resolved_service,
                access_level=decision.access_level,
                matched_rule=decision.matched_rule,
                outcome="BLOCKED",
                dry_run=effective_dry_run,
                env_id=env_id,
            )
            return {
                "ok": False,
                "blocked": True,
                "requires_confirmation": decision.requires_confirmation,
                "access_level": decision.access_level,
                "matched_rule": decision.matched_rule,
                "error": decision.reason,
            }

        raw_payload = dict(payload or {})
        if effective_dry_run:
            if api_meta is not None:
                preview_res = self.preview_cloud_api(
                    target, payload=raw_payload, service=service, env_id=env_id
                )
                self._record_invoke_audit(
                    policy=policy,
                    target=target,
                    api_id=resolved_api_id,
                    service=resolved_service,
                    access_level=decision.access_level,
                    matched_rule=decision.matched_rule,
                    outcome="DRY_RUN" if preview_res.get("ok") else "BLOCKED",
                    dry_run=True,
                    env_id=env_id,
                )
                return {
                    **preview_res,
                    "dry_run": True,
                    "dry_run_enforced_by_policy": policy.dry_run_only,
                }
            self._record_invoke_audit(
                policy=policy,
                target=target,
                api_id=resolved_api_id,
                service=resolved_service,
                access_level=decision.access_level,
                matched_rule=decision.matched_rule,
                outcome="DRY_RUN",
                dry_run=True,
                env_id=env_id,
            )
            return {
                "ok": True,
                "dry_run": True,
                "dry_run_enforced_by_policy": policy.dry_run_only,
                "target": target,
                "payload": raw_payload,
            }

        try:
            client = self._resolve_cloud_client(policy, env_id=env_id)
        except (PermissionError, RuntimeError, ValueError) as exc:
            self._record_invoke_audit(
                policy=policy,
                target=target,
                api_id=resolved_api_id,
                service=resolved_service,
                access_level=decision.access_level,
                matched_rule="env_policy",
                outcome="BLOCKED",
                dry_run=False,
                env_id=env_id,
            )
            return {"ok": False, "blocked": True, "error": str(exc)}

        try:
            if api_meta is not None:
                built_payload = api_meta.build_payload(raw_payload)
                result = client.invoke_api(api_meta, built_payload)
                out = {
                    "ok": True,
                    "api_id": api_meta.api_id,
                    "service": getattr(api_meta, "service_type", service or "im"),
                    "access_level": decision.access_level,
                    "result": result,
                }
            else:
                api3_resolved = infer_api3_service_from_target(target, service)
                if api3_resolved is not None:
                    svc_desc, api3_action = api3_resolved
                    if not re.fullmatch(r"[A-Za-z0-9_]{1,128}", api3_action):
                        return {"ok": False, "error": f"非法的 {svc_desc.short_name} Action 名称"}
                    result = client.tc3_client.invoke(
                        service=svc_desc.id,
                        action=api3_action,
                        version=svc_desc.default_version,
                        payload=raw_payload,
                    )
                    out = {
                        "ok": True,
                        "api_id": target,
                        "service": svc_desc.id,
                        "access_level": decision.access_level,
                        "result": result,
                    }
                else:
                    svc_path, cmd_path = validate_tim_path("", target)
                    result = client.tim_client.invoke(svc_path, cmd_path, raw_payload)
                    out = {
                        "ok": True,
                        "api_id": f"{svc_path}/{cmd_path}",
                        "service": "im",
                        "access_level": decision.access_level,
                        "result": result,
                    }
        except Exception as exc:
            self._record_invoke_audit(
                policy=policy,
                target=target,
                api_id=resolved_api_id,
                service=resolved_service,
                access_level=decision.access_level,
                matched_rule=decision.matched_rule,
                outcome="ERROR",
                dry_run=False,
                env_id=env_id,
            )
            return {"ok": False, "error": f"调用接口 {target} 失败: {exc!s}"}

        self._record_invoke_audit(
            policy=policy,
            target=target,
            api_id=resolved_api_id or out.get("api_id"),
            service=out.get("service"),
            access_level=decision.access_level,
            matched_rule=decision.matched_rule,
            outcome="SUCCESS",
            dry_run=False,
            env_id=env_id,
        )
        return out

    def generate_live_stream_urls(
        self,
        stream_name: str,
        domain: str | None = None,
        app_name: str = "live",
        expire_seconds: int = 86400,
        env_id: str | None = None,
    ) -> dict[str, Any]:
        policy = self._current_policy()
        if (denied := self._check_gateway_access(policy)) is not None:
            return denied
        if policy.allowed_services and "live" not in policy.allowed_services:
            return {"ok": False, "blocked": True, "error": "策略未开放云直播 (live) 服务"}

        clean_stream = str(stream_name or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", clean_stream):
            return {"ok": False, "error": "stream_name 格式非法（仅允许字母数字及 _.-，长度 1-128）"}
        clean_app = str(app_name or "live").strip()
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", clean_app):
            return {"ok": False, "error": "app_name 格式非法（仅允许字母数字及 _.-，长度 1-128）"}
        try:
            exp_seconds = int(expire_seconds)
        except (TypeError, ValueError):
            return {"ok": False, "error": "expire_seconds 必须是整数"}
        if exp_seconds < 60 or exp_seconds > 604800:
            return {"ok": False, "error": "expire_seconds 必须在 60 到 604800 秒之间"}

        clean_domain: str | None = None
        if domain is not None and str(domain).strip():
            clean_domain = str(domain).strip()
            if ".." in clean_domain or not re.fullmatch(r"[A-Za-z0-9.-]{1,253}", clean_domain):
                return {"ok": False, "error": "domain 格式非法（仅允许合法主机名，不得包含协议或路径）"}

        from core.live_util import generate_live_play_urls, generate_live_push_url
        from core.namespace import get_env

        try:
            client = self._resolve_cloud_client(policy, env_id=env_id)
        except (PermissionError, RuntimeError, ValueError) as exc:
            return {"ok": False, "blocked": True, "error": str(exc)}
        cfg = client.config
        push_domain = (
            clean_domain
            or cfg.get("live_push_domain")
            or get_env("LIVE_DEFAULT_PUSH_DOMAIN", default="push.yourdomain.com")
        )
        play_domain = (
            clean_domain
            or cfg.get("live_play_domain")
            or get_env("LIVE_DEFAULT_PLAY_DOMAIN", default="play.yourdomain.com")
        )
        urls = {
            "ok": True,
            "push": generate_live_push_url(
                domain=push_domain,
                stream_name=clean_stream,
                key=cfg.get("live_push_key"),
                expire_seconds=exp_seconds,
                app_name=clean_app,
            ),
            "play": generate_live_play_urls(
                domain=play_domain,
                stream_name=clean_stream,
                key=cfg.get("live_play_key"),
                expire_seconds=exp_seconds,
                app_name=clean_app,
            ),
        }
        with suppress(Exception):
            scope = runtime_auth_scope.get()
            actor = (scope.subject or "").strip() or "standalone-mcp"
            SqliteAuditStore().append(
                action="mcp_server.live_stream_url.generate",
                resource_type="live_stream",
                resource_id=clean_stream,
                outcome="SUCCESS",
                actor_subject=actor,
                issuer=scope.issuer,
                tenant_id=scope.tenant_id,
                metadata={
                    "app_name": clean_app,
                    "expire_seconds": exp_seconds,
                    "env_id": (env_id or policy.env_id or "") or None,
                },
            )
        return urls


def build_mcp_server(
    policy_provider: Callable[[], CloudMcpPolicy],
    *,
    name: str = "TC Studio Cloud Gateway",
    enforce_operator_role: bool = False,
    cloud_client_factory: Callable[[dict[str, Any] | None], UniversalCloudClient] | None = None,
) -> tuple[MCPServer, Callable[[], list[str]], CloudMcpGateway]:
    """Build an MCPServer with core meta-tools + dynamically synced allowlisted API tools."""
    gateway = CloudMcpGateway(
        policy_provider,
        enforce_operator_role=enforce_operator_role,
        cloud_client_factory=cloud_client_factory,
    )
    server = MCPServer(
        name=name,
        instructions=(
            "TC Studio 腾讯云多业务云调用 MCP 网关。"
            "优先用 search_cloud_apis / get_cloud_api_doc 查询参数规范，"
            "再用 preview_cloud_api 预览或 invoke_cloud_api 调用。"
            "所有调用严格受服务端配置的只读/标准/完全模式与白黑名单策略约束。"
        ),
    )

    @server.resource("tc://policy", mime_type="application/json")
    def get_mcp_policy_resource() -> str:
        """Read current TC Cloud MCP exposure policy and coverage statistics."""
        return gateway.policy_resource_json()

    @server.tool(
        annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False)
    )
    def list_cloud_services() -> dict[str, Any]:
        """列出 TC Studio 已注册的腾讯云产品服务及当前 MCP 策略开放情况。"""
        return gateway.list_cloud_services()

    @server.tool(
        annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False)
    )
    def search_cloud_apis(
        query: str = "",
        service: str = "",
        access_level: str = "",
        include_blocked: bool = False,
        limit: int = 25,
    ) -> dict[str, Any]:
        """按关键字、云服务或权限级别检索开放的腾讯云接口目录。"""
        return gateway.search_cloud_apis(
            query=query,
            service=service,
            access_level=access_level,
            include_blocked=include_blocked,
            limit=limit,
        )

    @server.tool(
        annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False)
    )
    def get_cloud_api_doc(action_or_path: str) -> dict[str, Any]:
        """获取指定腾讯云 API 的完整参数定义、示例请求、官方文档说明及当前策略判定。"""
        return gateway.get_cloud_api_doc(action_or_path)

    @server.tool(
        annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False)
    )
    def get_cloud_common_specs(
        service: str = "live",
        section: str = "summary",
        query: str = "",
        limit: int = 30,
    ) -> dict[str, Any]:
        """读取云产品公共规范（请求结构、数据结构 structs、错误码 errors、附录 mappings）。"""
        return gateway.get_cloud_common_specs(
            service=service, section=section, query=query, limit=limit
        )

    @server.tool(
        annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False)
    )
    def list_cloud_environments() -> dict[str, Any]:
        """列出可用云环境摘要（仅返回 ID/名称/标签与已配置服务标志，绝不返回密钥）。"""
        return gateway.list_cloud_environments()

    @server.tool(
        annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False)
    )
    def preview_cloud_api(
        action_or_path: str,
        payload: dict[str, Any] | None = None,
        service: str | None = None,
        env_id: str | None = None,
    ) -> dict[str, Any]:
        """在不发送真实网络请求的前提下，组装参数并生成脱敏后的请求预览与 cURL。"""
        return gateway.preview_cloud_api(
            action_or_path=action_or_path, payload=payload, service=service, env_id=env_id
        )

    @server.tool(
        annotations=ToolAnnotations(
            readOnlyHint=False, destructiveHint=True, openWorldHint=True
        )
    )
    def invoke_cloud_api(
        action_or_path: str,
        payload: dict[str, Any] | None = None,
        service: str | None = None,
        dry_run: bool = False,
        confirm_high_risk: bool = False,
        env_id: str | None = None,
    ) -> dict[str, Any]:
        """受策略控制的统一云接口调用工具；高危接口需先确认后再传入 confirm_high_risk=true。"""
        return gateway.invoke_cloud_api(
            action_or_path=action_or_path,
            payload=payload,
            service=service,
            dry_run=dry_run,
            confirm_high_risk=confirm_high_risk,
            env_id=env_id,
        )

    @server.tool(
        annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False)
    )
    def generate_live_stream_urls(
        stream_name: str,
        domain: str | None = None,
        app_name: str = "live",
        expire_seconds: int = 86400,
        env_id: str | None = None,
    ) -> dict[str, Any]:
        """生成云直播 RTMP/WebRTC 推流与 FLV/HLS 播放鉴权地址（仅本地签名计算）。"""
        return gateway.generate_live_stream_urls(
            stream_name=stream_name,
            domain=domain,
            app_name=app_name,
            expire_seconds=expire_seconds,
            env_id=env_id,
        )

    sync_lock = threading.Lock()
    registered_direct: set[str] = set()

    def _make_direct_tool(api_meta: Any) -> Callable[..., dict[str, Any]]:
        canonical_id = str(getattr(api_meta, "api_id", "") or getattr(api_meta, "command", ""))
        svc = str(getattr(api_meta, "service_type", "im") or "im")

        def _direct_call(
            payload: dict[str, Any] | None = None,
            dry_run: bool = False,
            confirm_high_risk: bool = False,
            env_id: str | None = None,
        ) -> dict[str, Any]:
            return gateway.invoke_cloud_api(
                canonical_id,
                payload=payload,
                service=svc,
                dry_run=dry_run,
                confirm_high_risk=confirm_high_risk,
                env_id=env_id,
            )

        fields_hint = ", ".join(
            f"{getattr(f, 'name', '')}{'*' if getattr(f, 'required', False) else ''}"
            for f in (getattr(api_meta, "fields", None) or ())[:12]
        )
        _direct_call.__doc__ = (
            f"[{svc.upper()}] {getattr(api_meta, 'name', canonical_id)} ({getattr(api_meta, 'command', canonical_id)}).\n"
            f"{getattr(api_meta, 'description', '')}\n"
            f"常用字段 (*必填): {fields_hint or '见 get_cloud_api_doc'}"
        )
        return _direct_call

    def sync_direct_tools() -> list[str]:
        with sync_lock:
            policy = policy_provider()
            desired_apis = resolve_direct_tool_apis(policy)
            desired_map = {direct_tool_name_for_api(api): api for api in desired_apis}

            for old_name in list(registered_direct - set(desired_map)):
                try:
                    server.remove_tool(old_name)
                except Exception:
                    pass
                registered_direct.discard(old_name)

            for tool_name, api_meta in desired_map.items():
                if tool_name in registered_direct:
                    try:
                        server.remove_tool(tool_name)
                    except Exception:
                        pass
                lvl = classify_api_access(api_meta.api_id, api_meta)
                annotations = ToolAnnotations(
                    readOnlyHint=(lvl == "read"),
                    destructiveHint=(lvl == "high_risk"),
                    openWorldHint=True,
                )
                fn = _make_direct_tool(api_meta)
                server.add_tool(
                    fn,
                    name=tool_name,
                    title=str(getattr(api_meta, "name", tool_name)),
                    description=fn.__doc__,
                    annotations=annotations,
                )
                registered_direct.add(tool_name)

            return sorted(registered_direct)

    sync_direct_tools()
    return server, sync_direct_tools, gateway
