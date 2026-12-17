"""OpenAPI 3.0/3.1 specification parser, schema flattener, and risk classifier."""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import yaml

from .agent.constants import HIGH_RISK_API_KEYWORDS
from .agent.risk import (
    _COMPOUND_DESTRUCTIVE_VERBS,
    _DESTRUCTIVE_VERBS,
    _tokenize_identifier,
)
from .extensions.network import origin
from .openapi_client import DEFAULT_MAX_OPENAPI_SPEC_BYTES, _run_guarded_http_request
from .runtime_context import AuthScope, runtime_auth_scope

MAX_OPENAPI_SPEC_BYTES = DEFAULT_MAX_OPENAPI_SPEC_BYTES
MAX_OPENAPI_ENDPOINTS = 500
RESERVED_SERVICE_IDS = frozenset({"im", "tim", "live", "trtc", "vod", "cvm"})
SUPPORTED_HTTP_METHODS = ("get", "post", "put", "patch", "delete", "head", "options")

_MAX_REF_DEPTH = 10
_MAX_FIELD_DEPTH = 4
_SERVICE_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{1,31}$")


def slugify_service_id(raw: str) -> str:
    cleaned = re.sub(r"[^a-z0-9_-]+", "_", str(raw or "").strip().lower()).strip("_-")
    if not cleaned:
        raise ValueError("服务标识 (service_id) 不能为空，且只能包含小写字母、数字、下划线或连字符")
    if not cleaned[0].isalpha():
        cleaned = f"svc_{cleaned}"
    cleaned = cleaned[:32].rstrip("_-")
    if not _SERVICE_ID_RE.match(cleaned):
        raise ValueError("服务标识格式无效，需为 2-32 位小写字母/数字/下划线/连字符")
    if cleaned in RESERVED_SERVICE_IDS:
        raise ValueError(f"服务标识 '{cleaned}' 为系统保留名称，请换一个内部服务标识")
    return cleaned


def validate_base_url(raw_url: str) -> str:
    url = str(raw_url or "").strip().rstrip("/")
    if not url:
        raise ValueError("请在 Base URL 中提供完整的 http:// 或 https:// 服务地址")
    origin(url)
    parsed = urlsplit(url)
    clean_path = parsed.path.rstrip("/")
    return urlunsplit((parsed.scheme, parsed.netloc, clean_path, "", ""))


def parse_spec_text(raw_text: str) -> dict[str, Any]:
    if not isinstance(raw_text, str) or not raw_text.strip():
        raise ValueError("OpenAPI 文档内容不能为空")
    encoded = raw_text.encode("utf-8")
    if len(encoded) > MAX_OPENAPI_SPEC_BYTES:
        raise ValueError(f"OpenAPI 文档大小不能超过 {MAX_OPENAPI_SPEC_BYTES // (1024 * 1024)} MiB")

    parsed: Any = None
    stripped = raw_text.lstrip()
    if stripped.startswith("{"):
        try:
            parsed = json.loads(raw_text)
        except json.JSONDecodeError:
            parsed = None

    if parsed is None:
        try:
            parsed = yaml.safe_load(raw_text)
        except yaml.YAMLError as exc:
            raise ValueError(f"OpenAPI JSON/YAML 解析失败: {exc}") from exc

    if not isinstance(parsed, dict):
        raise ValueError("OpenAPI 文档根节点必须是 JSON/YAML 对象")

    if "swagger" in parsed and "openapi" not in parsed:
        raise ValueError("当前仅支持 OpenAPI 3.0/3.1 规范，请先将 Swagger 2.0 转换为 OpenAPI 3.0 后导入")

    version = str(parsed.get("openapi") or "").strip()
    if not version.startswith("3."):
        raise ValueError(f"不支持的 OpenAPI 版本 '{version or 'unknown'}'，仅支持 3.0/3.1")
    return parsed


def fetch_openapi_spec(
    spec_url: str,
    *,
    scope: AuthScope | None = None,
    timeout: float = 15.0,
) -> str:
    clean_url = str(spec_url or "").strip()
    origin(clean_url)
    status_code, _, raw_bytes = _run_guarded_http_request(
        method="GET",
        url=clean_url,
        headers={"Accept": "application/json, application/yaml, text/yaml, */*"},
        json_body=None,
        secret_header_names=set(),
        scope=scope or runtime_auth_scope.get(),
        timeout=timeout,
        max_response_bytes=MAX_OPENAPI_SPEC_BYTES,
    )
    if status_code < 200 or status_code >= 300:
        raise ValueError(f"拉取 OpenAPI 文档失败: HTTP {status_code}")
    return raw_bytes.decode("utf-8", errors="replace")


