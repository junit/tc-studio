"""
腾讯云 IM API 基类与字段定义
"""

from __future__ import annotations

import json
import math
from contextlib import suppress
from typing import Any


def safe_int(val: Any, default: int = 0) -> int:
    """安全转换为整型；非法、非有限或非整数输入返回 default。"""
    if isinstance(val, bool):
        return int(val)
    if isinstance(val, int):
        return val
    if isinstance(val, float):
        return int(val) if math.isfinite(val) and val.is_integer() else default
    if isinstance(val, str):
        value = val.strip()
        if not value:
            return default
        signless = value[1:] if value[:1] in ("+", "-") else value
        if signless.isdigit():
            try:
                return int(value)
            except ValueError:
                return default
    return default


def get_input_value(input_data: dict[str, Any], canonical: str, aliases: list[str] | None = None) -> Any:
    """读取字段时保留 canonical 的显式空值，并按声明顺序尝试 aliases。"""
    for key in [canonical, *(aliases or [])]:
        if key in input_data and input_data[key] is not None:
            return input_data[key]
    return None


from core.service_registry import default_version_for_service, is_openapi_protocol, is_rest_protocol


class Field:
    def __init__(
        self,
        name: str,
        label: str,
        type: str = "string",  # string, number, boolean, json, list
        required: bool = True,
        default: Any = None,
        placeholder: str = "",
        help_text: str = "",
        aliases: list[str] | None = None,  # 用于 Excel/CSV 自动列匹配
        struct_name: str | None = None,
        sub_fields: list[dict] | None = None,
        item_schema: dict | None = None
    ):
        self.name = name
        self.label = label
        self.type = type
        self.required = required
        self.default = default
        self.placeholder = placeholder
        self.help_text = help_text
        self.aliases = aliases or []
        self.struct_name = struct_name
        self.sub_fields = sub_fields
        self.item_schema = item_schema

    def to_dict(self) -> dict:
        d = {
            "name": self.name,
            "label": self.label,
            "type": self.type,
            "required": self.required,
            "default": self.default,
            "placeholder": self.placeholder,
            "help_text": self.help_text,
            "aliases": self.aliases
        }
        if self.struct_name:
            d["struct_name"] = self.struct_name
        if self.sub_fields:
            d["sub_fields"] = self.sub_fields
        if self.item_schema:
            d["item_schema"] = self.item_schema
        return d


