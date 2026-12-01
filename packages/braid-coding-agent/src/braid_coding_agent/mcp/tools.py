"""MCP 工具适配：原生工具、搜索与加载工具、资源与提示词工具。

这里只回答"一个 MCP 能力长成什么形状的 :class:`~braid_agent.tools.AgentTool`"。
连接状态、工具目录与注册策略属于 :mod:`.runtime`；把两者放在同一个文件里，
读代码的人要在"协议结果如何映射"与"这次该注册哪些工具"之间来回跳。

## 结果不可信

MCP 服务端是外部代码，它返回的正文用 ``<untrusted-content>`` 包起来。标注不改变
内容，只标明来源。
"""

from __future__ import annotations

import base64
import binascii
import json
import time
from collections.abc import Sequence
from typing import TYPE_CHECKING

from braid_agent.tools import AgentTool, AgentToolResult
from braid_ai.cancel import CancelToken
from braid_ai.types import ImageContent, JsonValue, TextContent
from braid_coding_agent.mcp.inspector import CallInspector
from braid_coding_agent.tools.output_store import ToolOutputStore
from braid_coding_agent.tools.truncate import (
    DEFAULT_MAX_BYTES,
    DEFAULT_MAX_LINES,
    format_size,
    truncate_middle,
)
from braid_coding_agent.untrusted import wrap_untrusted
from braid_mcp import (
    AudioBlock,
    BlobResourceContents,
    CallToolResult,
    EmbeddedResourceBlock,
    GetPromptResult,
    McpTool,
    ReadResourceResult,
    TextResourceContents,
    block_to_llm_content,
    to_llm_content,
)

if TYPE_CHECKING:
    from braid_coding_agent.mcp.catalog import ToolEntry
    from braid_coding_agent.mcp.runtime import McpRuntime, McpServerConnection

#: 工具描述的长度上限。外部服务器可以用一段十万字的描述占满上下文。
MAX_TOOL_DESCRIPTION_CHARS = 2_048
#: 延迟加载机制暴露给模型的固定工具。
HELPER_TOOL_NAMES: tuple[str, ...] = (
    "mcp_search_tools",
    "mcp_load_tool",
    "mcp_list_resources",
    "mcp_read_resource",
    "mcp_list_prompts",
    "mcp_get_prompt",
)


def build_agent_tool(
    connection: McpServerConnection,
    tool: McpTool,
    name: str,
    store: ToolOutputStore,
    inspector: CallInspector,
) -> AgentTool:
    """一个 MCP 工具 → 一个可执行工具。"""

    async def execute(
        tool_call_id: str,
        args: dict[str, JsonValue],
        signal: CancelToken | None,
        on_update: object,
    ) -> AgentToolResult:
        del tool_call_id, on_update
        started = time.perf_counter()
        try:
            result = await connection.call_tool(tool.name, dict(args), signal)
        except Exception as exc:
            inspector.record(
                server=connection.name,
                tool=tool.name,
                arguments=dict(args),
                result=str(exc),
                duration_ms=(time.perf_counter() - started) * 1000,
                is_error=True,
            )
            raise
        content: list[TextContent | ImageContent] = result_content(
            connection, tool.name, result, store
        )
        if result.is_error and not content:
            content = [TextContent(text=f"MCP 工具 {connection.name}/{tool.name} 返回了错误")]
        inspector.record(
            server=connection.name,
            tool=tool.name,
            arguments=dict(args),
            result=content_summary(content),
            duration_ms=(time.perf_counter() - started) * 1000,
            is_error=result.is_error,
        )
        return AgentToolResult(
            content=content,
            details={"server": connection.name, "tool": tool.name},
            structured_content=result.structured_content,
            is_error=result.is_error,
        )

    return AgentTool(
        name=name,
        label=f"{connection.name}/{tool.name}",
        description=tool_description(connection.name, tool),
        parameters=tool_parameters(tool.input_schema),
        execute=execute,
        default_timeout_s=connection.call_timeout_s,
        max_timeout_s=connection.call_timeout_s,
    )


