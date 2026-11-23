"""Short-lived, identity-bound MCP user input, shared by local workers.

Only the invocation owner can consume an answer. Protocol request_state and
live SDK objects never enter this store; submitted values are encrypted until
consumed, then erased. Nothing here can restart a remote tool invocation.
"""

from __future__ import annotations

import base64
import datetime
from email.headerregistry import Address
import hashlib
import json
import math
import re
import time
from typing import Any
import unicodedata
import uuid
from urllib.parse import urlsplit

from core.runtime_context import AuthScope
from .config import OAUTH_TYPES
from .contracts import validate_arguments
from .secrets import SecretConfigurationError, SecretVault
from .store import ExtensionConflict, ExtensionNotFound, ExtensionPermissionError, ExtensionStore, encode, scope_values

INPUT_TTL = 90
RESPONSE_BYTES = 8 * 1024
RESERVATION_BYTES = 16 * 1024
SCHEMA_BYTES = 16 * 1024
MAX_FIELDS = 12
_DANGEROUS_NAMES = {"__proto__", "prototype", "constructor"}
_SENSITIVE = re.compile(r"password|passphrase|secret|token|credential|api[_ -]?key|private[_ -]?key|credit[_ -]?card|密码|口令|令牌|密钥|银行卡|信用卡", re.I)


def _text(value: Any, limit: int, *, empty: bool = True) -> str:
    if not isinstance(value, str) or len(value) > limit or (not empty and not value.strip()) or "\0" in value:
        raise ValueError("MCP 输入说明或标识无效")
    return value


