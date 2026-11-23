"""运行模式的策略表。

模式负责"这次运行允许哪一类动作"，并决定没有规则命中时的兜底。它不负责改写
用户显式写下的规则：``full`` 只把兜底的 ``ask`` 变成 ``allow``，显式 ``ask``
仍然询问；``accept-edits`` 只放宽写工具的兜底。
"""

from __future__ import annotations

from braid_coding_agent.permissions.model import (
    NETWORK_TOOLS,
    PLAN_FILE_NAMES,
    PLAN_TOOLS,
    READ_ONLY_TOOLS,
    WRITE_TOOLS,
    PermissionAction,
    PermissionMode,
)


def mode_allows_tool(mode: PermissionMode, tool_name: str, paths: tuple[str, ...]) -> bool:
    """模式级硬限制。``read-only`` 与 ``plan`` 之外一律放行。"""
    if tool_name in READ_ONLY_TOOLS or tool_name in NETWORK_TOOLS:
        return True
    if mode == "plan" and tool_name in PLAN_TOOLS:
        return True
    if mode == "plan" and tool_name in WRITE_TOOLS:
        return bool(paths) and all(path.rsplit("/", 1)[-1] in PLAN_FILE_NAMES for path in paths)
    return False


def mode_default(
    mode: PermissionMode, tool_name: str, default: PermissionAction
) -> PermissionAction:
    """没有规则命中时的兜底动作。

    ``read-only`` 与 ``plan`` 已经用模式级限制挡住越界工具，放行的只读工具不该因为
    ``default = "ask"`` 再问一次。网络工具例外：它们不写工作区，但会把数据发出去，
    仍然按 ``default`` 与域名规则判定。
    """
    if mode in ("read-only", "plan"):
        if tool_name in NETWORK_TOOLS:
            return default
        return "allow"
    if mode == "accept-edits" and tool_name in WRITE_TOOLS:
        return "allow" if default == "ask" else default
    if mode == "full":
        return "allow" if default == "ask" else default
    return default


def mode_label(mode: PermissionMode) -> str:
    """一行说明，供 ``/permission mode`` 列出。"""
    labels: dict[PermissionMode, str] = {
        "read-only": "拒绝全部写操作与命令执行",
        "plan": "只读，允许计划工具与 plan.md",
        "accept-edits": "文件修改的兜底询问放行，命令与网络按规则",
        "full": "兜底询问放行；显式 ask 规则仍然询问",
    }
    return labels[mode]


__all__ = ["mode_allows_tool", "mode_default", "mode_label"]
