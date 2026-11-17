"""Validation and model-facing results for agent questions to the user.

The model may pause a run to ask the run initiator 1-4 multiple-choice
questions.  Everything that crosses a trust boundary is normalized here:
model-authored questions before they reach the browser, and browser-authored
answers before they reach the model.
"""

from __future__ import annotations

import re
import secrets
from typing import Any

MAX_QUESTIONS = 4
MIN_OPTIONS = 2
MAX_OPTIONS = 4
MAX_QUESTION_CHARS = 300
MAX_HEADER_CHARS = 12
MAX_LABEL_CHARS = 60
MAX_DESCRIPTION_CHARS = 200
MAX_OTHER_CHARS = 500
MAX_REPLY_CHARS = 2000
MAX_QUESTIONS_PER_RUN = 3
DEFAULT_QUESTION_TIMEOUT_SECONDS = 300.0

QUESTION_STATUSES = ("answered", "skipped", "replied", "timeout", "cancelled", "unavailable")
QUESTION_ACTIONS = ("answer", "skip", "reply")

_STATUS_MESSAGES = {
    "answered": "用户已作答，请按答案继续，不要重复询问同一问题。",
    "skipped": "用户跳过了提问。请采用最稳妥的默认方案继续，并在最终回复里说明你的假设。",
    "replied": "用户没有选择选项，而是直接回复了一段文字（见 text），请据此继续。",
    "timeout": (
        "用户在等待时间内没有作答。不要再次提问；请采用最稳妥的默认方案继续，"
        "或说明需要用户在下一条消息中补充的信息后结束本轮。"
    ),
    "cancelled": "运行已停止，提问已取消。",
    "unavailable": "当前会话无法向用户提问。请采用最稳妥的默认方案继续，并在最终回复里说明你的假设。",
}


class QuestionValidationError(ValueError):
    """The model or the browser supplied a malformed question payload."""


def _sensitive_pattern() -> re.Pattern[str]:
    # Same credential vocabulary as MCP elicitation forms; imported lazily so
    # the agent package does not load extension storage at import time.
    from core.extensions.inputs import _SENSITIVE

    return _SENSITIVE


def _clean_text(value: Any, limit: int, field: str, *, required: bool = True) -> str:
    if value is None and not required:
        return ""
    if not isinstance(value, str):
        raise QuestionValidationError(f"{field} 必须是字符串")
    text = value.strip()
    if "\0" in text:
        raise QuestionValidationError(f"{field} 包含非法字符")
    if required and not text:
        raise QuestionValidationError(f"{field} 不能为空")
    if len(text) > limit:
        raise QuestionValidationError(f"{field} 不能超过 {limit} 个字符")
    return text


