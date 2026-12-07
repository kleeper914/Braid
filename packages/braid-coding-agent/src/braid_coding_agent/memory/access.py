"""记忆范围授权：主会话与子代理共用的一条判定。"""

from __future__ import annotations

from braid_coding_agent.memory.model import MemoryAccess, MemoryScope

__all__ = ["resolve_memory_access"]


def resolve_memory_access(
    *,
    requested: MemoryScope | None,
    parent: MemoryAccess | None,
) -> MemoryAccess | None:
    """计算一次会话最终可用的记忆范围。

    ``requested = None`` 表示主会话，拥有三个范围的读写能力。子代理只拿定义里
    明确写出的一个范围；它还必须落在父会话已有的范围内，并且只读。父会话没有
    装配记忆时，子代理也拿不到任何范围。
    """

    if requested is None:
        return MemoryAccess(scopes=("user", "project", "session"), writable=True)
    if requested == "none":
        return None
    parent_scopes = parent.scopes if parent is not None else ()
    if requested not in parent_scopes:
        return None
    return MemoryAccess(scopes=(requested,), writable=False)
