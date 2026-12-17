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


_STREAM_THINK_TAGS = ("<think>", "</think>")
_STREAM_OUTSIDE_TAGS = ("<think>", "</think>", "<code>", "</code>", "```")
_STREAM_TAG_RE = re.compile(r"</?(?:think|code)>|```", re.IGNORECASE)
_STREAM_THINK_CLOSE_RE = re.compile(r"</?think>", re.IGNORECASE)


def _longest_suffix_prefix(buf: str, candidates: tuple[str, ...]) -> int:
    max_len = max((len(c) for c in candidates), default=0) - 1
    if max_len <= 0 or not buf:
        return 0
    lowered = buf.lower()
    limit = min(len(buf), max_len)
    for k in range(limit, 0, -1):
        suffix = lowered[-k:]
        if any(c.startswith(suffix) for c in candidates):
            return k
    return 0


class StreamThoughtSplitter:
    """Stateful stream parser that separates thought text from split tags/code blocks."""

    def __init__(self) -> None:
        self.in_think = False
        self.in_code = False
        self._code_fence = ""
        self._pending = ""

    def reset(self) -> None:
        self.in_think = False
        self.in_code = False
        self._code_fence = ""
        self._pending = ""

    def feed(self, delta: str) -> str:
        if not delta:
            return ""
        buf = self._pending + delta
        self._pending = ""
        out_parts: list[str] = []

        while buf:
            if self.in_think:
                match = _STREAM_THINK_CLOSE_RE.search(buf)
                if match:
                    out_parts.append(buf[: match.start()])
                    if match.group(0).lower() == "</think>":
                        self.in_think = False
                    buf = buf[match.end() :]
                    continue
                hold = _longest_suffix_prefix(buf, _STREAM_THINK_TAGS)
                if hold > 0:
                    out_parts.append(buf[:-hold])
                    self._pending = buf[-hold:]
                else:
                    out_parts.append(buf)
                break

            if self.in_code:
                close_token = self._code_fence or "```"
                idx = (
                    buf.lower().find(close_token)
                    if close_token == "</code>"
                    else buf.find(close_token)
                )
                if idx != -1:
                    self.in_code = False
                    self._code_fence = ""
                    buf = buf[idx + len(close_token) :]
                    continue
                hold = _longest_suffix_prefix(buf, (close_token,))
                if hold > 0:
                    self._pending = buf[-hold:]
                break

            match = _STREAM_TAG_RE.search(buf)
            if match:
                out_parts.append(buf[: match.start()])
                token = match.group(0).lower()
                if token == "<think>":
                    self.in_think = True
                elif token == "<code>":
                    self.in_code = True
                    self._code_fence = "</code>"
                elif token == "```":
                    self.in_code = True
                    self._code_fence = "```"
                buf = buf[match.end() :]
                continue

            hold = _longest_suffix_prefix(buf, _STREAM_OUTSIDE_TAGS)
            if hold > 0:
                out_parts.append(buf[:-hold])
                self._pending = buf[-hold:]
            else:
                out_parts.append(buf)
            break

        return "".join(out_parts)

    def flush(self) -> str:
        rem = self._pending
        self._pending = ""
        if self.in_code or not rem:
            return ""
        return _STREAM_TAG_RE.sub("", rem)


__all__ = [
    "StreamThoughtSplitter",
    "clean_final_answer",
    "extract_clean_thought",
    "format_execution_observation",
    "is_code_parsing_error",
]
