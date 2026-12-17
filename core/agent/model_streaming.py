"""Cancellation-aware OpenAI-compatible model streaming."""

from __future__ import annotations

import json
import logging
import re
import threading
import uuid
from collections.abc import Iterator
from contextlib import suppress
from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any

from smolagents import OpenAIServerModel
from smolagents.models import (
    REMOVE_PARAMETER,
    ChatMessage,
    ChatMessageStreamDelta,
    ChatMessageToolCallStreamDelta,
    TokenUsage,
    remove_content_after_stop_sequences,
)

from ..runtime_context import runtime_capability_cancelled
from .model_parsing import strip_think_content


logger = logging.getLogger("tim.agent.model_streaming")

DEFAULT_MAX_REASONING_CHARS = 24_000
DEFAULT_MAX_CONTENT_CHARS = 64_000
DEFAULT_REPEAT_WINDOW_CHARS = 4_096

_OPEN_THINK_RE = re.compile(r"<think>", re.IGNORECASE)
_CLOSE_THINK_RE = re.compile(r"</think>", re.IGNORECASE)
_STRAY_THINK_TAG_RE = re.compile(r"</?think>", re.IGNORECASE)
_THINK_TAG_CANDIDATES = ("<think>", "</think>")
_MAX_THINK_TAG_PREFIX = max(len(t) for t in _THINK_TAG_CANDIDATES) - 1
_REASONING_TOOL_CALL_RE = re.compile(r"Calling tools:\s*\[\s*\{['\"]id['\"]\s*:")


def _trailing_prefix_len(buf: str, candidates: tuple[str, ...] | list[str], *, case_insensitive: bool = False) -> int:
    max_len = max((len(c) for c in candidates), default=0) - 1
    if max_len <= 0 or not buf:
        return 0
    hay = buf.lower() if case_insensitive else buf
    targets = [c.lower() for c in candidates] if case_insensitive else list(candidates)
    limit = min(len(hay), max_len)
    for k in range(limit, 0, -1):
        suffix = hay[-k:]
        if any(target.startswith(suffix) for target in targets):
            return k
    return 0


def _has_repetition_loop(tail: str) -> bool:
    """Detect short- or medium-period repetition loops at the end of a stream tail."""
    tail_len = len(tail)
    if tail_len < 72:
        return False

    needle = tail[-12:]
    search_end = tail_len - 12
    for _ in range(32):
        if search_end < 12:
            break
        pos = tail.rfind(needle, 0, search_end)
        if pos == -1:
            break
        period = tail_len - 12 - pos
        if period > 1500:
            break
        if period >= 12:
            required_repeats = 6 if period <= 120 else 3
            if tail_len >= period * required_repeats:
                unit = tail[-period:]
                if any(ch.isalnum() for ch in unit):
                    compact = re.sub(r"\s+", "", unit)
                    if len(set(compact)) >= 4 and tail.endswith(unit * required_repeats):
                        return True
        search_end = pos + 11
    return False


class _TagStripFilter:
    """Incrementally strip literal <think> / </think> tags across stream chunks."""

    def __init__(self) -> None:
        self._pending = ""

    def feed(self, chunk: str) -> str:
        if not chunk:
            return ""
        buf = self._pending + chunk
        while True:
            cleaned = _STRAY_THINK_TAG_RE.sub("", buf)
            if cleaned == buf:
                break
            buf = cleaned

        hold = 0
        max_check = min(len(buf), _MAX_THINK_TAG_PREFIX)
        lowered = buf.lower()
        for k in range(max_check, 0, -1):
            suffix = lowered[-k:]
            if any(tag.startswith(suffix) for tag in _THINK_TAG_CANDIDATES):
                hold = k
                break

        if hold > 0:
            self._pending = buf[-hold:]
            return buf[:-hold]
        self._pending = ""
        return buf

    def flush(self) -> str:
        rem = self._pending
        self._pending = ""
        return rem


