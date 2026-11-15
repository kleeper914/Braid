"""``update_plan``：把多步骤任务变成一份可审阅、可恢复的步骤表。

## 为什么这个工具不改上下文

计划写进会话树（``custom`` 条目），工具结果里只回一份摘要。这不是省 token 的技巧，
而是两条真实需求的交集：

- **模型需要当前状态**（否则它会记错序号、重复做已完成的事）——摘要每次都完整给出；
- **模型不需要历史版本**（"第 2 版和第 3 版的差别"对完成任务没有帮助）——历史留在
  会话文件里给人和评测用。

如果计划写进模型上下文，一个五步任务至少产生五条消息，压缩时还要为它挑切点；写成
``custom`` 条目，投影对它返回零条消息。

## 为什么状态只有三档

``pending`` / ``in_progress`` / ``completed`` 覆盖了"还没做、正在做、做完了"。没有
``blocked`` 与 ``failed``：这两种情况在对话里由模型用一句话说清（"第三步被缺凭证挡住
了"），塞进状态枚举只会让模型把解释也写成枚举值。
"""

from __future__ import annotations

from typing import cast

from braid_agent.tools import AgentTool, AgentToolResult, ToolUpdateSink
from braid_ai.cancel import CancelToken
from braid_ai.types import JsonValue, TextContent
from braid_coding_agent.session.plan import (
    PLAN_STEP_STATUSES,
    PlanStep,
    PlanStepStatus,
    PlanStore,
    plan_to_wire,
)
from braid_coding_agent.tools.args import object_list_arg

__all__ = [
    "PROMPT_GUIDELINES",
    "PROMPT_SNIPPET",
    "UPDATE_PLAN_PARAMETERS",
    "create_update_plan_tool",
]

UPDATE_PLAN_PARAMETERS: dict[str, JsonValue] = {
    "type": "object",
    "properties": {
        "steps": {
            "type": "array",
            "description": (
                "Ordered step list. Replace the whole plan on every call: include the steps "
                "you have already finished, with status completed."
            ),
            "items": {
                "type": "object",
                "properties": {
                    "step": {
                        "type": "string",
                        "description": "One sentence describing what will be done",
                    },
                    "status": {
                        "type": "string",
                        "enum": list(PLAN_STEP_STATUSES),
                        "description": "pending / in_progress / completed",
                    },
                },
                "required": ["step", "status"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["steps"],
    "additionalProperties": False,
}


def create_update_plan_tool(store: PlanStore) -> AgentTool:
    """构造 ``update_plan``。``store`` 决定计划落在哪个会话树上。"""

    async def execute(
        tool_call_id: str,
        args: dict[str, JsonValue],
        signal: CancelToken | None,
        on_update: ToolUpdateSink,
    ) -> AgentToolResult:
        del tool_call_id, signal, on_update
        raw_steps = object_list_arg(args, "steps")
        # 缺 ``status`` 时 KeyError：schema 已经保证它存在，缺了说明这层保证失效了。
        # 猜一个 ``pending`` 会让"模型漏字段"变成一条静默写坏的计划。
        steps = tuple(
            PlanStep(step=_text(item["step"]), status=_status(item["status"])) for item in raw_steps
        )
        changed = store.update(steps)
        return AgentToolResult(
            content=[TextContent(text=store.summary())],
            details={"plan": plan_to_wire(store.state), "changed": changed},
        )

    return AgentTool(
        name="update_plan",
        label="update_plan",
        description=(
            "Record or update the step list for a multi-step task. Call this before starting "
            "the work, then call it again whenever a step changes state. Always pass the full "
            "list: keep finished steps with status completed. The plan is shown to the user "
            "and survives compaction, but it is not part of the conversation history."
        ),
        parameters=UPDATE_PLAN_PARAMETERS,
        execute=execute,
    )


def _text(value: JsonValue) -> str:
    if not isinstance(value, str):
        raise ValueError(f"计划步骤的 step 应为字符串，实际是 {type(value).__name__}")
    return value


def _status(value: JsonValue) -> PlanStepStatus:
    if not isinstance(value, str):
        raise ValueError(f"计划步骤的 status 应为字符串，实际是 {type(value).__name__}")
    # 取值合法性由 ``PlanStore._normalize`` 统一判定：校验只写在一处，工具不重复实现。
    return cast("PlanStepStatus", value)


#: 系统提示词里这一行怎么介绍 ``update_plan``。
PROMPT_SNIPPET = "Record and update a step list for multi-step work"

#: 只有 ``update_plan`` 可执行时才出现的规则条目。
#:
#: 四条顺序即执行顺序：先读再计划、计划里只有一个在进行、每完成一步就更新、收尾时
#: 跑验证并报告。写成规则而不是写进 ``preamble``，是因为没有这个工具的会话（例如
#: 只读子代理）不该被要求"先给计划"。
PROMPT_GUIDELINES: tuple[str, ...] = (
    "For multi-step tasks, read the relevant files first, then call update_plan with concrete "
    "steps before editing anything",
    "Keep exactly one step in_progress while you work, and update the plan as soon as a step "
    "finishes instead of batching the updates at the end",
    "Before your final answer, run the project's verification command for what you changed and "
    "mark the corresponding steps completed",
)