class BaseTimApi:
    api_id: str = ""
    name: str = ""
    service_type: str = "im"  # "im" 或 "live" 等 API 3.0 / openapi 云服务标识
    protocol: str = ""
    http_method: str = ""
    path_template: str = ""
    param_locations: dict[str, str] = {}
    access_level: str | None = None
    category: str = "通用"
    subcategory: str = ""
    path: list[str] = []
    doc_id: int = 0
    service_name: str = ""
    command: str = ""
    action: str = ""
    version: str = ""
    endpoint: str = ""
    doc_url: str = ""
    description: str = ""
    risk_level: str | None = None
    is_destructive: bool | None = None
    fields: list[Field] = []
    sample_payload: dict[str, Any] = {}

    def build_payload(self, input_data: dict[str, Any]) -> dict[str, Any]:
        """
        根据前端表单或批量行字典转换组装最终的 API 请求包体
        子类可按需覆盖此方法
        """
        payload = {}
        consumed_keys: set[str] = set()
        for f in self.fields:
            matched_key: str | None = None
            val = input_data.get(f.name)
            if val is not None:
                matched_key = f.name
            if val is None:
                # 检查别名
                for alias in f.aliases:
                    if alias in input_data and input_data[alias] is not None:
                        val = input_data[alias]
                        matched_key = alias
                        break

            if val is None:
                # 忽略大小写及下划线模糊匹配 (如 to_account -> To_Account)
                f_norm = f.name.lower().replace("_", "")
                for k, v in input_data.items():
                    if k.lower().replace("_", "") == f_norm and v is not None:
                        val = v
                        matched_key = k
                        break

            if matched_key is not None:
                consumed_keys.add(matched_key)

            f_type = (f.type or "").lower()
            if f_type in ("number", "int", "integer", "float", "double") and isinstance(val, str) and not val.strip():
                if f.default is not None:
                    payload[f.name] = f.default
                continue

            if val is not None:
                if f_type in ("number", "int", "integer", "float", "double"):
                    if isinstance(val, str) and val.strip():
                        raw_num = val.strip()
                        unsigned = raw_num[1:] if raw_num[:1] in {"-", "+"} else raw_num
                        with suppress(ValueError, TypeError):
                            val = int(raw_num) if unsigned.isdigit() else float(raw_num)
                    if isinstance(val, float) and not math.isfinite(val):
                        raise ValueError(f"字段 {f.name} 必须是有限数值")
                elif f_type in ("boolean", "bool"):
                    if isinstance(val, str):
                        val = val.lower() in ("true", "1", "yes")
                    else:
                        val = bool(val)
                elif f_type in ("list", "array"):
                    if isinstance(val, str):
                        val_str = val.strip()
                        if val_str.startswith("[") and val_str.endswith("]"):
                            try:
                                val = json.loads(val_str)
                            except Exception:
                                val = [x.strip() for x in val_str[1:-1].split(",") if x.strip()]
                        elif val_str:
                            val = [x.strip() for x in val_str.split(",") if x.strip()]
                        else:
                            val = []
                elif f_type in ("json", "object", "dict") and isinstance(val, str):
                    try:
                        val = json.loads(val)
                    except (TypeError, json.JSONDecodeError):
                        val = val
                payload[f.name] = val
            elif f.default is not None:
                payload[f.name] = f.default

        # 合并未匹配的标准扩展字段，跳过已由别名/模糊匹配消费的原键以及内部/UI注解列
        service_type = getattr(self, "service_type", "im") or "im"
        known_field_names = {f.name for f in self.fields}
        for k, v in input_data.items():
            if k in payload or k in consumed_keys or k.startswith("_"):
                continue
            if (
                not is_rest_protocol(service_type)
                and not is_openapi_protocol(self)
                and known_field_names
                and not (k in known_field_names or (isinstance(k, str) and k[:1].isupper()))
            ):
                continue
            payload[k] = v
        return payload

    def to_metadata(self) -> dict:
        service_type = getattr(self, "service_type", "im") or "im"
        openapi_proto = getattr(self, "protocol", "") == "openapi"
        rest_proto = False if openapi_proto else is_rest_protocol(service_type)
        if openapi_proto:
            full_cmd = self.command
            resolved_version = getattr(self, "version", "") or "1.0.0"
        elif rest_proto:
            full_cmd = (
                f"v4/{self.service_name}/{self.command}"
                if self.service_name and not self.command.startswith("v4/")
                else self.command
            )
            resolved_version = getattr(self, "version", "") or default_version_for_service(
                self.service_name or service_type
            )
        else:
            full_cmd = self.command
            resolved_version = getattr(self, "version", "") or default_version_for_service(
                self.service_name or service_type
            )

        meta = {
            "api_id": self.api_id,
            "service_type": service_type,
            "name": self.name,
            "category": self.category,
            "subcategory": self.subcategory or "常规",
            "path": getattr(self, "path", []) or ([self.category, self.subcategory] if self.subcategory else [self.category]),
            "doc_id": getattr(self, "doc_id", 0),
            "service_name": self.service_name,
            "command": full_cmd,
            "raw_command": self.command,
            "action": getattr(self, "action", "") or self.command,
            "version": resolved_version,
            "endpoint": getattr(self, "endpoint", "") or (
                f"{self.service_name or service_type}.tencentcloudapi.com"
                if (not rest_proto and not openapi_proto)
                else ""
            ),
            "doc_url": self.doc_url,
            "description": self.description,
            "fields": [f.to_dict() for f in self.fields],
            "sample_payload": self.sample_payload
        }
        if openapi_proto:
            meta["protocol"] = "openapi"
            meta["http_method"] = getattr(self, "http_method", "")
            meta["path_template"] = getattr(self, "path_template", "")
            meta["param_locations"] = dict(getattr(self, "param_locations", {}) or {})
        if getattr(self, "access_level", None) is not None:
            meta["access_level"] = self.access_level
        if getattr(self, "risk_level", None) is not None:
            meta["risk_level"] = self.risk_level
        if getattr(self, "is_destructive", None) is not None:
            meta["is_destructive"] = self.is_destructive
        return meta
