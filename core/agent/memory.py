"""
智能体四层分级记忆与无限上下文管理器 (Hierarchical Infinite Memory Manager)
- Layer 1: Working Memory (即时高保真工作记忆，以原生 user/assistant 消息对流式传入模型)
- Layer 2: Running Session Summary (话题级结构化语义压缩，支持后台大模型异步提炼与确定性降级)
- Layer 3: Long-term Episodic & Entity Memory (长期事实 + 准则 + 技能库，超过静态阈值转为按需语义召回)
- Layer 4: Execution Runtime Memory (Python 沙箱活跃变量 LRU 收口与精炼注入)
"""

import contextvars
import logging
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Collection, cast

from core.namespace import CANONICAL_DATABASE_FILENAME
from core.persistence import SqliteBotMetadataStore

from .constants import (
    DEFAULT_MESSAGE_CONTENT_MAX_CHARS,
    DEFAULT_SANDBOX_INSPECT_MAX_CHARS,
    DEFAULT_SANDBOX_MAX_VARS,
    DEFAULT_WORKING_MEMORY_CHAR_BUDGET,
    DEFAULT_WORKING_MEMORY_TURNS,
)
from .memory_compactor import (
    close_owned_model_client,
    compact_deterministic,
    compact_with_llm,
    compaction_scheduler,
    render_compacted_summary,
)

logger = logging.getLogger(__name__)

TOPIC_BOUNDARY_KIND = "topic_boundary"


def is_topic_boundary(msg: Mapping[str, Any]) -> bool:
    """Return True when a history record marks the start of an isolated topic segment."""
    if not isinstance(msg, Mapping):
        return False
    meta = msg.get("metadata")
    if isinstance(meta, Mapping) and meta.get("kind") == TOPIC_BOUNDARY_KIND:
        return True
    return str(msg.get("role") or "") == "system" and str(meta.get("kind") if isinstance(meta, Mapping) else "") == TOPIC_BOUNDARY_KIND


def split_active_topic(
    all_history: list[dict[str, Any]],
) -> tuple[str | None, list[dict[str, Any]], bool]:
    """Return ``(active_topic_id, active_dialogue_messages, has_boundary)`` after the latest topic boundary."""
    if not all_history:
        return None, [], False
    last_boundary_idx = -1
    topic_id: str | None = None
    for idx, msg in enumerate(all_history):
        if is_topic_boundary(msg):
            last_boundary_idx = idx
            meta = msg.get("metadata") if isinstance(msg, Mapping) else {}
            raw_tid = meta.get("topic_id") if isinstance(meta, Mapping) else None
            topic_id = str(raw_tid) if raw_tid else str(msg.get("id") or f"topic-{idx}")

    slice_after = all_history[last_boundary_idx + 1 :] if last_boundary_idx >= 0 else all_history
    dialogue = [m for m in slice_after if str(m.get("role") or "") in {"user", "assistant"}]
    return topic_id, dialogue, last_boundary_idx >= 0