def checked_form(schema: Any) -> dict:
    """Accept an explicit, renderable subset of flat elicitation schemas.

    No refs, patterns, nested objects or unbounded arrays. Defaults must satisfy
    the field contract and remain display metadata, never implicit answers.
    The client never invents values, and never asks for credentials in-band.
    """
    snapshot = json.loads(encode(schema, limit=SCHEMA_BYTES))
    if not isinstance(snapshot, dict) or set(snapshot) - {"type", "properties", "required", "title", "description", "additionalProperties"}:
        raise ValueError("MCP 输入表单包含未支持的 Schema")
    if snapshot.get("type") != "object" or snapshot.get("additionalProperties", False) is not False:
        raise ValueError("MCP 输入表单必须是封闭的对象")
    fields = snapshot.get("properties")
    required = snapshot.get("required", [])
    if not isinstance(fields, dict) or len(fields) > MAX_FIELDS or not isinstance(required, list):
        raise ValueError("MCP 输入表单最多包含 12 个字段")
    if any(not isinstance(name, str) or name not in fields for name in required) or len(set(required)) != len(required):
        raise ValueError("MCP 输入表单的必填字段无效")
    for field in ("title", "description"):
        if field in snapshot:
            _text(snapshot[field], 1024)
    for name, field in fields.items():
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.-]{0,63}", name) or name in _DANGEROUS_NAMES or not isinstance(field, dict):
            raise ValueError("MCP 输入字段名无效")
        if _SENSITIVE.search(unicodedata.normalize("NFKC", name)) or any(
            _SENSITIVE.search(unicodedata.normalize("NFKC", str(field.get(key) or "")))
            for key in ("title", "description")
        ):
            raise ValueError("MCP 表单不能收集密码、令牌或其他凭据，请使用外部授权流程")
        for key in ("title", "description"):
            if key in field:
                _text(field[key], 1024)
        kind = field.get("type")
        # A default is display metadata, never an accepted user response.
        allowed = {"type", "title", "description", "default"}
        if kind == "string":
            allowed |= {"minLength", "maxLength", "format", "enum", "oneOf", "enumNames"}
            for key in ("minLength", "maxLength"):
                if key in field and (type(field[key]) is not int or not 0 <= field[key] <= 4096):
                    raise ValueError("MCP 文本长度限制无效")
            field.setdefault("maxLength", 4096)
            if field.get("minLength", 0) > field["maxLength"]:
                raise ValueError("MCP 文本长度范围无效")
            if "format" in field and field["format"] not in {"date", "date-time", "email", "uri"}:
                raise ValueError("MCP 文本格式未受支持")
            choices = field.get("enum")
            if "oneOf" in field:
                if choices is not None or not isinstance(field["oneOf"], list):
                    raise ValueError("MCP 选择项无效")
                choices = []
                for item in field["oneOf"]:
                    if not isinstance(item, dict) or set(item) - {"const", "title"} or "const" not in item:
                        raise ValueError("MCP 选择项无效")
                    choices.append(_text(item["const"], 512))
                    if "title" in item:
                        _text(item["title"], 512)
            if choices is not None:
                if not isinstance(choices, list) or not 1 <= len(choices) <= 32 or any(not isinstance(item, str) or len(item) > 512 for item in choices) or len(set(choices)) != len(choices):
                    raise ValueError("MCP 选择项无效")
            if "enumNames" in field and ("enum" not in field or not isinstance(field["enumNames"], list) or len(field["enumNames"]) != len(choices)):
                raise ValueError("MCP 选择项标题无效")
            for title in field.get("enumNames", []):
                _text(title, 512)
        elif kind in {"number", "integer"}:
            allowed |= {"minimum", "maximum"}
            for key in ("minimum", "maximum"):
                if key in field and (type(field[key]) not in {float, int} or abs(field[key]) > 1e100 or not math.isfinite(field[key])):
                    raise ValueError("MCP 数字范围无效")
            if field.get("minimum", -math.inf) > field.get("maximum", math.inf):
                raise ValueError("MCP 数字范围无效")
        elif kind == "boolean":
            pass
        elif kind == "array":
            allowed |= {"items", "minItems", "maxItems", "uniqueItems"}
            items = field.get("items")
            if not isinstance(items, dict) or set(items) - {"type", "enum"} or items.get("type") != "string":
                raise ValueError("MCP 多选字段必须为字符串选项")
            choices = items.get("enum")
            if not isinstance(choices, list) or not 1 <= len(choices) <= 32 or any(not isinstance(item, str) or len(item) > 512 for item in choices) or len(set(choices)) != len(choices):
                raise ValueError("MCP 多选字段选项无效")
            for key in ("minItems", "maxItems"):
                if key in field and (type(field[key]) is not int or not 0 <= field[key] <= 32):
                    raise ValueError("MCP 多选数量无效")
            if "uniqueItems" in field and type(field["uniqueItems"]) is not bool:
                raise ValueError("MCP 多选唯一性限制无效")
            field.setdefault("maxItems", 32)
            if field.get("minItems", 0) > field["maxItems"]:
                raise ValueError("MCP 多选数量范围无效")
        else:
            raise ValueError("MCP 输入字段类型未受支持")
        if set(field) - allowed:
            raise ValueError("MCP 输入字段包含未支持的约束或默认值")
    snapshot["additionalProperties"] = False
    snapshot["required"] = required
    defaults = {name: field["default"] for name, field in fields.items() if "default" in field}
    if defaults:
        # Validate once, with required disabled only for this metadata check.
        # Submission still validates the original required set independently.
        validate_answer({**snapshot, "required": []}, defaults)
    return snapshot


def validate_answer(schema: dict, content: Any) -> None:
    validate_arguments(schema, "json-schema-2020-12", content)
    # JSON Schema treats format as annotation by default. Elicitation's four
    # explicit formats are checked without optional plugins or network access.
    for name, field in schema["properties"].items():
        if name not in content or not field.get("format"):
            continue
        value, format_name = content[name], field["format"]
        try:
            if format_name == "date":
                if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
                    raise ValueError
                datetime.date.fromisoformat(value)
            elif format_name == "date-time":
                if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt][0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,9})?(?:[Zz]|[+-][0-9]{2}:[0-9]{2})", value):
                    raise ValueError
                parsed = datetime.datetime.fromisoformat(value.upper().replace("Z", "+00:00"))
                if parsed.tzinfo is None:
                    raise ValueError
            elif format_name == "email":
                if any(char.isspace() for char in value) or not Address(addr_spec=value).domain:
                    raise ValueError
            elif format_name == "uri":
                if not urlsplit(value).scheme or any(ord(char) <= 32 for char in value):
                    raise ValueError
        except (ValueError, TypeError, IndexError):
            raise ValueError("MCP 输入值不满足指定格式") from None


