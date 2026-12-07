"""交互式 REPL：输入循环、流式渲染、slash 命令、两级 Ctrl+C。

这里把 REPL 拆成三层：

```text
   输入           REPL（本模块）                  输出
┌────────┐   ┌──────────────────────┐   ┌────────────────────┐
│prompt_ │──►│ run 循环              │──►│ StreamRenderer      │
│toolkit /│   │  ├ parse_slash_command│   │  （render/stream.py）│
│ stdin   │◄──│  ├ session.prompt     │◄──│  订阅 SessionEvent   │
│         │   │  ├ /plan 审批         │   │                      │
└────────┘   │  └ session.compact/…  │   └────────────────────┘
             └──────────┬───────────┘
                        │ 只调这几个公开动作
           AgentSession（prompt / enter_plan_mode / approve_plan / abort / compact）
```

这条边界的意义：**REPL 不实现循环，只订阅事件、渲染、转发输入**。
它拿不到转录，也不判断"要不要再来一轮"——那是 :class:`~braid_agent.Agent` 与
:class:`~braid_coding_agent.session.agent_session.AgentSession` 的事。一旦在 REPL 里
写第二套回合判断，两处状态机就会慢慢分叉。

## Ctrl+C 的两级语义

- **有 run 在进行**：取消这次 run，REPL 继续（这条回答不要了，但会话还在）；
- **空闲**：退出。

实现上分两个入口，因为这两种情形下"谁在监听键盘"本来就不同：

- 空闲时 ``prompt_toolkit`` 正在等输入，它把 Ctrl+C 转成 ``KeyboardInterrupt``
  （Ctrl+D 转成 ``EOFError``），REPL 捕获后退出；
- 运行中没有 prompt 在等输入，信号直接到达进程。所以每次 run 前后临时装一个
  ``loop.add_signal_handler(SIGINT, ...)``，
  它只做一件事：``session.abort()``。

状态判定集中在 :class:`InterruptRouter`——它不碰终端，因此可以被假键事件直接测试。

## 终止信号

``SIGTERM`` / ``SIGHUP`` 与 Ctrl+C 不同：它们不是"用户想停一下"，而是"这个进程
现在就得走"。处理器装在 ``run()`` 的整个生命周期上（不是每次 run 临时装），到达
时取消在跑的 run、走共用收尾、然后以 143 / 129 结束进程。为什么不在 ``run()``
里返回退出码，见 :meth:`Repl._on_termination`。

## 会话切换（``/resume``、``/clear``）

REPL 不负责装配 ``AgentSession``（那是组合根的职责，见 ``cli.py``）：它拿一个
``build_session(manager) -> AgentSession`` 的回调，需要换会话时就用新的
``SessionManager`` 造一个新的。这样 "REPL 怎么用会话" 与 "会话怎么被装出来"
互不知道对方，测试也能塞一个只用 faux 的表单。

## Tab 补全

``prompt_toolkit`` 把 ``c-i`` 默认绑到 ``menu-complete``：补全菜单展开时按 Tab
会调用 ``complete_next()``，在候选之间逐个切换。命令输入需要的是把候选写进输入行，
所以 :func:`_command_completion_bindings` 覆盖 ``c-i``，写入当前高亮候选（菜单里
没有高亮项时写第一项）并收起菜单。方向键与 Shift+Tab 继续承担候选间的移动。
"""

from __future__ import annotations

import asyncio
import inspect
import os
import re
import signal
import sys
from collections.abc import Callable, Collection, Iterator, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Protocol, TextIO

from prompt_toolkit import PromptSession
from prompt_toolkit.completion import CompleteEvent, Completer, Completion
from prompt_toolkit.document import Document
from prompt_toolkit.history import FileHistory, InMemoryHistory
from prompt_toolkit.input import Input
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.key_binding.key_processor import KeyPressEvent
from prompt_toolkit.output import Output

from braid_ai.cancel import CancelToken
from braid_ai.models import EXTENDED_THINKING_LEVELS, Models, get_supported_thinking_levels
from braid_ai.types import (
    AssistantMessage,
    EffortSelection,
    JsonValue,
    Model,
    ToolResultMessage,
    UserMessage,
)
from braid_ai.utils.clock import Clock, SystemClock
from braid_ai.wire import content_text
from braid_coding_agent import __version__
from braid_coding_agent.checkpoint import (
    CheckpointError,
    FileChange,
    GitWorkspace,
    GitWorkspaceError,
    UndoResult,
)
from braid_coding_agent.checkpoint.git import GitError
from braid_coding_agent.memory import (
    MEMORY_KINDS,
    STORED_MEMORY_SCOPES,
    MemoryDiagnostic,
    MemoryError,
    MemoryKind,
    MemoryScope,
    MemoryValidationError,
)
from braid_coding_agent.memory.presentation import (
    KIND_LABELS,
    SCOPE_LABELS,
    format_detail_lines,
    format_entry_line,
    format_scope_line,
    parse_add_args,
    parse_float,
    parse_tags,
)
from braid_coding_agent.models_view import catalog_lines
from braid_coding_agent.permissions.command import (
    PermissionCommandError,
    execute_permission_command,
    parse_permission_command,
)
from braid_coding_agent.permissions.engine import ApprovalAnswer, PermissionPrompt
from braid_coding_agent.permissions.model import PERMISSION_MODES, PermissionMode
from braid_coding_agent.permissions.panel import (
    PermissionRulesError,
    PermissionRulesPanel,
)
from braid_coding_agent.permissions.policy import mode_display, mode_label
from braid_coding_agent.permissions.presentation import prompt_lines
from braid_coding_agent.project_init import (
    INIT_TIMEOUT_SECONDS,
    InitError,
    build_init_instruction,
    compose_draft,
    diff_lines,
    request_rules_draft,
    scan_repository,
)
from braid_coding_agent.questions import QuestionAnswer, QuestionOption, QuestionRequest
from braid_coding_agent.render.history import HistoryEntry, history_entries
from braid_coding_agent.render.stream import RenderStyle, StreamRenderer
from braid_coding_agent.render.theme import LIGHT_THEME, Theme
from braid_coding_agent.session.agent_session import AgentSession, SessionEvent
from braid_coding_agent.session.context_breakdown import ContextBreakdown
from braid_coding_agent.session.discovery import SessionSummary, list_sessions
from braid_coding_agent.session.entries import SessionMessageEntry
from braid_coding_agent.session.lock import SessionLockedError
from braid_coding_agent.session.manager import SessionManager
from braid_coding_agent.session.plan_mode import (
    PLAN_APPROVAL_APPROVE,
    PLAN_APPROVAL_EXIT,
    PLAN_APPROVAL_REVISE,
    plan_command_intent,
)
from braid_coding_agent.session.rewind import (
    RewindError,
    RewindMode,
    RewindTarget,
    apply_rewind,
    build_targets,
    change_breakdown,
    file_preview,
    parse_mode_flags,
)
from braid_coding_agent.session.status import ContextStatus, SessionTotals
from braid_coding_agent.skills.loader import SkillDocument
from braid_coding_agent.statusline import (
    DEFAULT_STATUS_FIELDS,
    STATUS_FIELDS,
    StatusLineValues,
    parse_status_fields,
    render_status_line,
)
from braid_coding_agent.subagents.definitions import (
    agent_template,
    is_valid_agent_name,
)
from braid_coding_agent.subagents.registry import SubagentTask
from braid_coding_agent.subagents.runtime import SubagentRuntime

from .lifecycle import TerminationHandler, exit_code_for, exit_process, shutdown_session
from .repl_commands import (
    ALIASES,
    SPECS,
    CommandError,
    CommandSpec,
    CompletionCandidate,
    SlashCommand,
    parse_slash_command,
    reserved_spec,
)
from .skill_commands import conflicting_skill_names, skill_completions, skill_specs

if TYPE_CHECKING:
    from braid_coding_agent.mcp import McpRuntime
    from braid_coding_agent.startup.monitor import StartupMonitor
    from braid_coding_agent.startup.scheduler import BackgroundScheduler

__all__ = [
    "InterruptAction",
    "InterruptRouter",
    "PromptToolkitInput",
    "Repl",
    "ReplInput",
    "ReplOptions",
    "SessionFactory",
    "StdinInput",
]

APP_NAME = "braid"

#: ``Ctrl+C`` 的两种结果：取消当前 run，或退出 REPL。
type InterruptAction = Literal["abort", "exit"]

#: 用一个新的 :class:`SessionManager` 造出会话。REPL 只依赖这个形状，
#: 不关心 Agent 是怎么接上 Provider 与提示词的。
type SessionFactory = Callable[[SessionManager], AgentSession]

#: 聚合状态行里 spinner 的推进间隔（秒）：再快只是白刷屏，再慢像卡住。
STATUS_TICK_SECONDS = 0.08

#: ``/diff`` 的只读 git 命令超时与最多显示行数；超时后收掉子进程。
_DIFF_TIMEOUT_SECONDS = 10.0
_DIFF_MAX_LINES = 200

#: ``/status`` 里工作区一节的显示上限：状态行与改动明细各留这么多。
_STATUS_MAX_LINES = 40

#: ``/resume`` 一次最多列几份会话。再长就翻不动，更早的用路径指定。
_RESUME_LIST_LIMIT = 10
#: ``/resume`` 里读不出来的文件最多列几个，其余只报数量。
_RESUME_SKIPPED_LIMIT = 3
#: ``/rewind`` 确认清单里最多列几个文件。
_REWIND_FILE_LINES = 12

#: 改动类型的显示符号。``+`` 新增、``~`` 修改、``-`` 删除。
_CHANGE_SYMBOLS: dict[str, str] = {"added": "+", "modified": "~", "deleted": "-"}

#: 与 extensions/api.py 的 ExtensionEventName 一致，只用于 ``/hooks`` 的只读展示。
_HOOK_EVENTS: tuple[str, ...] = (
    "before_agent_start",
    "context",
    "before_tool_call",
    "after_tool_call",
    "session_before_compact",
    "agent_end",
    "session_shutdown",
)

#: ``/export`` 里消息角色的中文标题。
_ROLE_LABELS: dict[str, str] = {
    "user": "用户",
    "assistant": "助手",
    "toolResult": "工具结果",
}


# ------------------------------------------------------------------ 中断状态机


class InterruptRouter:
    """Ctrl+C / Ctrl+D 的两级语义状态机。

    "运行中取消、空闲时退出"看似一个 ``if``，但它依赖一个并不显然的状态：
    **REPL 是不是正在跑一次 run**。这个状态由 :meth:`begin` / :meth:`end` 维护，
    由键盘事件查询——所以它必须能脱离终端被测（见 ``tests/repl/test_interrupt.py``）。

    计数的写法（而不是布尔）是为了容忍嵌套：命令内部若也要跑一次 prompt，
    内层的 ``end`` 不会把外层误标成空闲。
    """

    def __init__(self) -> None:
        self._running = 0
        self.aborts = 0
        self.exits = 0

    @property
    def running(self) -> bool:
        """是否有 run 正在进行。"""
        return self._running > 0

    def begin(self) -> None:
        """一次 run 开始。"""
        self._running += 1

    def end(self) -> None:
        """一次 run 结束（配对调用，多余的 ``end`` 不会把计数压成负数）。"""
        if self._running > 0:
            self._running -= 1

    def on_key(self, key: str) -> InterruptAction | None:
        """处理一个键事件。``"c-c"`` / ``"c-d"`` 之外的键返回 ``None``。

        键名沿用 ``prompt_toolkit`` 的写法，将来接它的 key binding 时不用翻译。
        """
        if key == "c-d":
            self.exits += 1
            return "exit"
        if key != "c-c":
            return None
        if self.running:
            self.aborts += 1
            return "abort"
        self.exits += 1
        return "exit"


# ---------------------------------------------------------------------- 输入


class ReplInput(Protocol):
    """一行输入的来源。EOF 用 ``None`` 表示（不抛异常，调用方少一层 try）。"""

    async def read_line(self, prompt: str) -> str | None: ...

    def close(self) -> None: ...


class StdinInput:
    """非交互输入：逐行读 stdin，读到 EOF 返回 ``None``。

    用 ``asyncio.to_thread`` 而不是 ``input()``/同步 ``readline``：REPL 活在事件
    循环里，同步读会把循环钉死，信号的处理器永远排不上队。

    管道没有终端回显，所以这里自己补一行 ``braid> ...``——否则重定向文件里只剩
    回答、看不出问了什么。
    """

    def __init__(self, stream: TextIO, renderer: StreamRenderer) -> None:
        self._stream = stream
        self._renderer = renderer

    async def read_line(self, prompt: str) -> str | None:
        del prompt  # 非交互输入没有提示符
        line = await asyncio.to_thread(self._stream.readline)
        if not line:
            return None
        text = line.rstrip("\n")
        self._renderer.write_user(text)
        return text

    def close(self) -> None:
        """stdin 不归我们关闭。"""


class _CommandCompleter(Completer):
    """只在**行首**补全 slash 命令与技能名。

    用 ``WordCompleter`` 的话，提示词正文里随便一个 "/" 都会弹出命令菜单
    （"读一下 src/main.py 这行" 会立刻弹补全）。这里的规则更简单：整行以 ``/``
    开头且还没出现空格时，才把候选名作为补全项。

    候选每次按键现取：技能目录可能在会话进行中新增或删除文件，缓存一份列表会让
    "刚写好的技能不出现在补全里"。
    """

    def __init__(self, source: Callable[[], Sequence[CompletionCandidate]]) -> None:
        self._source = source

    def get_completions(self, document: Document, complete_event: object) -> Iterator[Completion]:
        del complete_event
        text = document.text_before_cursor
        if not text.startswith("/") or " " in text:
            return
        for candidate in self._source():
            if candidate.insert.startswith(text):
                yield Completion(
                    candidate.insert,
                    start_position=-len(text),
                    display=candidate.insert,
                    display_meta=candidate.summary,
                )


def _as_candidate(item: CompletionCandidate | str) -> CompletionCandidate:
    """兼容只给命令名的调用方：补全列表的最基本信息就是那一行文本。"""
    return item if isinstance(item, CompletionCandidate) else CompletionCandidate(insert=item)


def _skill_access_label(doc: SkillDocument, reserved: Collection[str]) -> str:
    """``/skills`` 一行里的调用方式：谁能触发、能不能斜杠调用、声明的工具与模式。"""
    if not doc.user_invocable:
        who = "仅模型"
    elif doc.disable_model_invocation:
        who = "仅显式"
    else:
        who = "模型可调用"
    parts = [who]
    if doc.user_invocable and doc.name in reserved:
        parts.append("与命令同名，用 /skill")
    if doc.allowed_tools or doc.permission:
        tools = ", ".join(doc.allowed_tools) or "无"
        mode = doc.permission or "未声明"
        parts.append(f"需工具 [{tools}] 需模式 {mode}")
    return " · ".join(parts)


def _command_completion_bindings() -> KeyBindings:
    """Tab 把补全候选写进输入行，并收起补全菜单。

    ``prompt_toolkit`` 的 ``c-i`` 默认绑到 ``menu-complete``，菜单展开时按 Tab
    会切到下一个候选，连按几次就在命令之间循环。这里改成写入当前高亮候选，未高亮时
    写第一项。菜单还没生成时同步取一次候选，Tab 的效果不依赖后台补全任务是否已经跑完。
    方向键与 Shift+Tab 仍用于移动候选。
    """
    bindings = KeyBindings()

    @bindings.add("c-i")
    def _accept(event: KeyPressEvent) -> None:
        buffer = event.current_buffer
        state = buffer.complete_state
        if state is not None and state.completions:
            index = state.complete_index
            completion = state.completions[index if index is not None else 0]
        else:
            complete_event = CompleteEvent(completion_requested=True)
            matches = list(buffer.completer.get_completions(buffer.document, complete_event))
            if not matches:
                return
            completion = matches[0]
        buffer.apply_completion(completion)

    return bindings