def helper_tools(runtime: McpRuntime) -> list[AgentTool]:
    """搜索、加载与资源/提示词读取工具。"""
    return [
        _search_tool(runtime),
        _load_tool(runtime),
        _list_resources_tool(runtime),
        _read_resource_tool(runtime),
        _list_prompts_tool(runtime),
        _get_prompt_tool(runtime),
    ]


def _search_tool(runtime: McpRuntime) -> AgentTool:
    async def execute(
        tool_call_id: str,
        args: dict[str, JsonValue],
        signal: CancelToken | None,
        on_update: object,
    ) -> AgentToolResult:
        del tool_call_id, signal, on_update
        query = str(args.get("query") or "")
        server = args.get("server")
        raw_limit = args.get("limit")
        limit = int(raw_limit) if isinstance(raw_limit, int) and raw_limit > 0 else 10
        entries = runtime.catalog.search(
            query, server=str(server) if isinstance(server, str) else None, limit=limit
        )
        if not entries:
            return AgentToolResult(content=[TextContent(text="没有匹配的 MCP 工具")])
        lines = [
            _describe_entry(entry, loaded=entry.provider_name in runtime.loaded_tools)
            for entry in entries
        ]
        return AgentToolResult(content=[TextContent(text="\n".join(lines))])

    return AgentTool(
        name="mcp_search_tools",
        label="搜索 MCP 工具",
        description="按关键词搜索已连接 MCP 服务器的工具，返回工具名与一句话描述。",
        parameters={
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "关键词；空字符串列出前若干项"},
                "server": {"type": "string", "description": "只搜索这个服务器"},
                "limit": {"type": "integer", "description": "最多返回多少项，默认 10"},
            },
        },
        execute=execute,
    )


def _describe_entry(entry: ToolEntry, *, loaded: bool) -> str:
    description = first_line(entry.tool.description) or "无描述"
    state = "已加载" if loaded else entry.loading
    return f"{entry.provider_name} [{state}] {entry.server}/{entry.tool.name}：{description}"


def _load_tool(runtime: McpRuntime) -> AgentTool:
    async def execute(
        tool_call_id: str,
        args: dict[str, JsonValue],
        signal: CancelToken | None,
        on_update: object,
    ) -> AgentToolResult:
        del tool_call_id, signal, on_update
        name = args.get("name")
        if not isinstance(name, str):
            return AgentToolResult(
                content=[TextContent(text="mcp_load_tool 需要 name 参数")], is_error=True
            )
        try:
            entry = runtime.load_tool(name)
        except KeyError as exc:
            return AgentToolResult(content=[TextContent(text=str(exc))], is_error=True)
        payload = {
            "name": entry.provider_name,
            "server": entry.server,
            "tool": entry.tool.name,
            "description": entry.tool.description,
            "inputSchema": entry.tool.input_schema,
            "note": "工具已注册，下一回合可直接调用。",
        }
        return AgentToolResult(
            content=[TextContent(text=json.dumps(payload, ensure_ascii=False, indent=2))],
            details={"server": entry.server, "tool": entry.tool.name},
        )

    return AgentTool(
        name="mcp_load_tool",
        label="加载 MCP 工具",
        description="载入一个延迟加载工具的完整描述与参数 Schema，并注册为可调用工具。",
        parameters={
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "mcp_search_tools 返回的工具名"}
            },
            "required": ["name"],
        },
        execute=execute,
    )


