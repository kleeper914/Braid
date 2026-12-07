"""子代理记忆范围：只拿定义允许的范围，并且只读。"""

from __future__ import annotations

from pathlib import Path

import pytest

from braid_ai import FakeClock
from braid_coding_agent.memory import (
    MemoryAccess,
    MemoryOptions,
    MemoryPermissionError,
    MemorySessionRef,
    build_memory_store,
    build_session_memory,
    resolve_memory_access,
)

T0 = 1_760_000_000_000


def test_main_session_gets_all_scopes_writable() -> None:
    access = resolve_memory_access(requested=None, parent=None)
    assert access is not None
    assert access.scopes == ("user", "project", "session")
    assert access.writable is True


def test_child_gets_one_read_only_scope() -> None:
    parent = MemoryAccess(scopes=("user", "project", "session"), writable=True)
    access = resolve_memory_access(requested="project", parent=parent)
    assert access is not None
    assert access.scopes == ("project",)
    assert access.writable is False


def test_child_cannot_widen_parent_access() -> None:
    parent = MemoryAccess(scopes=("user",), writable=False)
    assert resolve_memory_access(requested="project", parent=parent) is None


def test_child_with_none_gets_no_memory() -> None:
    parent = MemoryAccess(scopes=("user", "project", "session"), writable=True)
    assert resolve_memory_access(requested="none", parent=parent) is None


def test_child_without_parent_access_gets_nothing() -> None:
    assert resolve_memory_access(requested="project", parent=None) is None


def options(tmp_path: Path) -> MemoryOptions:
    project = tmp_path / "project"
    return MemoryOptions(
        enabled=True,
        agent_dir=tmp_path / "agent",
        project_root=project,
        project_dir=project / ".braid" / "memory",
    )


def test_child_store_reads_only_the_granted_scope(tmp_path: Path) -> None:
    configured = options(tmp_path)
    parent_dir = tmp_path / "parent-session"
    parent_store = build_memory_store(
        options=configured,
        session_id="parent",
        session_dir=parent_dir,
        access=MemoryAccess(scopes=("user", "project", "session"), writable=True),
        clock=FakeClock(now=T0),
    )
    parent_store.add(content="用户偏好中文", kind="preference", scope="user")
    project_item = parent_store.add(content="项目使用 Ruff", kind="fact", scope="project")
    session_item = parent_store.add(content="本次只讨论 Memory", kind="decision", scope="session")
    parent = MemorySessionRef(
        session_id="parent",
        session_dir=parent_dir,
        scopes=("user", "project", "session"),
    )

    child = build_session_memory(
        options=configured,
        session_id="child",
        session_dir=tmp_path / "child-session",
        requested="project",
        parent=parent,
        clock=FakeClock(now=T0),
    )

    assert child is not None
    assert child.store.access == MemoryAccess(scopes=("project",), writable=False)
    assert [entry.id for entry in child.store.list_entries()] == [project_item.id]
    with pytest.raises(MemoryPermissionError):
        child.store.list_entries("user")
    with pytest.raises(MemoryPermissionError):
        child.store.add(content="不能写", kind="fact", scope="project")

    session_child = build_session_memory(
        options=configured,
        session_id="child",
        session_dir=tmp_path / "child-session",
        requested="session",
        parent=parent,
        clock=FakeClock(now=T0),
    )
    assert session_child is not None
    assert session_child.store.get(session_item.id).content == "本次只讨论 Memory"


def test_child_cannot_take_a_scope_outside_the_parent(tmp_path: Path) -> None:
    configured = options(tmp_path)
    parent = MemorySessionRef(
        session_id="parent",
        session_dir=tmp_path / "parent-session",
        scopes=("project",),
    )
    assert (
        build_session_memory(
            options=configured,
            session_id="child",
            session_dir=tmp_path / "child-session",
            requested="user",
            parent=parent,
            clock=FakeClock(now=T0),
        )
        is None
    )


def test_subagent_without_parent_reference_builds_nothing(tmp_path: Path) -> None:
    configured = options(tmp_path)
    assert (
        build_session_memory(
            options=configured,
            session_id="child",
            session_dir=tmp_path / "child-session",
            requested="project",
            parent=None,
            clock=FakeClock(now=T0),
        )
        is None
    )


def test_disabled_memory_builds_nothing(tmp_path: Path) -> None:
    configured = options(tmp_path)
    disabled = MemoryOptions(
        enabled=False,
        agent_dir=configured.agent_dir,
        project_root=configured.project_root,
        project_dir=configured.project_dir,
    )
    assert (
        build_session_memory(
            options=disabled,
            session_id="session-1",
            session_dir=tmp_path / "session-1",
            requested=None,
            parent=None,
            clock=FakeClock(now=T0),
        )
        is None
    )
