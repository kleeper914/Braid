"""工具执行前的权限判定、运行模式与 ``/permission`` 命令。

:mod:`braid_coding_agent.permissions.engine` 是运行时入口；纯判定在
:mod:`braid_coding_agent.permissions.evaluate`，规则文件与项目信任在
:mod:`braid_coding_agent.permissions.store`。REPL、TUI、RPC 与 HTTP 都从这一层取
结论，不各自再读一遍规则文件。
"""

import importlib
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from braid_coding_agent.permissions.command import (
        PermissionCommand,
        PermissionCommandError,
        PermissionCommandResult,
        execute_permission_command,
        parse_permission_command,
    )
    from braid_coding_agent.permissions.defaults import (
        DEFAULT_ALLOW_RULES,
        DEFAULT_ASK_RULES,
        DEFAULT_DENY_RULES,
        default_rules,
    )
    from braid_coding_agent.permissions.engine import (
        APPROVAL_SCOPES,
        BUILTIN_BASH_RULES,
        BUILTIN_PATH_RULES,
        DEFAULT_APPROVAL_TIMEOUT_SECONDS,
        NETWORK_TOOLS,
        PERMISSION_ACTIONS,
        PERMISSION_MODES,
        PLAN_FILE_NAMES,
        PLAN_TOOLS,
        READ_ONLY_TOOLS,
        RULE_SCOPES,
        RULE_TABLES,
        SHELL_TOOLS,
        WRITE_TOOLS,
        ApprovalAnswer,
        ApprovalHandler,
        ApprovalScope,
        PermissionAction,
        PermissionContext,
        PermissionDecision,
        PermissionEngine,
        PermissionMode,
        PermissionPrompt,
        PermissionRequest,
        PermissionSettings,
        RuleProposal,
        RuleScope,
        RuleSet,
        ScopedRule,
        build_request,
        evaluate_rules,
        proposal_for,
    )
    from braid_coding_agent.permissions.evaluate import compile_ruleset, evaluate
    from braid_coding_agent.permissions.panel import (
        PermissionRulesError,
        PermissionRulesPanel,
        PermissionRulesView,
        RuleRow,
    )
    from braid_coding_agent.permissions.policy import mode_default, mode_label
    from braid_coding_agent.permissions.rules import (
        ParsedRule,
        PermissionRuleError,
        parse_rule,
        rule_text,
    )
    from braid_coding_agent.permissions.store import (
        PERMISSIONS_FILE_NAME,
        PERMISSIONS_VERSION,
        PermissionStore,
        PermissionStoreError,
        RuleFile,
        TrustRecord,
        load_rule_file,
        load_trust,
        save_trust,
        write_rule_file,
    )

_LAZY_ENGINE: tuple[str, ...] = (
    "APPROVAL_SCOPES",
    "BUILTIN_BASH_RULES",
    "BUILTIN_PATH_RULES",
    "DEFAULT_APPROVAL_TIMEOUT_SECONDS",
    "NETWORK_TOOLS",
    "PERMISSION_ACTIONS",
    "PERMISSION_MODES",
    "PLAN_FILE_NAMES",
    "PLAN_TOOLS",
    "READ_ONLY_TOOLS",
    "RULE_SCOPES",
    "RULE_TABLES",
    "SHELL_TOOLS",
    "WRITE_TOOLS",
    "ApprovalAnswer",
    "ApprovalHandler",
    "ApprovalScope",
    "PermissionAction",
    "PermissionContext",
    "PermissionDecision",
    "PermissionEngine",
    "PermissionMode",
    "PermissionPrompt",
    "PermissionRequest",
    "PermissionSettings",
    "RuleProposal",
    "RuleScope",
    "RuleSet",
    "ScopedRule",
    "build_request",
    "evaluate_rules",
    "proposal_for",
)

