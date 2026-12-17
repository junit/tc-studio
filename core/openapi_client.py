"""SSRF-guarded OpenAPI 3.0 HTTP client and request preview builder."""

from __future__ import annotations

import asyncio
import base64
from concurrent.futures import ThreadPoolExecutor
import json
import os
import shlex
import time
from typing import Any
from urllib.parse import quote, urlencode, urlsplit, urlunsplit

import httpx2

from .extensions.network import GuardedTransport, NetworkPolicy, origin
from .network_settings import deployment_network, network_store
from .openapi_store import OpenApiServiceStore, validate_header_text
from .runtime_context import AuthScope, runtime_auth_scope, runtime_openapi_env_pins

DEFAULT_MAX_OPENAPI_RESPONSE_BYTES = 4 * 1024 * 1024
DEFAULT_MAX_OPENAPI_SPEC_BYTES = 5 * 1024 * 1024
_REDACTED = "<redacted>"


def _normalize_origin_str(raw: str) -> str:
    scheme, host, port = origin(raw)
    host_part = f"[{host}]" if ":" in host else host
    default_port = 443 if scheme == "https" else 80
    port_part = "" if port == default_port else f":{port}"
    return f"{scheme}://{host_part}{port_part}"


def build_openapi_network_policy(
    scope: AuthScope | None = None,
    *,
    db_path: str | None = None,
) -> NetworkPolicy:
    """Build SSRF-safe NetworkPolicy merging deployment private origins + OpenAPI override env."""
    active_scope = scope or runtime_auth_scope.get()
    deployment_vals = deployment_network(network_store(db_path))["values"]
    approved: list[str] = list(deployment_vals.get("extension_private_origins") or [])
    extra_raw = os.environ.get("TC_STUDIO_OPENAPI_PRIVATE_ORIGINS", "")
    for item in extra_raw.split(","):
        cleaned = item.strip()
        if cleaned:
            approved.append(_normalize_origin_str(cleaned))
    deduped = list(dict.fromkeys(_normalize_origin_str(item) for item in approved))
    return NetworkPolicy(
        approved_origins=deduped,
        scope=active_scope,
        database_path=db_path,
    )


async def _async_guarded_http_request(
    *,
    method: str,
    url: str,
    headers: dict[str, str] | None = None,
    json_body: Any = None,
    secret_header_names: set[str] | None = None,
    scope: AuthScope | None = None,
    db_path: str | None = None,
    timeout: float = 15.0,
    max_response_bytes: int = DEFAULT_MAX_OPENAPI_RESPONSE_BYTES,
) -> tuple[int, dict[str, str], bytes]:
    policy = build_openapi_network_policy(scope, db_path=db_path)
    policy.check_resolved(url)
    transport = GuardedTransport(
        policy,
        resource_url=url,
        secret_headers=secret_header_names or set(),
        max_response_bytes=max_response_bytes,
    )
    async with httpx2.AsyncClient(
        transport=transport,
        follow_redirects=False,
        timeout=httpx2.Timeout(timeout),
    ) as client:
        req_kwargs: dict[str, Any] = {
            "method": method.upper(),
            "url": url,
            "headers": headers or {},
        }
        if json_body is not None and method.upper() not in {"GET", "HEAD", "OPTIONS"}:
            req_kwargs["json"] = json_body
        response = await client.request(**req_kwargs)
        resp_headers = {str(k): str(v) for k, v in response.headers.items()}
        content = response.content
        return int(response.status_code), resp_headers, bytes(content)


def _run_guarded_http_request(
    *,
    method: str,
    url: str,
    headers: dict[str, str] | None = None,
    json_body: Any = None,
    secret_header_names: set[str] | None = None,
    scope: AuthScope | None = None,
    db_path: str | None = None,
    timeout: float = 15.0,
    max_response_bytes: int = DEFAULT_MAX_OPENAPI_RESPONSE_BYTES,
) -> tuple[int, dict[str, str], bytes]:
    """Execute one SSRF-guarded HTTP request cleanly from sync or running-loop contexts."""
    coro_kwargs = {
        "method": method,
        "url": url,
        "headers": headers,
        "json_body": json_body,
        "secret_header_names": secret_header_names,
        "scope": scope or runtime_auth_scope.get(),
        "db_path": db_path,
        "timeout": timeout,
        "max_response_bytes": max_response_bytes,
    }
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(_async_guarded_http_request(**coro_kwargs))

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(asyncio.run, _async_guarded_http_request(**coro_kwargs))
        return future.result(timeout=float(timeout) + 5.0)


