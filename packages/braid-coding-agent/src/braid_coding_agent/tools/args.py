"""工具参数的类型收窄。

工具的 ``execute`` 拿到的是 ``dict[str, JsonValue]``——Agent 循环在校验**之前**已经把
schema 对过一遍（``braid_ai.validation``），所以这里的每个字段都应该是声明好的类型。
类型检查器看不到这层保证，于是需要一次收窄。

**用 ``assert`` 收窄类型**：走到 ``execute`` 说明 schema 已经通过，类型不对意味着
这层保证失效了（有人绕过循环直接调工具，或者 schema 与读取代码不一致）。这时应当就地失败并
暴露 bug；把它伪装成"模型参数错了"会让模型重试一百次也不会成功，还掩盖了真正的问题。
"""

from __future__ import annotations

from braid_ai.types import JsonValue


def string_arg(args: dict[str, JsonValue], name: str) -> str:
    value = args.get(name)
    assert isinstance(value, str), f"参数 {name} 应为字符串，实际是 {type(value).__name__}"
    return value


def optional_string_arg(args: dict[str, JsonValue], name: str) -> str | None:
    value = args.get(name)
    if value is None:
        return None
    assert isinstance(value, str), f"参数 {name} 应为字符串，实际是 {type(value).__name__}"
    return value


def integer_arg(args: dict[str, JsonValue], name: str) -> int:
    value = args.get(name)
    assert isinstance(value, int) and not isinstance(value, bool), (
        f"参数 {name} 应为整数，实际是 {type(value).__name__}"
    )
    return value


def optional_integer_arg(args: dict[str, JsonValue], name: str) -> int | None:
    value = args.get(name)
    if value is None:
        return None
    assert isinstance(value, int) and not isinstance(value, bool), (
        f"参数 {name} 应为整数，实际是 {type(value).__name__}"
    )
    return value


def optional_number_arg(args: dict[str, JsonValue], name: str) -> float | None:
    """JSON 里 ``1`` 与 ``1.0`` 都合法；统一收成 ``float``。"""
    value = args.get(name)
    if value is None:
        return None
    assert isinstance(value, (int, float)) and not isinstance(value, bool), (
        f"参数 {name} 应为数字，实际是 {type(value).__name__}"
    )
    return float(value)


def optional_bool_arg(args: dict[str, JsonValue], name: str) -> bool | None:
    value = args.get(name)
    if value is None:
        return None
    assert isinstance(value, bool), f"参数 {name} 应为布尔值，实际是 {type(value).__name__}"
    return value


def object_list_arg(args: dict[str, JsonValue], name: str) -> list[dict[str, JsonValue]]:
    """取一个"对象数组"参数（``edit`` 的 ``edits``）。"""
    value = args.get(name)
    assert isinstance(value, list), f"参数 {name} 应为数组，实际是 {type(value).__name__}"
    items: list[dict[str, JsonValue]] = []
    for item in value:
        assert isinstance(item, dict), f"参数 {name} 的每一项应为对象，实际是 {type(item).__name__}"
        items.append(item)
    return items


__all__ = [
    "integer_arg",
    "object_list_arg",
    "optional_bool_arg",
    "optional_integer_arg",
    "optional_number_arg",
    "optional_string_arg",
    "string_arg",
]