def _lookup_json_pointer(doc: dict[str, Any], ref: str) -> Any:
    if not ref.startswith("#/"):
        raise ValueError(f"安全策略禁止引用外部 $ref 地址: {ref}")
    current: Any = doc
    for raw_part in ref[2:].split("/"):
        part = raw_part.replace("~1", "/").replace("~0", "~")
        if isinstance(current, dict) and part in current:
            current = current[part]
        elif isinstance(current, list) and part.isdigit() and int(part) < len(current):
            current = current[int(part)]
        else:
            raise ValueError(f"无法解析 OpenAPI 本地引用: {ref}")
    return current


def _resolve_ref(
    doc: dict[str, Any],
    node: Any,
    *,
    depth: int = 0,
    seen: frozenset[str] = frozenset(),
) -> Any:
    if not isinstance(node, dict) or "$ref" not in node:
        return node
    if depth >= _MAX_REF_DEPTH:
        return {}
    ref = str(node["$ref"]).strip()
    if not ref.startswith("#/"):
        raise ValueError(f"安全策略禁止引用外部 $ref 地址: {ref}")
    if ref in seen:
        return {}
    target = _lookup_json_pointer(doc, ref)
    if isinstance(target, dict):
        siblings = {k: v for k, v in node.items() if k != "$ref"}
        merged = {**target, **siblings} if siblings else dict(target)
        return _resolve_ref(doc, merged, depth=depth + 1, seen=seen | {ref})
    return target


