# ruff: noqa: BLE001, S110, S112, UP006, UP015, UP017, UP035, UP045

import hashlib
import json
import os
import re
import shutil
import threading
import time
import unicodedata
import uuid
import weakref
from contextlib import contextmanager, suppress
from datetime import UTC, datetime
from typing import Any, cast
from urllib.parse import quote, unquote

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows keeps the thread lock fallback
    fcntl = None

from core.runtime_context import runtime_auth_scope, runtime_is_admin, runtime_user_id, runtime_user_partition
from core.namespace import (
    CANONICAL_DATABASE_FILENAME,
    get_env,
)
from core.persistence import (
    MetadataQuotaExceeded,
    SqliteAppSettingsStore,
    SqliteAuditStore,
    SqliteBotMetadataStore,
    SqliteOrchestrationStore,
    database_path as resolve_database_path,
)
from core.file_storage import atomic_write_json

from .constants import HIGH_RISK_API_KEYWORDS
from .file_parser import format_file_size, get_file_category_and_type
from .models import (
    BotConfig,
    LearnedGuideline,
    LLMConfig,
    MemoryItem,
    ScriptSkillItem,
    now_iso,
)

MAX_HISTORY_MESSAGE_BYTES = 2 * 1024 * 1024
MAX_HISTORY_METADATA_BYTES = 2 * 1024 * 1024
MAX_RUNTIME_TOTAL_FILE_BYTES = 512 * 1024 * 1024
MAX_MEMORY_KEY_CHARS = 256
MAX_MEMORY_CONTENT_CHARS = 16_384
MAX_MEMORIES_PER_SCOPE = 200
MAX_GUIDELINE_INSTRUCTION_CHARS = 16_384
MAX_GUIDELINE_REASON_CHARS = 4_096
MAX_GUIDELINES_PER_SCOPE = 100
MAX_BOTS_PER_SCOPE = 50
MAX_SKILLS_PER_SCOPE = 100
MAX_SKILL_METADATA_BYTES = 32 * 1024


class BotIdConflict(ValueError):
    """A concurrent creator already claimed the globally unique BOT ID."""


class ResourceQuotaExceeded(ValueError):
    """A mutable BOT resource has reached its scope quota."""


def normalize_guideline_instruction(value: Any) -> str:
    normalized = unicodedata.normalize("NFKC", str(value or ""))
    return " ".join(normalized.split()).casefold()


def _truncate_history_text(value: Any, limit: int = MAX_HISTORY_MESSAGE_BYTES) -> str:
    text = str(value or "")
    encoded = text.encode("utf-8")
    if len(encoded) <= limit:
        return text
    suffix = "\n[内容超过单条历史消息限制，已截断]"
    return encoded[: max(0, limit - len(suffix.encode("utf-8")))].decode("utf-8", "ignore") + suffix


def _bound_history_metadata(metadata: dict | None) -> dict[str, Any]:
    candidate = metadata if isinstance(metadata, dict) else {}
    try:
        encoded = json.dumps(candidate, ensure_ascii=False, default=str).encode("utf-8")
    except (TypeError, ValueError):
        return {"_truncated": True, "_reason": "metadata_not_serializable"}
    if len(encoded) <= MAX_HISTORY_METADATA_BYTES:
        return candidate
    return {
        "_truncated": True,
        "_reason": "metadata_size_limit",
        "_original_size_bytes": len(encoded),
    }


