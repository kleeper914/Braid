"""项目仓库上的 Git 操作：状态、提交、分支、工作树。

与检查点的区别：这里操作的是**用户自己的** ``.git``，所以每条命令都只做用户明确
要求的事（``git add -A`` 之后立刻提交、删分支只用 ``-d``）。
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from braid_coding_agent.checkpoint.workspace import GitWorkspace, GitWorkspaceError


def repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(("git", "init", "-q", "-b", "main", "."), cwd=path, check=True)
    subprocess.run(("git", "config", "user.email", "t@example.com"), cwd=path, check=True)
    subprocess.run(("git", "config", "user.name", "t"), cwd=path, check=True)
    (path / "app.py").write_text("print('v1')\n", encoding="utf-8")
    subprocess.run(("git", "add", "-A"), cwd=path, check=True)
    subprocess.run(("git", "commit", "-qm", "init"), cwd=path, check=True)
    return path


def out(*args: str, cwd: Path) -> str:
    return subprocess.run(
        ("git", *args), cwd=str(cwd), capture_output=True, text=True, check=True
    ).stdout.strip()


async def test_status_reports_the_branch_and_changes(tmp_path: Path) -> None:
    root = repo(tmp_path / "repo")
    (root / "app.py").write_text("print('v2')\n", encoding="utf-8")
    (root / "new.txt").write_text("new\n", encoding="utf-8")

    workspace = GitWorkspace(cwd=str(root))
    assert await workspace.is_repo()
    status = await workspace.status_short()
    assert "main" in status
    assert "app.py" in status
    assert "new.txt" in status


async def test_non_repo_is_reported_not_guessed(tmp_path: Path) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    workspace = GitWorkspace(cwd=str(plain))
    assert not await workspace.is_repo()
    with pytest.raises(GitWorkspaceError) as excinfo:
        await workspace.status_short()
    assert "不是 Git 仓库" in str(excinfo.value)
    with pytest.raises(GitWorkspaceError):
        await workspace.commit("随便提交", None)


async def test_commit_stages_everything_and_returns_the_hash(tmp_path: Path) -> None:
    root = repo(tmp_path / "repo")
    (root / "app.py").write_text("print('v2')\n", encoding="utf-8")
    (root / "new.txt").write_text("new\n", encoding="utf-8")
    workspace = GitWorkspace(cwd=str(root))

    result = await workspace.commit("更新 app", "把版本号改成 v2")
    assert len(result.short_hash) >= 7
    assert result.subject == "更新 app"
    assert out("log", "-1", "--pretty=%s", cwd=root) == "更新 app"
    assert (
        out("show", "--pretty=%b", "--no-patch", "HEAD", cwd=root)
        .strip()
        .startswith("把版本号改成 v2")
    )
    assert out("status", "--porcelain", cwd=root) == ""


async def test_commit_with_an_empty_subject_is_rejected(tmp_path: Path) -> None:
    root = repo(tmp_path / "repo")
    workspace = GitWorkspace(cwd=str(root))
    with pytest.raises(GitWorkspaceError) as excinfo:
        await workspace.commit("   ", None)
    assert "提交消息" in str(excinfo.value)


async def test_commit_without_changes_is_rejected(tmp_path: Path) -> None:
    root = repo(tmp_path / "repo")
    workspace = GitWorkspace(cwd=str(root))
    with pytest.raises(GitWorkspaceError) as excinfo:
        await workspace.commit("空提交", None)
    assert "没有需要提交" in str(excinfo.value)


async def test_branch_create_switch_delete(tmp_path: Path) -> None:
    root = repo(tmp_path / "repo")
    workspace = GitWorkspace(cwd=str(root))
    await workspace.create_branch("feature/x")
    assert "feature/x" in await workspace.branches()
    await workspace.switch_branch("feature/x")
    assert out("rev-parse", "--abbrev-ref", "HEAD", cwd=root) == "feature/x"
    await workspace.switch_branch("main")
    await workspace.delete_branch("feature/x")
    assert "feature/x" not in await workspace.branches()


async def test_branch_names_are_validated(tmp_path: Path) -> None:
    root = repo(tmp_path / "repo")
    workspace = GitWorkspace(cwd=str(root))
    with pytest.raises(GitWorkspaceError) as excinfo:
        await workspace.create_branch("bad name")
    assert "分支名" in str(excinfo.value)


async def test_worktree_add_and_remove(tmp_path: Path) -> None:
    root = repo(tmp_path / "repo")
    workspace = GitWorkspace(cwd=str(root))
    target = tmp_path / "wt"
    await workspace.add_worktree(str(target), "task/s38")
    entries = await workspace.worktrees()
    assert any(entry.path == str(target) and entry.branch == "task/s38" for entry in entries)
    assert (target / "app.py").exists()

    await workspace.remove_worktree(str(target))
    assert not target.exists()
    assert not any(entry.path == str(target) for entry in await workspace.worktrees())


async def test_worktree_requires_both_arguments(tmp_path: Path) -> None:
    root = repo(tmp_path / "repo")
    workspace = GitWorkspace(cwd=str(root))
    with pytest.raises(GitWorkspaceError) as excinfo:
        await workspace.add_worktree(str(tmp_path / "wt"), "")
    assert "分支名" in str(excinfo.value)


async def test_log_lists_recent_commits(tmp_path: Path) -> None:
    root = repo(tmp_path / "repo")
    (root / "app.py").write_text("print('v2')\n", encoding="utf-8")
    workspace = GitWorkspace(cwd=str(root))
    await workspace.commit("第二个提交", None)
    log = await workspace.log(limit=5)
    assert "第二个提交" in log
    assert "init" in log