def redact_url_query_secrets(url: str, secret_query_names: set[str] | None = None) -> str:
    parsed = urlsplit(url)
    if not parsed.query:
        return url
    names = {"api_key", "apikey", "token", "access_token", "secret", "usersig", *(secret_query_names or set())}
    redacted_pairs: list[str] = []
    for part in parsed.query.split("&"):
        if "=" not in part:
            redacted_pairs.append(part)
            continue
        k, _ = part.split("=", 1)
        if k.strip().lower() in {n.lower() for n in names}:
            redacted_pairs.append(f"{k}={_REDACTED}")
        else:
            redacted_pairs.append(part)
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "&".join(redacted_pairs), ""))


class OpenApiClient:
    """Dispatches OpenAPI 3.0 endpoint calls through SSRF-validated transport."""

    def __init__(self, store: OpenApiServiceStore | None = None) -> None:
        self._store = store

    def _get_store(self) -> OpenApiServiceStore:
        return self._store or OpenApiServiceStore()

    @staticmethod
    def _join_url(base_url: str, path_template: str, path_params: dict[str, Any]) -> str:
        base_clean = str(base_url or "").strip().rstrip("/")
        base_origin = origin(base_clean)
        parsed_base = urlsplit(base_clean)

        resolved_path = str(path_template or "/").strip()
        if not resolved_path.startswith("/"):
            resolved_path = "/" + resolved_path

        for p_name, p_val in path_params.items():
            val_str = str(p_val)
            if "\0" in val_str or "/" in val_str or ".." in val_str or "\\" in val_str:
                raise ValueError(f"路径参数 `{p_name}` 包含非法路径分隔或遍历字符")
            resolved_path = resolved_path.replace(f"{{{p_name}}}", quote(val_str, safe=""))

        if "{" in resolved_path or "}" in resolved_path:
            raise ValueError(f"接口路径缺少必填路径参数: {resolved_path}")

        base_path = parsed_base.path.rstrip("/")
        full_path = f"{base_path}{resolved_path}"
        full_url = urlunsplit((parsed_base.scheme, parsed_base.netloc, full_path, "", ""))
        if origin(full_url) != base_origin:
            raise ValueError("目标请求地址偏离已注册服务 Origin，已拒绝")
        return full_url

    def build_request(
        self,
        service_record: dict[str, Any],
        api_meta: Any,
        payload: dict[str, Any],
        *,
        include_secrets: bool,
    ) -> dict[str, Any]:
        http_method = str(getattr(api_meta, "http_method", "") or "POST").strip().upper()
        path_template = str(getattr(api_meta, "path_template", "") or "").strip()
        if not path_template:
            raw_cmd = str(getattr(api_meta, "command", "") or "")
            if " " in raw_cmd:
                path_template = raw_cmd.split(" ", 1)[1].strip()
            else:
                path_template = "/" + raw_cmd.lstrip("/")

        param_locations = dict(getattr(api_meta, "param_locations", {}) or {})
        raw_payload = dict(payload or {})

        path_params: dict[str, Any] = {}
        query_params: list[tuple[str, Any]] = []
        headers: dict[str, str] = {}
        body_payload: dict[str, Any] = {}

        # Extract any {param} names referenced directly in path_template as well
        import re

        template_vars = set(re.findall(r"\{([^{}]+)\}", path_template))
        for k, v in raw_payload.items():
            if v is None:
                continue
            loc = param_locations.get(k)
            if loc is None:
                if k in template_vars:
                    loc = "path"
                elif http_method in {"GET", "HEAD", "OPTIONS", "DELETE"}:
                    loc = "query"
                else:
                    loc = "body"

            if loc == "path":
                path_params[k] = v
            elif loc == "query":
                if isinstance(v, list):
                    for item in v:
                        query_params.append((k, item))
                else:
                    query_params.append((k, v))
            elif loc == "header":
                headers[validate_header_text("请求头名称", str(k))] = validate_header_text(
                    f"请求头 {k}", str(v)
                )
            else:
                body_payload[k] = v

        # Ensure every required path template placeholder is satisfied
        for req_var in template_vars:
            if req_var not in path_params:
                raise ValueError(f"缺少必填路径参数: {req_var}")

        url = self._join_url(service_record["base_url"], path_template, path_params)

        auth_type = str(service_record.get("auth_type") or "none").lower()
        auth_cfg = service_record.get("auth_config") or {}
        auth_sec = service_record.get("auth_secrets") or {}
        secret_headers: set[str] = set()
        secret_query_names: set[str] = set()

        if auth_type == "bearer":
            secret_headers.add("Authorization")
            token = str(auth_sec.get("token") or "") if include_secrets else _REDACTED
            headers["Authorization"] = f"Bearer {token or _REDACTED}"
        elif auth_type == "api_key":
            loc = str(auth_cfg.get("in") or "header").lower()
            p_name = str(auth_cfg.get("name") or "X-API-Key")
            val = str(auth_sec.get("api_key") or "") if include_secrets else _REDACTED
            if loc == "query":
                secret_query_names.add(p_name)
                query_params.append((p_name, val or _REDACTED))
            else:
                secret_headers.add(p_name)
                headers[p_name] = val or _REDACTED
        elif auth_type == "basic":
            secret_headers.add("Authorization")
            if include_secrets:
                username = str(auth_cfg.get("username") or "")
                password = str(auth_sec.get("password") or "")
                encoded = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")
                headers["Authorization"] = f"Basic {encoded}"
            else:
                headers["Authorization"] = f"Basic {_REDACTED}"
        elif auth_type == "headers":
            raw_hdrs = auth_sec.get("headers") or {}
            if isinstance(raw_hdrs, dict):
                for h_name, h_val in raw_hdrs.items():
                    secret_headers.add(str(h_name))
                    headers[str(h_name)] = str(h_val) if include_secrets else _REDACTED

        if query_params:
            qs = urlencode([(str(k), str(v)) for k, v in query_params])
            url = f"{url}?{qs}"

        json_body = body_payload if (body_payload and http_method not in {"GET", "HEAD", "OPTIONS"}) else None
        if json_body is not None and not any(k.lower() == "content-type" for k in headers):
            headers["Content-Type"] = "application/json; charset=utf-8"

        return {
            "method": http_method,
            "url": url,
            "redacted_url": redact_url_query_secrets(url, secret_query_names),
            "headers": headers,
            "json_body": json_body,
            "secret_headers": secret_headers,
            "secret_query_names": secret_query_names,
        }

    def _load_service_record(
        self,
        api_meta: Any,
        *,
        include_secrets: bool,
    ) -> dict[str, Any]:
        service_id = str(getattr(api_meta, "service_type", "") or "").strip().lower()
        store = self._get_store()
        pins = runtime_openapi_env_pins.get() or {}
        pinned_env_id = pins.get(service_id)
        if pinned_env_id:
            try:
                record = store.get_service_environment_runtime(
                    service_id,
                    env_id=pinned_env_id,
                    scope=runtime_auth_scope.get(),
                    include_secrets=include_secrets,
                )
            except KeyError as exc:
                raise ValueError(
                    f"任务锁定的 OpenAPI 环境 '{pinned_env_id}' 已不存在，已按 fail-closed 策略终止调用"
                ) from exc
        else:
            record = store.get_service(
                service_id,
                scope=runtime_auth_scope.get(),
                include_secrets=include_secrets,
                include_catalog=False,
            )
        if record is None:
            raise ValueError(f"当前租户下未找到 OpenAPI 服务 '{service_id}'")
        return record

    def invoke(self, api_meta: Any, payload: dict[str, Any], timeout: int = 15) -> dict[str, Any]:
        t0 = time.time()
        record = self._load_service_record(api_meta, include_secrets=True)
        req = self.build_request(record, api_meta, payload, include_secrets=True)
        status_code, resp_headers, raw_body = _run_guarded_http_request(
            method=req["method"],
            url=req["url"],
            headers=req["headers"],
            json_body=req["json_body"],
            secret_header_names=req["secret_headers"],
            scope=runtime_auth_scope.get(),
            db_path=self._get_store().db_path,
            timeout=float(timeout),
        )
        cost_ms = int((time.time() - t0) * 1000)
        text_body = raw_body.decode("utf-8", errors="replace")
        try:
            parsed: Any = json.loads(text_body) if text_body.strip() else {}
        except json.JSONDecodeError:
            parsed = {"raw_text": text_body[:8192]}

        is_ok = 200 <= status_code < 400
        return {
            "ActionStatus": "OK" if is_ok else "FAIL",
            "ErrorCode": 0 if is_ok else status_code,
            "ErrorInfo": "" if is_ok else f"HTTP {status_code}",
            "HttpStatus": status_code,
            "ResponseHeaders": resp_headers,
            "Response": parsed,
            "_cost_ms": cost_ms,
            "_protocol": "openapi",
            "_method": req["method"],
            "_url": req["redacted_url"],
            "_env_id": str(record.get("env_id") or record.get("active_env_id") or ""),
            "_env_name": str(record.get("env_name") or record.get("active_env_name") or ""),
            "_env_tag": str(record.get("env_tag") or record.get("active_env_tag") or ""),
        }

    def generate_preview(self, api_meta: Any, payload: dict[str, Any]) -> dict[str, Any]:
        record = self._load_service_record(api_meta, include_secrets=False)
        req = self.build_request(record, api_meta, payload, include_secrets=False)
        parts = [f"curl -X {req['method']} {shlex.quote(req['redacted_url'])}"]
        for k, v in req["headers"].items():
            display_val = _REDACTED if k.lower() in {s.lower() for s in req["secret_headers"]} else v
            parts.append(f"  -H {shlex.quote(f'{k}: {display_val}')}")
        if req["json_body"] is not None:
            parts.append(f"  -d {shlex.quote(json.dumps(req['json_body'], ensure_ascii=False, indent=2))}")
        curl_command = " \\\n".join(parts)

        redacted_headers = {
            k: (_REDACTED if k.lower() in {s.lower() for s in req["secret_headers"]} else v)
            for k, v in req["headers"].items()
        }
        return {
            "service_type": getattr(api_meta, "service_type", ""),
            "protocol": "openapi",
            "method": req["method"],
            "preview_url": req["redacted_url"],
            "curl_command": curl_command,
            "headers": redacted_headers,
            "payload": payload,
        }

    def test_connection(
        self,
        service_id: str,
        *,
        env_id: str | None = None,
        timeout: int = 10,
    ) -> dict[str, Any]:
        t0 = time.time()
        store = self._get_store()
        try:
            record = store.get_service_environment_runtime(
                service_id,
                env_id=env_id,
                scope=runtime_auth_scope.get(),
            )
        except KeyError as exc:
            raise ValueError(str(exc)) from exc
        if record is None:
            raise ValueError(f"当前租户下未找到 OpenAPI 服务 '{service_id}'")

        # Reuse minimal fake meta for base_url + auth headers/query probe
        class _ProbeMeta:
            http_method = "HEAD"
            path_template = "/"
            param_locations: dict[str, str] = {}

        resolved_env_id = str(record.get("env_id") or record.get("active_env_id") or "default")
        resolved_env_name = str(record.get("env_name") or record.get("active_env_name") or "默认环境")
        req = self.build_request(record, _ProbeMeta(), {}, include_secrets=True)
        try:
            status_code, _, _ = _run_guarded_http_request(
                method="HEAD",
                url=req["url"],
                headers=req["headers"],
                json_body=None,
                secret_header_names=req["secret_headers"],
                scope=runtime_auth_scope.get(),
                db_path=store.db_path,
                timeout=float(timeout),
            )
            if status_code in {405, 501}:
                status_code, _, _ = _run_guarded_http_request(
                    method="GET",
                    url=req["url"],
                    headers=req["headers"],
                    json_body=None,
                    secret_header_names=req["secret_headers"],
                    scope=runtime_auth_scope.get(),
                    db_path=store.db_path,
                    timeout=float(timeout),
                )
        except Exception as exc:
            return {
                "ActionStatus": "FAIL",
                "ErrorCode": -1,
                "ErrorInfo": str(exc),
                "env_id": resolved_env_id,
                "env_name": resolved_env_name,
                "base_url": str(record.get("base_url") or ""),
                "_cost_ms": int((time.time() - t0) * 1000),
            }

        cost_ms = int((time.time() - t0) * 1000)
        is_ok = status_code < 500
        return {
            "ActionStatus": "OK" if is_ok else "FAIL",
            "ErrorCode": 0 if is_ok else status_code,
            "ErrorInfo": "" if is_ok else f"HTTP {status_code}",
            "HttpStatus": status_code,
            "env_id": resolved_env_id,
            "env_name": resolved_env_name,
            "base_url": str(record.get("base_url") or ""),
            "_cost_ms": cost_ms,
        }