class _InlineThinkSplitter:
    """Incrementally route inline <think>...</think> segments out of delta.content."""

    def __init__(self) -> None:
        self._pending = ""
        self._in_think = False

    def feed(self, chunk: str) -> tuple[str, str]:
        if not chunk:
            return "", ""
        buf = self._pending + chunk
        self._pending = ""
        reasoning_parts: list[str] = []
        content_parts: list[str] = []

        while buf:
            if self._in_think:
                close_match = _CLOSE_THINK_RE.search(buf)
                if close_match:
                    if close_match.start() > 0:
                        reasoning_parts.append(buf[: close_match.start()])
                    self._in_think = False
                    buf = buf[close_match.end() :]
                    continue
                hold = _trailing_prefix_len(buf, ("</think>",), case_insensitive=True)
                if hold > 0:
                    if len(buf) > hold:
                        reasoning_parts.append(buf[:-hold])
                    self._pending = buf[-hold:]
                else:
                    reasoning_parts.append(buf)
                break

            open_match = _OPEN_THINK_RE.search(buf)
            if open_match:
                if open_match.start() > 0:
                    content_parts.append(buf[: open_match.start()])
                self._in_think = True
                buf = buf[open_match.end() :]
                continue
            hold = _trailing_prefix_len(buf, ("<think>",), case_insensitive=True)
            if hold > 0:
                if len(buf) > hold:
                    content_parts.append(buf[:-hold])
                self._pending = buf[-hold:]
            else:
                content_parts.append(buf)
            break

        return "".join(reasoning_parts), "".join(content_parts)

    def flush(self) -> tuple[str, str]:
        rem = self._pending
        self._pending = ""
        if not rem:
            return "", ""
        if self._in_think:
            return rem, ""
        return "", rem


@dataclass
class NativeToolCall:
    """Completed tool call returned by an OpenAI-compatible model."""

    id: str
    name: str
    arguments: str


@dataclass
class NativeToolCallDelta:
    """Incremental tool call delta yielded while streaming native responses."""

    index: int
    id: str | None = None
    name: str | None = None
    arguments: str | None = None


@dataclass
class NativeStreamDelta:
    """Single streaming chunk for NativeToolCallingAgent."""

    reasoning: str = ""
    content: str = ""
    tool_calls: list[NativeToolCallDelta] | None = None
    token_usage: TokenUsage | None = None


@dataclass
class NativeModelResponse:
    """Non-streaming completion result for NativeToolCallingAgent."""

    content: str = ""
    reasoning: str = ""
    tool_calls: list[NativeToolCall] = field(default_factory=list)
    token_usage: TokenUsage = field(default_factory=lambda: TokenUsage(0, 0))


class _StopSequenceFilter:
    """Client-side stop_sequences guard that ignores matches inside <think>...</think>."""

    def __init__(self, stop_sequences: list[str] | None) -> None:
        self._stops = [s for s in (stop_sequences or []) if s]
        self._pending = ""
        self._in_think = False

    def feed(self, chunk: str) -> tuple[str, bool]:
        if not chunk:
            return "", False
        if not self._stops:
            return chunk, False

        buf = self._pending + chunk
        self._pending = ""
        out_parts: list[str] = []

        while buf:
            if self._in_think:
                close_match = _CLOSE_THINK_RE.search(buf)
                if close_match:
                    out_parts.append(buf[: close_match.end()])
                    self._in_think = False
                    buf = buf[close_match.end() :]
                    continue
                hold = _trailing_prefix_len(buf, ("</think>",), case_insensitive=True)
                if hold > 0:
                    out_parts.append(buf[:-hold])
                    self._pending = buf[-hold:]
                else:
                    out_parts.append(buf)
                break

            open_match = _OPEN_THINK_RE.search(buf)
            open_pos = open_match.start() if open_match else None

            earliest_stop: int | None = None
            for stop in self._stops:
                idx = buf.find(stop)
                if idx != -1 and (earliest_stop is None or idx < earliest_stop):
                    earliest_stop = idx

            if earliest_stop is not None and (open_pos is None or earliest_stop < open_pos):
                out_parts.append(buf[:earliest_stop])
                self._pending = ""
                return "".join(out_parts), True

            if open_match is not None:
                out_parts.append(buf[: open_match.end()])
                self._in_think = True
                buf = buf[open_match.end() :]
                continue

            hold_stop = _trailing_prefix_len(buf, self._stops, case_insensitive=False)
            hold_think = _trailing_prefix_len(buf, ("<think>",), case_insensitive=True)
            hold = max(hold_stop, hold_think)
            if hold > 0:
                out_parts.append(buf[:-hold])
                self._pending = buf[-hold:]
            else:
                out_parts.append(buf)
            break

        return "".join(out_parts), False

    def flush(self) -> str:
        rem = self._pending
        self._pending = ""
        return rem


