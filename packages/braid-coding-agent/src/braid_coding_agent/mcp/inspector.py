"""MCP 调用记录：``/mcp history`` 与 TUI 面板读取的有界历史。

记录只保存参数与结果的摘要。完整结果可能很大，也可能含外部服务返回的敏感内容；
排查"为什么这次调用超时"不需要把它们整份复制进内存。
"""

from __future__ import annotations

import json
from collections import deque
from dataclasses import dataclass
from datetime import datetime

from braid_ai.types import JsonValue

#: 摘要长度上限。
ARGUMENT_SUMMARY_CHARS = 500
RESULT_SUMMARY_CHARS = 300


@dataclass(slots=True, frozen=True)
class CallRecord:
    """一次工具调用。``duration_ms`` 从参数校验之后开始计时。"""

    server: str
    tool: str
    arguments: str
    result: str
    duration_ms: float
    is_error: bool
    at: str


class CallInspector:
    """进程级的有界调用历史。"""

    def __init__(self, limit: int = 50) -> None:
        self._records: deque[CallRecord] = deque(maxlen=limit)

    def record(
        self,
        *,
        server: str,
        tool: str,
        arguments: JsonValue,
        result: str,
        duration_ms: float,
        is_error: bool,
    ) -> None:
        self._records.append(
            CallRecord(
                server=server,
                tool=tool,
                arguments=_summarize(arguments, ARGUMENT_SUMMARY_CHARS),
                result=_summarize_text(result, RESULT_SUMMARY_CHARS),
                duration_ms=duration_ms,
                is_error=is_error,
                at=datetime.now().astimezone().isoformat(timespec="seconds"),
            )
        )

    def recent(self, limit: int | None = None) -> list[CallRecord]:
        records = list(self._records)
        if limit is not None:
            records = records[-limit:]
        return records

    def clear(self) -> None:
        self._records.clear()


def _summarize(value: JsonValue, limit: int) -> str:
    try:
        text = json.dumps(value, ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError):
        text = str(value)
    return _summarize_text(text, limit)


def _summarize_text(text: str, limit: int) -> str:
    collapsed = " ".join(text.split())
    return collapsed if len(collapsed) <= limit else collapsed[:limit] + "…"


__all__: list[str] = ["CallInspector", "CallRecord"]
