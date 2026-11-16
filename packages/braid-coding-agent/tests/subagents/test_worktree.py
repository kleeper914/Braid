"""后台子代理的 Git 工作树隔离：真实 git 命令，不替身。"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from braid_coding_agent.checkpoint import GitWorkspace, GitWorkspaceError
from braid_coding_agent.subagents.worktree import (
    collect_diff,
    create_worktree,
    worktree_path,
)


def git(cwd: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


def repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    git(path, "init", "-q")
    git(path, "config", "user.email", "braid@example.com")
    git(path, "config", "user.name", "Braid Tests")
    (path / "README.md").write_text("# demo\n", encoding="utf-8")
    git(path, "add", "-A")
    git(path, "commit", "-q", "-m", "initial")
    return path


def test_worktree_path_is_under_the_runtime_root(tmp_path: Path) -> None:
    path = worktree_path(str(tmp_path / "worktrees"), "task-7")
    assert path == str(tmp_path / "worktrees" / "task-7")


async def test_two_worktrees_modify_different_files_without_crossing(tmp_path: Path) -> None:
    main = repo(tmp_path / "project")
    root = tmp_path / "worktrees"
    root.mkdir()

    first = await create_worktree(cwd=str(main), root=str(root), task_id="task-1")
    second = await create_worktree(cwd=str(main), root=str(root), task_id="task-2")
    assert Path(first.path).is_dir() and Path(second.path).is_dir()
    assert first.path != second.path
    assert first.branch == "braid/task-1"
    assert second.branch == "braid/task-2"

    (Path(first.path) / "one.txt").write_text("来自第一个子代理\n", encoding="utf-8")
    (Path(second.path) / "two.txt").write_text("来自第二个子代理\n", encoding="utf-8")

    first_diff, first_files = await collect_diff(first)
    second_diff, second_files = await collect_diff(second)
    assert first_files == ("one.txt",)
    assert second_files == ("two.txt",)
    assert "来自第一个子代理" in first_diff and "two.txt" not in first_diff
    assert "来自第二个子代理" in second_diff and "one.txt" not in second_diff
    # 主工作树没被任何一个子代理碰到。
    assert not (main / "one.txt").exists()
    assert not (main / "two.txt").exists()

    worktrees = await GitWorkspace(cwd=str(main)).worktrees()
    paths = {entry.path for entry in worktrees}
    assert first.path in paths and second.path in paths


async def test_collect_diff_includes_new_untracked_files(tmp_path: Path) -> None:
    main = repo(tmp_path / "project")
    root = tmp_path / "worktrees"
    root.mkdir()
    handle = await create_worktree(cwd=str(main), root=str(root), task_id="task-3")
    (Path(handle.path) / "brand_new.txt").write_text("新文件\n", encoding="utf-8")
    diff, files = await collect_diff(handle)
    assert files == ("brand_new.txt",)
    assert "+新文件" in diff


async def test_non_repo_fails_closed(tmp_path: Path) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    with pytest.raises(GitWorkspaceError):
        await create_worktree(cwd=str(plain), root=str(tmp_path / "worktrees"), task_id="task-4")
