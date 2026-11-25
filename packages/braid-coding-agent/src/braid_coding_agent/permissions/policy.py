"""运行模式的策略表。

模式负责"这次运行允许哪一类动作"，并决定没有规则命中时的兜底。它不负责改写
用户显式写下的规则：``full`` 只把兜底的 ``ask`` 变成 ``allow``，显式 ``ask``
仍然询问；``accept-edits`` 只放宽写工具的兜底。

``read-only`` 与 ``plan`` 是两种硬边界，判定顺序是"先看模式、再看规则"：模式说不允许，
用户点批准也执行不了。两者的差别只有一条——``plan`` 额外放行计划工具（``update_plan``、
``submit_plan``、``question``）、把技能正文读进上下文、派生子代理，以及**经过结构判定
确认只读**的命令；``read-only`` 拒绝一切命令执行。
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
    PermissionRequest,
)
from braid_coding_agent.permissions.readonly import read_only_command_problem

#: ``plan`` 模式在只读工具之外额外放行的工具。
#:
#: - ``skill``：只把技能正文读进上下文，不碰工作区；
#: - ``task``：派生子代理做只读探索。子代理继承父会话当前的权限模式（装配层按
#:   ``clamp_permission_mode`` 取更严的那个），所以它拿不到父会话没有的写权限。
PLAN_EXTRA_TOOLS: frozenset[str] = frozenset({"submit_plan", "skill", "task"})


def mode_block_reason(mode: PermissionMode, request: PermissionRequest) -> str | None:
    """模式级硬限制。返回拒绝理由；``None`` 表示这个模式不拦它。

    只对 ``read-only`` 与 ``plan`` 生效：另外两个模式的边界由规则表给出。
    """
    if mode not in ("read-only", "plan"):
        return None
    name = request.tool_name
    if name in READ_ONLY_TOOLS or name in NETWORK_TOOLS:
        return None
    if mode == "plan":
        if name in PLAN_TOOLS or name in PLAN_EXTRA_TOOLS:
            return None
        if name in WRITE_TOOLS and _all_plan_files(request.paths):
            return None
        if name == "bash":
            problem = read_only_command_problem(request)
            if problem is None:
                return None
            return f"plan 模式只允许只读命令（{problem}）"
    return f"{mode} 模式拒绝调用 {name}，只放行只读操作"


def _all_plan_files(paths: tuple[str, ...]) -> bool:
    """目标是不是全部为计划文件（``plan.md`` / ``PLAN.md``）。"""
    return bool(paths) and all(path.rsplit("/", 1)[-1] in PLAN_FILE_NAMES for path in paths)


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
        "plan": "只读：放行只读工具与只读命令，允许计划工具与 plan.md",
        "accept-edits": "文件修改的兜底询问放行，命令与网络按规则",
        "full": "兜底询问放行；显式 ask 规则仍然询问",
    }
    return labels[mode]


__all__ = [
    "PLAN_EXTRA_TOOLS",
    "mode_block_reason",
    "mode_default",
    "mode_label",
]
