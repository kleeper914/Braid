"""实测：``webfetch`` 与 ``websearch`` 打真实站点。

不涉及模型请求，因此没有 token 预算；它验证的是「我们的解析对上真实响应」：
HTML 结构、字符集、RSS 字段、被压缩的空白。

运行方式::

    uv run pytest tests/cli/test_web_live.py -m network -q -s
"""

from __future__ import annotations

import pytest

from braid_agent import AgentToolResult
from braid_ai.types import TextContent
from braid_coding_agent.network.fetch import create_webfetch_tool
from braid_coding_agent.network.search import create_websearch_tool
from braid_coding_agent.network.settings import WebSettings

pytestmark = pytest.mark.network


async def call(tool: object, arguments: dict[str, object]) -> AgentToolResult:
    async def ignore(result: AgentToolResult) -> None:
        del result

    return await tool.execute("live_1", arguments, None, ignore)  # type: ignore[arg-type]


def text_of(result: AgentToolResult) -> str:
    return "".join(block.text for block in result.content if isinstance(block, TextContent))


async def test_webfetch_reads_a_real_page() -> None:
    tool = create_webfetch_tool(WebSettings(timeout_seconds=30.0))
    result = await call(tool, {"url": "https://example.com/"})
    body = text_of(result)
    assert result.is_error is False
    assert '<untrusted-content source="webfetch:example.com">' in body
    assert "Example Domain" in body
    details = result.details
    assert details["status"] == 200  # type: ignore[index]
    assert details["contentType"] == "text/html"  # type: ignore[index]
    print(f"\n[live] webfetch bytes={details['bytes']}")  # type: ignore[index]
    print(f"[live] 正文前 200 字：{body[:200]!r}")


async def test_websearch_returns_live_results() -> None:
    tool = create_websearch_tool(
        WebSettings(search_provider="bing", search_max_results=3, timeout_seconds=30.0)
    )
    result = await call(tool, {"query": "python asyncio"})
    body = text_of(result)
    assert result.is_error is False
    assert '<untrusted-content source="websearch:bing">' in body
    details = result.details
    count = details["count"]  # type: ignore[index]
    assert isinstance(count, int) and count >= 1, body
    print(f"\n[live] websearch 结果 {count} 条")
    print(f"[live] 前 300 字：{body[:300]!r}")
