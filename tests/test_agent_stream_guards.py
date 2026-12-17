"""Regression tests for streaming loop breakers, history sanitization, and O(1) Live rendering."""

from __future__ import annotations

import json
import pytest
import httpx
import smolagents.agents as saa
from smolagents import CodeAgent
from smolagents.models import ChatMessageStreamDelta, TokenUsage

from core.agent import model_parsing
from core.agent.model_parsing import (
    install_code_parser,
    install_stream_optimizations,
    robust_parse_code_blobs,
    sanitize_step_model_output,
    strip_think_content,
)
from core.agent.model_streaming import (
    RobustStreamingOpenAIServerModel,
    _has_repetition_loop,
)
from core.agent.response_formatting import StreamThoughtSplitter


def _sse_body(chunks: list[dict]) -> str:
    return "".join(f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n" for chunk in chunks) + "data: [DONE]\n\n"


def test_prepare_completion_kwargs_strips_think_from_assistant_only():
    model = RobustStreamingOpenAIServerModel(
        model_id="deepseek-flash",
        api_base="https://model-runtime.invalid/v1",
        api_key="synthetic-key",
    )
    try:
        messages = [
            {
                "role": "user",
                "content": "请保留用户原文里的 <think>示例</think>",
            },
            {
                "role": "assistant",
                "content": "<think>内部重复思考\nCalling tools:[{'id':'call_1'}]</think>我将查询状态。\n<code>\nprint(1)\n</code>",
            },
            {
                "role": "user",
                "content": "继续",
            },
            {
                "role": "assistant",
                "content": "Calling tools:\n[{'id': 'call_1', 'type': 'function', 'function': {'name': 'python_interpreter'}}]",
            },
            {
                "role": "user",
                "content": "再查",
            },
            {
                "role": "assistant",
                "content": [
                    {"type": "text", "text": "<think>块内思考</think>正文保留"},
                    {"type": "text", "text": "未闭合残留</think>"},
                ],
            },
        ]
        prepared = model._prepare_completion_kwargs(messages=messages)
        out = prepared["messages"]

        assert "<think>示例</think>" in out[0]["content"]
        assert "<think>" not in out[1]["content"]
        assert "内部重复思考" not in out[1]["content"]
        assert "我将查询状态。" in out[1]["content"]
        assert "<code>\nprint(1)\n</code>" in out[1]["content"]
        assert "Calling tools:" in out[3]["content"]
        assert out[5]["content"] == [{"type": "text", "text": "正文保留"}, {"type": "text", "text": "未闭合残留"}]
    finally:
        model.client.close()


def test_in_stream_call_19_repetition_breaker_closes_stream_early():
    repeat_block = (
        "</code>\n"
        "Calling tools:\n"
        "[{'id': 'call_19', 'type': 'function', 'function': {'name': 'python_interpreter', "
        "'arguments': '# 15. 查询播放数据\\nr = cloud_call(\"DescribeStreamPlayInfoList\", {})'}}]</think>"
    )
    chunks = [{"choices": [{"index": 0, "delta": {"reasoning_content": "先确认时间窗口。"}}]}]
    for _ in range(50):
        chunks.append({"choices": [{"index": 0, "delta": {"reasoning_content": repeat_block}}]})
    chunks.append({"choices": [{"index": 0, "delta": {"content": "不应被消费"}}]})

    class TrackingByteStream(httpx.SyncByteStream):
        def __init__(self, lines: list[bytes]) -> None:
            self._lines = lines
            self.yielded = 0
            self.closed = False

        def __iter__(self):
            for line in self._lines:
                self.yielded += 1
                yield line

        def close(self) -> None:
            self.closed = True

    lines = [f"data: {json.dumps(c, ensure_ascii=False)}\n\n".encode("utf-8") for c in chunks]
    lines.append(b"data: [DONE]\n\n")
    byte_stream = TrackingByteStream(lines)

    def handler(_request):
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=byte_stream,
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        model = RobustStreamingOpenAIServerModel(
            model_id="deepseek-flash",
            api_base="https://model-runtime.invalid/v1",
            api_key="synthetic-key",
            client_kwargs={"http_client": client, "max_retries": 0},
        )
        deltas = list(model.generate_stream([{"role": "user", "content": "check"}]))

    full_text = "".join(d.content or "" for d in deltas)
    assert byte_stream.closed is True
    assert byte_stream.yielded < 10
    assert full_text.startswith("<think>")
    assert full_text.endswith("</think>")
    assert full_text.count("<think>") == 1
    assert full_text.count("</think>") == 1
    assert "不应被消费" not in full_text


def test_repetition_detector_catches_short_cycles_and_ignores_markdown_rules():
    assert _has_repetition_loop("</code></code>" * 10) is True
    assert _has_repetition_loop("</think></code>" * 20) is True
    assert _has_repetition_loop("-" * 200) is False
    assert _has_repetition_loop("| --- | --- | " * 20) is False
    assert _has_repetition_loop("   \n  \t  " * 30) is False


def test_client_stop_sequences_split_across_chunks_and_max_reasoning_chars():
    def stop_handler(_request):
        body = _sse_body([
            {"choices": [{"index": 0, "delta": {"content": "<code>\nprint(1)\n</code>\nCalling "}}]},
            {"choices": [{"index": 0, "delta": {"content": "tools:\n[{'id': 'call_9'}]"}}]},
            {"choices": [{"index": 0, "delta": {"content": "trailing"}}]},
        ])
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=body)

    with httpx.Client(transport=httpx.MockTransport(stop_handler)) as client:
        model = RobustStreamingOpenAIServerModel(
            model_id="deepseek-flash",
            api_base="https://model-runtime.invalid/v1",
            api_key="synthetic-key",
            client_kwargs={"http_client": client, "max_retries": 0},
        )
        deltas = list(
            model.generate_stream(
                [{"role": "user", "content": "run"}],
                stop_sequences=["Observation:", "Calling tools:"],
            )
        )
    assert "".join(d.content or "" for d in deltas) == "<code>\nprint(1)\n</code>\n"

    def max_len_handler(_request):
        chunks = [
            {"choices": [{"index": 0, "delta": {"reasoning_content": f"步骤分析_{i:04d}_无重复内容 "}}]}
            for i in range(40)
        ]
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            text=_sse_body(chunks),
        )

    with httpx.Client(transport=httpx.MockTransport(max_len_handler)) as client:
        model = RobustStreamingOpenAIServerModel(
            model_id="deepseek-flash",
            api_base="https://model-runtime.invalid/v1",
            api_key="synthetic-key",
            max_reasoning_chars=120,
            client_kwargs={"http_client": client, "max_retries": 0},
        )
        deltas = list(model.generate_stream([{"role": "user", "content": "think"}]))

    text = "".join(d.content or "" for d in deltas)
    assert text.startswith("<think>")
    assert text.endswith("</think>")
    assert len(text) <= 140


