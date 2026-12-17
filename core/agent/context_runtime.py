"""Protocol-level runtime primitives: native history messages, step folding, and sandbox pruning."""

from __future__ import annotations

import copy
import inspect
import sys
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from smolagents import CodeAgent
from smolagents.memory import ActionStep, ChatMessage, MemoryStep, MessageRole

from .constants import (
    DEFAULT_SANDBOX_MAX_TOTAL_BYTES,
    DEFAULT_SANDBOX_MAX_VAR_BYTES,
    DEFAULT_SANDBOX_MAX_VARS,
    MAX_INTRA_RUN_OBSERVATION_CHARS,
    OLD_OBSERVATION_FOLD_THRESHOLD,
    RECENT_FULL_OBSERVATION_STEPS,
)

_SCRATCH_LOOP_NAMES = frozenset({"i", "j", "k", "v", "x", "y", "z", "idx", "tmp", "temp"})

AUTO_COMPACT_TOKEN_RATIO = 0.70

_CONTEXT_WINDOW_RULES: tuple[tuple[str, int], ...] = (
    ("claude", 200_000),
    ("gemini", 200_000),
    ("gpt-5", 128_000),
    ("gpt-4.1", 128_000),
    ("gpt-4o", 128_000),
    ("o1", 128_000),
    ("o3", 128_000),
    ("o4", 128_000),
    ("deepseek", 128_000),
    ("qwen", 128_000),
    ("kimi", 128_000),
    ("moonshot", 128_000),
    ("glm-4", 128_000),
    ("llama", 64_000),
)


def estimate_model_context_window(
    model_name: str | None,
    provider: str | None = None,
) -> int:
    """Return practical auto-compaction context ceiling for a model/provider pair."""
    if (provider or "").strip().lower() == "ollama":
        return 32_000
    normalized = (model_name or "").strip().lower()
    for prefix, window in _CONTEXT_WINDOW_RULES:
        if prefix in normalized:
            return window
    return 64_000


