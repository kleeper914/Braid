"""观测收集器：把会话事件、权限判定与使用量汇到一处。

生命周期刻意显式：装配时构造，``prompt()`` 开始时 ``begin_run``，``agent_settled``
之后 ``finish_run``。显式边界让"一次 run"与用户的一次输入对齐，也与 trace id 对齐；
事件本身没有 run_id 字段，靠边界注入比在每个事件上补 id 简单。

收集器是只读的：它订阅会话事件、接收权限审计回调，不参与决策，也不改发往模型的消息。
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING

from braid_ai.types import JsonValue, Usage
from braid_ai.utils.clock import Clock
from braid_coding_agent.observability.audit import AuditLog, AuditRecord, permission_audit
from braid_coding_agent.observability.exporter import NoopSpanExporter, SpanExporter
from braid_coding_agent.observability.logging_setup import ObservabilityLogger
from braid_coding_agent.observability.redaction import Redactor
from braid_coding_agent.observability.settings import ObservabilitySettings
from braid_coding_agent.observability.spans import SpanTree, SpanTreeBuilder, usage_to_wire

if TYPE_CHECKING:
    from braid_coding_agent.permissions.engine import (
        ApprovalScope,
        PermissionDecision,
        PermissionRequest,
    )
    from braid_coding_agent.session.manager import SessionManager
    from braid_coding_agent.session.status import SessionTotals


@dataclass(frozen=True, slots=True)
class ObservabilityStatus:
    """``/status`` 展示的当前运行快照。"""

    trace_id: str | None = None
    run_id: str | None = None
    session_id: str | None = None
    span_count: int = 0
    recent_error_count: int = 0

    def to_wire(self) -> dict[str, JsonValue]:
        return {
            "traceId": self.trace_id,
            "runId": self.run_id,
            "sessionId": self.session_id,
            "spanCount": self.span_count,
            "recentErrorCount": self.recent_error_count,
        }


@dataclass(slots=True)
class _Source:
    """给日志器提供时间戳的默认源。"""

    timestamp_ms: int = 0


class ObservabilityCollector:
    """一次进程一份；每次 run 重置内部的 span 树与用量账本。"""

    def __init__(
        self,
        *,
        settings: ObservabilitySettings,
        clock: Clock,
        redactor: Redactor | None = None,
        exporter: SpanExporter | None = None,
        session: SessionManager | None = None,
    ) -> None:
        self._settings = settings
        self._clock = clock
        self._redactor = redactor if redactor is not None else Redactor()
        self._exporter = exporter if exporter is not None else NoopSpanExporter()
        self._session = session
        self._logger = ObservabilityLogger(settings, redactor=self._redactor)
        self._audit = AuditLog()
        self._status = ObservabilityStatus()
        self._builder: SpanTreeBuilder | None = None
        self._usage = Usage()
        self._session_id = ""
        self._run_id = ""
        self._model = ""
        self._run_audits: list[AuditRecord] = []
        self._last_tree: SpanTree | None = None

    @property
    def audit(self) -> AuditLog:
        return self._audit

    @property
    def exporter(self) -> SpanExporter:
        return self._exporter

    @property
    def logger(self) -> ObservabilityLogger:
        return self._logger

    @property
    def model(self) -> str:
        return self._model

    def logs_text(self) -> str:
        return self._logger.logs_text()

    def usage_summary(self) -> dict[str, JsonValue]:
        """本次 run 的用量汇总。与写进会话文件的数据是同一个来源。"""
        return dict(usage_to_wire(self._usage))

    def status(self) -> ObservabilityStatus:
        return self._status

    # ------------------------------------------------------------------ 运行边界

    def begin_run(self, *, session_id: str, model: str, run_id: str | None = None) -> str:
        """一次用户输入开始时调用。返回的 run_id 会写进日志与会话条目。"""
        self._session_id = session_id
        self._model = model
        self._run_id = run_id or uuid.uuid4().hex[:16]
        self._usage = Usage()
        self._run_audits = []
        self._last_tree = None
        self._status = ObservabilityStatus(
            trace_id=self._builder.trace_id if self._builder is not None else None,
            run_id=self._run_id,
            session_id=session_id,
        )
        self._builder = SpanTreeBuilder(
            session_id=session_id,
            run_id=self._run_id,
            trace_id=self._status.trace_id,
            clock_ms=self._clock.now_ms(),
        )
        self._status = ObservabilityStatus(
            trace_id=self._builder.trace_id,
            run_id=self._run_id,
            session_id=session_id,
        )
        self._log("run_start", "开始一次运行")
        return self._run_id

    def finish_run(
        self, *, totals: SessionTotals | None = None, session: SessionManager | None = None
    ) -> None:
        """一次 run 收尾：封口 span 树、导出、写 usage 到会话文件、打总结日志。"""
        del totals  # 会话累计总量给 UI 用；这里的汇总只覆盖本次 run。
        target = session if session is not None else self._session
        if self._builder is not None:
            tree = self._builder.finish()
            self._last_tree = tree
            if self._settings.enabled:
                self._exporter.export(tree)
            self._status = ObservabilityStatus(
                trace_id=tree.trace_id,
                run_id=self._run_id,
                session_id=self._session_id,
                span_count=len(tree.spans),
                recent_error_count=len(self._audit.recent_errors()),
            )
        summary = self.usage_summary()
        self._log(
            "run_summary",
            "运行结束，汇总用量与费用",
            usage=summary,
            span_count=self._status.span_count,
        )
        if target is not None and self._settings.enabled and target.is_persisted():
            self._persist_run_summary(target, summary)

    def _persist_run_summary(self, session: SessionManager, summary: dict[str, JsonValue]) -> None:
        """把一次运行的汇总写进会话目录的旁路文件，不动会话树。

        会话树的最后一条必须是助手消息（恢复时要知道"聊到哪一句"），把审计条目
        追加到树尾会破坏这条不变量。旁路文件与会话同目录、同 session_id 前缀，
        随会话一起归档、一起清理，又不进模型上下文。
        """
        import json
        from pathlib import Path

        directory = Path(session.get_session_dir()) / "observability"
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{session.get_session_id()}.audit"
        record: dict[str, JsonValue] = {
            "type": "run_summary",
            "sessionId": self._session_id,
            "runId": self._run_id,
            "traceId": self._status.trace_id,
            "model": self._model,
            "usage": summary,
            "spanCount": self._status.span_count,
            "permissionDecisions": [decision.to_wire() for decision in self._run_audits],
        }
        with path.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n")

    # ------------------------------------------------------------------ 事件与审计

    def on_event(self, event: object) -> None:
        """订阅在会话上：所有 ``SessionEvent`` 都先经过这里。"""
        if not self._settings.enabled:
            return
        kind: str = getattr(event, "type", "")
        if self._builder is not None:
            self._builder.on_event(event)
        if kind == "tool_execution_start":
            self._log(
                "tool_call_start",
                "工具开始执行",
                tool_call_id=str(getattr(event, "tool_call_id", "")),
                message=f"调用 {getattr(event, 'tool_name', '')}",
            )
        elif kind == "tool_execution_end":
            duration = getattr(event, "duration_ms", None)
            tool_name = getattr(event, "tool_name", "")
            outcome = "失败" if getattr(event, "is_error", False) else "成功"
            self._log(
                "tool_call_end",
                "工具执行结束",
                tool_call_id=str(getattr(event, "tool_call_id", "")),
                duration_ms=int(duration) if duration is not None else None,
                message=f"{tool_name} {outcome}",
            )
        elif kind == "message_end":
            message = getattr(event, "message", None)
            if getattr(message, "role", None) == "assistant":
                usage: Usage | None = getattr(message, "usage", None)
                if usage is not None:
                    self._accumulate(usage)
                    self._log(
                        "model_usage",
                        "一次模型请求的用量",
                        model=f"{getattr(message, 'provider', '')}/{getattr(message, 'model', '')}",
                        duration_ms=getattr(message, "duration_ms", None),
                        usage=usage_to_wire(usage),
                    )

    def record_permission(
        self,
        decision: PermissionDecision,
        request: PermissionRequest,
        *,
        scope: ApprovalScope | None = None,
        approver: str | None = None,
    ) -> None:
        """权限引擎判定后调用。只记判定与路径，不记完整参数。"""
        if not self._settings.enabled:
            return
        # 审计记录本身也过过滤器：拒绝原因里可能带模型给的路径或命令片段。
        record = permission_audit(
            decision,
            request,
            session_id=self._session_id,
            run_id=self._run_id,
            scope=scope,
            approver=approver,
            timestamp_ms=self._clock.now_ms(),
            redactor=self._redactor,
        )
        redacted_reason = record.reason
        self._audit.append(record)
        self._run_audits.append(record)
        self._log(
            "permission_decision",
            "权限判定",
            tool_call_id=decision.tool_call_id,
            message=redacted_reason,
            rule=decision.rule,
            action=decision.action,
        )

    def shutdown(self) -> None:
        self._exporter.shutdown()

    # ------------------------------------------------------------------ 内部

    def _accumulate(self, usage: Usage) -> None:
        self._usage.input += usage.input
        self._usage.output += usage.output
        self._usage.cache_read += usage.cache_read
        self._usage.cache_write += usage.cache_write
        self._usage.total_tokens += usage.total_tokens or (
            usage.input + usage.output + usage.cache_read + usage.cache_write
        )
        self._usage.cost.input += usage.cost.input
        self._usage.cost.output += usage.cost.output
        self._usage.cost.cache_read += usage.cost.cache_read
        self._usage.cost.cache_write += usage.cost.cache_write
        self._usage.cost.total += usage.cost.total

    def _log(
        self,
        event: str,
        default_message: str,
        *,
        level: str = "INFO",
        **fields: JsonValue | None,
    ) -> None:
        message_value = fields.pop("message", default_message)
        all_fields: dict[str, JsonValue | None] = {
            "session_id": self._session_id,
            "run_id": self._run_id,
            "model": self._model,
        }
        all_fields.update(fields)
        self._logger.emit(
            event,
            _Source(timestamp_ms=self._clock.now_ms()),
            message=str(message_value) if message_value is not None else default_message,
            level=level,
            **all_fields,
        )
