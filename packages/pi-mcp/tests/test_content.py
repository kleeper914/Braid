"""S19 测试：内容映射（对齐上游 ``test/content.test.ts`` 的 golden）。"""

from __future__ import annotations

from pi_ai.types import ImageContent, TextContent
from pi_mcp import (
    AudioBlock,
    CallToolResult,
    EmbeddedResourceBlock,
    ImageBlock,
    ResourceLinkBlock,
    TextBlock,
)
from pi_mcp.content import LlmContent, to_llm_content
from pi_mcp.types import BlobResourceContents, TextResourceContents


def as_wire(content: list[LlmContent]) -> list[dict[str, object]]:
    """折叠成 wire 形状做结构比较（dataclass 实例与 dict 不相等）。"""
    return [
        {"type": "text", "text": block.text}
        if isinstance(block, TextContent)
        else {"type": "image", "data": block.data, "mime_type": block.mime_type}
        for block in content
    ]


class TestToLlmContent:
    def test_passes_text_and_images_and_downgrades_the_rest(self) -> None:
        blocks = [
            TextBlock(text="hello"),
            ImageBlock(data="aW1n", mime_type="image/png"),
            AudioBlock(data="YXVk", mime_type="audio/wav"),
            ResourceLinkBlock(uri="file:///a.txt", name="a.txt"),
            EmbeddedResourceBlock(
                resource=TextResourceContents(uri="file:///b.txt", text="inline")
            ),
            EmbeddedResourceBlock(
                resource=BlobResourceContents(
                    uri="file:///c.png", mime_type="image/png", blob="Yw=="
                )
            ),
            EmbeddedResourceBlock(resource=BlobResourceContents(uri="file:///d.bin", blob="ZA==")),
        ]
        content = to_llm_content(CallToolResult(content=blocks))
        assert as_wire(content) == [
            {"type": "text", "text": "hello"},
            {"type": "image", "data": "aW1n", "mime_type": "image/png"},
            {"type": "text", "text": "[audio audio/wav omitted]"},
            {"type": "text", "text": "a.txt: file:///a.txt"},
            {"type": "text", "text": "inline"},
            {"type": "image", "data": "Yw==", "mime_type": "image/png"},
            {"type": "text", "text": "[binary resource file:///d.bin (unknown type) omitted]"},
        ]
        # 类型检查：返回的是 pi-ai 内容块，可以直接进 ToolResultMessage。
        assert all(isinstance(block, (TextContent, ImageContent)) for block in content)

    def test_structured_content_fallback_when_no_blocks(self) -> None:
        # structuredContent 可以是任意 JSON 值（MCP 2026-07-28）。
        assert as_wire(to_llm_content(CallToolResult(content=[], structured_content=[1, 2]))) == [
            {"type": "text", "text": "[\n  1,\n  2\n]"}
        ]
        # null 视为"没有结构化结果"，不产出文本。
        assert to_llm_content(CallToolResult(content=[], structured_content=None)) == []
        assert as_wire(to_llm_content(CallToolResult(content=[], structured_content={"n": 1}))) == [
            {"type": "text", "text": '{\n  "n": 1\n}'}
        ]
        # 有内容块时 structuredContent 不再镜像（避免重复）。
        assert as_wire(
            to_llm_content(
                CallToolResult(content=[TextBlock(text="n=1")], structured_content={"n": 1})
            )
        ) == [{"type": "text", "text": "n=1"}]

    def test_empty_result_yields_empty_content(self) -> None:
        assert to_llm_content(CallToolResult()) == []

    def test_binary_resource_with_mime_keeps_type_in_placeholder(self) -> None:
        content = to_llm_content(
            CallToolResult(
                content=[
                    EmbeddedResourceBlock(
                        resource=BlobResourceContents(
                            uri="file:///e.wav", mime_type="audio/wav", blob="Rg=="
                        )
                    )
                ]
            )
        )
        assert as_wire(content) == [
            {"type": "text", "text": "[binary resource file:///e.wav (audio/wav) omitted]"}
        ]
