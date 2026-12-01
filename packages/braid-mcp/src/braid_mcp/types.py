"""MCP 协议的数据形状：握手、能力、工具与结果。

这些类型是 wire 形状的最小建模：客户端真正消费的字段有类型，其余原样透传。
MCP 规范演进很快（``_meta``、``annotations`` 这类字段还在加），把整个规范抄成
dataclass 只会制造一批没人读的字段——未消费的字段进 ``extra``。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from braid_ai.types import JsonValue

#: 客户端请求握手时声明的最新协议版本。
LATEST_PROTOCOL_VERSION = "2025-11-25"

#: 客户端接受的协议版本集合。请求的版本不被服务端支持时，服务端会回答它自己的
#: 最新版本——旧版本因此保留在集合里，兼容基于旧 SDK 的服务端。
SUPPORTED_PROTOCOL_VERSIONS = (LATEST_PROTOCOL_VERSION, "2025-06-18", "2025-03-26", "2024-11-05")


@dataclass(slots=True)
class Implementation:
    """一端（客户端或服务端）的名字与版本，握手时互相交换。"""

    name: str
    version: str
    #: 人类可读的显示名，可选。
    title: str | None = None


@dataclass(slots=True)
class Root:
    """客户端告诉服务端"工作目录在哪"的根 URI。"""

    uri: str
    name: str | None = None


@dataclass(slots=True)
class ClientCapabilities:
    """客户端在 initialize 里声明的能力。本客户端默认只声明 roots。"""

    roots: dict[str, JsonValue] = field(default_factory=dict[str, JsonValue])
    extra: dict[str, JsonValue] = field(default_factory=dict[str, JsonValue])

    def to_wire(self) -> dict[str, JsonValue]:
        """折叠成请求参数里的 capabilities 对象。"""
        wire: dict[str, JsonValue] = {**self.extra}
        if self.roots:
            wire["roots"] = dict(self.roots)
        return wire


@dataclass(slots=True)
class ServerCapabilities:
    """服务端在 initialize 响应里声明的能力。"""

    #: 服务端支持的方法 → 原始能力对象（例如 ``{"tools": {"listChanged": true}}``）。
    raw: dict[str, JsonValue] = field(default_factory=dict[str, JsonValue])

    def supports(self, method: str) -> bool:
        """是否声明了某个能力（tools / resources / prompts / logging / ...）。"""
        return method in self.raw

    def capability(self, method: str) -> dict[str, JsonValue]:
        """取某个能力的原始对象；未声明时为空对象。"""
        value = self.raw.get(method)
        return dict(value) if isinstance(value, dict) else {}


@dataclass(slots=True)
class InitializeResult:
    """initialize 的响应：协商出的版本、服务端能力、服务端信息、可选说明。"""

    protocol_version: str
    capabilities: ServerCapabilities
    server_info: Implementation
    #: 服务端给客户端的使用说明（例如"先调 search 再调 fetch"）。原样透传给上层。
    instructions: str | None = None


@dataclass(slots=True)
class ToolAnnotations:
    """服务端给工具的行为提示。只读/破坏性等提示供权限层参考，不是承诺。"""

    raw: dict[str, JsonValue] = field(default_factory=dict[str, JsonValue])

    def get(self, key: str) -> JsonValue | None:
        return self.raw.get(key)


@dataclass(slots=True)
class McpTool:
    """服务端在 tools/list 里给出的一个工具声明。

    ``input_schema`` 是原始 JSON Schema（``dict``）：MCP 工具的 schema 直接交给
    ``jsonschema`` 校验，中间转一层 pydantic 只会丢信息。
    """

    name: str
    input_schema: dict[str, JsonValue]
    description: str | None = None
    output_schema: dict[str, JsonValue] | None = None
    annotations: ToolAnnotations | None = None
    extra: dict[str, JsonValue] = field(default_factory=dict[str, JsonValue])


@dataclass(slots=True)
class TextBlock:
    """文本内容块：最常见、模型直接可用。"""

    text: str
    type: str = "text"


@dataclass(slots=True)
class ImageBlock:
    """图片内容块：base64 原文 + MIME 类型。"""

    data: str
    mime_type: str
    type: str = "image"


@dataclass(slots=True)
class AudioBlock:
    """音频内容块：模型接口不支持，映射时降级为占位文本。"""

    data: str
    mime_type: str
    type: str = "audio"


@dataclass(slots=True)
class ResourceLinkBlock:
    """资源链接：指向服务端某个资源的 URI，内容不在结果里。"""

    uri: str
    name: str
    type: str = "resource_link"


@dataclass(slots=True)
class TextResourceContents:
    """内嵌资源的文本内容。"""

    uri: str
    text: str
    mime_type: str | None = None


@dataclass(slots=True)
class BlobResourceContents:
    """内嵌资源的二进制内容（base64）。"""

    uri: str
    blob: str
    mime_type: str | None = None


@dataclass(slots=True)
class EmbeddedResourceBlock:
    """内嵌资源：把一份资源的内容直接放进工具结果。"""

    resource: TextResourceContents | BlobResourceContents
    type: str = "resource"


#: 工具结果 content 数组里可能出现的一切块。
type ContentBlock = TextBlock | ImageBlock | AudioBlock | ResourceLinkBlock | EmbeddedResourceBlock


@dataclass(slots=True)
class CallToolResult:
    """tools/call 的结果：内容块数组 + 可选结构化结果 + 错误标记。

    ``is_error`` 表达"工具执行了但失败了"：这是**工具语义上的失败**（例如文件
    不存在），与 JSON-RPC 层的 error（方法不存在、传输断了）是两回事。模型两种
    都要能看到，但形态不同——前者是带 ``is_error`` 的正常结果消息，后者在
    ``McpError`` 异常里。
    """

    content: list[ContentBlock] = field(default_factory=list[ContentBlock])
    structured_content: JsonValue = None
    is_error: bool = False
    extra: dict[str, JsonValue] = field(default_factory=dict[str, JsonValue])


# ------------------------------------------------------------------ 资源与提示词


@dataclass(slots=True)
class McpResource:
    """``resources/list`` 里的一项：可由 ``resources/read`` 读取的地址。"""

    uri: str
    name: str
    description: str | None = None
    mime_type: str | None = None
    size: int | None = None
    extra: dict[str, JsonValue] = field(default_factory=dict[str, JsonValue])


@dataclass(slots=True)
class McpResourceTemplate:
    """``resources/templates/list`` 里的一项：带参数的 URI 模板。"""

    uri_template: str
    name: str
    description: str | None = None
    mime_type: str | None = None
    extra: dict[str, JsonValue] = field(default_factory=dict[str, JsonValue])


@dataclass(slots=True)
class ReadResourceResult:
    """``resources/read`` 的结果：一项资源可能返回多个内容块。"""

    contents: list[TextResourceContents | BlobResourceContents] = field(
        default_factory=list[TextResourceContents | BlobResourceContents]
    )


@dataclass(slots=True)
class McpPromptArgument:
    """提示词模板的参数声明。"""

    name: str
    description: str | None = None
    required: bool = False


@dataclass(slots=True)
class McpPrompt:
    """``prompts/list`` 里的一项。"""

    name: str
    description: str | None = None
    arguments: list[McpPromptArgument] = field(default_factory=list[McpPromptArgument])
    extra: dict[str, JsonValue] = field(default_factory=dict[str, JsonValue])


@dataclass(slots=True)
class PromptMessage:
    """``prompts/get`` 返回的一条消息。角色只有 user 与 assistant 两种。"""

    role: str
    content: ContentBlock


@dataclass(slots=True)
class GetPromptResult:
    """``prompts/get`` 的结果：可选的说明与若干条消息。"""

    messages: list[PromptMessage] = field(default_factory=list[PromptMessage])
    description: str | None = None


# ------------------------------------------------------------------ 解析


def _dict(value: JsonValue | None) -> dict[str, JsonValue]:
    return dict(value) if isinstance(value, dict) else {}


def parse_tool(value: dict[str, JsonValue]) -> McpTool:
    """把 tools/list 里的一项折叠成 :class:`McpTool`。

    ``name`` 与 ``inputSchema`` 是必填（缺失视为服务端违约，由调用方报错）；
    其余字段原样保留。``annotations`` 只挑已知键建模。
    """
    annotations_value = value.get("annotations")
    annotations = (
        ToolAnnotations(raw=_dict(annotations_value))
        if isinstance(annotations_value, dict)
        else None
    )
    output_schema = value.get("outputSchema")
    description_value = value.get("description")
    return McpTool(
        name=str(value["name"]),
        input_schema=_dict(value.get("inputSchema")),
        description=description_value if isinstance(description_value, str) else None,
        output_schema=_dict(output_schema) if isinstance(output_schema, dict) else None,
        annotations=annotations,
        extra={
            key: item
            for key, item in value.items()
            if key not in ("name", "inputSchema", "description", "outputSchema", "annotations")
        },
    )


def parse_content_block(value: dict[str, JsonValue]) -> ContentBlock:
    """按 ``type`` 分派内容块；未知的类型由上层决定降级方式。"""
    block_type = value.get("type")
    if block_type == "text":
        return TextBlock(text=str(value.get("text", "")))
    if block_type == "image":
        return ImageBlock(data=str(value.get("data", "")), mime_type=str(value.get("mimeType", "")))
    if block_type == "audio":
        return AudioBlock(data=str(value.get("data", "")), mime_type=str(value.get("mimeType", "")))
    if block_type == "resource_link":
        return ResourceLinkBlock(uri=str(value.get("uri", "")), name=str(value.get("name", "")))
    if block_type == "resource":
        resource = value.get("resource")
        assert isinstance(resource, dict)
        if "text" in resource:
            text_mime = resource.get("mimeType")
            return EmbeddedResourceBlock(
                resource=TextResourceContents(
                    uri=str(resource.get("uri", "")),
                    text=str(resource.get("text", "")),
                    mime_type=text_mime if isinstance(text_mime, str) else None,
                )
            )
        blob_mime = resource.get("mimeType")
        return EmbeddedResourceBlock(
            resource=BlobResourceContents(
                uri=str(resource.get("uri", "")),
                blob=str(resource.get("blob", "")),
                mime_type=blob_mime if isinstance(blob_mime, str) else None,
            )
        )
    raise ValueError(f"unsupported MCP content type: {block_type!r}")


def parse_call_tool_result(value: dict[str, JsonValue]) -> CallToolResult:
    """把 tools/call 的 result 折叠成 :class:`CallToolResult`。

    ``content`` 缺省为空列表（只有 structuredContent 的服务端省略它）；
    ``structuredContent`` 按 MCP 2026-07-28 允许任意 JSON 值，不做对象假设。
    """
    raw_content = value.get("content")
    blocks: list[ContentBlock] = []
    if raw_content is not None:
        assert isinstance(raw_content, list), "tools/call result.content must be a list"
        blocks = [parse_content_block(item) for item in raw_content if isinstance(item, dict)]
    is_error = value.get("isError")
    return CallToolResult(
        content=blocks,
        structured_content=value.get("structuredContent"),
        is_error=is_error is True,
        extra={
            key: item
            for key, item in value.items()
            if key not in ("content", "structuredContent", "isError")
        },
    )


def initialize_result_from_wire(value: dict[str, Any]) -> InitializeResult:
    """把 initialize 的 result 折叠成 :class:`InitializeResult`（形状由客户端校验）。"""
    server_info = _dict(value.get("serverInfo"))
    return InitializeResult(
        protocol_version=str(value["protocolVersion"]),
        capabilities=ServerCapabilities(raw=_dict(value.get("capabilities"))),
        server_info=Implementation(
            name=str(server_info.get("name", "")),
            version=str(server_info.get("version", "")),
        ),
        instructions=value.get("instructions")
        if isinstance(value.get("instructions"), str)
        else None,
    )


def parse_resource(value: dict[str, JsonValue]) -> McpResource:
    """把 ``resources/list`` 的一项折叠成 :class:`McpResource`。"""
    size = value.get("size")
    description = value.get("description")
    mime_type = value.get("mimeType")
    return McpResource(
        uri=str(value["uri"]),
        name=str(value.get("name", value["uri"])),
        description=description if isinstance(description, str) else None,
        mime_type=mime_type if isinstance(mime_type, str) else None,
        size=size if isinstance(size, int) and not isinstance(size, bool) else None,
        extra={
            key: item
            for key, item in value.items()
            if key not in ("uri", "name", "description", "mimeType", "size")
        },
    )


def parse_resource_template(value: dict[str, JsonValue]) -> McpResourceTemplate:
    """把 ``resources/templates/list`` 的一项折叠成模板。"""
    uri_template = value.get("uriTemplate")
    if not isinstance(uri_template, str) or not uri_template:
        raise ValueError("MCP 资源模板缺少 uriTemplate")
    description = value.get("description")
    mime_type = value.get("mimeType")
    return McpResourceTemplate(
        uri_template=uri_template,
        name=str(value.get("name", uri_template)),
        description=description if isinstance(description, str) else None,
        mime_type=mime_type if isinstance(mime_type, str) else None,
        extra={
            key: item
            for key, item in value.items()
            if key not in ("uriTemplate", "name", "description", "mimeType")
        },
    )


def parse_resource_contents(
    value: dict[str, JsonValue],
) -> TextResourceContents | BlobResourceContents:
    """``resources/read`` 的内容块：有 ``text`` 就是文本，否则按二进制处理。"""
    mime_type = value.get("mimeType")
    uri = str(value.get("uri", ""))
    if "text" in value:
        return TextResourceContents(
            uri=uri,
            text=str(value.get("text", "")),
            mime_type=mime_type if isinstance(mime_type, str) else None,
        )
    return BlobResourceContents(
        uri=uri,
        blob=str(value.get("blob", "")),
        mime_type=mime_type if isinstance(mime_type, str) else None,
    )


def parse_prompt(value: dict[str, JsonValue]) -> McpPrompt:
    """把 ``prompts/list`` 的一项折叠成 :class:`McpPrompt`。"""
    raw_arguments = value.get("arguments")
    arguments: list[McpPromptArgument] = []
    if isinstance(raw_arguments, list):
        for item in raw_arguments:
            if not isinstance(item, dict) or not isinstance(item.get("name"), str):
                raise ValueError("MCP 提示词参数缺少 name")
            description = item.get("description")
            arguments.append(
                McpPromptArgument(
                    name=str(item["name"]),
                    description=description if isinstance(description, str) else None,
                    required=item.get("required") is True,
                )
            )
    description = value.get("description")
    return McpPrompt(
        name=str(value["name"]),
        description=description if isinstance(description, str) else None,
        arguments=arguments,
        extra={
            key: item
            for key, item in value.items()
            if key not in ("name", "description", "arguments")
        },
    )


def parse_get_prompt_result(value: dict[str, JsonValue]) -> GetPromptResult:
    """``prompts/get`` 的结果：角色与内容块逐条解析。"""
    raw_messages = value.get("messages")
    if not isinstance(raw_messages, list):
        raise ValueError("MCP prompts/get 结果缺少 messages 数组")
    messages: list[PromptMessage] = []
    for item in raw_messages:
        if not isinstance(item, dict):
            raise ValueError("MCP prompts/get 的消息必须是对象")
        role = item.get("role")
        content = item.get("content")
        if role not in ("user", "assistant") or not isinstance(content, dict):
            raise ValueError("MCP prompts/get 的消息缺少 role 或 content")
        messages.append(PromptMessage(role=str(role), content=parse_content_block(content)))
    description = value.get("description")
    return GetPromptResult(
        messages=messages,
        description=description if isinstance(description, str) else None,
    )


__all__ = [
    "LATEST_PROTOCOL_VERSION",
    "SUPPORTED_PROTOCOL_VERSIONS",
    "AudioBlock",
    "BlobResourceContents",
    "CallToolResult",
    "ClientCapabilities",
    "ContentBlock",
    "EmbeddedResourceBlock",
    "GetPromptResult",
    "ImageBlock",
    "Implementation",
    "InitializeResult",
    "McpPrompt",
    "McpPromptArgument",
    "McpResource",
    "McpResourceTemplate",
    "McpTool",
    "PromptMessage",
    "ReadResourceResult",
    "ResourceLinkBlock",
    "Root",
    "ServerCapabilities",
    "TextBlock",
    "TextResourceContents",
    "ToolAnnotations",
    "initialize_result_from_wire",
    "parse_call_tool_result",
    "parse_content_block",
    "parse_get_prompt_result",
    "parse_prompt",
    "parse_resource",
    "parse_resource_contents",
    "parse_resource_template",
    "parse_tool",
]
