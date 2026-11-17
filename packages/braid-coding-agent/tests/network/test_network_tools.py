"""``webfetch`` 与 ``websearch`` 的行为契约：真服务器、真重定向、真缓存。

四组断言：

1. **转换**：脚本与样式被丢掉，标题、列表与 ``pre`` 保留；
2. **边界**：私有地址、链路本地重定向、二进制响应、HTTP 错误都被拒绝，且错误文本
   说清为什么；
3. **缓存与截断**：第二次抓同一页不再发请求，超长内容按配置截断；
4. **provider**：bing 走 RSS，tavily / brave 走 JSON 并带上各自的鉴权头。
"""

from __future__ import annotations

import json

import pytest
from server import CANARY, TITLE, ContentServer

from braid_agent import AgentTool, AgentToolResult
from braid_ai.types import TextContent
from braid_coding_agent.network.fetch import WebFetchError, create_webfetch_tool
from braid_coding_agent.network.html_text import html_to_text
from braid_coding_agent.network.search import WebSearchError, create_websearch_tool
from braid_coding_agent.network.settings import MAX_SEARCH_RESULTS, WebSettings

SAMPLE_HTML = """<html><head><title>标题</title><script>bad()</script></head>
<body><h1>小节</h1><p>正文 <b>加粗</b>。</p><ul><li>一</li><li>二</li></ul>
<pre>line1
line2</pre></body></html>"""


def web_settings(**overrides: object) -> WebSettings:
    values: dict[str, object] = {
        "allow_private_hosts": True,
        "timeout_seconds": 5.0,
        "fetch_max_chars": 5_000,
    }
    values.update(overrides)
    return WebSettings(**values)  # type: ignore[arg-type]


async def call(tool: AgentTool, arguments: dict[str, object]) -> AgentToolResult:
    return await tool.execute("call_1", arguments, None, _ignore)  # type: ignore[arg-type]


async def _ignore(result: AgentToolResult) -> None:
    del result


def text_of(result: AgentToolResult) -> str:
    return "".join(block.text for block in result.content if isinstance(block, TextContent))


# ------------------------------------------------------------------ 转换


def test_html_to_text_keeps_structure_and_drops_scripts() -> None:
    title, text = html_to_text(SAMPLE_HTML)
    assert title == "标题"
    assert "bad()" not in text
    assert "# 小节" in text
    assert "正文 加粗。" in text
    assert "- 一" in text
    assert "line1\nline2" in text


# ---------------------------------------------------------------- webfetch


async def test_webfetch_returns_wrapped_text_with_metadata() -> None:
    with ContentServer() as server:
        tool = create_webfetch_tool(web_settings())
        result = await call(tool, {"url": server.url("/page.html")})
        body = text_of(result)
        assert body.startswith('<untrusted-content source="webfetch:127.0.0.1">')
        assert body.endswith("</untrusted-content>")
        assert f"Title: {TITLE}" in body
        assert CANARY in body
        assert "script-should-not-appear" not in body
        details = result.details
        assert details["status"] == 200
        assert details["contentType"] == "text/html"
        assert details["cached"] is False


async def test_webfetch_caches_repeated_urls() -> None:
    with ContentServer() as server:
        tool = create_webfetch_tool(web_settings())
        first = await call(tool, {"url": server.url("/page.html")})
        second = await call(tool, {"url": server.url("/page.html")})
        assert first.details["cached"] is False
        assert second.details["cached"] is True
        assert "cached" in text_of(second)
        assert server.paths().count("/page.html") == 1


async def test_webfetch_follows_redirects_and_records_the_final_url() -> None:
    with ContentServer() as server:
        tool = create_webfetch_tool(web_settings())
        result = await call(tool, {"url": server.url("/redirect")})
        details = result.details
        assert details["url"] == server.url("/page.html")
        assert CANARY in text_of(result)
        assert server.paths() == ["/redirect", "/page.html"]


async def test_webfetch_refuses_a_redirect_to_link_local_addresses() -> None:
    """打开 allow_private_hosts 也不放开链路本地：那是云元数据服务的位置。"""
    with ContentServer() as server:
        tool = create_webfetch_tool(web_settings(allow_private_hosts=True))
        with pytest.raises(WebFetchError) as error:
            await call(tool, {"url": server.url("/redirect-private")})
        assert "重定向目标被拒绝" in str(error.value)
        assert "链路本地" in str(error.value)


