"""检查点、撤销与 Git 集成（S38）。

两层对象，各自只有一个职责：

- :class:`~braid_coding_agent.checkpoint.store.CheckpointStore`：影子仓库里的
  工作区快照、回合记录、撤销/重做与会话 diff。它从不碰用户的 ``.git``。
- :class:`~braid_coding_agent.checkpoint.workspace.GitWorkspace`：用户仓库上的
  status / commit / branch / worktree。它从不写快照。

两个模块都通过 :class:`~braid_coding_agent.checkpoint.git.Git` 跑命令，所以
"外部命令可超时、可取消、可审计"这条约束只有一处实现。

对外只导出装配与展示需要的东西；``Git`` 与两个错误类型也给出去，组合根要区分
"git 不存在"（关闭检查点）与"git 执行失败"（拒绝这次工具调用）。
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from braid_coding_agent.checkpoint.git import (
        Git,
        GitError,
        GitResult,
        GitTimeout,
        GitUnavailableError,
    )
    from braid_coding_agent.checkpoint.settings import (
        DEFAULT_MAX_FILE_BYTES,
        CheckpointSettings,
    )
    from braid_coding_agent.checkpoint.store import (
        CheckpointError,
        CheckpointStatus,
        CheckpointStore,
        CheckpointTurn,
        FileChange,
        SessionDiff,
        SkippedFile,
        UndoResult,
    )
    from braid_coding_agent.checkpoint.workspace import (
        CommitResult,
        GitWorkspace,
        GitWorkspaceError,
        WorktreeEntry,
    )

#: 导出名 → 定义它的模块。配置层只取 ``CheckpointSettings`` 时不会加载影子仓库。
_LAZY_EXPORTS: dict[str, str] = {
    "DEFAULT_MAX_FILE_BYTES": "braid_coding_agent.checkpoint.settings",
    "CheckpointSettings": "braid_coding_agent.checkpoint.settings",
    "CheckpointError": "braid_coding_agent.checkpoint.store",
    "CheckpointStatus": "braid_coding_agent.checkpoint.store",
    "CheckpointStore": "braid_coding_agent.checkpoint.store",
    "CheckpointTurn": "braid_coding_agent.checkpoint.store",
    "FileChange": "braid_coding_agent.checkpoint.store",
    "SessionDiff": "braid_coding_agent.checkpoint.store",
    "SkippedFile": "braid_coding_agent.checkpoint.store",
    "UndoResult": "braid_coding_agent.checkpoint.store",
    "Git": "braid_coding_agent.checkpoint.git",
    "GitError": "braid_coding_agent.checkpoint.git",
    "GitResult": "braid_coding_agent.checkpoint.git",
    "GitTimeout": "braid_coding_agent.checkpoint.git",
    "GitUnavailableError": "braid_coding_agent.checkpoint.git",
    "CommitResult": "braid_coding_agent.checkpoint.workspace",
    "GitWorkspace": "braid_coding_agent.checkpoint.workspace",
    "GitWorkspaceError": "braid_coding_agent.checkpoint.workspace",
    "WorktreeEntry": "braid_coding_agent.checkpoint.workspace",
}


def __getattr__(name: str) -> object:
    """按需导入导出名。"""
    module_name = _LAZY_EXPORTS.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module = importlib.import_module(module_name)
    value = getattr(module, name)
    globals()[name] = value
    return value


__all__ = [
    "DEFAULT_MAX_FILE_BYTES",
    "CheckpointError",
    "CheckpointSettings",
    "CheckpointStatus",
    "CheckpointStore",
    "CheckpointTurn",
    "CommitResult",
    "FileChange",
    "Git",
    "GitError",
    "GitResult",
    "GitTimeout",
    "GitUnavailableError",
    "GitWorkspace",
    "GitWorkspaceError",
    "SessionDiff",
    "SkippedFile",
    "UndoResult",
    "WorktreeEntry",
]
