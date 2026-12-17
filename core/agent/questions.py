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
import unicodedata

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

# Rate-limiting algorithms are not credentials. Exempt only these complete
# terms in agent question prose; MCP elicitation forms keep their strict rule.
_TOKEN_BUCKET_TERM = re.compile(r"令牌桶|(?<![A-Za-z0-9_])token[ _-]?bucket(?![A-Za-z0-9])", re.I)

_STATUS_MESSAGES = {
    "answered": "用户已作答，请按答案继续，不要重复询问同一问题。",
    "skipped": "用户跳过了提问。请采用最稳妥的默认方案继续，并在最终回复里说明你的假设。",
    "replied": "用户没有选择选项，而是直接回复了一段文字（见 text），请据此继续。",
    "timeout": (
        "用户在等待时间内没有作答。本次运行内不要再次提问；访谈暂停，"
        "只总结已确认事实与未确认事项。如需给出方案，只能作为待确认的假设草案，"
        "不能称为定案、不能当作用户同意，也不能据此执行需要用户决策的操作。"
        "用户补答后，新一轮运行可以修正假设并通过 ask_user 继续访谈。"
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
        if any(sensitive.search(_TOKEN_BUCKET_TERM.sub("", unicodedata.normalize("NFKC", text))) for text in (question, header)):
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
            if any(sensitive.search(_TOKEN_BUCKET_TERM.sub("", unicodedata.normalize("NFKC", text))) for text in (label, description)):
                raise QuestionValidationError(
                    "不能通过提问收集密码、令牌、密钥或其他凭据；请让用户通过平台的授权或凭据配置完成"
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


def resolve_question_followup(
    history: list[dict[str, Any]], payload: dict[str, Any],
) -> tuple[str, dict[str, Any], dict[str, Any] | None]:
    """Resolve a late answer against the caller's latest persisted assistant turn.

    Keep the original timeout immutable. The new user turn records an explicit
    reference so display, memory and regeneration can distinguish a late answer
    from an answer that arrived while the original run was still waiting.
    """
    source = history[-1] if history else {}
    if source.get("role") != "assistant" or source.get("id") != payload.get("message_id"):
        raise ValueError("原提问已不是当前会话的最新结果，请刷新后继续")
    metadata = source.get("metadata") or {}
    question = next((item for item in metadata.get("interactions", [])
                     if item.get("kind") == "question" and item.get("question_id") == payload.get("question_id")), None)
    if question is None or question.get("status") != "timeout":
        raise ValueError("原提问不存在或不再接受超时补答，请刷新会话")
    answers = validate_answers(question["questions"], payload.get("answers"))
    followup = {"message_id": source["id"], "question_id": question["question_id"], "answers": answers}
    lines = []
    for index, answer in enumerate(answers, 1):
        parts = list(answer["selected"])
        if answer.get("other"):
            parts.append(f"其他：{answer['other']}")
        lines.append(f"{index}. {answer['question']}\n   → {'、'.join(parts)}")
    message = "补充回答你刚才的问题：\n" + "\n".join(lines)
    return message, followup, metadata.get("command")


QUESTION_FOLLOWUP_PROMPT = (
    "\n\n## 超时补答续接\n"
    "用户已补答原来的超时问题。本次是新的运行：此前的 timeout 和不要再次提问只适用于原运行，"
    "不禁止本次继续访谈。将这次真实回答作为依据，明确修正或替代此前不一致的假设；"
    "未回答的其他事项仍未确认。若还有待决策问题，必须调用 ask_user 展示下一批 1-4 个选项题，"
    "等待作答后再继续，不能只在 final_answer 正文中列题或把推荐项当作定案。"
    "问题有依赖时先问前提；没有待决策问题时才汇总结论。"
)


def is_interview_command(command: dict[str, Any] | None) -> bool:
    """Return True if a resolved skill command declares interview interaction mode."""
    if not isinstance(command, dict) or command.get("kind") != "skill":
        return False
    mode = command.get("interaction_mode")
    if mode is not None:
        return mode == "interview"
    # Compatibility fallback for persisted commands recorded before interaction_mode existed.
    return command.get("name") == "grilling"


def missing_interview_context(
    user_message: str, command: dict[str, Any] | None, history: list[dict[str, Any]],
    *, has_attachments: bool = False,
) -> bool:
    """Recognize a context-only continuation, scoped to this bot's history.

    A slash skill selects instructions, not a conversation in another bot.
    This narrow preflight does not infer interview subjects from old business
    reports, sandbox variables, long-term memory, or another bot's history.
    """
    if command is None:
        # Legacy guard for an unbound /grilling continuation that fell back to plain chat.
        if not re.match(r"^\s*/grilling(?::\S+)?(?=\s|$)", user_message, re.I):
            return False
    elif not is_interview_command(command):
        return False
    text = re.sub(r"^\s*/[^\s]+(?=\s|$)", "", user_message).strip()
    continuation = re.search(r"继续|接着|续接|\b(?:continue|resume)\b", text, re.I)
    reference = re.search(r"刚才|补答|上[一轮次]|第[二三四五六七八九十\d]+轮|\b(?:interview|round)\b", text, re.I)
    reference = reference or re.fullmatch(r"(?:请)?(?:继续|接着|续接)(?:访谈|采访)[。！!\s]*", text)
    if not continuation or not reference or has_attachments:
        return False
    # Explicitly supplied replacement context can start an interview here.
    if re.search(r"(?:背景|方案|主题|补答如下|我的回答|已确认)\s*[:：]\s*\S", text):
        return False
    prior = list(history)
    if prior and prior[-1].get("role") == "user" and prior[-1].get("content") == user_message:
        prior.pop()
    latest = next((item for item in reversed(prior) if item.get("role") == "assistant"), None)
    metadata = (latest or {}).get("metadata") or {}
    has_questions = any(
        item.get("kind") == "question" and item.get("questions")
        for item in metadata.get("interactions") or [] if isinstance(item, dict)
    )
    return not (
        has_questions
        and (metadata.get("execution_guard") or {}).get("reason") != "missing_interview_context"
    )


def check_interview_answer(answer: Any, interactions: list[dict[str, Any]]) -> bool:
    """Reject the grilling template's pending questions as a final answer.

    This is a narrow check of the skill's explicit question format, not a
    parser that turns arbitrary model prose into executable question payloads.
    A terminal wait outcome or an exhausted budget may legitimately summarize
    unresolved questions instead of asking again in the same run.
    """
    questions = [item for item in interactions if item.get("kind") == "question"]
    if len(questions) >= MAX_QUESTIONS_PER_RUN or any(
        item.get("status") in {"timeout", "skipped", "unavailable", "cancelled"} for item in questions
    ):
        return True
    if re.search(r"(?m)^\s*❓\s*\*{0,2}Q\d+\b", str(answer)):
        raise ValueError(
            "访谈中的待回答问题必须通过 ask_user 展示选项并等待用户回答，不能仅在 final_answer 中列题。"
            "请按依赖拆成每批 1-4 题调用 ask_user；若访谈已完成，最终只总结已确认结论。"
        )
    return True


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