class PromptToolkitInput:
    """交互终端输入：行编辑、历史、命令补全。

    在行首输入 ``/`` 会列出命令候选，按 Tab 把候选写进输入行。
    ``input`` 与 ``output`` 允许传入 ``prompt_toolkit`` 的无头输入输出实现，
    组合根不传时使用真实终端。

    :param commands: 补全候选，可以是一份静态列表，也可以是一个每次按键都调用的
        取值函数。函数形态用于跟随会话变化：``/clear`` 换会话、技能文件新增或删除
        之后，候选要立刻跟着变。
    :param history_path: 历史文件路径。``None`` 表示只在内存里记（测试用）。
    """

    def __init__(
        self,
        *,
        commands: Sequence[CompletionCandidate | str]
        | Callable[[], Sequence[CompletionCandidate]] = (),
        history_path: Path | None = None,
        input: Input | None = None,
        output: Output | None = None,
    ) -> None:
        self._static: tuple[CompletionCandidate, ...] = (
            () if callable(commands) else tuple(_as_candidate(item) for item in commands)
        )
        self._source: Callable[[], Sequence[CompletionCandidate]] | None = (
            commands if callable(commands) else None
        )
        history = FileHistory(str(history_path)) if history_path is not None else InMemoryHistory()
        self._session: PromptSession[str] = PromptSession(
            history=history,
            completer=_CommandCompleter(self._candidates),
            key_bindings=_command_completion_bindings(),
            input=input,
            output=output,
        )

    def bind_source(self, source: Callable[[], Sequence[CompletionCandidate]]) -> None:
        """换成动态取值：组合根在建好 ``Repl`` 之后把候选来源绑回来。"""
        self._source = source

    def _candidates(self) -> Sequence[CompletionCandidate]:
        if self._source is not None:
            return self._source()
        return self._static

    async def read_line(self, prompt: str) -> str | None:
        try:
            return await self._session.prompt_async(prompt)
        except EOFError:
            return None

    def close(self) -> None:
        """``PromptSession`` 没有需要显式释放的资源。"""


# ---------------------------------------------------------------------- 选项


@dataclass(slots=True)
class ReplOptions:
    """REPL 的显示选项。测试固定 ``width=80``、``color=False`` 逐字比对。

    ``color`` 同时决定状态行是否原地更新：非 TTY（``color=False``）时既不染色，
    也不写 ``\r``/``\x1b[K``——重定向到文件时那会变成乱码般的控制字符。
    """

    prompt: str = "braid> "
    width: int = 80
    color: bool = True
    banner: bool = True
    theme: Theme = LIGHT_THEME


class _DurablePresenter:
    """把 Durable 命令输出接到 REPL 的渲染器。"""

    def __init__(self, renderer: StreamRenderer) -> None:
        self._renderer = renderer

    def section(self, title: str) -> None:
        self._renderer.section(title)

    def notice(self, text: str) -> None:
        self._renderer.notice(text)

    def write_line(self, text: str, style: str | None = None) -> None:
        self._renderer.write_line(text, style)

    def error(self, text: str) -> None:
        self._renderer.error(text)

    def markdown(self, text: str) -> None:
        self._renderer.write_line(text)


# ----------------------------------------------------------------------- REPL


