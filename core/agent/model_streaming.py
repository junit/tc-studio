"""Cancellation-aware OpenAI-compatible model streaming."""

from __future__ import annotations

import threading
from contextlib import suppress
from typing import Any

from smolagents import OpenAIServerModel
from smolagents.models import (
    ChatMessage,
    ChatMessageStreamDelta,
    ChatMessageToolCallStreamDelta,
    TokenUsage,
    remove_content_after_stop_sequences,
)

from ..runtime_context import runtime_capability_cancelled


def check_model_cancellation() -> None:
    cancelled = runtime_capability_cancelled.get()
    if cancelled and cancelled():
        raise RuntimeError("模型请求已取消")


class RobustStreamingOpenAIServerModel(OpenAIServerModel):
    """支持推理链流式输出、取消和提供商降级的模型包装器。"""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._response_lock = threading.Lock()
        self._active_responses: dict[int, Any] = {}
        self._cancelled = threading.Event()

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
        content = response.choices[0].message.content
        if stop_sequences is not None and not self.supports_stop_parameter:
            content = remove_content_after_stop_sequences(content, stop_sequences)
        return ChatMessage(
            role=response.choices[0].message.role,
            content=content,
            tool_calls=response.choices[0].message.tool_calls,
            raw=response,
            token_usage=TokenUsage(
                input_tokens=response.usage.prompt_tokens,
                output_tokens=response.usage.completion_tokens,
            ),
        )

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
        except Exception:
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
            for event in stream_response:
                self._check_cancelled()
                if getattr(event, "usage", None):
                    yield ChatMessageStreamDelta(
                        content="",
                        token_usage=TokenUsage(
                            input_tokens=event.usage.prompt_tokens,
                            output_tokens=event.usage.completion_tokens,
                        ),
                    )
                if getattr(event, "choices", None) and len(event.choices) > 0:
                    choice = event.choices[0]
                    if choice.delta:
                        reasoning = getattr(choice.delta, "reasoning_content", None)
                        content = choice.delta.content
                        if reasoning:
                            if not in_reasoning:
                                yield ChatMessageStreamDelta(content="<think>")
                                in_reasoning = True
                            yield ChatMessageStreamDelta(content=reasoning)
                        if content:
                            if in_reasoning:
                                yield ChatMessageStreamDelta(content="</think>")
                                in_reasoning = False
                            yield ChatMessageStreamDelta(
                                content=content,
                                tool_calls=[
                                    ChatMessageToolCallStreamDelta(
                                        index=delta.index,
                                        id=delta.id,
                                        type=delta.type,
                                        function=delta.function,
                                    )
                                    for delta in choice.delta.tool_calls
                                ]
                                if choice.delta.tool_calls
                                else None,
                            )
            if in_reasoning:
                yield ChatMessageStreamDelta(content="</think>")
        finally:
            with self._response_lock:
                self._active_responses.pop(id(stream_response), None)
            self._close_response(stream_response)


__all__ = ["RobustStreamingOpenAIServerModel", "check_model_cancellation"]