def _sanitize_assistant_messages(messages: Any) -> Any:
    if not isinstance(messages, list):
        return messages
    sanitized_messages = []
    for msg in messages:
        if not isinstance(msg, dict) or msg.get("role") != "assistant":
            sanitized_messages.append(msg)
            continue

        content = msg.get("content")
        if isinstance(content, str):
            lowered = content.lower()
            if "<think" in lowered or "</think>" in lowered:
                updated = dict(msg)
                updated["content"] = strip_think_content(content)
                sanitized_messages.append(updated)
            else:
                sanitized_messages.append(msg)
        elif isinstance(content, list):
            changed = False
            new_parts = []
            for part in content:
                if (
                    isinstance(part, dict)
                    and part.get("type") == "text"
                    and isinstance(part.get("text"), str)
                ):
                    text = part["text"]
                    lowered = text.lower()
                    if "<think" in lowered or "</think>" in lowered:
                        changed = True
                        cleaned = strip_think_content(text)
                        if cleaned:
                            new_part = dict(part)
                            new_part["text"] = cleaned
                            new_parts.append(new_part)
                        continue
                new_parts.append(part)
            if changed:
                updated = dict(msg)
                if not new_parts and not msg.get("tool_calls"):
                    new_parts = [{"type": "text", "text": ""}]
                updated["content"] = new_parts
                sanitized_messages.append(updated)
            else:
                sanitized_messages.append(msg)
        else:
            sanitized_messages.append(msg)
    return sanitized_messages


def check_model_cancellation() -> None:
    cancelled = runtime_capability_cancelled.get()
    if cancelled and cancelled():
        raise RuntimeError("模型请求已取消")


