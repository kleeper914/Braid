"""首次初始化写入的权限规则。

默认规则只覆盖最常用的读写与命令边界。用户可以在 ``permissions.json`` 里直接
修改，也可以用 ``/permission-rules`` 面板增删。内置的凭证拒绝与破坏性命令拒绝
仍由代码保留，删掉这里的同名规则不会解除那几道硬边界。
"""

from __future__ import annotations

from braid_coding_agent.permissions.model import PermissionAction

DEFAULT_ALLOW_RULES: tuple[str, ...] = (
    "Read",
    "Grep",
    "Glob",
    "LS",
    "Bash(git status *)",
    "Bash(git diff *)",
    "Bash(git log *)",
    "Bash(git show *)",
    "Bash(git branch *)",
    "Bash(git rev-parse *)",
    "Bash(ls *)",
    "Bash(pwd)",
    "Bash(rg *)",
)

DEFAULT_ASK_RULES: tuple[str, ...] = (
    "Bash(git push *)",
    "Bash(git commit *)",
    "Bash(git checkout *)",
    "Bash(git reset *)",
    "Bash(git rebase *)",
    "Bash(git merge *)",
    "WebFetch",
    "WebSearch",
    "mcp__*",
)

DEFAULT_DENY_RULES: tuple[str, ...] = (
    "Bash(rm -rf *)",
    "Bash(rm -fr *)",
    "Bash(sudo)",
    "Bash(sudo *)",
    "Bash(chmod 777 *)",
    "Read(./.env)",
    "Read(./.env.local)",
    "Read(./.env.development)",
    "Read(./.env.production)",
    "Read(./.env.staging)",
    "Read(./.env.test)",
    "Read(./secrets/**)",
    "Read(~/.ssh/**)",
    "Read(~/.aws/**)",
    "Read(~/.config/gcloud/**)",
    "Write(~/.ssh/**)",
    "Write(~/.aws/**)",
)


def default_rules() -> tuple[tuple[PermissionAction, str], ...]:
    """默认规则按 ``(动作, 文本)`` 展开，写入时再按动作分组。"""
    return (
        *(("allow", text) for text in DEFAULT_ALLOW_RULES),
        *(("ask", text) for text in DEFAULT_ASK_RULES),
        *(("deny", text) for text in DEFAULT_DENY_RULES),
    )


__all__ = [
    "DEFAULT_ALLOW_RULES",
    "DEFAULT_ASK_RULES",
    "DEFAULT_DENY_RULES",
    "default_rules",
]
