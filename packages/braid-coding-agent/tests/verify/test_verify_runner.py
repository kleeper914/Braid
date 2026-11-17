"""验证执行器：顺序、退出码、超时、输出截断、失败预算。

命令都是真的 shell 命令（``printf``、``exit``、``seq``、``sleep``），走
``LocalShellOperations``。这些用例要验证的正是"一条命令真的跑起来之后我们怎么读它"，
换成假执行器就只能证明函数被调用了。
"""

from __future__ import annotations

from pathlib import Path

from braid_coding_agent.tools.operations import LocalShellOperations
from braid_coding_agent.verify import VerifyCommand, VerifySettings
from braid_coding_agent.verify.runner import VerifyRunner, format_report


def runner(
    *commands: VerifyCommand, cwd: Path, fail_fast: bool = False, timeout: float = 30.0
) -> VerifyRunner:
    settings = VerifySettings(
        timeout_seconds=timeout, fail_fast=fail_fast, commands=tuple(commands)
    )
    return VerifyRunner(settings, cwd=str(cwd), shell=LocalShellOperations())


async def test_commands_run_in_the_configured_order(workdir: Path) -> None:
    target = runner(
        VerifyCommand("first", "printf 'one'"),
        VerifyCommand("second", "printf 'two'"),
        cwd=workdir,
    )
    report = await target.run()
    assert [step.name for step in report.steps] == ["first", "second"]
    assert [step.output for step in report.steps] == ["one", "two"]
    assert report.passed is True
    assert report.failures == ()


async def test_a_failing_command_keeps_its_output_and_exit_code(workdir: Path) -> None:
    target = runner(
        VerifyCommand("lint", "printf 'src/a.py:1:1 bad style\\n'; exit 3"),
        cwd=workdir,
    )
    report = await target.run()
    step = report.steps[0]
    assert step.exit_code == 3
    assert step.passed is False
    assert step.status == "failed (exit 3)"
    assert "src/a.py:1:1 bad style" in step.output
    assert report.passed is False


async def test_fail_fast_skips_the_rest_and_says_so(workdir: Path) -> None:
    target = runner(
        VerifyCommand("lint", "exit 1"),
        VerifyCommand("tests", "printf 'never'"),
        cwd=workdir,
        fail_fast=True,
    )
    report = await target.run()
    assert [step.name for step in report.steps] == ["lint"]
    assert report.skipped == ("tests",)
    text = format_report(report)
    assert "not run: tests" in text
    assert "0/2 passed" in text


async def test_a_timeout_is_not_reported_as_an_exit_code(workdir: Path) -> None:
    target = runner(
        VerifyCommand("slow", "sleep 5"),
        cwd=workdir,
        timeout=0.2,
    )
    report = await target.run()
    step = report.steps[0]
    assert step.timed_out is True
    assert step.exit_code is None
    assert step.status == "timed out"


async def test_per_command_timeout_overrides_the_global_one(workdir: Path) -> None:
    target = runner(
        VerifyCommand("quick", "sleep 5", timeout_seconds=0.2),
        cwd=workdir,
        timeout=30.0,
    )
    report = await target.run()
    assert report.steps[0].timed_out is True


async def test_huge_output_keeps_the_tail_and_says_how_much_was_cut(workdir: Path) -> None:
    target = runner(VerifyCommand("noisy", "seq 1 200000"), cwd=workdir)
    report = await target.run()
    output = report.steps[0].output
    assert output.startswith("[... showing the last")
    assert output.rstrip().endswith("200000")
    assert "199961" in output


async def test_report_lists_every_step_with_its_command(workdir: Path) -> None:
    target = runner(
        VerifyCommand("lint", "true"),
        VerifyCommand("types", "exit 2"),
        cwd=workdir,
    )
    report = await target.run()
    text = format_report(report)
    lines = text.splitlines()
    assert lines[0].startswith("verify: 1/2 passed")
    assert "[1/2] lint — true → passed" in lines[1]
    assert "[2/2] types — exit 2 → failed (exit 2)" in text.splitlines()[2]


def test_budget_counts_consecutive_failures_and_resets_on_success(workdir: Path) -> None:
    settings = VerifySettings(max_consecutive_failures=2, commands=(VerifyCommand("lint", "true"),))
    target = VerifyRunner(settings, cwd=str(workdir), shell=LocalShellOperations())
    budget = target.budget
    assert budget.exhausted is False
    budget.consecutive_failures = 2
    assert budget.exhausted is True
    budget.begin_turn()
    assert budget.exhausted is False
    assert budget.streak_text() == "failure streak: 0/2"
