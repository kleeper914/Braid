"""基础检索：内容、标签、中文查询与排序。"""

from __future__ import annotations

from braid_coding_agent.memory import MemoryEntry, MemorySource
from braid_coding_agent.memory.retrieval import query_terms, rank_memories


def entry(
    memory_id: str,
    content: str,
    *,
    tags: tuple[str, ...] = (),
    importance: float = 0.5,
) -> MemoryEntry:
    return MemoryEntry(
        id=memory_id,
        content=content,
        kind="fact",
        scope="project",
        source=MemorySource(kind="user"),
        created_at=1,
        updated_at=2,
        importance=importance,
        confidence=1.0,
        tags=tags,
    )


def test_chinese_query_uses_bigrams() -> None:
    terms = query_terms("测试策略")
    assert "测试" in terms
    assert "策略" in terms


def test_tag_and_content_matches_are_ranked() -> None:
    items = [
        entry("mem-aaaaaa", "项目使用 pytest 写测试", tags=("测试",)),
        entry("mem-bbbbbb", "项目使用 Ruff 检查代码", tags=("格式",)),
    ]
    hits = rank_memories(items, "测试")
    assert [hit.entry.id for hit in hits] == ["mem-aaaaaa"]


def test_excluded_entries_are_not_returned() -> None:
    items = [entry("mem-aaaaaa", "测试策略")]
    assert rank_memories(items, "测试", exclude=("mem-aaaaaa",)) == []


def test_unmatched_query_returns_nothing() -> None:
    items = [entry("mem-aaaaaa", "项目使用 Ruff")]
    assert rank_memories(items, "数据库迁移") == []
