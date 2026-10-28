"""编码工具集（S10）：``read`` / ``write`` / ``edit`` / ``bash`` / ``grep`` / ``find`` / ``ls``。

上游把这些工具放在 ``coding-agent/src/core/tools/``，每个文件一个 ``create*Tool(cwd)``。
Python 侧保持同样的形状：**工具是工厂函数，不是一个全局单例**。理由有三条：

- ``cwd`` 是工具行为的一部分：同一个 ``read`` 在 ``/a`` 与 ``/b`` 下读的是不同文件；
- ``operations`` 可替换（测试用内存 FS、将来接远端），单例会把这层依赖钉死；
- 不同会话可以带不同的工具实例（不同的上限、不同的 shell）。

## 模块划分

| 模块 | 职责 |
|---|---|
| :mod:`.truncate` | 行/字节两条上限、人类可读大小；纯函数 |
| :mod:`.path_utils` | ``~``/``@``/Unicode 空格归一化、相对路径解析 |
| :mod:`.operations` | 文件系统与命令执行的协议 + 本地实现 |
| :mod:`.mutation_queue` | 同一路径的修改串行化 |
| :mod:`.ignore` | ``.gitignore`` 语义 + 目录遍历 |
| :mod:`.edit_diff` | 精确替换、展示 diff、unified patch |
| :mod:`.output_accumulator` | 命令输出的尾部保留与落盘 |
| :mod:`.args` | schema 校验之后的类型收窄（``assert``，就地失败） |
| 七个工具模块 | 参数声明、执行流程、结果形态 |

## ``tool_declarations``

模型能调用什么，由转录里的系统消息声明（S11 的 ``declareToolChanges``）；``AgentContext.tools``
决定我们真的能执行什么。两者必须一致，因此需要一个"可执行工具 → 模型声明"的折叠函数。
它现在放在这里，是因为示例与实测都需要它，而 S11 的提示词组装也将复用同一份。
"""

from __future__ import annotations

from collections.abc import Sequence

from pi_agent.tools import AgentTool
from pi_ai.types import Tool
from pi_coding_agent.tools.bash import BASH_PARAMETERS, create_bash_tool
from pi_coding_agent.tools.edit import EDIT_PARAMETERS, create_edit_tool
from pi_coding_agent.tools.find import FIND_PARAMETERS, create_find_tool
from pi_coding_agent.tools.grep import GREP_PARAMETERS, create_grep_tool
from pi_coding_agent.tools.ls import LS_PARAMETERS, create_ls_tool
from pi_coding_agent.tools.read import READ_PARAMETERS, create_read_tool
from pi_coding_agent.tools.write import WRITE_PARAMETERS, create_write_tool

#: 七个工具的名字，按"先看再改、最后执行"的顺序排列（提示词里的呈现顺序）。
ENCODING_TOOL_NAMES: tuple[str, ...] = ("read", "write", "edit", "bash", "grep", "find", "ls")


def create_encoding_tools(cwd: str) -> list[AgentTool]:
    """一次构造整套编码工具。顺序与 :data:`ENCODING_TOOL_NAMES` 一致。"""
    return [
        create_read_tool(cwd),
        create_write_tool(cwd),
        create_edit_tool(cwd),
        create_bash_tool(cwd),
        create_grep_tool(cwd),
        create_find_tool(cwd),
        create_ls_tool(cwd),
    ]


def tool_declaration(tool: AgentTool) -> Tool:
    """把一个可执行工具折成模型可见的声明。"""
    return Tool(name=tool.name, description=tool.description, parameters=tool.parameters)


def tool_declarations(tools: Sequence[AgentTool]) -> list[Tool]:
    """按给定顺序折叠成声明列表。顺序即模型看到的顺序。"""
    return [tool_declaration(tool) for tool in tools]


__all__ = [
    "BASH_PARAMETERS",
    "EDIT_PARAMETERS",
    "ENCODING_TOOL_NAMES",
    "FIND_PARAMETERS",
    "GREP_PARAMETERS",
    "LS_PARAMETERS",
    "READ_PARAMETERS",
    "WRITE_PARAMETERS",
    "create_bash_tool",
    "create_edit_tool",
    "create_encoding_tools",
    "create_find_tool",
    "create_grep_tool",
    "create_ls_tool",
    "create_read_tool",
    "create_write_tool",
    "tool_declaration",
    "tool_declarations",
]