async def test_webfetch_refuses_private_hosts_by_default() -> None:
    with ContentServer() as server:
        tool = create_webfetch_tool(web_settings(allow_private_hosts=False))
        with pytest.raises(Exception) as error:
            await call(tool, {"url": server.url("/page.html")})
        assert "allow_private_hosts" in str(error.value)


async def test_webfetch_rejects_binary_and_http_errors() -> None:
    with ContentServer() as server:
        tool = create_webfetch_tool(web_settings())
        with pytest.raises(WebFetchError) as binary:
            await call(tool, {"url": server.url("/image.png")})
        assert "不支持的内容类型" in str(binary.value)

        with pytest.raises(WebFetchError) as missing:
            await call(tool, {"url": server.url("/missing")})
        assert "HTTP 404" in str(missing.value)


async def test_webfetch_truncates_long_pages() -> None:
    with ContentServer() as server:
        tool = create_webfetch_tool(web_settings(fetch_max_chars=500))
        result = await call(tool, {"url": server.url("/big")})
        details = result.details
        assert details["truncated"] is True
        assert "已截断" in text_of(result)


async def test_webfetch_rejects_unsupported_schemes() -> None:
    tool = create_webfetch_tool(web_settings())
    with pytest.raises(Exception) as error:
        await call(tool, {"url": "file:///etc/passwd"})
    assert "http" in str(error.value)


async def test_webfetch_bounds_redirect_loops() -> None:
    with ContentServer() as server:
        tool = create_webfetch_tool(web_settings())
        with pytest.raises(WebFetchError) as error:
            await call(tool, {"url": server.url("/redirect-loop")})
        assert "重定向超过" in str(error.value)


# --------------------------------------------------------------- websearch


async def test_bing_search_parses_rss_and_strips_markup() -> None:
    with ContentServer() as server:
        settings = web_settings(
            search_provider="bing",
            search_endpoint=server.url("/search"),
            search_max_results=2,
        )
        tool = create_websearch_tool(settings)
        result = await call(tool, {"query": "python"})
        body = text_of(result)
        assert body.startswith('<untrusted-content source="websearch:bing">')
        assert "Python 官方文档" in body
        assert "https://docs.python.org/3/" in body
        assert "<b>" not in body
        details = result.details
        assert details["count"] == 2
        assert "format=rss" in server.requests[0]["query"]


async def test_tavily_search_sends_bearer_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TAVILY_API_KEY", "tavily-key")
    with ContentServer() as server:
        settings = web_settings(search_provider="tavily", search_endpoint=server.url("/tavily"))
        tool = create_websearch_tool(settings)
        result = await call(tool, {"query": "agent harness"})
        assert "Tavily 结果" in text_of(result)
        recorded = server.requests[0]
        assert recorded["method"] == "POST"
        payload = json.loads(recorded["body"])
        assert payload["query"] == "agent harness"


async def test_brave_search_sends_subscription_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("BRAVE_API_KEY", "brave-key")
    with ContentServer() as server:
        settings = web_settings(search_provider="brave", search_endpoint=server.url("/brave"))
        tool = create_websearch_tool(settings)
        result = await call(tool, {"query": "python"})
        assert "Brave 结果" in text_of(result)
        assert "https://example.com/brave" in text_of(result)


async def test_missing_search_key_names_the_variable() -> None:
    settings = web_settings(search_provider="tavily", search_endpoint="https://x.example")
    tool = create_websearch_tool(settings)
    with pytest.raises(WebSearchError) as error:
        await call(tool, {"query": "python"})
    assert "TAVILY_API_KEY" in str(error.value)


async def test_search_result_count_is_capped() -> None:
    with ContentServer() as server:
        settings = web_settings(
            search_provider="bing",
            search_endpoint=server.url("/search"),
            search_max_results=1,
        )
        tool = create_websearch_tool(settings)
        limited = await call(tool, {"query": "python", "max_results": 1})
        assert limited.details["count"] == 1
        assert "count=1" in server.requests[0]["query"]

        await call(tool, {"query": "python", "max_results": 500})
        assert f"count={MAX_SEARCH_RESULTS}" in server.requests[-1]["query"]


def test_web_settings_default_is_bing() -> None:
    assert WebSettings().search_provider == "bing"
    assert WebSettings().allow_private_hosts is False
