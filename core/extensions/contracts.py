"""Explicit contracts: legacy descriptions remain descriptions, never validators."""

from __future__ import annotations

from typing import Any
import multiprocessing

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError, ValidationError
from referencing import Registry
from referencing.exceptions import Unresolvable

from .store import encode

SCHEMA_FORMATS = {"description-map", "json-schema-2020-12"}


def validate_schema(schema: dict[str, Any], schema_format: str) -> None:
    if schema_format not in SCHEMA_FORMATS or not isinstance(schema, dict):
        raise ValueError("技能入参格式无效")
    encode(schema, limit=32 * 1024)
    if schema_format == "description-map":
        return
    if schema.get("type") != "object":
        raise ValueError("技能 JSON Schema 顶层必须是 object")
    # Schema maps contain user-chosen names, and annotations/instance literals
    # contain data. Only a reference keyword in a schema is executable.
    schema_maps = {"properties", "patternProperties", "$defs", "definitions", "dependentSchemas", "dependencies"}
    literals = {"default", "const", "enum", "examples"}
    nodes = 0
    def walk(value: Any, depth: int = 0, context: str = "schema") -> None:
        nonlocal nodes
        nodes += 1
        if nodes > 4096:
            raise ValueError("技能 JSON Schema 过于复杂")
        if depth > 40:
            raise ValueError("技能 JSON Schema 嵌套过深")
        if isinstance(value, dict):
            for key, child in value.items():
                if context == "schema" and key in {"$ref", "$dynamicRef"} and (not isinstance(child, str) or not child.startswith("#")):
                    raise ValueError("技能 JSON Schema 仅允许文档内引用")
                child_context = "schema"
                if context == "literal" or context == "schema" and key in literals:
                    child_context = "literal"
                elif context == "schema" and key in schema_maps:
                    child_context = "map"
                walk(child, depth + 1, child_context)
        elif isinstance(value, list):
            for child in value:
                walk(child, depth + 1, context)
    walk(schema)
    try:
        Draft202012Validator.check_schema(schema)
    except (SchemaError, RecursionError) as exc:
        raise ValueError("技能 JSON Schema 不合法") from exc


def validate_arguments(schema: dict[str, Any], schema_format: str, arguments: Any, *,
                       max_bytes: int = 128 * 1024, label: str = "参数") -> None:
    """Validate input by default; output callers explicitly choose their budget.

    The complete MCP result envelope still needs its own bound. A larger output
    budget never changes input defaults or the disposable worker's CPU, memory
    and wall-clock limits. Labels are host-owned, never taken from payload data.
    """
    if type(max_bytes) is not int or not 1 <= max_bytes <= 2 * 1024 * 1024:
        raise ValueError("契约校验字节预算无效")
    if not isinstance(label, str) or not 1 <= len(label) <= 64 or any(ord(char) < 32 for char in label):
        raise ValueError("契约校验标签无效")
    if not isinstance(arguments, dict):
        raise ValueError(f"{label}必须是 JSON 对象")
    try:
        encode(arguments, limit=max_bytes)
    except ValueError:
        raise ValueError(f"{label}不是有效 JSON 或超过 {max_bytes} 字节限制") from None
    validate_schema(schema, schema_format)
    if schema_format != "description-map":
        context = multiprocessing.get_context("spawn")
        parent, child = context.Pipe(duplex=False)
        worker = context.Process(target=_validate_worker, args=(child, schema, arguments, label), daemon=True)
        try:
            worker.start()
            child.close()
            if not parent.poll(4):
                raise ValueError(f"{label}契约校验超过资源限制")
            result = parent.recv()
            if result:
                raise ValueError(result)
        except EOFError:
            raise ValueError(f"{label}契约校验超过资源限制") from None
        finally:
            parent.close(); child.close()
            if worker.pid:
                worker.join(0.1)
                if worker.is_alive():
                    worker.kill()
                    worker.join(1)


def _validate_worker(connection, schema, arguments, label="参数"):
    try:
        try:
            import resource
            resource.setrlimit(resource.RLIMIT_CPU, (2, 2))
            resource.setrlimit(resource.RLIMIT_AS, (512 * 1024 * 1024, 512 * 1024 * 1024))
        except (ImportError, ValueError, OSError):
            pass
        # Never fetch a resource, including when a local JSON Pointer makes
        # annotation data executable as a schema. The default registry permits
        # deprecated implicit remote retrieval; this empty registry does not.
        Draft202012Validator(schema, registry=Registry()).validate(arguments)
        connection.send(None)
    except ValidationError as exc:
        path = ".".join(str(part) for part in exc.absolute_path)[:160] or "根对象"
        connection.send(f"{label}不满足契约：{path}（{exc.validator}）")
    except (RecursionError, ValueError, MemoryError, Unresolvable):
        connection.send(f"{label}契约无法在资源限制内校验")
    finally:
        connection.close()
