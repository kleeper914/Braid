"""跨包契约：依赖方向。

规则只有六条：

    braid_ai            不得导入 braid_agent / braid_coding_agent
    braid_agent         不得导入 braid_coding_agent
    braid_coding_agent  可以导入前两者
    braid_coding_agent  顶层导入不得强制加载可选的 braid_durable
    braid_durable       不得导入任何其他内部包
    braid_tui           不得导入任何其他内部包（渲染库独立发布）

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
import importlib
import sys
import {module}
for name in {must!r}:
    importlib.import_module(name)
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


def test_braid_ai_does_not_pull_in_agent_packages() -> None:
    outcome = _probe(
        "braid_ai", ("braid_agent", "braid_coding_agent"), ("braid_ai.wire", "braid_ai.types")
    )
    assert outcome["loaded"] == ["braid_ai.types", "braid_ai.wire"], (
        "探针本身没生效：子模块未被导入"
    )
    assert outcome["leaked"] == [], f"braid_ai 反向依赖了 {outcome['leaked']}"


def test_braid_agent_does_not_pull_in_coding_agent() -> None:
    outcome = _probe("braid_agent", ("braid_coding_agent",), ("braid_agent",))
    assert outcome["loaded"] == ["braid_agent"], "探针本身没生效：braid_agent 未被导入"
    assert outcome["leaked"] == [], f"braid_agent 反向依赖了 {outcome['leaked']}"


def test_braid_tui_imports_no_other_pi_package() -> None:
    outcome = _probe(
        "braid_tui",
        ("braid_ai", "braid_agent", "braid_coding_agent", "braid_mcp"),
        ("braid_tui.layout", "braid_tui.renderer", "braid_tui.components"),
    )
    assert outcome["loaded"] == [
        "braid_tui.components",
        "braid_tui.layout",
        "braid_tui.renderer",
    ], "探针本身没生效：braid_tui 子模块未被导入"
    assert outcome["leaked"] == [], f"braid_tui 反向依赖了 {outcome['leaked']}"


def test_braid_durable_is_independent_from_other_packages() -> None:
    outcome = _probe(
        "braid_durable",
        (
            "braid_ai",
            "braid_agent",
            "braid_coding_agent",
            "braid_mcp",
            "braid_tui",
        ),
        ("braid_durable",),
    )
    assert outcome["loaded"] == ["braid_durable"], "探针本身没生效：braid_durable 未被导入"
    assert outcome["leaked"] == [], f"braid_durable 依赖了 {outcome['leaked']}"


def test_coding_agent_top_level_does_not_require_durable() -> None:
    outcome = _probe("braid_coding_agent", ("braid_durable",), ("braid_coding_agent",))
    assert outcome["loaded"] == ["braid_coding_agent"], (
        "探针本身没生效：braid_coding_agent 未被导入"
    )
    assert outcome["leaked"] == [], "braid_coding_agent 顶层导入强制加载了 braid_durable"
