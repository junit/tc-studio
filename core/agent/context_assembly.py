"""Shared rendering and relevance-based recall for persistent BOT context.

The static system prompt keeps core/small capability inventories stable for
KV/Prompt Caching, while larger inventories (> COMPACT_STATIC_THRESHOLD)
shift into query-driven per-turn dynamic recall.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Sequence
from typing import TypeVar

from .models import LearnedGuideline, MemoryItem, ScriptSkillItem

MAX_INJECTED_MEMORIES = 15
MAX_INJECTED_GUIDELINES = 50
MAX_INJECTED_SCRIPT_SKILLS = 50

COMPACT_STATIC_THRESHOLD = 12
CORE_MEMORIES_STATIC = 6
CORE_GUIDELINES_STATIC = 12
CORE_SKILLS_STATIC = 6

DYNAMIC_RECALL_MEMORIES_K = 8
DYNAMIC_RECALL_GUIDELINES_K = 10
DYNAMIC_RECALL_SKILLS_K = 8

MEMORY_SECTION_TITLE = "## 🧠 智能体长期事实记忆"
GUIDELINE_SECTION_TITLE = "## 🛡️ 智能体自我强化的行为准则"
SCRIPT_SKILL_SECTION_TITLE = "## ⚡ 智能体已沉淀的脚本技能库"

_T = TypeVar("_T")
_ASCII_TOKEN_RE = re.compile(r"[a-z0-9_]+")
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")


def tokenize_for_relevance(text: str) -> set[str]:
    """Extract mixed English/identifier tokens and CJK unigrams/bigrams for lightweight recall."""
    normalized = (text or "").lower()
    if not normalized.strip():
        return set()
    tokens: set[str] = set(_ASCII_TOKEN_RE.findall(normalized))
    for run in _CJK_RUN_RE.findall(normalized):
        if len(run) == 1:
            tokens.add(run)
        else:
            for ch in run:
                tokens.add(ch)
            for idx in range(len(run) - 1):
                tokens.add(run[idx : idx + 2])
    return tokens


def rank_relevant_items(
    query: str,
    items: Sequence[_T],
    text_fn: Callable[[_T], str],
    *,
    top_k: int,
) -> list[_T]:
    """Rank items against query using bilingual lexical overlap, preserving recency on ties."""
    if not items or top_k <= 0:
        return []
    q_tokens = tokenize_for_relevance(query)
    if not q_tokens:
        return list(items[:top_k])

    scored: list[tuple[float, int, _T]] = []
    total = len(items)
    for idx, item in enumerate(items):
        item_tokens = tokenize_for_relevance(text_fn(item))
        overlap = len(q_tokens & item_tokens)
        # Reward exact multi-character token matches over single-char CJK overlap.
        weighted = sum(2.0 if len(tok) >= 2 else 0.5 for tok in (q_tokens & item_tokens))
        if overlap == 0:
            weighted = 0.0
        scored.append((weighted, total - idx, item))

    scored.sort(key=lambda row: (row[0], row[1]), reverse=True)
    relevant = [item for weight, _, item in scored if weight > 0]
    if relevant:
        return relevant[:top_k]
    return list(items[:top_k])


def build_persistent_context(
    *,
    memories: Sequence[MemoryItem],
    guidelines: Sequence[LearnedGuideline],
    skills: Sequence[ScriptSkillItem],
    system_prompt: str = "",
    memory_enabled: bool = True,
    prompt_enabled: bool = True,
    skills_enabled: bool = True,
) -> str:
    """Render stable static persistent context (bounded when inventories grow large)."""
    sections: list[str] = []
    if memory_enabled and memories and MEMORY_SECTION_TITLE not in system_prompt:
        sections.append(_render_memories(memories))
    if prompt_enabled and guidelines and GUIDELINE_SECTION_TITLE not in system_prompt:
        sections.append(_render_guidelines(guidelines))
    if skills_enabled and skills and SCRIPT_SKILL_SECTION_TITLE not in system_prompt:
        sections.append(_render_script_skills(skills))
    return "\n".join(sections)


def _render_memories(memories: Sequence[MemoryItem]) -> str:
    limit = CORE_MEMORIES_STATIC if len(memories) > COMPACT_STATIC_THRESHOLD else MAX_INJECTED_MEMORIES
    displayed = list(memories[:limit])
    mem_text = "\n".join(f"- `{item.key}`: {item.content}" for item in displayed)
    omitted = len(memories) - len(displayed)
    extra_hint = (
        f"\n*(常驻前 {len(displayed)} 条核心事实，另有 {omitted} 条将按本轮需求自动召回，也可调用 `recall_memory(keyword)` 检索)*"
        if omitted > 0
        else ""
    )
    return (
        f"{MEMORY_SECTION_TITLE} (Long-Term Memories)\n"
        f"已记住的关键业务事实与用户偏好：\n{mem_text}{extra_hint}\n"
    )


def _render_guidelines(guidelines: Sequence[LearnedGuideline]) -> str:
    limit = CORE_GUIDELINES_STATIC if len(guidelines) > COMPACT_STATIC_THRESHOLD else MAX_INJECTED_GUIDELINES
    omitted_count = max(0, len(guidelines) - limit)
    displayed = list(guidelines[-limit:])
    guideline_lines = [
        f"- **[准则 {index + 1}]**: {guideline.instruction}"
        + (f" （背景: {guideline.reason}）" if guideline.reason else "")
        for index, guideline in enumerate(displayed)
    ]
    extra_hint = (
        f"\n*(常驻最近 {limit} 条核心准则，另有 {omitted_count} 条按需匹配注入；需要完整清单时调用 `list_learned_guidelines()`)*"
        if omitted_count
        else ""
    )
    return (
        f"{GUIDELINE_SECTION_TITLE} (Self-Enhanced Guidelines)\n"
        "这些是你或用户在过去的实践中沉淀的专属业务规则，你必须严格优先遵守：\n"
        + "\n".join(guideline_lines)
        + extra_hint
        + "\n"
    )


def _render_script_skills(skills: Sequence[ScriptSkillItem]) -> str:
    limit = CORE_SKILLS_STATIC if len(skills) > COMPACT_STATIC_THRESHOLD else MAX_INJECTED_SCRIPT_SKILLS
    displayed = list(skills[:limit])
    skills_text = "\n".join(
        f"- `{skill.name}`: {skill.description} "
        f"(入参: {json.dumps(skill.input_schema, ensure_ascii=False)})"
        for skill in displayed
    )
    omitted = len(skills) - len(displayed)
    extra_hint = (
        f"\n*(静态区仅常驻前 {len(displayed)} 项核心技能，其余 {omitted} 项将按当前任务相关性动态召回，完整清单可调用 `list_script_skills()`)*"
        if omitted > 0
        else ""
    )
    return (
        f"{SCRIPT_SKILL_SECTION_TITLE} (Available Script Skills)\n"
        "你可以通过 `read_script_skill(name)` 读取既有技能源码和 revision，"
        "确认后再用 `save_script_skill` 编辑；也可以通过 "
        "`delete_script_skill(name, expected_revision)` 删除确认过的废弃技能，"
        "或通过 `run_script_skill(name, kwargs)` 运行技能：\n"
        f"{skills_text}{extra_hint}\n"
    )


def build_dynamic_recall_context(
    *,
    query: str,
    memories: Sequence[MemoryItem],
    guidelines: Sequence[LearnedGuideline],
    skills: Sequence[ScriptSkillItem],
    memory_enabled: bool = True,
    prompt_enabled: bool = True,
    skills_enabled: bool = True,
) -> str:
    """Dynamically recall relevant overflow memories, guidelines, and skills for this turn."""
    sections: list[str] = []

    if memory_enabled and len(memories) > COMPACT_STATIC_THRESHOLD:
        static_keys = {m.key for m in memories[:CORE_MEMORIES_STATIC]}
        overflow = [m for m in memories if m.key not in static_keys]
        matched = rank_relevant_items(
            query,
            overflow,
            lambda item: f"{item.key} {item.content}",
            top_k=DYNAMIC_RECALL_MEMORIES_K,
        )
        if matched:
            lines = "\n".join(f"- `{item.key}`: {item.content}" for item in matched)
            sections.append(f"### 🎯 本轮相关长期记忆按需召回\n{lines}")

    if prompt_enabled and len(guidelines) > COMPACT_STATIC_THRESHOLD:
        static_ids = {g.id for g in guidelines[-CORE_GUIDELINES_STATIC:]}
        overflow = [g for g in guidelines if g.id not in static_ids]
        matched = rank_relevant_items(
            query,
            overflow,
            lambda g: f"{g.instruction} {g.reason}",
            top_k=DYNAMIC_RECALL_GUIDELINES_K,
        )
        if matched:
            lines = "\n".join(
                f"- **[相关性匹配准则]**: {g.instruction}" + (f" （背景: {g.reason}）" if g.reason else "")
                for g in matched
            )
            sections.append(f"### 🎯 本轮相关行为准则按需召回\n{lines}")

    if skills_enabled and len(skills) > COMPACT_STATIC_THRESHOLD:
        static_names = {s.name for s in skills[:CORE_SKILLS_STATIC]}
        overflow = [s for s in skills if s.name not in static_names]
        matched = rank_relevant_items(
            query,
            overflow,
            lambda s: f"{s.name} {s.description} {' '.join(s.input_schema.keys())}",
            top_k=DYNAMIC_RECALL_SKILLS_K,
        )
        if matched:
            lines = "\n".join(
                f"- `{s.name}`: {s.description} (入参: {json.dumps(s.input_schema, ensure_ascii=False)})"
                for s in matched
            )
            matched_names = {s.name for s in matched}
            remaining_names = [s.name for s in overflow if s.name not in matched_names]
            index_hint = (
                f"\n*(其他可用技能索引: {', '.join(remaining_names[:30])})*"
                if remaining_names
                else ""
            )
            sections.append(f"### 🎯 本轮相关脚本技能按需召回\n{lines}{index_hint}")

    return "\n\n".join(sections)