#: 导出名 → 定义它的模块。命令层与运行时权限引擎在首次使用时才加载。
_LAZY_EXPORTS: dict[str, str] = {
    **{name: "braid_coding_agent.permissions.engine" for name in _LAZY_ENGINE},
    "PermissionCommand": "braid_coding_agent.permissions.command",
    "PermissionCommandError": "braid_coding_agent.permissions.command",
    "PermissionCommandResult": "braid_coding_agent.permissions.command",
    "execute_permission_command": "braid_coding_agent.permissions.command",
    "parse_permission_command": "braid_coding_agent.permissions.command",
    "compile_ruleset": "braid_coding_agent.permissions.evaluate",
    "evaluate": "braid_coding_agent.permissions.evaluate",
    "DEFAULT_ALLOW_RULES": "braid_coding_agent.permissions.defaults",
    "DEFAULT_ASK_RULES": "braid_coding_agent.permissions.defaults",
    "DEFAULT_DENY_RULES": "braid_coding_agent.permissions.defaults",
    "default_rules": "braid_coding_agent.permissions.defaults",
    "PermissionRulesError": "braid_coding_agent.permissions.panel",
    "PermissionRulesPanel": "braid_coding_agent.permissions.panel",
    "PermissionRulesView": "braid_coding_agent.permissions.panel",
    "RuleRow": "braid_coding_agent.permissions.panel",
    "mode_default": "braid_coding_agent.permissions.policy",
    "mode_label": "braid_coding_agent.permissions.policy",
    "ParsedRule": "braid_coding_agent.permissions.rules",
    "PermissionRuleError": "braid_coding_agent.permissions.rules",
    "parse_rule": "braid_coding_agent.permissions.rules",
    "rule_text": "braid_coding_agent.permissions.rules",
    "PERMISSIONS_FILE_NAME": "braid_coding_agent.permissions.store",
    "PERMISSIONS_VERSION": "braid_coding_agent.permissions.store",
    "PermissionStore": "braid_coding_agent.permissions.store",
    "PermissionStoreError": "braid_coding_agent.permissions.store",
    "RuleFile": "braid_coding_agent.permissions.store",
    "TrustRecord": "braid_coding_agent.permissions.store",
    "load_rule_file": "braid_coding_agent.permissions.store",
    "load_trust": "braid_coding_agent.permissions.store",
    "save_trust": "braid_coding_agent.permissions.store",
    "write_rule_file": "braid_coding_agent.permissions.store",
}


def __getattr__(name: str) -> object:
    """按需导入导出名。"""
    module_name = _LAZY_EXPORTS.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(importlib.import_module(module_name), name)
    globals()[name] = value
    return value


__all__ = [
    "APPROVAL_SCOPES",
    "BUILTIN_BASH_RULES",
    "BUILTIN_PATH_RULES",
    "DEFAULT_ALLOW_RULES",
    "DEFAULT_APPROVAL_TIMEOUT_SECONDS",
    "DEFAULT_ASK_RULES",
    "DEFAULT_DENY_RULES",
    "NETWORK_TOOLS",
    "PERMISSIONS_FILE_NAME",
    "PERMISSIONS_VERSION",
    "PERMISSION_ACTIONS",
    "PERMISSION_MODES",
    "PLAN_FILE_NAMES",
    "PLAN_TOOLS",
    "READ_ONLY_TOOLS",
    "RULE_SCOPES",
    "RULE_TABLES",
    "SHELL_TOOLS",
    "WRITE_TOOLS",
    "ApprovalAnswer",
    "ApprovalHandler",
    "ApprovalScope",
    "ParsedRule",
    "PermissionAction",
    "PermissionCommand",
    "PermissionCommandError",
    "PermissionCommandResult",
    "PermissionContext",
    "PermissionDecision",
    "PermissionEngine",
    "PermissionMode",
    "PermissionPrompt",
    "PermissionRequest",
    "PermissionRuleError",
    "PermissionRulesError",
    "PermissionRulesPanel",
    "PermissionRulesView",
    "PermissionSettings",
    "PermissionStore",
    "PermissionStoreError",
    "RuleFile",
    "RuleProposal",
    "RuleRow",
    "RuleScope",
    "RuleSet",
    "ScopedRule",
    "TrustRecord",
    "build_request",
    "compile_ruleset",
    "default_rules",
    "evaluate",
    "evaluate_rules",
    "execute_permission_command",
    "load_rule_file",
    "load_trust",
    "mode_default",
    "mode_label",
    "parse_permission_command",
    "parse_rule",
    "proposal_for",
    "rule_text",
    "save_trust",
    "write_rule_file",
]
