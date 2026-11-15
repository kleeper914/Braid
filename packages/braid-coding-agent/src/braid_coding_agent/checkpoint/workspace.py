"""项目仓库上的 Git 操作：状态、提交、分支、工作树。

与检查点分开的理由：检查点写的是自己的影子仓库，这里的每条命令都**改用户的仓库**。
两类动作混在一个类里，迟早会出现"撤销一次编辑顺手改了他的暂存区"这种事。

## 提交为什么先看完再动手

``/commit`` 的顺序固定为：看状态 → 看差异 → 问确认 → ``git add -A`` → ``git commit``。
先问再暂存的理由很实际：``add -A`` 之后用户即使反悔，暂存区也已经变了；而一次
未确认的暂存会让下一次 ``git diff`` 的输出跟他记忆里的不一样。

``--no-verify`` 一律不加：跳过用户自己配的 pre-commit 钩子等于替他做了"这些检查
不重要"的决定。钩子失败就把失败原文交回去。
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Final

from braid_coding_agent.checkpoint.git import Git, GitError

#: 分支名里不允许出现的字符（其余交给 ``git check-ref-format`` 判定）。
_BAD_BRANCH_CHARS: Final[str] = " \t\n\r~^:?*[\\"


class GitWorkspaceError(RuntimeError):
    """用户仓库上的操作不可用（不是仓库、没有改动、分支名不合法）。"""


@dataclass(slots=True, frozen=True)
class CommitResult:
    """一次提交的结果。``short_hash`` 是 7 位以上的短哈希。"""

    short_hash: str
    subject: str


@dataclass(slots=True, frozen=True)
class WorktreeEntry:
    """``git worktree list`` 的一项。分离头指针时 ``branch`` 为空。"""

    path: str
    head: str
    branch: str

    def describe(self) -> str:
        label = self.branch or "(detached)"
        return f"{self.path} · {label}"


class GitWorkspace:
    """在工作目录所属的仓库上跑 git。构造时不触盘。"""

    def __init__(self, *, cwd: str, git: Git | None = None) -> None:
        self._cwd = os.path.abspath(cwd)
        self._git = git if git is not None else Git(cwd=self._cwd)

    @property
    def cwd(self) -> str:
        return self._cwd

    # ------------------------------------------------------------------ 判定

    async def is_repo(self) -> bool:
        """工作目录是否在一个 git 工作树里。不抛异常，供界面分支。"""
        result = await self._git.run("rev-parse", "--is-inside-work-tree")
        return result.ok and result.text.strip() == "true"

    async def require_repo(self) -> None:
        if not await self.is_repo():
            raise GitWorkspaceError(
                f"{self._cwd} 不是 Git 仓库：提交、分支与工作树需要先 git init；"
                "文件检查点不受影响（/undo、/redo、/diff 仍可用）"
            )

    async def root(self) -> str:
        """仓库根目录。子目录里启动时用它说明"提交的是哪个仓库"。"""
        await self.require_repo()
        return await self._git.out("rev-parse", "--show-toplevel")

    # ------------------------------------------------------------------ 只读

    async def status_short(self) -> str:
        """``git status --short --branch``。第一行是分支，之后是改动。"""
        await self.require_repo()
        return await self._git.out("status", "--short", "--branch")

    async def current_branch(self) -> str:
        """当前分支名；处于分离头指针时返回 ``HEAD``。"""
        await self.require_repo()
        return await self._git.out("rev-parse", "--abbrev-ref", "HEAD")

    async def diff(self) -> str:
        """工作树相对索引的全部差异。"""
        await self.require_repo()
        return await self._git.out("diff", "--no-color")

    async def diff_stat(self) -> str:
        """``git diff --stat``。提交前给用户看的那一行摘要。"""
        await self.require_repo()
        return await self._git.out("diff", "--stat")

    async def staged(self) -> str:
        """已经暂存的改动列表（``--cached``）。"""
        await self.require_repo()
        return await self._git.out("diff", "--cached", "--name-status")

    async def log(self, *, limit: int = 5) -> str:
        """最近若干条提交，一行一条：短哈希 + 标题。"""
        await self.require_repo()
        return await self._git.out("log", f"-{max(1, limit)}", "--pretty=%h %s")

    # ------------------------------------------------------------------ 提交

    async def commit(self, subject: str, body: str | None = None) -> CommitResult:
        """暂存全部改动并提交。

        :raises GitWorkspaceError: 消息为空、不是仓库、或没有改动。
        :raises GitError: git 拒绝提交（身份未配置、钩子失败等），原文在消息里。
        """
        message = subject.strip()
        if not message:
            raise GitWorkspaceError("提交消息不能为空：用 /commit <消息> 给一条")
        await self.require_repo()
        status = await self.status_short()
        if not status.splitlines()[1:]:
            raise GitWorkspaceError("没有需要提交的改动：工作树是干净的")

        await self._git.out("add", "-A")
        args = ["commit", "-m", message]
        if body is not None and body.strip():
            args.extend(["-m", body.strip()])
        await self._git.out(*args)
        raw = await self._git.out("log", "-1", "--pretty=%h")
        return CommitResult(short_hash=raw, subject=message)

    # ------------------------------------------------------------------ 分支

    async def branches(self) -> tuple[str, ...]:
        """本地分支名，按 git 的排序（当前分支在前）。"""
        await self.require_repo()
        raw = await self._git.out("branch", "--format=%(refname:short)")
        return tuple(line.strip() for line in raw.splitlines() if line.strip())

    async def create_branch(self, name: str) -> None:
        await self._validate_branch(name)
        await self.require_repo()
        await self._git.out("branch", "--", name)

    async def switch_branch(self, name: str) -> None:
        await self._validate_branch(name)
        await self.require_repo()
        await self._git.out("switch", name)

    async def delete_branch(self, name: str) -> None:
        """只做安全删除（``-d``）：没有合并的分支会失败，这是有意的。"""
        await self._validate_branch(name)
        await self.require_repo()
        await self._git.out("branch", "-d", "--", name)

    async def _validate_branch(self, name: str) -> None:
        candidate = name.strip()
        if not candidate:
            raise GitWorkspaceError("分支名不能为空")
        if any(char in candidate for char in _BAD_BRANCH_CHARS) or candidate.startswith("-"):
            raise GitWorkspaceError(f"分支名不合法：{name!r}（不能含空格、~^:?*[\\ 或以 - 开头）")
        result = await self._git.run("check-ref-format", "--branch", candidate)
        if not result.ok:
            reason = result.error_text.strip() or "git 拒绝了这个名字"
            raise GitWorkspaceError(f"分支名不合法：{candidate!r}（{reason}）")

    # ---------------------------------------------------------------- 工作树

    async def worktrees(self) -> tuple[WorktreeEntry, ...]:
        """全部工作树。第一项总是主工作树。"""
        await self.require_repo()
        raw = await self._git.out("worktree", "list", "--porcelain")
        entries: list[WorktreeEntry] = []
        path = ""
        head = ""
        branch = ""
        for line in [*raw.splitlines(), ""]:
            if not line.strip():
                if path:
                    entries.append(WorktreeEntry(path=path, head=head, branch=branch))
                path, head, branch = "", "", ""
                continue
            key, _, value = line.partition(" ")
            if key == "worktree":
                path = value
            elif key == "HEAD":
                head = value
            elif key == "branch":
                branch = value.removeprefix("refs/heads/")
        return tuple(entries)

    async def add_worktree(self, path: str, branch: str) -> None:
        """在新目录里开一个工作树，分支不存在时新建。"""
        await self._validate_branch(branch)
        if not path.strip():
            raise GitWorkspaceError("工作树路径不能为空：用 /worktree add <路径> <分支名>")
        await self.require_repo()
        target = os.path.abspath(os.path.join(self._cwd, path))
        await self._git.out("worktree", "add", "-b", branch.strip(), target)

    async def remove_worktree(self, path: str) -> None:
        """删掉一个工作树。有未提交改动时 git 会拒绝，这里不加强制参数。"""
        if not path.strip():
            raise GitWorkspaceError("工作树路径不能为空：用 /worktree remove <路径>")
        await self.require_repo()
        target = os.path.abspath(os.path.join(self._cwd, path))
        await self._git.out("worktree", "remove", target)


__all__ = ["CommitResult", "GitWorkspace", "GitWorkspaceError", "WorktreeEntry"]

#: ``GitError`` 也属于这里对外承诺的失败类型，调用方通常一起捕获。
GIT_FAILURES = (GitWorkspaceError, GitError)
