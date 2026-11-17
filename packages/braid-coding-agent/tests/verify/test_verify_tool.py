"""``verify`` 工具：连续三次失败之后的硬边界。

三条规则在这里被钉住：

1. 失败的结果带完整摘要与"还剩几次"；
2. 第三次失败之后，摘要明确说下一次调用会被拒绝；
3. 第四次调用不执行命令，返回上一次的摘要并置 ``terminate``。

命令用 ``test -f ok.txt`` 这类真的文件检查，因此"改好了"与"没改好"是真的两种状态。
"""

from __future__ import annotations

from pathlib import Path

from braid_agent.tools import AgentToolResult
from braid_coding_agent.tools.operations import LocalShellOperations
from braid_coding_agent.verify import VerifyCommand, VerifySettings, create_verify_tool
from braid_coding_agent.verify.runner import VerifyRunner


async def _ignore(_result: AgentToolResult) -> None:
    return None


def make_runner(workdir: Path, command: str = "test -f ok.txt") -> VerifyRunner:
    settings = VerifySettings(
        max_consecutive_failures=3, commands=(VerifyCommand("check", command),)
    )
    return VerifyRunner(settings, cwd=str(workdir), shell=LocalShellOperations())


def text_of(result: AgentToolResult) -> str:
    return "".join(block.text for block in result.content if hasattr(block, "text"))


async def test_a_failing_run_reports_the_streak_and_what_remains(workdir: Path) -> None:
    tool = create_verify_tool(make_runner(workdir))
    result = await tool.execute("call_1", {}, None, _ignore)
    assert result.is_error is True
    assert "verify: 0/1 passed" in text_of(result)
    assert "failure streak: 1/3" in text_of(result)
    assert "2 attempt(s) left" in text_of(result)
    assert result.terminate is False


async def test_the_third_failure_warns_that_the_next_call_is_refused(workdir: Path) -> None:
    tool = create_verify_tool(make_runner(workdir))
    for _ in range(3):
        result = await tool.execute("call_1", {}, None, _ignore)
    assert "failure streak: 3/3" in text_of(result)
    assert "next verify call will be refused" in text_of(result)
    assert result.terminate is False


async def test_the_fourth_call_is_refused_without_running_anything(workdir: Path) -> None:
    marker = workdir / "runs.log"
    command = f"printf x >> {marker.name}; test -f ok.txt"
    tool = create_verify_tool(make_runner(workdir, command))
    for _ in range(3):
        await tool.execute("call_1", {}, None, _ignore)
    assert marker.read_text(encoding="utf-8") == "xxx"

    refused = await tool.execute("call_1", {}, None, _ignore)
    assert refused.is_error is True
    assert refused.terminate is True
    assert "verify refused" in text_of(refused)
    # 命令没有再跑一次：拒绝是"不执行"，不是"执行了再报错"。
    assert marker.read_text(encoding="utf-8") == "xxx"
    # 上一次的摘要原样带回，模型不必再花一次请求去拿同样的错误。
    assert "check — printf x >> runs.log; test -f ok.txt → failed (exit 1)" in text_of(refused)


async def test_a_success_resets_the_streak(workdir: Path) -> None:
    runner = make_runner(workdir)
    tool = create_verify_tool(runner)
    await tool.execute("call_1", {}, None, _ignore)
    assert runner.budget.consecutive_failures == 1

    (workdir / "ok.txt").write_text("ready\n", encoding="utf-8")
    passed = await tool.execute("call_1", {}, None, _ignore)
    assert passed.is_error is False
    assert runner.budget.consecutive_failures == 0
    assert "failure streak: 0/3" in text_of(passed)


async def test_a_new_user_turn_gets_a_fresh_budget(workdir: Path) -> None:
    runner = make_runner(workdir)
    tool = create_verify_tool(runner)
    for _ in range(3):
        await tool.execute("call_1", {}, None, _ignore)
    runner.budget.begin_turn()
    result = await tool.execute("call_1", {}, None, _ignore)
    assert "verify refused" not in text_of(result)
    assert "failure streak: 1/3" in text_of(result)
