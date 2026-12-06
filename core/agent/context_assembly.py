"""Shared rendering for persistent BOT context.

The engine and hierarchical-memory preview use the same renderer so their
memory, guideline, and script-skill sections stay aligned.
"""

from __future__ import annotations

import json
from collections.abc import Sequence

from .models import LearnedGuideline, MemoryItem, ScriptSkillItem

MAX_INJECTED_MEMORIES = 15
MAX_INJECTED_GUIDELINES = 50
MAX_INJECTED_SCRIPT_SKILLS = 50

MEMORY_SECTION_TITLE = "## 🧠 智能体长期事实记忆"
GUIDELINE_SECTION_TITLE = "## 🛡️ 智能体自我强化的行为准则"
SCRIPT_SKILL_SECTION_TITLE = "## ⚡ 智能体已沉淀的脚本技能库"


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
    sections: list[str] = []
    if memory_enabled and memories and MEMORY_SECTION_TITLE not in system_prompt:
        sections.append(_render_memories(memories))
    if prompt_enabled and guidelines and GUIDELINE_SECTION_TITLE not in system_prompt:
        sections.append(_render_guidelines(guidelines))
    if skills_enabled and skills and SCRIPT_SKILL_SECTION_TITLE not in system_prompt:
        sections.append(_render_script_skills(skills))
    return "\n".join(sections)


def _render_memories(memories: Sequence[MemoryItem]) -> str:
    displayed = list(memories[:MAX_INJECTED_MEMORIES])
    mem_text = "\n".join(f"- `{item.key}`: {item.content}" for item in displayed)
    extra_hint = (
        f"\n*(已注入最近 {MAX_INJECTED_MEMORIES} 条核心事实，其余更早记忆可自主调用 "
        "`recall_memory(keyword)` 进行定向召回)*"
        if len(memories) > MAX_INJECTED_MEMORIES
        else ""
    )
    return (
        f"{MEMORY_SECTION_TITLE} (Long-Term Memories)\n"
        f"已记住的关键业务事实与用户偏好：\n{mem_text}{extra_hint}\n"
    )


def _render_guidelines(guidelines: Sequence[LearnedGuideline]) -> str:
    omitted_count = max(0, len(guidelines) - MAX_INJECTED_GUIDELINES)
    displayed = list(guidelines[-MAX_INJECTED_GUIDELINES:])
    guideline_lines = [
        f"- **[准则 {index + 1}]**: {guideline.instruction}"
        + (f" （背景: {guideline.reason}）" if guideline.reason else "")
        for index, guideline in enumerate(displayed)
    ]
    extra_hint = (
        f"\n*(已注入最近 {MAX_INJECTED_GUIDELINES} 条准则，另有 {omitted_count} 条较早准则；"
        "需要完整清单时调用 `list_learned_guidelines()`)*"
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
    displayed = list(skills[:MAX_INJECTED_SCRIPT_SKILLS])
    skills_text = "\n".join(
        f"- `{skill.name}`: {skill.description} "
        f"(入参: {json.dumps(skill.input_schema, ensure_ascii=False)})"
        for skill in displayed
    )
    extra_hint = (
        f"\n*(当前只注入前 {MAX_INJECTED_SCRIPT_SKILLS} 项技能，完整清单可调用 "
        "`list_script_skills()`)*"
        if len(skills) > MAX_INJECTED_SCRIPT_SKILLS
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