def _list_resources_tool(runtime: McpRuntime) -> AgentTool:
    async def execute(
        tool_call_id: str,
        args: dict[str, JsonValue],
        signal: CancelToken | None,
        on_update: object,
    ) -> AgentToolResult:
        del tool_call_id, signal, on_update
        server = args.get("server")
        wanted = str(server) if isinstance(server, str) else None
        lines: list[str] = []
        for connection in runtime.connections:
            if wanted is not None and connection.name != wanted:
                continue
            for resource in connection.resources:
                description = f"：{resource.description}" if resource.description else ""
                mime = f" ({resource.mime_type})" if resource.mime_type else ""
                lines.append(f"{connection.name} {resource.uri}{mime} {resource.name}{description}")
            for template in connection.resource_templates:
                lines.append(f"{connection.name} {template.uri_template} [模板] {template.name}")
        body = "\n".join(lines) if lines else "没有可列出的 MCP 资源"
        return AgentToolResult(content=[TextContent(text=body)])

    return AgentTool(
        name="mcp_list_resources",
        label="列出 MCP 资源",
        description="列出 MCP 服务器公开的资源与资源模板。",
        parameters={
            "type": "object",
            "properties": {"server": {"type": "string", "description": "只看这个服务器"}},
        },
        execute=execute,
    )


def _read_resource_tool(runtime: McpRuntime) -> AgentTool:
    async def execute(
        tool_call_id: str,
        args: dict[str, JsonValue],
        signal: CancelToken | None,
        on_update: object,
    ) -> AgentToolResult:
        del tool_call_id, on_update
        server = args.get("server")
        uri = args.get("uri")
        if not isinstance(server, str) or not isinstance(uri, str):
            return AgentToolResult(
                content=[TextContent(text="mcp_read_resource 需要 server 与 uri 参数")],
                is_error=True,
            )
        try:
            connection = runtime.connection(server)
            result = await connection.read_resource(uri, signal)
        except KeyError as exc:
            return AgentToolResult(content=[TextContent(text=str(exc))], is_error=True)
        return AgentToolResult(
            content=resource_content(connection, uri, result, runtime.output_store),
            details={"server": server, "uri": uri},
        )

    return AgentTool(
        name="mcp_read_resource",
        label="读取 MCP 资源",
        description="读取一个 MCP 资源；文本返回正文，二进制写入文件并返回路径。",
        parameters={
            "type": "object",
            "properties": {
                "server": {"type": "string", "description": "服务器名"},
                "uri": {"type": "string", "description": "mcp_list_resources 返回的 URI"},
            },
            "required": ["server", "uri"],
        },
        execute=execute,
    )


def _list_prompts_tool(runtime: McpRuntime) -> AgentTool:
    async def execute(
        tool_call_id: str,
        args: dict[str, JsonValue],
        signal: CancelToken | None,
        on_update: object,
    ) -> AgentToolResult:
        del tool_call_id, signal, on_update
        server = args.get("server")
        wanted = str(server) if isinstance(server, str) else None
        lines: list[str] = []
        for connection in runtime.connections:
            if wanted is not None and connection.name != wanted:
                continue
            for prompt in connection.prompts:
                arguments = ", ".join(
                    f"{argument.name}{'*' if argument.required else ''}"
                    for argument in prompt.arguments
                )
                suffix = f"（参数: {arguments}）" if arguments else ""
                description = f"：{prompt.description}" if prompt.description else ""
                lines.append(f"{connection.name} {prompt.name}{suffix}{description}")
        body = "\n".join(lines) if lines else "没有可列出的 MCP 提示词"
        return AgentToolResult(content=[TextContent(text=body)])

    return AgentTool(
        name="mcp_list_prompts",
        label="列出 MCP 提示词",
        description="列出 MCP 服务器公开的提示词模板与参数。",
        parameters={
            "type": "object",
            "properties": {"server": {"type": "string", "description": "只看这个服务器"}},
        },
        execute=execute,
    )


