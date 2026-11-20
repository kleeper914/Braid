"""审计：权限决策的独立记录。

权限引擎只负责判定，这里只负责留痕；两者通过 :func:`permission_audit` 的显式调用连接。
记录内容回答四个问题：哪条规则命中、动了哪些路径、谁在哪个范围批准、为什么拒绝。
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from typing import ClassVar, Literal

from braid_ai.types import JsonValue
from braid_coding_agent.observability.redaction import Redactor
from braid_coding_agent.permissions.engine import (
    ApprovalScope,
    PermissionAction,
    PermissionDecision,
    PermissionRequest,
)

type AuditKind = Literal["permission_decision"]


@dataclass(frozen=True, slots=True)
class AuditRecord:
    """一条审计记录。字段是扁平的，方便直接写成 JSONL。"""

    kind: AuditKind
    session_id: str
    run_id: str
    tool_name: str
    tool_call_id: str
    action: PermissionAction
    rule: str
    reason: str
    paths: tuple[str, ...] = ()
    command: str | None = None
    host: str | None = None
    scope: ApprovalScope | None = None
    approver: str = "policy"
    timestamp_ms: int = 0
    type: ClassVar[str] = "permission_decision"

    def to_wire(self) -> dict[str, JsonValue]:
        payload: dict[str, JsonValue] = {
            "type": "permission_decision",
            "sessionId": self.session_id,
            "runId": self.run_id,
            "toolName": self.tool_name,
            "toolCallId": self.tool_call_id,
            "action": self.action,
            "rule": self.rule,
            "reason": self.reason,
            "paths": list(self.paths),
            "approver": self.approver,
            "timestampMs": self.timestamp_ms,
        }
        if self.command is not None:
            payload["command"] = self.command
        if self.host is not None:
            payload["host"] = self.host
        if self.scope is not None:
            payload["scope"] = self.scope
        return payload


def permission_audit(
    decision: PermissionDecision,
    request: PermissionRequest,
    *,
    session_id: str,
    run_id: str,
    scope: ApprovalScope | None = None,
    approver: str | None = None,
    timestamp_ms: int = 0,
    redactor: Redactor | None = None,
) -> AuditRecord:
    """从判定与请求里抽出最小充分信息，不把完整工具参数写进审计。"""
    filter_ = redactor if redactor is not None else Redactor()
    resolved_scope = scope if scope is not None else decision.scope
    if approver is not None:
        source = approver
    elif decision.rule.startswith("approval:") or decision.rule.startswith("session:"):
        source = "user"
    else:
        source = "policy"
    return AuditRecord(
        kind="permission_decision",
        session_id=session_id,
        run_id=run_id,
        tool_name=decision.tool_name,
        tool_call_id=decision.tool_call_id,
        action=decision.action,
        rule=filter_.redact_text(decision.rule),
        reason=filter_.redact_text(decision.reason),
        paths=tuple(str(filter_.redact_text(path)) for path in request.paths),
        command=filter_.redact_text(request.command) if request.command is not None else None,
        host=request.host,
        scope=resolved_scope,
        approver=source,
        timestamp_ms=timestamp_ms,
    )


class AuditLog:
    """有界的审计环形缓冲。``/status`` 从这里读最近错误，不读会话文件。"""

    def __init__(self, max_records: int = 200) -> None:
        self._records: deque[AuditRecord] = deque(maxlen=max_records)

    @property
    def records(self) -> tuple[AuditRecord, ...]:
        return tuple(self._records)

    def append(self, record: AuditRecord) -> None:
        self._records.append(record)

    def recent_errors(self, limit: int = 20) -> tuple[AuditRecord, ...]:
        denied = [record for record in self._records if record.action == "deny"]
        return tuple(denied[-limit:])

    def clear(self) -> None:
        self._records.clear()
