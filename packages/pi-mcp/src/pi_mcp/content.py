"""工具结果到模型内容块的映射。

对应上游 ``pi/packages/mcp/src/protocol/content.ts`` 的 ``toLlmContent``。
LLM 接口只接受两种内容块：文本与图片。MCP 的五种块必须折叠成这两种：

- ``text`` / ``image``：原样透传；
- 内嵌文本资源：解包成文本；内嵌图片资源：解包成图片；
- ``audio``、二进制资源：降级为占位文本（模型接口不收音频，占位让它知道
  "这里有过东西"，而不是凭空消失）；
- ``resource_link``：折成 ``name: uri`` 文本（内容不在结果里，无法展开）。

信任边界：MCP 工具是外部代码，结果内容不可全信，但**映射不做净化**——
上游同样原样透传。防注入是权限层与提示词层的职责，映射层只负责保真。
"""

from __future__ import annotations

import json

from pi_ai.types import ImageContent, TextContent
from pi_mcp.types import (
    AudioBlock,
    BlobResourceContents,
    CallToolResult,
    ContentBlock,
    EmbeddedResourceBlock,
    ImageBlock,
    ResourceLinkBlock,
    TextBlock,
    TextResourceContents,
)

#: 映射产物的形状：与 pi-ai 的 ``TextContent`` / ``ImageContent`` 同构。
type LlmContent = TextContent | ImageContent


def _embedded_to_llm(resource: TextResourceContents | BlobResourceContents) -> LlmContent:
    """内嵌资源解包：文本直接给，图片解出 base64，其余二进制降级为占位文本。"""
    if isinstance(resource, TextResourceContents):
        return TextContent(text=resource.text)
    if resource.mime_type is not None and resource.mime_type.startswith("image/"):
        return ImageContent(data=resource.blob, mime_type=resource.mime_type)
    return TextContent(
        text=f"[binary resource {resource.uri} ({resource.mime_type or 'unknown type'}) omitted]"
    )


def block_to_llm_content(block: ContentBlock) -> LlmContent:
    """单个内容块 → 模型内容块：透传两类，其余降级为文本。"""
    match block:
        case TextBlock():
            return TextContent(text=block.text)
        case ImageBlock():
            return ImageContent(data=block.data, mime_type=block.mime_type)
        case AudioBlock():
            return TextContent(text=f"[audio {block.mime_type} omitted]")
        case ResourceLinkBlock():
            return TextContent(text=f"{block.name}: {block.uri}")
        case EmbeddedResourceBlock():
            return _embedded_to_llm(block.resource)


def to_llm_content(result: CallToolResult) -> list[LlmContent]:
    """把一次 tools/call 的结果折叠成模型可见的内容块列表。

    特殊情形：结果没有任何内容块但带 ``structuredContent`` 时，把结构化结果
    序列化成 JSON 文本——规范要求服务端把它镜像成文本，但不是所有服务端都照做，
    客户端补上兜底，模型才不会收到一个空结果。
    """
    content = [block_to_llm_content(block) for block in result.content]
    if not content and result.structured_content is not None:
        content.append(
            TextContent(text=json.dumps(result.structured_content, ensure_ascii=False, indent=2))
        )
    return content


__all__ = ["LlmContent", "to_llm_content"]
