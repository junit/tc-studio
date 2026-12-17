"""Native OpenAI tool-calling agent runtime with sandboxed ``run_python`` execution."""

from __future__ import annotations

import ast
import contextvars
import inspect
import json
import logging
import queue
import re
import threading
import uuid
from collections.abc import Callable, Iterator
from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any

from smolagents.models import TokenUsage

from .context_runtime import build_native_history_messages, fold_native_tool_rounds
from .model_parsing import strip_think_content
from .model_streaming import (
    NativeModelResponse,
    NativeStreamDelta,
    NativeToolCall,
    _InlineThinkSplitter,
    check_model_cancellation,
)
from .multimodal import is_vision_unsupported_error

DEFAULT_DEFERRED_TOOL_THRESHOLD = 15
_CORE_TOOL_NAMES = frozenset(
    {
        "run_python",
        "search_tools",
        "cloud_call",
        "cloud_search_apis",
        "cloud_get_doc",
        "ask_user",
        "list_files",
        "read_file",
        "search_knowledge",
    }
)

logger = logging.getLogger("tim.agent.native_agent")

_JSON_SCHEMA_TYPE_MAP = {
    "any": "string",
    "str": "string",
    "int": "integer",
    "float": "number",
    "dict": "object",
    "list": "array",
    "bool": "boolean",
}


@dataclass
class ReasoningDelta:
    delta: str


@dataclass
class AnswerStart:
    reset: bool = False


@dataclass
class AnswerDelta:
    delta: str


@dataclass
class ToolCallStart:
    step: int
    tool_name: str
    call_id: str
    arguments: dict[str, Any]
    display_code: str


@dataclass
class ToolCallOutputDelta:
    step: int
    tool_name: str
    call_id: str
    delta: str


@dataclass
class ToolCallResult:
    step: int
    tool_name: str
    call_id: str
    output: str
    is_error: bool = False


@dataclass
class StepCompleted:
    step_number: int
    thought: str
    action_signature: str
    code_action: str | None
    observations: str
    error: Exception | None = None
    is_final_answer: bool = False


@dataclass
class FinalAnswerEvent:
    content: str
    streamed: bool = False
    is_max_steps_reached: bool = False


class _SimpleMonitor:
    """Minimal token usage tracker compatible with AgentEngine metrics."""

    def __init__(self) -> None:
        self.input_tokens = 0
        self.output_tokens = 0
        self.last_prompt_tokens = 0

    def reset(self) -> None:
        self.input_tokens = 0
        self.output_tokens = 0
        self.last_prompt_tokens = 0

    def record(self, usage: TokenUsage | None) -> None:
        if not usage:
            return
        raw_in = getattr(usage, "input_tokens", 0) or 0
        raw_out = getattr(usage, "output_tokens", 0) or 0
        if raw_in:
            self.last_prompt_tokens = int(raw_in)
        self.input_tokens += int(raw_in)
        self.output_tokens += int(raw_out)

    def get_total_token_counts(self) -> TokenUsage:
        return TokenUsage(
            input_tokens=self.input_tokens,
            output_tokens=self.output_tokens,
        )


class _SimpleMemory:
    """Minimal conversation & step store for NativeToolCallingAgent."""

    def __init__(self) -> None:
        self.steps: list[Any] = []

    def reset(self) -> None:
        self.steps.clear()


def _strip_code_fences(code: str) -> str:
    text = (code or "").strip()
    if text.startswith("```python"):
        text = text[9:]
    elif text.startswith("```py"):
        text = text[5:]
    elif text.startswith("```"):
        text = text[3:]
    if text.endswith("```"):
        text = text[:-3]
    return text.strip()


