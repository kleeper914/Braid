"""S06 契约测试：工具参数校验。

校验函数是"模型输出"与"工具入参"之间唯一的一道闸门，因此测试围绕三条不变量：

1. **合法的参数原样通过**，且返回的是副本——工具改它不能影响转录里的工具调用块；
2. **不合法的参数变成一条可读的错误**，必须说清哪个字段、为什么、收到的是什么；
3. **``arguments_error`` 直接照抄**，不能被"缺少必填字段"这种次生错误盖住。

``root``、点分路径、``  - `` 缩进这些格式细节都写了断言：它们会原样进入工具结果、
被模型读到，改一次就等于改一次提示词（PARITY P-23 只允许"不做类型转换"这一处差异）。
"""

from __future__ import annotations

import pytest

from pi_ai.types import ToolCall
from pi_ai.validation import ToolArgumentsError, validate_tool_arguments

WEATHER_SCHEMA: dict[str, object] = {
    "type": "object",
    "properties": {
        "city": {"type": "string", "description": "城市名"},
        "days": {"type": "integer", "minimum": 1, "maximum": 7},
        "unit": {"type": "string", "enum": ["c", "f"]},
    },
    "required": ["city"],
    "additionalProperties": False,
}


def call(arguments: dict[str, object], *, name: str = "get_weather") -> ToolCall:
    return ToolCall(id="call_1", name=name, arguments=arguments)  # type: ignore[arg-type]


# ------------------------------------------------------------------------ 合法


async def test_valid_arguments_pass_through_as_a_copy() -> None:
    tool_call = call({"city": "北京", "days": 2})
    arguments = validate_tool_arguments(WEATHER_SCHEMA, tool_call)

    assert arguments == {"city": "北京", "days": 2}
    arguments["city"] = "上海"
    assert tool_call.arguments == {"city": "北京", "days": 2}


async def test_empty_schema_accepts_any_object() -> None:
    """不声明参数的工具：空 schema 等价于"什么都收"，不需要单独的代码路径。"""
    assert validate_tool_arguments({}, call({"anything": [1, 2]})) == {"anything": [1, 2]}


# ------------------------------------------------------------------------ 非法


async def test_missing_required_field_is_reported_with_its_own_path() -> None:
    with pytest.raises(ToolArgumentsError) as caught:
        validate_tool_arguments(WEATHER_SCHEMA, call({"days": 3}))

    message = str(caught.value)
    assert message.startswith('Validation failed for tool "get_weather":')
    assert "  - city: 'city' is a required property" in message
    assert '"days": 3' in message


async def test_nested_field_path_is_dotted() -> None:
    schema = {
        "type": "object",
        "properties": {"filter": {"type": "object", "properties": {"city": {"type": "string"}}}},
    }
    with pytest.raises(ToolArgumentsError) as caught:
        validate_tool_arguments(schema, call({"filter": {"city": 7}}))

    assert "  - filter.city: 7 is not of type 'string'" in str(caught.value)


async def test_root_level_type_error_uses_the_root_label() -> None:
    with pytest.raises(ToolArgumentsError) as caught:
        validate_tool_arguments({"type": "array"}, call({}))

    assert "  - root: {} is not of type 'array'" in str(caught.value)


async def test_string_where_integer_expected_is_rejected_not_coerced() -> None:
    """上游会把 ``"3"`` 转成 ``3``；Python 侧要求模型自己改（PARITY P-23）。"""
    with pytest.raises(ToolArgumentsError) as caught:
        validate_tool_arguments(WEATHER_SCHEMA, call({"city": "北京", "days": "3"}))

    assert "  - days: '3' is not of type 'integer'" in str(caught.value)


async def test_bool_is_not_an_integer() -> None:
    """``bool`` 是 ``int`` 的子类，但 JSON 里它不是整数——不能让 ``true`` 混过 ``integer``。"""
    with pytest.raises(ToolArgumentsError):
        validate_tool_arguments(WEATHER_SCHEMA, call({"city": "北京", "days": True}))


async def test_enum_and_range_violations_are_reported() -> None:
    with pytest.raises(ToolArgumentsError) as caught:
        validate_tool_arguments(WEATHER_SCHEMA, call({"city": "北京", "days": 9, "unit": "k"}))

    message = str(caught.value)
    assert "  - days: 9 is greater than the maximum of 7" in message
    assert "  - unit: 'k' is not one of ['c', 'f']" in message


async def test_additional_properties_are_rejected_when_schema_forbids_them() -> None:
    with pytest.raises(ToolArgumentsError) as caught:
        validate_tool_arguments(WEATHER_SCHEMA, call({"city": "北京", "wind": 3}))

    assert "Additional properties are not allowed ('wind' was unexpected)" in str(caught.value)


async def test_arguments_error_is_copied_verbatim() -> None:
    """参数被截断时，Provider 已经把原因记在 ``arguments_error``；不要用 schema 再猜一次。"""
    tool_call = ToolCall(id="call_1", name="get_weather", arguments_error="Unterminated string")

    with pytest.raises(ToolArgumentsError) as caught:
        validate_tool_arguments(WEATHER_SCHEMA, tool_call)

    assert str(caught.value) == 'Invalid arguments for tool "get_weather": Unterminated string'


async def test_errors_are_sorted_by_path() -> None:
    """同一次校验里的多条错误按路径排序，模型看到的顺序才是稳定的。"""
    with pytest.raises(ToolArgumentsError) as caught:
        validate_tool_arguments(WEATHER_SCHEMA, call({"days": 9, "unit": "k"}))

    lines = [line for line in str(caught.value).splitlines() if line.startswith("  - ")]
    assert lines == ["  - city: 'city' is a required property", *lines[1:]]
    # 三个错误：days 越界、unit 不在枚举、city 缺失。首行是 city，其余按路径排序。
    assert len(lines) == 3
