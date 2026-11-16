"""``task`` 工具的协议面：名字、JSON Schema 与提示词常量。

单独成模块是为了切断循环导入：``tools/__init__.py`` 要把 ``task`` 登记进内建工具名
与提示词表，而 ``runtime.py`` 反过来要用 ``braid_agent.tools`` 的工具类型。这里只放
纯数据，不导入任何 ``braid_coding_agent`` 模块。
"""

from __future__ import annotations

from braid_ai.types import JsonValue

TASK_TOOL_NAME = "task"

TASK_PARAMETERS: dict[str, JsonValue] = {
    "type": "object",
    "properties": {
        "agent": {
            "type": "string",
            "description": (
                "Name of a registered subagent. Use /agents in the REPL to list them. "
                "Built-in: explore (read-only search) and general (can edit files)."
            ),
        },
        "prompt": {
            "type": "string",
            "description": (
                "The complete task for the subagent. It starts a fresh conversation and "
                "cannot see the parent transcript, so include every path, constraint and "
                "expected output shape here."
            ),
        },
        "run_in_background": {
            "type": "boolean",
            "description": (
                "Run in an isolated Git worktree while the parent keeps working. The result "
                "is delivered when the parent run ends. Requires a Git repository with a commit."
            ),
        },
    },
    "required": ["agent", "prompt"],
    "additionalProperties": False,
}

TASK_DESCRIPTION = (
    "Delegate a self-contained task to an independent subagent. The subagent has its own "
    "conversation file, tool set, permission mode and usage bill; its tool calls and file "
    "contents never enter the parent transcript. You receive one tool result containing the "
    "summary, key file paths and (for background tasks) a Git worktree diff. "
    "Registered agents: {agents}. A failed subagent returns an error result; report it and "
    "continue. Synchronous by default; use run_in_background only for independent work that "
    "should not block this turn."
)

TASK_PROMPT_SNIPPET = "Delegate a self-contained task to an independent subagent"

TASK_PROMPT_GUIDELINES: tuple[str, ...] = (
    "For broad exploration, reading many files, or independent work that would otherwise "
    "fill this conversation, call task with a self-contained prompt: the subagent cannot see "
    "anything you have discussed here",
    "A task result is one summary with key file paths and the subagent's own usage; do not "
    "paste the subagent's transcript into this conversation, and read a file again here only "
    "when you truly need its full contents",
    "Set run_in_background to true only when the task is independent and can be isolated in a "
    "Git worktree; its diff is delivered when this run ends and the main worktree stays clean",
    "When task returns an error result, state the failure and continue with other tools "
    "instead of retrying the same call repeatedly",
)

__all__ = [
    "TASK_DESCRIPTION",
    "TASK_PARAMETERS",
    "TASK_PROMPT_GUIDELINES",
    "TASK_PROMPT_SNIPPET",
    "TASK_TOOL_NAME",
]
