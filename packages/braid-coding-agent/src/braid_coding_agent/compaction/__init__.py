"""上下文压缩。

对外暴露三个使用入口，对应三种触发方式：

- **阈值触发**：:class:`~braid_coding_agent.session.AgentSession` 传入
  ``compaction_settings`` 后，每次请求前与每次 run 结束后检查
  ``tokens > window - reserve``，越线自动压缩（``reason="threshold"``）；
- **溢出恢复**：请求撞上上下文上限（显式报错 / 静默溢出 / 截断式 length）时，
  恢复路径自动执行一次"压缩后重试"（``reason="overflow"``）；
- **手动触发**：``AgentSession.compact(custom_instructions)``（``/compact``，
  ``reason="manual"``）。

模块分层：

- :mod:`.tokens` —— 体积估算与触发判断；
- :mod:`.utils` —— 文件操作跟踪、会话序列化、摘要系统提示词；
- :mod:`.prepare` —— 切点查找与 ``CompactionPreparation``；
- :mod:`.summarize` —— 摘要请求、失败判定、:func:`compact` 主流程。

压缩的落地（追加 :class:`~braid_coding_agent.session.CompactionEntry`、重建上下文、
发事件）在 :mod:`braid_coding_agent.session.agent_session`——本包保持纯函数与
模型调用，不持有会话对象。
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from braid_coding_agent.compaction.prepare import (
        DEFAULT_COMPACTION_SETTINGS,
        CompactionPreparation,
        CompactionSettings,
        CutPointResult,
        estimate_projected_context_tokens,
        extract_file_operations,
        find_cut_point,
        find_turn_start_index,
        prepare_compaction,
    )
    from braid_coding_agent.compaction.summarize import (
        SUMMARIZATION_PROMPT,
        TURN_PREFIX_SUMMARIZATION_PROMPT,
        UPDATE_SUMMARIZATION_PROMPT,
        CompactionResult,
        SummarizationError,
        SummaryWithUsage,
        compact,
        complete_summarization,
        generate_summary,
        generate_summary_with_usage,
        get_summarization_failure,
    )
    from braid_coding_agent.compaction.tokens import (
        ContextUsageEstimate,
        calculate_context_tokens,
        estimate_context_tokens,
        estimate_tokens,
        should_compact,
    )
    from braid_coding_agent.compaction.tool_results import (
        DEFAULT_TOOL_RESULT_CLEANUP,
        CleanupTarget,
        ToolResultCleanupPlan,
        ToolResultCleanupSettings,
        plan_tool_result_cleanup,
    )
    from braid_coding_agent.compaction.utils import (
        SUMMARIZATION_SYSTEM_PROMPT,
        TOOL_RESULT_MAX_CHARS,
        FileOperations,
        compute_file_lists,
        create_file_ops,
        extract_file_ops_from_message,
        format_file_operations,
        serialize_conversation,
        truncate_for_summary,
    )

_LAZY_EXPORTS: dict[str, str] = {
    "DEFAULT_COMPACTION_SETTINGS": "braid_coding_agent.compaction.prepare",
    "CompactionPreparation": "braid_coding_agent.compaction.prepare",
    "CompactionSettings": "braid_coding_agent.compaction.prepare",
    "CutPointResult": "braid_coding_agent.compaction.prepare",
    "estimate_projected_context_tokens": "braid_coding_agent.compaction.prepare",
    "extract_file_operations": "braid_coding_agent.compaction.prepare",
    "find_cut_point": "braid_coding_agent.compaction.prepare",
    "find_turn_start_index": "braid_coding_agent.compaction.prepare",
    "prepare_compaction": "braid_coding_agent.compaction.prepare",
    "SUMMARIZATION_PROMPT": "braid_coding_agent.compaction.summarize",
    "TURN_PREFIX_SUMMARIZATION_PROMPT": "braid_coding_agent.compaction.summarize",
    "UPDATE_SUMMARIZATION_PROMPT": "braid_coding_agent.compaction.summarize",
    "CompactionResult": "braid_coding_agent.compaction.summarize",
    "SummarizationError": "braid_coding_agent.compaction.summarize",
    "SummaryWithUsage": "braid_coding_agent.compaction.summarize",
    "compact": "braid_coding_agent.compaction.summarize",
    "complete_summarization": "braid_coding_agent.compaction.summarize",
    "generate_summary": "braid_coding_agent.compaction.summarize",
    "generate_summary_with_usage": "braid_coding_agent.compaction.summarize",
    "get_summarization_failure": "braid_coding_agent.compaction.summarize",
    "ContextUsageEstimate": "braid_coding_agent.compaction.tokens",
    "calculate_context_tokens": "braid_coding_agent.compaction.tokens",
    "estimate_context_tokens": "braid_coding_agent.compaction.tokens",
    "estimate_tokens": "braid_coding_agent.compaction.tokens",
    "should_compact": "braid_coding_agent.compaction.tokens",
    "DEFAULT_TOOL_RESULT_CLEANUP": "braid_coding_agent.compaction.tool_results",
    "CleanupTarget": "braid_coding_agent.compaction.tool_results",
    "ToolResultCleanupPlan": "braid_coding_agent.compaction.tool_results",
    "ToolResultCleanupSettings": "braid_coding_agent.compaction.tool_results",
    "plan_tool_result_cleanup": "braid_coding_agent.compaction.tool_results",
    "SUMMARIZATION_SYSTEM_PROMPT": "braid_coding_agent.compaction.utils",
    "TOOL_RESULT_MAX_CHARS": "braid_coding_agent.compaction.utils",
    "FileOperations": "braid_coding_agent.compaction.utils",
    "compute_file_lists": "braid_coding_agent.compaction.utils",
    "create_file_ops": "braid_coding_agent.compaction.utils",
    "extract_file_ops_from_message": "braid_coding_agent.compaction.utils",
    "format_file_operations": "braid_coding_agent.compaction.utils",
    "serialize_conversation": "braid_coding_agent.compaction.utils",
    "truncate_for_summary": "braid_coding_agent.compaction.utils",
}


def __getattr__(name: str) -> object:
    """按需导入导出名。配置层只取 ``CompactionSettings``。"""
    module_name = _LAZY_EXPORTS.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(importlib.import_module(module_name), name)
    globals()[name] = value
    return value


__all__ = [
    "DEFAULT_COMPACTION_SETTINGS",
    "DEFAULT_TOOL_RESULT_CLEANUP",
    "SUMMARIZATION_PROMPT",
    "SUMMARIZATION_SYSTEM_PROMPT",
    "TOOL_RESULT_MAX_CHARS",
    "TURN_PREFIX_SUMMARIZATION_PROMPT",
    "UPDATE_SUMMARIZATION_PROMPT",
    "CleanupTarget",
    "CompactionPreparation",
    "CompactionResult",
    "CompactionSettings",
    "ContextUsageEstimate",
    "CutPointResult",
    "FileOperations",
    "SummarizationError",
    "SummaryWithUsage",
    "ToolResultCleanupPlan",
    "ToolResultCleanupSettings",
    "calculate_context_tokens",
    "compact",
    "complete_summarization",
    "compute_file_lists",
    "create_file_ops",
    "estimate_context_tokens",
    "estimate_projected_context_tokens",
    "estimate_tokens",
    "extract_file_operations",
    "extract_file_ops_from_message",
    "find_cut_point",
    "find_turn_start_index",
    "format_file_operations",
    "generate_summary",
    "generate_summary_with_usage",
    "get_summarization_failure",
    "plan_tool_result_cleanup",
    "prepare_compaction",
    "serialize_conversation",
    "should_compact",
    "truncate_for_summary",
]
