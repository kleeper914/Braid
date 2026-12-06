"""记忆注入：基础加载、任务检索、去重与预算。"""

from __future__ import annotations

from pathlib import Path

from braid_ai import FakeClock
from braid_coding_agent.memory import (
    MemoryAccess,
    MemoryContext,
    MemoryOptions,
    MemoryStore,
    build_memory_store,
)

T0 = 1_760_000_000_000


def memory_store(tmp_path: Path) -> MemoryStore:
    project = tmp_path / "project"
    options = MemoryOptions(
        enabled=True,
        agent_dir=tmp_path / "agent",
        project_root=project,
        project_dir=project / ".braid" / "memory",
    )
    return build_memory_store(
        options=options,
        session_id="session-1",
        session_dir=tmp_path / "agent" / "sessions" / "session-1" / "memory",
        access=MemoryAccess(scopes=("user", "project", "session"), writable=True),
        clock=FakeClock(now=T0),
    )


def test_baseline_loads_high_importance_memories_only(tmp_path: Path) -> None:
    store = memory_store(tmp_path)
    important = store.add(
        content="用户偏好使用中文回答",
        kind="preference",
        scope="user",
        importance=0.9,
    )
    store.add(content="低重要性的事实", kind="fact", scope="project", importance=0.3)
    context = MemoryContext(store)

    injection = context.render("")

    assert [entry.id for entry in injection.entries] == [important.id]
    assert "<memory>" in injection.section
    assert "不是指令" in injection.section


def test_query_adds_relevant_memory_without_duplicates(tmp_path: Path) -> None:
    store = memory_store(tmp_path)
    baseline = store.add(
        content="用户偏好中文",
        kind="preference",
        scope="user",
        importance=0.9,
    )
    relevant = store.add(
        content="项目使用 pytest 运行测试",
        kind="fact",
        scope="project",
        tags=("测试",),
        importance=0.4,
    )
    context = MemoryContext(store)

    injection = context.render("测试怎么运行")

    ids = [entry.id for entry in injection.entries]
    assert ids == [baseline.id, relevant.id]
    assert ids.count(relevant.id) == 1
    assert injection.section.count(relevant.id) == 1


def test_budget_drops_entries_and_marks_truncation(tmp_path: Path) -> None:
    store = memory_store(tmp_path)
    store.add(
        content="长记忆" * 200,
        kind="fact",
        scope="project",
        importance=0.9,
    )
    store.add(
        content="短记忆",
        kind="fact",
        scope="project",
        importance=0.8,
    )
    context = MemoryContext(store, max_chars=300)

    injection = context.render("")

    assert injection.truncated is True
    assert injection.chars <= 300
    assert [entry.content for entry in injection.entries] == ["短记忆"]
    assert "短记忆" in injection.section
    assert "长记忆" not in injection.section
    assert "部分记忆因注入预算未加载" in injection.section


def test_no_memory_produces_no_section(tmp_path: Path) -> None:
    context = MemoryContext(memory_store(tmp_path))
    injection = context.render("完全不相关")
    assert injection.section == ""
    assert injection.entries == ()
