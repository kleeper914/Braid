"""编码工具集：``read`` / ``write`` / ``edit`` / ``bash`` / ``grep`` / ``find`` / ``ls``，
外加网络工具 ``webfetch`` / ``websearch``、三个会话级工具 ``update_plan`` /
``question`` / ``task``，以及三个工程能力工具 ``lsp`` / ``verify`` / ``format``。

**工具是工厂函数，不是一个全局单例**。理由有三条：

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
| :mod:`.output_store` | 完整输出的会话级目录、数量上限与保留期 |
| :mod:`.args` | schema 校验之后的类型收窄（``assert``，就地失败） |
| 七个工具模块 | 参数声明、执行流程、结果形态 |
| :mod:`.plan` | ``update_plan``：多步骤任务的步骤表 |
| :mod:`.question` | ``question``：向用户发起结构化提问 |
| :mod:`~braid_coding_agent.subagents` | ``task``：派生独立会话（工厂在 ``subagents/runtime.py``） |
| :mod:`~braid_coding_agent.network` | ``webfetch`` / ``websearch``：抓网页与搜索 |
| :mod:`~braid_coding_agent.lsp` | ``lsp``：诊断、定义、引用与符号 |
| :mod:`~braid_coding_agent.verify` | ``verify``：按配置顺序跑项目检查 |
| :mod:`~braid_coding_agent.formatting` | ``format``：按扩展名跑项目格式化命令 |

## ``tool_declarations``

模型能调用什么，由转录里的系统消息声明（``declare_tool_changes``）；``AgentContext.tools``
决定我们真的能执行什么。两者必须一致，因此需要一个"可执行工具 → 模型声明"的折叠函数。
折叠函数放在 :mod:`braid_agent.tools`——那是 ``AgentTool`` 的定义处，循环自己也要用它把
可执行集合折成声明去做差异计算；留一份在这里会让两张表跟着两份代码走。这里保留导入，
是因为示例、测试与提示词组装都按这个路径取用。

## ``PROMPT_SNIPPETS`` 与 ``PROMPT_GUIDELINES``

系统提示词里"能用哪些工具"与"用它们时的规矩"两节，内容来自工具自身而不是提示词模块。
理由：工具的作者最清楚这一行该怎么写，而提示词模块只管**排序与去重**。每个工具模块
各自导出 ``PROMPT_SNIPPET`` / ``PROMPT_GUIDELINES``，这里是唯一汇总点。
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING

from braid_coding_agent.subagents.contract import TASK_TOOL_NAME

if TYPE_CHECKING:
    from braid_agent.tools import AgentTool, tool_declaration, tool_declarations
    from braid_coding_agent.network.fetch import WEBFETCH_PARAMETERS, create_webfetch_tool
    from braid_coding_agent.network.search import WEBSEARCH_PARAMETERS, create_websearch_tool
    from braid_coding_agent.network.settings import WebSettings
    from braid_coding_agent.questions import QuestionHandler

    # 只为类型标注导入：``sandbox`` 反过来依赖 ``tools.operations``，运行时导入会成环。
    from braid_coding_agent.sandbox.operations import SandboxOperations
    from braid_coding_agent.session.plan import PlanStore
    from braid_coding_agent.tools.bash import BASH_PARAMETERS, create_bash_tool
    from braid_coding_agent.tools.edit import EDIT_PARAMETERS, create_edit_tool
    from braid_coding_agent.tools.find import FIND_PARAMETERS, create_find_tool
    from braid_coding_agent.tools.grep import GREP_PARAMETERS, create_grep_tool
    from braid_coding_agent.tools.ls import LS_PARAMETERS, create_ls_tool
    from braid_coding_agent.tools.output_store import ToolOutputStore
    from braid_coding_agent.tools.plan import UPDATE_PLAN_PARAMETERS, create_update_plan_tool
    from braid_coding_agent.tools.question import QUESTION_PARAMETERS, create_question_tool
    from braid_coding_agent.tools.read import READ_PARAMETERS, create_read_tool
    from braid_coding_agent.tools.write import WRITE_PARAMETERS, create_write_tool

    PROMPT_SNIPPETS: dict[str, str]
    PROMPT_GUIDELINES: dict[str, tuple[str, ...]]

#: 七个文件/命令工具的名字，按"先看再改、最后执行"的顺序排列（提示词里的呈现顺序）。
ENCODING_TOOL_NAMES: tuple[str, ...] = ("read", "write", "edit", "bash", "grep", "find", "ls")

#: 两个会话级工具。它们不碰文件系统，单独成组：``--tools`` 白名单、权限引擎与
#: 提示词规则都以"是否选中"为准，而不是与编码工具绑在一起。
PLAN_TOOL_NAMES: tuple[str, ...] = ("update_plan", "question")

#: 网络工具。它们会访问外部服务，权限判定走 ``[permission.domains]``，
#: 结果一律按不可信内容包裹。
NETWORK_TOOL_NAMES: tuple[str, ...] = ("webfetch", "websearch")

#: 派生子代理的工具。它本身不碰文件系统，但会装配独立会话，单独成组。
TASK_TOOL_NAMES: tuple[str, ...] = (TASK_TOOL_NAME,)

#: 按需加载技能正文的工具。与 ``read`` 分工：``skill`` 按名字查清单并做权限预检。
SKILL_TOOL_NAMES: tuple[str, ...] = ("skill",)

#: 语言服务器。只读（不写工作区、不改文件），权限上按只读工具处理。
LSP_TOOL_NAMES: tuple[str, ...] = ("lsp",)

#: 验证命令。会执行外部程序，权限上按命令执行工具处理。
VERIFY_TOOL_NAMES: tuple[str, ...] = ("verify",)

#: 格式化命令。会改写文件，权限上按写工具处理。
FORMAT_TOOL_NAMES: tuple[str, ...] = ("format",)

#: 全部内建工具。``--tools`` 校验与默认选择都用它。``skill`` 排在 ``task`` 之前，
#: 保持 "最后一个内建工具是 task" 这一既有断言成立。
BUILTIN_TOOL_NAMES: tuple[str, ...] = (
    *ENCODING_TOOL_NAMES,
    *NETWORK_TOOL_NAMES,
    *PLAN_TOOL_NAMES,
    *SKILL_TOOL_NAMES,
    *LSP_TOOL_NAMES,
    *VERIFY_TOOL_NAMES,
    *FORMAT_TOOL_NAMES,
    *TASK_TOOL_NAMES,
)

#: 直接转出的参数常量、工厂与轻量类型。工具模块只在第一次取用时加载：
#: 权限规则匹配只需要 ``tools.path_utils``，不该因此加载 HTTP 客户端与全部工具。
_LAZY_EXPORTS: dict[str, str] = {
    "AgentTool": "braid_agent.tools",
    "tool_declaration": "braid_agent.tools",
    "tool_declarations": "braid_agent.tools",
    "WebSettings": "braid_coding_agent.network.settings",
    "WEBFETCH_PARAMETERS": "braid_coding_agent.network.fetch",
    "create_webfetch_tool": "braid_coding_agent.network.fetch",
    "WEBSEARCH_PARAMETERS": "braid_coding_agent.network.search",
    "create_websearch_tool": "braid_coding_agent.network.search",
    "BASH_PARAMETERS": "braid_coding_agent.tools.bash",
    "create_bash_tool": "braid_coding_agent.tools.bash",
    "EDIT_PARAMETERS": "braid_coding_agent.tools.edit",
    "create_edit_tool": "braid_coding_agent.tools.edit",
    "FIND_PARAMETERS": "braid_coding_agent.tools.find",
    "create_find_tool": "braid_coding_agent.tools.find",
    "GREP_PARAMETERS": "braid_coding_agent.tools.grep",
    "create_grep_tool": "braid_coding_agent.tools.grep",
    "LS_PARAMETERS": "braid_coding_agent.tools.ls",
    "create_ls_tool": "braid_coding_agent.tools.ls",
    "ToolOutputStore": "braid_coding_agent.tools.output_store",
    "UPDATE_PLAN_PARAMETERS": "braid_coding_agent.tools.plan",
    "create_update_plan_tool": "braid_coding_agent.tools.plan",
    "QUESTION_PARAMETERS": "braid_coding_agent.tools.question",
    "create_question_tool": "braid_coding_agent.tools.question",
    "READ_PARAMETERS": "braid_coding_agent.tools.read",
    "create_read_tool": "braid_coding_agent.tools.read",
    "WRITE_PARAMETERS": "braid_coding_agent.tools.write",
    "create_write_tool": "braid_coding_agent.tools.write",
}


def _prompt_tables() -> tuple[dict[str, str], dict[str, tuple[str, ...]]]:
    """汇总各工具自己的提示词片段。只在第一次取用时加载全部工具模块。"""
    from braid_coding_agent.network import fetch as webfetch
    from braid_coding_agent.network import search as websearch
    from braid_coding_agent.subagents.contract import (
        TASK_PROMPT_GUIDELINES,
        TASK_PROMPT_SNIPPET,
    )
    from braid_coding_agent.tools import bash, edit, find, grep, ls, plan, question, read, write
    from braid_coding_agent.tools.prompt_notes import (
        FORMAT_GUIDELINES,
        FORMAT_SNIPPET,
        LSP_GUIDELINES,
        LSP_SNIPPET,
        VERIFY_GUIDELINES,
        VERIFY_SNIPPET,
    )

    snippets: dict[str, str] = {
        "read": read.PROMPT_SNIPPET,
        "write": write.PROMPT_SNIPPET,
        "edit": edit.PROMPT_SNIPPET,
        "bash": bash.PROMPT_SNIPPET,
        "grep": grep.PROMPT_SNIPPET,
        "find": find.PROMPT_SNIPPET,
        "ls": ls.PROMPT_SNIPPET,
        "webfetch": webfetch.PROMPT_SNIPPET,
        "websearch": websearch.PROMPT_SNIPPET,
        "update_plan": plan.PROMPT_SNIPPET,
        "question": question.PROMPT_SNIPPET,
        "skill": "Load a named skill's full instructions into context on demand",
        "lsp": LSP_SNIPPET,
        "verify": VERIFY_SNIPPET,
        "format": FORMAT_SNIPPET,
        TASK_TOOL_NAME: TASK_PROMPT_SNIPPET,
    }
    guidelines: dict[str, tuple[str, ...]] = {
        "read": read.PROMPT_GUIDELINES,
        "write": write.PROMPT_GUIDELINES,
        "edit": edit.PROMPT_GUIDELINES,
        "bash": bash.PROMPT_GUIDELINES,
        "grep": grep.PROMPT_GUIDELINES,
        "find": find.PROMPT_GUIDELINES,
        "ls": ls.PROMPT_GUIDELINES,
        "webfetch": webfetch.PROMPT_GUIDELINES,
        "websearch": websearch.PROMPT_GUIDELINES,
        "update_plan": plan.PROMPT_GUIDELINES,
        "question": question.PROMPT_GUIDELINES,
        "skill": (
            "When a skill's description matches the task, load its full instructions with the "
            "skill tool before proceeding; use /skills to see the list",
        ),
        "lsp": LSP_GUIDELINES,
        "verify": VERIFY_GUIDELINES,
        "format": FORMAT_GUIDELINES,
        TASK_TOOL_NAME: TASK_PROMPT_GUIDELINES,
    }
    return snippets, guidelines


def __getattr__(name: str) -> object:
    """按需导入工具模块与提示词表。"""
    if name in ("PROMPT_SNIPPETS", "PROMPT_GUIDELINES"):
        snippets, guidelines = _prompt_tables()
        globals()["PROMPT_SNIPPETS"] = snippets
        globals()["PROMPT_GUIDELINES"] = guidelines
        return snippets if name == "PROMPT_SNIPPETS" else guidelines
    module_name = _LAZY_EXPORTS.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module = importlib.import_module(module_name)
    value = getattr(module, name)
    globals()[name] = value
    return value


def create_encoding_tools(
    cwd: str,
    *,
    output_store: ToolOutputStore,
    sandbox: SandboxOperations | None = None,
) -> list[AgentTool]:
    """一次构造整套编码工具。顺序与 :data:`ENCODING_TOOL_NAMES` 一致。

    :param output_store: 完整命令输出的落盘目录（会话级）：``bash`` 超过展示上限时
        把原始字节写进去，目录与保留策略见 :mod:`braid_coding_agent.tools.output_store`。
    :param sandbox: 操作系统沙箱。给了就交给 ``bash``——只有命令执行需要它，
        文件工具走的是权限引擎那条判定链。
    """
    from braid_coding_agent.tools.bash import create_bash_tool
    from braid_coding_agent.tools.edit import create_edit_tool
    from braid_coding_agent.tools.find import create_find_tool
    from braid_coding_agent.tools.grep import create_grep_tool
    from braid_coding_agent.tools.ls import create_ls_tool
    from braid_coding_agent.tools.read import create_read_tool
    from braid_coding_agent.tools.write import create_write_tool

    return [
        create_read_tool(cwd),
        create_write_tool(cwd),
        create_edit_tool(cwd),
        create_bash_tool(cwd, output_store=output_store, sandbox=sandbox),
        create_grep_tool(cwd),
        create_find_tool(cwd),
        create_ls_tool(cwd),
    ]


def create_network_tools(settings: WebSettings) -> list[AgentTool]:
    """构造两个网络工具，顺序与 :data:`NETWORK_TOOL_NAMES` 一致。

    两个工具共享同一份配置；缓存按工具实例存在，也就是按会话存在。
    """
    from braid_coding_agent.network.fetch import create_webfetch_tool
    from braid_coding_agent.network.search import create_websearch_tool

    return [create_webfetch_tool(settings), create_websearch_tool(settings)]


def create_session_tools(
    *,
    plan: PlanStore,
    question: QuestionHandler | None,
) -> list[AgentTool]:
    """构造两个会话级工具，顺序与 :data:`PLAN_TOOL_NAMES` 一致。

    ``plan`` 是这个会话的计划 store：工具与会话必须拿**同一个实例**，否则
    ``update_plan`` 写的计划对 ``/plan`` 与 ``plan_update`` 事件不可见。
    ``question`` 是提问通道；``None`` 表示这次运行没有交互方，每次提问都按取消收尾。
    """
    from braid_coding_agent.tools.plan import create_update_plan_tool
    from braid_coding_agent.tools.question import create_question_tool

    return [create_update_plan_tool(plan), create_question_tool(question)]


__all__ = [
    "BASH_PARAMETERS",
    "BUILTIN_TOOL_NAMES",
    "EDIT_PARAMETERS",
    "ENCODING_TOOL_NAMES",
    "FIND_PARAMETERS",
    "FORMAT_TOOL_NAMES",
    "GREP_PARAMETERS",
    "LSP_TOOL_NAMES",
    "LS_PARAMETERS",
    "NETWORK_TOOL_NAMES",
    "PLAN_TOOL_NAMES",
    "PROMPT_GUIDELINES",
    "PROMPT_SNIPPETS",
    "QUESTION_PARAMETERS",
    "READ_PARAMETERS",
    "SKILL_TOOL_NAMES",
    "TASK_TOOL_NAMES",
    "UPDATE_PLAN_PARAMETERS",
    "VERIFY_TOOL_NAMES",
    "WEBFETCH_PARAMETERS",
    "WEBSEARCH_PARAMETERS",
    "WRITE_PARAMETERS",
    "ToolOutputStore",
    "create_bash_tool",
    "create_edit_tool",
    "create_encoding_tools",
    "create_find_tool",
    "create_grep_tool",
    "create_ls_tool",
    "create_network_tools",
    "create_question_tool",
    "create_read_tool",
    "create_session_tools",
    "create_update_plan_tool",
    "create_webfetch_tool",
    "create_websearch_tool",
    "create_write_tool",
    "tool_declaration",
    "tool_declarations",
]