def test_stream_optimizations_avoid_per_token_agglomeration_in_code_agent(monkeypatch):
    install_code_parser()
    install_stream_optimizations()

    agglomerate_calls = 0
    real_agglomerate = model_parsing._original_agglomerate_stream_deltas

    def counting_agglomerate(deltas, *args, **kwargs):
        nonlocal agglomerate_calls
        agglomerate_calls += 1
        return real_agglomerate(deltas, *args, **kwargs)

    monkeypatch.setattr(model_parsing, "_original_agglomerate_stream_deltas", counting_agglomerate)

    class ManyDeltaModel:
        def generate_stream(self, _messages, **_kwargs):
            for _ in range(500):
                yield ChatMessageStreamDelta(content=" ")
            yield ChatMessageStreamDelta(
                content='<code>\nfinal_answer("ok")\n</code>',
                token_usage=TokenUsage(input_tokens=10, output_tokens=20),
            )

    agent = CodeAgent(
        tools=[],
        model=ManyDeltaModel(),
        stream_outputs=True,
        max_steps=2,
    )
    events = list(agent.run("say ok", stream=True))
    assert agglomerate_calls == 1
    assert any(getattr(ev, "is_final_answer", False) and ev.output == "ok" for ev in events)
    assert saa.Live is model_parsing._NoopLive


def test_robust_parse_code_blobs_prefers_outside_think_and_bounds_errors():
    install_code_parser()
    text = (
        "<think>草稿代码：\n<code>\nx = 'wrong'\n</code></think>\n"
        "正式执行：\n<code>\nx = 'right'\n</code>"
    )
    assert robust_parse_code_blobs(text, ("<code>", "</code>")) == "x = 'right'"

    only_inside = "<think><code>\nx = 'fallback'\n</code></think>"
    assert robust_parse_code_blobs(only_inside, ("<code>", "</code>")) == "x = 'fallback'"

    giant_thinking = "<think>" + ("思考垃圾" * 5000) + "</think>\n这里没有代码块: invalid syntax!"
    with pytest.raises(ValueError) as exc_info:
        robust_parse_code_blobs(giant_thinking, ("<code>", "</code>"))
    assert "思考垃圾" not in str(exc_info.value)


def test_stream_thought_splitter_handles_split_tags_and_fences():
    splitter = StreamThoughtSplitter()
    chunks = [
        "<thi",
        "nk>分析1",
        "</thi",
        "nk>准备执行\n<co",
        "de>\nprint('secret_code')\n</co",
        "de>后记\n``",
        "`python\nmore_code()\n``",
        "`结束",
    ]
    out = "".join(splitter.feed(c) for c in chunks) + splitter.flush()
    assert out == "分析1准备执行\n后记\n结束"
    assert "<think>" not in out
    assert "</think>" not in out
    assert "<code>" not in out
    assert "secret_code" not in out
    assert "more_code" not in out

    splitter.reset()
    assert splitter.in_think is False
    assert splitter.in_code is False


