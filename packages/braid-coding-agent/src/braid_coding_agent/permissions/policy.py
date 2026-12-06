"""权限模式与只读限制的策略表。

审批模式回答"未命中规则时默认怎么做、执行边界在哪里"：

- ``default``：在工作区沙箱内自动执行；越过边界的操作询问用户；
- ``auto``：保持同一沙箱；需要审批的操作交给 Reviewer；
- ``full``：关闭工作区沙箱；未命中的操作直接执行，显式 ``ask`` 规则不再弹窗。

只读限制回答"哪些工具根本不能调用"。它由规划模式与只读子代理使用，与审批模式
正交：``default + plan`` 既保留沙箱，又拒绝一切写操作。

显式 ``deny`` 在任何模式下都生效，``full`` 也不例外。它是管理员与用户写下的
硬性约束，不属于"常规操作审批"。
"""

from __future__ import annotations

from braid_coding_agent.permissions.model import (
    NETWORK_TOOLS,
    PLAN_FILE_NAMES,
    PLAN_TOOLS,
    READ_ONLY_TOOLS,
    SHELL_TOOLS,
    WRITE_TOOLS,
    PermissionAction,
    PermissionMode,
    PermissionRequest,
    PermissionRestriction,
)
from braid_coding_agent.permissions.readonly import read_only_command_problem

#: ``plan`` 限制在只读工具之外额外放行的工具。
#:
#: - ``skill``：只把技能正文读进上下文，不碰工作区；
#: - ``task``：派生子代理做只读探索。子代理继承父会话的限制层。
PLAN_EXTRA_TOOLS: frozenset[str] = frozenset({"submit_plan", "skill", "task"})


def mode_block_reason(restriction: PermissionRestriction, request: PermissionRequest) -> str | None:
    """只读限制给出的硬边界。返回拒绝理由；``None`` 表示不拦这次调用。"""
    if restriction == "normal":
        return None
    name = request.tool_name
    if name in READ_ONLY_TOOLS:
        return None
    if restriction == "plan":
        if name in PLAN_TOOLS or name in PLAN_EXTRA_TOOLS:
            return None
        if name in WRITE_TOOLS and _all_plan_files(request.paths):
            return None
        if name == "bash":
            problem = read_only_command_problem(request)
            if problem is None:
                return None
            return f"规划模式只允许只读命令（{problem}）"
    if name in NETWORK_TOOLS:
        return None
    return f"{restriction} 限制拒绝调用 {name}，只放行只读操作"


def mode_default(
    mode: PermissionMode,
    restriction: PermissionRestriction,
    tool_name: str,
    default: PermissionAction,
) -> PermissionAction:
    """没有规则命中时的兜底动作。

    ``full`` 把兜底的询问改成允许；``default`` 与 ``auto`` 在沙箱内自动执行读、
    写与命令，把网络工具与 MCP 工具留作需要审批的类别。``deny`` 兜底在任何模式
    下都保留。
    """
    if restriction in ("read-only", "plan"):
        if tool_name in NETWORK_TOOLS:
            return default
        return "allow"
    if mode == "full":
        return "allow" if default == "ask" else default
    if tool_name in NETWORK_TOOLS or tool_name.startswith("mcp__"):
        return default
    if tool_name in READ_ONLY_TOOLS:
        return "allow" if default == "ask" else default
    if tool_name in WRITE_TOOLS or tool_name in SHELL_TOOLS:
        return "allow" if default == "ask" else default
    if tool_name in PLAN_TOOLS or tool_name in ("task", "skill", "format", "lsp"):
        return "allow" if default == "ask" else default
    return default


def mode_label(mode: PermissionMode) -> str:
    """一行说明，供 `/permission mode` 与 `/permission-mode` 列出。"""
    labels: dict[PermissionMode, str] = {
        "default": "工作区沙箱内自动执行，越界操作询问用户",
        "auto": "工作区沙箱内自动执行，越界操作交给 Reviewer",
        "full": "关闭工作区沙箱，常规操作不再询问",
    }
    return labels[mode]


def restriction_label(restriction: PermissionRestriction) -> str:
    labels: dict[PermissionRestriction, str] = {
        "normal": "无额外限制",
        "read-only": "拒绝写操作与命令执行",
        "plan": "只读：放行只读工具、只读命令与 plan.md",
    }
    return labels[restriction]


def mode_display(mode: PermissionMode, restriction: PermissionRestriction) -> str:
    """状态栏与命令输出使用的组合名。限制不是 ``normal`` 时一并显示。"""
    if restriction == "normal":
        return mode
    return f"{mode}（{restriction}）"


def _all_plan_files(paths: tuple[str, ...]) -> bool:
    """目标是不是全部为计划文件（``plan.md`` / ``PLAN.md``）。"""
    return bool(paths) and all(path.rsplit("/", 1)[-1] in PLAN_FILE_NAMES for path in paths)


__all__ = [
    "PLAN_EXTRA_TOOLS",
    "mode_block_reason",
    "mode_default",
    "mode_display",
    "mode_label",
    "restriction_label",
]
