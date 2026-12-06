"""Formatting and sanitization for model execution output."""

from __future__ import annotations

import ast
import json
import logging
import re
from typing import Any

from smolagents.utils import AgentParsingError


logger = logging.getLogger("tim.agent.response_formatting")


def extract_clean_thought(raw_text: str) -> str:
    """从模型原始输出中抽取纯净的思维链内容。"""
    if not raw_text:
        return ""
    text = str(raw_text).strip()
    think_match = re.search(
        r"<think>([\s\S]*?)(?:</think>|$)",
        text,
        re.IGNORECASE,
    )
    if think_match:
        return think_match.group(1).strip()

    thought_lines = []
    for line in text.split("\n"):
        if line.strip().startswith("```"):
            break
        thought_lines.append(line)
    thought = "\n".join(thought_lines).strip()
    for prefix in ["thought:", "思考:", "思考：", "思维链:", "思维链："]:
        if thought.lower().startswith(prefix):
            return thought[len(prefix) :].strip()
    return thought


def clean_final_answer(raw_answer: str) -> tuple[str, str]:
    """清洗最终回复并剥离模型协议残留。"""
    if not raw_answer:
        return "", ""
    text = str(raw_answer).strip()
    extracted_thought = ""

    think_match = re.search(r"<think>([\s\S]*?)</think>", text, re.IGNORECASE)
    if think_match:
        extracted_thought = think_match.group(1).strip()
        text = re.sub(
            r"<think>[\s\S]*?</think>",
            "",
            text,
            flags=re.IGNORECASE,
        ).strip()
    elif "<think>" in text:
        parts = text.split("<think>", 1)
        text = parts[0].strip()
        extracted_thought = parts[1].strip()

    text = re.sub(r"Calling tools:\s*\[[\s\S]*?\]\s*", "", text).strip()
    text = re.sub(
        r"<｜｜DSML｜｜\s*calls>[\s\S]*?(?:</invoke>|$)",
        "",
        text,
    ).strip()
    text = re.sub(
        r"<parameter name=[\"\']code[\"\']>[\s\S]*?</parameter>",
        "",
        text,
    ).strip()

    def replace_code_block(match: re.Match[str]) -> str:
        code = match.group(1).strip()
        if not code:
            return ""
        return f"\n```python\n{code}\n```\n"

    text = re.sub(
        r"<code>\s*([\s\S]*?)\s*</code>",
        replace_code_block,
        text,
        flags=re.IGNORECASE,
    ).strip()
    return text, extracted_thought


def is_code_parsing_error(raw_observation: Any) -> bool:
    """识别代码块格式错误导致的自动重试。"""
    if isinstance(raw_observation, AgentParsingError):
        return True
    lowered = str(raw_observation or "").lower()
    return (
        "error in code parsing" in lowered
        and ("regex pattern" in lowered or "code snippet is invalid" in lowered)
    )


def format_execution_observation(
    raw_observation: Any,
    step_num: int = 1,
) -> str:
    """将沙箱执行输出格式化为结构化 Markdown。"""
    empty_notice = (
        "> ℹ️ **脚本执行成功，无标准输出**\n\n"
        "*(代码已在沙箱中正常执行完成。若需在卡片中查看接口返回或计算结果，"
        "可在脚本中调用 `print(...)` 输出)*"
    )

    if raw_observation is None:
        return empty_notice
    if is_code_parsing_error(raw_observation):
        return (
            "> ℹ️ **模型输出格式纠错重试**\n\n"
            "模型本步未按 `<code>` 代码块格式输出，系统已自动提示模型修正格式并重试。"
        )

    text = str(raw_observation).strip()
    if text.startswith("Print outputs:\n"):
        text = text[len("Print outputs:\n") :].strip()
    elif text.startswith("Print outputs:"):
        text = text[len("Print outputs:") :].strip()
    if not text or text == "None":
        return empty_notice

    formatted_data = None
    if (text.startswith("{") and text.endswith("}")) or (
        text.startswith("[") and text.endswith("]")
    ):
        try:
            formatted_data = json.dumps(
                json.loads(text),
                indent=2,
                ensure_ascii=False,
            )
        except Exception:
            try:
                parsed = ast.literal_eval(text)
                if isinstance(parsed, (dict, list)):
                    formatted_data = json.dumps(
                        parsed,
                        indent=2,
                        ensure_ascii=False,
                    )
            except Exception as fallback_error:
                logger.debug(
                    "Fallback observation parsing failed: %s",
                    fallback_error,
                )

    if formatted_data:
        return f"```json\n{formatted_data}\n```"
    if any(
        marker in text.lower()
        for marker in ["traceback", "error:", "exception:", "failed"]
    ):
        return f"> ⚠️ **沙箱执行告警 / 异常**\n\n```text\n{text}\n```"
    return f"```bash\n{text}\n```"


__all__ = [
    "clean_final_answer",
    "extract_clean_thought",
    "format_execution_observation",
    "is_code_parsing_error",
]
