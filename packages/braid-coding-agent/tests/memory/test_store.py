"""记忆存储：持久化、范围隔离、损坏文件与写入权限。"""

from __future__ import annotations

import shutil
from dataclasses import replace
from pathlib import Path

import pytest

from braid_ai import FakeClock
from braid_coding_agent.memory import (
    MemoryAccess,
    MemoryConflictError,
    MemoryOptions,
    MemoryPermissionError,
    MemoryScope,
    MemorySessionRef,
    MemoryStore,
    build_memory_store,
)
from braid_coding_agent.memory.format import dump_memory

T0 = 1_760_000_000_000


def options(tmp_path: Path) -> MemoryOptions:
    project = tmp_path / "project"
    return MemoryOptions(
        enabled=True,
        agent_dir=tmp_path / "agent",
        project_root=project,
        project_dir=project / ".braid" / "memory",
    )


def store(
    tmp_path: Path,
    *,
    scopes: tuple[MemoryScope, ...] = ("user", "project", "session"),
    writable: bool = True,
    session_id: str = "session-1",
    session_dir: Path | None = None,
) -> MemoryStore:
    return build_memory_store(
        options=options(tmp_path),
        session_id=session_id,
        session_dir=session_dir or tmp_path / "agent" / "sessions" / session_id / "memory",
        access=MemoryAccess(scopes=scopes, writable=writable),
        clock=FakeClock(now=T0),
    )


def test_add_update_delete_persist_across_stores(tmp_path: Path) -> None:
    first = store(tmp_path)
    item = first.add(
        content="项目使用 uv 管理依赖",
        kind="decision",
        scope="project",
        tags=("构建",),
        importance=0.9,
    )
    assert first.path_for("project").joinpath(f"{item.id}.md").is_file()

    second = store(tmp_path)
    loaded = second.get(item.id)
    assert loaded.content == "项目使用 uv 管理依赖"
    assert loaded.tags == ("构建",)

    updated = second.update(item.id, content="项目使用 uv workspace 管理依赖")
    assert updated.updated_at >= item.updated_at
    third = store(tmp_path)
    assert third.get(item.id).content == "项目使用 uv workspace 管理依赖"

    third.delete(item.id)
    fourth = store(tmp_path)
    assert fourth.list_entries("project") == []


def test_update_version_increases_without_clock_advance(tmp_path: Path) -> None:
    memory = store(tmp_path)
    item = memory.add(content="项目使用 uv 管理依赖", kind="decision", scope="project")

    updated = memory.update(
        item.id,
        content="项目使用 uv workspace 管理依赖",
        expected_updated_at=item.updated_at,
    )

    assert updated.updated_at > item.updated_at
    with pytest.raises(MemoryConflictError):
        memory.update(item.id, content="过期修改", expected_updated_at=item.updated_at)
    assert memory.get(item.id).content == "项目使用 uv workspace 管理依赖"


def test_scopes_are_physically_separated(tmp_path: Path) -> None:
    full = store(tmp_path)
    user = full.add(content="用户偏好中文", kind="preference", scope="user")
    project = full.add(content="项目使用 Ruff", kind="fact", scope="project")
    session = full.add(content="本次只讨论 Memory", kind="fact", scope="session")

    user_store = store(tmp_path, scopes=("user",))
    project_store = store(tmp_path, scopes=("project",))
    assert [item.id for item in user_store.list_entries()] == [user.id]
    assert [item.id for item in project_store.list_entries()] == [project.id]
    assert full.get(session.id).content == "本次只讨论 Memory"
    assert full.path_for("user") != full.path_for("project")
    assert full.path_for("user").name == "user"


