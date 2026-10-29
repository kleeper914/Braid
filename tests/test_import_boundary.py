"""跨包契约：依赖方向（PLAN §3.2）。

规则只有四条：

    pi_ai            不得导入 pi_agent / pi_coding_agent
    pi_agent         不得导入 pi_coding_agent
    pi_coding_agent  可以导入前两者
    pi_tui           不得导入任何 pi_* 包（S20：渲染库独立发布，上游同款）

为什么必须用子进程而不是 ``import`` 后查 ``sys.modules``？因为 pytest 进程里
其他测试已经导入过所有包，``sys.modules`` 里什么都有，断言永远通过。
子进程给的是"干净的解释器里只 import 这一个包"的真实视角。

放在根 ``tests/`` 而不是包内：这条规则跨包，且需要装齐全部成员才能跑。
"""

from __future__ import annotations

import subprocess
import sys

# 子进程里只 import 目标包，然后打印"被顺带拉进来的禁止模块"。
PROBE = """
import sys
import {module}
leaked = [name for name in {forbidden!r} if name in sys.modules]
loaded = [name for name in {must!r} if name in sys.modules]
print("leaked=" + ",".join(sorted(leaked)))
print("loaded=" + ",".join(sorted(loaded)))
"""


def _probe(module: str, forbidden: tuple[str, ...], must: tuple[str, ...]) -> dict[str, list[str]]:
    code = PROBE.format(module=module, forbidden=forbidden, must=must)
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, f"导入 {module} 失败：{result.stderr}"
    lines = dict(line.split("=", 1) for line in result.stdout.strip().splitlines())
    return {
        "leaked": [name for name in lines["leaked"].split(",") if name],
        "loaded": [name for name in lines["loaded"].split(",") if name],
    }


def test_pi_ai_does_not_pull_in_agent_packages() -> None:
    outcome = _probe("pi_ai", ("pi_agent", "pi_coding_agent"), ("pi_ai.wire", "pi_ai.types"))
    assert outcome["loaded"] == ["pi_ai.types", "pi_ai.wire"], "探针本身没生效：子模块未被导入"
    assert outcome["leaked"] == [], f"pi_ai 反向依赖了 {outcome['leaked']}"


def test_pi_agent_does_not_pull_in_coding_agent() -> None:
    outcome = _probe("pi_agent", ("pi_coding_agent",), ("pi_agent",))
    assert outcome["loaded"] == ["pi_agent"], "探针本身没生效：pi_agent 未被导入"
    assert outcome["leaked"] == [], f"pi_agent 反向依赖了 {outcome['leaked']}"


def test_pi_tui_imports_no_other_pi_package() -> None:
    outcome = _probe(
        "pi_tui",
        ("pi_ai", "pi_agent", "pi_coding_agent", "pi_mcp"),
        ("pi_tui.layout", "pi_tui.renderer", "pi_tui.components"),
    )
    assert outcome["loaded"] == [
        "pi_tui.components",
        "pi_tui.layout",
        "pi_tui.renderer",
    ], "探针本身没生效：pi_tui 子模块未被导入"
    assert outcome["leaked"] == [], f"pi_tui 反向依赖了 {outcome['leaked']}"