def _normalize_schema_property(name: str, raw_spec: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    spec = deepcopy(raw_spec) if isinstance(raw_spec, dict) else {"type": "string"}
    is_nullable = bool(spec.pop("nullable", False))

    if "anyOf" in spec and isinstance(spec["anyOf"], list):
        types: list[str] = []
        enum_vals = None
        for entry in spec.pop("anyOf"):
            if not isinstance(entry, dict):
                continue
            entry_type = str(entry.get("type") or "string")
            if entry_type == "null":
                is_nullable = True
                continue
            types.append(_JSON_SCHEMA_TYPE_MAP.get(entry_type, entry_type))
            if "enum" in entry:
                enum_vals = entry["enum"]
        if types:
            spec["type"] = types[0] if len(types) == 1 else types
        if enum_vals is not None:
            spec["enum"] = enum_vals

    raw_type = spec.get("type", "string")
    if isinstance(raw_type, str):
        spec["type"] = _JSON_SCHEMA_TYPE_MAP.get(raw_type, raw_type)

    if spec.get("type") == "array" and "items" not in spec:
        spec["items"] = {"type": "object"} if name == "questions" else {"type": "string"}

    return spec, is_nullable


def tool_to_openai_schema(tool: Any) -> dict[str, Any]:
    """Convert a Tool instance into strict OpenAI function-calling schema."""
    raw_inputs = getattr(tool, "inputs", None) or {}
    properties: dict[str, Any] = {}
    required: list[str] = []
    for key, raw_spec in raw_inputs.items():
        norm_spec, is_nullable = _normalize_schema_property(key, raw_spec)
        properties[key] = norm_spec
        if not is_nullable:
            required.append(key)

    return {
        "type": "function",
        "function": {
            "name": str(getattr(tool, "name", "")),
            "description": str(getattr(tool, "description", "") or getattr(tool, "name", "")),
            "parameters": {
                "type": "object",
                "properties": properties,
                "required": required,
            },
        },
    }


def _truncate_text(text: str, limit: int | None) -> str:
    if not limit or limit <= 0 or len(text) <= limit:
        return text
    half = max(200, limit // 2 - 40)
    return (
        f"{text[:half]}\n\n... [已截断中间 {len(text) - limit} 字符，完整总长 {len(text)} 字符] ...\n\n"
        f"{text[-half:]}"
    )


def _format_tool_display_code(tool_name: str, arguments: dict[str, Any]) -> str:
    if tool_name == "run_python":
        return _strip_code_fences(str(arguments.get("code") or ""))
    rendered_args: list[str] = []
    for key, val in arguments.items():
        raw = repr(val)
        if len(raw) > 120:
            raw = raw[:117] + "..."
        rendered_args.append(f"{key}={raw}")
    return f"# 调用工具: {tool_name}\n{tool_name}({', '.join(rendered_args)})"


def _coerce_tool_arguments(tool: Any, raw_args: dict[str, Any]) -> dict[str, Any]:
    declared = getattr(tool, "inputs", None) or {}
    coerced: dict[str, Any] = {}
    forward = getattr(tool, "forward", None)
    accepts_var_kw = False
    sig_params: set[str] | None = None
    if callable(forward):
        try:
            sig = inspect.signature(forward)
            accepts_var_kw = any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            )
            sig_params = set(sig.parameters.keys())
        except (TypeError, ValueError):
            pass

    for key, val in raw_args.items():
        if not accepts_var_kw and key not in declared and (sig_params is None or key not in sig_params):
            continue
        spec = declared.get(key) or {}
        declared_type = str(spec.get("type") or "")
        if isinstance(val, str) and declared_type in {"object", "array", "dict", "list"}:
            stripped = val.strip()
            if stripped and stripped[0] in {"{", "["}:
                try:
                    val = json.loads(stripped)
                except ValueError:
                    pass
        coerced[key] = val
    return coerced


def _serialize_tool_output(result: Any, max_chars: int) -> str:
    if result is None:
        return "(执行完成，无返回值)"
    if isinstance(result, str):
        text = result
    elif isinstance(result, (dict, list, tuple)):
        try:
            text = json.dumps(result, ensure_ascii=False, indent=2, default=str)
        except Exception:
            text = str(result)
    else:
        text = str(result)
    return _truncate_text(text, max_chars)


def _canonical_action_signature(tool_calls: list[NativeToolCall]) -> str:
    parts: list[tuple[str, str]] = []
    for tc in tool_calls:
        if tc.name == "run_python":
            try:
                args = json.loads(tc.arguments) if tc.arguments else {}
            except ValueError:
                args = {}
            code = _strip_code_fences(str(args.get("code") or tc.arguments or ""))
            try:
                norm = ast.dump(ast.parse(code), include_attributes=False)
            except SyntaxError:
                norm = code
            parts.append(("run_python", norm))
        else:
            try:
                parsed = json.loads(tc.arguments) if tc.arguments else {}
                norm_args = json.dumps(parsed, sort_keys=True, ensure_ascii=False)
            except ValueError:
                norm_args = (tc.arguments or "").strip()
            parts.append((tc.name, norm_args))
    return json.dumps(parts, ensure_ascii=False)


_BLOCKED_INTROSPECTION_CALL_RE = re.compile(
    r"Forbidden function evaluation:\s*['\"](dir|globals|locals|vars)['\"]"
)

_CORE_SANDBOX_SIGNATURES: tuple[tuple[str, str], ...] = (
    ("cloud_call", "cloud_call(action_or_path, payload={}, service=None)"),
    ("live_call", "live_call(action, payload={})"),
    ("im_call", "im_call(path, payload={})"),
    ("search_apis", "search_apis(keyword, service='all') -> [{api_id, action_or_command, name, ...}]"),
    ("get_doc", "get_doc(api_identifier) -> {api_id, action_or_command, sample_payload, fields: [...]}"),
    ("save_file", "save_file(filename, data, publish=False)"),
    ("publish_file", "publish_file(filename)"),
    ("create_pdf_report", "create_pdf_report(filename, title, content)  # 也兼容 (filename, content)"),
)


def _ends_with_bare_expression(code: str) -> bool:
    """Return True only when the last top-level AST statement is a non-print expression."""
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return True
    if not tree.body:
        return False
    last_stmt = tree.body[-1]
    if not isinstance(last_stmt, ast.Expr):
        return False
    value = last_stmt.value
    if (
        isinstance(value, ast.Call)
        and isinstance(value.func, ast.Name)
        and value.func.id == "print"
    ):
        return False
    return True


def _format_sandbox_signature_hints(funcs: list[str]) -> str:
    func_set = set(funcs)
    known_names = {name for name, _sig in _CORE_SANDBOX_SIGNATURES}
    hints = [sig for name, sig in _CORE_SANDBOX_SIGNATURES if name in func_set]
    dynamic_calls = [
        f"{name}(action_or_path, payload={{}})"
        for name in sorted(func_set)
        if name.endswith("_call") and name not in known_names
    ][:8]
    hints.extend(dynamic_calls)
    return "; ".join(hints)


class RunPythonTool:
    """Expose the sandboxed Python executor as a native function-calling tool."""

    name = "run_python"
    description = (
        "在安全隔离的 Python 沙箱中执行批量循环、数据清洗、统计分析、图表/PDF 产出等脚本。"
        "沙箱内已预置当前会话已授权的快捷工具和跨轮保留的变量；请用 print(...) 输出核心数据供后续总结。"
    )
    inputs = {
        "code": {
            "type": "string",
            "description": "要执行的纯 Python 代码（不要包含 Markdown ``` 包裹）。",
        }
    }

    def __init__(self, agent: NativeToolCallingAgent) -> None:
        self._agent = agent

    def forward(self, code: str) -> str:
        clean_code = _strip_code_fences(code)
        if not clean_code:
            raise ValueError("Python 代码不能为空")
        executor = self._agent.python_executor
        if executor is None:
            raise RuntimeError("智能体未配置 Python 沙箱执行器")
        self._agent._ensure_sandbox_ready()
        if hasattr(executor, "send_variables") and self._agent.state:
            executor.send_variables(dict(self._agent.state))
        try:
            code_output = executor(clean_code)
        except Exception as exc:
            if _BLOCKED_INTROSPECTION_CALL_RE.search(str(exc)):
                funcs, vars_ = self._agent._describe_sandbox_symbols()
                raise RuntimeError(
                    "沙箱禁用内省函数（dir/globals/locals/vars），请不要探测命名空间，直接调用已注入符号。\n"
                    f"当前沙箱可用函数: {', '.join(funcs) or '(无)'}\n"
                    f"当前沙箱已存变量: {', '.join(vars_) or '(无)'}"
                ) from exc
            raise
        if isinstance(getattr(executor, "state", None), dict):
            self._agent.state.update(executor.state)

        parts: list[str] = []
        logs = getattr(code_output, "logs", "") or ""
        if logs.strip():
            parts.append(logs.rstrip())
        expr_out = getattr(code_output, "output", None)
        if expr_out is not None and str(expr_out).strip():
            # When the script already printed logs and did not end with a bare
            # expression (e.g. a trailing `for` loop evaluates its last body expr),
            # suppress the redundant trailing `返回值:` block.
            if not logs.strip() or _ends_with_bare_expression(clean_code):
                rendered = _serialize_tool_output(expr_out, self._agent.max_print_outputs_length)
                if not parts or rendered.strip() != logs.strip():
                    parts.append(f"返回值:\n{rendered}")
        combined = "\n".join(parts).strip() or "(代码已执行完成，无标准输出)"
        return _truncate_text(combined, self._agent.max_print_outputs_length)


class SearchToolsTool:
    """Dynamically search and activate deferred tools when the tool catalog is large."""

    name = "search_tools"
    description = (
        "按关键词检索并激活当前会话中暂未展开的扩展工具（如记忆读写、自进化准则、脚本技能、MCP 扩展、协同调度等）。"
        "命中后下一轮即可直接按完整参数规范调用；传空或 'all' 可查看全部延迟工具。"
    )
    inputs = {
        "query": {
            "type": "string",
            "description": "要查找的工具关键词或功能描述（留空或 'all' 列出全部延迟工具）",
            "nullable": True,
        }
    }

    def __init__(self, agent: NativeToolCallingAgent) -> None:
        self._agent = agent

    def forward(self, query: str | None = "") -> str:
        raw_q = (query or "").strip().lower()
        show_all = not raw_q or raw_q in {"all", "*"}
        tokens = [tok for tok in re.split(r"[\s,_./-]+", raw_q) if tok]
        candidates: list[tuple[int, str, Any]] = []

        for name, tool in sorted(self._agent.tools.items()):
            if name in _CORE_TOOL_NAMES:
                continue
            desc = str(getattr(tool, "description", "") or "")
            param_names = " ".join((getattr(tool, "inputs", None) or {}).keys())
            haystack = f"{name} {desc} {param_names}".lower()
            if show_all:
                score = 1
            else:
                score = 0
                if raw_q in name.lower():
                    score += 10
                for tok in tokens:
                    if tok in name.lower():
                        score += 5
                    elif tok in desc.lower():
                        score += 3
                    elif tok in haystack:
                        score += 1
            if score > 0:
                candidates.append((score, name, tool))

        candidates.sort(key=lambda item: (-item[0], item[1]))
        matched = candidates[:8]
        if not matched:
            available = sorted(n for n in self._agent.tools if n not in _CORE_TOOL_NAMES)
            return json.dumps(
                {"activated": [], "message": f"未匹配到 '{query}'，可用延迟工具: {', '.join(available)}"},
                ensure_ascii=False,
            )

        activated_items = []
        for _score, name, tool in matched:
            self._agent._activated_tools.add(name)
            params = list((getattr(tool, "inputs", None) or {}).keys())
            activated_items.append(
                {
                    "name": name,
                    "description": str(getattr(tool, "description", "") or "")[:160],
                    "parameters": params,
                }
            )
        return json.dumps(
            {
                "activated": activated_items,
                "hint": "以上工具已加载，下一轮可直接调用。",
            },
            ensure_ascii=False,
        )


class NativeToolCallingAgent:
    """OpenAI-compatible native tool-calling loop paired with KillablePythonExecutor."""

    def __init__(
        self,
        tools: list[Any],
        model: Any,
        instructions: str = "",
        additional_authorized_imports: list[str] | None = None,
        max_print_outputs_length: int = 16000,
        max_steps: int = 15,
        stream_outputs: bool = False,
        executor: Any | None = None,
        final_answer_checks: list[Callable[..., Any]] | None = None,
        deferred_tool_threshold: int = DEFAULT_DEFERRED_TOOL_THRESHOLD,
    ) -> None:
        self.model = model
        self.instructions = instructions or ""
        self.additional_authorized_imports = list(additional_authorized_imports or [])
        self.max_print_outputs_length = int(max_print_outputs_length or 16000)
        self.max_steps = max(1, int(max_steps or 1))
        self.stream_outputs = bool(stream_outputs)
        self.python_executor = executor
        self.final_answer_checks = list(final_answer_checks or [])
        self.deferred_tool_threshold = max(1, int(deferred_tool_threshold or DEFAULT_DEFERRED_TOOL_THRESHOLD))

        self.state: dict[str, Any] = {}
        self.memory = _SimpleMemory()
        self.monitor = _SimpleMonitor()
        self.current_turn_images: list[dict[str, Any]] = []
        self.vision_fallback_notice: str = ""

        self._sandbox_tools: dict[str, Any] = {tool.name: tool for tool in tools}
        self._sandbox_initialized = False
        self._activated_tools: set[str] = set()

        self.run_python_tool = RunPythonTool(self)
        self.tools: dict[str, Any] = {}
        if self.python_executor is not None:
            self.tools[self.run_python_tool.name] = self.run_python_tool
        self.tools.update(self._sandbox_tools)
        self.search_tools_tool: SearchToolsTool | None = None
        if len(self.tools) > self.deferred_tool_threshold and "search_tools" not in self.tools:
            self.search_tools_tool = SearchToolsTool(self)
            self.tools[self.search_tools_tool.name] = self.search_tools_tool
        self._tool_schemas = [tool_to_openai_schema(tool) for tool in self.tools.values()]

    def _describe_sandbox_symbols(self) -> tuple[list[str], list[str]]:
        funcs = {name for name in self._sandbox_tools if not name.startswith("_")}
        additional = getattr(self.python_executor, "additional_functions", None)
        if isinstance(additional, dict):
            funcs.update(name for name in additional if isinstance(name, str) and not name.startswith("_"))
        vars_ = sorted(
            name
            for name, val in self.state.items()
            if isinstance(name, str) and not name.startswith("_") and not callable(val)
        )
        return sorted(funcs), vars_

    def _build_tool_schemas(self) -> list[dict[str, Any]]:
        deferred_active = (
            self.search_tools_tool is not None
            and len(self.tools) > self.deferred_tool_threshold
        )
        active_set = _CORE_TOOL_NAMES | self._activated_tools
        selected_tools = [
            tool
            for name, tool in self.tools.items()
            if (not deferred_active or name in active_set)
        ]
        deferred_remaining = (
            sorted(name for name in self.tools if name not in active_set)
            if deferred_active
            else []
        )

        schemas = [tool_to_openai_schema(tool) for tool in selected_tools]
        funcs, vars_ = self._describe_sandbox_symbols()
        for schema in schemas:
            fn = schema.get("function") or {}
            if fn.get("name") == self.run_python_tool.name:
                extra_parts = []
                if funcs:
                    extra_parts.append(f"当前沙箱已预置函数：{', '.join(funcs)}")
                    sig_hints = _format_sandbox_signature_hints(funcs)
                    if sig_hints:
                        extra_parts.append(f"核心签名：{sig_hints}")
                if vars_:
                    extra_parts.append(f"当前已保留变量：{', '.join(vars_)}")
                extra_parts.append("沙箱不支持 dir()/globals()/locals()/vars()，请直接使用以上符号")
                fn["description"] = f"{fn.get('description', '')}\n{'；'.join(extra_parts)}。"
            elif deferred_remaining and fn.get("name") == "search_tools":
                fn["description"] = (
                    f"{fn.get('description', '')}\n"
                    f"当前尚未展开的扩展工具（{len(deferred_remaining)} 项）：{', '.join(deferred_remaining)}。"
                )
        return schemas

    def _ensure_sandbox_ready(self) -> None:
        if self.python_executor is None:
            return
        if not self._sandbox_initialized:
            if hasattr(self.python_executor, "send_tools"):
                self.python_executor.send_tools(dict(self._sandbox_tools))
            if hasattr(self.python_executor, "send_variables") and self.state:
                self.python_executor.send_variables(dict(self.state))
            self._sandbox_initialized = True

    def write_memory_to_messages(self, task_prompt: str) -> list[dict[str, Any]]:
        """Assemble system instructions, native history, task prompt, and folded tool rounds."""
        messages: list[dict[str, Any]] = []
        if self.instructions.strip():
            messages.append({"role": "system", "content": self.instructions})

        tool_rounds: list[dict[str, Any]] = []
        for step in self.memory.steps:
            if isinstance(step, dict) and "assistant_message" in step:
                tool_rounds.append(step)
            elif hasattr(step, "background_summary") and hasattr(step, "messages"):
                messages.extend(
                    build_native_history_messages(
                        getattr(step, "background_summary", "") or "",
                        getattr(step, "messages", None) or [],
                    )
                )

        effective_prompt = task_prompt
        if self.vision_fallback_notice:
            effective_prompt = f"{task_prompt}\n\n【系统提示】{self.vision_fallback_notice}"
        if self.current_turn_images:
            user_content: Any = [{"type": "text", "text": effective_prompt}, *self.current_turn_images]
        else:
            user_content = effective_prompt
        messages.append({"role": "user", "content": user_content})
        messages.extend(fold_native_tool_rounds(tool_rounds))
        return messages

    def _call_model_stream(
        self,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None,
        tool_choice: str | None = "auto",
    ) -> Iterator[NativeStreamDelta]:
        if self.stream_outputs and hasattr(self.model, "generate_native_stream"):
            yield from self.model.generate_native_stream(
                messages,
                tools=tools,
                tool_choice=tool_choice,
            )
            return

        if not self.stream_outputs and hasattr(self.model, "generate_native"):
            resp = self.model.generate_native(
                messages,
                tools=tools,
                tool_choice=tool_choice,
            )
            if resp.reasoning:
                yield NativeStreamDelta(reasoning=resp.reasoning)
            if resp.content:
                yield NativeStreamDelta(content=resp.content)
            if resp.tool_calls:
                yield NativeStreamDelta(
                    tool_calls=[
                        NativeToolCallDeltaProxy(idx, tc)
                        for idx, tc in enumerate(resp.tool_calls)
                    ]
                )
            yield NativeStreamDelta(token_usage=resp.token_usage)
            return

        # Fallback adapter for scripted or smolagents-style mock models in tests.
        if self.stream_outputs and hasattr(self.model, "generate_stream"):
            splitter = _InlineThinkSplitter()
            for chunk in self.model.generate_stream(
                messages,
                tools_to_call_from=list(self.tools.values()) if tools else None,
            ):
                usage = getattr(chunk, "token_usage", None)
                text = getattr(chunk, "content", None) or ""
                tc_deltas = getattr(chunk, "tool_calls", None)
                r_part, c_part = splitter.feed(text) if text else ("", "")
                converted_deltas = _adapt_tool_call_deltas(tc_deltas)
                if r_part or c_part or converted_deltas or usage:
                    yield NativeStreamDelta(
                        reasoning=r_part,
                        content=c_part,
                        tool_calls=converted_deltas,
                        token_usage=usage,
                    )
            rem_r, rem_c = splitter.flush()
            if rem_r or rem_c:
                yield NativeStreamDelta(reasoning=rem_r, content=rem_c)
            return

        msg = self.model.generate(
            messages,
            tools_to_call_from=list(self.tools.values()) if tools else None,
        )
        raw_content = getattr(msg, "content", None) or ""
        splitter = _InlineThinkSplitter()
        r_part, c_part = splitter.feed(raw_content)
        rem_r, rem_c = splitter.flush()
        reasoning = r_part + rem_r
        content = c_part + rem_c
        raw_tcs = getattr(msg, "tool_calls", None) or []
        if reasoning:
            yield NativeStreamDelta(reasoning=reasoning)
        if content:
            yield NativeStreamDelta(content=content)
        if raw_tcs:
            from .model_streaming import NativeToolCallDelta

            yield NativeStreamDelta(
                tool_calls=[
                    NativeToolCallDelta(
                        index=idx,
                        id=str(
                            getattr(tc, "id", None)
                            or (tc.get("id") if isinstance(tc, dict) else None)
                            or f"call_{idx}_{uuid.uuid4().hex[:8]}"
                        ),
                        name=str(
                            getattr(getattr(tc, "function", None), "name", None)
                            or (tc.get("function", {}).get("name") if isinstance(tc, dict) else None)
                            or ""
                        ),
                        arguments=str(
                            getattr(getattr(tc, "function", None), "arguments", None)
                            or (
                                tc.get("function", {}).get("arguments")
                                if isinstance(tc, dict)
                                else None
                            )
                            or "{}"
                        ),
                    )
                    for idx, tc in enumerate(raw_tcs)
                ]
            )
        usage = getattr(msg, "token_usage", None)
        if usage:
            yield NativeStreamDelta(token_usage=usage)

    def _run_stream(self, task: str) -> Iterator[Any]:
        emitted_any_answer = False

        for step_number in range(1, self.max_steps + 1):
            check_model_cancellation()
            wire_messages = self.write_memory_to_messages(task)

            step_reasoning_parts: list[str] = []
            step_content_parts: list[str] = []
            tool_acc: dict[int, dict[str, str]] = {}
            streamed_this_step = False
            saw_tool_calls = False

            tool_schemas = self._build_tool_schemas()

            def _consume_step_stream(step_messages: list[dict[str, Any]]):
                nonlocal emitted_any_answer, streamed_this_step, saw_tool_calls
                for delta in self._call_model_stream(
                    step_messages,
                    tools=tool_schemas,
                    tool_choice="auto",
                ):
                    check_model_cancellation()
                    if delta.token_usage:
                        self.monitor.record(delta.token_usage)
                    if delta.reasoning:
                        step_reasoning_parts.append(delta.reasoning)
                        yield ReasoningDelta(delta=delta.reasoning)
                    if delta.tool_calls:
                        saw_tool_calls = True
                        for tc_delta in delta.tool_calls:
                            entry = tool_acc.setdefault(
                                tc_delta.index,
                                {"id": "", "name": "", "arguments": ""},
                            )
                            if tc_delta.id:
                                entry["id"] = tc_delta.id
                            if tc_delta.name:
                                entry["name"] += tc_delta.name
                            if tc_delta.arguments:
                                entry["arguments"] += tc_delta.arguments
                    if delta.content:
                        step_content_parts.append(delta.content)
                        if self.stream_outputs and not saw_tool_calls:
                            if not streamed_this_step:
                                yield AnswerStart(reset=emitted_any_answer)
                                emitted_any_answer = True
                                streamed_this_step = True
                            yield AnswerDelta(delta=delta.content)

            try:
                yield from _consume_step_stream(wire_messages)
            except Exception as exc:
                if (
                    step_number == 1
                    and self.current_turn_images
                    and not step_content_parts
                    and not tool_acc
                    and is_vision_unsupported_error(exc)
                ):
                    self.current_turn_images = []
                    self.vision_fallback_notice = (
                        "当前模型不支持原生图片视觉输入，已自动降级为文本/OCR 摘要模式处理；"
                        "如需直接分析截图或曲线图，请在智能体设置中切换支持视觉的模型。"
                    )
                    yield ReasoningDelta(delta=self.vision_fallback_notice + "\n")
                    wire_messages = self.write_memory_to_messages(task)
                    yield from _consume_step_stream(wire_messages)
                else:
                    raise

            step_reasoning = "".join(step_reasoning_parts).strip()
            step_content = strip_think_content("".join(step_content_parts)).strip()
            completed_calls = [
                NativeToolCall(
                    id=entry["id"] or f"call_{step_number}_{idx}_{uuid.uuid4().hex[:6]}",
                    name=entry["name"].strip(),
                    arguments=entry["arguments"] or "{}",
                )
                for idx, (_, entry) in enumerate(sorted(tool_acc.items()))
                if entry["name"].strip()
            ]

            if completed_calls:
                assistant_message: dict[str, Any] = {
                    "role": "assistant",
                    "content": step_content or None,
                    "tool_calls": [
                        {
                            "id": tc.id,
                            "type": "function",
                            "function": {
                                "name": tc.name,
                                "arguments": tc.arguments,
                            },
                        }
                        for tc in completed_calls
                    ],
                }
                tool_messages: list[dict[str, Any]] = []
                obs_parts: list[str] = []
                step_error: Exception | None = None
                first_python_code: str | None = None

                for tc in completed_calls:
                    check_model_cancellation()
                    parse_error: str | None = None
                    try:
                        parsed_args = json.loads(tc.arguments) if tc.arguments.strip() else {}
                        if not isinstance(parsed_args, dict):
                            parse_error = f"工具 {tc.name} 的参数必须是 JSON 对象"
                            parsed_args = {}
                    except ValueError as json_exc:
                        parse_error = f"工具 {tc.name} 的 JSON 参数解析失败: {json_exc}"
                        parsed_args = {}

                    display_code = (
                        _strip_code_fences(str(parsed_args.get("code") or tc.arguments or ""))
                        if tc.name == "run_python"
                        else _format_tool_display_code(tc.name, parsed_args)
                    )
                    if tc.name == "run_python" and first_python_code is None:
                        first_python_code = display_code

                    yield ToolCallStart(
                        step=step_number,
                        tool_name=tc.name,
                        call_id=tc.id,
                        arguments=parsed_args,
                        display_code=display_code,
                    )

                    is_error = False
                    if parse_error:
                        is_error = True
                        step_error = ValueError(parse_error)
                        output_text = f"参数错误: {parse_error}。请检查参数格式后重试。"
                    elif tc.name not in self.tools:
                        is_error = True
                        step_error = ValueError(f"未知工具: {tc.name}")
                        output_text = (
                            f"错误: 工具 `{tc.name}` 不存在或当前未启用。"
                            f"可用工具: {', '.join(self.tools.keys())}"
                        )
                    else:
                        tool = self.tools[tc.name]
                        if tc.name not in _CORE_TOOL_NAMES:
                            self._activated_tools.add(tc.name)
                        try:
                            coerced = _coerce_tool_arguments(tool, parsed_args)
                            if (
                                tc.name == "run_python"
                                and self.stream_outputs
                                and hasattr(self.python_executor, "stream_stdout")
                            ):
                                stdout_queue: queue.Queue[str | None] = queue.Queue()
                                result_holder: dict[str, Any] = {}
                                ctx = contextvars.copy_context()

                                def _run_python_worker() -> None:
                                    try:
                                        with self.python_executor.stream_stdout(stdout_queue.put):
                                            result_holder["value"] = tool.forward(**coerced)
                                    except BaseException as worker_exc:
                                        result_holder["error"] = worker_exc
                                    finally:
                                        stdout_queue.put(None)

                                runner = threading.Thread(
                                    target=ctx.run, args=(_run_python_worker,), daemon=True
                                )
                                runner.start()
                                while True:
                                    check_model_cancellation()
                                    try:
                                        chunk = stdout_queue.get(timeout=0.05)
                                    except queue.Empty:
                                        if not runner.is_alive() and stdout_queue.empty():
                                            break
                                        continue
                                    if chunk is None:
                                        break
                                    if chunk:
                                        yield ToolCallOutputDelta(
                                            step=step_number,
                                            tool_name=tc.name,
                                            call_id=tc.id,
                                            delta=chunk,
                                        )
                                runner.join(timeout=1.0)
                                if "error" in result_holder:
                                    raise result_holder["error"]
                                raw_result = result_holder.get("value")
                            else:
                                raw_result = tool.forward(**coerced)
                            output_text = _serialize_tool_output(
                                raw_result, self.max_print_outputs_length
                            )
                        except Exception as exc:
                            check_model_cancellation()
                            is_error = True
                            step_error = exc
                            output_text = f"工具执行异常 ({type(exc).__name__}): {exc}"

                    yield ToolCallResult(
                        step=step_number,
                        tool_name=tc.name,
                        call_id=tc.id,
                        output=output_text,
                        is_error=is_error,
                    )
                    tool_messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": tc.id,
                            "content": output_text,
                        }
                    )
                    obs_parts.append(output_text)

                self.memory.steps.append(
                    {
                        "step_number": step_number,
                        "assistant_message": assistant_message,
                        "tool_messages": tool_messages,
                    }
                )
                combined_obs = "\n\n".join(obs_parts).strip()
                yield StepCompleted(
                    step_number=step_number,
                    thought=step_reasoning,
                    action_signature=_canonical_action_signature(completed_calls),
                    code_action=first_python_code,
                    observations=combined_obs,
                    error=step_error,
                    is_final_answer=False,
                )
                continue

            # No tool calls: treat model content as a final natural-language answer.
            candidate = step_content
            check_error: Exception | None = None
            for check in self.final_answer_checks:
                try:
                    ok = check(candidate, self.memory, agent=self)
                except Exception as exc:
                    check_error = exc
                    break
                if ok is False:
                    check_name = getattr(check, "__name__", "final_answer_check")
                    check_error = ValueError(f"Check {check_name} returned False")
                    break

            if check_error is not None:
                check_name = getattr(check, "__name__", "final_answer_check") if self.final_answer_checks else "check"
                self.memory.steps.append(
                    {
                        "step_number": step_number,
                        "assistant_message": {
                            "role": "assistant",
                            "content": candidate or "(empty)",
                        },
                        "user_message": {
                            "role": "user",
                            "content": f"Check {check_name} failed: {check_error}\n请根据上述校验要求调用对应工具或修正最终答复。",
                        },
                    }
                )
                yield StepCompleted(
                    step_number=step_number,
                    thought=step_reasoning,
                    action_signature="",
                    code_action=None,
                    observations="",
                    error=check_error,
                    is_final_answer=False,
                )
                continue

            yield StepCompleted(
                step_number=step_number,
                thought=step_reasoning,
                action_signature="",
                code_action=None,
                observations=candidate,
                error=None,
                is_final_answer=True,
            )
            yield FinalAnswerEvent(
                content=candidate,
                streamed=streamed_this_step,
                is_max_steps_reached=False,
            )
            return

        # Max steps reached: request one final tool-free summary directly in Markdown.
        check_model_cancellation()
        summary_messages = self.write_memory_to_messages(task)
        summary_messages.append(
            {
                "role": "user",
                "content": (
                    "已达到最大执行步数上限。请基于上面已执行工具收集到的全部数据和输出，"
                    "直接用清晰专业的自然语言和 Markdown 向用户汇报结果与尚未完成的部分；"
                    "不要再调用任何工具或输出可执行代码块。"
                ),
            }
        )
        summary_parts: list[str] = []
        streamed_summary = False
        for delta in self._call_model_stream(
            summary_messages,
            tools=None,
            tool_choice=None,
        ):
            check_model_cancellation()
            if delta.token_usage:
                self.monitor.record(delta.token_usage)
            if delta.reasoning:
                yield ReasoningDelta(delta=delta.reasoning)
            if delta.content:
                summary_parts.append(delta.content)
                if self.stream_outputs:
                    if not streamed_summary:
                        yield AnswerStart(reset=emitted_any_answer)
                        emitted_any_answer = True
                        streamed_summary = True
                    yield AnswerDelta(delta=delta.content)

        summary_text = strip_think_content("".join(summary_parts)).strip()
        yield FinalAnswerEvent(
            content=summary_text,
            streamed=streamed_summary,
            is_max_steps_reached=True,
        )

    def run(
        self,
        task: str,
        *,
        stream: bool = False,
        reset: bool = True,
    ) -> Any:
        if reset:
            self.memory.reset()
            self.monitor.reset()
        if stream:
            return self._run_stream(task)
        final_text = ""
        for event in self._run_stream(task):
            if isinstance(event, FinalAnswerEvent):
                final_text = event.content
        return final_text or "任务已处理。"