class BotManager:
    def __init__(self, data_dir: str | None = None, *, database_url: str | None = None):
        base_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
        explicit_data_dir = data_dir is not None
        self.data_dir = (
            data_dir
            or get_env("DATA_DIR", default=os.path.join(base_dir, "data"))
            or os.path.join(base_dir, "data")
        )
        self.bots_dir = os.path.join(self.data_dir, "bots")
        self.llm_config_path = os.path.join(self.data_dir, "llm_config.json")
        self.bot_model_keys_path = os.path.join(self.data_dir, "bot_model_keys.json")
        if database_url is not None and str(database_url).strip():
            database_target = str(database_url).strip()
        elif explicit_data_dir:
            database_target = os.path.join(self.data_dir, CANONICAL_DATABASE_FILENAME)
        else:
            database_target = resolve_database_path()
        self.database_path = resolve_database_path(database_target)
        self.metadata_store = SqliteBotMetadataStore(self.database_path)
        self.settings_store = SqliteAppSettingsStore(self.database_path)
        self.audit_store = SqliteAuditStore(self.database_path)
        self.orchestration_store = SqliteOrchestrationStore(self.database_path)
        self._lock = threading.RLock()
        # Locks are per runtime path; weak values avoid retaining one lock for
        # every short-lived authenticated session forever.
        self._history_locks: weakref.WeakValueDictionary[str, threading.RLock] = weakref.WeakValueDictionary()
        self._history_clear_epochs: dict[str, int] = {}
        self._history_file_lock_state = threading.local()
        os.makedirs(self.data_dir, mode=0o700, exist_ok=True)  # pi-lens-ignore: unchecked-throwing-call-python -- persistence boundary
        os.chmod(self.data_dir, 0o700)
        os.makedirs(self.bots_dir, mode=0o700, exist_ok=True)  # pi-lens-ignore: unchecked-throwing-call-python -- persistence boundary
        os.chmod(self.bots_dir, 0o700)
        if os.path.exists(self.llm_config_path):
            with suppress(OSError):
                os.chmod(self.llm_config_path, 0o600)
        if os.path.exists(self.bot_model_keys_path):
            with suppress(OSError):
                os.chmod(self.bot_model_keys_path, 0o600)
        self._ensure_default_bot()

    # -------------------------------------------------------------
    # LLM 全局模型配置
    # -------------------------------------------------------------
    def get_llm_config(self) -> LLMConfig:
        if os.path.exists(self.llm_config_path):
            try:
                with suppress(OSError):
                    os.chmod(self.llm_config_path, 0o600)
                with open(self.llm_config_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    return LLMConfig(**data)
            except Exception:
                pass
        return LLMConfig()

    def save_llm_config(self, config: LLMConfig):
        with self._lock:
            # The API key stays in a 0600 file, but the publication itself
            # must still serialize across independent local processes.
            atomic_write_json(
                self.llm_config_path,
                config.model_dump(),
                mode=0o600,
            )
            with suppress(OSError):
                os.chmod(self.llm_config_path, 0o600)

    def get_masked_llm_config(self) -> dict[str, Any]:
        cfg = self.get_llm_config().model_dump()
        key = cfg.get("api_key", "")
        if key:
            if len(key) > 8:
                cfg["api_key_masked"] = key[:3] + "..." + key[-4:]
            else:
                cfg["api_key_masked"] = "***"
        else:
            cfg["api_key_masked"] = ""
        # The raw credential must never cross the API boundary.
        cfg["api_key"] = ""
        cfg["has_api_key"] = bool(key)
        return cfg

    @staticmethod
    def _mask_secret_value(key: str) -> str:
        if not key:
            return ""
        if len(key) > 8:
            return key[:3] + "..." + key[-4:]
        return "***"

    def _load_bot_model_keys(self) -> dict[str, str]:
        if os.path.exists(self.bot_model_keys_path):
            try:
                with suppress(OSError):
                    os.chmod(self.bot_model_keys_path, 0o600)
                with open(self.bot_model_keys_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    return {
                        str(k): str(v)
                        for k, v in data.items()
                        if isinstance(k, str) and isinstance(v, str) and v
                    }
            except Exception:
                pass
        return {}

    def get_bot_model_api_key(self, bot_id: str) -> str:
        return self._load_bot_model_keys().get(str(bot_id), "")

    def _sync_bot_model_key(self, bot_id: str, model_override: dict[str, Any] | None) -> None:
        with self._lock:
            keys = self._load_bot_model_keys()
            changed = False
            if not isinstance(model_override, dict) or not model_override:
                if bot_id in keys:
                    keys.pop(bot_id, None)
                    changed = True
            elif "api_key" in model_override:
                raw_key = str(model_override.get("api_key") or "").strip()
                if raw_key == "":
                    if bot_id in keys:
                        keys.pop(bot_id, None)
                        changed = True
                elif "..." not in raw_key and raw_key != "[redacted]" and raw_key != "***":
                    if keys.get(bot_id) != raw_key:
                        keys[bot_id] = raw_key
                        changed = True
            if changed:
                atomic_write_json(self.bot_model_keys_path, keys, mode=0o600)
                with suppress(OSError):
                    os.chmod(self.bot_model_keys_path, 0o600)

    def mask_bot_model_override(
        self,
        bot_id: str,
        model_override: dict[str, Any] | None,
    ) -> dict[str, Any] | None:
        if not isinstance(model_override, dict):
            return model_override
        masked = dict(model_override)
        raw_key = str(masked.get("api_key") or "").strip()
        if raw_key and "..." not in raw_key and raw_key != "[redacted]" and raw_key != "***":
            saved_key = raw_key
        else:
            saved_key = self.get_bot_model_api_key(bot_id)
        if "api_key" in masked or saved_key:
            masked["api_key"] = ""
            masked["api_key_masked"] = self._mask_secret_value(saved_key)
            masked["has_api_key"] = bool(saved_key)
        return masked

    # -------------------------------------------------------------
    # 安全基线与高危操作审计规则
    # -------------------------------------------------------------
    def get_high_risk_keywords(self) -> list[str]:
        """读取共享的高危接口规则，SQLite 是运行期事实源。"""
        setting = self.settings_store.get("security.high_risk_keywords")
        if setting is not None:
            keywords = setting.get("value")
            if isinstance(keywords, list) and keywords:
                return list(
                    dict.fromkeys(
                        str(keyword).strip().lower()
                        for keyword in keywords
                        if str(keyword).strip()
                    )
                )

        return list(HIGH_RISK_API_KEYWORDS)

    def set_high_risk_keywords(
        self,
        keywords: list[str],
        *,
        actor_subject: str = "",
        issuer: str = "",
        tenant_id: str = "",
    ) -> list[str]:
        """事务化保存共享高危接口规则并记录审计事件。"""
        with self._lock:
            clean_kws = list(
                dict.fromkeys(
                    str(keyword).strip().lower()
                    for keyword in keywords
                    if str(keyword).strip()
                )
            )
            setting = self.settings_store.set(
                "security.high_risk_keywords",
                clean_kws,
                # The current rule is process-wide/global. The authenticated
                # scope is recorded in the audit event; it must not make the
                # rule invisible to the unscoped enforcement path.
                issuer="",
                tenant_id="",
                updated_by=actor_subject,
            )
            self.audit_store.append(
                action="security.high_risk_keywords.update",
                resource_type="app_setting",
                resource_id="security.high_risk_keywords",
                actor_subject=actor_subject,
                issuer=issuer,
                tenant_id=tenant_id,
                metadata={
                    "version": setting["version"],
                    "keyword_count": len(clean_kws),
                },
            )
            return clean_kws

    # -------------------------------------------------------------
    # 智能体实体管理
    # -------------------------------------------------------------
    def _bot_dir(self, bot_id: str) -> str:
        # 净化合法路径字符
        clean_id = re.sub(r"[^a-zA-Z0-9_\-]", "_", bot_id)
        return os.path.join(self.bots_dir, clean_id)

    def _metadata_scope(
        self,
        bot_id: str,
        user_id: str | None = None,
        bot: BotConfig | None = None,
    ) -> dict[str, str]:
        """Resolve the SQLite scope for the current BOT and identity."""
        bot = bot or self.get_bot(bot_id)
        effective_user_id = runtime_user_id.get() if user_id is None else str(user_id)
        if bot and bot.visibility == "public":
            active_scope = runtime_auth_scope.get()
            is_local = effective_user_id == "local" and not active_scope.issuer and not active_scope.tenant_id
            owner_subject = "" if is_local else effective_user_id
            return {
                "issuer": active_scope.issuer,
                "tenant_id": active_scope.tenant_id,
                "owner_subject": owner_subject,
            }
        if not bot:
            return {"issuer": "", "tenant_id": "", "owner_subject": ""}
        active_scope = runtime_auth_scope.get()
        bot_issuer = str(getattr(bot, "issuer", "") or "")
        bot_tenant = str(getattr(bot, "tenant_id", "") or "")
        if (
            (bot_issuer or bot_tenant)
            and (
                active_scope.issuer != bot_issuer
                or active_scope.tenant_id != bot_tenant
            )
        ):
            # Keep internal callers fail-closed even when an API dependency
            # was bypassed: a different tenant must resolve an empty scope.
            return {
                "issuer": active_scope.issuer,
                "tenant_id": active_scope.tenant_id,
                "owner_subject": (
                    "" if effective_user_id == "local" else effective_user_id
                ),
            }
        return {
            "issuer": bot_issuer,
            "tenant_id": bot_tenant,
            # Local development historically stored ownerless private BOT data
            # under the empty scope. Claiming it as 'local' must retain it.
            "owner_subject": "" if bot.owner_id == "local" and not bot_issuer and not bot_tenant else str(bot.owner_id or ""),
        }

    @staticmethod
    def _guideline_scope(bot: BotConfig) -> dict[str, str]:
        """Return the BOT-definition scope for shared guideline rows.

        Public BOT runtime memories are user-partitioned, but learned
        guidelines belong to the BOT definition itself and must remain visible
        to every authorized user of that public BOT.
        """
        return {
            "issuer": str(bot.issuer or ""),
            "tenant_id": str(bot.tenant_id or ""),
            "owner_subject": "" if bot.visibility != "public" and bot.owner_id == "local" and not bot.issuer and not bot.tenant_id else str(bot.owner_id or ""),
        }

    @staticmethod
    def bot_scope_matches(
        bot: BotConfig,
        *,
        issuer: str = "",
        tenant_id: str = "",
    ) -> bool:
        """Return whether a BOT definition belongs to the authenticated scope."""
        bot_issuer = str(getattr(bot, "issuer", "") or "")
        bot_tenant = str(getattr(bot, "tenant_id", "") or "")
        # Built-in public BOTs created before tenant scoping are global
        # definitions. Their mutable state remains requester-partitioned.
        if bot.visibility == "public" and not bot_issuer and not bot_tenant:
            return True
        return bot_issuer == str(issuer or "") and bot_tenant == str(tenant_id or "")

    @classmethod
    def can_access_bot(
        cls,
        bot: BotConfig,
        *,
        user_id: str | None = None,
        is_admin: bool | None = None,
        issuer: str | None = None,
        tenant_id: str | None = None,
    ) -> bool:
        scope = runtime_auth_scope.get()
        subject = runtime_user_id.get() if user_id is None else user_id
        admin = runtime_is_admin.get() if is_admin is None else is_admin
        return cls.bot_scope_matches(
            bot,
            issuer=scope.issuer if issuer is None else issuer,
            tenant_id=scope.tenant_id if tenant_id is None else tenant_id,
        ) and (admin or bot.visibility == "public" or bot.owner_id == subject)

    @classmethod
    def can_edit_bot_definition(
        cls,
        bot: BotConfig,
        *,
        user_id: str | None = None,
        is_admin: bool | None = None,
        issuer: str | None = None,
        tenant_id: str | None = None,
    ) -> bool:
        """Global templates can be used across tenants, but not edited by them."""
        scope = runtime_auth_scope.get()
        active_issuer = scope.issuer if issuer is None else issuer
        active_tenant = scope.tenant_id if tenant_id is None else tenant_id
        if str(bot.issuer or "") != str(active_issuer or "") or str(bot.tenant_id or "") != str(active_tenant or ""):
            return False
        subject = runtime_user_id.get() if user_id is None else user_id
        admin = runtime_is_admin.get() if is_admin is None else is_admin
        return admin or (bot.visibility != "public" and bot.owner_id == subject)

    def _runtime_dir(self, bot_id: str, user_id: str | None = None) -> str:
        """Return per-user mutable state directory for public Bots."""
        bot_dir = self._bot_dir(bot_id)
        bot = self.get_bot(bot_id)
        effective_user_id = runtime_user_id.get() if user_id is None else str(user_id)
        partition = runtime_user_partition(effective_user_id)
        if bot and bot.visibility == "public" and partition is not None:
            return os.path.join(bot_dir, "users", partition)
        return bot_dir

    def _history_session_lock(self, bot_id: str, user_id: str | None = None) -> threading.RLock:
        """Return a stable lock for one bot/user history stream."""
        key = os.path.abspath(self._runtime_dir(bot_id, user_id))
        with self._lock:
            lock = self._history_locks.get(key)
            if lock is None:
                lock = threading.RLock()
                self._history_locks[key] = lock
            return lock

    @contextmanager
    def _history_storage_lock(self, bot_id: str, user_id: str | None = None):
        """Serialize one history stream across threads and OS processes."""
        runtime_dir = os.path.abspath(self._runtime_dir(bot_id, user_id))
        os.makedirs(runtime_dir, mode=0o700, exist_ok=True)
        with suppress(OSError):
            os.chmod(runtime_dir, 0o700)

        thread_lock = self._history_session_lock(bot_id, user_id)
        lock_key = runtime_dir
        held = getattr(self._history_file_lock_state, "held", set())
        with thread_lock:
            if lock_key in held or fcntl is None:
                yield
                return

            lock_path = os.path.join(runtime_dir, ".history.lock")
            with open(lock_path, "a+", encoding="utf-8") as lock_file:
                with suppress(OSError):
                    os.chmod(lock_path, 0o600)
                try:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
                except OSError as exc:
                    raise RuntimeError(f"无法获取历史文件锁: {lock_path}") from exc
                held.add(lock_key)
                self._history_file_lock_state.held = held
                try:
                    yield
                finally:
                    held.discard(lock_key)
                    with suppress(OSError):
                        fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)

    def _uploads_dir(self, bot_id: str, user_id: str | None = None) -> str:
        return os.path.join(self._runtime_dir(bot_id, user_id), "uploads")

    DEFAULT_BUILTIN_REVISION = 2
    LIVE_BUILTIN_REVISION = 1

    _BUILTIN_FLAG_DEFAULTS: dict[str, dict[str, Any]] = {
        "default_assistant": {
            "is_builtin": True,
            "is_default": True,
            "readonly_definition": True,
            "can_create_bots": True,
            "service_scope": "all",
        },
        "css_live_operator": {
            "is_builtin": True,
            "is_default": False,
            "readonly_definition": False,
            "can_create_bots": False,
            "service_scope": "live",
        },
    }

    @classmethod
    def _normalize_builtin_bot(cls, bot: BotConfig) -> BotConfig:
        """Backfill declarative built-in flags when reading legacy persisted records."""
        defaults = cls._BUILTIN_FLAG_DEFAULTS.get(bot.id)
        if not defaults:
            return bot
        updates: dict[str, Any] = {}
        if not bot.is_builtin:
            updates["is_builtin"] = defaults["is_builtin"]
        if defaults["is_default"] and not bot.is_default:
            updates["is_default"] = True
        if defaults["readonly_definition"] and not bot.readonly_definition:
            updates["readonly_definition"] = True
        if defaults["can_create_bots"] and not bot.can_create_bots:
            updates["can_create_bots"] = True
        if bot.service_scope == "all" and defaults["service_scope"] != "all":
            updates["service_scope"] = defaults["service_scope"]
        return bot.model_copy(update=updates) if updates else bot

    def _ensure_default_bot(self):
        default_id = "default_assistant"
        self._bot_dir(default_id)
        default_name = "腾讯云全能架构管家"
        default_desc = "内置腾讯云多业务云产品标准库（云直播 CSS、即时通信 IM 及未来扩展云服务）与 Python 执行沙箱的智能调度架构管家"
        default_prompt = (
            "你是一个专业的腾讯云多业务云架构与自动化运维技术专家（涵盖云直播 API 3.0、即时通信 IM REST API，并具备即插即用扩展任意云服务的能力）。\n"
            "你精通腾讯云 API 3.0 规范（Action、签名、通用混流、流状态巡检、录制转码）、IM 架构（UserSig、REST、群组关系链、消息流转）。\n"
            "你可以通过直接编写并执行 Python 脚本，调度 `cloud_call`、`live_call`、`im_call`、`cloud_search_apis` 等工具完成接口联调、复杂排障、多流监控与批量数据处理。\n"
            "当发现用户有高频或特定模式的需求时，你可以主动通过工具将经验固化为【技能】或【强化自己的提示词】。"
        )
        default_prompts = [
            "查询当前在线直播流推流状态并统计码率与帧率",
            "拉取违规直播流并调用 DropLiveStream 执行安全熔断断流",
            "配置直播通用混流模板 (CreateCommonMixStream) 并输出参数结构",
            "批量拉取活跃群组最近 20 条消息并导出 Excel 分析报表"
        ]

        if not self.get_bot(default_id):
            try:
                self.create_bot(
                    bot_id=default_id,
                    name=default_name,
                    avatar="🤖",
                    description=default_desc,
                    base_prompt=default_prompt,
                    suggested_prompts=default_prompts,
                    visibility="public",
                    is_builtin=True,
                    is_default=True,
                    readonly_definition=True,
                    can_create_bots=True,
                    builtin_revision=self.DEFAULT_BUILTIN_REVISION,
                    service_scope="all",
                )
            except BotIdConflict:
                pass
        else:
            # 按 builtin_revision 升级内置默认智能体定义，避免依赖文案数字判断。
            existing = self.get_bot(default_id)
            if existing:
                previous_definition = existing.model_dump()
                existing.visibility = "public"
                existing.is_builtin = True
                existing.is_default = True
                existing.readonly_definition = True
                existing.can_create_bots = True
                existing.service_scope = "all"
                if existing.builtin_revision < self.DEFAULT_BUILTIN_REVISION:
                    if existing.builtin_revision == 0 and (
                        "166" in existing.description
                        or "261" in existing.description
                        or "IM (Instant Messaging)" in existing.base_prompt
                    ):
                        existing.name = default_name
                        existing.description = default_desc
                        existing.base_prompt = default_prompt
                        existing.suggested_prompts = default_prompts
                    existing.builtin_revision = self.DEFAULT_BUILTIN_REVISION
                if existing.model_dump() != previous_definition:
                    self.save_bot(existing)

        # 确保云直播专属巡检官内置就绪
        live_id = "css_live_operator"
        self._bot_dir(live_id)
        if not self.get_bot(live_id):
            try:
                self.create_bot(
                    bot_id=live_id,
                    name="云直播流媒体巡检官",
                    avatar="📡",
                    description="专精腾讯云直播 CSS 流状态巡检、混流布局配置、断流禁推熔断与音视频推拉流诊断",
                    base_prompt=(
                        "你是一个专精腾讯云直播 (CSS) 核心业务与流媒体运维的专业智能体。\n"
                        "你熟练掌握腾讯云直播 API 3.0 体系（包括流状态查询、推断流监控、录制转码规则、混流模版、鉴权防盗链及安全熔断）。\n"
                        "在处理推断流与混流任务时，编写紧凑高效的 Python 代码直接调用 `live_call(action, payload)` 或 `cloud_call`，提取 Response 中的核心流媒体指标。\n"
                        "对涉及断流 (DropLiveStream)、封禁推流 (ForbidLiveStream) 的操作，严格遵守防线原则，确保流名、域名与解禁时间精确无误。"
                    ),
                    suggested_prompts=[
                        "巡检指定域名的所有在线直播流及其实时帧率",
                        "对指定的异常推流执行 DropLiveStream 立即断流",
                        "生成一套主辅画面画中画的通用混流参数 (CreateCommonMixStream)",
                        "导出本月直播录制与转码规则配置清单"
                    ],
                    visibility="public",
                    is_builtin=True,
                    is_default=False,
                    readonly_definition=False,
                    can_create_bots=False,
                    builtin_revision=self.LIVE_BUILTIN_REVISION,
                    service_scope="live",
                )
            except BotIdConflict:
                pass

    def list_bots(self, user_id: str | None = None) -> list[dict[str, Any]]:
        result = []
        active_scope = runtime_auth_scope.get()
        for data in self.metadata_store.list_bots():
            try:
                entry = str(data.get("id") or "")
                bot = self._normalize_builtin_bot(BotConfig(**data))
                if not self.bot_scope_matches(
                    bot,
                    issuer=active_scope.issuer,
                    tenant_id=active_scope.tenant_id,
                ):
                    continue
                scope = self._metadata_scope(entry, user_id=user_id, bot=bot)
                data = bot.model_dump()
                data["model_override"] = self.mask_bot_model_override(
                    entry, data.get("model_override")
                )
                data["script_skills_count"] = len(
                    self.metadata_store.list_script_skills(entry, **scope)
                )
                data["memories_count"] = len(
                    self.metadata_store.list_memories(entry, **scope)
                )
                data["guidelines_count"] = len(bot.learned_guidelines)
                data["files_count"] = len(
                    self.metadata_store.list_files(entry, **scope)
                )

                # 读取最近一条聊天记录 (微信/WhatsApp 风格会话列表摘要)
                last_message = None
                hist = self.get_history(entry, limit=1, user_id=user_id)
                if hist:
                    last_item = hist[-1]
                    last_message = {
                        "role": last_item.get("role", "assistant"),
                        "content": last_item.get("content", ""),
                        "timestamp": last_item.get("timestamp", "")
                    }
                data["last_message"] = last_message
                result.append(data)
            except Exception:
                continue

        # 排序：默认智能体置顶，其余按最后聊天/更新时间倒序
        def get_sort_key(b):
            is_default = 1 if b.get("is_default") else 0
            last_ts = ""
            if b.get("last_message") and b["last_message"].get("timestamp"):
                last_ts = b["last_message"]["timestamp"]
            elif b.get("updated_at"):
                last_ts = b["updated_at"]
            elif b.get("created_at"):
                last_ts = b["created_at"]
            return (is_default, last_ts)

        result.sort(key=get_sort_key, reverse=True)
        return result

    def list_bot_roster(self, user_id: str | None = None) -> list[dict[str, Any]]:
        """Return lightweight scoped bot metadata for prompt rosters without per-bot asset queries."""
        active_scope = runtime_auth_scope.get()
        roster: list[dict[str, Any]] = []
        for data in self.metadata_store.list_bots():
            try:
                bot = self._normalize_builtin_bot(BotConfig(**data))
                if not self.bot_scope_matches(
                    bot,
                    issuer=active_scope.issuer,
                    tenant_id=active_scope.tenant_id,
                ):
                    continue
                roster.append(
                    {
                        "id": bot.id,
                        "name": bot.name,
                        "description": bot.description,
                        "avatar": bot.avatar,
                        "visibility": bot.visibility,
                        "owner_id": bot.owner_id,
                        "is_builtin": bot.is_builtin,
                        "is_default": bot.is_default,
                        "service_scope": bot.service_scope,
                    }
                )
            except Exception:
                continue
        return roster

    @staticmethod
    def clean_prompt_text(text: str) -> str:
        from .bot_profile import clean_prompt_text

        return clean_prompt_text(text)

    @staticmethod
    def infer_suggested_prompts(
        name: str,
        goal: str = "",
        base_prompt: str = "",
        *,
        is_default: bool = False,
    ) -> list[str]:
        from .bot_profile import infer_suggested_prompts

        return infer_suggested_prompts(name, goal, base_prompt, is_default=is_default)

    def generate_bot_suggested_prompts(
        self,
        bot_id: str,
        force_refresh: bool = False,
    ) -> list[str]:
        from .bot_profile import generate_bot_suggested_prompts

        return generate_bot_suggested_prompts(self, bot_id, force_refresh)

    def get_bot(self, bot_id: str) -> BotConfig | None:
        data = self.metadata_store.get_bot(bot_id)
        if not isinstance(data, dict):
            return None
        try:
            if "base_prompt" in data:
                cleaned = self.clean_prompt_text(data["base_prompt"])
                if cleaned != data["base_prompt"]:
                    data["base_prompt"] = cleaned
            bot = self._normalize_builtin_bot(BotConfig(**data))
            if not bot.suggested_prompts:
                bot.suggested_prompts = self.infer_suggested_prompts(
                    bot.name, bot.description, bot.base_prompt, is_default=bot.is_default
                )
            return bot
        except Exception:
            return None

    def create_bot(
        self,
        bot_id: str,
        name: str,
        avatar: str = "🤖",
        description: str = "",
        base_prompt: str | None = None,
        suggested_prompts: list[str] | None = None,
        model_override: dict | None = None,
        owner_id: str | None = None,
        visibility: str = "private",
        issuer: str | None = None,
        tenant_id: str | None = None,
        *,
        is_builtin: bool = False,
        is_default: bool = False,
        readonly_definition: bool = False,
        can_create_bots: bool = False,
        builtin_revision: int = 0,
        service_scope: str = "all",
    ) -> BotConfig:
        b_dir = self._bot_dir(bot_id)
        os.makedirs(b_dir, exist_ok=True)  # pi-lens-ignore: unchecked-throwing-call-python -- persistence boundary
        os.makedirs(os.path.join(b_dir, "script_skills"), exist_ok=True)  # pi-lens-ignore: unchecked-throwing-call-python -- persistence boundary

        cleaned_base_prompt = self.clean_prompt_text(base_prompt or "你是一个专业的腾讯云 IM 智能助手。")
        if not suggested_prompts:
            suggested_prompts = self.infer_suggested_prompts(
                name, description, cleaned_base_prompt, is_default=is_default
            )

        active_scope = runtime_auth_scope.get()
        bot = BotConfig(
            id=bot_id,
            name=name,
            avatar=avatar,
            description=description,
            base_prompt=cleaned_base_prompt,
            suggested_prompts=suggested_prompts,
            model_override=model_override,
            owner_id=owner_id,
            issuer=active_scope.issuer if issuer is None else str(issuer or ""),
            tenant_id=active_scope.tenant_id if tenant_id is None else str(tenant_id or ""),
            visibility=visibility,
            is_builtin=is_builtin,
            is_default=is_default,
            readonly_definition=readonly_definition,
            can_create_bots=can_create_bots,
            builtin_revision=builtin_revision,
            service_scope=service_scope,
        )
        bot_directory = self._bot_dir(bot.id)
        bot_directory_existed = os.path.isdir(bot_directory)
        with self._lock:
            try:
                os.makedirs(bot_directory, exist_ok=True)  # pi-lens-ignore: unchecked-throwing-call-python -- persistence boundary
                bot.updated_at = now_iso()
                inserted = self.metadata_store.insert_bot(
                    {
                        "bot_id": bot.id,
                        "owner_subject": bot.owner_id,
                        "issuer": bot.issuer,
                        "tenant_id": bot.tenant_id,
                        "visibility": bot.visibility,
                        "definition": bot.model_dump(),
                        "created_at": bot.created_at,
                        "updated_at": bot.updated_at,
                    },
                    max_scope_items=(
                        MAX_BOTS_PER_SCOPE
                        if bot.visibility != "public"
                        else None
                    ),
                )
                if not inserted:
                    raise BotIdConflict(f"智能体 ID 已被其他创建请求占用: {bot.id}")
                self._sync_bot_model_key(bot.id, bot.model_override)
            except MetadataQuotaExceeded as exc:
                if not bot_directory_existed:
                    with suppress(OSError):
                        shutil.rmtree(bot_directory)
                raise ResourceQuotaExceeded(
                    f"每个认证作用域最多创建 {MAX_BOTS_PER_SCOPE} 个私有智能体，请先删除不再使用的智能体"
                ) from exc
        return bot

    def save_bot(self, bot: BotConfig):
        with self._lock:
            b_dir = self._bot_dir(bot.id)
            os.makedirs(b_dir, exist_ok=True)  # pi-lens-ignore: unchecked-throwing-call-python -- persistence boundary
            bot.updated_at = now_iso()
            self.metadata_store.upsert_bot(
                {
                    "bot_id": bot.id,
                    "owner_subject": bot.owner_id,
                    "issuer": bot.issuer,
                    "tenant_id": bot.tenant_id,
                    "visibility": bot.visibility,
                    "definition": bot.model_dump(),
                    "created_at": bot.created_at,
                    "updated_at": bot.updated_at,
                }
            )
            self._sync_bot_model_key(bot.id, bot.model_override)

    def delete_bot(self, bot_id: str) -> bool:
        existing = self.get_bot(bot_id)
        if existing and (existing.is_default or existing.readonly_definition):
            return False  # 保护默认/只读内置智能体
        with self._lock:
            b_dir = self._bot_dir(bot_id)
            deleted = self.metadata_store.delete_bot(bot_id)
            if deleted:
                self._sync_bot_model_key(bot_id, None)
            if deleted or os.path.exists(b_dir):
                try:
                    from ..extensions.store import ExtensionStore
                    ExtensionStore(self.metadata_store.path).delete_bot_bindings(bot_id)
                except Exception:
                    pass
                try:
                    from .durable_approvals import SqliteDurableApprovalStore

                    SqliteDurableApprovalStore(self.metadata_store.path).cancel_for_bot(
                        bot_id,
                        reason="bot_deleted",
                    )
                except Exception:
                    pass
            if os.path.exists(b_dir):
                shutil.rmtree(b_dir)  # pi-lens-ignore: unchecked-throwing-call-python -- persistence boundary
                try:
                    from .engine import agent_engine
                    agent_engine.clear_bot_sandboxes(bot_id)
                except Exception:
                    pass
                return True
            return deleted

    def generate_bot_profile(
        self,
        name: str,
        goal: str = "",
        service_scope: str | None = None,
    ) -> dict[str, Any]:
        from .bot_profile import generate_bot_profile

        return generate_bot_profile(self, name, goal, service_scope=service_scope)

    # -------------------------------------------------------------
    # 提示词自我增强 (Prompt Self-Enhancement)
    # -------------------------------------------------------------
    def add_learned_guideline(self, bot_id: str, instruction: str, reason: str = "") -> LearnedGuideline | None:
        bot = self.get_bot(bot_id)
        if not bot:
            return None
        if not self.can_edit_bot_definition(bot):
            raise PermissionError("无权修改该智能体的共享定义")
        instruction = str(instruction or "").strip()
        reason = str(reason or "").strip()
        if not instruction:
            raise ValueError("准则内容不能为空")
        if len(instruction) > MAX_GUIDELINE_INSTRUCTION_CHARS:
            raise ValueError(
                f"准则内容不能超过 {MAX_GUIDELINE_INSTRUCTION_CHARS} 个字符"
            )
        if len(reason) > MAX_GUIDELINE_REASON_CHARS:
            raise ValueError(
                f"强化原因不能超过 {MAX_GUIDELINE_REASON_CHARS} 个字符"
            )
        instruction_key = normalize_guideline_instruction(instruction)
        guideline = LearnedGuideline(
            id=f"g-{hashlib.sha256(instruction_key.encode('utf-8')).hexdigest()[:32]}",
            instruction=instruction,
            reason=reason,
        )
        try:
            inserted = self.metadata_store.insert_guideline(
                bot_id=bot_id,
                guideline=guideline.model_dump(),
                max_scope_items=MAX_GUIDELINES_PER_SCOPE,
                **self._guideline_scope(bot),
            )
        except MetadataQuotaExceeded as exc:
            raise ResourceQuotaExceeded(
                f"每个认证作用域最多保存 {MAX_GUIDELINES_PER_SCOPE} 条行为准则，请先清理不再适用的准则"
            ) from exc
        if inserted:
            return guideline
        refreshed = self.get_bot(bot_id)
        duplicate = next(
            (
                item
                for item in (refreshed.learned_guidelines if refreshed else [])
                if normalize_guideline_instruction(item.instruction) == instruction_key
            ),
            None,
        )
        if duplicate:
            return duplicate
        raise ValueError("行为准则保存失败，请重新读取后重试")

    def remove_learned_guideline(self, bot_id: str, guideline_id: str) -> bool:
        bot = self.get_bot(bot_id)
        if not bot:
            return False
        if not self.can_edit_bot_definition(bot):
            raise PermissionError("无权修改该智能体的共享定义")
        return self.metadata_store.delete_guideline(
            bot_id,
            guideline_id,
            **self._guideline_scope(bot),
        )

    def list_learned_guidelines(self, bot_id: str) -> list[LearnedGuideline]:
        bot = self.get_bot(bot_id)
        if not bot or not self.can_access_bot(bot):
            return []
        return list(bot.learned_guidelines)

    def replace_learned_guideline(
        self,
        bot_id: str,
        guideline_id: str,
        instruction: str,
        reason: str = "",
        *,
        expected_instruction: str | None = None,
    ) -> LearnedGuideline | None:
        bot = self.get_bot(bot_id)
        if not bot:
            return None
        if not self.can_edit_bot_definition(bot):
            raise PermissionError("无权修改该智能体的共享定义")
        instruction = str(instruction or "").strip()
        reason = str(reason or "").strip()
        if not instruction:
            raise ValueError("准则内容不能为空")
        if len(instruction) > MAX_GUIDELINE_INSTRUCTION_CHARS:
            raise ValueError(
                f"准则内容不能超过 {MAX_GUIDELINE_INSTRUCTION_CHARS} 个字符"
            )
        if len(reason) > MAX_GUIDELINE_REASON_CHARS:
            raise ValueError(
                f"强化原因不能超过 {MAX_GUIDELINE_REASON_CHARS} 个字符"
            )
        updated = self.metadata_store.update_guideline(
            bot_id,
            guideline_id,
            instruction,
            reason,
            expected_instruction=expected_instruction,
            **self._guideline_scope(bot),
        )
        if not updated:
            return None
        refreshed = self.get_bot(bot_id)
        return next(
            (
                item
                for item in (refreshed.learned_guidelines if refreshed else [])
                if item.id == guideline_id
            ),
            None,
        )

    # -------------------------------------------------------------
    # 长期事实记忆系统 (Memory System)
    # -------------------------------------------------------------
    def list_memories(self, bot_id: str) -> list[MemoryItem]:
        bot = self.get_bot(bot_id)
        if not bot:
            return []
        scope = self._metadata_scope(bot_id, bot=bot)
        rows = self.metadata_store.list_memories(bot_id, **scope)
        try:
            return [MemoryItem(**item) for item in rows]
        except Exception:
            return []

    def save_memory(self, bot_id: str, key: str, content: str) -> MemoryItem:
        with self._lock:
            bot = self.get_bot(bot_id)
            if not bot:
                raise ValueError("智能体不存在")
            key = str(key or "").strip()
            content = str(content or "").strip()
            if not key:
                raise ValueError("记忆键不能为空")
            if len(key) > MAX_MEMORY_KEY_CHARS:
                raise ValueError(f"记忆键不能超过 {MAX_MEMORY_KEY_CHARS} 个字符")
            if len(content) > MAX_MEMORY_CONTENT_CHARS:
                raise ValueError(
                    f"记忆内容不能超过 {MAX_MEMORY_CONTENT_CHARS} 个字符"
                )
            scope = self._metadata_scope(bot_id, bot=bot)
            now_str = now_iso()
            existing = next(
                (
                    item
                    for item in self.metadata_store.list_memories(bot_id, **scope)
                    if str(item.get("key")) == str(key)
                ),
                None,
            )
            target_item = MemoryItem(
                key=key,
                content=content,
                created_at=str(existing.get("created_at") if existing else now_str),
                updated_at=now_str,
            )
            try:
                self.metadata_store.upsert_memory(
                    bot_id=bot_id,
                    memory=target_item.model_dump(),
                    max_scope_items=MAX_MEMORIES_PER_SCOPE,
                    **scope,
                )
            except MetadataQuotaExceeded as exc:
                raise ResourceQuotaExceeded(
                    f"每个认证作用域最多保存 {MAX_MEMORIES_PER_SCOPE} 条长期记忆，请先删除不再使用的记忆"
                ) from exc
            return target_item

    def delete_memory(self, bot_id: str, key: str) -> bool:
        with self._lock:
            bot = self.get_bot(bot_id)
            if not bot:
                return False
            removed = self.metadata_store.delete_memory(
                bot_id,
                key,
                **self._metadata_scope(bot_id, bot=bot),
            )
            return removed

    # -------------------------------------------------------------
    # 技能自沉淀系统 (Self-Evolving Skills)
    # -------------------------------------------------------------
    def _script_skills_dir(self, bot_id: str) -> str:
        s_dir = os.path.join(self._runtime_dir(bot_id), "script_skills")
        os.makedirs(s_dir, mode=0o700, exist_ok=True)
        os.chmod(s_dir, 0o700)
        return s_dir

    def _script_skill_source_path(self, bot_id: str, metadata: dict[str, Any]) -> str:
        """Resolve an immutable source within this identity's skill directory."""
        directory = self._script_skills_dir(bot_id)
        expected = str(metadata.get("code_sha256") or "").lower()
        if not re.fullmatch(r"[0-9a-f]{64}", expected):
            raise ValueError("技能元数据缺少有效源码哈希")
        return os.path.join(directory, f"s_{expected}.py")

    @staticmethod
    def _write_script_skill_source(destination: str, code: bytes) -> None:
        """Publish complete, content-addressed bytes before committing SQL."""
        temporary = f"{destination}.{uuid.uuid4().hex}.tmp"
        try:
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as source:
                source.write(code)
                source.flush()
                os.fsync(source.fileno())
            try:
                os.link(temporary, destination)
                if os.name != "nt":
                    directory_fd = os.open(os.path.dirname(destination), os.O_RDONLY)
                    try:
                        os.fsync(directory_fd)
                    finally:
                        os.close(directory_fd)
            except FileExistsError:
                if os.path.islink(destination):
                    raise ValueError("技能源码不允许使用符号链接")
                with open(destination, "rb") as existing:
                    if existing.read(len(code) + 1) != code:
                        raise ValueError("技能源码完整性校验失败")
        finally:
            with suppress(OSError):
                os.remove(temporary)

    def _shared_blob_store(self):
        from core.blob_store import SharedBlobStore

        meta_path = getattr(getattr(self, "metadata_store", None), "path", None)
        return SharedBlobStore(meta_path if isinstance(meta_path, str) else None)

    def _script_skill_blob_uri(self, bot_id: str, digest: str) -> str:
        py_file = os.path.join(self._script_skills_dir(bot_id), f"s_{digest}.py")
        return "local://" + os.path.relpath(py_file, self.data_dir).replace(os.sep, "/")

    def _prune_script_skill_source(self, bot_id: str, digest: str) -> None:
        if not re.fullmatch(r"[0-9a-f]{64}", digest):
            return
        scope = self._metadata_scope(bot_id)
        if any(item.get("code_sha256") == digest for item in self.metadata_store.list_script_skills(bot_id, **scope)):
            return
        for current in self.metadata_store.list_script_skills(bot_id, **scope):
            if any(item.get("code_sha256") == digest for item in self.metadata_store.list_script_skill_versions(bot_id, current["name"], **scope)):
                return
        with suppress(OSError):
            os.remove(os.path.join(self._script_skills_dir(bot_id), f"s_{digest}.py"))
        blob_store = self._shared_blob_store()
        if blob_store.enabled:
            with suppress(Exception):
                blob_store.delete_blob(self._script_skill_blob_uri(bot_id, digest))

    def list_script_skills(self, bot_id: str) -> list[ScriptSkillItem]:
        bot = self.get_bot(bot_id)
        if not bot or not self.can_access_bot(bot):
            return []
        with self._history_storage_lock(bot_id):
            return self._list_script_skills_unlocked(bot_id, bot)

    def _list_script_skills_unlocked(self, bot_id: str, bot: BotConfig) -> list[ScriptSkillItem]:
        scope = self._metadata_scope(bot_id, bot=bot)
        rows = self.metadata_store.list_script_skills(bot_id, **scope)
        blob_store = self._shared_blob_store()
        result = []
        for meta in rows:
            try:
                py_file = self._script_skill_source_path(bot_id, meta)
                expected = str(meta.get("code_sha256") or "").strip().lower()
                if not os.path.lexists(py_file) and blob_store.enabled and expected:
                    blob_store.hydrate_to_path(
                        self._script_skill_blob_uri(bot_id, expected),
                        py_file,
                        expected_sha256=expected,
                    )
                code = ""
                if os.path.isfile(py_file) and not os.path.islink(py_file):
                    with open(py_file, "r", encoding="utf-8", newline="") as pf:
                        code = pf.read(64 * 1024 + 1)
                meta["code"] = code
                self._populate_skill_integrity(meta, code, py_file)
                if meta["integrity_status"] != "verified":
                    meta["code"] = ""
                result.append(ScriptSkillItem(**meta))
            except Exception:
                continue
        return result

    @staticmethod
    def _populate_skill_integrity(
        metadata: dict[str, Any],
        code: str,
        code_path: str,
    ) -> None:
        expected = str(metadata.get("code_sha256") or "").strip().lower()
        if not os.path.isfile(code_path) or os.path.islink(code_path):
            metadata["integrity_status"] = "missing"
            metadata["integrity_error"] = "技能源码文件不存在"
            return
        if not expected:
            metadata["integrity_status"] = "unknown"
            metadata["integrity_error"] = "技能元数据缺少源码哈希"
            return
        actual = hashlib.sha256(code.encode("utf-8")).hexdigest().lower()
        if actual != expected:
            metadata["integrity_status"] = "mismatch"
            metadata["integrity_error"] = "技能源码哈希不匹配"
            return
        metadata["integrity_status"] = "verified"
        metadata["integrity_error"] = None

    def get_script_skill(self, bot_id: str, name: str) -> ScriptSkillItem | None:
        bot = self.get_bot(bot_id)
        if not bot or not self.can_access_bot(bot):
            return None
        clean_name = re.sub(r"[^a-zA-Z0-9_]", "_", name)
        return next((skill for skill in self.list_script_skills(bot_id) if skill.name == clean_name), None)

    def save_script_skill(self, bot_id: str, name: str, description: str, code: str, input_schema: dict | None = None,
                   *, schema_format: str = "description-map", expected_revision: int | None = None) -> ScriptSkillItem:
        from core.extensions.contracts import validate_schema
        validate_schema(input_schema or {}, schema_format)
        with self._history_storage_lock(bot_id), self._lock:
            bot = self.get_bot(bot_id)
            if not bot:
                raise ValueError("智能体不存在")
            if not self.can_access_bot(bot):
                raise PermissionError("无权访问该智能体的技能")
            clean_name = re.sub(r"[^a-zA-Z0-9_]", "_", name)
            if not re.fullmatch(r"[a-zA-Z0-9_]{1,128}", clean_name):
                raise ValueError("技能名称长度必须为 1 到 128 个字符")
            code_bytes = code.encode("utf-8")
            if len(code_bytes) > 64 * 1024:
                raise ValueError("技能代码超过 64 KiB 限制")
            digest = hashlib.sha256(code_bytes).hexdigest()
            s_dir = self._script_skills_dir(bot_id)
            py_file = os.path.join(s_dir, f"s_{digest}.py")
            scope = self._metadata_scope(bot_id, bot=bot)
            previous = self.metadata_store.get_script_skill(bot_id, clean_name, **scope)
            if previous is None and len(self.metadata_store.list_script_skills(bot_id, **scope)) >= MAX_SKILLS_PER_SCOPE:
                raise ValueError(f"每个智能体的个人技能最多 {MAX_SKILLS_PER_SCOPE} 项，请先删除不再使用的技能")
            metadata = {"description": description, "input_schema": input_schema or {}}
            if len(json.dumps(metadata, ensure_ascii=False).encode("utf-8")) > MAX_SKILL_METADATA_BYTES:
                raise ValueError("技能描述和入参定义不能超过 32 KiB")

            skill = ScriptSkillItem(
                name=clean_name,
                description=description,
                code=code,
                input_schema=input_schema or {},
                created_at=now_iso(),
                integrity_status="verified",
                schema_format=schema_format,
                revision=int(previous.get("revision") or 1) + 1 if previous else 1,
                validation_status="not_run",
            )
            self._write_script_skill_source(py_file, code_bytes)
            try:
                revision = self.metadata_store.upsert_script_skill(
                    bot_id=bot_id,
                    skill={
                        "name": skill.name,
                        "description": skill.description,
                        "input_schema": skill.input_schema,
                        "created_at": skill.created_at,
                        "schema_format": skill.schema_format,
                        "revision": skill.revision,
                        "validation_status": skill.validation_status,
                    },
                    code_uri=f"local://{os.path.relpath(py_file, self.data_dir).replace(os.sep, '/')}",
                    code_sha256=digest,
                    expected_revision=expected_revision,
                    **scope,
                )
                skill.revision = revision
                blob_store = self._shared_blob_store()
                if blob_store.enabled:
                    blob_store.put_bytes(
                        self._script_skill_blob_uri(bot_id, digest),
                        code_bytes,
                        content_type="text/x-python",
                        sha256=digest,
                    )
            except Exception:
                with suppress(Exception):
                    self._prune_script_skill_source(bot_id, digest)
                raise
            # Historical versions retain their immutable source for rollback.
            return skill

    def list_script_skill_versions(self, bot_id: str, name: str) -> list[dict]:
        bot = self.get_bot(bot_id)
        if not bot or not self.can_access_bot(bot):
            raise PermissionError("无权访问该智能体的技能")
        clean_name = re.sub(r"[^a-zA-Z0-9_]", "_", name)
        with self._history_storage_lock(bot_id):
            self._list_script_skills_unlocked(bot_id, bot)
            return self.metadata_store.list_script_skill_versions(bot_id, clean_name, **self._metadata_scope(bot_id, bot=bot))

    def archive_script_skill_version(self, bot_id: str, name: str, revision: int) -> None:
        with self._history_storage_lock(bot_id), self._lock:
            bot = self.get_bot(bot_id)
            if not bot or not self.can_access_bot(bot):
                raise PermissionError("无权访问该智能体的技能")
            clean_name = re.sub(r"[^a-zA-Z0-9_]", "_", name)
            digest = self.metadata_store.archive_script_skill_version(
                bot_id, clean_name, revision, **self._metadata_scope(bot_id, bot=bot),
            )
            if digest:
                self._prune_script_skill_source(bot_id, digest)

    def rollback_script_skill(self, bot_id: str, name: str, revision: int, expected_revision: int) -> ScriptSkillItem:
        # Deletion prunes immutable source files under this same cross-process
        # lock. Keep the version lookup, source read and CAS save together.
        with self._history_storage_lock(bot_id), self._lock:
            version = next((item for item in self.list_script_skill_versions(bot_id, name) if item["revision"] == revision), None)
            if version is None:
                raise ValueError("技能历史版本不存在")
            try:
                path = self._script_skill_source_path(bot_id, version)
                expected = str(version.get("code_sha256") or "").strip().lower()
                blob_store = self._shared_blob_store()
                if not os.path.lexists(path) and blob_store.enabled and expected:
                    blob_store.hydrate_to_path(
                        self._script_skill_blob_uri(bot_id, expected),
                        path,
                        expected_sha256=expected,
                    )
                if os.path.islink(path):
                    raise ValueError("技能源码不能是链接")
                with open(path, "r", encoding="utf-8", newline="") as source:
                    code = source.read(64 * 1024 + 1)
            except (OSError, UnicodeError):
                raise ValueError("历史技能源码无法读取，请恢复源码后重试") from None
            if hashlib.sha256(code.encode()).hexdigest() != version["code_sha256"]:
                raise ValueError("历史源码完整性检查失败")
            from .tools import _validate_skill_ast
            _validate_skill_ast(code)
            return self.save_script_skill(bot_id, name, version.get("description", ""), code, version.get("input_schema", {}),
                                   schema_format=version.get("schema_format", "description-map"), expected_revision=expected_revision)

    def delete_script_skill(
        self,
        bot_id: str,
        name: str,
        *,
        expected_revision: int | None = None,
    ) -> bool:
        with self._history_storage_lock(bot_id), self._lock:
            bot = self.get_bot(bot_id)
            if not bot or not self.can_access_bot(bot):
                return False
            s_dir = self._script_skills_dir(bot_id)
            clean_name = re.sub(r"[^a-zA-Z0-9_]", "_", name)
            existing = self.get_script_skill(bot_id, clean_name)
            if existing is None:
                return False
            if (
                expected_revision is not None
                and existing.revision != expected_revision
            ):
                from core.extensions.store import ExtensionConflict

                raise ExtensionConflict("技能已变更，请重新读取后删除")
            scope = self._metadata_scope(bot_id, bot=bot)
            metadata = self.metadata_store.get_script_skill(bot_id, clean_name, **scope)
            versions = self.metadata_store.list_script_skill_versions(bot_id, clean_name, **scope)
            removed = self.metadata_store.delete_script_skill(
                bot_id,
                clean_name,
                **scope,
            )
            if removed and metadata:
                self._prune_script_skill_source(bot_id, str(metadata.get("code_sha256") or ""))
                for version in versions:
                    self._prune_script_skill_source(bot_id, str(version.get("code_sha256") or ""))
            return removed

    # -------------------------------------------------------------
    # 会话历史与文件关联持久化
    # -------------------------------------------------------------
    def get_history(self, bot_id: str, limit: int = 50, before_id: str | None = None, user_id: str | None = None) -> list[dict[str, Any]]:
        """获取指定数量的历史消息（支持 before_id 向前翻页）"""
        return self.get_history_paged(bot_id, limit=limit, before_id=before_id, user_id=user_id)["history"]

    def get_history_paged(self, bot_id: str, limit: int = 50, before_id: str | None = None, user_id: str | None = None) -> dict[str, Any]:
        """分页获取会话历史，返回 history, total 以及 has_more 状态供前端无限滚动"""
        with self._history_storage_lock(bot_id, user_id):
            with self._lock:
                scope = self._metadata_scope(bot_id, user_id=user_id)
                stored = self.metadata_store.read_conversation(
                    bot_id=bot_id,
                    limit=limit,
                    before_id=before_id,
                    **scope,
                )
                if stored.get("storage_exists"):
                    return stored
                return {"history": [], "total": 0, "has_more": False}

    def append_history(self, bot_id: str, role: str, content: str, metadata: dict | None = None, user_id: str | None = None):
        with self._history_storage_lock(bot_id, user_id):
            with self._lock:
                scope = self._metadata_scope(bot_id, user_id=user_id)
                msg = {
                    "id": f"msg-{int(time.time() * 1000)}-{uuid.uuid4().hex[:6]}",
                    "role": role,
                    "content": _truncate_history_text(content),
                    "metadata": _bound_history_metadata(metadata),
                    "timestamp": now_iso()
                }
                self.metadata_store.append_message(
                    bot_id=bot_id,
                    message=msg,
                    **scope,
                )

    def history_clear_epoch(self, bot_id: str, user_id: str | None = None) -> int:
        runtime_dir = self._runtime_dir(bot_id, user_id)
        with self._lock:
            return int(self._history_clear_epochs.get(runtime_dir, 0))

    def clear_history(self, bot_id: str, delete_files: bool = True, user_id: str | None = None):
        with self._history_storage_lock(bot_id, user_id):
            with self._lock:
                runtime_dir = self._runtime_dir(bot_id, user_id)
                self._history_clear_epochs[runtime_dir] = self._history_clear_epochs.get(runtime_dir, 0) + 1
                scope = self._metadata_scope(bot_id, user_id=user_id)
                self.metadata_store.clear_conversation(
                    bot_id=bot_id,
                    **scope,
                )
            try:
                from .engine import agent_engine
                agent_engine.clear_sandbox(bot_id, user_id)
            except Exception:
                pass
            try:
                from .memory import memory_manager
                memory_manager.clear_session_memory(
                    bot_id,
                    self._runtime_dir(bot_id, user_id),
                    manager=self,
                )
            except Exception:
                pass
            try:
                from .durable_approvals import SqliteDurableApprovalStore

                SqliteDurableApprovalStore(self.metadata_store.path).cancel_for_bot(
                    bot_id,
                    owner_subject=str(
                        user_id if user_id is not None else runtime_user_id.get() or "local"
                    ),
                    issuer=scope["issuer"],
                    tenant_id=scope["tenant_id"],
                    reason="history_cleared",
                )
            except Exception:
                pass
            if delete_files:
                uploads_dir = self._uploads_dir(bot_id, user_id)
                if os.path.exists(uploads_dir):
                    for fn in os.listdir(uploads_dir):  # pi-lens-ignore: unchecked-throwing-call-python -- persistence boundary
                        try:
                            fp = os.path.join(uploads_dir, fn)
                            if os.path.isfile(fp):
                                os.remove(fp)
                        except Exception:
                            pass
                self.metadata_store.delete_files_for_scope(
                    bot_id,
                    **scope,
                )

    @staticmethod
    def _collect_referenced_filenames(history: list[dict[str, Any]]) -> set[str]:
        """Collect file names referenced by attachments and rendered download links."""
        referenced_filenames: set[str] = set()
        markdown_file_pattern = re.compile(
            r"/api/agent/(?:bots/[^/\s?#]+/)?files/([^/?#)\s]+)"
        )

        def add_markdown_file_references(value: Any) -> None:
            if not isinstance(value, str):
                return
            for match in markdown_file_pattern.finditer(value):
                try:
                    decoded_name = unquote(match.group(1))
                except Exception:
                    continue
                safe_name = os.path.basename(decoded_name)
                if safe_name and safe_name not in {".", ".."}:
                    referenced_filenames.add(safe_name)

        for msg in history:
            if not isinstance(msg, dict):
                continue
            add_markdown_file_references(msg.get("content", ""))
            meta = msg.get("metadata", {}) or {}
            if not isinstance(meta, dict):
                continue
            for att in meta.get("attachments", []) or []:
                if not isinstance(att, dict):
                    continue
                saved_name = att.get("saved_name")
                if saved_name:
                    referenced_filenames.add(os.path.basename(str(saved_name)))
                path = att.get("path", "")
                if path:
                    referenced_filenames.add(os.path.basename(str(path)))
                name = att.get("name")
                if name:
                    referenced_filenames.add(os.path.basename(str(name)))
                add_markdown_file_references(att.get("url"))
                add_markdown_file_references(att.get("download_url"))
        return referenced_filenames

    def cleanup_unreferenced_files(self, bot_id: str, user_id: str | None = None) -> int:
        """清理 uploads 目录下未在当前 history 中引用的孤儿文件。

        Markdown answers commonly contain generated-file download links while
        the corresponding attachment metadata is only present on an earlier
        execution step.  Keep those links alive, and give newly-created files
        a 24-hour grace period so cleanup cannot race an in-flight response or
        a client that has not persisted its history yet.
        """
        with self._history_storage_lock(bot_id, user_id):
            with self._lock:
                uploads_dir = self._uploads_dir(bot_id, user_id)
                bot = self.get_bot(bot_id)
                file_scope = self._metadata_scope(
                    bot_id,
                    user_id=user_id,
                    bot=bot,
                )
                if not os.path.exists(uploads_dir):
                    return 0

            referenced_filenames: set[str] = set()
            try:
                history = self.get_history(bot_id, limit=5000, user_id=user_id)
                referenced_filenames = self._collect_referenced_filenames(history)
            except Exception:
                pass

            deleted_count = 0
            recent_cutoff = time.time() - 24 * 60 * 60
            for fn in os.listdir(uploads_dir):  # pi-lens-ignore: unchecked-throwing-call-python -- persistence boundary
                is_ref = fn in referenced_filenames or any(fn.endswith(f"_{ref}") for ref in referenced_filenames)
                if not is_ref:
                    file_full_path = os.path.join(uploads_dir, fn)
                    try:
                        # New files get a grace period.  This also covers
                        # generated files whose history entry is appended
                        # only after the streaming response completes.
                        if os.path.isfile(file_full_path) and os.path.getmtime(file_full_path) >= recent_cutoff:
                            continue
                        if os.path.isfile(file_full_path):
                            os.remove(file_full_path)
                            self.metadata_store.delete_file(
                                bot_id,
                                fn,
                                **file_scope,
                            )
                            deleted_count += 1
                    except Exception:
                        pass
            return deleted_count

    # -------------------------------------------------------------
    # 智能体审计、统计与性能分析
    # -------------------------------------------------------------
    def record_run_stats(self, bot_id: str, metrics: dict[str, Any]):
        """记录单次对话运行产生的消耗与耗时，持久化累计指标"""
        self.metadata_store.increment_bot_stats(bot_id, metrics)

    # -------------------------------------------------------------
    # 消息回溯、重新生成与历史截断
    # -------------------------------------------------------------
    def get_last_user_message(self, bot_id: str, user_id: str | None = None) -> dict[str, Any] | None:
        """查找当前活跃话题内最近一条用户输入消息（遇到话题分割线即停止回溯）。"""
        from .memory import is_topic_boundary

        history = self.get_history(bot_id, limit=50, user_id=user_id)
        for msg in reversed(history):
            if is_topic_boundary(msg):
                break
            if msg.get("role") == "user":
                return msg
        return None

    def start_new_topic(
        self,
        bot_id: str,
        *,
        reason: str = "manual",
        user_id: str | None = None,
    ) -> dict[str, Any]:
        """在同一对话流中插入话题边界并隔离工作窗口与沙箱运行时状态。"""
        clean_reason = "idle_timeout" if reason == "idle_timeout" else "manual"
        topic_id = f"topic-{uuid.uuid4().hex[:10]}"
        label = (
            "距离上次对话已超时，已自动开启新话题"
            if clean_reason == "idle_timeout"
            else "已开启新话题"
        )
        marker = {
            "id": f"topic-{int(time.time() * 1000)}-{uuid.uuid4().hex[:6]}",
            "role": "system",
            "content": label,
            "metadata": {
                "kind": "topic_boundary",
                "reason": clean_reason,
                "topic_id": topic_id,
            },
            "timestamp": now_iso(),
        }
        with self._history_storage_lock(bot_id, user_id):
            with self._lock:
                runtime_dir = self._runtime_dir(bot_id, user_id)
                self._history_clear_epochs[runtime_dir] = self._history_clear_epochs.get(runtime_dir, 0) + 1
                scope = self._metadata_scope(bot_id, user_id=user_id)
                self.metadata_store.append_message(
                    bot_id=bot_id,
                    message=marker,
                    **scope,
                )
            try:
                from .engine import agent_engine

                agent_engine.clear_sandbox(bot_id, user_id)
            except Exception:
                pass
            try:
                from .memory import memory_manager

                memory_manager.clear_session_memory(
                    bot_id,
                    self._runtime_dir(bot_id, user_id),
                    manager=self,
                )
            except Exception:
                pass
            if clean_reason == "manual":
                try:
                    from .durable_approvals import SqliteDurableApprovalStore

                    SqliteDurableApprovalStore(self.metadata_store.path).cancel_for_bot(
                        bot_id,
                        owner_subject=str(
                            user_id if user_id is not None else runtime_user_id.get() or "local"
                        ),
                        issuer=scope["issuer"],
                        tenant_id=scope["tenant_id"],
                        reason="topic_changed",
                    )
                except Exception:
                    pass
        return marker

    def pop_last_assistant_message(self, bot_id: str, user_id: str | None = None) -> dict[str, Any] | None:
        """移除最后一条助手消息（用于触发重新生成）"""
        with self._history_storage_lock(bot_id, user_id):
            with self._lock:
                scope = self._metadata_scope(bot_id, user_id=user_id)
                return self.metadata_store.pop_last_assistant(
                    bot_id=bot_id,
                    **scope,
                )

    def truncate_history(self, bot_id: str, keep_up_to_message_id: str, user_id: str | None = None) -> bool:
        """截断历史记录至指定消息 ID（保留该消息及之前的内容，丢弃后续内容）"""
        with self._history_storage_lock(bot_id, user_id):
            with self._lock:
                runtime_dir = self._runtime_dir(bot_id, user_id)
                self._history_clear_epochs[runtime_dir] = self._history_clear_epochs.get(runtime_dir, 0) + 1
                scope = self._metadata_scope(bot_id, user_id=user_id)
                truncated = self.metadata_store.truncate_conversation(
                    bot_id=bot_id,
                    message_id=keep_up_to_message_id,
                    **scope,
                )
            if truncated:
                try:
                    from .memory import memory_manager

                    memory_manager.clear_session_memory(
                        bot_id,
                        self._runtime_dir(bot_id, user_id),
                        manager=self,
                    )
                except Exception:
                    pass
            return truncated

    # -------------------------------------------------------------
    # 产出物与文件管理中心 (Artifact / File Hub)
    # -------------------------------------------------------------
    def register_bot_file(
        self,
        bot_id: str,
        *,
        file_id: str,
        original_name: str,
        stored_name: str,
        content_type: str | None,
        size_bytes: int,
        sha256: str | None,
        user_id: str | None = None,
    ) -> None:
        bot = self.get_bot(bot_id)
        if not bot:
            raise ValueError("智能体不存在")
        scope = self._metadata_scope(bot_id, user_id=user_id, bot=bot)
        local_path = os.path.join(self._uploads_dir(bot_id, user_id), stored_name)
        blob_uri = "local://" + os.path.relpath(
            local_path, self.data_dir
        ).replace(os.sep, "/")
        self.metadata_store.upsert_file(
            {
                "file_id": file_id,
                "bot_id": bot_id,
                "blob_uri": blob_uri,
                "original_name": original_name,
                "stored_name": stored_name,
                "content_type": content_type,
                "size_bytes": int(size_bytes),
                "sha256": sha256,
                **scope,
            }
        )
        blob_store = self._shared_blob_store()
        if blob_store.enabled:
            with suppress(Exception):
                blob_store.put_file(
                    blob_uri,
                    local_path,
                    content_type=content_type or "",
                    sha256=sha256 or "",
                )

    def list_bot_files(self, bot_id: str, user_id: str | None = None) -> list[dict[str, Any]]:
        """查询指定智能体所有的上传与产出文件，带有大小、时间与引用状态"""
        with self._history_storage_lock(bot_id, user_id), self._lock:
            bot_dir = self._runtime_dir(bot_id, user_id)
            uploads_dir = os.path.join(bot_dir, "uploads")
            os.makedirs(uploads_dir, exist_ok=True)  # pi-lens-ignore: unchecked-throwing-call-python -- persistence boundary

            # 获取所有在 history 中被引用的文件名，包括正文下载链接
            referenced_filenames: set[str] = set()
            try:
                history = self.get_history(bot_id, limit=5000, user_id=user_id)
                referenced_filenames = self._collect_referenced_filenames(history)
            except Exception:
                pass

            file_list = []
            bot = self.get_bot(bot_id)
            scope = self._metadata_scope(bot_id, user_id=user_id, bot=bot)
            metadata_rows = self.metadata_store.list_files(bot_id, **scope)
            blob_store = self._shared_blob_store()
            candidates = [
                    (
                        str(row["stored_name"]),
                        str(row["original_name"] or row["stored_name"]),
                        int(row["size_bytes"] or 0),
                        str(row["created_at"]),
                        str(row.get("blob_uri") or ""),
                        str(row.get("sha256") or ""),
                    )
                    for row in metadata_rows
                ]

            for fn, original_name, recorded_size, recorded_created, blob_uri, expected_sha in candidates:
                fp = os.path.join(uploads_dir, fn)
                if not os.path.lexists(fp) and blob_store.enabled and blob_uri:
                    blob_store.hydrate_to_path(blob_uri, fp, expected_sha256=expected_sha)
                if os.path.islink(fp) or not os.path.isfile(fp):
                    continue
                try:
                    stat = os.stat(fp)
                    size = stat.st_size or recorded_size
                    created_iso = recorded_created or datetime.fromtimestamp(stat.st_mtime, tz=UTC).isoformat()
                    cat, ftype = get_file_category_and_type(fn)
                    is_ref = fn in referenced_filenames or any(fn.endswith(f"_{ref}") for ref in referenced_filenames)

                    file_list.append({
                        "name": fn,
                        "original_name": original_name,
                        "size": size,
                        "size_formatted": format_file_size(size),
                        "category": cat,
                        "type": ftype,
                        "url": f"/api/agent/bots/{bot_id}/files/{quote(fn, safe='')}",
                        "created_at": created_iso,
                        "is_referenced": is_ref
                    })
                except Exception:
                    continue

            # 按时间倒序（最新排在最前）
            file_list.sort(key=lambda x: x["created_at"], reverse=True)
            return file_list

    def delete_bot_file(self, bot_id: str, filename: str, user_id: str | None = None) -> bool:
        """物理删除智能体专属目录下的单个文件"""
        with self._lock:
            bot_dir = self._runtime_dir(bot_id, user_id)
            safe_name = os.path.basename(filename)
            uploads_dir = os.path.join(bot_dir, "uploads")
            bot = self.get_bot(bot_id)
            scope = self._metadata_scope(bot_id, user_id=user_id, bot=bot)
            stored_record = self.metadata_store.find_file(
                bot_id,
                safe_name,
                **scope,
            )
            if stored_record:
                target_name = os.path.basename(str(stored_record["stored_name"]))
                target = os.path.join(uploads_dir, target_name)
                if os.path.isfile(target):
                    try:
                        os.remove(target)
                    except OSError:
                        return False
                elif os.path.lexists(target):
                    return False
                # Missing disk content is already deleted; finish the scoped
                # metadata deletion so it no longer consumes file quota.
                blob_store = self._shared_blob_store()
                if blob_store.enabled and stored_record.get("blob_uri"):
                    with suppress(Exception):
                        blob_store.delete_blob(str(stored_record["blob_uri"]))
                return self.metadata_store.delete_file(bot_id, target_name, **scope)
            return False

    # -------------------------------------------------------------
    # 多智能体协同链路与拓扑记录 (Multi-Agent Orchestration & Topology)
    # -------------------------------------------------------------
    def record_orchestration(self, record: dict[str, Any]):
        """记录一条多智能体协同调用事件到 SQLite。"""
        with self._lock:
            owner_subject = str(
                record.get("owner_id")
                or runtime_user_id.get()
                or ""
            )
            normalized_record = dict(record)
            if owner_subject and not normalized_record.get("owner_id"):
                normalized_record["owner_id"] = owner_subject
            active_scope = runtime_auth_scope.get()
            self.orchestration_store.append(
                normalized_record,
                issuer=active_scope.issuer,
                tenant_id=active_scope.tenant_id,
                owner_subject=owner_subject,
            )

    def get_orchestrations(self, limit: int = 50, user_id: str | None = None, is_admin: bool = False) -> list[dict[str, Any]]:
        """获取最近的多智能体协同流水；非管理员仅返回自己的事件。"""
        with self._lock:
            active_scope = runtime_auth_scope.get()
            return self.orchestration_store.list_recent(
                issuer=active_scope.issuer,
                tenant_id=active_scope.tenant_id,
                owner_subject=user_id,
                is_admin=is_admin,
                limit=limit,
            )

    def get_orchestration_topology(self) -> dict[str, Any]:
        """
        计算全局多智能体协同网络拓扑结构：
        - nodes: 所有注册的智能体节点
        - links: 智能体之间的协同调用拓扑边（频次、最后调用时间、最近任务摘要）
        - recent_events: 最近协同流水
        """
        # list_bots() acquires per-bot history storage locks; fetch snapshots
        # before combining them so self._lock -> _history_storage_lock cannot
        # invert append_history()'s _history_storage_lock -> self._lock order.
        bots = self.list_bots()
        events = self.get_orchestrations(limit=200, is_admin=True)
        nodes = [
            {
                "id": b["id"],
                "name": b.get("name", ""),
                "avatar": b.get("avatar", "🤖"),
                "description": b.get("description", ""),
                "script_skills_count": b.get("script_skills_count", 0),
                "runs_count": b.get("stats", {}).get("total_runs", 0) if b.get("stats") else 0,
                "is_default": bool(b.get("is_default")),
            }
            for b in bots
        ]
        bot_map = {n["id"]: n for n in nodes}

        # 聚合调用关系
        edge_map: dict[str, dict[str, Any]] = {}

        for ev in events:
            c_id = ev.get("caller_bot_id")
            t_id = ev.get("target_bot_id")
            if not c_id or not t_id or c_id == t_id:
                continue
            edge_key = f"{c_id}->{t_id}"
            if edge_key not in edge_map:
                edge_map[edge_key] = {
                    "source": c_id,
                    "target": t_id,
                    "source_name": ev.get("caller_bot_name") or bot_map.get(c_id, {}).get("name", c_id),
                    "target_name": ev.get("target_bot_name") or bot_map.get(t_id, {}).get("name", t_id),
                    "calls_count": 0,
                    "last_task": ev.get("task", ""),
                    "last_status": ev.get("status", "success"),
                    "last_timestamp": ev.get("timestamp", ""),
                    "elapsed_seconds": ev.get("elapsed_seconds", 0)
                }
            edge_map[edge_key]["calls_count"] += 1
            if not edge_map[edge_key]["last_task"]:
                edge_map[edge_key]["last_task"] = ev.get("task", "")

        # 确保即使尚无历史调用，若有默认中枢智能体和其他专业 bot，也展示拓扑待命边
        default_bot = next((b for b in bots if b.get("is_default")), None)
        if default_bot:
            default_id = default_bot["id"]
            for b in bots:
                if b["id"] != default_id:
                    key = f"{default_id}->{b['id']}"
                    if key not in edge_map:
                        edge_map[key] = {
                            "source": default_id,
                            "target": b["id"],
                            "source_name": default_bot.get("name", "全能助手"),
                            "target_name": b.get("name", ""),
                            "calls_count": 0,
                            "last_task": "协同就绪待命",
                            "last_status": "ready",
                            "last_timestamp": "",
                            "elapsed_seconds": 0
                        }

        return {
            "nodes": nodes,
            "links": list(edge_map.values()),
            "recent_events": events[:20]
        }



class _ProcessBotManager:
    """Process-wide manager opened on first use instead of at import time.

    Importing routes, tools or tests must not create or migrate the default
    database; storage errors surface at startup or on the first request.
    Callers that replace the module attribute keep working unchanged.
    """

    __slots__ = ("_instance", "_lock")

    def __init__(self):
        object.__setattr__(self, "_instance", None)
        object.__setattr__(self, "_lock", threading.RLock())

    def _resolve(self) -> BotManager:
        instance = self._instance
        if instance is None:
            with self._lock:
                instance = self._instance
                if instance is None:
                    instance = BotManager()
                    object.__setattr__(self, "_instance", instance)
        return instance

    def __getattr__(self, name: str) -> Any:
        return getattr(self._resolve(), name)

    def __setattr__(self, name: str, value: Any) -> None:
        setattr(self._resolve(), name, value)

    def __delattr__(self, name: str) -> None:
        delattr(self._resolve(), name)


bot_manager = cast(BotManager, _ProcessBotManager())
