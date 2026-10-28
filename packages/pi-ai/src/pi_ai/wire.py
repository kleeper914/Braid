"""消息的 JSON（wire）映射。

上游 TS 里"消息"就是普通对象，``JSON.stringify(message)`` 直接得到 wire 格式，
没有序列化层。Python 用 dataclass 建模后必须显式给出两个方向的映射：

- :func:`message_to_wire`：内存 → JSON。snake_case 转 camelCase，``None`` 省略，
  ``extra`` 合并（显式字段优先）。
- :func:`message_from_wire`：JSON → 内存。camelCase 转 snake_case，未知字段收进
  ``extra``，判别字段严格校验。

两端不对称是有意的——**读严格、写信任**：wire 来自磁盘或网络，属于不可信输入，
错误必须定位到具体字段；而写出去的对象由内部构造，形状已经由类型检查保证。

为什么不在 dataclass 上直接用 camelCase 字段名？因为那样每个字段都得写一遍
``"cacheRead"`` 这类字符串，改名靠全文搜索，Python 代码里还混进 TS 风格命名。
把映射收在一个模块里，加一个字段只需动两处：类型里加、这里加一行。

时间戳校验值得单独说：消息内时间戳是**毫秒整数**，会话 entry 的时间戳是
**ISO 8601 字符串**。两者混用是最常见的错误，所以 ``_as_int`` 遇到字符串时
会在错误信息里直接点明这一点。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import cast

from pi_ai.types import (
    AssistantMessage,
    ContentBlock,
    Cost,
    ImageContent,
    JsonValue,
    Message,
    ModelThinkingLevel,
    StopReason,
    SystemMessage,
    TextContent,
    ThinkingContent,
    Tool,
    ToolCall,
    ToolReference,
    ToolResultMessage,
    Usage,
    UserMessage,
)

# 各角色已知字段。不在这张表里的键一律进 extra。
_SYSTEM_KEYS = frozenset({"role", "content", "sections", "toolsAdded", "toolsRemoved", "timestamp"})
_USER_KEYS = frozenset({"role", "content", "timestamp"})
_ASSISTANT_KEYS = frozenset(
    {
        "role",
        "content",
        "api",
        "provider",
        "model",
        "responseModel",
        "responseId",
        "providerThinkingLevel",
        "thinkingLevel",
        "usage",
        "stopReason",
        "errorMessage",
        "rawStopReason",
        "endTurn",
        "timestamp",
        "durationMs",
    }
)
_TOOL_RESULT_KEYS = frozenset(
    {
        "role",
        "toolCallId",
        "toolName",
        "content",
        "details",
        "usage",
        "isError",
        "timestamp",
        "durationMs",
    }
)
_TOOL_KEYS = frozenset({"name", "description", "parameters"})
_TOOL_CALL_KEYS = frozenset({"type", "id", "name", "arguments", "argumentsError"})

_STOP_REASONS = frozenset({"pending", "stop", "length", "toolUse", "error", "aborted", "deferred"})
_THINKING_LEVELS = frozenset({"off", "minimal", "low", "medium", "high", "xhigh", "max"})


class WireError(ValueError):
    """wire 数据形状不符合协议。

    只在**读**的时候抛：外部输入不可信，错误要立刻暴露，并且能指到具体字段。
    写的时候不抛——写出去的对象由类型系统保证形状，运行时再校验一遍只是浪费。
    """


# --------------------------------------------------------------------------- 读取


def message_from_wire(data: Mapping[str, JsonValue]) -> Message:
    """把一条 wire 消息读成对应的 dataclass。

    :raises WireError: ``role`` 未知、判别字段非法、时间戳不是毫秒整数等。
    """
    # 用 dict 而不是 Mapping 做判断：签名声明 Mapping 是给调用方的类型承诺，
    # 但会话文件里一行可能是数组或标量，这里要把它挡成 WireError 而不是 AttributeError。
    if not isinstance(data, dict):
        raise WireError(f"消息必须是 JSON 对象，实际是 {type(data).__name__}")
    role = data.get("role")
    if role == "system":
        return _system_from_wire(data)
    if role == "user":
        return _user_from_wire(data)
    if role == "assistant":
        return _assistant_from_wire(data)
    if role == "toolResult":
        return _tool_result_from_wire(data)
    raise WireError(f"未知消息 role: {role!r}；合法值是 system/user/assistant/toolResult")


def _system_from_wire(data: Mapping[str, JsonValue]) -> SystemMessage:
    raw_content = data.get("content", "")
    text_content: str | list[TextContent]
    if isinstance(raw_content, str):
        # 保持原形态：字符串进、字符串出。读入即改写成数组的话，往返测试就分不清
        # "差异来自归一化"还是"差异来自 bug"（PLAN S01 契约）。
        text_content = raw_content
    elif isinstance(raw_content, list):
        text_content = _text_blocks(
            _content_blocks(raw_content, "system.content"), "system.content"
        )
    else:
        raise WireError(
            f"system.content 必须是字符串或 TextContent 数组，实际是 {type(raw_content).__name__}"
        )

    raw_sections = data.get("sections")
    sections = None if raw_sections is None else _sections_from_wire(raw_sections)

    raw_added = data.get("toolsAdded")
    tools_added = (
        None
        if raw_added is None
        else [_tool_from_wire(item) for item in _as_list(raw_added, "system.toolsAdded")]
    )

    raw_removed = data.get("toolsRemoved")
    tools_removed = (
        None
        if raw_removed is None
        else [
            _tool_reference_from_wire(item) for item in _as_list(raw_removed, "system.toolsRemoved")
        ]
    )

    return SystemMessage(
        timestamp=_timestamp(data, "system"),
        content=text_content,
        sections=sections,
        tools_added=tools_added,
        tools_removed=tools_removed,
        extra=_extra(data, _SYSTEM_KEYS),
    )


def _user_from_wire(data: Mapping[str, JsonValue]) -> UserMessage:
    raw_content = data.get("content", "")
    user_content: str | list[TextContent | ImageContent]
    if isinstance(raw_content, str):
        user_content = raw_content
    elif isinstance(raw_content, list):
        user_content = _text_or_image_blocks(
            _content_blocks(raw_content, "user.content"), "user.content"
        )
    else:
        raise WireError(
            f"user.content 必须是字符串或内容块数组，实际是 {type(raw_content).__name__}"
        )

    return UserMessage(
        timestamp=_timestamp(data, "user"),
        content=user_content,
        extra=_extra(data, _USER_KEYS),
    )


def _assistant_from_wire(data: Mapping[str, JsonValue]) -> AssistantMessage:
    raw_content = data.get("content")
    if not isinstance(raw_content, list):
        raise WireError("assistant.content 必须是内容块数组（助手的文本也放在块里）")
    blocks = _assistant_blocks(
        _content_blocks(raw_content, "assistant.content"), "assistant.content"
    )

    raw_usage = data.get("usage")
    return AssistantMessage(
        timestamp=_timestamp(data, "assistant"),
        content=blocks,
        api=_as_str(data.get("api", ""), "assistant.api"),
        provider=_as_str(data.get("provider", ""), "assistant.provider"),
        model=_as_str(data.get("model", ""), "assistant.model"),
        usage=Usage() if raw_usage is None else _usage_from_wire(raw_usage),
        stop_reason=_stop_reason(data.get("stopReason", "pending")),
        response_model=_opt_str(data, "responseModel"),
        response_id=_opt_str(data, "responseId"),
        provider_thinking_level=_opt_str(data, "providerThinkingLevel"),
        thinking_level=_opt_thinking_level(data, "thinkingLevel"),
        error_message=_opt_str(data, "errorMessage"),
        raw_stop_reason=_opt_str(data, "rawStopReason"),
        end_turn=_opt_bool(data, "endTurn"),
        duration_ms=_opt_int(data, "durationMs"),
        extra=_extra(data, _ASSISTANT_KEYS),
    )


def _tool_result_from_wire(data: Mapping[str, JsonValue]) -> ToolResultMessage:
    raw_content = data.get("content")
    if not isinstance(raw_content, list):
        raise WireError("toolResult.content 必须是内容块数组（没有内容就写 []）")
    blocks = _text_or_image_blocks(
        _content_blocks(raw_content, "toolResult.content"), "toolResult.content"
    )

    raw_usage = data.get("usage")
    return ToolResultMessage(
        timestamp=_timestamp(data, "toolResult"),
        tool_call_id=_as_str(data.get("toolCallId", ""), "toolResult.toolCallId"),
        tool_name=_as_str(data.get("toolName", ""), "toolResult.toolName"),
        content=blocks,
        details=data.get("details"),
        usage=None if raw_usage is None else _usage_from_wire(raw_usage),
        is_error=_as_bool(data.get("isError", False), "toolResult.isError"),
        duration_ms=_opt_int(data, "durationMs"),
        extra=_extra(data, _TOOL_RESULT_KEYS),
    )


def _content_blocks(raw: list[JsonValue], where: str) -> list[ContentBlock]:
    """解析任意内容块。块类型是否允许出现在这条消息里，由调用方再判一次。"""
    return [_block_from_wire(item, f"{where}[{index}]") for index, item in enumerate(raw)]


def _text_blocks(blocks: list[ContentBlock], where: str) -> list[TextContent]:
    result: list[TextContent] = []
    for index, block in enumerate(blocks):
        if not isinstance(block, TextContent):
            raise WireError(f"{where}[{index}] 不允许 {block.type} 块：系统消息只装文本")
        result.append(block)
    return result


def _text_or_image_blocks(
    blocks: list[ContentBlock], where: str
) -> list[TextContent | ImageContent]:
    result: list[TextContent | ImageContent] = []
    for index, block in enumerate(blocks):
        if not isinstance(block, (TextContent, ImageContent)):
            raise WireError(f"{where}[{index}] 不允许 {block.type} 块：这里只接受 text/image")
        result.append(block)
    return result


def _assistant_blocks(
    blocks: list[ContentBlock], where: str
) -> list[TextContent | ThinkingContent | ToolCall]:
    result: list[TextContent | ThinkingContent | ToolCall] = []
    for index, block in enumerate(blocks):
        if not isinstance(block, (TextContent, ThinkingContent, ToolCall)):
            raise WireError(f"{where}[{index}] 不允许 {block.type} 块：助手消息不接受图片")
        result.append(block)
    return result


def _block_from_wire(raw: JsonValue, where: str) -> ContentBlock:
    data = _as_dict(raw, where)
    block_type = data.get("type")
    if block_type == "text":
        return TextContent(
            text=_as_str(data.get("text", ""), f"{where}.text"),
            text_signature=_opt_str(data, "textSignature"),
        )
    if block_type == "thinking":
        return ThinkingContent(
            thinking=_as_str(data.get("thinking", ""), f"{where}.thinking"),
            thinking_signature=_opt_str(data, "thinkingSignature"),
            redacted=_as_bool(data.get("redacted", False), f"{where}.redacted"),
        )
    if block_type == "image":
        return ImageContent(
            data=_as_str(data.get("data", ""), f"{where}.data"),
            mime_type=_as_str(data.get("mimeType", ""), f"{where}.mimeType"),
        )
    if block_type == "toolCall":
        return ToolCall(
            id=_as_str(data.get("id", ""), f"{where}.id"),
            name=_as_str(data.get("name", ""), f"{where}.name"),
            arguments=_as_dict(data.get("arguments", {}), f"{where}.arguments"),
            arguments_error=_opt_str(data, "argumentsError"),
            extra=_extra(data, _TOOL_CALL_KEYS),
        )
    raise WireError(f"{where}.type 未知: {block_type!r}")


def _sections_from_wire(raw: JsonValue) -> dict[str, str | None]:
    data = _as_dict(raw, "system.sections")
    sections: dict[str, str | None] = {}
    for name, value in data.items():
        if value is not None and not isinstance(value, str):
            raise WireError(f"system.sections[{name!r}] 必须是字符串或 null")
        sections[name] = value
    return sections


def _tool_from_wire(raw: JsonValue) -> Tool:
    data = _as_dict(raw, "tool")
    return Tool(
        name=_as_str(data.get("name", ""), "tool.name"),
        description=_as_str(data.get("description", ""), "tool.description"),
        parameters=_as_dict(data.get("parameters", {}), "tool.parameters"),
        extra=_extra(data, _TOOL_KEYS),
    )


def _tool_reference_from_wire(raw: JsonValue) -> ToolReference:
    data = _as_dict(raw, "toolReference")
    return ToolReference(
        name=_as_str(data.get("name", ""), "toolReference.name"),
        extra=_extra(data, frozenset({"name"})),
    )


def _usage_from_wire(raw: JsonValue) -> Usage:
    """用量读宽松一些：缺字段按 0 处理，别让一条残缺的 usage 卡住整次会话恢复。"""
    data = _as_dict(raw, "usage")
    raw_cost = data.get("cost")
    return Usage(
        input=_as_int(data.get("input", 0), "usage.input"),
        output=_as_int(data.get("output", 0), "usage.output"),
        cache_read=_as_int(data.get("cacheRead", 0), "usage.cacheRead"),
        cache_write=_as_int(data.get("cacheWrite", 0), "usage.cacheWrite"),
        total_tokens=_as_int(data.get("totalTokens", 0), "usage.totalTokens"),
        cost=Cost() if raw_cost is None else _cost_from_wire(raw_cost),
        cache_write_1h=_opt_int(data, "cacheWrite1h"),
        reasoning=_opt_int(data, "reasoning"),
    )


def _cost_from_wire(raw: JsonValue) -> Cost:
    data = _as_dict(raw, "usage.cost")
    return Cost(
        input=_as_float(data.get("input", 0.0), "usage.cost.input"),
        output=_as_float(data.get("output", 0.0), "usage.cost.output"),
        cache_read=_as_float(data.get("cacheRead", 0.0), "usage.cost.cacheRead"),
        cache_write=_as_float(data.get("cacheWrite", 0.0), "usage.cost.cacheWrite"),
        total=_as_float(data.get("total", 0.0), "usage.cost.total"),
        total_from_provider=_opt_bool(data, "totalFromProvider"),
    )


# --------------------------------------------------------------------------- 写入


def message_to_wire(message: Message) -> dict[str, JsonValue]:
    """把消息写成 wire JSON。字段顺序与上游 TS 声明一致，便于和 fixture 对读。"""
    # 用 match 而不是 isinstance 链：四种角色穷举后不需要再写一个"不可能到达"的分支，
    # 类型检查器也能在每一步完成收窄。
    match message:
        case SystemMessage():
            return _system_to_wire(message)
        case UserMessage():
            return _user_to_wire(message)
        case AssistantMessage():
            return _assistant_to_wire(message)
        case ToolResultMessage():
            return _tool_result_to_wire(message)
        case _:
            raise TypeError(f"不是协议消息: {type(message).__name__}")


def _system_to_wire(message: SystemMessage) -> dict[str, JsonValue]:
    wire: dict[str, JsonValue] = {"role": "system", "content": _content_to_wire(message.content)}
    if message.sections is not None:
        sections: dict[str, JsonValue] = {}
        for name, text in message.sections.items():
            sections[name] = text
        wire["sections"] = sections
    if message.tools_added is not None:
        added: list[JsonValue] = [_tool_to_wire(tool) for tool in message.tools_added]
        wire["toolsAdded"] = added
    if message.tools_removed is not None:
        removed: list[JsonValue] = [_tool_reference_to_wire(ref) for ref in message.tools_removed]
        wire["toolsRemoved"] = removed
    wire["timestamp"] = message.timestamp
    _merge_extra(wire, message.extra)
    return wire


def _user_to_wire(message: UserMessage) -> dict[str, JsonValue]:
    wire: dict[str, JsonValue] = {"role": "user", "content": _content_to_wire(message.content)}
    wire["timestamp"] = message.timestamp
    _merge_extra(wire, message.extra)
    return wire


def _assistant_to_wire(message: AssistantMessage) -> dict[str, JsonValue]:
    blocks: list[JsonValue] = [_block_to_wire(block) for block in message.content]
    wire: dict[str, JsonValue] = {
        "role": "assistant",
        "content": blocks,
        "api": message.api,
        "provider": message.provider,
        "model": message.model,
    }
    if message.response_model is not None:
        wire["responseModel"] = message.response_model
    if message.response_id is not None:
        wire["responseId"] = message.response_id
    if message.provider_thinking_level is not None:
        wire["providerThinkingLevel"] = message.provider_thinking_level
    if message.thinking_level is not None:
        wire["thinkingLevel"] = message.thinking_level
    wire["usage"] = _usage_to_wire(message.usage)
    wire["stopReason"] = message.stop_reason
    if message.error_message is not None:
        wire["errorMessage"] = message.error_message
    if message.raw_stop_reason is not None:
        wire["rawStopReason"] = message.raw_stop_reason
    if message.end_turn is not None:
        wire["endTurn"] = message.end_turn
    wire["timestamp"] = message.timestamp
    if message.duration_ms is not None:
        wire["durationMs"] = message.duration_ms
    _merge_extra(wire, message.extra)
    return wire


def content_to_wire(content: str | Sequence[ContentBlock]) -> JsonValue:
    """内容（字符串或内容块数组）→ wire JSON。

    消息映射内部用；S09 的会话条目（``custom_message``、``context_edit``）携带
    同一种内容形状，公开出来避免会话层复制块序列化逻辑。
    """
    return _content_to_wire(content)


def user_content_from_wire(raw: JsonValue, where: str) -> str | list[TextContent | ImageContent]:
    """读取 ``str | (TextContent | ImageContent)[]`` 两种形态的内容。

    user 消息与 S09 的 ``custom_message``/``context_edit`` 条目共用这个形状：
    字符串保持字符串（不归一化），数组只允许 text/image 块。
    """
    if isinstance(raw, str):
        return raw
    if isinstance(raw, list):
        return _text_or_image_blocks(_content_blocks(raw, where), where)
    raise WireError(f"{where} 必须是字符串或内容块数组，实际是 {type(raw).__name__}")


def usage_to_wire(usage: Usage) -> dict[str, JsonValue]:
    """Usage → wire JSON。S09 的 ``usage``/``compaction`` 条目要单独携带用量。"""
    return _usage_to_wire(usage)


def usage_from_wire(raw: JsonValue) -> Usage:
    """从 wire JSON 读 Usage。缺字段按 0 处理，与消息内 usage 的读取一致。"""
    return _usage_from_wire(raw)


def _tool_result_to_wire(message: ToolResultMessage) -> dict[str, JsonValue]:
    blocks: list[JsonValue] = [_block_to_wire(block) for block in message.content]
    wire: dict[str, JsonValue] = {
        "role": "toolResult",
        "toolCallId": message.tool_call_id,
        "toolName": message.tool_name,
        "content": blocks,
    }
    if message.details is not None:
        wire["details"] = message.details
    if message.usage is not None:
        wire["usage"] = _usage_to_wire(message.usage)
    wire["isError"] = message.is_error
    wire["timestamp"] = message.timestamp
    if message.duration_ms is not None:
        wire["durationMs"] = message.duration_ms
    _merge_extra(wire, message.extra)
    return wire


def _content_to_wire(content: str | Sequence[ContentBlock]) -> JsonValue:
    if isinstance(content, str):
        return content
    return [_block_to_wire(block) for block in content]


def _block_to_wire(block: ContentBlock) -> dict[str, JsonValue]:
    match block:
        case TextContent():
            text: dict[str, JsonValue] = {"type": "text", "text": block.text}
            if block.text_signature is not None:
                text["textSignature"] = block.text_signature
            return text
        case ThinkingContent():
            thinking: dict[str, JsonValue] = {"type": "thinking", "thinking": block.thinking}
            if block.thinking_signature is not None:
                thinking["thinkingSignature"] = block.thinking_signature
            # 上游只在被遮蔽时写 true，从不写 false；写 false 会多出 TS 不会产生的键。
            if block.redacted:
                thinking["redacted"] = True
            return thinking
        case ImageContent():
            return {"type": "image", "data": block.data, "mimeType": block.mime_type}
        case ToolCall():
            call: dict[str, JsonValue] = {
                "type": "toolCall",
                "id": block.id,
                "name": block.name,
                "arguments": dict(block.arguments),
            }
            if block.arguments_error is not None:
                call["argumentsError"] = block.arguments_error
            _merge_extra(call, block.extra)
            return call
        case _:
            raise TypeError(f"不是内容块: {type(block).__name__}")


def _tool_to_wire(tool: Tool) -> dict[str, JsonValue]:
    wire: dict[str, JsonValue] = {
        "name": tool.name,
        "description": tool.description,
        "parameters": dict(tool.parameters),
    }
    _merge_extra(wire, tool.extra)
    return wire


def _tool_reference_to_wire(ref: ToolReference) -> dict[str, JsonValue]:
    wire: dict[str, JsonValue] = {"name": ref.name}
    _merge_extra(wire, ref.extra)
    return wire


def _usage_to_wire(usage: Usage) -> dict[str, JsonValue]:
    cost: dict[str, JsonValue] = {
        "input": usage.cost.input,
        "output": usage.cost.output,
        "cacheRead": usage.cost.cache_read,
        "cacheWrite": usage.cost.cache_write,
        "total": usage.cost.total,
    }
    if usage.cost.total_from_provider is not None:
        cost["totalFromProvider"] = usage.cost.total_from_provider
    wire: dict[str, JsonValue] = {
        "input": usage.input,
        "output": usage.output,
        "cacheRead": usage.cache_read,
        "cacheWrite": usage.cache_write,
    }
    if usage.cache_write_1h is not None:
        wire["cacheWrite1h"] = usage.cache_write_1h
    if usage.reasoning is not None:
        wire["reasoning"] = usage.reasoning
    wire["totalTokens"] = usage.total_tokens
    wire["cost"] = cost
    return wire


def _merge_extra(wire: dict[str, JsonValue], extra: Mapping[str, JsonValue]) -> None:
    """合并未知字段。显式字段优先——即使 extra 里被塞了同名键也不覆盖。"""
    for key, value in extra.items():
        if key not in wire:
            wire[key] = value


# ------------------------------------------------------------------- 文本重放


def content_text(content: str | Sequence[ContentBlock], separator: str = "\n") -> str:
    """取出内容里的文本：字符串原样返回，数组只保留 text 块并按分隔符连接。

    这是 ``content`` 两种形态的**唯一**归一化点。别处（Provider 请求构造、系统消息
    重放）都应该调用它，而不是自己判断 ``isinstance(content, str)``。
    """
    if isinstance(content, str):
        return content
    return separator.join(block.text for block in content if isinstance(block, TextContent))


def system_message_text(message: SystemMessage) -> str:
    """把系统消息渲染成完整提示词：``content`` 在前，``sections`` 按顺序在后。

    与上游 ``getSystemMessageText`` 一致：跳过空片段和值为 ``null`` 的节
    （``null`` 表示"删除这一节"），用空行分隔。

    ``sections`` 的顺序取 dict 的插入顺序。JS 对象会把整数样式的键提到前面，
    Python 不会——所以上游文档也建议避免用整数做节名（见 PARITY.md）。
    """
    parts = [content_text(message.content)]
    for text in (message.sections or {}).values():
        if text is not None:
            parts.append(text)
    return "\n\n".join(part for part in parts if part)


# --------------------------------------------------------------------- 基础校验


def _extra(data: Mapping[str, JsonValue], known: frozenset[str]) -> dict[str, JsonValue]:
    return {key: value for key, value in data.items() if key not in known}


def _timestamp(data: Mapping[str, JsonValue], role: str) -> int:
    if "timestamp" not in data:
        raise WireError(f"{role} 消息缺少 timestamp（毫秒整数）")
    return _as_int(data["timestamp"], f"{role}.timestamp")


def _stop_reason(value: JsonValue) -> StopReason:
    if not isinstance(value, str) or value not in _STOP_REASONS:
        raise WireError(f"assistant.stopReason 非法: {value!r}")
    # 集合成员判断在运行时完成；cast 只是把"已校验"这件事告诉类型检查器。
    return cast("StopReason", value)


def _opt_thinking_level(data: Mapping[str, JsonValue], key: str) -> ModelThinkingLevel | None:
    value = data.get(key)
    if value is None:
        return None
    if not isinstance(value, str) or value not in _THINKING_LEVELS:
        raise WireError(f"assistant.{key} 非法: {value!r}")
    return cast("ModelThinkingLevel", value)


def _as_str(value: JsonValue, where: str) -> str:
    if not isinstance(value, str):
        raise WireError(f"{where} 必须是字符串，实际是 {type(value).__name__}")
    return value


def _as_int(value: JsonValue, where: str) -> int:
    # bool 是 int 的子类：True 会被 isinstance(x, int) 放过，必须先挡掉。
    if isinstance(value, bool):
        raise WireError(f"{where} 必须是整数，收到 bool")
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        # JSON 里写 1.0 也是合法 number，语义等同 1，收下并转成 int。
        if value.is_integer():
            return int(value)
        raise WireError(f"{where} 必须是整数，收到 {value!r}")
    if isinstance(value, str):
        raise WireError(
            f"{where} 必须是毫秒整数，收到字符串 {value!r}；ISO 8601 时间戳属于会话 entry，不是消息"
        )
    raise WireError(f"{where} 必须是整数，实际是 {type(value).__name__}")


def _as_float(value: JsonValue, where: str) -> float:
    if isinstance(value, bool):
        raise WireError(f"{where} 必须是数字，收到 bool")
    if isinstance(value, int | float):
        return float(value)
    raise WireError(f"{where} 必须是数字，实际是 {type(value).__name__}")


def _as_bool(value: JsonValue, where: str) -> bool:
    if not isinstance(value, bool):
        raise WireError(f"{where} 必须是布尔值，实际是 {type(value).__name__}")
    return value


def _as_dict(value: JsonValue, where: str) -> dict[str, JsonValue]:
    if not isinstance(value, dict):
        raise WireError(f"{where} 必须是 JSON 对象，实际是 {type(value).__name__}")
    return value


def _as_list(value: JsonValue, where: str) -> list[JsonValue]:
    if not isinstance(value, list):
        raise WireError(f"{where} 必须是数组，实际是 {type(value).__name__}")
    return value


def _opt_str(data: Mapping[str, JsonValue], key: str) -> str | None:
    value = data.get(key)
    return None if value is None else _as_str(value, key)


def _opt_int(data: Mapping[str, JsonValue], key: str) -> int | None:
    value = data.get(key)
    return None if value is None else _as_int(value, key)


def _opt_bool(data: Mapping[str, JsonValue], key: str) -> bool | None:
    value = data.get(key)
    return None if value is None else _as_bool(value, key)


__all__ = [
    "WireError",
    "content_text",
    "content_to_wire",
    "message_from_wire",
    "message_to_wire",
    "system_message_text",
    "usage_from_wire",
    "usage_to_wire",
    "user_content_from_wire",
]
