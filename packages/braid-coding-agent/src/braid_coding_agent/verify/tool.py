"""``verify`` 工具：把"任务做完了"这句话绑在一次真实执行的检查上。

## 预算的意义

模型修 bug 的典型失败模式是"改一版、跑一次、还是红、再改一版"。三次之内这是正常
迭代；三次之后继续同一个循环只是在消耗用户的 token 与时间，并且它已经不再读错误
信息了。这里把"连续三次失败"变成一个硬边界：

1. 第 1、2 次失败：结果里带上完整摘要与 ``failure streak: n/3``，模型继续修；
2. 第 3 次失败：摘要里写明"下一次调用会被拒绝，现在就把剩余错误报给用户"；
3. 第 4 次调用：**不执行**，直接返回上一次的摘要并置 ``terminate``，本次 run 到此结束。

第 3 步用的是工具结果里的 ``terminate`` 建议：整批调用的结果都为真时，循环在这一批
执行完就停，不再请求模型。这样"停"是真实的停止，不依赖模型自愿听话。

预算在用户发出新提示时清零（会话层调用 :meth:`VerifyBudget.begin_turn`）：换了一个
需求就是新的一轮，之前那个任务的失败次数不该继续压着它。

## 空参数

工具没有参数。要跑哪些命令、按什么顺序、各自超时多久，全部来自配置——模型能决定的
只有"什么时候验证"，而不是"验证什么"。把命令选择交给模型，等于让它挑几条容易通过的
检查来证明自己做完了。
"""

from __future__ import annotations

from braid_agent.tools import AgentTool, AgentToolResult, ToolUpdateSink
from braid_ai.cancel import CancelToken
from braid_ai.types import JsonValue, TextContent
from braid_coding_agent.tools.prompt_notes import VERIFY_GUIDELINES, VERIFY_SNIPPET
from braid_coding_agent.verify.runner import VerifyRunner, format_report

VERIFY_PARAMETERS: dict[str, JsonValue] = {
    "type": "object",
    "properties": {},
    "additionalProperties": False,
}


def create_verify_tool(runner: VerifyRunner) -> AgentTool:
    """构造 ``verify``。``runner`` 持有命令配置与连续失败预算。"""

    async def execute(
        tool_call_id: str,
        args: dict[str, JsonValue],
        signal: CancelToken | None,
        on_update: ToolUpdateSink,
    ) -> AgentToolResult:
        del tool_call_id, args, on_update
        budget = runner.budget
        if budget.exhausted:
            # 第 4 次：不执行，把上一次的摘要原样退回，并结束本次 run。
            return AgentToolResult(
                content=[
                    TextContent(
                        text=(
                            f"verify refused: {budget.limit} consecutive verification runs "
                            "already failed, so it will not run again in this turn. Stop "
                            "editing and report the remaining errors to the user.\n\n"
                            f"{budget.last_summary}"
                        )
                    )
                ],
                details={
                    "refused": True,
                    "consecutive_failures": budget.consecutive_failures,
                    "limit": budget.limit,
                },
                is_error=True,
                terminate=True,
            )

        report = await runner.run(signal=signal)
        text = format_report(report)
        budget.record(report, text)
        text = f"{text}\n{budget.streak_text()}"
        if not report.passed:
            if budget.exhausted:
                text += (
                    "\nThe failure limit is reached: the next verify call will be refused. "
                    "Report what still fails to the user instead of making more edits."
                )
            else:
                text += (
                    "\nFix the errors above, then call verify again. "
                    f"{budget.limit - budget.consecutive_failures} attempt(s) left."
                )
        return AgentToolResult(
            content=[TextContent(text=text)],
            details={
                "passed": report.passed,
                "consecutive_failures": budget.consecutive_failures,
                "limit": budget.limit,
            },
            structured_content={
                "passed": report.passed,
                "duration_seconds": report.duration_seconds,
                "consecutive_failures": budget.consecutive_failures,
                "limit": budget.limit,
                "steps": [
                    {
                        "name": step.name,
                        "command": step.command,
                        "exit_code": step.exit_code,
                        "duration_seconds": step.duration_seconds,
                        "timed_out": step.timed_out,
                    }
                    for step in report.steps
                ],
                "skipped": list(report.skipped),
            },
            is_error=not report.passed,
        )

    names = ", ".join(runner.settings.names())
    return AgentTool(
        name="verify",
        label="verify",
        description=(
            "Run the project's configured verification commands in order (lint, type check, "
            f"tests: {names}) and get a summary with exit codes and the tail of each output. "
            "Run this before telling the user a change is done, and again after fixing "
            "failures."
        ),
        parameters=VERIFY_PARAMETERS,
        execute=execute,
    )


#: 系统提示词里这一行怎么介绍 ``verify``。
PROMPT_SNIPPET = VERIFY_SNIPPET

#: 只有 ``verify`` 可执行时才出现的规则条目。
PROMPT_GUIDELINES: tuple[str, ...] = VERIFY_GUIDELINES


__all__ = [
    "PROMPT_GUIDELINES",
    "PROMPT_SNIPPET",
    "VERIFY_PARAMETERS",
    "create_verify_tool",
]
