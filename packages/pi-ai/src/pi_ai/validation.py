"""工具参数校验：在执行之前把模型给的 JSON 对上工具的 schema。

对应上游 `pi/packages/ai/src/utils/validation.ts` 的 ``validateToolArguments``。
这个函数只有一件事要做：**给出可以执行的参数，或者给出一条模型能读懂的错误**。

为什么校验在 pi-ai 而不是 pi-agent：

- 工具的 schema 属于**模型边界协议**（它和工具声明一起发给 Provider），与 Agent 循环的
  内部概念无关；
- 上游把它放在 ``@earendil-works/pi-ai``，MCP 工具的入参校验（S19）也复用同一份。

## 三条与上游一致的判定

1. **``arguments_error`` 优先**。Provider 解析不出完整 JSON 时已经记下了原因，这里
   直接照抄，不再拿 ``{}`` 去撞 schema——否则模型收到的错误会变成"缺少必填字段"，
   掩盖真正的"参数被截断"。
2. **校验失败是异常，不是返回值**。调用方（Agent 循环）要把异常翻译成
   ``is_error=True`` 的工具结果，异常里必须带足信息：哪个字段、为什么、收到的原文。
3. **不改调用方的对象**。校验前深拷贝，工具拿到的参数可以随便改。

## 两处刻意与上游不同（见 PARITY.md P-23）

- **不做类型强制转换**。上游用 typebox 的 ``Value.Convert`` 加一层手写的
  ``coerceWithJsonSchema``，把 ``"5"`` 变成 ``5``、``"true"`` 变成 ``true``、
  缺省的 ``null`` 变成 ``0``/``""``/``false``。那是 40 多家 Provider 的参数口味差异，
  属于厂商适配；Python 侧按 schema 严格判定，类型不对就报错，让模型重新发起。
- **不做可选 null 归一化**。上游会把可选字段的显式 ``null`` 删掉再校验。这里保留原样，
  由 schema 决定 ``null`` 是否合法（通常不合法，因为字段类型是 ``string``/``integer``）。
"""

from __future__ import annotations

import copy
import json
from collections.abc import Iterator, Mapping, Sequence
from typing import Final, Protocol, cast

from jsonschema import Draft202012Validator
from jsonschema.exceptions import ValidationError

from pi_ai.types import JsonValue, ToolCall

#: 校验错误里"收到的参数"的缩进。与上游一致，便于模型逐行读懂自己的输出。
_JSON_INDENT: Final[int] = 2


class _SchemaValidator(Protocol):
    """本模块用到的 jsonschema 能力，只有 ``iter_errors`` 一个。

    jsonschema 的类型标注把 ``iter_errors`` 声明成一串重载，其中一个带 ``Unknown``，
    pyright strict 会在**访问这个成员**时报 partially unknown。铸造一次具体形状，
    后面所有代码都不必再和第三方标注纠缠（PLAN §3.5：边界处收敛，不让 Any 扩散）。
    """

    def iter_errors(self, instance: object) -> Iterator[ValidationError]: ...


def _validator(parameters: Mapping[str, JsonValue]) -> _SchemaValidator:
    """按 schema 造校验器。固定用 Draft 2020-12：跟随"最新版本"会让行为随依赖漂移。"""
    return cast("_SchemaValidator", Draft202012Validator(dict(parameters)))


#: 空 schema 的校验器：任何 JSON 对象都合法。工具不声明参数时用它，省掉一次分支判断。
_EMPTY_VALIDATOR: Final[_SchemaValidator] = _validator({})


class ToolArgumentsError(ValueError):
    """工具参数不合法。

    消息体的形状与上游一致：首行说明哪个工具失败，随后每条错误一行，最后附上
    收到的参数原文。这段文本会原样成为工具结果的内容，因此它**同时是给模型看的**：
    模型需要知道哪个字段错了，才可能改对。
    """


def validate_tool_arguments(
    parameters: Mapping[str, JsonValue],
    tool_call: ToolCall,
) -> dict[str, JsonValue]:
    """按工具的 JSON Schema 校验参数，返回可以执行的副本。

    :param parameters: 工具的 ``parameters``（原始 JSON Schema，可为空对象）。
    :param tool_call: 模型给出的调用。只用它取 ``name``/``arguments``/``arguments_error``。
    :returns: 深拷贝后的参数对象。工具可以安全地修改它。
    :raises ToolArgumentsError: 参数解析失败、缺必填字段、类型不符、约束不满足。
    """
    if tool_call.arguments_error:
        raise ToolArgumentsError(
            f'Invalid arguments for tool "{tool_call.name}": {tool_call.arguments_error}'
        )

    arguments = copy.deepcopy(dict(tool_call.arguments))
    validator = _EMPTY_VALIDATOR if not parameters else _validator(parameters)
    errors = sorted(validator.iter_errors(arguments), key=_sort_key)
    if not errors:
        return arguments

    lines = "\n".join(_describe_error(error) for error in errors)
    received = json.dumps(tool_call.arguments, ensure_ascii=False, indent=_JSON_INDENT)
    raise ToolArgumentsError(
        f'Validation failed for tool "{tool_call.name}":\n{lines}'
        f"\n\nReceived arguments:\n{received}"
    )


def _sort_key(error: ValidationError) -> tuple[str, str]:
    """按字段路径排序。

    ``iter_errors`` 的顺序由 schema 的遍历顺序决定，同一份 schema 稳定，不同 schema
    之间不可比。排一次序，让"第一个错误"在多字段同时出错时也是确定的。
    """
    return (".".join(str(part) for part in error.absolute_path), error.message)


def _describe_error(error: ValidationError) -> str:
    """一条错误 → ``  - <path>: <message>``。

    ``required`` 单独处理：jsonschema 把路径指向**父对象**，只说"缺少某个属性"，
    读者还得自己看出缺的是哪个。上游把它改写成 ``父路径.缺失字段``，这里照做。
    """
    instance: object = error.instance
    if error.validator == "required" and isinstance(instance, dict):
        parent = _format_path(error.absolute_path)
        required = cast("list[str]", error.validator_value)
        present = cast("dict[str, JsonValue]", instance)
        missing = [name for name in required if name not in present]
        return "\n".join(f"  - {_join(parent, name)}: {error.message}" for name in missing)
    return f"  - {_format_path(error.absolute_path)}: {error.message}"


def _format_path(path: Sequence[int | str]) -> str:
    """``deque`` 形式的绝对路径 → 点分路径；根路径写成 ``root``（与上游一致）。"""
    return ".".join(str(part) for part in path) or "root"


def _join(parent: str, name: str) -> str:
    return name if parent == "root" else f"{parent}.{name}"


__all__ = ["ToolArgumentsError", "validate_tool_arguments"]