class McpInputs:
    def __init__(self, store: ExtensionStore, vault: SecretVault | None):
        self.store, self.vault = store, vault

    def _job(self, scope: AuthScope, input_id: str) -> dict:
        job = self.store.get_job(scope, input_id)
        if job["operation"] != "mcp-input":
            raise ExtensionNotFound("MCP 待处理输入不存在")
        return job

    def _seal(self, scope: AuthScope, job_id: str, field: str, value: Any) -> dict:
        if self.vault is None:
            raise SecretConfigurationError("MCP 用户输入需要部署扩展主密钥以加密短期答复")
        limit = 24 * 1024 if field == "prompt" else RESPONSE_BYTES + 256
        key_id, ciphertext = self.vault.seal(scope, job_id, field, encode(value, limit=limit))
        return {"key_id": key_id, "ciphertext": base64.b64encode(ciphertext).decode("ascii")}

    def _unseal(self, scope: AuthScope, job_id: str, field: str, envelope: dict) -> Any:
        if self.vault is None:
            raise SecretConfigurationError("部署缺少解密 MCP 用户输入所需的主密钥")
        try:
            raw = base64.b64decode(envelope["ciphertext"], validate=True)
            return json.loads(self.vault.unseal(scope, job_id, field, envelope["key_id"], raw))
        except (KeyError, TypeError, ValueError) as exc:
            if isinstance(exc, SecretConfigurationError):
                raise
            raise SecretConfigurationError("MCP 用户输入完整性检查失败") from None

    @staticmethod
    def _expire(connection, now: float) -> None:
        connection.execute(
            "UPDATE extension_jobs SET state='failed',result_json=NULL,payload_json=json_remove(payload_json,'$.prompt_sealed'),error_code='expired',updated_at=? "
            "WHERE operation='mcp-input' AND state IN ('queued','running') AND lease_until<=?", (now, now),
        )

    def _active(self, scope: AuthScope, job: dict) -> None:
        asset = self.store.get_asset(scope, job["asset_id"])
        target = job["payload"]
        if not asset["enabled"] or asset["version"] != target["asset_version"] or asset["config"].get("auth_type") not in OAUTH_TYPES and asset["credential_version"] != target["credential_version"]:
            raise ExtensionConflict("等待期间 MCP 连接或授权已变更")

    def public(self, scope: AuthScope, job: dict) -> dict:
        payload = job["payload"]
        state = {"queued": "waiting", "running": "answered", "succeeded": "accepted", "cancelled": "cancelled", "failed": "expired"}[job["state"]]
        if job["error_code"] == "declined":
            state = "declined"
        if job["state"] in {"queued", "running"} and (job["lease_until"] or 0) <= time.time():
            state = "expired"
        if state == "waiting":
            try:
                self._active(scope, job)
            except (ValueError, PermissionError):
                state = "cancelled"
        result = {key: payload[key] for key in ("run_id", "bot_id", "asset_name", "mode")}
        result.update(id=job["id"], asset_id=job["asset_id"], expires_at=job["lease_until"], state=state)
        result["message"] = "输入请求已结束"
        if state == "waiting":
            prompt = self._unseal(scope, job["id"], "prompt", payload["prompt_sealed"])
            result.update(prompt)
        return result

    def begin(self, scope: AuthScope, asset_id: str, *, run_id: str, bot_id: str = "", message: str,
              schema: dict | None = None, url: str | None = None, ttl: float = INPUT_TTL,
              capability: str | None = None, details: dict | None = None) -> tuple[dict, str]:
        # URL validation belongs to the runtime's async network policy. This
        # internal entry point accepts only its already-validated HTTPS URL.
        if self.vault is None:
            raise SecretConfigurationError("MCP 用户输入需要部署扩展主密钥")
        _text(run_id, 256, empty=False)
        _text(bot_id, 128)
        _text(message, 2048)
        if type(ttl) not in {int, float} or not math.isfinite(ttl) or not 0 < ttl <= INPUT_TTL:
            raise ValueError("MCP 输入等待期限无效")
        asset = self.store.get_asset(scope, asset_id)
        if asset["kind"] != "mcp" or asset["visibility"] != "personal" or not asset["enabled"]:
            raise ExtensionPermissionError("只能为本人的有效 MCP 连接收集输入")
        job_id, owner = uuid.uuid4().hex, uuid.uuid4().hex
        payload = {"run_id": run_id, "bot_id": bot_id, "asset_name": asset["name"],
                   "asset_version": asset["version"], "credential_version": asset["credential_version"],
                   "mode": capability or ("form" if url is None else "url")}
        if capability is not None:
            if capability not in {"roots", "sampling", "sampling-result"} or schema is not None or url is not None or not isinstance(details, dict):
                raise ValueError("MCP 资源权限请求无效")
            encode(details, limit=16 * 1024)
            prompt = {"message": message, "details": details}
        elif url is None:
            prompt = {"message": message, "schema": checked_form(schema)}
        else:
            from .network import origin
            if schema is not None or not isinstance(url, str) or origin(url)[0] != "https":
                raise ValueError("MCP 外部交互必须使用已批准的 HTTPS URL")
            prompt = {"message": message, "url": url}
        payload["prompt_sealed"] = self._seal(scope, job_id, "prompt", prompt)
        payload_json = encode(payload, limit=40 * 1024)
        now = time.time()
        with self.store.connection(write=True) as connection:
            self._expire(connection, now)
            current = self.store._get(connection, scope, asset_id)
            if not current["enabled"] or current["version"] != asset["version"] or current["config"].get("auth_type") not in OAUTH_TYPES and current["credential_version"] != asset["credential_version"]:
                raise ExtensionConflict("MCP 连接已变更")
            total = connection.execute("SELECT count(*) FROM extension_jobs WHERE operation='mcp-input' AND state IN ('queued','running')").fetchone()[0]
            personal = connection.execute(
                "SELECT count(*) FROM extension_jobs WHERE operation='mcp-input' AND state IN ('queued','running') "
                "AND issuer=? AND tenant_id=? AND owner_subject=?", scope_values(scope),
            ).fetchone()[0]
            if total >= 32 or personal >= 4:
                raise ExtensionConflict("MCP 待处理输入已满，请先处理或取消")
            connection.execute(
                "INSERT INTO extension_jobs(id,issuer,tenant_id,owner_subject,asset_id,operation,state,payload_json,result_json,lease_id,lease_until,created_at,updated_at) "
                "VALUES(?,?,?,?,?,'mcp-input','queued',?,?,?,?,?,?)",
                (job_id, *scope_values(scope), asset_id, payload_json, encode({"reservation": " " * RESERVATION_BYTES}), owner, now + ttl, now, now),
            )
        return self.public(scope, self._job(scope, job_id)), owner

    def pending(self, scope: AuthScope, *, bot_id: str | None = None, run_id: str | None = None) -> list[dict]:
        if bot_id is not None:
            _text(bot_id, 128)
        if run_id is not None:
            _text(run_id, 256)
        with self.store.connection() as connection:
            ids = [row[0] for row in connection.execute(
                "SELECT id FROM extension_jobs WHERE operation='mcp-input' AND state='queued' AND lease_until>? "
                "AND issuer=? AND tenant_id=? AND owner_subject=? ORDER BY created_at,id LIMIT 4", (time.time(), *scope_values(scope)),
            )]
        values = []
        for job_id in ids:
            job = self._job(scope, job_id)
            if bot_id is not None and job["payload"]["bot_id"] != bot_id or run_id is not None and job["payload"]["run_id"] != run_id:
                continue
            try:
                self._active(scope, job)
            except (ValueError, PermissionError):
                continue
            values.append(self.public(scope, job))
        return values

    def respond(self, scope: AuthScope, input_id: str, *, run_id: str, action: str, content: Any = None) -> dict:
        job = self._job(scope, input_id)
        if job["payload"]["run_id"] != run_id:
            raise ExtensionNotFound("MCP 待处理输入不属于本次运行")
        if action not in {"accept", "decline", "cancel"}:
            raise ValueError("MCP 输入答复必须是确认、拒绝或取消")
        if job["state"] != "queued" or (job["lease_until"] or 0) <= time.time() or job["cancel_requested"]:
            raise ExtensionConflict("MCP 输入已经处理或过期")
        self._active(scope, job)
        if action == "accept" and job["payload"]["mode"] == "form":
            if not isinstance(content, dict):
                raise ValueError("MCP 输入答复必须是对象")
            encode(content, limit=RESPONSE_BYTES)
            prompt = self._unseal(scope, input_id, "prompt", job["payload"]["prompt_sealed"])
            validate_answer(prompt["schema"], content)
        elif content is not None:
            raise ValueError("权限确认、拒绝或取消不能携带表单值")
        field = "response." + hashlib.sha256(encode(job["payload"]).encode()).hexdigest()
        sealed = self._seal(scope, input_id, field, {"action": action, "content": content})
        with self.store.connection(write=True) as connection:
            current = self.store._get(connection, scope, job["asset_id"])
            if not current["enabled"] or current["version"] != job["payload"]["asset_version"] or current["config"].get("auth_type") not in OAUTH_TYPES and current["credential_version"] != job["payload"]["credential_version"]:
                raise ExtensionConflict("等待期间 MCP 连接或授权已变更")
            changed = connection.execute(
                "UPDATE extension_jobs SET state='running',result_json=?,updated_at=? WHERE id=? AND issuer=? AND tenant_id=? AND owner_subject=? "
                "AND operation='mcp-input' AND state='queued' AND cancel_requested=0 AND lease_until>?",
                (encode(sealed, limit=RESERVATION_BYTES), time.time(), input_id, *scope_values(scope), time.time()),
            ).rowcount
            if not changed:
                raise ExtensionConflict("MCP 输入已经处理或过期")
        return self.public(scope, self._job(scope, input_id))

    def take(self, scope: AuthScope, input_id: str, owner: str) -> dict | None:
        job = self._job(scope, input_id)
        if job["lease_id"] != owner:
            raise ExtensionPermissionError("只有发起调用的 worker 可以消费 MCP 输入")
        if job["state"] not in {"queued", "running"} or job["cancel_requested"] or (job["lease_until"] or 0) <= time.time():
            raise ExtensionConflict("MCP 输入已结束、取消或过期")
        self._active(scope, job)
        if job["state"] == "queued":
            return None
        field = "response." + hashlib.sha256(encode(job["payload"]).encode()).hexdigest()
        answer = self._unseal(scope, input_id, field, job["result"])
        if answer.get("action") == "accept" and job["payload"]["mode"] == "form":
            prompt = self._unseal(scope, input_id, "prompt", job["payload"]["prompt_sealed"])
            validate_answer(prompt["schema"], answer.get("content"))
        with self.store.connection(write=True) as connection:
            current = self.store._get(connection, scope, job["asset_id"])
            if not current["enabled"] or current["version"] != job["payload"]["asset_version"] or current["config"].get("auth_type") not in OAUTH_TYPES and current["credential_version"] != job["payload"]["credential_version"]:
                raise ExtensionConflict("等待期间 MCP 连接或授权已变更")
            changed = connection.execute(
                "UPDATE extension_jobs SET state=?,result_json=NULL,payload_json=json_remove(payload_json,'$.prompt_sealed'),error_code=?,updated_at=? "
                "WHERE id=? AND issuer=? AND tenant_id=? AND owner_subject=? AND operation='mcp-input' AND state='running' "
                "AND lease_id=? AND cancel_requested=0 AND lease_until>?",
                ("succeeded" if answer["action"] == "accept" else "cancelled", {"accept": "accepted", "decline": "declined", "cancel": "cancelled"}[answer["action"]],
                 time.time(), input_id, *scope_values(scope), owner, time.time()),
            ).rowcount
            if not changed:
                raise ExtensionConflict("MCP 输入已被消费或终止")
        return answer

    def close(self, scope: AuthScope, input_id: str, owner: str, *, reason: str = "cancelled") -> None:
        if reason not in {"cancelled", "expired", "revoked", "failed"}:
            raise ValueError("MCP 输入结束原因无效")
        with self.store.connection(write=True) as connection:
            connection.execute(
                "UPDATE extension_jobs SET state=?,result_json=NULL,payload_json=json_remove(payload_json,'$.prompt_sealed'),error_code=?,updated_at=? "
                "WHERE id=? AND issuer=? AND tenant_id=? AND owner_subject=? AND operation='mcp-input' AND state IN ('queued','running') AND lease_id=?",
                ("cancelled" if reason == "cancelled" else "failed", reason, time.time(), input_id, *scope_values(scope), owner),
            )