def test_corrupt_and_empty_files_are_skipped_with_diagnostics(tmp_path: Path) -> None:
    memory_store = store(tmp_path)
    valid = memory_store.add(content="仍然可用", kind="fact", scope="project")
    project_dir = memory_store.path_for("project")
    (project_dir / "mem-empty.md").write_text("", encoding="utf-8")
    (project_dir / "mem-broken.md").write_text("不是 frontmatter", encoding="utf-8")

    reloaded = store(tmp_path)
    entries = reloaded.list_entries("project")
    assert [item.id for item in entries] == [valid.id]
    assert len(reloaded.diagnostics) == 2
    assert all("mem-" in item.path for item in reloaded.diagnostics)


def test_oversized_file_is_skipped(tmp_path: Path) -> None:
    memory_store = store(tmp_path)
    project_dir = memory_store.path_for("project")
    project_dir.mkdir(parents=True, exist_ok=True)
    (project_dir / "mem-big.md").write_text("x" * (65 * 1024), encoding="utf-8")

    reloaded = store(tmp_path)

    assert reloaded.list_entries("project") == []
    assert any("超过" in item.message for item in reloaded.diagnostics)


def test_copied_file_does_not_cross_scope(tmp_path: Path) -> None:
    memory_store = store(tmp_path)
    item = memory_store.add(content="只属于用户", kind="fact", scope="user")
    source = memory_store.path_for("user") / f"{item.id}.md"
    target = memory_store.path_for("project") / source.name
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, target)

    project_store = store(tmp_path, scopes=("project",))
    assert project_store.list_entries("project") == []
    assert any("声明为 user" in item.message for item in project_store.diagnostics)


def test_external_rewrite_is_visible_after_refresh(tmp_path: Path) -> None:
    memory_store = store(tmp_path)
    item = memory_store.add(content="旧内容", kind="fact", scope="project")
    path = memory_store.path_for("project") / f"{item.id}.md"
    changed = replace(item, content="新内容", updated_at=T0 + 5_000)
    path.write_text(dump_memory(changed), encoding="utf-8")

    assert memory_store.get(item.id).content == "新内容"


def test_add_keeps_external_entries_added_after_the_first_load(tmp_path: Path) -> None:
    memory_store = store(tmp_path)
    assert memory_store.list_entries("project") == []
    other = store(tmp_path)
    external = other.add(content="另一个进程写入", kind="fact", scope="project")

    memory_store.add(content="本次写入", kind="fact", scope="project")

    ids = {item.id for item in memory_store.list_entries("project")}
    assert external.id in ids
    assert len(ids) == 2


def test_read_only_store_rejects_writes(tmp_path: Path) -> None:
    memory_store = store(tmp_path, writable=False)
    with pytest.raises(MemoryPermissionError):
        memory_store.add(content="不能写", kind="fact", scope="project")


def test_unknown_scope_and_prefix_are_handled(tmp_path: Path) -> None:
    memory_store = store(tmp_path, scopes=("user",))
    item = memory_store.add(content="用户偏好", kind="preference", scope="user")
    assert memory_store.get(item.id[:8]).id == item.id
    with pytest.raises(MemoryPermissionError):
        memory_store.list_entries("project")


def test_child_session_scope_uses_parent_location(tmp_path: Path) -> None:
    parent_dir = tmp_path / "parent-session-memory"
    parent = store(tmp_path, session_id="parent", session_dir=parent_dir)
    item = parent.add(content="父会话内的决定", kind="decision", scope="session")
    child = store(
        tmp_path,
        scopes=("session",),
        writable=False,
        session_id="child",
        session_dir=tmp_path / "child-session-memory",
    )
    # 子存储默认使用自己的目录；显式传父位置时读到的才是父会话记忆。
    assert child.list_entries("session") == []
    child_with_parent = build_memory_store(
        options=options(tmp_path),
        session_id="child",
        session_dir=tmp_path / "child-session-memory",
        access=MemoryAccess(scopes=("session",), writable=False),
        parent=MemorySessionRef(
            session_id="parent",
            session_dir=parent_dir,
            scopes=("user", "project", "session"),
        ),
        clock=FakeClock(now=T0),
    )
    assert child_with_parent.get(item.id).content == "父会话内的决定"