def _resolve_schema(
    doc: dict[str, Any],
    schema: Any,
    *,
    depth: int = 0,
    seen: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    resolved = _resolve_ref(doc, schema, depth=depth, seen=seen)
    if not isinstance(resolved, dict):
        return {}
    if depth >= _MAX_REF_DEPTH:
        return resolved

    all_of = resolved.get("allOf")
    if isinstance(all_of, list) and all_of:
        combined_props: dict[str, Any] = dict(resolved.get("properties") or {})
        combined_req: list[str] = list(resolved.get("required") or [])
        base_copy = {k: v for k, v in resolved.items() if k != "allOf"}
        for sub in all_of:
            sub_resolved = _resolve_schema(doc, sub, depth=depth + 1, seen=seen)
            if isinstance(sub_resolved.get("properties"), dict):
                combined_props.update(sub_resolved["properties"])
            if isinstance(sub_resolved.get("required"), list):
                for item in sub_resolved["required"]:
                    if item not in combined_req:
                        combined_req.append(str(item))
            if not base_copy.get("type") and sub_resolved.get("type"):
                base_copy["type"] = sub_resolved["type"]
        if combined_props:
            base_copy["type"] = "object"
            base_copy["properties"] = combined_props
        if combined_req:
            base_copy["required"] = combined_req
        return base_copy

    for composite_key in ("oneOf", "anyOf"):
        variants = resolved.get(composite_key)
        if isinstance(variants, list) and variants and not resolved.get("properties") and not resolved.get("type"):
            first = _resolve_schema(doc, variants[0], depth=depth + 1, seen=seen)
            return {**first, **{k: v for k, v in resolved.items() if k != composite_key}}
    return resolved


def _map_schema_type(schema: dict[str, Any]) -> str:
    raw_type = schema.get("type")
    if isinstance(raw_type, list):
        non_null = [t for t in raw_type if t != "null"]
        raw_type = non_null[0] if non_null else "string"
    t = str(raw_type or "").lower()
    if t in {"integer", "number"}:
        return "number"
    if t == "boolean":
        return "boolean"
    if t == "array":
        return "list"
    if t == "object" or isinstance(schema.get("properties"), dict):
        return "json"
    return "string"


def _sample_value_for_schema(
    doc: dict[str, Any],
    schema: dict[str, Any],
    name_hint: str = "",
    *,
    depth: int = 0,
) -> Any:
    if depth >= _MAX_FIELD_DEPTH:
        return ""
    resolved = _resolve_schema(doc, schema)
    if "example" in resolved and resolved["example"] is not None:
        return resolved["example"]
    if "default" in resolved and resolved["default"] is not None:
        return resolved["default"]
    enum_vals = resolved.get("enum")
    if isinstance(enum_vals, list) and enum_vals:
        return enum_vals[0]

    mapped = _map_schema_type(resolved)
    if mapped == "number":
        return 0 if resolved.get("type") == "integer" else 0.0
    if mapped == "boolean":
        return False
    if mapped == "list":
        item_schema = resolved.get("items")
        if isinstance(item_schema, dict):
            return [_sample_value_for_schema(doc, item_schema, name_hint, depth=depth + 1)]
        return []
    if mapped == "json":
        props = resolved.get("properties")
        if isinstance(props, dict):
            return {
                str(k): _sample_value_for_schema(doc, v, str(k), depth=depth + 1)
                for k, v in list(props.items())[:12]
                if isinstance(v, dict)
            }
        return {}
    return name_hint or "string"


def _schema_to_fields(
    doc: dict[str, Any],
    schema: dict[str, Any],
    *,
    depth: int = 0,
) -> list[dict[str, Any]]:
    resolved = _resolve_schema(doc, schema)
    props = resolved.get("properties")
    if not isinstance(props, dict) or depth >= _MAX_FIELD_DEPTH:
        return []
    required_set = {str(r) for r in (resolved.get("required") or [])}
    fields: list[dict[str, Any]] = []
    for prop_name, prop_raw in props.items():
        if not isinstance(prop_raw, dict):
            continue
        prop_resolved = _resolve_schema(doc, prop_raw)
        field_type = _map_schema_type(prop_resolved)
        desc = str(prop_resolved.get("description") or prop_resolved.get("title") or "").strip()
        example = prop_resolved.get("example")
        placeholder = str(example) if example is not None else ""
        field_dict: dict[str, Any] = {
            "name": str(prop_name),
            "label": str(prop_resolved.get("title") or prop_name),
            "type": field_type,
            "required": str(prop_name) in required_set,
            "default": prop_resolved.get("default"),
            "placeholder": placeholder,
            "help_text": desc,
            "aliases": [],
        }
        if field_type == "json" and isinstance(prop_resolved.get("properties"), dict) and depth + 1 < _MAX_FIELD_DEPTH:
            field_dict["sub_fields"] = _schema_to_fields(doc, prop_resolved, depth=depth + 1)
        elif field_type == "list" and isinstance(prop_resolved.get("items"), dict) and depth + 1 < _MAX_FIELD_DEPTH:
            item_res = _resolve_schema(doc, prop_resolved["items"])
            if isinstance(item_res.get("properties"), dict):
                field_dict["item_schema"] = {
                    "struct_name": str(item_res.get("title") or prop_name),
                    "fields": _schema_to_fields(doc, item_res, depth=depth + 1),
                }
        fields.append(field_dict)
    return fields


def _extract_server_base_url(doc: dict[str, Any], explicit_base_url: str) -> str:
    if explicit_base_url and explicit_base_url.strip():
        return validate_base_url(explicit_base_url)

    servers = doc.get("servers")
    if isinstance(servers, list) and servers:
        first = servers[0]
        if isinstance(first, dict) and first.get("url"):
            candidate = str(first["url"]).strip()
            variables = first.get("variables")
            if isinstance(variables, dict):
                for var_name, var_spec in variables.items():
                    if isinstance(var_spec, dict) and var_spec.get("default") is not None:
                        candidate = candidate.replace(
                            f"{{{var_name}}}", str(var_spec["default"])
                        )
            if candidate.startswith(("http://", "https://")):
                return validate_base_url(candidate)
    raise ValueError("OpenAPI 文档未包含完整的 http(s):// servers URL，请手动填写 Base URL")


def classify_openapi_operation(
    http_method: str,
    operation_id: str,
    path_template: str,
) -> tuple[str, bool, str]:
    """Return (risk_level, is_destructive, access_level) for one OpenAPI endpoint."""
    method = str(http_method or "GET").strip().upper()
    if method == "DELETE":
        return "high", True, "high_risk"
    if method in {"GET", "HEAD", "OPTIONS"}:
        return "low", False, "read"

    tokens = list(_tokenize_identifier(operation_id))
    for seg in str(path_template or "").split("/"):
        cleaned = seg.strip()
        if cleaned and not (cleaned.startswith("{") and cleaned.endswith("}")):
            tokens.extend(_tokenize_identifier(cleaned))

    keywords = {str(k).strip().lower() for k in HIGH_RISK_API_KEYWORDS if str(k).strip()}
    if any(tok in _DESTRUCTIVE_VERBS or tok in keywords for tok in tokens):
        return "high", True, "high_risk"
    if any(
        tok.startswith(verb) or tok.endswith(verb)
        for tok in tokens
        for verb in _COMPOUND_DESTRUCTIVE_VERBS
    ):
        return "high", True, "high_risk"
    return "medium", False, "write"


def _apply_risk_level(item: dict[str, Any], access_level: str) -> None:
    item["access_level"] = access_level
    if access_level == "high_risk":
        item["risk_level"] = "high"
        item["is_destructive"] = True
    elif access_level == "write":
        item["risk_level"] = "medium"
        item["is_destructive"] = False
    else:
        item["risk_level"] = "low"
        item["is_destructive"] = False


def build_openapi_catalog(
    doc: dict[str, Any],
    *,
    service_id: str,
    service_name: str = "",
    base_url: str = "",
    existing_catalog: list[dict[str, Any]] | None = None,
    risk_overrides: dict[str, str] | None = None,
) -> dict[str, Any]:
    clean_service_id = slugify_service_id(service_id)
    resolved_base_url = _extract_server_base_url(doc, base_url)
    info = doc.get("info") if isinstance(doc.get("info"), dict) else {}
    resolved_name = (
        str(service_name or "").strip()
        or str(info.get("title") or "").strip()
        or clean_service_id.upper()
    )
    resolved_short_name = resolved_name[:24]
    resolved_desc = str(info.get("description") or f"通过 OpenAPI 3.0 导入的内部服务：{resolved_name}").strip()
    api_version = str(info.get("version") or "1.0.0").strip()

    paths = doc.get("paths")
    if not isinstance(paths, dict) or not paths:
        raise ValueError("OpenAPI 文档中未定义任何 paths 接口")

    existing_by_id = {
        str(item.get("api_id") or ""): item
        for item in (existing_catalog or [])
        if isinstance(item, dict) and item.get("api_id")
    }
    overrides = dict(risk_overrides or {})

    endpoints: list[dict[str, Any]] = []
    seen_op_ids: set[str] = set()
    preserved_high_risk = 0

    for raw_path, path_item in paths.items():
        if not isinstance(path_item, dict):
            continue
        path_template = "/" + str(raw_path).lstrip("/")
        path_params = path_item.get("parameters") if isinstance(path_item.get("parameters"), list) else []

        for method in SUPPORTED_HTTP_METHODS:
            op = path_item.get(method)
            if not isinstance(op, dict):
                continue
            if len(endpoints) >= MAX_OPENAPI_ENDPOINTS:
                raise ValueError(f"单次导入接口数量超过上限 ({MAX_OPENAPI_ENDPOINTS})")

            raw_op_id = str(op.get("operationId") or "").strip()
            if raw_op_id:
                base_op_id = re.sub(r"[^a-zA-Z0-9_.-]+", "_", raw_op_id).strip("_.") or f"{method}_endpoint"
            else:
                path_slug = re.sub(r"[^a-zA-Z0-9]+", "_", path_template).strip("_") or "root"
                base_op_id = f"{method}_{path_slug}"

            op_id = base_op_id
            suffix = 2
            while op_id.lower() in seen_op_ids:
                op_id = f"{base_op_id}_{suffix}"
                suffix += 1
            seen_op_ids.add(op_id.lower())

            api_id = f"{clean_service_id}_{op_id}"
            tags = [str(t).strip() for t in (op.get("tags") or []) if str(t).strip()]
            category = tags[0] if tags else "默认分组"
            subcategory = tags[1] if len(tags) > 1 else "常规"
            summary = str(op.get("summary") or op_id).strip()
            description = str(op.get("description") or op.get("summary") or "").strip()

            # Merge path-level and operation-level parameters (operation wins by (in, name))
            merged_params: dict[tuple[str, str], dict[str, Any]] = {}
            for raw_param in [*path_params, *(op.get("parameters") or [])]:
                resolved_p = _resolve_ref(doc, raw_param)
                if not isinstance(resolved_p, dict):
                    continue
                p_name = str(resolved_p.get("name") or "").strip()
                p_in = str(resolved_p.get("in") or "query").strip().lower()
                if not p_name or p_in not in {"path", "query", "header"}:
                    continue
                merged_params[(p_in, p_name)] = resolved_p

            fields: list[dict[str, Any]] = []
            param_locations: dict[str, str] = {}
            sample_payload: dict[str, Any] = {}

            for (p_in, p_name), param_obj in merged_params.items():
                param_schema = _resolve_schema(doc, param_obj.get("schema") or {})
                f_type = _map_schema_type(param_schema)
                required = True if p_in == "path" else bool(param_obj.get("required", False))
                help_text = str(param_obj.get("description") or "").strip()
                param_locations[p_name] = p_in
                sample_val = _sample_value_for_schema(doc, param_schema, p_name)
                sample_payload[p_name] = sample_val
                fields.append(
                    {
                        "name": p_name,
                        "label": f"{p_name} ({p_in})",
                        "type": f_type,
                        "required": required,
                        "default": param_schema.get("default"),
                        "placeholder": str(sample_val) if sample_val is not None else "",
                        "help_text": help_text or f"{p_in} 参数",
                        "aliases": [],
                    }
                )

            raw_req_body = op.get("requestBody")
            if raw_req_body is not None:
                req_body = _resolve_ref(doc, raw_req_body)
                if isinstance(req_body, dict):
                    content = req_body.get("content") if isinstance(req_body.get("content"), dict) else {}
                    media_obj = (
                        content.get("application/json")
                        or content.get("application/*+json")
                        or content.get("*/*")
                    )
                    if isinstance(media_obj, dict) and isinstance(media_obj.get("schema"), dict):
                        body_schema = _resolve_schema(doc, media_obj["schema"])
                        body_fields = _schema_to_fields(doc, body_schema)
                        if body_fields:
                            seen_names = {f["name"] for f in fields}
                            for bf in body_fields:
                                if bf["name"] not in seen_names:
                                    fields.append(bf)
                                    seen_names.add(bf["name"])
                                param_locations.setdefault(bf["name"], "body")
                            body_sample = _sample_value_for_schema(doc, body_schema, "body")
                            if isinstance(body_sample, dict):
                                for bk, bv in body_sample.items():
                                    sample_payload.setdefault(bk, bv)

            risk_level, is_destructive, access_level = classify_openapi_operation(
                method.upper(),
                op_id,
                path_template,
            )
            item: dict[str, Any] = {
                "api_id": api_id,
                "service_type": clean_service_id,
                "protocol": "openapi",
                "name": summary,
                "category": category,
                "subcategory": subcategory,
                "path": [category, subcategory],
                "service_name": clean_service_id,
                "command": op_id,
                "raw_command": op_id,
                "action": op_id,
                "version": api_version,
                "http_method": method.upper(),
                "path_template": path_template,
                "param_locations": param_locations,
                "endpoint": resolved_base_url,
                "doc_url": "",
                "description": description or f"{method.upper()} {path_template}",
                "risk_level": risk_level,
                "is_destructive": is_destructive,
                "access_level": access_level,
                "fields": fields,
                "sample_payload": sample_payload,
            }

            if api_id in overrides and overrides[api_id] in {"read", "write", "high_risk"}:
                _apply_risk_level(item, overrides[api_id])
            elif api_id in existing_by_id:
                prev = existing_by_id[api_id]
                prev_high = (
                    prev.get("is_destructive") is True
                    or str(prev.get("risk_level") or "").lower() in {"high", "high_risk", "destructive"}
                    or str(prev.get("access_level") or "").lower() == "high_risk"
                )
                if prev_high and item["access_level"] != "high_risk":
                    _apply_risk_level(item, "high_risk")
                    preserved_high_risk += 1

            endpoints.append(item)

    if not endpoints:
        raise ValueError("OpenAPI 文档中未解析到任何可用 HTTP 接口")

    canonical_json = json.dumps(endpoints, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    spec_hash = hashlib.sha256(canonical_json.encode("utf-8")).hexdigest()

    new_ids = {ep["api_id"] for ep in endpoints}
    old_ids = set(existing_by_id.keys())
    added_ids = sorted(new_ids - old_ids)
    removed_ids = sorted(old_ids - new_ids)
    updated_count = 0
    unchanged_count = 0
    for ep in endpoints:
        eid = ep["api_id"]
        if eid not in existing_by_id:
            continue
        prev = existing_by_id[eid]
        if (
            prev.get("http_method") != ep.get("http_method")
            or prev.get("path_template") != ep.get("path_template")
            or prev.get("fields") != ep.get("fields")
            or prev.get("access_level") != ep.get("access_level")
        ):
            updated_count += 1
        else:
            unchanged_count += 1

    read_count = sum(1 for ep in endpoints if ep.get("access_level") == "read")
    high_risk_count = sum(1 for ep in endpoints if ep.get("access_level") == "high_risk")
    write_count = len(endpoints) - read_count - high_risk_count

    return {
        "service_id": clean_service_id,
        "name": resolved_name,
        "short_name": resolved_short_name,
        "description": resolved_desc,
        "base_url": resolved_base_url,
        "spec_hash": spec_hash,
        "endpoints": endpoints,
        "stats": {
            "api_count": len(endpoints),
            "read_count": read_count,
            "write_count": write_count,
            "high_risk_count": high_risk_count,
        },
        "diff": {
            "added": len(added_ids),
            "removed": len(removed_ids),
            "updated": updated_count,
            "unchanged": unchanged_count,
            "preserved_high_risk": preserved_high_risk,
            "added_ids": added_ids[:50],
            "removed_ids": removed_ids[:50],
        },
    }
