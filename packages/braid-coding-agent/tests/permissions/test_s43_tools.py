"""S43 三个工具的权限分类。

分类错了会有两种后果：``verify`` 被当成只读工具，规划模式就能跑测试并写缓存；
``format`` 被当成只读工具，``read-only`` 模式会改写源码。三条规则：

- ``lsp`` 归只读：启动语言服务器、读文件、算诊断，不写工作区；
- ``verify`` 归命令执行：与 ``bash`` 同一类，规划与只读限制拒绝；
- ``format`` 归写工具：``default`` 模式自动放行，路径规则（``**/.env``）照样生效。
"""

from __future__ import annotations

from braid_ai.types import JsonValue
from braid_coding_agent.permissions.engine import (
    PermissionDecision,
    PermissionEngine,
    PermissionRestriction,
    PermissionSettings,
    build_request,
    evaluate_rules,
)

CWD = "/workspace/project"


def decide(
    tool: str,
    args: dict[str, JsonValue],
    restriction: PermissionRestriction = "normal",
    default: str = "ask",
) -> PermissionDecision:
    settings = PermissionSettings(default=default, mode="default", restriction=restriction)
    return evaluate_rules(settings, build_request(tool, "call_1", args, CWD))


def test_lsp_is_allowed_in_plan_and_read_only_restrictions() -> None:
    for restriction in ("read-only", "plan"):
        decision = decide("lsp", {"action": "diagnostics", "path": "src/a.py"}, restriction)
        assert decision.action == "allow", restriction


def test_lsp_still_respects_path_rules() -> None:
    decision = decide("lsp", {"action": "diagnostics", "path": ".env"}, "read-only")
    assert decision.action == "deny"
    assert ".env" in decision.rule


def test_verify_is_a_command_tool_so_plan_restriction_refuses_it() -> None:
    for restriction in ("read-only", "plan"):
        decision = decide("verify", {}, restriction)
        assert decision.action == "deny", restriction
        assert decision.rule == f"restriction:{restriction}"


async def test_verify_is_allowed_in_default_and_full() -> None:
    assert decide("verify", {}).action == "allow"
    engine = PermissionEngine(settings=PermissionSettings(default="ask", mode="full"), cwd=CWD)
    decision = await engine.authorize("verify", "call_1", {})
    assert decision.action == "allow"
    assert decision.rule == "default:*"


def test_format_is_a_write_tool() -> None:
    assert decide("format", {"path": "src/a.py"}, "plan").action == "deny"
    assert decide("format", {"path": "src/a.py"}, "read-only").action == "deny"
    assert decide("format", {"path": "src/a.py"}).action == "allow"


def test_format_cannot_rewrite_a_credentials_file() -> None:
    decision = decide("format", {"path": ".env"})
    assert decision.action == "deny"
    assert ".env" in decision.rule
