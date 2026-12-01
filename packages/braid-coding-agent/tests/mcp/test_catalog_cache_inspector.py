"""工具目录、发现缓存与调用历史的纯单元测试。"""

from __future__ import annotations

import json
from pathlib import Path

from braid_coding_agent.mcp.cache import CACHE_VERSION, CatalogCache
from braid_coding_agent.mcp.catalog import ToolCatalog, ToolEntry, estimate_tokens
from braid_coding_agent.mcp.inspector import CallInspector
from braid_mcp import McpPrompt, McpResource, McpResourceTemplate, McpTool


def entry(
    server: str,
    name: str,
    description: str = "",
    *,
    loading: str = "lazy",
) -> ToolEntry:
    tool = McpTool(name=name, description=description, input_schema={"type": "object"})
    provider = f"mcp__{server}__{name}"
    return ToolEntry(
        server=server,
        tool=tool,
        provider_name=provider,
        loading=loading,  # type: ignore[arg-type]
    )


def test_catalog_replaces_one_server_without_touching_others() -> None:
    catalog = ToolCatalog()
    catalog.replace_server("a", [entry("a", "one"), entry("a", "two")])
    catalog.replace_server("b", [entry("b", "three")])

    catalog.replace_server("a", [entry("a", "two"), entry("a", "four")])

    assert [item.tool.name for item in catalog.entries] == ["two", "four", "three"]
    assert catalog.get("mcp__a__one") is None
    assert catalog.get("mcp__a__four") is not None


def test_search_prefers_exact_names_then_description_hits() -> None:
    catalog = ToolCatalog()
    catalog.replace_server(
        "github",
        [
            entry("github", "get_issue", "读取一个 Issue"),
            entry("github", "list_issues", "列出 Issue"),
            entry("github", "merge_pull_request", "合并请求"),
        ],
    )

    assert [item.tool.name for item in catalog.search("get_issue")] == ["get_issue"]
    assert [item.tool.name for item in catalog.search("issue")] == [
        "get_issue",
        "list_issues",
    ]
    assert [item.tool.name for item in catalog.search("issue", limit=1)] == ["get_issue"]


def test_search_can_be_scoped_to_one_server() -> None:
    catalog = ToolCatalog()
    catalog.replace_server("a", [entry("a", "read")])
    catalog.replace_server("b", [entry("b", "read")])

    assert [item.server for item in catalog.search("read", server="b")] == ["b"]


def test_lazy_only_returns_deferred_entries() -> None:
    catalog = ToolCatalog()
    catalog.replace_server("a", [entry("a", "lazy"), entry("a", "eager", loading="eager")])
    assert [item.tool.name for item in catalog.lazy()] == ["lazy"]


def test_estimate_tokens_rounds_up() -> None:
    assert estimate_tokens("") == 1
    assert estimate_tokens("abcd") == 1
    assert estimate_tokens("abcde") == 2


def test_cache_round_trip_and_fingerprint_check(workdir: Path) -> None:
    cache = CatalogCache(workdir)
    cache.save(
        "fake",
        "fingerprint-1",
        tools=[McpTool(name="echo", description="回显", input_schema={"type": "object"})],
        resources=[McpResource(uri="file:///a.txt", name="a", mime_type="text/plain")],
        resource_templates=[McpResourceTemplate(uri_template="file:///{name}.txt", name="t")],
        prompts=[
            McpPrompt(
                name="review",
                description="评审",
                arguments=(),
            )
        ],
    )

    cached = cache.get("fake", "fingerprint-1")
    assert cached is not None
    assert cached.tool_names == ["echo"]
    assert cached.resource_uris == ["file:///a.txt"]
    assert cached.prompt_names == ["review"]
    assert cache.get("fake", "other") is None

    removed = json.loads((workdir / "mcp_cache.json").read_text(encoding="utf-8"))
    assert removed["version"] == CACHE_VERSION


def test_cache_rejects_a_future_version(workdir: Path) -> None:
    (workdir / "mcp_cache.json").write_text(
        json.dumps({"version": CACHE_VERSION + 1, "servers": {}}), encoding="utf-8"
    )
    assert CatalogCache(workdir).load() == {}


def test_cache_remove_keeps_the_file(workdir: Path) -> None:
    cache = CatalogCache(workdir)
    cache.save(
        "fake",
        "fp",
        tools=[],
        resources=[],
        resource_templates=[],
        prompts=[],
    )
    cache.remove("fake")
    payload = json.loads((workdir / "mcp_cache.json").read_text(encoding="utf-8"))
    assert payload["servers"] == {}


def test_inspector_keeps_a_bounded_history() -> None:
    inspector = CallInspector(limit=2)
    for index in range(3):
        inspector.record(
            server="fake",
            tool="echo",
            arguments={"text": "x" * 1_000},
            result="y" * 1_000,
            duration_ms=index,
            is_error=False,
        )

    records = inspector.recent()
    assert len(records) == 2
    assert [record.duration_ms for record in records] == [1, 2]
    assert len(records[0].arguments) <= 501
    assert len(records[0].result) <= 301
    assert inspector.recent(1)[0].duration_ms == 2

    inspector.clear()
    assert inspector.recent() == []
