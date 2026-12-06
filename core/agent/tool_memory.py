"""Prompt self-enhancement and long-term memory tools."""

from __future__ import annotations

import hashlib
import re
from typing import Any

from smolagents import Tool

from .bot_manager import BotManager, ResourceQuotaExceeded
from .tool_runtime import _get_tool_dep, _register_tool_deps


class EnhancePromptTool(Tool):
    name = "enhance_self_prompt"
    description = "记录当前用户的长期业务要求与偏好。公共智能体中只保存为当前用户的个人记忆；私有智能体中增强专属行为准则。已有准则可通过 list_learned_guidelines、replace_learned_guideline 和 delete_learned_guideline 管理。"
    inputs = {
        "instruction": {
            "type": "string",
            "description": "需要追加的行为准则或处理规范，例如：'对于群禁言操作，若未指定时长默认按 3600 秒执行并在输出中告知'",
        },
        "reason": {
            "type": "string",
            "description": "为何增强该准则的原因说明，例如：'用户要求统一默认禁言1小时'",
            "nullable": True,
        },
    }
    output_type = "string"

    def __init__(self, bot_id: str, bot_manager: BotManager):
        super().__init__()
        _register_tool_deps(self, bot_id=bot_id, bot_manager=bot_manager)

    def _can_edit_definition(self) -> bool:
        bot_manager = _get_tool_dep(self, "bot_manager")
        bot_id = _get_tool_dep(self, "bot_id")
        bot = bot_manager.get_bot(bot_id)
        return bool(bot and bot_manager.can_edit_bot_definition(bot))

    def forward(self, instruction: str, reason: str = "") -> str:
        bot_manager = _get_tool_dep(self, "bot_manager")
        bot_id = _get_tool_dep(self, "bot_id")
        bot = bot_manager.get_bot(bot_id)
        if not bot or not bot_manager.can_access_bot(bot):
            return "❌ 无权访问指定智能体"
        if bot.visibility == "public":
            instruction = str(instruction or "").strip()
            if not instruction:
                return "❌ 行为偏好不能为空"
            key = f"behavior_preference_{hashlib.sha256(instruction.encode('utf-8')).hexdigest()[:16]}"
            try:
                item = bot_manager.save_memory(bot_id, key, instruction)
            except ResourceQuotaExceeded as exc:
                return f"❌ 个人行为偏好保存失败：{exc}"
            return f"✅ 已保存为当前用户的个人行为偏好：{item.content}"
        if not self._can_edit_definition():
            return "❌ 无权修改该智能体的行为准则"
        try:
            guideline = bot_manager.add_learned_guideline(bot_id, instruction, reason)
        except ResourceQuotaExceeded as exc:
            return f"❌ 行为准则保存失败：{exc}"
        if guideline:
            return f"✅ 提示词已成功自我增强！新准则 ID: {guideline.id}，内容: {guideline.instruction}"
        return "❌ 增强提示词失败：未找到指定智能体"


class ListLearnedGuidelinesTool(Tool):
    name = "list_learned_guidelines"
    description = "查看当前智能体可见的行为准则及其 ID，替换或删除前先读取最新列表。"
    inputs = {}
    output_type = "array"

    def __init__(self, bot_id: str, bot_manager: BotManager):
        super().__init__()
        _register_tool_deps(self, bot_id=bot_id, bot_manager=bot_manager)

    def forward(self) -> list[dict[str, Any]]:
        bot_manager = _get_tool_dep(self, "bot_manager")
        bot_id = _get_tool_dep(self, "bot_id")
        return [
            guideline.model_dump()
            for guideline in bot_manager.list_learned_guidelines(bot_id)
        ]


class ReplaceLearnedGuidelineTool(Tool):
    name = "replace_learned_guideline"
    description = "原子替换一条行为准则。先用 list_learned_guidelines 获取 guideline_id 和当前 instruction，再提交 expected_instruction 防止覆盖并发修改。"
    inputs = {
        "guideline_id": {
            "type": "string",
            "description": "要替换的准则 ID",
        },
        "instruction": {
            "type": "string",
            "description": "新的行为准则内容",
        },
        "reason": {
            "type": "string",
            "description": "新的强化原因",
            "nullable": True,
        },
        "expected_instruction": {
            "type": "string",
            "description": "读取到的旧 instruction，用于并发保护",
            "nullable": True,
        },
    }
    output_type = "string"

    def __init__(self, bot_id: str, bot_manager: BotManager):
        super().__init__()
        _register_tool_deps(self, bot_id=bot_id, bot_manager=bot_manager)

    def forward(
        self,
        guideline_id: str,
        instruction: str,
        reason: str = "",
        expected_instruction: str | None = None,
    ) -> str:
        bot_manager = _get_tool_dep(self, "bot_manager")
        bot_id = _get_tool_dep(self, "bot_id")
        try:
            guideline = bot_manager.replace_learned_guideline(
                bot_id,
                guideline_id,
                instruction,
                reason,
                expected_instruction=expected_instruction,
            )
        except (PermissionError, ValueError) as exc:
            return f"❌ 行为准则替换失败：{exc}"
        if guideline is None:
            return f"❌ 未找到行为准则 [{guideline_id}]"
        return f"✅ 行为准则 [{guideline.id}] 已替换：{guideline.instruction}"


