"""测试分层：按测试模块的职责添加 slow、integration 与 sandbox 标记。

普通单元测试保持无标记，默认进入快速检查；需要多模块装配、真实子进程或内核沙箱的
模块在这里集中登记，避免在两百多个测试文件里重复写 ``pytestmark``。
"""

from __future__ import annotations

from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent

INTEGRATION_PREFIXES = (
    "tests/cli/",
    "tests/serve/",
    "packages/braid-coding-agent/tests/checkpoint/",
    "packages/braid-coding-agent/tests/extensions/",
    "packages/braid-coding-agent/tests/lsp/",
    "packages/braid-coding-agent/tests/network/",
    "packages/braid-coding-agent/tests/verify/",
)

INTEGRATION_FILES = frozenset(
    {
        "packages/braid-coding-agent/tests/mcp/test_http_runtime.py",
        "packages/braid-coding-agent/tests/mcp/test_lazy_startup.py",
        "packages/braid-coding-agent/tests/mcp/test_permissions_wiring.py",
        "packages/braid-coding-agent/tests/mcp/test_runtime.py",
        "packages/braid-coding-agent/tests/modes/test_lifecycle.py",
        "packages/braid-coding-agent/tests/modes/test_rpc.py",
        "packages/braid-coding-agent/tests/modes/test_rpc_plan_question.py",
        "packages/braid-coding-agent/tests/modes/test_tui_app.py",
        "packages/braid-coding-agent/tests/modes/test_tui_mcp_panel.py",
        "packages/braid-coding-agent/tests/modes/test_tui_sessions.py",
        "packages/braid-coding-agent/tests/skills/test_slash_skills.py",
        "packages/braid-coding-agent/tests/skills/test_wiring.py",
        "packages/braid-coding-agent/tests/subagents/test_subagent_runtime.py",
        "packages/braid-coding-agent/tests/subagents/test_worktree.py",
        "packages/braid-mcp/tests/test_http_transport.py",
        "packages/braid-mcp/tests/test_remote_transports.py",
        "packages/braid-mcp/tests/test_stdio.py",
        "tests/test_install_script.py",
        "tests/test_mcp_agent.py",
        "tests/test_packaging_contract.py",
        "tests/test_release_scripts.py",
    }
)

SANDBOX_PREFIXES = ("packages/braid-coding-agent/tests/sandbox/",)

SANDBOX_FILES = frozenset(
    {
        "tests/cli/test_sandbox.py",
        "tests/cli/test_sandbox_live.py",
    }
)

SLOW_FILES = frozenset(
    {
        "packages/braid-coding-agent/tests/lsp/test_pyright_server.py",
        "tests/cli/test_theme_detection.py",
        "tests/cli/test_tui_pty_e2e.py",
        "tests/test_install_script.py",
        "tests/test_packaging_contract.py",
    }
)


def _belongs(path: str, prefixes: tuple[str, ...], files: frozenset[str]) -> bool:
    return path in files or path.startswith(prefixes)


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """收集完成后按模块路径登记分层标记。"""
    for item in items:
        path = item.path.relative_to(ROOT).as_posix()
        if _belongs(path, INTEGRATION_PREFIXES, INTEGRATION_FILES):
            item.add_marker(pytest.mark.integration)
        if _belongs(path, SANDBOX_PREFIXES, SANDBOX_FILES):
            item.add_marker(pytest.mark.sandbox)
        if path in SLOW_FILES:
            item.add_marker(pytest.mark.slow)
