# -*- coding: utf-8 -*-
"""
API 注册中心与动态发现：整合官方 166 个 REST API 完整树型目录与自定义处理器
"""

import importlib
import json
import os
import pkgutil
import threading
from typing import Dict, Iterable, List, Optional, Type

from apis.base import BaseTimApi, Field
from core.runtime_paths import runtime_catalog_dir
from core.service_registry import (
    SERVICE_DESCRIPTORS,
    default_version_for_service,
    get_service_descriptor,
    service_id_for_catalog_filename,
)


class DynamicTimApi(BaseTimApi):
    def __init__(self, data: dict):
        self.api_id = data.get("api_id", "")
        self.service_type = data.get("service_type", "im")
        self.protocol = data.get("protocol", "")
        self.http_method = data.get("http_method", "")
        self.path_template = data.get("path_template", "")
        self.param_locations = dict(data.get("param_locations") or {})
        self.access_level = data.get("access_level")
        self.doc_id = data.get("doc_id", 0)
        self.name = data.get("name", "")
        self.category = data.get("category", "")
        self.subcategory = data.get("subcategory", "")
        self.path = data.get("path", [])
        self.service_name = data.get("service_name", "")
        self.command = data.get("command", "")
        self.full_command = data.get("full_command", "")
        self.action = data.get("action", data.get("command", ""))
        self.version = data.get("version") or default_version_for_service(self.service_type)
        self.endpoint = data.get("endpoint", "")
        self.doc_url = data.get("doc_url", "")
        self.description = data.get("description", "")
        self.risk_level = data.get("risk_level")
        self.is_destructive = data.get("is_destructive")
        self.sample_payload = data.get("sample_payload", {})
        self.fields = [
            Field(
                name=f.get("name"),
                label=f.get("label", f.get("name")),
                type=f.get("type", "string"),
                required=f.get("required", True),
                default=f.get("default"),
                placeholder=f.get("placeholder", ""),
                help_text=f.get("help_text", ""),
                aliases=f.get("aliases", []),
                struct_name=f.get("struct_name"),
                sub_fields=f.get("sub_fields"),
                item_schema=f.get("item_schema")
            )
            for f in data.get("fields", [])
        ]


