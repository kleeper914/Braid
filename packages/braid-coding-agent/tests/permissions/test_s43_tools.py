"""S43 三个工具的权限分类。

分类错了会有两种后果：``verify`` 被当成只读工具，规划模式就能跑测试并写缓存；
``format`` 被当成只读工具，``read-only`` 模式会改写源码。三条规则：

- ``lsp`` 归只读：启动语言服务器、读文件、算诊断，不写工作区；
- ``verify`` 归命令执行：与 ``bash`` 同一类，规划与只读模式拒绝；
- ``format`` 归写工具：``accept-edits`` 自动放行，路径规则（``**/.env``）照样生效。
"""

from __future__ import annotations

from braid_ai.types import JsonValue
from braid_coding_agent.permissions.engine import (
    PermissionDecision,
    PermissionEngine,
    PermissionMode,
    PermissionSettings,
    build_request,
    evaluate_rules,
)

CWD = "/workspace/project"


def decide(
    tool: str, args: dict[str, JsonValue], mode: PermissionMode, default: str = "ask"
) -> PermissionDecision:
    settings = PermissionSettings(default=default, mode=mode)  # type: ignore[arg-type]
    return evaluate_rules(settings, build_request(tool, "call_1", args, CWD))


def test_lsp_is_allowed_in_plan_and_read_only_modes() -> None:
    for mode in ("read-only", "plan"):
        decision = decide("lsp", {"action": "diagnostics", "path": "src/a.py"}, mode)
        assert decision.action == "allow", mode


def test_lsp_still_respects_path_rules() -> None:
    decision = decide("lsp", {"action": "diagnostics", "path": ".env"}, "read-only")
    assert decision.action == "deny"
    assert "paths" in decision.rule


def test_verify_is_a_command_tool_so_plan_mode_refuses_it() -> None:
    for mode in ("read-only", "plan"):
        decision = decide("verify", {}, mode)
        assert decision.action == "deny", mode
        assert decision.rule == f"mode:{mode}"


async def test_verify_asks_in_accept_edits_and_is_allowed_in_full() -> None:
    assert decide("verify", {}, "accept-edits").action == "ask"
    engine = PermissionEngine(settings=PermissionSettings(default="ask", mode="full"), cwd=CWD)
    decision = await engine.authorize("verify", "call_1", {})
    assert decision.action == "allow"
    assert decision.rule.startswith("mode:full/")


def test_format_is_a_write_tool() -> None:
    assert decide("format", {"path": "src/a.py"}, "plan").action == "deny"
    assert decide("format", {"path": "src/a.py"}, "read-only").action == "deny"
    assert decide("format", {"path": "src/a.py"}, "accept-edits").action == "allow"


def test_format_cannot_rewrite_a_credentials_file() -> None:
    decision = decide("format", {"path": ".env"}, "accept-edits")
    assert decision.action == "deny"
    assert ".env" in decision.rule
