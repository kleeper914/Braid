"""SDK 的数据类型：会话摘要与一次运行的结果。

只有两类东西值得建 dataclass：调用方会反复读的字段（会话的 id、标题、消息数）与
会被当成返回值传播的结构（运行结果）。事件体保持 dict，理由见 :mod:`.events`。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

__all__ = ["RunResult", "Session"]


@dataclass(slots=True, frozen=True)
class Session:
    """一个会话的摘要。字段与 ``GET /sessions`` 的返回一致。"""

    id: str
    name: str | None
    cwd: str
    created_at: str
    updated_at: str
    message_count: int
    parent_session: str | None
    live: bool
    path: str | None
    #: 原始 wire，包含服务端将来新增的字段。
    raw: dict[str, Any] = field(default_factory=dict[str, Any])

    @classmethod
    def from_wire(cls, payload: dict[str, Any]) -> Session:
        """wire → 对象。缺字段时用空值，不因为服务端多一个字段就失败。"""
        return cls(
            id=str(payload.get("id", "")),
            name=payload.get("name") if isinstance(payload.get("name"), str) else None,
            cwd=str(payload.get("cwd", "")),
            created_at=str(payload.get("createdAt", "")),
            updated_at=str(payload.get("updatedAt", "")),
            message_count=int(payload.get("messageCount", 0) or 0),
            parent_session=(
                payload.get("parentSession")
                if isinstance(payload.get("parentSession"), str)
                else None
            ),
            live=bool(payload.get("live", False)),
            path=payload.get("path") if isinstance(payload.get("path"), str) else None,
            raw=payload,
        )


@dataclass(slots=True, frozen=True)
class RunResult:
    """``run()`` 的结果：最后一条助手消息与整段转录。"""

    #: 最后一条助手消息里的文本。没有助手消息时是空串。
    text: str
    #: 运行结束后的完整转录（wire 形状）。
    messages: list[dict[str, Any]]
    #: 服务端在 ``agent_settled`` 里报告的中止标记。
    aborted: bool = False
    #: 是否真的读到了 ``agent_settled``。连接提前断掉时是 ``False``。
    settled: bool = False
