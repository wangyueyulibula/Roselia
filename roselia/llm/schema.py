"""从函数签名推导 JSON Schema。

手写 ``function_declarations`` 长这样：

    {"name": "call_weather_query",
     "description": "查询天气。",
     "parameters": {"type": "object", "properties": {"location": {...}}}}

参数和实现分开维护，改名忘了改声明就是线上事故。这里直接读类型注解：
写 ``async def weather(ctx, city: str, days: int = 1)``，声明自动就有了。
"""

from __future__ import annotations

import inspect
import types
import typing
from typing import Any, Callable, get_args, get_origin

__all__ = ["schema_for_tool", "describe_type"]

_PRIMITIVES: dict[Any, str] = {
    str: "string",
    int: "integer",
    float: "number",
    bool: "boolean",
    list: "array",
    dict: "object",
    type(None): "null",
}

# 这些参数由框架注入，不出现在对外的 schema 里
INJECTED = {"ctx", "bot", "config", "self", "cls"}


def _unwrap_annotated(annotation: Any) -> tuple[Any, str]:
    """拆掉 Annotated[X, "说明"]，返回 (X, 说明)。"""
    if get_origin(annotation) is typing.Annotated:
        args = get_args(annotation)
        meta = " ".join(str(a) for a in args[1:] if isinstance(a, str))
        return args[0], meta
    return annotation, ""


def describe_type(annotation: Any) -> dict[str, Any]:
    """把 Python 类型注解翻译成 JSON Schema 片段。"""
    annotation, meta = _unwrap_annotated(annotation)
    origin = get_origin(annotation)
    args = get_args(annotation)

    # Optional[X] / X | None
    if origin in (typing.Union, types.UnionType):
        non_none = [a for a in args if a is not type(None)]
        if len(non_none) == 1:
            schema = describe_type(non_none[0])
        else:
            schema = {"anyOf": [describe_type(a) for a in non_none]}
        if meta:
            schema["description"] = meta
        return schema

    if origin is typing.Literal:
        schema: dict[str, Any] = {"enum": list(args)}
        types_found = {_PRIMITIVES.get(type(a)) for a in args}
        if len(types_found) == 1 and None not in types_found:
            schema["type"] = types_found.pop()
        if meta:
            schema["description"] = meta
        return schema

    if origin in (list, set, tuple, typing.Sequence):
        item_schema = describe_type(args[0]) if args else {}
        schema = {"type": "array", "items": item_schema}
        if meta:
            schema["description"] = meta
        return schema

    if origin is dict:
        schema = {"type": "object"}
        if meta:
            schema["description"] = meta
        return schema

    if annotation in _PRIMITIVES:
        schema = {"type": _PRIMITIVES[annotation]}
        if meta:
            schema["description"] = meta
        return schema

    # 未知类型退化成字符串，至少不会让整个声明报废
    schema = {"type": "string"}
    if meta:
        schema["description"] = meta
    return schema


def _docstring_param_docs(func: Callable) -> dict[str, str]:
    """从 docstring 的 ``参数名: 说明`` 行里抠参数说明（宽松解析，不依赖解析器）。"""
    docs: dict[str, str] = {}
    raw = inspect.getdoc(func) or ""
    for line in raw.splitlines():
        line = line.strip()
        for sep in (":", "："):
            if sep in line:
                head, _, tail = line.partition(sep)
                key = head.strip().lstrip("-*").strip()
                if key and " " not in key and len(key) < 24 and tail.strip():
                    docs[key] = tail.strip()
                break
    return docs


def _docstring_summary(func: Callable) -> str:
    raw = inspect.getdoc(func) or ""
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        if ":" in line and " " not in line.partition(":")[0]:
            continue  # 参数说明行，不是摘要
        return line
    return ""


def schema_for_tool(func: Callable, name: str | None = None,
                    description: str | None = None) -> dict[str, Any]:
    """生成 ``{"name", "description", "parameters"}``。"""
    signature = inspect.signature(func)
    try:
        hints = typing.get_type_hints(func, include_extras=True)
    except Exception:
        hints = {}

    param_docs = _docstring_param_docs(func)
    properties: dict[str, Any] = {}
    required: list[str] = []

    for param_name, param in signature.parameters.items():
        if param_name in INJECTED:
            continue
        if param.kind in (param.VAR_POSITIONAL, param.VAR_KEYWORD):
            continue

        annotation = hints.get(param_name, str)
        schema = describe_type(annotation)
        if "description" not in schema and param_name in param_docs:
            schema["description"] = param_docs[param_name]
        if "description" not in schema:
            schema["description"] = param_name

        properties[param_name] = schema
        if param.default is inspect.Parameter.empty:
            required.append(param_name)

    tool_name = name or func.__name__
    tool_desc = description or _docstring_summary(func) or tool_name

    parameters: dict[str, Any] = {"type": "object", "properties": properties}
    if required:
        parameters["required"] = required

    return {"name": tool_name, "description": tool_desc, "parameters": parameters}


def injectable_params(func: Callable) -> set[str]:
    """返回需要框架注入的参数名。"""
    return {n for n in inspect.signature(func).parameters if n in INJECTED}
