"""``submit_plan``：把实施计划交给用户批准。

## 为什么计划必须经过一次工具调用

模型在回答里写一份计划，然后说"如果没问题我就开始"，是普通对话；它没有给出一个
可以判定的边界，用户也没法用一次明确的动作回答。工具调用把这个边界变成数据：
计划文本进会话树，界面据此渲染，审批结论决定模式切换，而"本轮到此为止"是一条
明确指令，模型不必猜用户会不会同意。

## 为什么审批不在这里等答案

审批会切换权限模式，而系统提示词里的规划指引是按回合算的：在一次 run 中间换模式，
后面的请求仍带着"当前处于规划模式、只读"的段落，会与已经放宽的权限打架。把审批放到
回合边界（REPL / TUI 在 ``prompt`` 返回之后问）之后，每一边的提示词都与权限一致：
批准之后的下一轮拿到的是已批准计划与正常权限，继续修改的下一轮仍是规划模式。

## 谁说了算

只有交互方给出的答案能改变状态（``PlanMode.approve`` / ``leave``）。模型的文字、
模型的自我判断、以及"计划里写了已批准"都不构成批准；非交互入口提交的计划停在
"等待批准"，用户可以在 REPL / RPC 里显式批准。
"""

from __future__ import annotations

from braid_agent.tools import AgentTool, AgentToolResult, ToolUpdateSink
from braid_ai.cancel import CancelToken
from braid_ai.types import JsonValue, TextContent
from braid_coding_agent.session.plan_mode import PlanMode
from braid_coding_agent.tools.args import string_arg

__all__ = [
    "SUBMIT_PLAN_PARAMETERS",
    "create_submit_plan_tool",
]

SUBMIT_PLAN_PARAMETERS: dict[str, JsonValue] = {
    "type": "object",
    "properties": {
        "plan": {
            "type": "string",
            "description": (
                "The complete implementation plan in Markdown: goal and expected behaviour, "
                "approach, modules and interface changes, ordered steps with dependencies, "
                "edge cases, tests and acceptance criteria, assumptions and risks."
            ),
        },
    },
    "required": ["plan"],
    "additionalProperties": False,
}


def create_submit_plan_tool(plan_mode: PlanMode) -> AgentTool:
    """构造 ``submit_plan``。计划落在 ``plan_mode`` 的会话树上，等交互方审批。"""

    async def execute(
        tool_call_id: str,
        args: dict[str, JsonValue],
        signal: CancelToken | None,
        on_update: ToolUpdateSink,
    ) -> AgentToolResult:
        del tool_call_id, on_update
        text = string_arg(args, "plan").strip()
        if not text:
            raise ValueError("计划内容不能为空")
        if signal is not None and signal.cancelled:
            # 打断之后再落一版计划会让用户以为提交成功：这一版不算数。
            return AgentToolResult(
                content=[TextContent(text="运行已取消，计划没有提交。")],
                details={"decision": "cancelled"},
                is_error=True,
            )
        state = await plan_mode.submit(text)
        details: JsonValue = {"decision": "pending", "planMode": state.to_wire()}
        return AgentToolResult(
            content=[
                TextContent(
                    text=(
                        f"计划已提交（第 {state.revision} 版），正在等待用户批准。\n"
                        "本轮到此为止：不要开始实施，不要修改任何文件。"
                        "用户批准后你会收到一条新的指令，其中带着完整计划；"
                        "用户要求修改时会带着修改意见。"
                    )
                )
            ],
            details=details,
        )

    return AgentTool(
        name="submit_plan",
        label="submit_plan",
        description=(
            "Submit the implementation plan and end the current turn.\n\n"
            "Use this only in plan mode, once the plan is complete. Pass the whole plan as "
            "one Markdown document; the user reads it and chooses to approve, keep revising, "
            "or leave plan mode. Nothing is executed until the user approves, so do not call "
            "other tools after this one in the same turn."
        ),
        parameters=SUBMIT_PLAN_PARAMETERS,
        execute=execute,
    )