class ApiRegistry:
    def __init__(self):
        self._apis: Dict[str, BaseTimApi] = {}
        self._ordered_apis: List[BaseTimApi] = []
        self._discovered = False
        self._lock = threading.RLock()
        self._catalog_signature: tuple[tuple[str, int, int], ...] = ()
        self._openapi_cache: dict[
            tuple[str, str, str],
            tuple[tuple[str, str, str, int, float], dict[str, BaseTimApi], list[BaseTimApi], list[dict]],
        ] = {}

    @staticmethod
    def _catalog_sources() -> dict[str, str]:
        """Return static catalogs plus runtime overrides by filename."""

        core_dir = os.path.dirname(__file__)
        sources: dict[str, str] = {}
        for filename in os.listdir(core_dir):
            if filename.endswith("_full_catalog.json"):
                sources[filename] = os.path.join(core_dir, filename)

        runtime_dir = runtime_catalog_dir()
        if runtime_dir.is_dir():
            for path in runtime_dir.glob("*_full_catalog.json"):
                sources[path.name] = str(path)
        return sources

    @classmethod
    def _read_catalog_signature(cls) -> tuple[tuple[str, int, int], ...]:
        signature: list[tuple[str, int, int]] = []
        for path in cls._catalog_sources().values():
            try:
                stat = os.stat(path)
            except OSError:
                continue
            signature.append((path, stat.st_mtime_ns, stat.st_size))
        return tuple(sorted(signature))

    @staticmethod
    def _load_catalog_data(filename: str, catalog_path: str) -> list[dict] | None:
        """Load one catalog and fall back to the package copy if needed."""

        def validate(data: object, source: str) -> list[dict]:
            if not isinstance(data, list):
                raise ValueError(f"{source} root must be a JSON array")
            if not data:
                raise ValueError(f"{source} must not be empty")
            if not all(isinstance(item, dict) for item in data):
                raise ValueError(f"{source} contains a non-object entry")
            return data

        try:
            with open(catalog_path, "r", encoding="utf-8") as stream:
                return validate(json.load(stream), catalog_path)
        except (OSError, ValueError) as exc:
            package_path = os.path.join(os.path.dirname(__file__), filename)
            if (
                os.path.abspath(catalog_path) != os.path.abspath(package_path)
                and os.path.exists(package_path)
            ):
                print(
                    f"[WARN] Failed to load runtime catalog {catalog_path}: {exc}; "
                    f"falling back to {package_path}"
                )
                with open(package_path, "r", encoding="utf-8") as stream:
                    return validate(json.load(stream), package_path)

            if os.path.abspath(catalog_path) != os.path.abspath(package_path):
                print(f"[WARN] Ignoring invalid runtime catalog {catalog_path}: {exc}")
                return None
            raise

    def _discover_if_changed(self) -> None:
        with self._lock:
            if not self._discovered:
                self._discover_unlocked()
                return
            current_signature = self._read_catalog_signature()
            if current_signature == self._catalog_signature:
                return

            shadow = ApiRegistry()
            shadow._discover_unlocked()
            self._apis = shadow._apis
            self._ordered_apis = shadow._ordered_apis
            self._catalog_signature = shadow._catalog_signature

    def discover(self):
        self._discover_if_changed()

    def _discover_unlocked(self):
        # 1. 发现已有的自定义 python 类
        apis_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "apis"))
        custom_apis_by_id: Dict[str, BaseTimApi] = {}
        custom_apis_by_name: Dict[str, BaseTimApi] = {}
        custom_apis_by_full_cmd: Dict[str, BaseTimApi] = {}

        for _, module_name, is_pkg in pkgutil.iter_modules([apis_dir]):
            if module_name == "base" or is_pkg:
                continue
            full_module_name = f"apis.{module_name}"
            try:
                mod = importlib.import_module(full_module_name)
                for attr_name in dir(mod):
                    attr = getattr(mod, attr_name)
                    if isinstance(attr, type) and issubclass(attr, BaseTimApi) and attr is not BaseTimApi:
                        instance = attr()
                        if instance.api_id:
                            custom_apis_by_id[instance.api_id] = instance
                            custom_apis_by_name[instance.name] = instance
                            if instance.service_name and instance.command:
                                custom_apis_by_full_cmd[f"v4/{instance.service_name}/{instance.command}"] = instance
            except Exception as e:
                print(f"[WARN] Failed to load module {full_module_name}: {e}")

        # 2. 动态扫描并读取所有云产品 API 目录 (任意 *_full_catalog.json 插件)
        sources = self._catalog_sources()
        preferred = [d.catalog_filename for d in SERVICE_DESCRIPTORS if d.catalog_filename]
        catalog_files = [
            (service_id_for_catalog_filename(filename), sources[filename])
            for filename in preferred
            if filename in sources
        ]
        catalog_files.extend(
            (service_id_for_catalog_filename(filename), sources[filename])
            for filename in sorted(sources)
            if filename not in preferred
        )

        ordered_list: List[BaseTimApi] = []
        used_custom_api_ids = set()

        for default_service_type, catalog_path in catalog_files:
            if not os.path.exists(catalog_path):
                continue
            filename = os.path.basename(catalog_path)
            catalog_data = self._load_catalog_data(filename, catalog_path)
            if catalog_data is None:
                continue

            for item in catalog_data:
                api_id = item.get("api_id")
                name = item.get("name")
                full_cmd = item.get("full_command") or item.get("command")
                doc_id = item.get("doc_id")

                # 确保标注 service_type
                if "service_type" not in item:
                    item["service_type"] = default_service_type

                # 兼容清洗：若 name 包含冗余的 (Action) 后缀，清洗为纯净名称
                raw_name = str(item.get("name") or "").strip()
                action_str = str(item.get("action") or item.get("command") or "").strip()
                if action_str and (raw_name.endswith(f"({action_str})") or raw_name.endswith(f"（{action_str}）")):
                    clean_name = raw_name[:-len(f"({action_str})")].strip()
                    item["name"] = clean_name

                # 严格匹配已有自定义实现（避免跨服务重名 command 碰撞）
                matched_candidate = (
                    custom_apis_by_id.get(api_id) or
                    custom_apis_by_full_cmd.get(full_cmd) or
                    custom_apis_by_name.get(name)
                )

                if matched_candidate and matched_candidate.api_id not in used_custom_api_ids:
                    matched_custom = matched_candidate
                    used_custom_api_ids.add(matched_custom.api_id)
                    # 同步官方标准目录层级、名称与文档链接
                    matched_custom.name = item.get("name", matched_custom.name)
                    matched_custom.category = item.get("category", matched_custom.category)
                    matched_custom.subcategory = item.get("subcategory", matched_custom.subcategory)
                    matched_custom.path = item.get("path", [])
                    matched_custom.doc_id = doc_id
                    matched_custom.doc_url = item.get("doc_url", matched_custom.doc_url)
                    matched_custom.service_type = item.get("service_type", default_service_type)
                    api_instance = matched_custom
                else:
                    api_instance = DynamicTimApi(item)

                # 全维度多键索引 (支持 Action、command、api_id、全路径及大小写不敏感检索)
                def _bind(key: Optional[str]):
                    if not key:
                        return
                    s = str(key).strip()
                    if not s:
                        return
                    self._apis[s] = api_instance
                    self._apis[s.lower()] = api_instance

                _bind(api_instance.api_id)
                _bind(api_id)
                _bind(api_instance.name)
                if raw_name:
                    _bind(raw_name)
                _bind(getattr(api_instance, "action", None))
                _bind(getattr(api_instance, "command", None))
                _bind(getattr(api_instance, "full_command", None))

                service_name = getattr(api_instance, "service_name", None)
                cmd = getattr(api_instance, "command", None)
                if service_name and cmd:
                    _bind(f"{service_name}/{cmd}")
                    _bind(f"v4/{service_name}/{cmd}")

                act = getattr(api_instance, "action", None) or cmd
                if act:
                    _bind(f"{default_service_type}_{act}")
                    _bind(f"{default_service_type.lower()}_{act.lower()}")

                if doc_id:
                    _bind(f"{default_service_type}_{doc_id}")
                    if default_service_type == "im":
                        _bind(f"tim_{doc_id}")

                ordered_list.append(api_instance)

        # 3. 注册其他未在 catalog 中的遗留类到 lookup map，但不污染官方目录树
        for inst in custom_apis_by_id.values():
            if inst.api_id not in self._apis:
                self._apis[inst.api_id] = inst
                self._apis[inst.api_id.lower()] = inst

        self._ordered_apis = ordered_list
        self._discovered = True
        self._catalog_signature = self._read_catalog_signature()

    def _openapi_overlay(self) -> tuple[dict[str, BaseTimApi], list[BaseTimApi], list[dict]]:
        """Load tenant-scoped OpenAPI endpoints & service definitions without cross-tenant leakage."""
        try:
            from core.openapi_store import OpenApiServiceStore
            from core.runtime_context import runtime_auth_scope

            scope = runtime_auth_scope.get()
            store = OpenApiServiceStore()
            stamp = store.scope_version_stamp(scope)
        except Exception:
            return {}, [], []

        cache_key = (stamp[0], stamp[1], stamp[2])
        with self._lock:
            cached = self._openapi_cache.get(cache_key)
            if cached is not None and cached[0] == stamp:
                return cached[1], cached[2], cached[3]

        rows = store.list_services(scope, include_catalog=True)
        lookup: dict[str, BaseTimApi] = {}
        ordered: list[BaseTimApi] = []
        service_defs: list[dict] = []

        def _bind_local(key: Optional[str], inst: BaseTimApi) -> None:
            if not key:
                return
            s = str(key).strip()
            if not s:
                return
            lookup[s] = inst
            lookup[s.lower()] = inst

        for svc in rows:
            sid = str(svc.get("service_id") or "").strip().lower()
            catalog = svc.get("catalog") or []
            if not sid:
                continue
            service_defs.append(
                {
                    "id": sid,
                    "name": svc.get("name") or sid.upper(),
                    "short_name": svc.get("short_name") or sid.upper(),
                    "tag": sid.upper()[:10],
                    "description": svc.get("description") or f"OpenAPI 3.0 内部服务: {svc.get('name')}",
                    "protocol": "openapi",
                    "default_version": "",
                    "doc_url": svc.get("spec_url") or "",
                    "icon_name": "cloud",
                    "badge_color": "purple",
                    "api_count": len(catalog),
                    "base_url": svc.get("base_url") or "",
                    "business_group": svc.get("business_group") or "",
                    "tags": svc.get("tags") or [],
                    "active_env_id": svc.get("active_env_id") or "default",
                    "active_env_name": svc.get("active_env_name") or "默认环境",
                    "active_env_tag": svc.get("active_env_tag") or "PROD",
                    "environments": svc.get("environments") or [],
                }
            )
            for item in catalog:
                if not isinstance(item, dict):
                    continue
                enriched = {
                    **item,
                    "service_type": sid,
                    "service_name": sid,
                    "protocol": "openapi",
                }
                inst = DynamicTimApi(enriched)
                ordered.append(inst)
                _bind_local(inst.api_id, inst)
                _bind_local(inst.command, inst)
                _bind_local(inst.action, inst)
                _bind_local(inst.name, inst)
                if inst.command:
                    _bind_local(f"{sid}/{inst.command}", inst)
                    _bind_local(f"{sid}_{inst.command}", inst)

        with self._lock:
            self._openapi_cache[cache_key] = (stamp, lookup, ordered, service_defs)
        return lookup, ordered, service_defs

    def get_api(self, api_id: str) -> Optional[BaseTimApi]:
        self.discover()
        if not api_id:
            return None
        clean = str(api_id).strip()
        with self._lock:
            apis = self._apis
        oa_lookup, _, oa_services = self._openapi_overlay()
        oa_service_ids = {str(s["id"]).lower() for s in oa_services}
        lower_clean = clean.lower()
        # Prefer explicit service-qualified OpenAPI matches when targeting an OpenAPI service
        if any(
            lower_clean.startswith(f"{sid}_") or lower_clean.startswith(f"{sid}/")
            for sid in oa_service_ids
        ):
            found = oa_lookup.get(clean) or oa_lookup.get(lower_clean)
            if found:
                return found

        found = apis.get(clean) or apis.get(lower_clean)
        if found:
            return found
        if clean.startswith("v4/"):
            found = apis.get(clean[3:]) or apis.get(clean[3:].lower())
            if found:
                return found
        else:
            found = apis.get(f"v4/{clean}") or apis.get(f"v4/{clean}".lower())
            if found:
                return found
        return oa_lookup.get(clean) or oa_lookup.get(lower_clean)

    def iter_apis(self, service_type: Optional[str] = None) -> List[BaseTimApi]:
        """Return ordered API instances for built-in services plus caller tenant's OpenAPI services."""
        self.discover()
        with self._lock:
            ordered = list(self._ordered_apis)
        _, oa_ordered, _ = self._openapi_overlay()
        combined = ordered + oa_ordered
        if service_type:
            target = str(service_type).strip().lower()
            return [
                api
                for api in combined
                if (getattr(api, "service_type", "im") or "im").lower() == target
            ]
        return combined

    def list_apis(self, service_type: Optional[str] = None) -> List[dict]:
        return [api.to_metadata() for api in self.iter_apis(service_type=service_type)]

    def list_services(self) -> List[dict]:
        """统计并返回已注册的腾讯云产品服务列表（含 IM、云直播、OpenAPI 内部服务及任意未来扩展服务）"""
        self.discover()
        with self._lock:
            ordered = list(self._ordered_apis)
        service_counts = {}
        for api in ordered:
            st = getattr(api, "service_type", "im") or "im"
            service_counts[st] = service_counts.get(st, 0) + 1

        service_defs = []
        seen_services: set[str] = set()
        for desc in SERVICE_DESCRIPTORS:
            if desc.id in service_counts:
                seen_services.add(desc.id)
                service_defs.append(desc.to_service_dict(api_count=service_counts[desc.id]))

        for st, count in service_counts.items():
            if st not in seen_services:
                service_defs.append(get_service_descriptor(st).to_service_dict(api_count=count))

        _, _, oa_services = self._openapi_overlay()
        service_defs.extend(oa_services)

        return service_defs

    def get_services_summary(self, allowed_services: Optional[Iterable[str]] = None) -> dict:
        """获取当前注册表中所有业务与接口的动态统计摘要 (SSoT 单点真实源，防止提示词与UI硬编码)"""
        self.discover()
        all_services = self.list_services()
        if allowed_services is not None:
            allowed_set = {
                str(svc).strip().lower()
                for svc in allowed_services
                if str(svc).strip()
            }
            services = [
                s for s in all_services if str(s.get("id") or "").strip().lower() in allowed_set
            ]
            total_apis = sum(int(s.get("api_count", 0) or 0) for s in services)
        else:
            services = all_services
            _, oa_ordered, _ = self._openapi_overlay()
            total_apis = len(self._ordered_apis) + len(oa_ordered)

        parts = [f"{s.get('name', s.get('id'))} ({s.get('api_count', 0)} 项)" for s in services]
        service_names = [s.get("name", s.get("id")) for s in services]

        breakdown_text = "、".join(parts) if parts else f"共 {total_apis} 项"
        if allowed_services is not None and len(services) == 1:
            svc = services[0]
            svc_id = str(svc.get("id") or "")
            svc_name = str(svc.get("name") or svc_id)
            prompt_text = f"{svc_name}（service_id=`{svc_id}`，共 {total_apis} 项接口）"
        else:
            prompt_text = (
                f"腾讯云与内部多业务全量接口（动态聚合 {len(services)} 大服务体系、共计 {total_apis} 项接口，"
                f"当前已加载 {breakdown_text}，支持即插即用任意扩展更多业务）"
            )

        return {
            "services": services,
            "total_apis": total_apis,
            "services_count": len(services),
            "service_names": service_names,
            "breakdown_text": breakdown_text,
            "prompt_text": prompt_text,
        }

    def reload(self):
        shadow = ApiRegistry()
        shadow._discover_unlocked()
        with self._lock:
            self._apis = shadow._apis
            self._ordered_apis = shadow._ordered_apis
            self._discovered = True
            self._catalog_signature = shadow._catalog_signature
            self._openapi_cache.clear()


registry = ApiRegistry()