def test_sanitize_step_model_output_and_strip_think():
    raw = (
        "<think>推理细节</think>我来查询直播流。\n"
        "<code>\nprint(1)\n</code>\n"
        "Calling tools:\n[{'id': 'call_9', 'type': 'function'}]"
    )
    cleaned = sanitize_step_model_output(raw)
    assert cleaned == "我来查询直播流。\n<code>\nprint(1)\n</code>"
    assert strip_think_content("前缀<think>未闭合垃圾") == "前缀"


def test_stop_sequences_ignore_inline_think_draft_code_and_preserve_real_code():
    chunks = [
        {"choices": [{"index": 0, "delta": {"content": "<thi"}}]},
        {"choices": [{"index": 0, "delta": {"content": 'nk>草稿代码：\n<code>\nx = "wrong"\n</co'}}]},
        {"choices": [{"index": 0, "delta": {"content": 'de></think>\n正式执行：\n<code>\nx = "right"\n</code>\nCalling tools:'}}]},
        {"choices": [{"index": 0, "delta": {"content": "\ntrailing"}}]},
    ]
    sse = _sse_body(chunks)

    def handler(_request):
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=sse)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        model = RobustStreamingOpenAIServerModel(
            model_id="deepseek-reasoner",
            api_base="https://model-runtime.invalid/v1",
            api_key="synthetic-key",
            client_kwargs={"http_client": client, "max_retries": 0},
        )
        deltas = list(
            model.generate_stream(
                [{"role": "user", "content": "run"}],
                stop_sequences=["Observation:", "Calling tools:", "</code>"],
            )
        )
    full = "".join(d.content or "" for d in deltas)
    assert "x = \"right\"" in full
    assert "trailing" not in full
    assert robust_parse_code_blobs(full + "</code>", ("<code>", "</code>")) == 'x = "right"'

    with pytest.raises(Exception):
        robust_parse_code_blobs('<think>aborted\n<code>\nx = "wrong"\n</code>', ("<code>", "</code>"))


def test_model_streaming_handles_null_usage_and_only_falls_back_stream_options_on_400():
    seen_payloads: list[dict] = []

    def null_usage_handler(request):
        seen_payloads.append(json.loads(request.content.decode("utf-8")))
        sse = _sse_body([
            {"choices": []},
            {"choices": [{"index": 0, "delta": {"content": "hello"}}], "usage": None},
            {"choices": [{"index": 0, "delta": {}}], "usage": None},
        ])
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=sse)

    with httpx.Client(transport=httpx.MockTransport(null_usage_handler)) as client:
        model = RobustStreamingOpenAIServerModel(
            model_id="deepseek-chat",
            api_base="https://model-runtime.invalid/v1",
            api_key="synthetic-key",
            client_kwargs={"http_client": client, "max_retries": 0},
        )
        deltas = list(model.generate_stream([{"role": "user", "content": "hi"}]))
    assert "".join(d.content or "" for d in deltas) == "hello"

    attempts: list[bool] = []

    def server_error_handler(request):
        body = json.loads(request.content.decode("utf-8"))
        attempts.append("stream_options" in body)
        return httpx.Response(500, json={"error": {"message": "internal error"}})

    with httpx.Client(transport=httpx.MockTransport(server_error_handler)) as client:
        model = RobustStreamingOpenAIServerModel(
            model_id="deepseek-chat",
            api_base="https://model-runtime.invalid/v1",
            api_key="synthetic-key",
            client_kwargs={"http_client": client, "max_retries": 0},
        )
        with pytest.raises(Exception):
            list(model.generate_stream([{"role": "user", "content": "hi"}]))
    assert attempts == [True]


def test_robust_parse_code_blobs_recovers_nested_markdown_and_code_tags():
    nested_markdown = (
        "Thoughts: Outputting markdown report\n"
        "```python\n"
        'final_answer("""结果如下：\n'
        "```bash\n"
        "echo hello\n"
        "```\n"
        '完成""")\n'
        "```"
    )
    parsed_md = robust_parse_code_blobs(nested_markdown, ("<code>", "</code>"))
    assert "echo hello" in parsed_md
    assert parsed_md.rstrip().endswith('""")')

    nested_xml = (
        "<code>\n"
        'final_answer("""示例标签 <code>demo</code> 与结束""")\n'
        "</code>"
    )
    parsed_xml = robust_parse_code_blobs(nested_xml, ("<code>", "</code>"))
    assert "<code>demo</code>" in parsed_xml
    assert parsed_xml.rstrip().endswith('""")')

    multi_blocks = (
        "<code>\n"
        "x = 1\n"
        "</code>\n"
        "中间思考\n"
        "<code>\n"
        "final_answer(str(x + 1))\n"
        "</code>"
    )
    parsed_multi = robust_parse_code_blobs(multi_blocks, ("<code>", "</code>"))
    assert "x = 1" in parsed_multi
    assert "final_answer(str(x + 1))" in parsed_multi
