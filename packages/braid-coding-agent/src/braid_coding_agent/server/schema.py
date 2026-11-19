"""从 dataclass 与类型注解生成 JSON Schema，并按同一份注解校验请求体。

只用标准库：请求体形状就是 dataclass 的字段声明，OpenAPI 文档与运行时校验读的是
同一份注解。两处各写一遍（一份文档、一份手写校验）是这类服务最常见的漂移来源，
表现为"文档说这个字段可选，服务端却回 400"。

支持的类型足够覆盖本服务的 API：``str`` / ``int`` / ``float`` / ``bool`` /
``list[T]`` / ``dict[str, T]`` / ``X | None`` / ``Literal[...]``。注解里出现别的
类型时生成空 Schema（合法，表示"任意值"），运行时不额外校验——**不假装支持**。

未知字段一律拒绝：拼错的 ``modelId`` 被静默忽略，调用方会以为切换成功了。
"""

from __future__ import annotations

import dataclasses
import types
import typing
from enum import Enum
from typing import Any, Literal, Union, get_args, get_origin, get_type_hints

from braid_ai.types import JsonValue

from .errors import ApiError, bad_request

__all__ = ["SCHEMA_KEY", "decode_body", "describe", "schema_for"]

#: dataclass 字段的 ``metadata`` 键，值是给人看的字段说明。
SCHEMA_KEY = "description"


def schema_for(annotation: object) -> dict[str, Any]:
    """一个类型注解 → JSON Schema 片段。无法识别的注解返回空 Schema。

    返回值用 ``dict[str, Any]`` 而不是 ``JsonValue``：Schema 是递归结构，按
    ``JsonValue`` 标注会撞上 ``list`` 与 ``dict`` 的类型参数不变性，读起来全是
    类型体操。它与 ``json_mode`` 里的 wire 构造保持同一种写法。
    """
    if annotation is None or annotation is type(None):
        return {"type": "null"}
    if annotation is Any or annotation is object:
        return {}
    if isinstance(annotation, type) and issubclass(annotation, Enum):
        values = [member.value for member in annotation]
        return {"enum": _json_values(values)}
    origin = get_origin(annotation)
    if origin is Literal:
        return {"enum": _json_values(list(get_args(annotation)))}
    if origin in (Union, types.UnionType):
        return {"anyOf": [schema_for(item) for item in get_args(annotation)]}
    if origin in (list, set, tuple):
        args = get_args(annotation)
        item = schema_for(args[0]) if args else {}
        return {"type": "array", "items": item}
    if origin is dict:
        args = get_args(annotation)
        value_schema = schema_for(args[1]) if len(args) == 2 else {}
        return {"type": "object", "additionalProperties": value_schema}
    if annotation is str:
        return {"type": "string"}
    if annotation is bool:
        return {"type": "boolean"}
    if annotation is int:
        return {"type": "integer"}
    if annotation is float:
        return {"type": "number"}
    if isinstance(annotation, type) and dataclasses.is_dataclass(annotation):
        return object_schema(annotation)
    return {}


def object_schema(cls: type) -> dict[str, Any]:
    """dataclass → 对象 Schema。字段说明取 ``field(metadata={...})``。"""
    hints = get_type_hints(cls)
    properties: dict[str, Any] = {}
    required: list[str] = []
    for field in dataclasses.fields(cls):
        annotation = hints.get(field.name, field.type)
        piece = schema_for(annotation)
        description = field.metadata.get(SCHEMA_KEY)
        if isinstance(description, str):
            piece = {**piece, "description": description}
        properties[field.name] = piece
        if field.default is dataclasses.MISSING and field.default_factory is dataclasses.MISSING:
            required.append(field.name)
    return {
        "type": "object",
        "properties": properties,
        "required": required,
        "additionalProperties": False,
    }


def describe(cls: type) -> dict[str, Any]:
    """请求体的 Schema，供 OpenAPI 文档使用。"""
    return object_schema(cls)


def decode_body(cls: type, payload: JsonValue | None) -> object:
    """把 JSON 值按 dataclass 注解解成一个实例。

    :raises ApiError: 400，消息里带字段路径（``body.timeout`` 这类）。
    """
    if payload is None:
        payload = {}
    if not isinstance(payload, dict):
        raise bad_request(f"请求体必须是一个 JSON 对象，收到 {type(payload).__name__}")
    hints = get_type_hints(cls)
    known = {field.name for field in dataclasses.fields(cls)}
    unknown = sorted(set(payload) - known)
    if unknown:
        raise bad_request(f"未知字段: {', '.join(unknown)}")
    values: dict[str, object] = {}
    for field in dataclasses.fields(cls):
        if field.name not in payload:
            if (
                field.default is dataclasses.MISSING
                and field.default_factory is dataclasses.MISSING
            ):
                raise bad_request(f"缺少必填字段: {field.name}")
            continue
        raw = payload[field.name]
        values[field.name] = _coerce(hints.get(field.name, field.type), raw, field.name)
    return cls(**values)


def _coerce(annotation: object, value: JsonValue, path: str) -> object:
    """按注解校验并转换一个 JSON 值。"""
    origin = get_origin(annotation)
    if origin in (Union, types.UnionType):
        args = get_args(annotation)
        if value is None and type(None) in args:
            return None
        errors: list[ApiError] = []
        for candidate in args:
            if candidate is type(None):
                continue
            try:
                return _coerce(candidate, value, path)
            except ApiError as exc:
                errors.append(exc)
        detail = errors[0].message if errors else "类型不匹配"
        raise bad_request(f"{path}: {detail}")
    if origin is Literal:
        options = list(get_args(annotation))
        if value not in options:
            raise bad_request(f"{path}: 必须是 {', '.join(map(str, options))} 之一")
        return value
    if origin in (list, set, tuple):
        if not isinstance(value, list):
            raise bad_request(f"{path}: 必须是数组")
        args = get_args(annotation)
        if not args:
            return value
        return [_coerce(args[0], item, f"{path}[{index}]") for index, item in enumerate(value)]
    if origin is dict:
        if not isinstance(value, dict):
            raise bad_request(f"{path}: 必须是对象")
        args = get_args(annotation)
        if len(args) != 2:
            return value
        return {key: _coerce(args[1], item, f"{path}.{key}") for key, item in value.items()}
    if annotation is bool:
        if not isinstance(value, bool):
            raise bad_request(f"{path}: 必须是布尔值")
        return value
    if annotation is int:
        if isinstance(value, bool) or not isinstance(value, int):
            raise bad_request(f"{path}: 必须是整数")
        return value
    if annotation is float:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise bad_request(f"{path}: 必须是数字")
        return float(value)
    if annotation is str:
        if not isinstance(value, str):
            raise bad_request(f"{path}: 必须是字符串")
        return value
    if isinstance(annotation, type) and dataclasses.is_dataclass(annotation):
        if not isinstance(value, dict):
            raise bad_request(f"{path}: 必须是对象")
        return decode_body(annotation, typing.cast("JsonValue", value))
    return value


def _json_values(values: list[object]) -> list[Any]:
    """枚举值 → JSON 值。非 JSON 类型（例如 ``Enum`` 的自定义值）按字符串处理。"""
    converted: list[Any] = []
    for value in values:
        if isinstance(value, (str, int, float, bool)) or value is None:
            converted.append(value)
        else:
            converted.append(str(value))
    return converted