class RobustStreamingOpenAIServerModel(OpenAIServerModel):
    """支持推理链流式输出、取消和提供商降级的模型包装器。"""

    def __init__(self, *args, **kwargs):
        self._max_reasoning_chars = int(
            kwargs.pop("max_reasoning_chars", DEFAULT_MAX_REASONING_CHARS)
        )
        self._max_content_chars = int(
            kwargs.pop("max_content_chars", DEFAULT_MAX_CONTENT_CHARS)
        )
        super().__init__(*args, **kwargs)
        self._response_lock = threading.Lock()
        self._active_responses: dict[int, Any] = {}
        self._cancelled = threading.Event()

    def _prepare_completion_kwargs(self, *args, **kwargs):
        completion_kwargs = super()._prepare_completion_kwargs(*args, **kwargs)
        if "messages" in completion_kwargs:
            completion_kwargs["messages"] = _sanitize_assistant_messages(
                completion_kwargs["messages"]
            )
        return completion_kwargs

    def _prepare_native_completion_kwargs(
        self,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | dict[str, Any] | None = "auto",
        **kwargs: Any,
    ) -> dict[str, Any]:
        cleaned_messages = _sanitize_assistant_messages(deepcopy(list(messages)))
        completion_kwargs: dict[str, Any] = {
            "model": self.model_id,
            "messages": cleaned_messages,
        }
        if tools:
            completion_kwargs["tools"] = list(tools)
            if tool_choice is not None:
                completion_kwargs["tool_choice"] = tool_choice
        completion_kwargs.update(kwargs)
        for kwarg_name, kwarg_value in self.kwargs.items():
            if kwarg_value is REMOVE_PARAMETER:
                completion_kwargs.pop(kwarg_name, None)
            else:
                completion_kwargs[kwarg_name] = kwarg_value
        return completion_kwargs

    @staticmethod
    def _extract_native_tool_calls(raw_tool_calls: Any) -> list[NativeToolCall]:
        parsed: list[NativeToolCall] = []
        for idx, tc in enumerate(raw_tool_calls or []):
            if isinstance(tc, dict):
                tc_id = tc.get("id")
                fn = tc.get("function") or {}
                name = fn.get("name") or tc.get("name") or ""
                arguments = fn.get("arguments")
            else:
                tc_id = getattr(tc, "id", None)
                fn = getattr(tc, "function", None)
                name = getattr(fn, "name", None) or getattr(tc, "name", None) or ""
                arguments = getattr(fn, "arguments", None)
            if arguments is None:
                arguments = "{}"
            elif isinstance(arguments, (dict, list)):
                arguments = json.dumps(arguments, ensure_ascii=False)
            elif not isinstance(arguments, str):
                arguments = str(arguments)
            parsed.append(
                NativeToolCall(
                    id=str(tc_id or f"call_{idx}_{uuid.uuid4().hex[:8]}"),
                    name=str(name),
                    arguments=arguments,
                )
            )
        return parsed

    @staticmethod
    def _convert_native_tool_call_deltas(
        tool_calls: Any,
    ) -> list[NativeToolCallDelta] | None:
        if not tool_calls:
            return None
        deltas: list[NativeToolCallDelta] = []
        for idx, delta in enumerate(tool_calls):
            if isinstance(delta, dict):
                fn = delta.get("function") or {}
                deltas.append(
                    NativeToolCallDelta(
                        index=int(delta.get("index", idx) or 0),
                        id=delta.get("id"),
                        name=fn.get("name"),
                        arguments=fn.get("arguments"),
                    )
                )
            else:
                fn = getattr(delta, "function", None)
                deltas.append(
                    NativeToolCallDelta(
                        index=int(getattr(delta, "index", idx) or 0),
                        id=getattr(delta, "id", None),
                        name=getattr(fn, "name", None) if fn is not None else None,
                        arguments=getattr(fn, "arguments", None) if fn is not None else None,
                    )
                )
        return deltas

    def generate_native(
        self,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | dict[str, Any] | None = "auto",
        **kwargs: Any,
    ) -> NativeModelResponse:
        self._check_cancelled()
        completion_kwargs = self._prepare_native_completion_kwargs(
            messages=messages,
            tools=tools,
            tool_choice=tool_choice,
            **kwargs,
        )
        self._apply_rate_limit()
        response = self.retryer(self._request_completion, **completion_kwargs)
        self._check_cancelled()
        choices = getattr(response, "choices", None)
        if not choices:
            raise RuntimeError("模型返回为空（缺少 choices）")
        message = choices[0].message
        raw_reasoning = _STRAY_THINK_TAG_RE.sub(
            "", getattr(message, "reasoning_content", None) or ""
        )
        splitter = _InlineThinkSplitter()
        inline_r, visible_c = splitter.feed(getattr(message, "content", None) or "")
        rem_r, rem_c = splitter.flush()
        usage = getattr(response, "usage", None)
        return NativeModelResponse(
            content=visible_c + rem_c,
            reasoning=raw_reasoning + inline_r + rem_r,
            tool_calls=self._extract_native_tool_calls(
                getattr(message, "tool_calls", None)
            ),
            token_usage=TokenUsage(
                input_tokens=int(getattr(usage, "prompt_tokens", None) or 0),
                output_tokens=int(getattr(usage, "completion_tokens", None) or 0),
            ),
        )

    def generate_native_stream(
        self,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | dict[str, Any] | None = "auto",
        **kwargs: Any,
    ) -> Iterator[NativeStreamDelta]:
        self._check_cancelled()
        completion_kwargs = self._prepare_native_completion_kwargs(
            messages=messages,
            tools=tools,
            tool_choice=tool_choice,
            **kwargs,
        )
        self._apply_rate_limit()

        try:
            stream_response = self.retryer(
                self._request_completion,
                **completion_kwargs,
                stream=True,
                stream_options={"include_usage": True},
            )
        except Exception as exc:
            status_code = getattr(exc, "status_code", None)
            if status_code not in {400, 422} and "stream_options" not in str(exc).lower():
                raise
            self._check_cancelled()
            stream_response = self.retryer(
                self._request_completion,
                **completion_kwargs,
                stream=True,
            )

        try:
            with self._response_lock:
                self._check_cancelled()
                self._active_responses[id(stream_response)] = stream_response
            aborted_early = False
            tag_filter = _TagStripFilter()
            think_splitter = _InlineThinkSplitter()
            reasoning_chars = 0
            content_chars = 0
            reasoning_tail = ""
            content_tail = ""
            reasoning_since_check = 0
            content_since_check = 0

            def _check_reasoning_breaker(piece: str) -> str | None:
                nonlocal reasoning_chars, reasoning_tail, reasoning_since_check
                reasoning_chars += len(piece)
                reasoning_tail = (reasoning_tail + piece)[-DEFAULT_REPEAT_WINDOW_CHARS:]
                reasoning_since_check += len(piece)
                if reasoning_chars > self._max_reasoning_chars:
                    return f"reasoning exceeded {self._max_reasoning_chars} chars"
                if reasoning_since_check >= 64:
                    reasoning_since_check = 0
                    if len(_REASONING_TOOL_CALL_RE.findall(reasoning_tail)) >= 2:
                        return "repeated hallucinated Calling tools block in reasoning"
                    if _has_repetition_loop(reasoning_tail):
                        return "repetition loop detected in reasoning"
                return None

            def _check_content_breaker(piece: str) -> str | None:
                nonlocal content_chars, content_tail, content_since_check
                content_chars += len(piece)
                content_tail = (content_tail + piece)[-DEFAULT_REPEAT_WINDOW_CHARS:]
                content_since_check += len(piece)
                if content_chars > self._max_content_chars:
                    return f"content exceeded {self._max_content_chars} chars"
                if content_since_check >= 64:
                    content_since_check = 0
                    if _has_repetition_loop(content_tail):
                        return "repetition loop detected in content"
                return None

            for event in stream_response:
                self._check_cancelled()
                usage = getattr(event, "usage", None)
                if usage:
                    yield NativeStreamDelta(
                        token_usage=TokenUsage(
                            input_tokens=int(getattr(usage, "prompt_tokens", None) or 0),
                            output_tokens=int(getattr(usage, "completion_tokens", None) or 0),
                        ),
                    )
                choices = getattr(event, "choices", None)
                if not choices:
                    continue
                delta = choices[0].delta
                if not delta:
                    continue
                reasoning = getattr(delta, "reasoning_content", None)
                content = getattr(delta, "content", None)
                tool_call_deltas = self._convert_native_tool_call_deltas(
                    getattr(delta, "tool_calls", None)
                )

                if reasoning:
                    cleaned_r = tag_filter.feed(reasoning)
                    if cleaned_r:
                        tripped = _check_reasoning_breaker(cleaned_r)
                        if tripped:
                            logger.warning("Aborting model stream early: %s", tripped)
                            aborted_early = True
                            break
                        yield NativeStreamDelta(reasoning=cleaned_r)

                if content:
                    rem_r = tag_filter.flush()
                    if rem_r:
                        yield NativeStreamDelta(reasoning=rem_r)
                    inline_r, visible_c = think_splitter.feed(content)
                    if inline_r:
                        tripped = _check_reasoning_breaker(inline_r)
                        if tripped:
                            logger.warning("Aborting model stream early: %s", tripped)
                            aborted_early = True
                            if tool_call_deltas:
                                yield NativeStreamDelta(tool_calls=tool_call_deltas)
                            break
                        yield NativeStreamDelta(reasoning=inline_r)
                    if visible_c:
                        tripped = _check_content_breaker(visible_c)
                        if tripped:
                            logger.warning("Aborting model stream early: %s", tripped)
                            aborted_early = True
                            if tool_call_deltas:
                                yield NativeStreamDelta(tool_calls=tool_call_deltas)
                            break
                        yield NativeStreamDelta(
                            content=visible_c,
                            tool_calls=tool_call_deltas,
                        )
                        tool_call_deltas = None

                if tool_call_deltas:
                    rem_r = tag_filter.flush()
                    if rem_r:
                        yield NativeStreamDelta(reasoning=rem_r)
                    yield NativeStreamDelta(tool_calls=tool_call_deltas)

            if not aborted_early:
                rem_r = tag_filter.flush()
                inline_rem_r, rem_c = think_splitter.flush()
                if rem_r or inline_rem_r or rem_c:
                    yield NativeStreamDelta(
                        reasoning=rem_r + inline_rem_r,
                        content=rem_c,
                    )
        finally:
            with self._response_lock:
                self._active_responses.pop(id(stream_response), None)
            self._close_response(stream_response)

    def _check_cancelled(self) -> None:
        if self._cancelled.is_set():
            raise RuntimeError("模型请求已取消")
        check_model_cancellation()

    @staticmethod
    def _close_response(response) -> None:
        close = getattr(response, "close", None)
        if close:
            with suppress(Exception):
                close()

    def cancel(self) -> None:
        """Close registered HTTP responses without waiting for provider reads."""
        with self._response_lock:
            self._cancelled.set()
            responses = list(self._active_responses.values())
            self._active_responses.clear()
        for response in responses:
            self._close_response(response)

    def _request_completion(self, **kwargs):
        self._check_cancelled()
        return self.client.chat.completions.create(**kwargs)

    def generate(
        self,
        messages,
        stop_sequences=None,
        response_format=None,
        tools_to_call_from=None,
        **kwargs,
    ):
        self._check_cancelled()
        completion_kwargs = self._prepare_completion_kwargs(
            messages=messages,
            stop_sequences=stop_sequences,
            response_format=response_format,
            tools_to_call_from=tools_to_call_from,
            model=self.model_id,
            custom_role_conversions=self.custom_role_conversions,
            convert_images_to_image_urls=True,
            **kwargs,
        )
        self._apply_rate_limit()
        response = self.retryer(self._request_completion, **completion_kwargs)
        self._check_cancelled()
        choices = getattr(response, "choices", None)
        if not choices:
            raise RuntimeError("模型返回为空（缺少 choices）")
        message = choices[0].message
        content = message.content
        if content is not None and stop_sequences is not None and not self.supports_stop_parameter:
            content = remove_content_after_stop_sequences(content, stop_sequences)
        usage = getattr(response, "usage", None)
        input_tokens = int(getattr(usage, "prompt_tokens", None) or 0)
        output_tokens = int(getattr(usage, "completion_tokens", None) or 0)
        return ChatMessage(
            role=message.role,
            content=content,
            tool_calls=message.tool_calls,
            raw=response,
            token_usage=TokenUsage(
                input_tokens=input_tokens,
                output_tokens=output_tokens,
            ),
        )

    @staticmethod
    def _convert_tool_call_deltas(tool_calls: Any) -> list[ChatMessageToolCallStreamDelta] | None:
        if not tool_calls:
            return None
        return [
            ChatMessageToolCallStreamDelta(
                index=delta.index,
                id=delta.id,
                type=delta.type,
                function=delta.function,
            )
            for delta in tool_calls
        ]

    def generate_stream(
        self,
        messages,
        stop_sequences=None,
        response_format=None,
        tools_to_call_from=None,
        **kwargs,
    ):
        self._check_cancelled()
        completion_kwargs = self._prepare_completion_kwargs(
            messages=messages,
            stop_sequences=stop_sequences,
            response_format=response_format,
            tools_to_call_from=tools_to_call_from,
            model=self.model_id,
            custom_role_conversions=self.custom_role_conversions,
            convert_images_to_image_urls=True,
            **kwargs,
        )
        self._apply_rate_limit()

        try:
            stream_response = self.retryer(
                self._request_completion,
                **completion_kwargs,
                stream=True,
                stream_options={"include_usage": True},
            )
        except Exception as exc:
            status_code = getattr(exc, "status_code", None)
            if status_code not in {400, 422} and "stream_options" not in str(exc).lower():
                raise
            self._check_cancelled()
            stream_response = self.retryer(
                self._request_completion,
                **completion_kwargs,
                stream=True,
            )

        try:
            with self._response_lock:
                self._check_cancelled()
                self._active_responses[id(stream_response)] = stream_response
            in_reasoning = False
            aborted_early = False
            tag_filter = _TagStripFilter()
            stop_filter = _StopSequenceFilter(stop_sequences)
            reasoning_chars = 0
            content_chars = 0
            reasoning_tail = ""
            content_tail = ""
            reasoning_since_check = 0
            content_since_check = 0

            for event in stream_response:
                self._check_cancelled()
                usage = getattr(event, "usage", None)
                if usage:
                    yield ChatMessageStreamDelta(
                        content="",
                        token_usage=TokenUsage(
                            input_tokens=int(getattr(usage, "prompt_tokens", None) or 0),
                            output_tokens=int(getattr(usage, "completion_tokens", None) or 0),
                        ),
                    )
                choices = getattr(event, "choices", None)
                if choices and len(choices) > 0:
                    choice = choices[0]
                    if choice.delta:
                        reasoning = getattr(choice.delta, "reasoning_content", None)
                        content = choice.delta.content
                        tool_call_deltas = self._convert_tool_call_deltas(
                            getattr(choice.delta, "tool_calls", None)
                        )
                        if reasoning:
                            cleaned_reasoning = tag_filter.feed(reasoning)
                            if cleaned_reasoning:
                                reasoning_chars += len(cleaned_reasoning)
                                reasoning_tail = (reasoning_tail + cleaned_reasoning)[
                                    -DEFAULT_REPEAT_WINDOW_CHARS:
                                ]
                                reasoning_since_check += len(cleaned_reasoning)

                                tripped_reason = None
                                if reasoning_chars > self._max_reasoning_chars:
                                    tripped_reason = (
                                        f"reasoning exceeded {self._max_reasoning_chars} chars"
                                    )
                                elif reasoning_since_check >= 64:
                                    reasoning_since_check = 0
                                    if len(_REASONING_TOOL_CALL_RE.findall(reasoning_tail)) >= 2:
                                        tripped_reason = (
                                            "repeated hallucinated Calling tools block in reasoning"
                                        )
                                    elif _has_repetition_loop(reasoning_tail):
                                        tripped_reason = "repetition loop detected in reasoning"

                                if tripped_reason:
                                    logger.warning(
                                        "Aborting model stream early: %s", tripped_reason
                                    )
                                    aborted_early = True
                                    break

                                if not in_reasoning:
                                    yield ChatMessageStreamDelta(content="<think>")
                                    in_reasoning = True
                                yield ChatMessageStreamDelta(content=cleaned_reasoning)

                        if content:
                            rem_reasoning = tag_filter.flush()
                            if rem_reasoning:
                                if not in_reasoning:
                                    yield ChatMessageStreamDelta(content="<think>")
                                    in_reasoning = True
                                yield ChatMessageStreamDelta(content=rem_reasoning)
                            if in_reasoning:
                                yield ChatMessageStreamDelta(content="</think>")
                                in_reasoning = False

                            emitted_content, hit_stop = stop_filter.feed(content)
                            if emitted_content:
                                content_chars += len(emitted_content)
                                content_tail = (content_tail + emitted_content)[
                                    -DEFAULT_REPEAT_WINDOW_CHARS:
                                ]
                                content_since_check += len(emitted_content)

                                tripped_content = None
                                if content_chars > self._max_content_chars:
                                    tripped_content = (
                                        f"content exceeded {self._max_content_chars} chars"
                                    )
                                elif content_since_check >= 64:
                                    content_since_check = 0
                                    if _has_repetition_loop(content_tail):
                                        tripped_content = "repetition loop detected in content"

                                if tripped_content:
                                    logger.warning(
                                        "Aborting model stream early: %s", tripped_content
                                    )
                                    aborted_early = True
                                    if tool_call_deltas:
                                        yield ChatMessageStreamDelta(
                                            content="",
                                            tool_calls=tool_call_deltas,
                                        )
                                    break

                                yield ChatMessageStreamDelta(
                                    content=emitted_content,
                                    tool_calls=tool_call_deltas,
                                )
                            elif tool_call_deltas:
                                yield ChatMessageStreamDelta(
                                    content="",
                                    tool_calls=tool_call_deltas,
                                )

                            if hit_stop:
                                aborted_early = True
                                break
                        elif tool_call_deltas:
                            rem_reasoning = tag_filter.flush()
                            if rem_reasoning:
                                if not in_reasoning:
                                    yield ChatMessageStreamDelta(content="<think>")
                                    in_reasoning = True
                                yield ChatMessageStreamDelta(content=rem_reasoning)
                            if in_reasoning:
                                yield ChatMessageStreamDelta(content="</think>")
                                in_reasoning = False
                            yield ChatMessageStreamDelta(
                                content="",
                                tool_calls=tool_call_deltas,
                            )

            if not aborted_early:
                if in_reasoning:
                    rem_reasoning = tag_filter.flush()
                    if rem_reasoning:
                        yield ChatMessageStreamDelta(content=rem_reasoning)
                    yield ChatMessageStreamDelta(content="</think>")
                    in_reasoning = False
                rem_content = stop_filter.flush()
                if rem_content:
                    yield ChatMessageStreamDelta(content=rem_content)
            elif in_reasoning:
                yield ChatMessageStreamDelta(content="</think>")
        finally:
            with self._response_lock:
                self._active_responses.pop(id(stream_response), None)
            self._close_response(stream_response)


__all__ = [
    "DEFAULT_MAX_CONTENT_CHARS",
    "DEFAULT_MAX_REASONING_CHARS",
    "NativeModelResponse",
    "NativeStreamDelta",
    "NativeToolCall",
    "NativeToolCallDelta",
    "RobustStreamingOpenAIServerModel",
    "check_model_cancellation",
]
