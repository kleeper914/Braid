"""后台子代理的 Git 工作树隔离。

为什么后台任务要独立工作树：两个子代理同时改文件时，共享工作目录会让后写的覆盖
先写的，父会话也很难说清"这份 diff 是谁产生的"。``git worktree add`` 给每个任务
一条独立分支与一个独立目录，父工作树保持干净，任务结束后 ``git diff`` 就是它的
交付物。目录留在磁盘上，用户可以用 ``/worktree remove <路径>`` 清掉。

工作树建立在运行时根目录下（``<agent_dir>/worktrees/<task_id>``），不放进项目目录：
放进项目会让它们出现在父仓库的 ``git status`` 里，等于把隔离产物又混回被隔离的对象。
"""

from __future__ import annotations

import os
from dataclasses import dataclass

from braid_coding_agent.checkpoint import Git, GitWorkspace


@dataclass(slots=True, frozen=True)
class WorktreeHandle:
    """一条已建好的工作树。"""

    path: str
    branch: str
    root: str


def worktree_path(root: str, task_id: str) -> str:
    return os.path.join(root, task_id)


async def create_worktree(*, cwd: str, root: str, task_id: str) -> WorktreeHandle:
    """在 ``root`` 下建一条工作树。不是 Git 仓库、没有提交或 git 不可用都会失败。

    失败直接抛 :class:`~braid_coding_agent.checkpoint.git.GitError` 或
    :class:`~braid_coding_agent.checkpoint.workspace.GitWorkspaceError`，由调用方
    折成 ``is_error`` 工具结果。绝不悄悄退回共享工作目录。
    """
    workspace = GitWorkspace(cwd=cwd)
    await workspace.require_repo()
    path = os.path.abspath(worktree_path(root, task_id))
    branch = f"braid/{task_id}"
    await workspace.add_worktree(path, branch)
    return WorktreeHandle(path=path, branch=branch, root=os.path.abspath(cwd))


async def collect_diff(handle: WorktreeHandle) -> tuple[str, tuple[str, ...]]:
    """取这条工作树相对其基线的完整 diff 与改动文件清单。

    ``git add -A -N`` 只是把新文件登记成"意图添加"，不写入内容也不提交；有了它，
    ``git diff`` 才会把子代理新建的文件一起列出来。只跑 ``git diff`` 会漏掉这类改动，
    父代理会以为子代理什么都没做。
    """
    git = Git(cwd=handle.path)
    await git.out("add", "-A", "-N")
    diff = await git.out("diff", "--no-color")
    names = await git.out("diff", "--name-only")
    files = tuple(line.strip() for line in names.splitlines() if line.strip())
    return diff, files


__all__ = ["WorktreeHandle", "collect_diff", "create_worktree", "worktree_path"]