def NativeToolCallDeltaProxy(index: int, tc: NativeToolCall):
    from .model_streaming import NativeToolCallDelta

    return NativeToolCallDelta(
        index=index,
        id=tc.id,
        name=tc.name,
        arguments=tc.arguments,
    )


def _adapt_tool_call_deltas(raw_deltas: Any) -> list[Any] | None:
    if not raw_deltas:
        return None
    from .model_streaming import NativeToolCallDelta

    converted: list[NativeToolCallDelta] = []
    for idx, d in enumerate(raw_deltas):
        if isinstance(d, NativeToolCallDelta):
            converted.append(d)
        elif isinstance(d, dict):
            fn = d.get("function") or {}
            converted.append(
                NativeToolCallDelta(
                    index=int(d.get("index", idx) or 0),
                    id=d.get("id"),
                    name=fn.get("name"),
                    arguments=fn.get("arguments"),
                )
            )
        else:
            fn = getattr(d, "function", None)
            converted.append(
                NativeToolCallDelta(
                    index=int(getattr(d, "index", idx) or 0),
                    id=getattr(d, "id", None),
                    name=getattr(fn, "name", None) if fn is not None else None,
                    arguments=getattr(fn, "arguments", None) if fn is not None else None,
                )
            )
    return converted


__all__ = [
    "AnswerDelta",
    "AnswerStart",
    "DEFAULT_DEFERRED_TOOL_THRESHOLD",
    "FinalAnswerEvent",
    "NativeToolCallingAgent",
    "ReasoningDelta",
    "RunPythonTool",
    "SearchToolsTool",
    "StepCompleted",
    "ToolCallOutputDelta",
    "ToolCallResult",
    "ToolCallStart",
    "tool_to_openai_schema",
]