def _fold_observation_text(step_number: int, text: str, max_chars: int = OLD_OBSERVATION_FOLD_THRESHOLD) -> str:
    """Compact an older ActionStep observation while preserving head and tail clues."""
    if len(text) <= max_chars:
        return text
    head_len = min(300, max(120, max_chars // 2))
    tail_len = min(200, max(80, max_chars - head_len - 40))
    return (
        f"[已折叠早期第 {step_number} 步输出，原长 {len(text)} 字符]\n"
        f"{text[:head_len]}\n...\n{text[-tail_len:]}"
    )


def _merge_adjacent_same_role_messages(messages: list[ChatMessage]) -> list[ChatMessage]:
    """Coalesce adjacent USER or ASSISTANT text messages so strict chat APIs accept them."""
    merged: list[ChatMessage] = []
    for msg in messages:
        role = msg.role
        if (
            merged
            and role in (MessageRole.USER, MessageRole.ASSISTANT)
            and merged[-1].role == role
            and isinstance(merged[-1].content, list)
            and isinstance(msg.content, list)
        ):
            prev = merged[-1]
            combined_parts = list(prev.content)
            # Separate adjacent text segments with a blank line when both end/start with text.
            if (
                combined_parts
                and combined_parts[-1].get("type") == "text"
                and msg.content
                and msg.content[0].get("type") == "text"
            ):
                combined_parts[-1] = {
                    "type": "text",
                    "text": f"{combined_parts[-1].get('text', '')}\n\n{msg.content[0].get('text', '')}".strip(),
                }
                combined_parts.extend(msg.content[1:])
            else:
                combined_parts.extend(msg.content)
            merged[-1] = ChatMessage(role=role, content=combined_parts)
        else:
            merged.append(msg)
    return merged


@dataclass
class ConversationHistoryStep(MemoryStep):
    """Carry topic background summary and recent dialogue as native role turns."""

    background_summary: str = ""
    messages: list[dict[str, str]] = field(default_factory=list)

    def to_messages(self, summary_mode: bool = False) -> list[ChatMessage]:
        raw: list[ChatMessage] = []
        summary = (self.background_summary or "").strip()
        if summary:
            raw.append(
                ChatMessage(
                    role=MessageRole.USER,
                    content=[{"type": "text", "text": summary}],
                )
            )
            raw.append(
                ChatMessage(
                    role=MessageRole.ASSISTANT,
                    content=[{"type": "text", "text": "已掌握上述前序上下文背景，请提供当前任务。"}],
                )
            )
        for item in self.messages:
            if not isinstance(item, Mapping):
                continue
            role_raw = str(item.get("role") or "").strip().lower()
            content = str(item.get("content") or "").strip()
            if not content or role_raw not in {"user", "assistant"}:
                continue
            role = MessageRole.USER if role_raw == "user" else MessageRole.ASSISTANT
            raw.append(
                ChatMessage(
                    role=role,
                    content=[{"type": "text", "text": content}],
                )
            )
        return _merge_adjacent_same_role_messages(raw)


def _merge_adjacent_plain_dicts(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Coalesce consecutive plain user/assistant dicts for strict chat endpoints."""
    merged: list[dict[str, Any]] = []
    for msg in messages:
        role = msg.get("role")
        content = msg.get("content")
        if (
            merged
            and role in {"user", "assistant"}
            and merged[-1].get("role") == role
            and isinstance(content, str)
            and isinstance(merged[-1].get("content"), str)
            and not msg.get("tool_calls")
            and not merged[-1].get("tool_calls")
        ):
            merged[-1] = {
                **merged[-1],
                "content": f"{merged[-1]['content']}\n\n{content}".strip(),
            }
        else:
            merged.append(dict(msg))
    return merged


def build_native_history_messages(
    background_summary: str,
    working_messages: list[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Convert topic background summary and recent turns into native OpenAI dicts."""
    raw: list[dict[str, Any]] = []
    summary = (background_summary or "").strip()
    if summary:
        raw.append({"role": "user", "content": summary})
        raw.append(
            {
                "role": "assistant",
                "content": "已掌握上述前序上下文背景，请提供当前任务。",
            }
        )
    for item in working_messages:
        if not isinstance(item, Mapping):
            continue
        role_raw = str(item.get("role") or "").strip().lower()
        content = str(item.get("content") or "").strip()
        if not content or role_raw not in {"user", "assistant"}:
            continue
        raw.append({"role": role_raw, "content": content})
    return _merge_adjacent_plain_dicts(raw)


def fold_native_tool_rounds(rounds: list[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Fold older tool-result observations only on wire serialization without mutating stored steps."""
    if not rounds:
        return []
    tool_round_indices = [
        idx for idx, r in enumerate(rounds) if r.get("tool_messages")
    ]
    protected = (
        set(tool_round_indices[-RECENT_FULL_OBSERVATION_STEPS:])
        if RECENT_FULL_OBSERVATION_STEPS > 0
        else set()
    )

    folded_tool_msgs: dict[int, list[dict[str, Any]]] = {}
    total_obs_chars = 0
    for idx in tool_round_indices:
        rnd = rounds[idx]
        step_num = int(rnd.get("step_number", idx + 1) or (idx + 1))
        copied_msgs: list[dict[str, Any]] = []
        for tmsg in rnd.get("tool_messages") or []:
            c = tmsg.get("content")
            if isinstance(c, str):
                if idx not in protected and len(c) > OLD_OBSERVATION_FOLD_THRESHOLD:
                    fc = _fold_observation_text(step_num, c, OLD_OBSERVATION_FOLD_THRESHOLD)
                    copied_msgs.append({**tmsg, "content": fc})
                    total_obs_chars += len(fc)
                else:
                    copied_msgs.append(dict(tmsg))
                    total_obs_chars += len(c)
            else:
                copied_msgs.append(dict(tmsg))
        folded_tool_msgs[idx] = copied_msgs

    if total_obs_chars > MAX_INTRA_RUN_OBSERVATION_CHARS:
        for idx in tool_round_indices:
            if total_obs_chars <= MAX_INTRA_RUN_OBSERVATION_CHARS:
                break
            rnd = rounds[idx]
            step_num = int(rnd.get("step_number", idx + 1) or (idx + 1))
            target_budget = 1600 if idx in protected else OLD_OBSERVATION_FOLD_THRESHOLD
            updated_msgs: list[dict[str, Any]] = []
            for tmsg in folded_tool_msgs[idx]:
                c = tmsg.get("content")
                if isinstance(c, str) and len(c) > target_budget:
                    fc = _fold_observation_text(step_num, c, target_budget)
                    total_obs_chars -= len(c) - len(fc)
                    updated_msgs.append({**tmsg, "content": fc})
                else:
                    updated_msgs.append(tmsg)
            folded_tool_msgs[idx] = updated_msgs

    wire_messages: list[dict[str, Any]] = []
    for idx, rnd in enumerate(rounds):
        assistant_msg = rnd.get("assistant_message")
        if assistant_msg:
            wire_messages.append(dict(assistant_msg))
        if idx in folded_tool_msgs:
            wire_messages.extend(folded_tool_msgs[idx])
        user_msg = rnd.get("user_message")
        if user_msg:
            wire_messages.append(dict(user_msg))
    return wire_messages


class PruningCodeAgent(CodeAgent):
    """CodeAgent that folds stale ActionStep observations only on wire serialization."""

    def write_memory_to_messages(
        self,
        summary_mode: bool = False,
    ) -> list[ChatMessage]:
        messages = self.memory.system_prompt.to_messages(summary_mode=summary_mode)
        steps = list(self.memory.steps)
        action_indices = [idx for idx, step in enumerate(steps) if isinstance(step, ActionStep)]
        protected = set(action_indices[-RECENT_FULL_OBSERVATION_STEPS:]) if RECENT_FULL_OBSERVATION_STEPS > 0 else set()

        # Track folded wire observations so cumulative multi-step output stays bounded.
        rendered_steps: list[Any] = list(steps)
        total_obs_chars = 0
        for idx in action_indices:
            step = rendered_steps[idx]
            obs = getattr(step, "observations", None)
            if not isinstance(obs, str):
                continue
            if idx not in protected and len(obs) > OLD_OBSERVATION_FOLD_THRESHOLD:
                cloned = copy.copy(step)
                folded = _fold_observation_text(getattr(step, "step_number", idx + 1), obs, OLD_OBSERVATION_FOLD_THRESHOLD)
                cloned.observations = folded
                rendered_steps[idx] = cloned
                total_obs_chars += len(folded)
            else:
                total_obs_chars += len(obs)

        if total_obs_chars > MAX_INTRA_RUN_OBSERVATION_CHARS:
            for idx in action_indices:
                if total_obs_chars <= MAX_INTRA_RUN_OBSERVATION_CHARS:
                    break
                step = rendered_steps[idx]
                obs = getattr(step, "observations", None)
                if not isinstance(obs, str) or len(obs) <= OLD_OBSERVATION_FOLD_THRESHOLD:
                    continue
                target_budget = 1600 if idx in protected else OLD_OBSERVATION_FOLD_THRESHOLD
                if len(obs) > target_budget:
                    cloned = copy.copy(step)
                    folded = _fold_observation_text(getattr(step, "step_number", idx + 1), obs, target_budget)
                    total_obs_chars -= len(obs) - len(folded)
                    cloned.observations = folded
                    rendered_steps[idx] = cloned

        for memory_step in rendered_steps:
            messages.extend(memory_step.to_messages(summary_mode=summary_mode))
        return _merge_adjacent_same_role_messages(messages)


def _estimate_var_bytes(value: Any, *, depth: int = 0, _seen: set[int] | None = None) -> int:
    """Safely estimate memory footprint of a Python sandbox value with tight recursion bounds."""
    if value is None or isinstance(value, (bool, int, float)):
        return 32
    if isinstance(value, (bytes, bytearray)):
        return len(value) + 32
    if isinstance(value, str):
        return len(value.encode("utf-8", errors="ignore")) + 40
    # DataFrame / Series check without forcing pandas import.
    if hasattr(value, "memory_usage") and callable(value.memory_usage):
        try:
            usage = value.memory_usage(deep=True)
            total = usage.sum() if hasattr(usage, "sum") else usage
            return max(64, int(total))
        except Exception:
            pass
    if _seen is None:
        _seen = set()
    obj_id = id(value)
    if obj_id in _seen or depth >= 3:
        return 64
    _seen.add(obj_id)
    if isinstance(value, dict):
        total = 64
        for idx, (k, v) in enumerate(value.items()):
            if idx >= 200:
                total += max(0, len(value) - idx) * 64
                break
            total += _estimate_var_bytes(k, depth=depth + 1, _seen=_seen)
            total += _estimate_var_bytes(v, depth=depth + 1, _seen=_seen)
        return total
    if isinstance(value, (list, tuple, set, frozenset)):
        total = 64
        for idx, item in enumerate(value):
            if idx >= 200:
                total += max(0, len(value) - idx) * 32
                break
            total += _estimate_var_bytes(item, depth=depth + 1, _seen=_seen)
        return total
    try:
        return sys.getsizeof(value)
    except Exception:
        return 128


def prune_sandbox_state(
    state: Mapping[str, Any],
    *,
    max_vars: int = DEFAULT_SANDBOX_MAX_VARS,
    max_var_bytes: int = DEFAULT_SANDBOX_MAX_VAR_BYTES,
    max_total_bytes: int = DEFAULT_SANDBOX_MAX_TOTAL_BYTES,
) -> dict[str, Any]:
    """Filter ephemeral scratch vars and bound persisted Layer 4 sandbox variables by LRU."""
    if not state:
        return {}
    kept_rev: list[tuple[str, Any]] = []
    running_bytes = 0
    for name, value in reversed(list(state.items())):
        key = str(name)
        if not key or key.startswith("_") or key in _SCRATCH_LOOP_NAMES:
            continue
        if inspect.ismodule(value) or callable(value):
            continue
        est = _estimate_var_bytes(value)
        if est > max_var_bytes:
            continue
        if len(kept_rev) >= max_vars:
            break
        if running_bytes + est > max_total_bytes and kept_rev:
            continue
        kept_rev.append((key, value))
        running_bytes += est
    kept_rev.reverse()
    return dict(kept_rev)