def _parse_message_timestamp(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def should_auto_cutover_topic(
    all_history: list[dict[str, Any]],
    idle_timeout_minutes: int,
    *,
    now: datetime | None = None,
) -> bool:
    """Return True when the active topic has messages and has been idle past the timeout."""
    if idle_timeout_minutes <= 0 or not all_history:
        return False
    _, active_dialogue, _ = split_active_topic(all_history)
    if not active_dialogue:
        return False
    latest_ts: datetime | None = None
    for msg in reversed(active_dialogue):
        parsed = _parse_message_timestamp(msg.get("timestamp"))
        if parsed is not None:
            latest_ts = parsed
            break
    if latest_ts is None:
        return False
    current = (now.astimezone(timezone.utc) if (now and now.tzinfo) else (now.replace(tzinfo=timezone.utc) if now else datetime.now(timezone.utc)))
    elapsed_seconds = (current - latest_ts).total_seconds()
    return elapsed_seconds >= idle_timeout_minutes * 60


@dataclass
class HierarchicalContext:
    """分级记忆装配完毕后的上下文对象"""

    task_prompt: str
    working_memory_turns: int
    compacted_history_count: int
    running_summary: str
    entities_catalog: dict[str, list[str]]
    runtime_variables: dict[str, str]
    working_memory_chars: int = 0
    working_messages: list[dict[str, str]] = field(default_factory=list)
    background_summary: str = ""
    active_topic_id: str | None = None
    compaction_mode: str = "none"


class HierarchicalMemoryManager:
    """四层分级记忆与无限上下文管理器"""

    # -------------------------------------------------------------
    # Layer 4: Execution Runtime Memory (沙箱运行时内存与变量空间)
    # -------------------------------------------------------------
    def inspect_sandbox_variables(
        self,
        saved_state: dict[str, Any],
        *,
        reserved_names: Collection[str] | None = None,
    ) -> tuple[str, dict[str, str]]:
        """提取当前话题沙箱中活跃变量的轻量摘要（有数量与字符预算上限）。"""
        if not saved_state:
            return "", {}

        from .capabilities import RESERVED_NAMES

        excluded_names = set(reserved_names) if reserved_names is not None else set(RESERVED_NAMES)

        var_summaries: dict[str, str] = {}
        lines: list[str] = []
        used_chars = 0
        omitted = 0

        for name, val in saved_state.items():
            if name.startswith("_") or name in excluded_names:
                continue
            if callable(val) and not hasattr(val, "__code__"):
                continue

            try:
                value = cast(Any, val)
                if hasattr(value, "shape") and hasattr(value, "columns"):
                    shape_str = f"{value.shape[0]} 行 x {value.shape[1]} 列"
                    cols = list(value.columns)[:5]
                    cols_str = f", 列: {cols}{'...' if len(value.columns) > 5 else ''}"
                    desc = f"pandas.DataFrame ({shape_str}{cols_str})"
                elif isinstance(val, list):
                    l_len = len(val)
                    if l_len > 0 and isinstance(val[0], dict):
                        keys = list(val[0].keys())[:4]
                        sample = f", 字典元素键: {keys}"
                    elif l_len > 0 and isinstance(val[0], (str, int, float)):
                        sample = f", 样例: {val[:3]}"
                    else:
                        sample = ""
                    desc = f"list (长度 {l_len}{sample})"
                elif isinstance(val, dict):
                    d_len = len(val)
                    keys = list(val.keys())[:5]
                    desc = f"dict (包含 {d_len} 个键: {keys}{'...' if len(val) > 5 else ''})"
                elif isinstance(val, (int, float, bool)):
                    desc = f"{type(val).__name__} = {val}"
                elif isinstance(val, str):
                    desc = f"str (长度 {len(val)}, 预览: '{val[:30]}...')" if len(val) > 30 else f"str = '{val}'"
                else:
                    desc = f"{type(val).__name__}"

                line = f"- `{name}`: {desc}"
                if len(lines) >= DEFAULT_SANDBOX_MAX_VARS or (used_chars + len(line) > DEFAULT_SANDBOX_INSPECT_MAX_CHARS and lines):
                    omitted += 1
                    continue
                var_summaries[name] = desc
                lines.append(line)
                used_chars += len(line) + 1
            except Exception as e:
                logger.debug("Failed to describe variable %s: %s", name, str(e))

        if not lines:
            return "", {}

        if omitted:
            lines.append(
                f"- *(另有 {omitted} 个较早活跃变量未全量展开；沙箱禁用 globals()/dir()，请优先复用上方已列变量或重新拉取)*"
            )

        prompt_block = (
            "## ⚡ Python 沙箱常驻运行时变量 (Layer 4: Execution Runtime Memory)\n"
            "当前 Python 沙箱命名空间中已常驻以下前序计算生成的活跃变量，你编写的脚本可**直接读取与复用**，无需重新调用接口全量拉取：\n"
            + "\n".join(lines) + "\n"
        )
        return prompt_block, var_summaries

    # -------------------------------------------------------------
    # Layer 3: Long-term Episodic & Entity Memory (实体提取与目录构建)
    # -------------------------------------------------------------
    def extract_entities_from_messages(self, messages: list[dict[str, Any]]) -> dict[str, set[str]]:
        """从消息流中智能捕获关联的群组 ID、账号和常用接口标识"""
        group_ids: set[str] = set()
        apis: set[str] = set()

        group_regex = re.compile(r"(?:@TGS#\w+|LIVE_\w+|[A-Za-z][A-Za-z0-9_\-]*:\d+)")
        api_regex = re.compile(
            r"(?:[a-zA-Z0-9_]+_open_http_svc/[a-zA-Z0-9_]+"
            r"|[a-zA-Z0-9_]+_svc/[a-zA-Z0-9_]+"
            r"|v4/[a-zA-Z0-9_]+/[a-zA-Z0-9_]+"
            r"|\blive_[A-Z][A-Za-z0-9]{3,}"
            r"|\b(?:Describe|Create|Delete|Modify|Drop|Forbid|Resume|Stop|Start|Cancel|Add|Update|Bind|Unbind|Query|Get|Set|List|Enable|Disable)[A-Z][A-Za-z0-9]{3,}\b)"
        )

        for msg in messages:
            txt = msg.get("content", "") or ""
            meta = msg.get("metadata", {}) or {}

            for g in group_regex.findall(txt):
                group_ids.add(g)
            for a in api_regex.findall(txt):
                apis.add(a)

            for code in meta.get("code_blocks", []):
                c_txt = code.get("code", "") if isinstance(code, dict) else str(code)
                for g in group_regex.findall(c_txt):
                    group_ids.add(g)
                for a in api_regex.findall(c_txt):
                    apis.add(a)

            for tc in meta.get("tool_calls", []):
                if isinstance(tc, dict):
                    args_str = str(tc.get("args") or tc.get("arguments") or "")
                    for g in group_regex.findall(args_str):
                        group_ids.add(g)
                    for a in api_regex.findall(args_str):
                        apis.add(a)

        return {
            "groups": group_ids,
            "apis": apis,
            "accounts": set(),
        }

    # -------------------------------------------------------------
    # Layer 2: Running Session Summary (结构化递进压缩)
    # -------------------------------------------------------------
    @staticmethod
    def _metadata_store(
        bot_dir: str,
        manager: Any | None = None,
    ) -> SqliteBotMetadataStore:
        if manager is not None and hasattr(manager, "metadata_store"):
            return manager.metadata_store
        parent = Path(bot_dir).parent
        return SqliteBotMetadataStore(str(parent / CANONICAL_DATABASE_FILENAME))

    @staticmethod
    def _metadata_scope(
        bot_id: str,
        manager: Any | None = None,
        scope_override: Mapping[str, str] | None = None,
    ) -> dict[str, str]:
        if scope_override is not None:
            return {
                "issuer": str(scope_override.get("issuer") or ""),
                "tenant_id": str(scope_override.get("tenant_id") or ""),
                "owner_subject": str(scope_override.get("owner_subject") or ""),
            }
        if manager is not None and hasattr(manager, "_metadata_scope"):
            return manager._metadata_scope(bot_id)
        return {"issuer": "", "tenant_id": "", "owner_subject": ""}

    def get_session_summary(
        self,
        bot_dir: str,
        *,
        bot_id: str | None = None,
        manager: Any | None = None,
        scope_override: Mapping[str, str] | None = None,
    ) -> dict[str, Any] | None:
        """读取 SQLite 摘要。"""
        if bot_id:
            store = self._metadata_store(bot_dir, manager)
            summary = store.get_summary(
                bot_id,
                **self._metadata_scope(bot_id, manager, scope_override),
            )
            if summary is not None:
                return summary
        return None

    def clear_session_memory(self, bot_id: str, bot_dir: str, manager: Any | None = None):
        """清空该智能体的持久化滚动摘要"""
        store = self._metadata_store(bot_dir, manager)
        store.clear_summary(
            bot_id,
            **self._metadata_scope(bot_id, manager),
        )

    def _persist_summary_guarded(
        self,
        *,
        bot_id: str,
        bot_dir: str,
        payload: dict[str, Any],
        manager: Any | None,
        start_clear_epoch: int | None,
        expected_topic_id: str | None = None,
        scope_override: Mapping[str, str] | None = None,
    ) -> bool:
        store = self._metadata_store(bot_dir, manager)
        scope = self._metadata_scope(bot_id, manager, scope_override)
        if manager is not None and hasattr(manager, "_history_storage_lock"):
            with manager._history_storage_lock(bot_id):
                current_clear_epoch = (
                    manager.history_clear_epoch(bot_id)
                    if hasattr(manager, "history_clear_epoch")
                    else None
                )
                if start_clear_epoch is not None and current_clear_epoch != start_clear_epoch:
                    return False
                if hasattr(store, "get_latest_topic_id"):
                    total_msgs, latest_tid = store.get_latest_topic_id(bot_id, **scope)
                    if total_msgs == 0 and current_clear_epoch:
                        return False
                    if (
                        total_msgs > 0
                        and expected_topic_id is not None
                        and str(latest_tid or "") != str(expected_topic_id or "")
                    ):
                        return False
                elif hasattr(manager, "get_history"):
                    latest_hist = manager.get_history(bot_id, limit=50)
                    if not latest_hist and current_clear_epoch:
                        return False
                    if latest_hist and expected_topic_id is not None:
                        latest_tid, _, _ = split_active_topic(latest_hist)
                        if str(latest_tid or "") != str(expected_topic_id or ""):
                            return False
                store.upsert_summary(
                    bot_id=bot_id,
                    summary=payload,
                    **scope,
                )
                return True
        store.upsert_summary(
            bot_id=bot_id,
            summary=payload,
            **scope,
        )
        return True

    def _slice_delta(
        self,
        older_history: list[dict[str, Any]],
        existing_data: Mapping[str, Any] | None,
        topic_id: str | None,
        *,
        prefer_llm_cursor: bool = False,
    ) -> tuple[list[dict[str, Any]], Mapping[str, Any] | None]:
        if not existing_data or existing_data.get("_cleared"):
            return older_history, None
        saved_tid = str(existing_data.get("topic_id") or "")
        if saved_tid != str(topic_id or ""):
            return older_history, None
        if prefer_llm_cursor:
            last_id = existing_data.get("last_llm_compacted_msg_id")
            raw_state = existing_data.get("llm_state")
            if not last_id and existing_data.get("mode") == "llm":
                last_id = existing_data.get("last_compacted_msg_id")
                raw_state = existing_data.get("state")
        else:
            last_id = existing_data.get("last_compacted_msg_id")
            raw_state = existing_data.get("state")
        existing_state = raw_state if isinstance(raw_state, Mapping) else None
        if last_id and existing_state:
            for idx, msg in enumerate(older_history):
                if msg.get("id") == last_id:
                    return older_history[idx + 1 :], existing_state
        return older_history, None

    def build_or_update_session_summary(
        self,
        bot_id: str,
        bot_dir: str,
        older_history: list[dict[str, Any]],
        manager: Any | None = None,
        *,
        topic_id: str | None = None,
        read_only: bool = False,
        lightweight: bool = False,
    ) -> str:
        """历史窗口推进时复用或确定性增量更新结构化摘要（后台异步 LLM 压缩由 on_turn_completed 负责）。"""
        normalized_tid = str(topic_id or "")
        existing_data = (
            self.get_session_summary(bot_dir, bot_id=bot_id, manager=manager)
            or {}
        )
        if not older_history:
            if existing_data and not existing_data.get("_cleared") and str(existing_data.get("topic_id") or "") == normalized_tid:
                if lightweight and existing_data.get("state"):
                    return render_compacted_summary(
                        existing_data["state"],
                        int(existing_data.get("total_compacted_count") or 0),
                        lightweight=True,
                    )
                return str(existing_data.get("summary") or "")
            return ""

        start_clear_epoch = (
            manager.history_clear_epoch(bot_id)
            if manager is not None and hasattr(manager, "history_clear_epoch")
            else None
        )
        last_compacted_id = existing_data.get("last_compacted_msg_id")
        if (
            not existing_data.get("_cleared")
            and str(existing_data.get("topic_id") or "") == normalized_tid
            and last_compacted_id
            and older_history[-1].get("id") == last_compacted_id
            and existing_data.get("summary")
        ):
            if lightweight and existing_data.get("state"):
                return render_compacted_summary(
                    existing_data["state"],
                    len(older_history),
                    lightweight=True,
                )
            return str(existing_data["summary"])

        delta_msgs, seed_state = self._slice_delta(older_history, existing_data, topic_id)
        if not delta_msgs and existing_data.get("state"):
            return render_compacted_summary(existing_data["state"], len(older_history), lightweight=lightweight)

        payload = compact_deterministic(
            delta_msgs or older_history,
            existing_state=seed_state,
            total_compacted=len(older_history),
            extract_entities_fn=self.extract_entities_from_messages,
            topic_id=normalized_tid,
            lightweight=lightweight,
        )
        payload["last_compacted_msg_id"] = older_history[-1].get("id")
        if (
            existing_data
            and not existing_data.get("_cleared")
            and str(existing_data.get("topic_id") or "") == normalized_tid
        ):
            if existing_data.get("last_llm_compacted_msg_id"):
                payload["last_llm_compacted_msg_id"] = existing_data["last_llm_compacted_msg_id"]
            elif existing_data.get("mode") == "llm" and existing_data.get("last_compacted_msg_id"):
                payload["last_llm_compacted_msg_id"] = existing_data["last_compacted_msg_id"]
            if isinstance(existing_data.get("llm_state"), Mapping):
                payload["llm_state"] = existing_data["llm_state"]
            elif existing_data.get("mode") == "llm" and isinstance(existing_data.get("state"), Mapping):
                payload["llm_state"] = existing_data["state"]

        if read_only:
            return str(payload["summary"])

        try:
            saved = self._persist_summary_guarded(
                bot_id=bot_id,
                bot_dir=bot_dir,
                payload=payload,
                manager=manager,
                start_clear_epoch=start_clear_epoch,
                expected_topic_id=normalized_tid,
            )
            if not saved:
                return ""
        except Exception as e:
            logger.warning("Failed to save session summary: %s", str(e))

        return str(payload["summary"])

    # -------------------------------------------------------------
    # Layer 1: Working Memory (即时工作记忆与观测蒸馏)
    # -------------------------------------------------------------
    def distill_assistant_turn(self, content: str, metadata: dict[str, Any], max_len: int) -> str:
        """对前序助手的执行进行观测蒸馏 (Observation Distillation)。"""
        trimmed_content = content[:max_len] + ("..." if len(content) > max_len else "")
        code_blocks = metadata.get("code_blocks", []) or []
        tool_calls = metadata.get("tool_calls", []) or []

        notes: list[str] = []
        python_blocks = [
            b
            for b in code_blocks
            if isinstance(b, dict) and b.get("tool_name") in (None, "", "run_python")
        ]
        if python_blocks:
            notes.append(f"执行了 {len(python_blocks)} 段 Python 脚本")
        if tool_calls:
            tool_counts: dict[str, int] = {}
            for tc in tool_calls:
                if not isinstance(tc, dict) or not tc.get("name"):
                    continue
                t_name = str(tc["name"])
                if t_name == "run_python" and python_blocks:
                    continue
                tool_counts[t_name] = tool_counts.get(t_name, 0) + 1
            if tool_counts:
                rendered_tools = [
                    f"{t_name}×{cnt}" if cnt > 1 else t_name
                    for t_name, cnt in list(tool_counts.items())[:5]
                ]
                notes.append(f"调用工具: {', '.join(rendered_tools)}")
        interactions = metadata.get("interactions", []) or []
        if interactions:
            from .questions import summarize_interaction

            summaries = [summarize_interaction(item) for item in interactions if isinstance(item, dict)]
            summary = "；".join(item for item in summaries if item)
            if summary:
                notes.append(f"向用户提问: {summary[:500]}")

        if notes:
            return f"{trimmed_content}\n  *(本轮注记: {' | '.join(notes)})*"
        return trimmed_content

    def _partition_working_memory_messages(
        self,
        recent_history: list[dict[str, Any]],
        char_budget: int = DEFAULT_WORKING_MEMORY_CHAR_BUDGET,
    ) -> tuple[list[dict[str, str]], list[dict[str, Any]]]:
        """Split recent history into kept working turns and leading char-budget-evicted turns."""
        if not recent_history:
            return [], []

        selected: list[dict[str, str]] = []
        current_chars = 0
        cutoff_idx = len(recent_history)

        for idx in range(len(recent_history) - 1, -1, -1):
            m = recent_history[idx]
            role = str(m.get("role") or "")
            if role not in {"user", "assistant"}:
                continue
            raw_content = m.get("content") or ""
            meta = m.get("metadata") or {}
            text = (
                self.distill_assistant_turn(raw_content, meta, DEFAULT_MESSAGE_CONTENT_MAX_CHARS)
                if role == "assistant"
                else raw_content[:DEFAULT_MESSAGE_CONTENT_MAX_CHARS]
            )
            turn_len = len(text)
            if current_chars + turn_len > char_budget and selected:
                break
            selected.append({"role": role, "content": text})
            current_chars += turn_len
            cutoff_idx = idx

        selected.reverse()
        evicted = [
            m
            for m in recent_history[:cutoff_idx]
            if str(m.get("role") or "") in {"user", "assistant"}
        ]
        return selected, evicted

    def build_working_memory_messages(
        self,
        recent_history: list[dict[str, Any]],
        char_budget: int = DEFAULT_WORKING_MEMORY_CHAR_BUDGET,
    ) -> list[dict[str, str]]:
        """基于字符预算构造结构化原生对话消息序列（保留最近轮次高保真）。"""
        selected, _ = self._partition_working_memory_messages(
            recent_history, char_budget=char_budget
        )
        return selected

    def build_working_memory(
        self,
        recent_history: list[dict[str, Any]],
        char_budget: int = DEFAULT_WORKING_MEMORY_CHAR_BUDGET,
    ) -> list[str]:
        """兼容文本视图格式返回即时工作记忆列表。"""
        turns = self.build_working_memory_messages(recent_history, char_budget=char_budget)
        return [
            f"{'用户' if t['role'] == 'user' else '助手'}: {t['content']}"
            for t in turns
        ]

    # -------------------------------------------------------------
    # 核心统筹：组装四层分级记忆（静态前缀与每轮动态增量分离）
    # -------------------------------------------------------------
    def build_hierarchical_context(
        self,
        bot_id: str,
        bot: Any,
        user_message: str,
        all_history: list[dict[str, Any]],
        saved_state: dict[str, Any],
        attachments: list[dict[str, Any]] | None,
        system_prompt: str,
        manager: Any,
        uploads_dir: str,
        context_budget: int | None = None,
        max_context_turns: int | None = None,
        capability_snapshot=None,
        exclude_current_user: bool = True,
        read_only: bool = False,
    ) -> HierarchicalContext:
        """
        组装上下文对象：
        - 话题隔离：仅读取最新 topic_boundary 之后的消息构建 Layer 1/2/Entity。
        - 协议分层：静态 system_prompt 不再重复拼入 task_prompt，改为由引擎注入 role: system；
          近期历史输出为原生 working_messages + background_summary；task_prompt 只携带本轮动态增量。
        """
        from .capabilities import (
            _scope_capability_snapshot_for_bot,
            is_lightweight_scope,
            load_capability_snapshot,
        )
        from .context_assembly import (
            MEMORY_SECTION_TITLE,
            SCRIPT_SKILL_SECTION_TITLE,
            build_dynamic_recall_context,
        )

        snapshot = capability_snapshot or _scope_capability_snapshot_for_bot(
            load_capability_snapshot(manager),
            bot,
        )
        snapshot.validate_scope(manager)
        enabled = snapshot.enabled
        is_lite = is_lightweight_scope(bot)
        cloud_enabled = bool(enabled("cloud"))
        bot_dir = manager._runtime_dir(bot_id)

        effective_working_turns = (
            max_context_turns
            or getattr(bot, "max_context_turns", None)
            or DEFAULT_WORKING_MEMORY_TURNS
        )
        effective_char_budget = (
            context_budget
            or getattr(bot, "context_budget", None)
            or DEFAULT_WORKING_MEMORY_CHAR_BUDGET
        )

        active_topic_id, active_history, _ = split_active_topic(all_history)

        # ---------------------------------------------------------
        # Background Summary: 当前话题实体字典 + Layer 2 滚动摘要
        # ---------------------------------------------------------
        background_sections: list[str] = []
        all_entities = (
            self.extract_entities_from_messages(active_history)
            if cloud_enabled
            else {"groups": set(), "apis": set(), "accounts": set()}
        )
        if cloud_enabled and (all_entities.get("groups") or all_entities.get("apis")):
            ent_lines = []
            if all_entities.get("groups"):
                ent_lines.append(f"- 已知业务群组: {', '.join(sorted(list(all_entities['groups']))[:15])}")
            if all_entities.get("apis"):
                ent_lines.append(f"- 频繁调用接口: {', '.join(sorted(list(all_entities['apis']))[:8])}")
            background_sections.append(
                "## 🌐 当前话题已关联实体 (Layer 3: Entity Catalog)\n"
                + "\n".join(ent_lines)
            )

        # ---------------------------------------------------------
        # Layer 1 先按轮次与字符预算切片；被预算淘汰的头部消息折叠入 Layer 2，消除记忆空洞
        # ---------------------------------------------------------
        base_older = (
            active_history[:-effective_working_turns]
            if len(active_history) > effective_working_turns
            else []
        )
        recent_slice = (
            active_history[-effective_working_turns:]
            if len(active_history) > effective_working_turns
            else active_history
        )
        dialogue_slice = (
            recent_slice[:-1]
            if exclude_current_user and recent_slice and recent_slice[-1].get("role") == "user"
            else recent_slice
        )
        working_messages, evicted_from_working = self._partition_working_memory_messages(
            dialogue_slice, char_budget=effective_char_budget
        )
        older_history = base_older + evicted_from_working

        compacted_count = 0
        running_summary_text = ""
        existing_summary_meta = self.get_session_summary(bot_dir, bot_id=bot_id, manager=manager) or {}
        compaction_mode = (
            str(existing_summary_meta.get("mode") or "fallback")
            if existing_summary_meta and not existing_summary_meta.get("_cleared")
            else "none"
        )

        if older_history:
            compacted_count = len(older_history)
            running_summary_text = self.build_or_update_session_summary(
                bot_id,
                bot_dir,
                older_history,
                manager=manager,
                topic_id=active_topic_id,
                read_only=read_only,
                lightweight=is_lite,
            )
            if running_summary_text:
                summary_title = (
                    "## 📜 会话背景摘要 (Layer 2: Running Summary)"
                    if is_lite
                    else "## 📜 全局会话演进脉络 (Layer 2: Running Session Summary - 结构化语义记忆)"
                )
                background_sections.append(f"{summary_title}\n{running_summary_text}")

        background_summary = "\n\n".join(background_sections).strip()

        # ---------------------------------------------------------
        # Dynamic Task Suffix: 按需 Layer 3 召回 + RAG + Layer 4 沙箱 + 本轮需求
        # ---------------------------------------------------------
        dynamic_sections: list[str] = []

        memories = manager.list_memories(bot.id) if enabled("memory") else []
        skills = manager.list_script_skills(bot.id) if enabled("script_skills") else []
        recall_block = build_dynamic_recall_context(
            query=user_message,
            memories=memories,
            guidelines=bot.learned_guidelines,
            skills=skills,
            memory_enabled=enabled("memory") or MEMORY_SECTION_TITLE in system_prompt,
            prompt_enabled=enabled("prompt"),
            skills_enabled=enabled("script_skills") or SCRIPT_SKILL_SECTION_TITLE in system_prompt,
        )
        if recall_block:
            dynamic_sections.append(f"## 🔎 动态上下文按需召回 (Layer 3 Dynamic Recall)\n{recall_block}")

        if not read_only and enabled("knowledge") and getattr(bot, "visibility", "private") != "public":
            try:
                from .rag_manager import rag_manager
                matched_chunks = rag_manager.search(bot_id, user_message, top_k=3, min_score=0.15)
                if matched_chunks:
                    kb_context = rag_manager.format_chunks_for_prompt(matched_chunks)
                    dynamic_sections.append(kb_context)
            except Exception as e:
                logger.warning("RAG knowledge recall error: %s", str(e))

        var_summaries: dict[str, str] = {}
        if not is_lite:
            sandbox_block, var_summaries = self.inspect_sandbox_variables(
                saved_state,
                reserved_names=snapshot.reserved_state_names,
            )
            if sandbox_block:
                dynamic_sections.append(sandbox_block)

        if attachments:
            from .file_parser import format_file_size
            att_lines = []
            for idx, att in enumerate(attachments, 1):
                att_name = att.get("name", "未命名文件")
                att_type = att.get("type", "file")
                size_str = att.get("size_formatted") or format_file_size(att.get("size", 0))
                att_preview = att.get("preview") or att.get("summary") or "已解析结构"
                att_lines.append(
                    f"- 📎 附件 {idx}: `{att_name}` ({att_type}, 大小: {size_str})\n"
                    f"  内容预览与数据结构:\n{att_preview}"
                )

            attachment_tips = (
                "1. 你可以先使用 `list_files()` 查看当前作用域文件，再调用 `read_file(file_path)` 工具读取附件名对应的已上传文件；\n"
                "2. 文件解析与访问由服务端限制在当前智能体的上传目录内，禁止使用绝对路径或自行打开宿主机文件；"
            )
            if cloud_enabled:
                attachment_tips += (
                    "\n3. 若附件内容涉及已挂载的业务接口参数或实体数据，可结合 `cloud_call` 执行自动化分析与联动处理。"
                )

            dynamic_sections.append(
                f"【用户当前需求】: {user_message or '请分析并处理上传的文件附件。'}\n\n"
                f"【用户随消息上传了以下文件附件】:\n"
                f"{chr(10).join(att_lines)}\n\n"
                f"【附件处理操作提示】:\n"
                f"{attachment_tips}"
            )
        else:
            dynamic_sections.append(f"【用户当前需求】: {user_message}")

        full_task_prompt = "\n\n".join(s.strip() for s in dynamic_sections if s and s.strip())

        return HierarchicalContext(
            task_prompt=full_task_prompt,
            working_memory_turns=len(working_messages),
            compacted_history_count=compacted_count,
            running_summary=running_summary_text,
            entities_catalog={k: list(v) for k, v in all_entities.items()},
            runtime_variables=var_summaries,
            working_memory_chars=sum(len(turn["content"]) for turn in working_messages),
            working_messages=working_messages,
            background_summary=background_summary,
            active_topic_id=active_topic_id,
            compaction_mode=compaction_mode if compacted_count > 0 else "none",
        )

    # -------------------------------------------------------------
    # 轮次完成时的同步兜底摘要 + 后台大模型异步语义压缩
    # -------------------------------------------------------------
    def on_turn_completed(
        self,
        bot_id: str,
        bot_dir: str,
        all_history: list[dict[str, Any]],
        saved_state: dict[str, Any],
        max_context_turns: int | None = None,
        manager: Any | None = None,
        summary_model_factory: Callable[[], Any] | None = None,
        force_compact: bool = False,
    ):
        """单轮完成后，同步保底确定性摘要并按需调度后台 LLM 语义压缩。"""
        working_limit = max_context_turns or DEFAULT_WORKING_MEMORY_TURNS
        active_topic_id, active_history, _ = split_active_topic(all_history)
        if len(active_history) <= working_limit:
            if not force_compact or len(active_history) <= 2:
                return
            older_history = active_history[:-2]
        else:
            older_history = active_history[:-working_limit]
        bot_obj = manager.get_bot(bot_id) if manager is not None and hasattr(manager, "get_bot") else None
        from .capabilities import is_lightweight_scope

        is_lite = is_lightweight_scope(bot_obj) if bot_obj is not None else False
        self.build_or_update_session_summary(
            bot_id,
            bot_dir,
            older_history,
            manager=manager,
            topic_id=active_topic_id,
            lightweight=is_lite,
        )

        if not callable(summary_model_factory):
            return

        start_clear_epoch = (
            manager.history_clear_epoch(bot_id)
            if manager is not None and hasattr(manager, "history_clear_epoch")
            else None
        )
        scope_map = self._metadata_scope(bot_id, manager)
        scope_key = (
            str(bot_id),
            str(scope_map.get("issuer") or ""),
            str(scope_map.get("tenant_id") or ""),
            str(scope_map.get("owner_subject") or ""),
        )
        snapshot_history = list(older_history)
        snapshot_tid = active_topic_id

        def run_async_compaction() -> None:
            model = None
            try:
                existing_data = (
                    self.get_session_summary(
                        bot_dir,
                        bot_id=bot_id,
                        manager=manager,
                        scope_override=scope_map,
                    )
                    or {}
                )
                last_llm_id = existing_data.get("last_llm_compacted_msg_id") or (
                    existing_data.get("last_compacted_msg_id")
                    if existing_data.get("mode") == "llm"
                    else None
                )
                if (
                    last_llm_id == snapshot_history[-1].get("id")
                    and str(existing_data.get("topic_id") or "") == str(snapshot_tid or "")
                ):
                    return
                delta_msgs, seed_state = self._slice_delta(
                    snapshot_history,
                    existing_data,
                    snapshot_tid,
                    prefer_llm_cursor=True,
                )
                target_delta = delta_msgs or snapshot_history[-min(len(snapshot_history), 30):]
                model = summary_model_factory()
                payload = compact_with_llm(
                    model,
                    target_delta,
                    seed_state,
                    len(snapshot_history),
                    last_compacted_msg_id=snapshot_history[-1].get("id"),
                    extract_entities_fn=self.extract_entities_from_messages,
                    topic_id=snapshot_tid,
                    lightweight=is_lite,
                )
                payload["last_llm_compacted_msg_id"] = snapshot_history[-1].get("id")
                payload["llm_state"] = payload.get("state")
                self._persist_summary_guarded(
                    bot_id=bot_id,
                    bot_dir=bot_dir,
                    payload=payload,
                    manager=manager,
                    start_clear_epoch=start_clear_epoch,
                    expected_topic_id=snapshot_tid,
                    scope_override=scope_map,
                )
            except Exception as exc:
                logger.warning("LLM compaction fell back to deterministic summary for %s: %s", bot_id, exc)
            finally:
                close_owned_model_client(model)

        ctx = contextvars.copy_context()
        compaction_scheduler.schedule(scope_key, lambda: ctx.run(run_async_compaction))


# 单例实例
memory_manager = HierarchicalMemoryManager()
