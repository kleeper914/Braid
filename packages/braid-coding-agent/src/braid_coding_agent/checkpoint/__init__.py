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

from braid_coding_agent.checkpoint.git import (
    Git,
    GitError,
    GitResult,
    GitTimeout,
    GitUnavailableError,
)
from braid_coding_agent.checkpoint.store import (
    DEFAULT_MAX_FILE_BYTES,
    CheckpointError,
    CheckpointSettings,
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
