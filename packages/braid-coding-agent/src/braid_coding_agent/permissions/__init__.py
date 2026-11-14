"""工具执行前的权限判定与运行模式。

:mod:`braid_coding_agent.permissions.engine` 是判定接口，S37 的沙箱、S39 的
plan 工具与 S40 的子代理都从这里取结论，不各自再读一遍规则文件。
"""

from braid_coding_agent.permissions.engine import (
    APPROVAL_SCOPES,
    BUILTIN_BASH_RULES,
    BUILTIN_PATH_RULES,
    DEFAULT_APPROVAL_TIMEOUT_SECONDS,
    PERMISSION_ACTIONS,
    PERMISSION_MODES,
    PLAN_FILE_NAMES,
    PLAN_TOOLS,
    READ_ONLY_TOOLS,
    SHELL_TOOLS,
    WRITE_TOOLS,
    ApprovalAnswer,
    ApprovalHandler,
    PermissionAction,
    PermissionDecision,
    PermissionEngine,
    PermissionMode,
    PermissionPrompt,
    PermissionRequest,
    PermissionSettings,
    build_request,
    evaluate_rules,
)

__all__ = [
    "APPROVAL_SCOPES",
    "BUILTIN_BASH_RULES",
    "BUILTIN_PATH_RULES",
    "DEFAULT_APPROVAL_TIMEOUT_SECONDS",
    "PERMISSION_ACTIONS",
    "PERMISSION_MODES",
    "PLAN_FILE_NAMES",
    "PLAN_TOOLS",
    "READ_ONLY_TOOLS",
    "SHELL_TOOLS",
    "WRITE_TOOLS",
    "ApprovalAnswer",
    "ApprovalHandler",
    "PermissionAction",
    "PermissionDecision",
    "PermissionEngine",
    "PermissionMode",
    "PermissionPrompt",
    "PermissionRequest",
    "PermissionSettings",
    "build_request",
    "evaluate_rules",
]