def _get_prompt_tool(runtime: McpRuntime) -> AgentTool:
    async def execute(
        tool_call_id: str,
        args: dict[str, JsonValue],
        signal: CancelToken | None,
        on_update: object,
    ) -> AgentToolResult:
        del tool_call_id, on_update
        server = args.get("server")
        name = args.get("name")
        raw_arguments = args.get("arguments")
        if not isinstance(server, str) or not isinstance(name, str):
            return AgentToolResult(
                content=[TextContent(text="mcp_get_prompt 需要 server 与 name 参数")],
                is_error=True,
            )
        if raw_arguments is not None and not isinstance(raw_arguments, dict):
            return AgentToolResult(
                content=[TextContent(text="arguments 必须是对象")], is_error=True
            )
        try:
            connection = runtime.connection(server)
            result = await connection.get_prompt(name, raw_arguments, signal)
        except KeyError as exc:
            return AgentToolResult(content=[TextContent(text=str(exc))], is_error=True)
        return AgentToolResult(
            content=prompt_content(connection, name, result, runtime.output_store),
            details={"server": server, "prompt": name},
        )

    return AgentTool(
        name="mcp_get_prompt",
        label="读取 MCP 提示词",
        description="取出一条 MCP 提示词模板的完整消息，按角色拼成文本。",
        parameters={
            "type": "object",
            "properties": {
                "server": {"type": "string", "description": "服务器名"},
                "name": {"type": "string", "description": "mcp_list_prompts 返回的提示词名"},
                "arguments": {"type": "object", "description": "提示词参数"},
            },
            "required": ["server", "name"],
        },
        execute=execute,
    )


def result_content(
    connection: McpServerConnection,
    tool_name: str,
    result: CallToolResult,
    store: ToolOutputStore,
) -> list[TextContent | ImageContent]:
    """一次 ``tools/call`` 的结果 → 模型可见的内容块。"""
    if not result.content:
        converted = to_llm_content(result)
        texts = [block.text for block in converted if isinstance(block, TextContent)]
        images = [block for block in converted if isinstance(block, ImageContent)]
        return assemble(f"mcp:{connection.name}/{tool_name}", texts, images, store)

    texts: list[str] = []
    images: list[ImageContent] = []
    for block in result.content:
        if isinstance(block, AudioBlock):
            data = decode_blob(block.data, f"音频块（{block.mime_type}）")
            path = store.write_output(
                data, prefix=f"{connection.name}-{tool_name}-audio", suffix=".bin"
            )
            texts.append(f"[audio {block.mime_type} saved to {path}]")
            continue
        if isinstance(block, EmbeddedResourceBlock) and isinstance(
            block.resource, BlobResourceContents
        ):
            resource = block.resource
            if resource.mime_type is not None and resource.mime_type.startswith("image/"):
                images.append(ImageContent(data=resource.blob, mime_type=resource.mime_type))
                continue
            data = decode_blob(resource.blob, f"MCP 资源 {resource.uri}")
            path = store.write_output(
                data, prefix=f"{connection.name}-{tool_name}-blob", suffix=".bin"
            )
            texts.append(
                f"[binary resource {resource.uri} "
                f"({resource.mime_type or 'unknown type'}) saved to {path}]"
            )
            continue
        converted = block_to_llm_content(block)
        if isinstance(converted, TextContent):
            texts.append(converted.text)
        else:
            images.append(converted)
    return assemble(f"mcp:{connection.name}/{tool_name}", texts, images, store)


def resource_content(
    connection: McpServerConnection,
    uri: str,
    result: ReadResourceResult,
    store: ToolOutputStore,
) -> list[TextContent | ImageContent]:
    """``resources/read`` 的结果 → 模型可见内容。"""
    texts: list[str] = []
    images: list[ImageContent] = []
    for item in result.contents:
        if isinstance(item, BlobResourceContents):
            if item.mime_type is not None and item.mime_type.startswith("image/"):
                images.append(ImageContent(data=item.blob, mime_type=item.mime_type))
                continue
            data = decode_blob(item.blob, f"MCP 资源 {item.uri}")
            path = store.write_output(
                data, prefix=f"{connection.name}-{safe_label(uri)}", suffix=".bin"
            )
            texts.append(
                f"[binary resource {item.uri} ({item.mime_type or 'unknown type'}) saved to {path}]"
            )
            continue
        assert isinstance(item, TextResourceContents)
        label = f" ({item.mime_type})" if item.mime_type else ""
        texts.append(f"[{item.uri}{label}]\n{item.text}")
    return assemble(f"mcp:{connection.name}/{uri}", texts, images, store)