def _flag(value: Any, field: str, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    raise QuestionValidationError(f"{field} 必须是布尔值")


def new_question_set_id() -> str:
    # Exposed to the browser; must not be guessable across concurrent runs.
    return f"ask_{secrets.token_urlsafe(18)}"


def normalize_questions(raw: Any) -> list[dict[str, Any]]:
    """Validate model-authored questions into the browser display contract."""
    if isinstance(raw, dict):
        raw = [raw]
    if not isinstance(raw, list) or not raw:
        raise QuestionValidationError("questions 必须是包含 1-4 个问题的列表")
    if len(raw) > MAX_QUESTIONS:
        raise QuestionValidationError(f"一次最多提出 {MAX_QUESTIONS} 个问题")
    sensitive = _sensitive_pattern()
    normalized: list[dict[str, Any]] = []
    seen_questions: set[str] = set()
    for index, item in enumerate(raw, start=1):
        if not isinstance(item, dict):
            raise QuestionValidationError(f"第 {index} 个问题必须是对象")
        question = _clean_text(item.get("question"), MAX_QUESTION_CHARS, f"第 {index} 个问题的 question")
        header = _clean_text(item.get("header"), MAX_HEADER_CHARS, f"第 {index} 个问题的 header", required=False)
        if question in seen_questions:
            raise QuestionValidationError("问题不能重复")
        seen_questions.add(question)
        if sensitive.search(question) or sensitive.search(header):
            raise QuestionValidationError(
                "不能通过提问收集密码、令牌、密钥或其他凭据；请让用户通过平台的授权或凭据配置完成"
            )
        options_raw = item.get("options")
        if not isinstance(options_raw, list) or not MIN_OPTIONS <= len(options_raw) <= MAX_OPTIONS:
            raise QuestionValidationError(f"第 {index} 个问题必须提供 {MIN_OPTIONS}-{MAX_OPTIONS} 个选项")
        options: list[dict[str, Any]] = []
        labels: set[str] = set()
        recommended_count = 0
        for option_index, option in enumerate(options_raw, start=1):
            if isinstance(option, str):
                option = {"label": option}
            if not isinstance(option, dict):
                raise QuestionValidationError(f"第 {index} 个问题的第 {option_index} 个选项必须是对象")
            label = _clean_text(option.get("label"), MAX_LABEL_CHARS, f"第 {index} 个问题的选项 label")
            key = label.casefold()
            if key in labels:
                raise QuestionValidationError(f"第 {index} 个问题的选项不能重复：{label}")
            labels.add(key)
            description = _clean_text(
                option.get("description"), MAX_DESCRIPTION_CHARS,
                f"第 {index} 个问题的选项 description", required=False,
            )
            recommended = _flag(option.get("recommended"), "recommended", False)
            recommended_count += int(recommended)
            options.append({"label": label, "description": description, "recommended": recommended})
        multi_select = _flag(item.get("multi_select"), "multi_select", False)
        if recommended_count > 1 and not multi_select:
            raise QuestionValidationError(f"第 {index} 个单选问题最多只能有一个推荐选项")
        normalized.append({
            "id": f"q{index}",
            "question": question,
            "header": header,
            "multi_select": multi_select,
            "allow_other": _flag(item.get("allow_other"), "allow_other", True),
            "options": options,
        })
    return normalized


def validate_answers(questions: list[dict[str, Any]], answers: Any) -> list[dict[str, Any]]:
    """Check browser answers against the exact questions that were asked."""
    if not isinstance(answers, list):
        raise QuestionValidationError("answers 必须是列表")
    by_id = {question["id"]: question for question in questions}
    collected: dict[str, dict[str, Any]] = {}
    for answer in answers:
        if not isinstance(answer, dict):
            raise QuestionValidationError("每个答案必须是对象")
        question_id = answer.get("question_id")
        question = by_id.get(question_id) if isinstance(question_id, str) else None
        if question is None:
            raise QuestionValidationError("答案引用了不存在的问题")
        if question_id in collected:
            raise QuestionValidationError("同一问题只能回答一次")
        selected_raw = answer.get("selected") or []
        if not isinstance(selected_raw, list) or not all(isinstance(value, str) for value in selected_raw):
            raise QuestionValidationError("selected 必须是选项文字列表")
        allowed = [option["label"] for option in question["options"]]
        selected: list[str] = []
        for value in selected_raw:
            if value not in allowed:
                raise QuestionValidationError(f"选项不存在：{value[:MAX_LABEL_CHARS]}")
            if value in selected:
                raise QuestionValidationError("同一选项不能重复选择")
            selected.append(value)
        other = _clean_text(answer.get("other"), MAX_OTHER_CHARS, "其他", required=False)
        if other and not question["allow_other"]:
            raise QuestionValidationError("该问题不接受自定义回答")
        picks = len(selected) + (1 if other else 0)
        if picks == 0:
            raise QuestionValidationError(f"问题「{question['question'][:40]}」尚未作答")
        if not question["multi_select"] and picks > 1:
            raise QuestionValidationError(f"问题「{question['question'][:40]}」只能选择一项")
        collected[question_id] = {
            "question_id": question_id,
            "question": question["question"],
            "selected": [value for value in allowed if value in selected],
            "other": other or None,
        }
    missing = [question["question"][:40] for question in questions if question["id"] not in collected]
    if missing:
        raise QuestionValidationError(f"问题「{missing[0]}」尚未作答")
    return [collected[question["id"]] for question in questions]


def validate_reply_text(text: Any) -> str:
    return _clean_text(text, MAX_REPLY_CHARS, "回复内容")


def build_tool_result(
    status: str,
    *,
    answers: list[dict[str, Any]] | None = None,
    text: str | None = None,
    message: str | None = None,
) -> dict[str, Any]:
    if status not in QUESTION_STATUSES:
        raise ValueError(f"未知提问状态：{status}")
    return {
        "status": status,
        "answers": list(answers or []) if status == "answered" else [],
        "text": text if status == "replied" else None,
        "message": message or _STATUS_MESSAGES[status],
    }


def summarize_interaction(record: dict[str, Any]) -> str:
    """One-line, model-free summary used for history and memory notes."""
    status = record.get("status")
    if status == "answered":
        parts = []
        for answer in record.get("answers") or []:
            chosen = list(answer.get("selected") or [])
            if answer.get("other"):
                chosen.append(f"其他：{answer['other']}")
            parts.append(f"{answer.get('question', '')} → {'、'.join(chosen)}")
        return "；".join(parts)
    if status == "replied":
        return f"用户直接回复：{record.get('text') or ''}"
    return {
        "skipped": "用户跳过了提问",
        "timeout": "提问超时未作答",
        "cancelled": "提问已取消",
        "unavailable": "提问不可用",
    }.get(str(status), "")
