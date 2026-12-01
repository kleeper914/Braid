"""会话树与持久化、会话编排。条目与 wire 映射在 :mod:`.entries`，
上下文投影在 :mod:`.projection`，管理器在 :mod:`.manager`，编排对象在
:mod:`.agent_session`。对外只暴露稳定面：条目类型、SessionManager、投影类型、
AgentSession 与它的事件。

``agent_session`` 与 ``context_breakdown`` 通过模块级 ``__getattr__``（PEP 562）
惰性加载：两者都依赖 :mod:`braid_coding_agent.compaction`，而压缩的准备模块又
依赖本包的投影模块，两侧的模块级引用会在"先导入 compaction"时形成包初始化
循环。除它们之外的子模块都没有这个问题，保持急切导入（导入即完整可用）。
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from braid_coding_agent.session.entries import (
    CURRENT_SESSION_VERSION,
    BranchSummaryEntry,
    BranchSummaryMessage,
    CompactionEntry,
    CompactionSummaryMessage,
    ContextEditEntry,
    ContextReplacement,
    CustomEntry,
    CustomMessage,
    CustomMessageEntry,
    FileEntry,
    LabelEntry,
    ModelChangeEntry,
    ProjectedMessage,
    SessionEntry,
    SessionFormatError,
    SessionHeader,
    SessionInfoEntry,
    SessionMessageEntry,
    StorableMessage,
    ThinkingLevelChangeEntry,
    UnknownEntry,
    UsageEntry,
    agent_message_from_wire,
    agent_message_to_wire,
    entry_from_wire,
    entry_to_wire,
    iso_from_ms,
    ms_from_iso,
    session_entry_to_context_messages,
)
from braid_coding_agent.session.lock import SessionFileLock, SessionLockedError
from braid_coding_agent.session.manager import (
    SessionManager,
    SessionTreeNode,
    assert_valid_session_id,
    default_session_dir,
    load_entries_from_file,
    migrate_session_entries,
)
from braid_coding_agent.session.plan import (
    PLAN_CUSTOM_TYPE,
    PLAN_STEP_STATUSES,
    PlanState,
    PlanStep,
    PlanStepStatus,
    PlanStore,
    plan_from_data,
    plan_to_wire,
)
from braid_coding_agent.session.projection import (
    ModelRef,
    ProjectedSessionEntry,
    SessionContext,
    SessionProjection,
    build_context_entries,
    build_session_context,
    build_session_projection,
)
from braid_coding_agent.session.status import (
    CONTEXT_WARNING_RATIO,
    ContextStatus,
    SessionTotals,
    context_wire,
    cost_wire,
    plan_wire,
    status_wire_parts,
    tools_wire,
    usage_wire,
)

if TYPE_CHECKING:
    from braid_coding_agent.session.agent_session import (
        AgentEndWithRetryEvent,
        AgentSession,
        AgentSettledEvent,
        AutoRetryEndEvent,
        AutoRetryStartEvent,
        CompactionCancelledByExtension,
        CompactionEndEvent,
        CompactionReason,
        CompactionStartEvent,
        CompletionEvidenceEvent,
        ContextWarningEvent,
        ExtensionErrorEvent,
        ModelChangedEvent,
        OverflowRecoveryHook,
        OverflowRecoveryRequest,
        PlanModeEvent,
        PlanUpdateEvent,
        PromptBuilder,
        QueuedDisposition,
        QueueUpdateEvent,
        SessionEvent,
        SessionListener,
        SessionRecorder,
        SessionUsage,
        SummarizationRetryAttemptStartEvent,
        SummarizationRetryFinishedEvent,
        SummarizationRetryScheduledEvent,
        ThinkingLevelChangedEvent,
        ToolResultCleanupEvent,
    )
    from braid_coding_agent.session.context_breakdown import (
        ContextBreakdown,
        ContextPart,
        build_context_breakdown,
    )
    from braid_coding_agent.session.plan_mode import (
        PLAN_MODE_CUSTOM_TYPE,
        PlanMode,
        PlanModeState,
    )

#: 惰性名字 → 所在模块。首次访问时才导入对应子模块。
_LAZY: dict[str, str] = {
    name: "braid_coding_agent.session.agent_session"
    for name in (
        "AgentEndWithRetryEvent",
        "AgentSession",
        "AgentSettledEvent",
        "AutoRetryEndEvent",
        "AutoRetryStartEvent",
        "CompactionCancelledByExtension",
        "CompactionEndEvent",
        "CompactionReason",
        "CompactionStartEvent",
        "CompletionEvidenceEvent",
        "ContextWarningEvent",
        "ExtensionErrorEvent",
        "ModelChangedEvent",
        "OverflowRecoveryHook",
        "OverflowRecoveryRequest",
        "PlanModeEvent",
        "PlanUpdateEvent",
        "PromptBuilder",
        "QueuedDisposition",
        "QueueUpdateEvent",
        "SessionEvent",
        "SessionListener",
        "SessionRecorder",
        "SessionUsage",
        "SummarizationRetryAttemptStartEvent",
        "SummarizationRetryFinishedEvent",
        "SummarizationRetryScheduledEvent",
        "ThinkingLevelChangedEvent",
        "ToolResultCleanupEvent",
    )
}
_LAZY.update(
    {
        name: "braid_coding_agent.session.context_breakdown"
        for name in (
            "ContextBreakdown",
            "ContextPart",
            "build_context_breakdown",
        )
    }
)
_LAZY.update(
    {
        name: "braid_coding_agent.session.plan_mode"
        for name in ("PLAN_MODE_CUSTOM_TYPE", "PlanMode", "PlanModeState")
    }
)


def __getattr__(name: str) -> object:
    module = _LAZY.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    import importlib

    value = getattr(importlib.import_module(module), name)
    globals()[name] = value  # 缓存：后续访问直接命中模块属性。
    return value


__all__ = [
    "CONTEXT_WARNING_RATIO",
    "CURRENT_SESSION_VERSION",
    "PLAN_CUSTOM_TYPE",
    "PLAN_MODE_CUSTOM_TYPE",
    "PLAN_STEP_STATUSES",
    "AgentEndWithRetryEvent",
    "AgentSession",
    "AgentSettledEvent",
    "AutoRetryEndEvent",
    "AutoRetryStartEvent",
    "BranchSummaryEntry",
    "BranchSummaryMessage",
    "CompactionCancelledByExtension",
    "CompactionEndEvent",
    "CompactionEntry",
    "CompactionReason",
    "CompactionStartEvent",
    "CompactionSummaryMessage",
    "CompletionEvidenceEvent",
    "ContextBreakdown",
    "ContextEditEntry",
    "ContextPart",
    "ContextReplacement",
    "ContextStatus",
    "ContextWarningEvent",
    "CustomEntry",
    "CustomMessage",
    "CustomMessageEntry",
    "ExtensionErrorEvent",
    "FileEntry",
    "LabelEntry",
    "ModelChangeEntry",
    "ModelChangedEvent",
    "ModelRef",
    "OverflowRecoveryHook",
    "OverflowRecoveryRequest",
    "PlanMode",
    "PlanModeEvent",
    "PlanModeState",
    "PlanState",
    "PlanStep",
    "PlanStepStatus",
    "PlanStore",
    "PlanUpdateEvent",
    "ProjectedMessage",
    "ProjectedSessionEntry",
    "PromptBuilder",
    "QueueUpdateEvent",
    "QueuedDisposition",
    "SessionContext",
    "SessionEntry",
    "SessionEvent",
    "SessionFileLock",
    "SessionFormatError",
    "SessionHeader",
    "SessionInfoEntry",
    "SessionListener",
    "SessionLockedError",
    "SessionManager",
    "SessionMessageEntry",
    "SessionProjection",
    "SessionRecorder",
    "SessionTotals",
    "SessionTreeNode",
    "SessionUsage",
    "StorableMessage",
    "SummarizationRetryAttemptStartEvent",
    "SummarizationRetryFinishedEvent",
    "SummarizationRetryScheduledEvent",
    "ThinkingLevelChangeEntry",
    "ThinkingLevelChangedEvent",
    "ToolResultCleanupEvent",
    "UnknownEntry",
    "UsageEntry",
    "agent_message_from_wire",
    "agent_message_to_wire",
    "assert_valid_session_id",
    "build_context_breakdown",
    "build_context_entries",
    "build_session_context",
    "build_session_projection",
    "context_wire",
    "cost_wire",
    "default_session_dir",
    "entry_from_wire",
    "entry_to_wire",
    "iso_from_ms",
    "load_entries_from_file",
    "migrate_session_entries",
    "ms_from_iso",
    "plan_from_data",
    "plan_to_wire",
    "plan_wire",
    "session_entry_to_context_messages",
    "status_wire_parts",
    "tools_wire",
    "usage_wire",
]