def prompt_content(
    connection: McpServerConnection,
    name: str,
    result: GetPromptResult,
    store: ToolOutputStore,
) -> list[TextContent | ImageContent]:
    """``prompts/get`` 的消息 → 按角色拼成文本。"""
    texts: list[str] = []
    if result.description:
        texts.append(result.description)
    images: list[ImageContent] = []
    for message in result.messages:
        converted = block_to_llm_content(message.content)
        if isinstance(converted, TextContent):
            texts.append(f"[{message.role}]\n{converted.text}")
        else:
            images.append(converted)
    return assemble(f"mcp:{connection.name}/{name}", texts, images, store)


def assemble(
    label: str,
    texts: list[str],
    images: list[ImageContent],
    store: ToolOutputStore,
) -> list[TextContent | ImageContent]:
    """把文本段拼成一段（必要时截断落盘），图片跟在后面。"""
    body = "\n".join(part for part in texts if part)
    if not body:
        return list(images)
    wrapped = wrap_untrusted(label, body)
    return [TextContent(text=bounded_text(label, wrapped, store)), *images]


def bounded_text(label: str, text: str, store: ToolOutputStore) -> str:
    """超过展示上限时保留头尾、写全文，并把路径写进结果。"""
    truncation = truncate_middle(text, max_lines=DEFAULT_MAX_LINES, max_bytes=DEFAULT_MAX_BYTES)
    if not truncation.truncated:
        return text
    path = store.write_output(
        text.encode("utf-8"),
        prefix=safe_label(label),
        suffix=".log",
    )
    if truncation.first_line_exceeds_limit:
        return (
            f"[MCP 结果共 {format_size(truncation.total_bytes)}，首行就超过单次展示上限"
            f"（{format_size(DEFAULT_MAX_BYTES)}），因此没有内联。全文：{path}]"
        )
    return (
        f"{truncation.content}\n\n"
        f"[MCP 结果已截断：共 {truncation.total_lines} 行 / "
        f"{format_size(truncation.total_bytes)}，中间部分省略。全文：{path}]"
    )


def decode_blob(blob: str, label: str) -> bytes:
    """base64 → 字节。解不开时带上来源再报。"""
    try:
        return base64.b64decode(blob, validate=True)
    except binascii.Error as error:
        raise ValueError(f"{label} 的 base64 不合法：{error}") from error


def tool_description(server: str, tool: McpTool) -> str:
    """工具描述：服务端原文，截到上限。"""
    text = (tool.description or "").strip()
    if not text:
        return f"MCP tool {tool.name} from server {server}"
    if len(text) > MAX_TOOL_DESCRIPTION_CHARS:
        return text[:MAX_TOOL_DESCRIPTION_CHARS].rstrip() + "…"
    return text


def tool_parameters(schema: dict[str, JsonValue]) -> dict[str, JsonValue]:
    """把服务端的 ``inputSchema`` 补成对象型 schema。"""
    parameters = dict(schema)
    parameters.setdefault("type", "object")
    parameters.setdefault("properties", {})
    return parameters


def content_summary(content: Sequence[TextContent | ImageContent]) -> str:
    parts: list[str] = []
    for block in content:
        parts.append(block.text if isinstance(block, TextContent) else "[image]")
    return "\n".join(parts)


def first_line(text: str | None) -> str:
    if not text or not text.strip():
        return ""
    return text.strip().splitlines()[0][:160]


def safe_label(value: str) -> str:
    label = "".join(
        character if character.isalnum() or character == "_" else "_" for character in value
    )
    return label.strip("_")[:80] or "mcp"


__all__ = [
    "HELPER_TOOL_NAMES",
    "MAX_TOOL_DESCRIPTION_CHARS",
    "assemble",
    "bounded_text",
    "build_agent_tool",
    "content_summary",
    "decode_blob",
    "first_line",
    "helper_tools",
    "prompt_content",
    "resource_content",
    "result_content",
    "safe_label",
    "tool_description",
    "tool_parameters",
]