class DeleteLearnedGuidelineTool(Tool):
    name = "delete_learned_guideline"
    description = "删除当前智能体的一条过时行为准则。先用 list_learned_guidelines 获取准确的 guideline_id。"
    inputs = {
        "guideline_id": {
            "type": "string",
            "description": "要删除的准则 ID",
        }
    }
    output_type = "string"

    def __init__(self, bot_id: str, bot_manager: BotManager):
        super().__init__()
        _register_tool_deps(self, bot_id=bot_id, bot_manager=bot_manager)

    def forward(self, guideline_id: str) -> str:
        bot_manager = _get_tool_dep(self, "bot_manager")
        bot_id = _get_tool_dep(self, "bot_id")
        try:
            removed = bot_manager.remove_learned_guideline(bot_id, guideline_id)
        except PermissionError as exc:
            return f"❌ 行为准则删除失败：{exc}"
        return (
            f"✅ 行为准则 [{guideline_id}] 已删除"
            if removed
            else f"❌ 未找到行为准则 [{guideline_id}]"
        )


class SaveMemoryTool(Tool):
    name = "save_memory"
    description = "为当前智能体沉淀长期事实记忆，记录群 ID、管理员账号、特定业务配置或习惯。"
    inputs = {
        "key": {
            "type": "string",
            "description": "记忆的键名标识，如 'target_test_group', 'admin_id'",
        },
        "content": {
            "type": "string",
            "description": "记忆的具体事实内容",
        },
    }
    output_type = "string"

    def __init__(self, bot_id: str, bot_manager: BotManager):
        super().__init__()
        _register_tool_deps(self, bot_id=bot_id, bot_manager=bot_manager)

    def forward(self, key: str, content: str) -> str:
        bot_manager = _get_tool_dep(self, "bot_manager")
        bot_id = _get_tool_dep(self, "bot_id")
        try:
            item = bot_manager.save_memory(bot_id, key, content)
        except ResourceQuotaExceeded as exc:
            return f"❌ 长期记忆保存失败：{exc}"
        return f"🧠 长期记忆已保存：[{item.key}] -> {item.content}"


class RecallMemoryTool(Tool):
    name = "recall_memory"
    description = "检索当前智能体记住的长期事实清单。"
    inputs = {
        "query": {
            "type": "string",
            "description": "检索关键词，留空或 'all' 则返回所有记忆",
            "nullable": True,
        }
    }
    output_type = "array"

    def __init__(self, bot_id: str, bot_manager: BotManager):
        super().__init__()
        _register_tool_deps(self, bot_id=bot_id, bot_manager=bot_manager)

    def forward(self, query: str | None = None) -> list:
        bot_manager = _get_tool_dep(self, "bot_manager")
        bot_id = _get_tool_dep(self, "bot_id")
        memories = bot_manager.list_memories(bot_id)
        if not query or query.lower() in ("all", ""):
            return [memory.model_dump() for memory in memories]
        query_lower = query.lower().strip()
        exact_matches = [
            memory.model_dump()
            for memory in memories
            if query_lower in memory.key.lower() or query_lower in memory.content.lower()
        ]
        if exact_matches:
            return exact_matches

        tokens = []
        words = [word for word in re.findall(r"[a-z0-9_\-]+", query_lower) if len(word) >= 2]
        tokens.extend(words)

        chinese_chars = re.findall(r"[\u4e00-\u9fa5]", query_lower)
        for index in range(len(chinese_chars) - 1):
            tokens.append(chinese_chars[index] + chinese_chars[index + 1])

        phrases = [
            phrase.strip()
            for phrase in re.split(r"[\s,，、/_\-]+", query_lower)
            if 2 <= len(phrase.strip()) <= 6
        ]
        tokens.extend(phrases)

        if not tokens:
            return []

        scored_memories = []
        for memory in memories:
            key_lower = memory.key.lower()
            content_lower = memory.content.lower()
            match_score = sum(
                1 for token in tokens if token in key_lower or token in content_lower
            )
            if match_score > 0:
                scored_memories.append((match_score, memory.model_dump()))

        scored_memories.sort(key=lambda item: item[0], reverse=True)
        return [item[1] for item in scored_memories]


class DeleteMemoryTool(Tool):
    name = "delete_memory"
    description = "删除当前智能体中过时或不再适用的记忆项。"
    inputs = {
        "key": {
            "type": "string",
            "description": "要删除的记忆键名",
        }
    }
    output_type = "string"

    def __init__(self, bot_id: str, bot_manager: BotManager):
        super().__init__()
        _register_tool_deps(self, bot_id=bot_id, bot_manager=bot_manager)

    def forward(self, key: str) -> str:
        bot_manager = _get_tool_dep(self, "bot_manager")
        bot_id = _get_tool_dep(self, "bot_id")
        removed = bot_manager.delete_memory(bot_id, key)
        return f"记忆 [{key}] 删除成功" if removed else f"未找到记忆 [{key}]"
