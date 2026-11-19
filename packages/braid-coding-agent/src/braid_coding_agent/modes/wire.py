"""检查点、撤销、diff 与 MCP 状态的 wire 形状。

RPC 与 HTTP 两个通道描述的是同一个会话，客户端不该因为换了入口就换一套字段名。
这些转换放在这里而不是某一侧的模块里：两侧都 import 它，谁也不会成为另一方的
"私有实现"。
"""

from __future__ import annotations

from typing import Any

from braid_coding_agent.checkpoint import CheckpointStore, SessionDiff, UndoResult
from braid_coding_agent.mcp import McpServerStatus

__all__ = ["checkpoint_wire", "diff_wire", "mcp_status_wire", "undo_wire"]


def mcp_status_wire(status: McpServerStatus) -> dict[str, Any]:
    """一个 MCP 服务器的状态 → wire。

    ``tools`` 是注册名（``mcp__<server>__<tool>``），与模型看到的声明一致；
    ``error`` 只在有错时出现，客户端不必区分 ``null`` 与缺字段。
    """
    record: dict[str, Any] = {
        "name": status.name,
        "transport": status.transport,
        "state": status.state,
        "toolCount": status.tool_count,
        "tools": list(status.tools),
    }
    if status.error is not None:
        record["error"] = status.error
    return record


def undo_wire(result: UndoResult) -> dict[str, Any]:
    """撤销/重做的结果 → wire。

    ``applied=false`` 是正常结果（栈空、回合没有结束状态），不是错误：客户端据
    ``message`` 决定提示什么，协议层不需要再造一个错误码。
    """
    record: dict[str, Any] = {
        "applied": result.applied,
        "message": result.message,
        "files": [{"path": change.path, "status": change.status} for change in result.changes],
        "undoDepth": result.undo_depth,
        "redoDepth": result.redo_depth,
    }
    if result.turn is not None:
        record["turn"] = {"id": result.turn.id, "sequence": result.turn.sequence}
    return record


def diff_wire(diff: SessionDiff) -> dict[str, Any]:
    """会话 diff → wire。``files`` 给列表视图，``patch`` 给完整文本。"""
    return {
        "patch": diff.patch,
        "truncated": diff.truncated,
        "baseline": diff.baseline_tree,
        "files": [
            {
                "path": change.path,
                "status": change.status,
                "before": change.before,
                "after": change.after,
            }
            for change in diff.changes
        ],
    }


def checkpoint_wire(store: CheckpointStore) -> dict[str, Any]:
    """检查点栈状态 → wire。"""
    snapshot = store.status()
    return {
        "enabled": snapshot.enabled,
        "turns": snapshot.turns,
        "undoable": snapshot.undoable,
        "redoable": snapshot.redoable,
        "broken": snapshot.broken,
    }