class Repl:
    """一次交互会话的输入循环。

    :param session: 初始会话。REPL 不持有它的构造参数，只调公开动作。
    :param build_session: 换会话（``/resume``、``/clear``）时的装配回调。
    :param models: 模型目录，``/model`` 用它列清单与解析名字。
    :param input: 行输入来源。
    :param output: 输出流（渲染器默认写这里）。REPL 没有"协议通道"要保护，
        提示、回答、错误都走同一个流——用户看的是一个连续的画面。
    :param renderer: 外部准备好的渲染器。给了它就用它（组合根要把同一个渲染器
        同时交给 "非交互输入的回显"），否则按 ``options`` 现场造一个。
    :param options: 提示符与显示选项。
    :param clock: 新建会话（``/clear``）时的时间戳来源。与会话同一个时钟，faux 下
        新会话的 header 才能复现。
    :param mcp: MCP 运行时，``/mcp`` 从这里读服务器状态。``None`` 表示这次进程没有
        接任何 MCP 服务器。
    :param subagents: 子代理运行时，``/agents`` 与 ``/tasks`` 从这里读定义与任务状态。
    :param statusline_fields: 底部状态栏显示哪些字段，顺序即显示顺序。
    """

    def __init__(
        self,
        *,
        session: AgentSession,
        build_session: SessionFactory,
        models: Models,
        input: ReplInput,
        output: TextIO | None = None,
        renderer: StreamRenderer | None = None,
        options: ReplOptions | None = None,
        clock: Clock | None = None,
        mcp: McpRuntime | None = None,
        subagents: SubagentRuntime | None = None,
        monitor: StartupMonitor | None = None,
        scheduler: BackgroundScheduler | None = None,
        on_ready: Callable[[], None] | None = None,
        statusline_fields: tuple[str, ...] = DEFAULT_STATUS_FIELDS,
    ) -> None:
        self._session = session
        self._build_session = build_session
        self._models = models
        self._input = input
        self._mcp = mcp
        self._subagents = subagents
        self._monitor = monitor
        self._scheduler = scheduler
        self._on_ready = on_ready
        self._first_turn_marked = False
        self._statusline_fields = tuple(statusline_fields)
        self._out: TextIO = output if output is not None else sys.stdout
        self._options = options if options is not None else ReplOptions()
        self._renderer = (
            renderer
            if renderer is not None
            else StreamRenderer(
                self._out,
                style=RenderStyle(
                    width=self._options.width,
                    color=self._options.color,
                    theme=self._options.theme,
                ),
                live=self._options.color,
            )
        )
        self._clock: Clock = clock if clock is not None else SystemClock()
        self._router = InterruptRouter()
        # 交互输入自己不知道有哪些技能：候选来源绑回 REPL，``/clear`` 换会话后自动跟随。
        if isinstance(self._input, PromptToolkitInput):
            self._input.bind_source(self.completion_candidates)
        self._unsubscribe = session.subscribe(self._on_event)
        self._abort_tasks: list[asyncio.Task[None]] = []
        self._exit_requested = False
        self._sigint_installed = False
        #: 已报过冲突的扩展命令名。冲突只提示一次（见 :meth:`_extension_specs`）。
        self._reported_command_conflicts: set[str] = set()
        #: 上一次 ``/resume`` 列出清单的顺序。序号只在这一次清单里有效。
        self._resume_choices: list[SessionSummary] = []
        #: 已经问过审批的那一版计划。用"版本号 + 提交时间"标识一版：进入规划模式会把
        #: 版本号归零，单看版本号会让第二轮规划的第一版被当成"已经问过"。
        #: 恢复出来的待批计划不主动再问，用户可以用 ``/plan approve`` 补上。
        state = session.plan_mode.state if session.plan_mode is not None else None
        self._plan_prompted: tuple[int, str | None] | None = (
            (state.revision, state.updated_at) if state is not None and state.has_plan else None
        )

    # ------------------------------------------------------------ 只读状态

    @property
    def session(self) -> AgentSession:
        """当前会话。换会话后指向新的那个。"""
        return self._session

    @property
    def renderer(self) -> StreamRenderer:
        """唯一的输出出口。测试用它读渲染结果。"""
        return self._renderer

    @property
    def interrupt_router(self) -> InterruptRouter:
        """Ctrl+C 状态机，供测试与将来的键绑定使用。"""
        return self._router

    # ---------------------------------------------------------------- 主循环

    async def run(self, initial: str | None = None) -> int:
        """跑到 EOF / ``/quit`` / 空闲 Ctrl+C。正常退出返回 0。

        ``SIGTERM`` / ``SIGHUP`` 不走返回值：收尾做完直接结束进程（见
        :meth:`_on_termination`）。

        :param initial: 启动时先发的一句话（``--repl "问题"`` 用）。
        """
        # 先装信号处理器再打 banner：banner 一出现，调用方（进程管理器、测试）就可能
        # 认为"进程已经起来了"并直接投递 SIGTERM。
        termination = TerminationHandler()
        termination.install()
        watcher = (
            asyncio.create_task(self._on_termination(termination))
            if termination.installed
            else None
        )
        self._show_banner()
        self._print_history()
        if self._monitor is not None:
            self._monitor.mark("repl_ready")
        if self._on_ready is not None:
            self._on_ready()
        try:
            if initial:
                await self._turn(initial)
            while not self._exit_requested:
                self._renderer.end_footer()
                # 每次读输入前刷新一次技能快照：用户常常是"刚写好一份 SKILL.md，
                # 回来敲 / 看补全里有没有"。一次目录扫描，不是每次按键。
                self._refresh_skill_snapshot()
                try:
                    line = await self._input.read_line(self._options.prompt)
                except KeyboardInterrupt:
                    # 空闲 Ctrl+C：prompt_toolkit 把键转成 KeyboardInterrupt。
                    self._renderer.notice("再见")
                    break
                if line is None:
                    break
                text = line.strip()
                if not text:
                    continue
                if text.startswith("/"):
                    try:
                        command = parse_slash_command(text, self._command_specs())
                    except CommandError as exc:
                        # 认不出的命令不能退化成"把 /xxx 当提问发给模型"。
                        self._renderer.error(str(exc))
                        continue
                    assert command is not None
                    if not await self._handle_command(command):
                        break
                    continue
                await self._turn(text)
        finally:
            if watcher is not None:
                watcher.cancel()
                await asyncio.gather(watcher, return_exceptions=True)
            termination.close()
            await self._shutdown()
        return 0

    async def _on_termination(self, handler: TerminationHandler) -> None:
        """``SIGTERM`` / ``SIGHUP``：收尾，然后结束进程。

        ``_shutdown()`` 里的 ``dispose()`` 会取消在跑的 run 并等它把 ``aborted``
        写进会话文件。这里不额外调 ``abort()``：``dispose`` 做的正是同一件事。

        为什么不在 ``run()`` 里返回退出码：此刻主协程停在 ``read_line`` 上，而它
        没有"取消"这个动作可以等——``prompt_toolkit`` 在读键盘，管道的 ``readline``
        阻塞在一条不会再来的数据上。收尾本身与另外两种模式共用同一个函数。
        """
        signum = await handler.wait()
        self._exit_requested = True
        self._renderer.notice(f"收到 {handler.signal_name}，正在收尾")
        await self._shutdown()
        exit_process(exit_code_for(signum))

    async def _turn(self, text: str, *, skill: tuple[str, str] | None = None) -> None:
        """跑一次 prompt。异常在这里收口，绝不让 traceback 冲出 REPL。

        回合结束后如果规划模式里刚提交了一份待批计划，紧接着问用户批不批：
        审批要切权限模式，只能发生在两次 run 之间。

        :param skill: 非 ``None`` 时这一轮由 ``/<技能名>`` 发起：正文由会话层装进
            待发消息，走同一套中断、状态行与收尾逻辑。
        """
        self._router.begin()
        self._install_interrupt()
        if not self._first_turn_marked:
            self._first_turn_marked = True
            if self._monitor is not None:
                self._monitor.mark("first_turn_start")
        ticker = self._start_status_ticker()
        try:
            if skill is None:
                await self._session.prompt(text)
            else:
                await self._session.invoke_skill(*skill)
            await self._ask_plan_decision()
        except BrokenPipeError:
            # 输出没人读了：这不是"这一轮失败"，继续跑只会白花模型请求。
            raise
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # 交互界面必须把失败变成一行提示，不能吐 traceback
            self._renderer.error(str(exc) or type(exc).__name__)
        finally:
            await self._stop_status_ticker(ticker)
            self._remove_interrupt()
            self._router.end()
            await self._drain_aborts()

    def _start_status_ticker(self) -> asyncio.Task[None] | None:
        """工具运行期间按固定节拍推进状态行的 spinner。

        渲染器只消费事件，自己不读时钟。没有这个节拍，一个跑了 30 秒的 ``bash``
        会停在同一个帧上，看起来像卡死。非交互终端不写状态行，也就不必起任务。
        """
        if not self._renderer.live:
            return None

        async def tick() -> None:
            while True:
                await asyncio.sleep(STATUS_TICK_SECONDS)
                self._renderer.tick()

        return asyncio.create_task(tick())

    async def _stop_status_ticker(self, ticker: asyncio.Task[None] | None) -> None:
        if ticker is None:
            return
        ticker.cancel()
        await asyncio.gather(ticker, return_exceptions=True)

    # ------------------------------------------------------------ 事件转发

    def _on_event(self, event: SessionEvent) -> None:
        """会话事件 → 渲染器；事件输出后重画底部状态行。

        状态行放在 ``handle`` 之后：``message_end`` 的渲染会先收尾流式文本，
        顺序反了会把状态行插进半句回答里。状态行文本未变且仍停在最后一行时，
        渲染器直接复用，不为每个 delta 重复写控制序列。
        """
        self._renderer.handle(event)
        self._renderer.status_line(self._status_line_text())

    # ------------------------------------------------------------ 权限批准

    async def request_approval(
        self, prompt: PermissionPrompt, signal: CancelToken | None
    ) -> ApprovalAnswer:
        """权限引擎的交互通道：读一行输入，把三个选项折成批准范围。

        工具执行期间主循环没有在读 stdin，所以这里可以用同一个 ``ReplInput``。
        Agent 循环的并行预检是串行的，不会出现两次询问抢同一行输入。
        提示文本由渲染器写出，``read_line`` 的 prompt 留空：两种输入实现因此
        都只显示一次问题。
        """
        del signal
        self._renderer.section("权限请求")
        for line in prompt_lines(prompt):
            self._renderer.notice(line)
        options = "y=一次 / s=本会话"
        if "project" in prompt.options:
            options += " / p=写入项目规则"
        self._renderer.notice(f"允许？[{options} / n=拒绝]")
        answer = await self._input.read_line("")
        text = (answer or "").strip().lower()
        if text in ("y", "yes"):
            return ApprovalAnswer(scope="once")
        if text in ("s", "session"):
            return ApprovalAnswer(scope="session")
        if text in ("p", "project") and "project" in prompt.options:
            return ApprovalAnswer(scope="project")
        return ApprovalAnswer(scope="deny", note="用户在终端拒绝")

    async def request_question(
        self, request: QuestionRequest, signal: CancelToken | None
    ) -> QuestionAnswer:
        """提问工具的交互通道：列出选项，读一行输入。

        与 :meth:`request_approval` 同一条规则：工具执行期间主循环没有在读 stdin，
        这里可以用同一个 ``ReplInput``；循环的并行预检是串行的，不会出现两次提问
        抢同一行输入。

        解析规则刻意保守：

        - **全部是合法序号** → 按选项回答。多选时重复序号只算一次，单选只取第一个；
        - **其余任何输入** → 原样作为补充文本回答（用户打字比迁就格式重要）；
        - **空行 / ``n`` / ``取消``** → 取消。工具会把它折成 ``is_error`` 结果，
          并提示模型改用默认假设。
        """
        del signal
        self._renderer.section("提问")
        if request.header:
            self._renderer.notice(request.header)
        self._renderer.write_line(request.question)
        for index, option in enumerate(request.options, start=1):
            line = f"  {index}. {option.label}"
            if option.description:
                line += f"（{option.description}）"
            self._renderer.write_line(line, "dim")
        if request.options:
            mode = "可多选（逗号分隔序号）" if request.multiple else "单选"
            self._renderer.notice(f"输入序号（{mode}）、直接输入文字回答；回车或 n 取消")
        else:
            self._renderer.notice("直接输入回答；回车取消")
        answer = await self._input.read_line("")
        text = (answer or "").strip()
        if not text or text.lower() in ("n", "no", "skip", "取消"):
            return QuestionAnswer(cancelled=True)
        tokens = [token for token in re.split(r"[,，、\s]+", text) if token]
        if tokens and all(token.isdigit() for token in tokens):
            values = [int(token) for token in tokens]
            if all(1 <= value <= len(request.options) for value in values):
                if not request.multiple:
                    values = values[:1]
                selected: list[str] = []
                for value in values:
                    label = request.options[value - 1].label
                    if label not in selected:
                        selected.append(label)
                return QuestionAnswer(selected=tuple(selected))
        return QuestionAnswer(custom=text)

    # -------------------------------------------------------------- 命令

    async def _handle_command(self, command: SlashCommand) -> bool:
        """执行一条命令。返回是否继续循环（``/quit`` 返回 ``False``）。"""
        reserved = reserved_spec(command.name)
        if reserved is not None:
            self._cmd_reserved(reserved)
            return True
        match command.name:
            case "help":
                self._cmd_help()
            case "model":
                await self._cmd_model(command.args)
            case "models":
                self._show_catalog()
            case "mcp":
                await self._cmd_mcp(command.args)
            case "monitor":
                self._cmd_monitor(command.args)
            case "status":
                await self._cmd_status()
            case "context":
                self._cmd_context()
            case "memory":
                await self._cmd_memory(command.args)
            case "statusline":
                self._cmd_statusline(command.args)
            case "init":
                await self._cmd_init()
            case "compact":
                await self._cmd_compact(command.args)
            case "resume":
                await self._cmd_resume(command.args)
            case "clear":
                await self._cmd_clear()
            case "branch":
                await self._cmd_branch(command.args)
            case "rewind":
                await self._cmd_rewind(command.args)
            case "export":
                self._cmd_export(command.args)
            case "effort":
                await self._cmd_effort(command.args)
            case "undo":
                await self._cmd_undo()
            case "redo":
                await self._cmd_redo()
            case "diff":
                await self._cmd_diff(command.args)
            case "commit":
                await self._cmd_commit(command.args)
            case "worktree":
                await self._cmd_worktree(command.args)
            case "git":
                await self._cmd_git(command.args)
            case "hooks":
                self._cmd_hooks()
            case "plan":
                await self._cmd_plan(command.args)
            case "agents":
                await self._cmd_agents(command.args)
            case "tasks":
                await self._cmd_tasks(command.args)
            case "background":
                await self._cmd_background(command.args)
            case "skills":
                self._cmd_skills(command.args)
            case "skill":
                await self._cmd_skill(command.args)
            case "permission":
                self._cmd_permissions(command.args)
            case "permission-mode":
                await self._cmd_permission_mode(command.args)
            case "permission-rules":
                await self._cmd_permission_rules(command.args)
            case "sandbox":
                self._cmd_sandbox()
            case "quit":
                self._renderer.notice("再见")
                return False
            case _:
                # 内建命令是白名单，其余只可能是扩展命令或技能命令。命令表在解析时
                # 已经确认过存在，这里查不到说明扩展在解析与分发之间被卸载了。
                if command.name in self._skill_specs():
                    await self._invoke_skill(command.name, command.args)
                else:
                    await self._run_extension_command(command)
        return True

    def _cmd_reserved(self, spec: CommandSpec) -> None:
        """预留接口统一说明依赖，用户能直接看出这条命令还缺哪一层能力。"""
        self._renderer.notice(f"/{spec.name} 只保留指令接口：{spec.note}")

    async def _cmd_plan(self, args: str) -> None:
        """``/plan``：进入规划模式、查看状态、批准或退出。

        无参数进入规划模式（已在模式内则显示状态）；``show`` 只看不切；``off`` 退出；
        ``approve`` 批准待批计划并在下一轮开始实施；其余文本作为本次规划的目标。
        """
        mode = self._session.plan_mode
        if mode is None:
            self._renderer.notice(
                "本次运行没有装配规划模式（需要权限引擎与计划存储）；"
                "只读审阅可先切换 default 模式，再进入 /plan"
            )
            return
        text = args.strip()
        head = text.partition(" ")[0]
        action = head.lower()
        if action in ("off", "exit", "quit"):
            await self._leave_plan_mode()
            return
        if action in ("approve", "ok"):
            await self._approve_plan()
            return
        if action == "show":
            self._show_plan_mode()
            return
        if text:
            state = await self._session.enter_plan_mode(text)
            self._renderer.section("规划模式")
            self._renderer.notice(
                f"已进入规划模式（只读）：{state.goal}。只读探索之后用 submit_plan 提交计划。"
            )
            await self._turn(text)
            return
        if mode.active:
            self._show_plan_mode()
            return
        await self._session.enter_plan_mode("")
        self._renderer.section("规划模式")
        self._renderer.notice(
            "已进入规划模式（只读）。接下来的消息由只读探索与计划产出构成；"
            "用 /plan off 退出，用 /plan approve 批准计划。"
        )

    async def _leave_plan_mode(self) -> None:
        mode = self._session.plan_mode
        assert mode is not None
        if not mode.active and not mode.state.has_plan:
            self._renderer.notice("当前不在规划模式")
            return
        state = await self._session.leave_plan_mode()
        self._renderer.notice(f"已退出规划模式，只读限制恢复为 {state.restore_mode}")

    async def _approve_plan(self) -> None:
        mode = self._session.plan_mode
        assert mode is not None
        state = mode.state
        if not state.has_plan:
            self._renderer.error("还没有可批准的计划：先让模型用 submit_plan 提交一份")
            return
        approved = await self._session.approve_plan()
        self._renderer.notice(
            f"已批准第 {approved.revision} 版计划，只读限制恢复为 {approved.restore_mode}；"
            "开始实施。"
        )
        await self._turn("计划已获批准，按计划开始实施。")

    def _show_plan_mode(self) -> None:
        """把模式、计划正文与步骤表一起显示出来。"""
        mode = self._session.plan_mode
        assert mode is not None
        state = mode.state
        self._renderer.section("规划模式")
        if not state.active and not state.has_plan:
            self._renderer.notice("当前不在规划模式。用 /plan 进入，或 /plan <目标> 带目标进入")
        elif state.active:
            goal = state.goal or "（未指定目标）"
            pending = "等待批准" if state.has_plan else "还没有提交计划"
            self._renderer.notice(
                f"状态：规划中（只读）· 目标 {goal} · 第 {state.revision} 版 · {pending}"
            )
        else:
            label = "已批准" if state.approved else "未批准"
            self._renderer.notice(f"状态：已退出规划模式 · 第 {state.revision} 版计划{label}")
        if state.has_plan:
            self._renderer.section(f"实施计划（第 {state.revision} 版）")
            for line in state.plan.splitlines():
                self._renderer.write_line(line)
        plan = self._session.plan
        if plan is not None and not plan.state.is_empty:
            steps = plan.state
            self._renderer.section("执行步骤")
            self._renderer.notice(
                f"第 {steps.revision} 版 · {steps.completed}/{steps.total} 完成 · "
                f"更新于 {steps.updated_at or '未知时间'}"
            )
            for line in steps.lines():
                self._renderer.write_line("  " + line)

    async def _ask_plan_decision(self) -> None:
        """回合结束后审批刚提交的计划。

        审批放在回合边界而不是工具执行中：批准会退出规划模式，而系统提示词里的规划
        段落按回合计算，同一次 run 里换模式会让提示词与权限打架。放在这里之后，
        批准后的下一轮拿到的是已批准计划与正常权限。

        用户按 Ctrl+C 或关闭输入时不改变任何状态：计划仍然待批，``/plan approve``
        随时可以补上。
        """
        mode = self._session.plan_mode
        if mode is None:
            return
        state = mode.state
        if not state.active or not state.has_plan:
            return
        key = (state.revision, state.updated_at)
        if key == self._plan_prompted:
            return
        self._plan_prompted = key
        request = QuestionRequest(
            question="以上计划是否批准？",
            header=f"实施计划（第 {state.revision} 版）",
            options=(
                QuestionOption(label=PLAN_APPROVAL_APPROVE, description="退出规划模式并开始实施"),
                QuestionOption(
                    label=PLAN_APPROVAL_REVISE, description="保持规划模式，说明要改什么"
                ),
                QuestionOption(label=PLAN_APPROVAL_EXIT, description="不执行这份计划"),
            ),
        )
        try:
            answer = await self.request_question(request, None)
        except KeyboardInterrupt:
            self._renderer.notice("计划保持待批状态；用 /plan approve 或继续说明修改意见")
            return
        if answer.cancelled:
            self._renderer.notice("计划保持待批状态；用 /plan approve 或继续说明修改意见")
            return
        intent = plan_command_intent(answer.custom)
        if intent == "approve" or PLAN_APPROVAL_APPROVE in answer.selected:
            approved = await self._session.approve_plan()
            self._renderer.notice(
                f"已批准第 {approved.revision} 版计划，只读限制恢复为 {approved.restore_mode}。"
            )
            await self._turn("计划已获批准，按计划开始实施。")
            return
        if intent == "off" or PLAN_APPROVAL_EXIT in answer.selected:
            await self._leave_plan_mode()
            return
        if answer.custom.strip().startswith("/"):
            # 审批提示不是命令提示符：/quit 之类的命令不能当成"修改意见"回给模型。
            self._renderer.notice(
                "审批提示只接受序号或修改意见；命令请在提示符下执行（计划保持待批）"
            )
            return
        note = answer.custom.strip()
        if not note:
            # 选了"继续修改"却没写要求：再问一句，让意见成为下一轮的输入，
            # 而不是让模型凭猜去改。
            followup = await self.request_question(
                QuestionRequest(question="要改什么？", header="计划修改意见", options=()), None
            )
            note = followup.custom.strip()
            if followup.cancelled or not note:
                self._renderer.notice("保持规划模式；直接说出要改什么，或输入 /plan off 退出")
                return
        await mode.revise()
        await self._turn(f"计划需要修改：{note}")

    def _definition_lines(self) -> list[str]:
        runtime = self._subagents
        if runtime is None:
            return []
        lines: list[str] = []
        for spec in runtime.specs():
            tools = "继承父会话" if spec.tools is None else (", ".join(spec.tools) or "无工具")
            permission = spec.permission_label or spec.permission_mode or "inherit"
            label = f"{spec.name} · {tools} · {permission}"
            model = f" · 模型 {spec.model}" if spec.model is not None else ""
            lines.append(f"  {label}{model}\n    {spec.description}\n    来源 {spec.source}")
            extras: list[str] = []
            if spec.disallowed_tools:
                extras.append("排除 " + ", ".join(spec.disallowed_tools))
            if spec.skills:
                extras.append("预加载技能 " + ", ".join(spec.skills))
            if spec.memory != "none":
                extras.append(f"记忆 {spec.memory}（接口）")
            if spec.mcp_servers:
                extras.append("MCP " + ", ".join(spec.mcp_servers) + "（接口）")
            if spec.isolation != "inherit":
                extras.append(f"隔离 {spec.isolation}")
            if spec.hooks:
                extras.append(f"Hooks {len(spec.hooks)} 个（接口）")
            extras.append(f"轮次上限 {spec.max_turns}")
            lines.append("    " + " · ".join(extras))
        return lines

    def _task_lines(self) -> list[str]:
        runtime = self._subagents
        if runtime is None:
            return []
        lines: list[str] = []
        for task in runtime.registry.tasks():
            lines.append("  " + task.one_line())
            if task.worktree:
                lines.append(f"    工作树：{task.worktree}（分支 {task.branch or '未知'}）")
            if task.session_file:
                lines.append(f"    子会话：{task.session_file}")
        return lines

    async def _cmd_tasks(self, args: str = "") -> None:
        """任务清单与任务管理：查看、取消、追加消息、清理已结束记录。"""
        runtime = self._subagents
        if runtime is None:
            self._renderer.notice("本次运行没有装配子代理运行时，/tasks 不可用")
            return
        text = args.strip()
        if text and text != "list":
            await self._task_action(runtime, text)
            return
        lines = self._task_lines()
        settings = runtime.settings
        self._renderer.section("子代理任务")
        self._renderer.notice(
            f"嵌套上限 {settings.max_depth} 层 · 并发上限 {settings.max_concurrent}"
            f"（后台 {settings.max_background}） · 单任务超时 {settings.timeout_seconds:g} 秒"
        )
        if not lines:
            self._renderer.notice("还没有派生过子代理")
            return
        for line in lines:
            self._renderer.write_line(line)
        self._renderer.notice(
            "用 /tasks show <任务号> 看完整结果，cancel 取消，send 追加消息，clear 清理已结束记录"
        )

    async def _task_action(self, runtime: SubagentRuntime, text: str) -> None:
        """``/tasks`` 的子命令。任务号本身等于 ``show``。"""
        command, _, rest = text.partition(" ")
        rest = rest.strip()
        if command == "show" or (command not in ("cancel", "send", "clear") and not rest):
            task = runtime.registry.get(command if command != "show" else rest)
            if task is None:
                self._renderer.error(f"没有任务 {rest or command}；用 /tasks 查看任务号")
                return
            self._renderer.section(f"子代理任务 {task.id}")
            for line in task.result_text().splitlines():
                self._renderer.write_line(line)
            return
        if command == "cancel":
            self._renderer.notice(runtime.cancel(rest))
            return
        if command == "send":
            task_id, _, message = rest.partition(" ")
            if not task_id or not message.strip():
                self._renderer.error("用法：/tasks send <任务号> <消息>")
                return
            self._renderer.notice(await runtime.send(task_id, message.strip()))
            return
        if command == "clear":
            removed = runtime.clear_finished()
            if removed:
                self._renderer.notice(f"已清理 {len(removed)} 条已结束的任务：{', '.join(removed)}")
            else:
                self._renderer.notice("没有可清理的已结束任务")
            return
        self._renderer.error(
            "用法：/tasks [list|show <任务号>|cancel <任务号>|send <任务号> <消息>|clear]"
        )

    async def _cmd_agents(self, args: str) -> None:
        """``/agents`` 看定义与任务；支持重载、创建与切换到子会话。"""
        runtime = self._subagents
        if runtime is None:
            self._renderer.notice("本次运行没有装配子代理运行时，/agents 不可用")
            return
        text = args.strip()
        if text.startswith("switch "):
            await self._switch_to_child(text[len("switch ") :].strip())
            return
        if text.startswith("create "):
            self._create_agent_definition(text[len("create ") :].strip())
            return
        if text == "reload":
            try:
                scan = runtime.reload()
            except RuntimeError as exc:
                self._renderer.error(str(exc))
                return
            self._renderer.notice(
                f"已重新扫描子代理定义，共 {len(scan.specs)} 个；运行中的任务不受影响"
            )
            self._show_definition_list(runtime)
            return
        if text.startswith("show "):
            text = text[len("show ") :].strip()
        if text and text not in ("list", "reload"):
            task = runtime.registry.get(text)
            if task is None:
                self._renderer.error(f"没有任务 {text}；用 /tasks 查看任务号")
                return
            self._renderer.section(f"子代理任务 {task.id}")
            for line in task.result_text().splitlines():
                self._renderer.write_line(line)
            return

        self._show_definition_list(runtime)

    def _show_definition_list(self, runtime: SubagentRuntime) -> None:
        self._renderer.section("可用子代理")
        for line in self._definition_lines():
            self._renderer.write_line(line)
        issues = runtime.definition_diagnostics
        if issues:
            self._renderer.section("定义问题")
            for issue in issues:
                self._renderer.notice(f"{issue.path}: {issue.message}")
        settings = runtime.settings
        self._renderer.notice(
            f"嵌套上限 {settings.max_depth} 层 · 并发上限 {settings.max_concurrent}"
            f"（后台 {settings.max_background}） · 单任务超时 {settings.timeout_seconds:g} 秒"
        )
        tasks = self._task_lines()
        self._renderer.section("任务")
        if not tasks:
            self._renderer.notice(
                "还没有派生过子代理；模型用 task 工具派生，/tasks 查状态，/background 分离整个会话"
            )
            return
        for line in tasks:
            self._renderer.write_line(line)
        self._renderer.notice(
            "用 /agents <任务号> 看完整结果；/agents switch <会话文件> 切换过去；"
            "/agents create <名字> 生成项目级定义"
        )

    def _create_agent_definition(self, name: str) -> None:
        """在项目的 ``.braid/agents/`` 下生成一份 YAML 定义模板，不覆盖已有文件。"""
        if not is_valid_agent_name(name):
            self._renderer.error("名字只能用小写字母、数字、下划线与连字符，且以字母开头")
            return
        from braid_coding_agent.config import PROJECT_CONFIG_DIR

        directory = Path(self._session.session.get_cwd()) / PROJECT_CONFIG_DIR / "agents"
        path = directory / f"{name}.md"
        if path.exists():
            self._renderer.error(f"{path} 已经存在；直接编辑它，或换一个名字")
            return
        directory.mkdir(parents=True, exist_ok=True)
        path.write_text(agent_template(name), encoding="utf-8")
        self._renderer.notice(f"已创建子代理定义 {path}")
        self._renderer.notice("编辑 frontmatter 与正文后执行 /agents reload，之后模型就能派生它")

    async def _cmd_background(self, args: str) -> None:
        """``/background``：把当前会话克隆成一份后台 Agent 继续干活。"""
        runtime = self._subagents
        if runtime is None:
            self._renderer.notice("本次运行没有装配子代理运行时，/background 不可用")
            return
        prompt = args.strip()
        if not prompt:
            self._renderer.error(
                "用法：/background <任务描述>；会把当前会话的完整转录克隆到后台继续执行"
            )
            return

        async def notify(task: SubagentTask) -> None:
            if self._session.is_disposed:
                return
            await self._session.follow_up(
                f"[后台会话结果 · {task.id}]\n{task.result_text()}\n请把结果汇总给用户。"
            )

        try:
            task = await runtime.start_detached(session=self._session, prompt=prompt, notify=notify)
        except (RuntimeError, ValueError) as exc:
            self._renderer.error(str(exc))
            return
        self._renderer.notice(
            f"后台会话 {task.id} 已启动，子会话文件 {task.session_file or '准备中'}"
        )
        self._renderer.notice(
            "它拥有当前转录的副本，与当前会话共享工作目录；完成时结果会作为排队消息注入，"
            "下次提问后模型能读到。用 /tasks 查看状态"
        )

    async def _switch_to_child(self, raw: str) -> None:
        """把当前会话换成子代理的会话文件，便于直接读它的完整转录。"""
        if not raw:
            self._renderer.error("/agents switch 需要子会话文件路径")
            return
        path = os.path.expanduser(raw)
        if not Path(path).exists():
            self._renderer.error(f"会话文件不存在：{raw}")
            return
        try:
            manager = SessionManager.open(path)
        except SessionLockedError as exc:
            self._renderer.error(str(exc))
            return
        except (OSError, ValueError) as exc:
            self._renderer.error(f"无法打开会话 {raw}：{exc}")
            return
        await self._switch_session(manager)

    def _cmd_skills(self, args: str = "") -> None:
        """列出已发现的技能：名字、来源、调用方式、说明与文件路径。

        可选参数按名字或说明做子串过滤，技能多了以后不用翻整页。读取前先刷新一次
        快照：用户常常是"刚写好一份 SKILL.md，回来看看有没有认出来"。
        """
        loader = self._session.skills_loader
        self._renderer.section("技能")
        if loader is None:
            self._renderer.notice("本次运行没有装配 Skills")
            return
        loader.refresh()
        docs = loader.documents
        if not docs:
            self._renderer.notice(
                "没有发现技能：在 ~/.braid/skills/<名字>/SKILL.md 或 "
                "<项目>/.braid/skills/<名字>/SKILL.md 放一份即可"
            )
            return
        keyword = args.strip().lower()
        shown = [
            doc
            for doc in docs
            if not keyword or keyword in doc.name or keyword in doc.description.lower()
        ]
        reserved = self._reserved_command_names()
        for doc in shown:
            self._renderer.write_line(
                f"{doc.name} [{doc.source}] {_skill_access_label(doc, reserved)}", "user"
            )
            self._renderer.write_line(f"  {doc.description}", "dim")
            self._renderer.write_line(f"  {doc.file_path}", "dim")
        if shown and not keyword:
            self._renderer.notice(
                f"共 {len(docs)} 个技能：用 /<名字> 直接调用，或 /skill <名字> 只加载正文"
            )
        elif not shown:
            self._renderer.notice(f"没有匹配 {args.strip()!r} 的技能")
        for warning in loader.diagnostics:
            role = "err" if warning.kind == "collision" else "warn"
            self._renderer.write_line(f"{warning.kind}: {warning.message}", role)

    async def _cmd_skill(self, args: str) -> None:
        """显式加载一个技能的正文到上下文；``disable-model-invocation`` 的技能只能这样加载。"""
        name = args.strip()
        if not name:
            self._renderer.error("用法：/skill <name>（用 /skills 查看名字）")
            return
        try:
            doc = self._session.load_skill(name)
        except (RuntimeError, ValueError, PermissionError) as exc:
            self._renderer.error(str(exc))
            return
        self._renderer.notice(f"已加载技能 {doc.name}（{doc.file_path}），下一回合模型可见")

    async def _invoke_skill(self, name: str, args: str) -> None:
        """``/<技能名>``：加载正文并立刻跑一次 run，参数作为这次调用的要求。"""
        self._renderer.notice(f"调用技能 {name}" + (f"（{args}）" if args else ""))
        await self._turn(args, skill=(name, args))

    def _cmd_permissions(self, args: str) -> None:
        """``/permission``：查看状态、切换模式、管理规则与项目信任。"""
        engine = self._session.permission_engine
        if engine is None:
            self._renderer.notice("本次运行没有装配权限引擎")
            return
        try:
            command = parse_permission_command(args)
        except PermissionCommandError as exc:
            self._renderer.error(str(exc))
            return
        result = execute_permission_command(command, engine)
        for role, text in result.lines:
            if role == "error":
                self._renderer.error(text)
            elif role == "notice":
                self._renderer.notice(text)
            elif role == "dim":
                self._renderer.write_line(text, "dim")
            else:
                self._renderer.write_line(text)

    async def _cmd_permission_mode(self, args: str) -> None:
        """``/permission-mode``：无参数时给出编号选择，带参数时直接切换。"""
        text = args.strip()
        if text:
            self._cmd_permissions(f"mode {text}")
            return
        engine = self._session.permission_engine
        if engine is None:
            self._renderer.notice("本次运行没有装配权限引擎")
            return
        current = engine.settings.mode
        self._renderer.section("选择权限模式")
        for index, mode in enumerate(PERMISSION_MODES, start=1):
            marker = "（当前）" if mode == current else ""
            self._renderer.write_line(f"  {index}. {mode}{marker} — {mode_label(mode)}")
        self._renderer.notice(f"输入序号或模式名选择；回车保持当前模式 {current}")
        raw = await self._input.read_line("")
        if raw is None:
            self._renderer.notice("已取消，权限模式保持不变")
            return
        answer = raw.strip()
        if not answer:
            self._renderer.notice(f"权限模式保持为 {current}")
            return
        selected: PermissionMode
        if answer.isdigit():
            index = int(answer)
            if not 1 <= index <= len(PERMISSION_MODES):
                self._renderer.error(f"序号要在 1 到 {len(PERMISSION_MODES)} 之间，收到：{index}")
                return
            selected = PERMISSION_MODES[index - 1]
        else:
            selected_by_name: PermissionMode | None = None
            for mode in PERMISSION_MODES:
                if mode == answer:
                    selected_by_name = mode
                    break
            if selected_by_name is None:
                self._renderer.error(
                    f"未知权限模式：{answer}（可用：{' / '.join(PERMISSION_MODES)}）"
                )
                return
            selected = selected_by_name
        self._cmd_permissions(f"mode {selected}")

    async def _cmd_permission_rules(self, args: str) -> None:
        """``/permission-rules``：进入三类规则面板，或直接执行一条面板命令。"""
        engine = self._session.permission_engine
        if engine is None:
            self._renderer.notice("本次运行没有装配权限引擎")
            return
        panel = PermissionRulesPanel(engine)
        if args.strip():
            try:
                panel.command(args)
            except PermissionRulesError as exc:
                self._renderer.error(str(exc))
                return
            self._render_panel(panel)
            return

        self._renderer.section("权限规则")
        while True:
            self._render_panel(panel, capacity=20)
            line = await self._input.read_line("规则> ")
            if line is None:
                return
            text = line.strip()
            if not text:
                continue
            if text.startswith("/"):
                try:
                    command = parse_slash_command(text, self._command_specs())
                except CommandError as exc:
                    self._renderer.error(str(exc))
                    continue
                assert command is not None
                if not await self._handle_command(command):
                    self._exit_requested = True
                return
            if text.lower() in ("q", "quit", "exit"):
                return
            try:
                panel.command(text)
            except PermissionRulesError as exc:
                self._renderer.error(str(exc))

    def _render_panel(self, panel: PermissionRulesPanel, *, capacity: int = 12) -> None:
        view = panel.view(capacity)
        self._renderer.notice(view.title)
        for line in view.lines:
            self._renderer.write_line(line)
        self._renderer.write_line(view.hint, "dim")
        if view.message:
            self._renderer.notice(view.message)

    def _cmd_sandbox(self) -> None:
        """展示命令执行的技术边界：模式、后端、网络策略与最近的拒绝记录。

        这是唯一一处用户能直接看到「刚才那条 ``curl`` 为什么失败」的地方：权限引擎的
        拒绝进的是工具结果，沙箱的拒绝只有代理知道，``/sandbox`` 把两边都摊开。
        """
        sandbox = self._session.sandbox
        self._renderer.section("沙箱")
        if sandbox is None or sandbox.info.mode == "off":
            self._renderer.notice('未启用：bash 以当前用户权限运行（sandbox.mode = "off"）')
            self._renderer.notice(
                "启用：--sandbox workspace-write，或在 settings.json 里写 sandbox.mode"
            )
            return
        info = sandbox.info
        self._renderer.notice(info.summary())
        if info.note is not None:
            self._renderer.notice(f"注意：{info.note}")
        policy = sandbox.policy
        if policy is not None:
            allow = "、".join(policy.allow) if policy.allow else "（空，按放行处理）"
            deny = "、".join(policy.deny) if policy.deny else "（无）"
            self._renderer.notice(f"允许域名：{allow}")
            self._renderer.notice(f"拒绝域名：{deny}")
        denials = sandbox.take_denials()
        if not denials:
            self._renderer.notice("最近没有被拒绝的出站请求")
            return
        for denial in denials:
            self._renderer.write_line(
                f"{denial.method} {denial.host}:{denial.port} · {denial.reason}", "err"
            )

    async def _run_extension_command(self, command: SlashCommand) -> None:
        """跑一条扩展命令。异常收成一行提示：命令失败不该中断 REPL。"""
        extensions = self._session.extensions
        registered = None if extensions is None else extensions.commands().get(command.name)
        if registered is None:
            self._renderer.error(f"命令 /{command.name} 已不可用（扩展可能已卸载）")
            return
        try:
            result = registered.handler(command.args)
            if inspect.isawaitable(result):
                await result
        except Exception as exc:  # 交互界面必须把失败变成一行提示，不能吐 traceback
            self._renderer.error(f"/{command.name} 失败：{exc}")

    def _extension_specs(self) -> dict[str, CommandSpec]:
        """扩展注册的命令，转成解析表需要的形状。

        内建命令与别名优先：扩展不能遮蔽 ``/help``。冲突只报一次——每次敲命令都
        提醒一遍会把终端刷满。
        """
        extensions = self._session.extensions
        if extensions is None:
            return {}
        taken = {spec.name for spec in SPECS} | set(ALIASES)
        specs: dict[str, CommandSpec] = {}
        for name, registered in extensions.commands().items():
            if name in taken:
                if name not in self._reported_command_conflicts:
                    self._reported_command_conflicts.add(name)
                    self._renderer.error(f"扩展命令 /{name} 与内建命令同名，已忽略")
                continue
            specs[name] = CommandSpec(
                name=name,
                usage=registered.usage,
                summary=registered.description or "（扩展命令）",
                takes_args=True,
            )
        return specs

    def _refresh_skill_snapshot(self) -> None:
        """读输入前对齐一次磁盘：补全与 ``/<名字>`` 用的是同一份快照。"""
        loader = self._session.skills_loader
        if loader is not None:
            loader.refresh()

    def _reserved_command_names(self) -> set[str]:
        """内建命令、别名与扩展命令占用的名字。技能不能占用它们。"""
        taken = {spec.name for spec in SPECS} | set(ALIASES)
        extensions = self._session.extensions
        if extensions is not None:
            taken |= set(extensions.commands())
        return taken

    def _skill_specs(self) -> dict[str, CommandSpec]:
        """技能注册成的斜杠命令。同名冲突报一次，技能本身仍可用 ``skill`` 工具加载。"""
        loader = self._session.skills_loader
        reserved = self._reserved_command_names()
        for name in conflicting_skill_names(loader, reserved):
            if name not in self._reported_command_conflicts:
                self._reported_command_conflicts.add(name)
                self._renderer.error(
                    f"技能 {name!r} 与已有命令同名，不能作为 /{name} 调用；改用 /skill {name}"
                )
        return skill_specs(loader, reserved)

    def _command_specs(self) -> dict[str, CommandSpec]:
        """解析用的扩展表：扩展命令与技能命令。两者不可能同名（技能已排除占用名）。"""
        return {**self._extension_specs(), **self._skill_specs()}

    def completion_candidates(self) -> tuple[CompletionCandidate, ...]:
        """行首 ``/`` 之后的补全候选：内建命令、扩展命令与技能。"""
        reserved = self._reserved_command_names()
        candidates = [
            CompletionCandidate(insert=f"/{spec.name}", summary=spec.summary, hint=spec.usage)
            for spec in SPECS
        ]
        for spec in self._extension_specs().values():
            candidates.append(
                CompletionCandidate(insert=f"/{spec.name}", summary=spec.summary, hint=spec.usage)
            )
        candidates.extend(skill_completions(self._session.skills_loader, reserved))
        return tuple(candidates)

    def _cmd_help(self) -> None:
        ready = [spec for spec in SPECS if spec.status == "ready"]
        reserved = [spec for spec in SPECS if spec.status == "reserved"]
        self._renderer.section("可用命令：")
        self._show_specs(ready)
        self._renderer.section("预留接口（只保留指令入口，未实现执行能力）：")
        self._show_specs(reserved)
        extras = list(self._extension_specs().values())
        if extras:
            self._renderer.section("扩展命令：")
            self._show_specs(extras)
        if self._session.skills_loader is not None:
            self._renderer.notice(
                "技能：/skills 看清单；/<名字> [参数] 直接调用；/skill <名字> 只加载正文"
            )

    def _show_specs(self, specs: Sequence[CommandSpec]) -> None:
        for spec in specs:
            self._renderer.panel_row(
                spec.usage,
                spec.summary,
                tag="接口" if spec.status == "reserved" else None,
            )

    async def _cmd_model(self, args: str) -> None:
        if not args:
            self._show_catalog()
            return
        model = self._resolve_model(args)
        if model is None:
            known = "、".join(_model_label(item) for item in self._models.list_models())
            self._renderer.error(f"未知模型：{args}（可用：{known}）")
            return
        try:
            await self._session.set_model(model.provider, model.id)
        except ValueError as exc:
            self._renderer.error(str(exc))

    def _show_catalog(self) -> None:
        """``/model`` 与 ``/models`` 共用的一份目录视图。

        模型列表来自运行时的注册表（含 ``--script`` 现场注册的 ``faux``），默认模型、
        配置文件、环境变量与凭证来源来自启动时那份配置对象。会话没有配置层时只列
        注册表里的条目——库调用方自己拼的会话确实没有这些东西可说。
        """
        lines = catalog_lines(
            self._models.list_models(),
            current=self._session.model,
            config=self._session.config,
            credentials=self._session.credentials,
            mark="●" if self._renderer.visual else "*",
        )
        self._renderer.section(lines[0])
        for line in lines[1:]:
            self._renderer.notice(line)
        if self._session.config is None:
            self._renderer.notice("用 /model <provider/id> 切换")

    def _resolve_model(self, spec: str) -> Model | None:
        """``provider/id`` 或裸 id（在当前 provider 里找）。"""
        if "/" in spec:
            provider, _, model_id = spec.partition("/")
            return self._models.get_model(provider, model_id)
        current = self._session.model
        return self._models.get_model(current.provider, spec)

    async def _cmd_mcp(self, args: str) -> None:
        """显示或管理 MCP 服务器。"""
        from braid_coding_agent.mcp.panel import run_panel

        text = await run_panel(self._mcp, args)
        self._renderer.section("MCP：")
        for line in text.splitlines():
            self._renderer.write_line(line)

    def _cmd_monitor(self, args: str) -> None:
        """显示启动检查点、派生指标、后台任务与初始化策略。"""
        from braid_coding_agent.startup.report import format_monitor_report

        self._renderer.section("监控：")
        text = format_monitor_report(
            self._monitor,
            self._scheduler,
            args,
            width=max(20, self._options.width),
        )
        for line in text.splitlines():
            self._renderer.write_line(line)

    async def _cmd_effort(self, args: str) -> None:
        """查看或设置思考强度；钳制由 AgentSession 按模型声明的档位完成。"""
        model = self._session.model
        supported = get_supported_thinking_levels(model)
        if not args:
            self._renderer.section(
                f"选择思考强度 · 当前选择：{self._session.effort} · "
                f"当前推理强度：{self._session.thinking_level} · "
                f"模型 {_model_label(model)} 支持：{' / '.join(supported)}"
            )
            options: tuple[EffortSelection, ...] = ("auto", *supported)
            for index, option in enumerate(options, start=1):
                markers: list[str] = []
                if option == self._session.effort:
                    markers.append("当前选择")
                if option == self._session.thinking_level:
                    markers.append("当前生效")
                suffix = f"（{'，'.join(markers)}）" if markers else ""
                self._renderer.write_line(f"  {index}. {option}{suffix}")
            self._renderer.notice(
                f"输入序号或档位名选择；回车选择当前生效档位 {self._session.thinking_level}"
            )
            raw = await self._input.read_line("")
            if raw is None:
                self._renderer.notice("已取消，思考强度保持不变")
                return
            answer = raw.strip()
            if not answer:
                await self._session.set_effort(self._session.thinking_level)
                self._renderer.notice(self._effort_line())
                return
            if answer.isdigit():
                index = int(answer)
                if not 1 <= index <= len(options):
                    self._renderer.error(f"序号要在 1 到 {len(options)} 之间，收到：{index}")
                    return
                selection = options[index - 1]
            elif answer in options:
                selection = answer
            else:
                self._renderer.error(f"不支持的推理强度：{answer}（可用：{' / '.join(options)}）")
                return
            await self._session.set_effort(selection)
            self._renderer.notice(self._effort_line())
            return
        if args != "auto" and args not in EXTENDED_THINKING_LEVELS:
            self._renderer.error(
                f"不支持的推理强度：{args}（可用：auto / {' / '.join(EXTENDED_THINKING_LEVELS)}）"
            )
            return
        await self._session.set_effort(args)
        if args == "auto":
            self._renderer.notice(self._effort_line())
            return
        if self._session.thinking_level == args:
            self._renderer.notice(f"推理强度：{args}")
        else:
            self._renderer.notice(
                f"模型 {_model_label(model)} 不支持 {args}，已钳制为 {self._session.thinking_level}"
            )

    def _effort_line(self) -> str:
        """当前选择与实际生效档位放在同一行，``auto`` 的结果才看得见。"""
        if self._session.effort == "auto":
            return f"推理强度：auto（当前 {self._session.thinking_level}）"
        return f"推理强度：{self._session.effort}"

    def _cmd_export(self, args: str) -> None:
        """把当前转录导出成 Markdown；系统提示词不进文件，避免把规则当成对话。"""
        messages = [
            message
            for message in self._session.agent.state.messages
            if isinstance(message, (UserMessage, AssistantMessage, ToolResultMessage))
        ]
        manager = self._session.session
        header = [
            "# Braid 会话导出",
            "",
            f"- 会话文件：{manager.get_session_file() or '内存（不落盘）'}",
            f"- 工作目录：{manager.get_cwd()}",
            f"- 模型：{_model_label(self._session.model)}",
            f"- 消息数：{len(messages)}",
            "",
        ]
        body: list[str] = []
        for message in messages:
            title = _ROLE_LABELS.get(message.role, message.role)
            body.extend([f"## {title}", "", content_text(message.content).strip(), ""])
        if args:
            raw = Path(args).expanduser()
            target = raw if raw.is_absolute() else Path(manager.get_cwd()) / raw
        else:
            target = self._default_export_path()
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("\n".join([*header, *body]), encoding="utf-8")
        except OSError as exc:
            self._renderer.error(f"无法导出对话到 {target}：{exc}")
            return
        self._renderer.notice(f"已导出 {len(messages)} 条消息到 {target}")

    def _default_export_path(self) -> Path:
        """默认导出文件名带微秒，避免同一秒里两次导出互相覆盖。"""
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        return Path(self._session.session.get_cwd()) / f"braid-export-{stamp}.md"

    def _workspace(self) -> GitWorkspace:
        """用户仓库的入口。每次现造：它没有状态，只记住 cwd。"""
        return GitWorkspace(cwd=self._session.session.get_cwd())

    def _write_patch(self, patch: str) -> None:
        """按行着色输出 diff：新增绿、删除红，其余原样。"""
        for line in patch.splitlines():
            role: str | None = None
            if line.startswith("+") and not line.startswith("+++"):
                role = "ok"
            elif line.startswith("-") and not line.startswith("---"):
                role = "err"
            self._renderer.write_line(line, role)

    def _report_changes(self, changes: Sequence[FileChange]) -> None:
        """逐个文件说明这次恢复动了什么。"""
        for change in changes:
            symbol = _CHANGE_SYMBOLS.get(change.status, "?")
            role = "err" if change.status == "deleted" else "ok"
            self._renderer.write_line(f"{symbol} {change.path}", role)

    def _stack_line(self, result: UndoResult) -> str:
        if result.undo_depth == 0 and result.redo_depth == 0:
            return "撤销栈已空"
        return f"可撤销 {result.undo_depth} 个回合 · 可重做 {result.redo_depth} 个回合"

    async def _cmd_undo(self) -> None:
        """把文件恢复到最近一次用户回合之前。"""
        checkpoints = self._session.checkpoints
        if checkpoints is None:
            self._renderer.notice(
                "检查点未启用：本次运行不记录文件快照，无法撤销"
                "（会话目录可写时默认开启；--no-checkpoint 会关掉）"
            )
            return
        try:
            result = await checkpoints.undo()
        except (CheckpointError, GitError) as exc:
            self._renderer.error(f"无法撤销：{exc}")
            return
        self._renderer.section("撤销")
        self._renderer.notice(result.message)
        self._report_changes(result.changes)
        self._renderer.notice(self._stack_line(result))

    async def _cmd_redo(self) -> None:
        """重新应用被撤销的那一回合。"""
        checkpoints = self._session.checkpoints
        if checkpoints is None:
            self._renderer.notice("检查点未启用：本次运行不记录文件快照，无法重做")
            return
        try:
            result = await checkpoints.redo()
        except (CheckpointError, GitError) as exc:
            self._renderer.error(f"无法重做：{exc}")
            return
        self._renderer.section("重做")
        self._renderer.notice(result.message)
        self._report_changes(result.changes)
        self._renderer.notice(self._stack_line(result))

    async def _cmd_diff(self, args: str) -> None:
        """默认看"本次会话改了什么"；``--git`` 退回工作树相对索引的原始差异。"""
        mode = args.strip()
        if mode == "--git":
            await self._diff_with_git()
            return
        if mode:
            self._renderer.error(f"/diff 只接受 --git（收到：{mode}）")
            return
        checkpoints = self._session.checkpoints
        if checkpoints is None:
            self._renderer.notice("检查点未启用：改为显示工作树的 git diff")
            await self._diff_with_git()
            return
        try:
            diff = await checkpoints.diff(max_lines=_DIFF_MAX_LINES)
        except (CheckpointError, GitError) as exc:
            self._renderer.error(f"无法读取会话改动：{exc}")
            return
        self._renderer.section("本次会话的文件改动：")
        if not diff.changes:
            self._renderer.notice("本次会话没有改动文件")
            return
        self._renderer.notice(f"{len(diff.changes)} 个文件（相对会话开始时的工作区）")
        self._report_changes(diff.changes)
        if diff.patch:
            self._write_patch(diff.patch)
        if diff.truncated:
            self._renderer.notice(f"差异超过 {_DIFF_MAX_LINES} 行，只显示前 {_DIFF_MAX_LINES} 行")

    async def _diff_with_git(self) -> None:
        """只读查看工作树改动；命令回显、超时与终止子进程让外部调用可审计、可取消。"""
        cwd = self._session.session.get_cwd()
        command = ("git", "-C", cwd, "diff", "--no-color")
        self._renderer.notice(f"执行只读命令：{' '.join(command)}")
        try:
            process = await asyncio.create_subprocess_exec(
                *command,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except OSError as exc:
            self._renderer.error(f"无法查看代码更改：{exc}")
            return
        try:
            async with asyncio.timeout(_DIFF_TIMEOUT_SECONDS):
                stdout, stderr = await process.communicate()
        except TimeoutError:
            await self._kill_diff_process(process)
            self._renderer.error(
                f"无法查看代码更改：git diff 超过 {_DIFF_TIMEOUT_SECONDS:.0f} 秒，已终止"
            )
            return
        except KeyboardInterrupt:
            await self._kill_diff_process(process)
            self._renderer.notice("已取消代码差异查看")
            return
        if process.returncode != 0:
            reason = stderr.decode("utf-8", errors="replace").strip().splitlines()
            self._renderer.error(
                f"无法查看代码更改：{reason[0] if reason else 'git diff 执行失败'}"
            )
            return
        lines = stdout.decode("utf-8", errors="replace").splitlines()
        if not lines:
            self._renderer.notice("工作树没有已跟踪文件的改动")
            return
        for line in lines[:_DIFF_MAX_LINES]:
            role: str | None = None
            if line.startswith("+") and not line.startswith("+++"):
                role = "ok"
            elif line.startswith("-") and not line.startswith("---"):
                role = "err"
            self._renderer.write_line(line, role)
        if len(lines) > _DIFF_MAX_LINES:
            self._renderer.notice(f"差异共 {len(lines)} 行，只显示前 {_DIFF_MAX_LINES} 行")

    async def _kill_diff_process(self, process: asyncio.subprocess.Process) -> None:
        """超时或取消后收掉 git 子进程，等它退出再回到输入循环。"""
        if process.returncode is None:
            process.kill()
            await process.wait()

    async def _show_workspace(self) -> None:
        """``/status`` 的工作区一节：分支与改动、检查点计数、被跳过的文件。"""
        self._renderer.section("工作区：")
        try:
            status = await self._workspace().status_short()
        except GitWorkspaceError:
            self._renderer.notice(
                "不是 Git 仓库（/commit、/worktree、/git 不可用；文件检查点不受影响）"
            )
        except GitError as exc:
            self._renderer.error(f"无法读取 git 状态：{exc}")
        else:
            lines = status.splitlines()
            if lines:
                self._renderer.notice(f"{lines[0].removeprefix('## ')} · 改动 {len(lines) - 1} 处")
                for line in lines[1 : _STATUS_MAX_LINES + 1]:
                    self._renderer.write_line(line)
                if len(lines) - 1 > _STATUS_MAX_LINES:
                    self._renderer.notice(
                        f"共 {len(lines) - 1} 处改动，只显示前 {_STATUS_MAX_LINES} 处"
                    )
        checkpoints = self._session.checkpoints
        if checkpoints is None:
            self._renderer.notice("检查点：未启用（内存会话或 --no-checkpoint）")
            return
        snapshot = checkpoints.status()
        self._renderer.notice(f"检查点：{snapshot.summary()}")
        if snapshot.last_error is not None:
            self._renderer.error(f"检查点最近一次失败：{snapshot.last_error}")
        skipped = snapshot.skipped[:5]
        if skipped:
            detail = "、".join(item.describe() for item in skipped)
            more = f" 等 {len(snapshot.skipped)} 个" if len(snapshot.skipped) > len(skipped) else ""
            self._renderer.notice(f"未纳入快照：{detail}{more}")

    async def _cmd_commit(self, args: str) -> None:
        """看状态 → 看差异 → 确认 → 提交。不确认就不暂存。"""
        workspace = self._workspace()
        try:
            await workspace.require_repo()
            status = await workspace.status_short()
        except (GitWorkspaceError, GitError) as exc:
            self._renderer.error(str(exc))
            return
        lines = status.splitlines()
        entries = lines[1:]
        if not entries:
            self._renderer.notice("工作树是干净的，没有需要提交的改动")
            return
        self._renderer.section("待提交的改动：")
        for line in entries[:_STATUS_MAX_LINES]:
            self._renderer.write_line(line)
        if len(entries) > _STATUS_MAX_LINES:
            self._renderer.notice(f"共 {len(entries)} 处改动，只显示前 {_STATUS_MAX_LINES} 处")
        try:
            stat = await workspace.diff_stat()
        except GitError as exc:
            self._renderer.error(f"无法读取差异统计：{exc}")
            return
        for line in stat.splitlines()[-3:]:
            self._renderer.notice(line)
        message = args.strip() or f"更新 {len(entries)} 个文件"
        self._renderer.notice(f"提交消息：{message}")
        answer = await self._input.read_line("提交这些改动？[y/N] ")
        if answer is None or answer.strip().lower() not in ("y", "yes"):
            self._renderer.notice("未提交：工作树与暂存区保持原样")
            return
        try:
            result = await workspace.commit(message)
        except (GitWorkspaceError, GitError) as exc:
            self._renderer.error(f"提交失败：{exc}")
            return
        self._renderer.notice(f"已提交 {result.short_hash} · {result.subject}")

    async def _cmd_worktree(self, args: str) -> None:
        """工作树：默认列清单，``add`` 与 ``remove`` 明确要求参数。"""
        workspace = self._workspace()
        parts = args.split()
        subcommand = parts[0] if parts else "list"
        try:
            if subcommand == "list":
                entries = await workspace.worktrees()
                self._renderer.section("工作树：")
                for entry in entries:
                    self._renderer.notice(entry.describe())
                return
            if subcommand == "add":
                if len(parts) != 3:
                    self._renderer.error("用法：/worktree add <路径> <新分支名>")
                    return
                await workspace.add_worktree(parts[1], parts[2])
                self._renderer.notice(f"已创建工作树 {parts[1]}（分支 {parts[2]}）")
                return
            if subcommand == "remove":
                if len(parts) != 2:
                    self._renderer.error("用法：/worktree remove <路径>")
                    return
                await workspace.remove_worktree(parts[1])
                self._renderer.notice(f"已删除工作树 {parts[1]}")
                return
        except (GitWorkspaceError, GitError) as exc:
            self._renderer.error(f"/worktree 失败：{exc}")
            return
        self._renderer.error(f"未知子命令 {subcommand}（可用：list / add / remove）")

    async def _cmd_git(self, args: str) -> None:
        """``branch`` 与 ``log``。``/branch`` 已是会话分支，Git 分支走这里。"""
        workspace = self._workspace()
        parts = args.split()
        subcommand = parts[0] if parts else ""
        if subcommand not in ("branch", "log"):
            self._renderer.error(
                "用法：/git branch [list|create <名>|switch <名>|delete <名>] · /git log"
            )
            return
        action = parts[1] if len(parts) > 1 else "list"
        if subcommand == "branch" and action not in ("list", "create", "switch", "delete"):
            self._renderer.error(f"未知子命令 {action}（可用：list / create / switch / delete）")
            return
        try:
            if subcommand == "log":
                self._renderer.section("最近提交：")
                for line in (await workspace.log(limit=10)).splitlines():
                    self._renderer.notice(line)
                return
            if action == "list":
                current = await workspace.current_branch()
                self._renderer.section("本地分支：")
                for name in await workspace.branches():
                    marker = "*" if name == current else " "
                    self._renderer.notice(f"{marker} {name}")
                return
            if len(parts) != 3:
                self._renderer.error(f"用法：/git branch {action} <分支名>")
                return
            name = parts[2]
            if action == "create":
                await workspace.create_branch(name)
                self._renderer.notice(f"已创建分支 {name}")
            elif action == "switch":
                await workspace.switch_branch(name)
                self._renderer.notice(f"已切换到分支 {name}")
            else:
                await workspace.delete_branch(name)
                self._renderer.notice(f"已删除分支 {name}")
        except (GitWorkspaceError, GitError) as exc:
            self._renderer.error(f"/git 失败：{exc}")
            return
        self._renderer.error(f"未知子命令 {action}（可用：list / create / switch / delete）")

    async def _cmd_branch(self, args: str) -> None:
        """列出当前分支的消息条目，或从指定序号分叉出一条新会话。"""
        entries = [
            entry
            for entry in self._session.session.get_branch()
            if isinstance(entry, SessionMessageEntry)
        ]
        if not args:
            self._renderer.section("分支点（当前会话，按时间顺序）：")
            for index, entry in enumerate(entries, start=1):
                preview = content_text(entry.message.content).strip().replace("\n", " ")[:60]
                self._renderer.notice(f"{index}. [{entry.message.role}] {preview}")
            self._renderer.notice("用 /branch <序号> 从该条消息开新会话；原会话文件保留")
            return
        if not args.isdigit() or not 1 <= int(args) <= len(entries):
            self._renderer.error(f"分支序号要在 1 到 {len(entries)} 之间，收到：{args}")
            return
        chosen = entries[int(args) - 1]
        try:
            forked = self._session.session.fork(chosen.id)
        except (ValueError, OSError) as exc:
            self._renderer.error(f"无法开新会话分支：{exc}")
            return
        await self._switch_session(forked)
        self._renderer.notice(f"已从 {chosen.message.role} 消息开新会话分支")

    def _cmd_hooks(self) -> None:
        """只读展示：当前版本没有独立配置文件，钩子由扩展与 MCP 运行时注册。"""
        extensions = self._session.extensions
        names = [] if extensions is None else extensions.names
        self._renderer.section("Hook 配置：")
        self._renderer.notice(
            "当前版本没有独立的 hook 配置文件；钩子由 --extension 装载的扩展与 MCP 运行时注册"
        )
        self._renderer.notice(f"已装载扩展：{'、'.join(names) if names else '无'}")
        self._renderer.notice(f"支持的事件：{' / '.join(_HOOK_EVENTS)}")

    async def _cmd_status(self) -> None:
        """全量状态：模型、运行、转录、上下文、用量、工具，以及工作区与检查点。"""
        session = self._session
        status = session.context_status()
        self._renderer.section("会话状态：")
        totals = status.totals
        if self._renderer.visual:
            names = "、".join(status.tool_names) or "无"
            self._renderer.key_value(
                [
                    ("模型", status.model),
                    ("思考", session.thinking_level),
                    ("运行中", "是" if session.is_streaming else "否"),
                    ("压缩中", "是" if session.is_compacting else "否"),
                    ("转录", f"{len(session.agent.state.messages)} 条"),
                    ("队列", f"{status.queue_length} 条"),
                    ("会话", self._session_line()),
                    ("上下文", f"{status.tokens}/{status.context_window} · {status.percent:.1f}%"),
                    (
                        "累计用量",
                        f"输入 {totals.input} · 输出 {totals.output} · "
                        f"缓存读 {totals.cache_read} · 缓存写 {totals.cache_write} · "
                        f"合计 {totals.total_tokens} tokens",
                    ),
                    ("缓存命中", _cache_hit_line(totals)),
                    ("累计费用", f"${totals.cost_total:.4f}"),
                    ("工具", f"{status.tool_count} 个（{names}）"),
                    ("模式", _plan_mode_label(status)),
                ]
            )
            self._show_observability()
            await self._show_workspace()
            return
        self._renderer.notice(
            f"模型 {status.model} · 思考 {session.thinking_level} · "
            f"运行中 {'是' if session.is_streaming else '否'} · "
            f"压缩中 {'是' if session.is_compacting else '否'} · "
            f"转录 {len(session.agent.state.messages)} 条 · 队列 {status.queue_length} 条"
        )
        self._renderer.notice(self._session_line())
        for line in _context_lines(status):
            self._renderer.notice(line)
        self._renderer.notice(
            f"累计用量：输入 {totals.input} · 输出 {totals.output} · "
            f"缓存读 {totals.cache_read} · 缓存写 {totals.cache_write} · "
            f"合计 {totals.total_tokens} tokens"
        )
        self._renderer.notice(f"缓存命中：{_cache_hit_line(totals)}")
        self._renderer.notice(f"累计费用：${totals.cost_total:.4f}")
        names = "、".join(status.tool_names) or "无"
        self._renderer.notice(f"工具：{status.tool_count} 个（{names}）")
        self._renderer.notice(f"模式：{_plan_mode_label(status)}")
        self._show_observability()
        await self._show_workspace()

    def _show_observability(self) -> None:
        """可观测性状态：trace id 与最近权限拒绝。未启用时给一行说明。"""
        observer = self._session.observability
        if observer is None:
            self._renderer.notice("观测：本次会话未启用")
            return
        state = observer.status()
        if state.trace_id is None:
            self._renderer.notice("观测：已启用，还没有运行记录")
            return
        self._renderer.notice(
            f"观测：trace {state.trace_id} · run {state.run_id} · "
            f"span {state.span_count} · 最近拒绝 {state.recent_error_count}"
        )
        for record in observer.audit.recent_errors(limit=3):
            self._renderer.notice(
                f"  拒绝 {record.tool_name}：{record.rule} · {', '.join(record.paths) or '无路径'}"
            )

    def _cmd_context(self) -> None:
        """显示上下文占用、来源明细、自动压缩状态与规则文件的加载明细。"""
        status = self._session.context_status()
        breakdown = self._session.context_breakdown(
            subagent_names=self._subagent_names(),
            mcp_servers=self._mcp_server_names(),
        )
        self._renderer.section("上下文状态：")
        self._show_project_context()
        self._show_memory_context()
        self._renderer.section("上下文明细：")
        rows = self._breakdown_rows(breakdown)
        self._renderer.key_value(rows)
        for line in _context_lines(status):
            self._renderer.notice(line)
        if self._renderer.visual:
            self._renderer.progress(
                "占用", status.percent, f"{status.tokens} / {status.context_window} tokens"
            )

    async def _cmd_memory(self, args: str) -> None:
        """``/memory``：管理用户、项目与会话范围的长期记忆。"""
        context = self._session.memory
        if context is None:
            self._renderer.notice("本次运行没有装配 Core Memory（可用 --no-memory 关闭）")
            return
        store = context.store
        text = args.strip()
        if not text:
            self._show_memory_help(store.access.scopes, store.access.writable)
            return
        action, _, rest = text.partition(" ")
        action = action.lower()
        rest = rest.strip()
        from braid_coding_agent.memory.durable_support import (
            DURABLE_ACTIONS,
            durable_available,
            durable_unavailable_message,
        )

        if action in DURABLE_ACTIONS:
            if not durable_available():
                self._renderer.notice(durable_unavailable_message())
                return
            from braid_coding_agent.memory.durable_commands import (
                DurableCommandService,
                run_durable_command,
            )

            service = DurableCommandService(
                session=self._session,
                models=self._models,
                clock=self._clock,
            )
            await run_durable_command(service, action, rest, _DurablePresenter(self._renderer))
            return
        try:
            match action:
                case "list":
                    self._memory_list(rest)
                case "show":
                    self._memory_show(rest)
                case "add":
                    await self._memory_add(rest)
                case "edit":
                    await self._memory_edit(rest)
                case "delete":
                    await self._memory_delete(rest)
                case "search":
                    await self._memory_search(rest)
                case "reload":
                    self._memory_reload()
                case "scope":
                    self._memory_scope()
                case _:
                    self._renderer.error(f"未知的 /memory 子命令：{action}")
                    self._show_memory_help(store.access.scopes, store.access.writable)
        except MemoryError as exc:
            self._renderer.error(str(exc))

    def _show_memory_help(self, scopes: tuple[MemoryScope, ...], writable: bool) -> None:
        labels = "、".join(SCOPE_LABELS[scope] for scope in scopes)
        self._renderer.section("记忆")
        self._renderer.notice(f"可用范围：{labels} · {'可写' if writable else '只读'}")
        self._renderer.notice("/memory list [user|project|session]")
        self._renderer.notice("/memory show <id>")
        self._renderer.notice(
            "/memory add [user|project|session] [类别] <内容> [--tags a,b] [--importance 0.8]"
        )
        self._renderer.notice("/memory edit <id> [新内容]")
        self._renderer.notice("/memory delete <id> [--yes]")
        self._renderer.notice("/memory reload")
        self._renderer.notice("/memory scope")
        self._renderer.notice("/memory extract [范围] [--last N]")
        self._renderer.notice("/memory extractions [范围]")
        self._renderer.notice("/memory extraction <提取 id>")
        self._renderer.notice("/memory candidates [范围] [状态] [--limit N]")
        self._renderer.notice("/memory consolidate [范围] [候选 id ...]")
        self._renderer.notice("/memory proposals [范围] [状态]")
        self._renderer.notice("/memory proposal <提案 id>")
        self._renderer.notice("/memory approve <候选 id|提案 id>")
        self._renderer.notice("/memory reject <候选 id|提案 id> <原因>")
        self._renderer.notice("/memory conflicts [范围]")
        self._renderer.notice("/memory history <候选 id|提案 id|记忆 id>")
        self._renderer.notice(
            "/memory search <查询> [--scope S] [--kind K] [--tag T] [--limit N] [--rerank]"
        )
        self._renderer.notice("/memory archive <记忆 id> [原因]")
        self._renderer.notice("/memory restore <记忆 id> [原因]")
        self._renderer.notice("/memory rebuild-index")
        self._renderer.notice("/memory maintenance [--apply]")
        self._renderer.notice("/memory stats [范围]")
        self._renderer.notice("/memory automation status|run|pause|resume|history|cancel")
        self._renderer.notice("/memory curator run|status|report|history|schedule")
        self._renderer.notice("/memory policy show|list|validate")
        self._renderer.notice("/memory quality")
        self._renderer.notice("/memory sharing list|grant|revoke|status")
        self._renderer.notice("/memory contributions [show <id>]")
        from braid_coding_agent.memory.durable_support import (
            durable_available,
            durable_unavailable_message,
        )

        if not durable_available():
            self._renderer.notice(durable_unavailable_message())
        self._renderer.notice(
            "类别：" + " / ".join(f"{kind}={KIND_LABELS[kind]}" for kind in MEMORY_KINDS)
        )

    def _memory_list(self, args: str) -> None:
        context = self._session.memory
        assert context is not None
        scope = self._memory_scope_arg(args)
        entries = context.store.list_entries(scope)
        self._renderer.section(f"记忆（{len(entries)} 条）：")
        if not entries:
            self._renderer.notice("没有记忆")
        for entry in entries:
            self._renderer.write_line(format_entry_line(entry))
        self._show_memory_diagnostics(context.store.diagnostics)

    def _memory_show(self, args: str) -> None:
        context = self._session.memory
        assert context is not None
        memory_id = args.strip()
        if not memory_id:
            raise MemoryValidationError("用法：/memory show <id>")
        entry = context.store.get(memory_id)
        path = context.store.path_for(entry.scope) / f"{entry.id}.md"
        self._renderer.section(f"记忆 {entry.id}：")
        for line in format_detail_lines(entry, path=str(path)):
            self._renderer.write_line(line)

    async def _memory_add(self, args: str) -> None:
        context = self._session.memory
        assert context is not None
        if not context.store.access.writable:
            raise MemoryError("当前会话只能读取记忆，不能新增")
        if args:
            scope, kind, content, tags, importance = parse_add_args(args)
        else:
            content = await self._read_memory_line("记忆内容：", "")
            if not content:
                raise MemoryValidationError("记忆内容不能为空")
            kind = self._memory_kind_arg(await self._read_memory_line("类别 [fact]：", "fact"))
            scope = (
                self._memory_scope_arg(await self._read_memory_line("范围 [project]：", "project"))
                or "project"
            )
            tags = parse_tags(await self._read_memory_line("标签（逗号分隔，可空）：", ""))
            importance = parse_float(
                await self._read_memory_line("重要性 0-1 [0.6]：", "0.6"),
                name="重要性",
            )
        entry = context.store.add(
            content=content,
            kind=kind,
            scope=scope,
            tags=tags,
            importance=importance,
            confidence=1.0,
        )
        self._renderer.notice(f"已新增记忆 {entry.id}（{SCOPE_LABELS[entry.scope]}）")

    async def _memory_edit(self, args: str) -> None:
        context = self._session.memory
        assert context is not None
        memory_id, _, inline = args.partition(" ")
        memory_id = memory_id.strip()
        if not memory_id:
            raise MemoryValidationError("用法：/memory edit <id> [新内容]")
        entry = context.store.get(memory_id)
        if not context.store.access.writable:
            raise MemoryError("当前会话只能读取记忆，不能修改")
        from braid_coding_agent.memory.durable_support import durable_available

        if inline.strip():
            if durable_available():
                from braid_coding_agent.memory.durable_commands import DurableCommandService
                from braid_durable import DurableError

                service = DurableCommandService(
                    session=self._session,
                    models=self._models,
                    clock=self._clock,
                )
                try:
                    updated = await service.update(
                        entry.id,
                        content=inline.strip(),
                        reason="用户从 /memory edit 修改",
                    )
                except DurableError as exc:
                    self._renderer.error(str(exc))
                    return
                self._renderer.notice(f"已更新记忆 {updated.id}")
                return
            updated = context.store.update(entry.id, content=inline.strip())
            self._renderer.notice(f"已更新记忆 {updated.id}")
            return
        self._renderer.section(f"编辑记忆 {entry.id}（回车保留当前值）：")
        for line in format_detail_lines(entry):
            self._renderer.write_line(line)
        content = await self._read_memory_line("新内容：", entry.content)
        kind = self._memory_kind_arg(
            await self._read_memory_line(f"类别 [{entry.kind}]：", entry.kind)
        )
        tags = parse_tags(
            await self._read_memory_line(
                f"标签 [{', '.join(entry.tags) if entry.tags else '无'}]：",
                ",".join(entry.tags),
            )
        )
        importance = parse_float(
            await self._read_memory_line(
                f"重要性 [{entry.importance:.2f}]：", f"{entry.importance:.2f}"
            ),
            name="重要性",
        )
        confidence = parse_float(
            await self._read_memory_line(
                f"置信度 [{entry.confidence:.2f}]：", f"{entry.confidence:.2f}"
            ),
            name="置信度",
        )
        if durable_available():
            from braid_coding_agent.memory.durable_commands import DurableCommandService
            from braid_durable import DurableError

            service = DurableCommandService(
                session=self._session,
                models=self._models,
                clock=self._clock,
            )
            try:
                updated = await service.update(
                    entry.id,
                    content=content,
                    kind=kind,
                    tags=tags,
                    importance=importance,
                    confidence=confidence,
                    reason="用户从 /memory edit 修改",
                )
            except DurableError as exc:
                self._renderer.error(str(exc))
                return
        else:
            updated = context.store.update(
                entry.id,
                content=content,
                kind=kind,
                tags=tags,
                importance=importance,
                confidence=confidence,
            )
        self._renderer.notice(f"已更新记忆 {updated.id}")

    async def _memory_delete(self, args: str) -> None:
        context = self._session.memory
        assert context is not None
        text = args.strip()
        confirm = text.endswith("--yes")
        memory_id = text.removesuffix("--yes").strip()
        if not memory_id:
            raise MemoryValidationError("用法：/memory delete <id> [--yes]")
        if not context.store.access.writable:
            raise MemoryError("当前会话只能读取记忆，不能删除")
        from braid_coding_agent.memory.durable_support import durable_available

        if durable_available():
            if not confirm:
                entry = context.store.get(memory_id)
                self._renderer.notice(f"将删除：{format_entry_line(entry)}")
                answer = (await self._read_memory_line("确认删除？[y/N]：", "")).lower()
                if answer not in ("y", "yes", "是", "删除"):
                    self._renderer.notice("已取消删除")
                    return
            from braid_coding_agent.memory.durable_commands import DurableCommandService
            from braid_durable import DurableError

            service = DurableCommandService(
                session=self._session,
                models=self._models,
                clock=self._clock,
            )
            try:
                await service.purge(memory_id, "用户从 /memory delete 永久删除")
            except DurableError as exc:
                self._renderer.error(str(exc))
                return
            self._renderer.notice(f"已永久删除记忆 {memory_id} 及其派生索引")
            return
        entry = context.store.get(memory_id)
        if not confirm:
            self._renderer.notice(f"将删除：{format_entry_line(entry)}")
            answer = (await self._read_memory_line("确认删除？[y/N]：", "")).lower()
            if answer not in ("y", "yes", "是", "删除"):
                self._renderer.notice("已取消删除")
                return
        deleted = context.store.delete(entry.id)
        self._renderer.notice(f"已删除记忆 {deleted.id}")

    async def _memory_search(self, args: str) -> None:
        context = self._session.memory
        assert context is not None
        query = args.strip()
        if not query:
            raise MemoryValidationError("用法：/memory search <查询>")
        from braid_coding_agent.memory.durable_support import durable_available

        if durable_available():
            from braid_coding_agent.memory.durable_commands import (
                DurableCommandService,
                run_durable_command,
            )

            service = DurableCommandService(
                session=self._session,
                models=self._models,
                clock=self._clock,
            )
            await run_durable_command(service, "search", args, _DurablePresenter(self._renderer))
            return
        hits = context.store.search(query, limit=20)
        self._renderer.section(f"记忆检索（{len(hits)} 条）：")
        if not hits:
            self._renderer.notice(f"没有匹配 {query!r} 的记忆")
            return
        for hit in hits:
            self._renderer.write_line(format_entry_line(hit.entry, score=hit.score))

    def _memory_reload(self) -> None:
        context = self._session.memory
        assert context is not None
        report = context.store.reload()
        self._renderer.notice(f"已重新加载 {report.total} 条记忆")
        self._show_memory_diagnostics(report.diagnostics)

    def _memory_scope(self) -> None:
        context = self._session.memory
        assert context is not None
        status = context.status()
        self._renderer.section("记忆范围：")
        for item in status.scopes:
            self._renderer.notice(format_scope_line(item))
        self._renderer.notice(
            f"当前注入：{status.injected_count} 条 · {status.injected_chars} 字符"
            + ("（已按预算截断）" if status.truncated else "")
        )
        if status.retrieval_mode != "core":
            self._renderer.notice(
                f"检索：{status.retrieval_mode} · 命中 {status.retrieved_count} 条"
                f" · 约 {status.retrieved_tokens} tokens"
            )
        for diagnostic in status.retrieval_diagnostics[:3]:
            self._renderer.notice(f"检索降级：{diagnostic}")
        self._show_memory_diagnostics(status.diagnostics)

    def _show_memory_diagnostics(self, diagnostics: tuple[MemoryDiagnostic, ...]) -> None:
        if not diagnostics:
            return
        self._renderer.notice(f"跳过 {len(diagnostics)} 个异常记忆文件（用 /memory reload 复检）")
        for item in diagnostics[:3]:
            self._renderer.notice(f"  {item.path}：{item.message}")

    async def _read_memory_line(self, prompt: str, default: str) -> str:
        answer = await self._input.read_line(prompt)
        if answer is None:
            raise MemoryError("已取消")
        text = answer.strip()
        return text if text else default

    @staticmethod
    def _memory_scope_arg(text: str) -> MemoryScope | None:
        value = text.strip()
        if not value:
            return None
        if value not in STORED_MEMORY_SCOPES:
            raise MemoryValidationError(f"未知的记忆范围：{value}")
        return value

    @staticmethod
    def _memory_kind_arg(text: str) -> MemoryKind:
        value = text.strip()
        if value not in MEMORY_KINDS:
            raise MemoryValidationError(f"未知的记忆类别：{value}")
        return value

    def _breakdown_rows(self, breakdown: ContextBreakdown) -> list[tuple[str, str]]:
        """把上下文明细翻成两列：分项名与 token、占窗口百分比及出处。"""
        rows: list[tuple[str, str]] = []
        if breakdown.part("system") is None:
            rows.append(("系统提示词", "0 tokens · 0.0%（尚未发送到模型）"))
        for part in breakdown.parts:
            detail = f" · {part.detail}" if part.detail else ""
            percent = breakdown.percent_of_window(part.tokens)
            rows.append((part.label, f"{part.tokens} tokens · {percent:.1f}%{detail}"))
        estimated_percent = breakdown.percent_of_window(breakdown.estimated_tokens)
        rows.append(
            ("合计", f"{breakdown.estimated_tokens} tokens · {estimated_percent:.1f}%（分项估算）")
        )
        residual_percent = breakdown.percent_of_window(breakdown.residual_tokens)
        residual_share = f"{residual_percent:+.1f}%" if breakdown.residual_tokens else "0.0%"
        rows.append(("服务端未归因", f"{breakdown.residual_tokens:+d} tokens · {residual_share}"))
        status = self._session.context_status()
        rows.append(
            (
                "上下文总量",
                f"{breakdown.total_tokens} tokens · {status.percent:.1f}%"
                f"（usage {status.usage_tokens} + 估算 {status.trailing_tokens}）",
            )
        )
        return rows

    def _show_memory_context(self) -> None:
        status = self._session.memory_status()
        if status is None:
            self._renderer.notice("记忆：本次运行未装配")
            return
        counts = " · ".join(f"{SCOPE_LABELS[item.scope]} {item.count}" for item in status.scopes)
        self._renderer.notice(f"记忆：{counts}")
        self._renderer.notice(
            f"注入：{status.injected_count} 条 · {status.injected_chars} 字符"
            + ("（已按预算截断）" if status.truncated else "")
        )
        if status.retrieval_mode != "core":
            self._renderer.notice(
                f"检索：{status.retrieval_mode} · 命中 {status.retrieved_count} 条"
                f" · 约 {status.retrieved_tokens} tokens"
                + (" · 索引待修复" if status.index_dirty else "")
            )
        for diagnostic in status.retrieval_diagnostics[:3]:
            self._renderer.notice(f"  检索降级：{diagnostic}")

    def _cmd_statusline(self, args: str) -> None:
        """查看可选字段，或把当前会话的字段改成给定顺序。"""
        text = args.strip()
        if not text:
            self._renderer.section("状态栏字段：")
            self._renderer.notice(f"当前：{' · '.join(self._statusline_fields)}")
            self._renderer.key_value([(field.key, field.summary) for field in STATUS_FIELDS])
            self._renderer.notice(
                "用法：/statusline model,cost · /statusline reset；"
                "写入 ~/.braid/settings.json 的 statusline.fields 可跨会话生效"
            )
            return
        if text.lower() == "reset":
            self._statusline_fields = DEFAULT_STATUS_FIELDS
            self._renderer.notice(
                f"状态栏字段：已恢复默认（{' · '.join(self._statusline_fields)}）"
            )
            self._renderer.status_line(self._status_line_text())
            return
        try:
            fields = parse_status_fields(text)
        except ValueError as exc:
            self._renderer.error(str(exc))
            return
        self._statusline_fields = fields
        self._renderer.notice(f"状态栏字段：{' · '.join(fields)}")
        self._renderer.status_line(self._status_line_text())

    def _subagent_names(self) -> tuple[str, ...]:
        if self._subagents is None:
            return ()
        return tuple(spec.name for spec in self._subagents.specs())

    def _mcp_server_names(self) -> tuple[str, ...]:
        if self._mcp is None:
            return ()
        return tuple(status.name for status in self._mcp.statuses())

    def _permission_mode(self) -> str:
        engine = self._session.permission_engine
        if engine is None:
            return "off"
        return mode_display(engine.settings.mode, engine.settings.restriction)

    def _plan_label(self, status: ContextStatus) -> str:
        parts: list[str] = []
        mode = status.plan_mode
        if mode is not None and mode.active:
            parts.append("规划模式（只读）")
        if status.plan is not None and not status.plan.is_empty:
            parts.append(f"计划 {status.plan.progress_text()}")
        return " · ".join(parts)

    def _status_line_text(self) -> str:
        """底部状态行：按当前字段清单渲染，末尾保留帮助与取消提示。"""
        status = self._session.context_status()
        totals = status.totals
        prompt_tokens = totals.input + totals.cache_read + totals.cache_write
        values = StatusLineValues(
            model=status.model,
            context_percent=status.percent,
            cost=totals.cost_total,
            tool_count=status.tool_count,
            permission=self._permission_mode(),
            plan=self._plan_label(status),
            background=(
                len(self._subagents.registry.running_background())
                if self._subagents is not None
                else 0
            ),
            used_tokens=status.tokens,
            context_remaining=max(status.context_window - status.tokens, 0),
            context_window=status.context_window,
            cache_hit=totals.cache_hit_rate if prompt_tokens else None,
        )
        body = render_status_line(values, self._statusline_fields, context_prefix="上下文 ")
        return f"{body} · /help 帮助 · Ctrl+C 取消"

    def _show_project_context(self) -> None:
        """规则文件的加载明细：来源开关、逐文件字符数、截断与最近变化时间。"""
        context = self._session.project_context
        if context is None:
            self._renderer.notice("项目规则：此会话未装配规则文件来源")
            return
        for line in context.status_lines():
            self._renderer.notice(line)

    async def _cmd_init(self) -> None:
        """扫描仓库 → 独立模型请求 → diff 预览 → 确认写入 → 记一条 custom 条目。

        独立请求使用会话的 ``stream_fn``，但上下文是新建的两条消息，主转录里不会
        留下提示词、草稿或这次请求的用户消息。
        """
        cwd = Path(self._session.session.get_cwd())
        target = cwd / "AGENTS.md"
        try:
            facts = scan_repository(cwd)
            existing = target.read_text(encoding="utf-8") if target.is_file() else ""
            instruction = build_init_instruction(facts, existing)
        except (OSError, UnicodeDecodeError, ValueError, InitError) as exc:
            self._renderer.error(f"/init 无法扫描仓库：{exc}")
            return

        session = self._session
        model = session.model
        label = f"{model.provider}/{model.id}"
        self._renderer.notice(f"/init 独立请求：模型 {label} · 材料 {len(instruction)} 字符")
        token = CancelToken()
        try:
            async with asyncio.timeout(INIT_TIMEOUT_SECONDS):
                draft = await request_rules_draft(
                    model=model,
                    stream_fn=session.agent.stream_fn,
                    instruction=instruction,
                    signal=token,
                    clock=self._clock,
                )
        except TimeoutError:
            token.cancel("timeout")
            self._renderer.error(f"/init 请求超过 {INIT_TIMEOUT_SECONDS:.0f} 秒，已取消")
            return
        except asyncio.CancelledError:
            token.cancel("cancelled")
            self._renderer.notice("/init 已取消")
            return
        except (InitError, OSError, ValueError) as exc:
            self._renderer.error(f"/init 生成草稿失败：{exc}")
            return

        proposed = compose_draft(facts, draft.text, existing)
        patches = diff_lines(target, existing, proposed)
        if patches:
            self._renderer.section(f"待写入 {target.name} 的差异：")
            for line in patches[:_DIFF_MAX_LINES]:
                role: str | None = None
                if line.startswith("+") and not line.startswith("+++"):
                    role = "ok"
                elif line.startswith("-") and not line.startswith("---"):
                    role = "err"
                self._renderer.write_line(line, role)
            if len(patches) > _DIFF_MAX_LINES:
                self._renderer.notice(f"差异共 {len(patches)} 行，只显示前 {_DIFF_MAX_LINES} 行")
            answer = await self._input.read_line("写入 AGENTS.md？[y/N] ")
            confirmed = answer is not None and answer.strip().lower() in ("y", "yes")
        else:
            self._renderer.notice("没有需要写入的改动")
            confirmed = False

        if confirmed:
            try:
                target.write_text(proposed, encoding="utf-8")
            except OSError as exc:
                self._renderer.error(f"无法写入 {target}：{exc}")
                return
            self._renderer.notice(f"已写入 {target}（下一次提问会看到新规则）")
        else:
            self._renderer.notice("未写入：磁盘上的 AGENTS.md 保持不变")

        payload: dict[str, JsonValue] = {
            "path": str(target),
            "model": label,
            "applied": confirmed,
            "draft": proposed,
            "verification_commands": ", ".join(facts.verification_commands),
            "input_tokens": draft.usage.input,
            "output_tokens": draft.usage.output,
            "total_tokens": draft.usage.total_tokens,
        }
        session.session.append_custom("init_rules", payload)
        # 纯 custom 条目默认不触发首次落盘；显式刷一次，恢复会话才看得到这次生成。
        session.session.flush()
        self._renderer.notice(
            f"/init 用量：输入 {draft.usage.input} · 输出 {draft.usage.output} tokens"
        )

    async def _cmd_compact(self, args: str) -> None:
        """手动压缩。成功与失败的输出都归 ``compaction_end`` 事件，这里不重复打印。"""
        try:
            await self._session.compact(args or None)
        except Exception:
            # compact() 失败时已经发过 CompactionEndEvent（带 errorMessage/aborted），
            # 渲染器把它打出来了；命令侧再打一遍就是同一句话出现两次。
            return

    async def _cmd_resume(self, args: str) -> None:
        """无参数列清单，给序号或路径就切过去。

        序号只在刚列过清单之后有效：会话目录随时可能多出新的文件，"第 3 个"过一会儿
        就指到别处去了，静默切错比要求重新列一遍代价大得多。
        """
        session = self._session.session
        if not args:
            await self._list_sessions(session)
            return
        text = args.strip()
        if text.isdigit():
            if not self._resume_choices:
                self._renderer.error("先用 /resume 列出会话，再用序号选择")
                return
            index = int(text)
            if not 1 <= index <= len(self._resume_choices):
                self._renderer.error(
                    f"序号要在 1 到 {len(self._resume_choices)} 之间，收到：{text}"
                )
                return
            path = self._resume_choices[index - 1].path
        else:
            path = os.path.expanduser(text)
        if session.get_session_file() is not None and os.path.abspath(path) == os.path.abspath(
            session.get_session_file() or ""
        ):
            self._renderer.notice("已经是当前会话")
            return
        if not Path(path).exists():
            self._renderer.error(f"会话文件不存在：{path}")
            return
        try:
            manager = SessionManager.open(path)
        except SessionLockedError as exc:
            # 另一个进程正写着这份会话：切过去只会两边互相覆盖。
            self._renderer.error(str(exc))
            return
        except (OSError, ValueError) as exc:
            self._renderer.error(f"无法打开会话 {path}：{exc}")
            return
        await self._switch_session(manager)
        self._resume_choices = []

    async def _list_sessions(self, session: SessionManager) -> None:
        """打印可续接的会话清单，并记住本次的序号。"""
        if not session.is_persisted():
            self._renderer.notice("内存会话没有会话目录，无法列出其他会话")
            return
        session_dir = session.get_session_dir()
        try:
            listing = await asyncio.to_thread(list_sessions, session_dir, limit=_RESUME_LIST_LIMIT)
        except OSError as exc:
            self._renderer.error(f"无法读取会话目录 {session_dir}：{exc}")
            return
        if not listing.sessions:
            self._renderer.notice(f"这个目录里还没有会话：{session_dir}")
            return
        current = session.get_session_file()
        current_path = os.path.abspath(current) if current is not None else None
        self._resume_choices = list(listing.sessions)
        self._renderer.section(f"可续接的会话（最近活动的在前，共 {listing.total} 份）：")
        for index, item in enumerate(listing.sessions, start=1):
            marker = "  ← 当前" if current_path == item.path else ""
            self._renderer.notice(f"{index}. {item.describe()}{marker}")
        if listing.total > len(listing.sessions):
            self._renderer.notice(
                f"只显示最近 {len(listing.sessions)} 份；更早的可以用 /resume <会话文件>"
            )
        for skipped in listing.skipped[:_RESUME_SKIPPED_LIMIT]:
            self._renderer.notice(f"读不出来：{skipped.describe()}")
        if len(listing.skipped) > _RESUME_SKIPPED_LIMIT:
            rest = len(listing.skipped) - _RESUME_SKIPPED_LIMIT
            self._renderer.notice(f"另有 {rest} 个文件读不出来")
        self._renderer.notice("用 /resume <序号> 或 /resume <会话文件> 切换")

    async def _cmd_rewind(self, args: str) -> None:
        """列出可回退的位置，或回退到其中一个。

        回退分三件事：对话、文件、两者。没给范围时先算一遍文件改动，把"会删掉哪些
        文件"摆出来再问一次——整树恢复会删掉目标快照之后新增的文件，这是不可逆的。
        """
        targets = await build_targets(self._session)
        if not targets:
            self._renderer.notice("当前会话还没有可回退的用户提问")
            return
        if not args.strip():
            self._renderer.section("可回退的位置（按时间顺序，回退到该轮提问之前）：")
            for target in targets:
                self._renderer.notice(target.describe())
            self._renderer.notice("用 /rewind <序号> 选择；被放弃的分支仍然留在会话文件里")
            return

        tokens = args.split()
        try:
            mode = parse_mode_flags(tokens[1:])
        except ValueError as exc:
            self._renderer.error(str(exc))
            return
        if not tokens[0].isdigit():
            self._renderer.error(f"回退位置要给序号（1 到 {len(targets)}），收到：{tokens[0]}")
            return
        index = int(tokens[0])
        if not 1 <= index <= len(targets):
            self._renderer.error(f"序号要在 1 到 {len(targets)} 之间，收到：{index}")
            return
        target = targets[index - 1]

        if mode is None:
            mode = await self._ask_rewind_mode(target)
            if mode is None:
                self._renderer.notice("已取消，什么都没改")
                return
        elif mode in ("files", "all") and not target.can_restore_files:
            self._renderer.error(f"第 {index} 轮没有文件快照，只能回退对话（--conversation）")
            return

        try:
            outcome = await apply_rewind(self._session, target, mode=mode)
        except RewindError as exc:
            self._renderer.error(str(exc))
            return
        except (CheckpointError, GitError) as exc:
            self._renderer.error(f"回退失败：{exc}")
            return
        self._renderer.notice(outcome.summary())
        self._renderer.notice("当前对话已按回退后的路径重建；被放弃的内容仍在会话文件里")

    async def _ask_rewind_mode(self, target: RewindTarget) -> RewindMode | None:
        """摆出回退计划，问一次范围。返回 ``None`` 表示取消。"""
        self._renderer.section(f"回退到第 {target.index} 轮提问之前（{target.preview}）：")
        self._renderer.notice(f"放弃 {target.dropped_messages} 条消息")
        if target.can_restore_files:
            assert self._session.checkpoints is not None
            try:
                changes = await file_preview(self._session, target)
            except (CheckpointError, GitError) as exc:
                self._renderer.error(f"无法读取文件快照：{exc}")
                return None
            if changes:
                self._renderer.notice(f"文件：{len(changes)} 个会被改动{change_breakdown(changes)}")
                for change in changes[:_REWIND_FILE_LINES]:
                    self._renderer.write_line(
                        f"  {_CHANGE_SYMBOLS[change.status]} {change.path}", "dim"
                    )
                if len(changes) > _REWIND_FILE_LINES:
                    self._renderer.notice(f"  等 {len(changes)} 个文件")
            else:
                self._renderer.notice("文件：与那一轮开始时一致，没有要恢复的内容")
        else:
            self._renderer.notice("文件：这一轮没有快照，只能回退对话")
        options = (
            "回退方式：[1] 只回退对话 [2] 对话与文件 [q] 取消"
            if target.can_restore_files
            else "回退方式：[1] 只回退对话 [q] 取消"
        )
        # 走渲染器而不是当作 read_line 的提示符：管道输入时提示符不会回显，
        # 日志里就只剩一个"什么都没问就退了"的结果。
        self._renderer.write_line(options)
        answer = (await self._input.read_line("") or "").strip().lower()
        if answer in ("1", "c", "conversation"):
            return "conversation"
        if answer in ("2", "a", "all") and target.can_restore_files:
            return "all"
        return None

    async def _cmd_clear(self) -> None:
        current = self._session.session
        # 时钟与会话同源：faux 下 header 时间戳仍然可复现。
        if current.is_persisted():
            manager = SessionManager.create(
                current.get_cwd(), current.get_session_dir(), clock=self._clock
            )
        else:
            manager = SessionManager.in_memory(current.get_cwd(), clock=self._clock)
        await self._switch_session(manager)

    async def _switch_session(self, manager: SessionManager) -> None:
        """换掉当前会话：退订 → 释放旧的 → 造新的 → 重新订阅 → 重印记录。"""
        self._unsubscribe()
        await self._session.dispose()
        self._session = self._build_session(manager)
        self._unsubscribe = self._session.subscribe(self._on_event)
        # 新会话有自己的规划模式：审批记录跟着会话走，不能沿用上一棵树的版本号。
        state = self._session.plan_mode.state if self._session.plan_mode is not None else None
        self._plan_prompted = (
            (state.revision, state.updated_at) if state is not None and state.has_plan else None
        )
        self._renderer.write_line(self._session_line())
        self._renderer.notice(f"当前模型：{_model_label(self._session.model)}")
        self._print_history()

    def _print_history(self) -> None:
        """把当前会话已有的记录重印一遍（恢复会话与切换会话之后）。

        只报"会话：路径"不够：用户看不见上一轮说到哪，接着说话就变成对着空气说。
        条目由 :func:`~braid_coding_agent.render.history.history_entries` 统一切分，
        符号与实时渲染一致，恢复出来的屏幕读起来和当时一样。
        """
        entries = history_entries(self._session.agent.state.messages)
        if not entries:
            return
        self._renderer.section(f"会话记录（{len(entries)} 条，末尾可以直接接着问）：")
        for entry in entries:
            self._print_history_entry(entry)
        self._renderer.rule()

    def _print_history_entry(self, entry: HistoryEntry) -> None:
        renderer = self._renderer
        if entry.kind == "user":
            renderer.write_user(entry.text)
            return
        if entry.kind == "answer":
            renderer.write_line(entry.text)
            return
        if entry.kind == "thinking":
            renderer.notice(f"思考 {len(entry.text)} 字（已折叠）")
            return
        if entry.kind == "tool":
            renderer.write_line(f"● {entry.text}", "accent")
            return
        if entry.kind == "result":
            mark = "✗" if entry.level == "err" else "✓"
            role = "red" if entry.level == "err" else "green"
            renderer.write_line(f"  ⎿ {mark} {entry.text}", role)
            return
        # 摘要这类 notice 可能是多行的：首行带前缀，其余缩进对齐、不加前缀。
        for index, line in enumerate(entry.text.splitlines() or [""]):
            if index == 0:
                renderer.notice(line)
            else:
                renderer.write_line(f"  {line}")

    # -------------------------------------------------------------- 生命周期

    def _install_interrupt(self) -> None:
        """run 期间接管 SIGINT。空闲时不接管——那时由 prompt_toolkit 处理。"""
        try:
            asyncio.get_running_loop().add_signal_handler(signal.SIGINT, self._on_sigint)
            self._sigint_installed = True
        except (NotImplementedError, RuntimeError):
            # Windows 与非主线程没有 add_signal_handler：退回默认语义
            # （Ctrl+C 变成 KeyboardInterrupt，run 被取消，REPL 存活）。
            self._sigint_installed = False

    def _remove_interrupt(self) -> None:
        if not self._sigint_installed:
            return
        self._sigint_installed = False
        try:
            asyncio.get_running_loop().remove_signal_handler(signal.SIGINT)
        except (NotImplementedError, RuntimeError):
            return

    def interrupt(self) -> None:
        """一次 Ctrl+C。运行中取消当前 run，空闲时请求退出。

        抽成公开方法有两个理由：信号处理器只是它的无参回调形态（见
        :meth:`_on_sigint`），而测试要能在没有真实终端信号的情况下触发同一条路径。
        这里不 ``await``——信号处理器里不能等协程，所以只排一个 abort 任务。

        ``asyncio`` 只持任务的弱引用，任务必须留在列表里，否则可能在等待期间被
        GC 掉（SIGINT 处理器踩过同一个坑）。

        "空闲时请求退出"只是在下次循环检查时生效：真正终端里按下 Ctrl+C 时，
        ``prompt_toolkit`` 会先把它转成 ``KeyboardInterrupt``，``run()`` 直接退出，
        走不到这里；这条分支服务于"信号在提示符之外到达"（非 TTY 输入、或 run
        刚结束的那一瞬间）。
        """
        action = self._router.on_key("c-c")
        if action == "abort":
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:  # 事件循环已关：run 已经结束，无事可做
                return
            self._abort_tasks.append(loop.create_task(self._session.abort()))
            return
        self._exit_requested = True

    def _on_sigint(self) -> None:
        """SIGINT 回调（``loop.add_signal_handler`` 要求无参）。"""
        self.interrupt()

    async def _drain_aborts(self) -> None:
        if not self._abort_tasks:
            return
        pending = list(self._abort_tasks)
        self._abort_tasks.clear()
        await asyncio.gather(*pending, return_exceptions=True)

    async def _shutdown(self) -> None:
        """退出前退订并释放会话：``dispose`` 会取消在跑的动作并让会话落盘收尾。

        收尾序列与 print / RPC 共用
        （:func:`~braid_coding_agent.modes.lifecycle.shutdown_session`）：
        取消在跑的 run 并等它落盘 → 退订 → 刷输出。会话文件的跨进程锁在这里交出去。
        """
        self._input.close()
        await self._drain_aborts()
        await shutdown_session(self._session, unsubscribe=self._unsubscribe, flush=self._out.flush)

    # ---------------------------------------------------------------- 输出

    def _show_banner(self) -> None:
        if not self._options.banner:
            return
        renderer = self._renderer
        if not renderer.visual:
            renderer.write_line(f"{APP_NAME} {__version__} · {_model_label(self._session.model)}")
            renderer.write_line(self._session_line())
            renderer.notice(
                "输入 /help 查看命令；Ctrl+C 取消当前回答，空闲时 Ctrl+C 或 Ctrl+D 退出"
            )
            return
        status = self._session.context_status()
        manager = self._session.session
        path = manager.get_session_file()
        threshold = f"{status.threshold} tokens" if status.threshold is not None else "关"
        renderer.rule()
        renderer.section(f"{APP_NAME} {__version__}  ·  交互会话")
        renderer.key_value(
            [
                ("模型", _model_label(self._session.model)),
                ("工作目录", manager.get_cwd()),
                ("会话文件", path if path is not None else "内存（不落盘）"),
            ]
        )
        renderer.progress(
            "上下文", status.percent, f"{status.tokens} / {status.context_window} tokens"
        )
        renderer.notice(
            f"累计费用 ${status.totals.cost_total:.4f} · 工具 {status.tool_count} 个 · "
            f"自动压缩触发线 {threshold}"
        )
        renderer.rule()
        renderer.notice("输入 /help 查看命令；Ctrl+C 取消当前回答，空闲时 Ctrl+C 或 Ctrl+D 退出")

    def _session_line(self) -> str:
        manager = self._session.session
        path = manager.get_session_file()
        where = path if path is not None else "内存（不落盘）"
        return f"会话：{where} · cwd {manager.get_cwd()}"


def _cache_hit_line(totals: SessionTotals) -> str:
    """缓存命中率那一行。分母是输入侧三类 token，输出不计入。

    没有任何输入 token 时（还没发过请求）写"暂无"，而不是 0%——"一次都没读"与
    "读了但全没命中"是两种不同的状态。
    """
    prompt = totals.input + totals.cache_read + totals.cache_write
    if not prompt:
        return "暂无（还没有产生输入 token）"
    return f"{totals.cache_hit_rate:.1%}（读 {totals.cache_read} / 输入 {prompt} tokens）"


def _context_lines(status: ContextStatus) -> list[str]:
    """``/status`` 与 ``/context`` 共用的三行：窗口、占用、压缩阈值与剩余空间。

    压缩关闭时明确写"关"，并把三个数字一并省略：显示一条不存在的触发线会让用户
    以为系统还在盯着上下文。
    """
    lines = [
        f"上下文：{status.model} · 窗口 {status.context_window} tokens",
        f"占用：{status.tokens} tokens（usage {status.usage_tokens} + 估算 "
        f"{status.trailing_tokens}） · {status.percent:.1f}%",
    ]
    if status.threshold is None:
        lines.append("自动压缩：关（本次进程不设触发线）")
    else:
        lines.append(
            f"自动压缩：开 · 预留 {status.reserve_tokens} · 触发线 {status.threshold} tokens"
            f" · 剩余 {status.remaining_tokens} tokens"
        )
    return lines


def _model_label(model: Model) -> str:
    return f"{model.provider}/{model.id}"


def _plan_mode_label(status: ContextStatus) -> str:
    """``/status`` 里的模式一行。没装配规划模式时说明权限模式就够。"""
    mode = status.plan_mode
    if mode is None:
        return "未装配规划模式"
    if mode.active:
        goal = f" · 目标 {mode.goal}" if mode.goal else ""
        plan = f" · 第 {mode.revision} 版计划待批" if mode.has_plan else ""
        return f"规划中（只读）{goal}{plan}"
    if mode.has_plan:
        label = "已批准" if mode.approved else "未批准"
        return f"正常执行 · 第 {mode.revision} 版计划{label}"
    return "正常执行"
