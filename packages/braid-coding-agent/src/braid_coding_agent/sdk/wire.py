"""SDK 的 wire 辅助：路径编码、查询参数清洗、JSON 收窄。

同步与异步客户端共用这些函数。类型收窄集中在一处，客户端方法里就不必反复写
``isinstance`` + ``cast``——那种重复最容易在某一处漏掉 ``cast``，让 strict 模式
在无关的位置报错。
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any, cast
from urllib.parse import quote

import httpx

from braid_ai.types import JsonValue

from .errors import BraidApiError

__all__ = ["clean_params", "decode_json", "dict_items", "require_dict", "seg"]


def clean_params(params: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """去掉值为 ``None`` 的查询参数。``False`` 与 ``0`` 要保留。"""
    if params is None:
        return None
    return {key: value for key, value in params.items() if value is not None}


def seg(value: str) -> str:
    """路径段编码。空格、中文与斜杠都按字面值转义，不会意外改变路径结构。"""
    return quote(value, safe="")


def require_dict(value: object) -> dict[str, Any]:
    """收窄成 JSON 对象。不是对象就按服务端违约处理。"""
    if not isinstance(value, dict):
        raise BraidApiError(500, "internal", "服务端返回的不是 JSON 对象")
    return cast("dict[str, Any]", value)


def dict_items(value: object) -> list[dict[str, Any]]:
    """把数组里的对象挑出来。非数组返回空列表，非对象元素跳过。"""
    if not isinstance(value, list):
        return []
    items: list[dict[str, Any]] = []
    for item in cast("list[object]", value):
        if isinstance(item, dict):
            items.append(cast("dict[str, Any]", item))
    return items


def decode_json(response: httpx.Response) -> JsonValue:
    """响应体 → JSON 值。不是 JSON 时返回原文，交给错误构造去描述。"""
    try:
        return cast("JsonValue", response.json())
    except json.JSONDecodeError:
        return response.text
