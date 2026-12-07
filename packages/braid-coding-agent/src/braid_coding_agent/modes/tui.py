"""全屏 TUI：prompt_toolkit 负责交互与布局，Rich 负责内容渲染。

这一层只做装配：订阅会话事件、把快照交给渲染层、绑定按键、把用户输入转成
会话动作。Agent 循环、工具执行与会话存储都在 ``AgentSession`` 里，界面通过
公开方法（``prompt`` / ``abort`` / ``set_model`` / ``checkpoints``）使用它们。

内容区是四个 :class:`RichControl`：会话记录、计划、状态栏与浮层。它们只在
内容真正变化时重新渲染（缓存键含快照版本号），按键与光标移动不会触发 Rich
重绘。agent 回合作后台任务运行，事件循环始终可读键，因此 Ctrl+C、Esc、
Ctrl+D 与窗口变化在生成过程中一样即时生效。
"""

from __future__ import annotations

import asyncio
import os
import re
import time
from collections.abc import Callable, Hashable, Iterator
from contextlib import suppress
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from prompt_toolkit.application import Application, get_app
from prompt_toolkit.buffer import Buffer
from prompt_toolkit.completion import CompleteEvent, Completer, Completion
from prompt_toolkit.document import Document
from prompt_toolkit.filters import Condition
from prompt_toolkit.input import Input as PtInput
from prompt_toolkit.key_binding import KeyBindings, KeyPressEvent
from prompt_toolkit.layout import Layout
from prompt_toolkit.layout.containers import (
    ConditionalContainer,
    Float,
    FloatContainer,
    HSplit,
    VSplit,
    Window,
)
from prompt_toolkit.layout.controls import BufferControl, FormattedTextControl
from prompt_toolkit.layout.dimension import Dimension
from prompt_toolkit.output import Output as PtOutput
from prompt_toolkit.widgets import Frame

from braid_ai.cancel import CancelToken
from braid_ai.models import EXTENDED_THINKING_LEVELS, get_supported_thinking_levels
from braid_ai.types import EffortSelection
from braid_ai.utils.clock import Clock, SystemClock
from braid_coding_agent import __version__
from braid_coding_agent.checkpoint.git import GitError
from braid_coding_agent.checkpoint.store import CheckpointError
from braid_coding_agent.memory import (
    MEMORY_KINDS,
    STORED_MEMORY_SCOPES,
    MemoryDiagnostic,
    MemoryError,
    MemoryScope,
    MemoryValidationError,
)
from braid_coding_agent.memory.presentation import (
    KIND_LABELS,
    SCOPE_LABELS,
    format_detail_lines,
    parse_add_args,
)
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
from braid_coding_agent.permissions.policy import mode_display, mode_label, restriction_label
from braid_coding_agent.permissions.presentation import prompt_lines
from braid_coding_agent.questions import (
    QuestionAnswer,
    QuestionOption,
    QuestionRequest,
)
from braid_coding_agent.render.batch import RenderBatcher
from braid_coding_agent.render.theme import LIGHT_THEME, Theme
from braid_coding_agent.session.agent_session import AgentSession, ThinkingLevelChangedEvent
from braid_coding_agent.session.context_breakdown import ContextBreakdown
from braid_coding_agent.session.discovery import SessionSummary, list_sessions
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
from braid_coding_agent.statusline import (
    DEFAULT_STATUS_FIELDS,
    STATUS_FIELDS,
    parse_status_fields,
)
from braid_coding_agent.subagents.definitions import (
    agent_template,
    is_valid_agent_name,
)
from braid_coding_agent.subagents.registry import SubagentTask
from braid_coding_agent.subagents.runtime import SubagentRuntime

from .lifecycle import TerminationHandler, shutdown_session
from .repl_commands import CommandSpec
from .skill_commands import conflicting_skill_names, skill_completions, skill_specs
from .tui_control import RichControl
from .tui_model import (
    TUI_COMMAND_NAMES,
    CompletionItem,
    TuiCommand,
    TuiKeyMap,
    TuiModel,
    command_completions,
    parse_tui_command,
)
from .tui_render import (
    ActivityView,
    PromptView,
    RenderBlock,
    TuiRenderState,
    activity_block,
    overlay_blocks,
    plan_block,
    status_block,
    transcript_blocks,
)
from .tui_rich import FragmentLine, overlay_line_count, render_blocks
from .tui_style import build_style

if TYPE_CHECKING:
    from braid_coding_agent.mcp import McpRuntime
    from braid_coding_agent.mcp.tui_panel import McpPanel, McpPanelAction, McpPanelView
    from braid_coding_agent.permissions.model import PermissionAction
    from braid_coding_agent.permissions.panel import PermissionRulesView
    from braid_coding_agent.startup.monitor import StartupMonitor
    from braid_coding_agent.startup.scheduler import BackgroundScheduler

__all__ = ["CompletionView", "Tui", "TuiOptions"]

#: 审批各档的中文标签。``project`` 只在引擎允许写入项目规则时出现。
_APPROVAL_LABELS: dict[str, str] = {
    "once": "允许一次",
    "session": "本会话内允许",
    "project": "写入项目规则并允许",
    "deny": "拒绝",
}

#: 规则面板里数字键对应的新规则类别。
_RULE_EFFECT_KEYS: dict[str, PermissionAction] = {
    "1": "allow",
    "2": "ask",
    "3": "deny",
}

#: 执行中标识的 spinner 帧。与 Codex CLI、opencode 用的是同一组盲文点阵。
SPINNER_FRAMES = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
#: spinner 与耗时的推进节拍。10 帧每秒既够顺滑，也不会让终端持续重绘。
ACTIVITY_TICK_SECONDS = 0.1

#: ``/sessions`` 浮层最多列几份会话。选择框放不下更多，更早的用行式 REPL 的路径形式。
_SESSION_LIST_LIMIT = 8
#: ``/rewind`` 清单一次显示几轮。窗口跟着选中项滚动，序号仍是完整清单里的序号。
_REWIND_LIST_LIMIT = 8

_HELP_MARKDOWN = r"""\
| 命令 | 说明 |
|---|---|
| `/help` | 列出命令与按键 |
| `/models` | 打开模型选择框（↑↓ 选择，Enter 确认） |
| `/model <provider/id>` | 直接切换模型 |
| `/effort` | 选择当前模型的思考强度（含 auto） |
| `/effort <auto\|档位>` | 直接设置思考强度 |
| `/resume [序号]` | 选择要恢复的会话；切换后显示那份会话的记录 |
| `/sessions` | `/resume` 的别名 |
| `/rewind` | 从历史提问里选一轮回退过去（可连同文件） |
| `/diff` | 本次会话的文件改动（带语法高亮） |
| `/plan [目标]` | 进入规划模式；`/plan show` 看计划，`/plan approve` 批准，`/plan off` 退出 |
| `/status` | 模型、上下文、费用与权限 |
| `/context` | 上下文明细：系统提示词、工具、MCP、技能、子代理、对话与压缩摘要 |
| `/memory [子命令]` | 查看、检索、新增、修改与删除用户、项目与会话记忆 |
| `/mcp` | 打开 MCP 管理面板；`/mcp <子命令>` 直接查看服务器、工具、Schema 与调用历史 |
| `/statusline [字段,...\|reset]` | 查看或修改底部状态栏字段；不带参数列出全部可选字段 |
| `/permission [子命令]` | 查看或管理权限模式、规则与项目信任 |
| `/permission-mode [default\|auto\|full]` | 选择请求批准、自动审核或完全访问；无参数时打开选择框 |
| `/agents [list\|reload\|create\|show\|switch]` | 查看、创建、重载子代理定义，或切换到子会话 |
| `/tasks [list\|show\|cancel\|send\|clear]` | 查看与管理子代理任务 |
| `/background <任务描述>` | 把当前会话分离成后台 Agent，继续完成一项独立任务 |
| `/skills [关键词]` | 列出可用技能、来源与调用方式 |
| `/skill <名字>` | 只加载技能正文，不立即执行 |
| `/<技能名> [参数]` | 直接调用技能：正文进上下文并立刻开始一轮 |
| `/monitor [specs\|tasks]` | 查看启动检查点、派生指标与后台任务 |
| `/clear` | 开始一个新会话 |
| `/quit` | 退出 |

按键：`Enter` 提交 · `↑↓` 滚动记录（有浮层时选择） · `PageUp/PageDown` 翻页 ·
`Tab` 接受补全 / 多选 · `Esc` 关闭浮层或拒绝审批 · `Ctrl+E` 展开最近一次工具 ·
`Ctrl+C` 中断当前回合 · `Ctrl+D` 退出。
"""


@dataclass(slots=True, frozen=True)
class CompletionView:
    """当前补全弹窗的只读投影。"""

    items: tuple[CompletionItem, ...] = ()
    selected: int = 0

    @property
    def active(self) -> bool:
        return bool(self.items)

    @property
    def current(self) -> CompletionItem | None:
        if not self.items:
            return None
        return self.items[min(self.selected, len(self.items) - 1)]


class TuiOptions:
    """全屏 TUI 的显示与交互选项。"""

    def __init__(
        self,
        *,
        theme: Theme = LIGHT_THEME,
        color: bool = True,
        keymap: TuiKeyMap | None = None,
        activity_height: int = 6,
        banner: bool = True,
    ) -> None:
        self.theme = theme
        self.color = color
        self.keymap = keymap or TuiKeyMap()
        self.activity_height = max(3, activity_height)
        self.banner = banner


class _DurablePresenter:
    """把 Durable 命令输出写进 TUI 的会话记录。"""

    def __init__(self, model: TuiModel) -> None:
        self._model = model

    def section(self, title: str) -> None:
        self._model.on_markdown(f"**{title}**")

    def notice(self, text: str) -> None:
        self._model.on_notice(text)

    def write_line(self, text: str, style: str | None = None) -> None:
        self._model.on_notice(text, role=style or "muted")

    def error(self, text: str) -> None:
        self._model.on_notice(text, role="err")

    def markdown(self, text: str) -> None:
        self._model.on_markdown(text)


class _CommandCompleter(Completer):
    """把 tui_model 的候选接到 prompt_toolkit 的 Buffer。"""

    def __init__(self, source: Callable[[str], tuple[CompletionItem, ...]]) -> None:
        self._source = source

    def get_completions(
        self, document: Document, complete_event: CompleteEvent
    ) -> Iterator[Completion]:
        del complete_event
        for item in self._source(document.text):
            yield Completion(
                item.insert,
                start_position=-len(document.text),
                display=item.usage,
                display_meta=item.summary,
            )


@dataclass(slots=True)
class _ApprovalPending:
    """等待用户裁决的一次权限请求。"""

    prompt: PermissionPrompt
    future: asyncio.Future[ApprovalAnswer]
    selected: int = 0

    @property
    def options(self) -> tuple[str, ...]:
        return self.prompt.options

    def answer(self, scope: str) -> ApprovalAnswer:
        if scope == "deny":
            return ApprovalAnswer(scope="deny", note="用户在终端拒绝")
        return ApprovalAnswer(scope=scope)  # pyright: ignore[reportArgumentType]

    def resolve(self, scope: str) -> None:
        if not self.future.done():
            self.future.set_result(self.answer(scope))


@dataclass(slots=True)
class _QuestionPending:
    """等待用户回答的一次提问。"""

    request: QuestionRequest
    future: asyncio.Future[QuestionAnswer]
    selected: int = 0
    checked: set[int] = field(default_factory=set[int])

    @property
    def labels(self) -> tuple[str, ...]:
        return tuple(option.label for option in self.request.options)

    def toggle(self) -> None:
        if not self.request.multiple:
            return
        if self.selected in self.checked:
            self.checked.discard(self.selected)
        else:
            self.checked.add(self.selected)

    def resolve(self, answer: QuestionAnswer) -> None:
        if not self.future.done():
            self.future.set_result(answer)


class Tui:
    """一次全屏交互会话的 Application 装配器与生命周期驱动。

    :param session: 初始会话，只通过公开动作使用。
    :param build_session: 换会话（``/clear``、``/sessions`` 选一份旧会话）时的装配回调。
        与行式 REPL 同一个契约：给一个新的 ``SessionManager``，还一个新的 ``AgentSession``。
    :param models: 模型目录，``/models`` 用它列清单。
    :param keys: 可选的输入源（无头测试注入 ``create_pipe_input``）。
    :param output: 可选的输出源（无头测试注入 ``DummyOutput``）。
    :param options: 主题、颜色与快捷键。
    """

    def __init__(
        self,
        *,
        session: AgentSession,
        build_session: Callable[[SessionManager], AgentSession] | None = None,
        models: Any,
        keys: PtInput | None = None,
        output: PtOutput | None = None,
        options: TuiOptions | None = None,
        clock: Any = None,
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
        self._mcp = mcp
        self._mcp_panel: McpPanel | None = None
        self._rules_panel: PermissionRulesPanel | None = None
        self._subagents = subagents
        self._monitor = monitor
        self._scheduler = scheduler
        self._on_ready = on_ready
        self._render_started = False
        self._first_turn_marked = False
        self._batch = RenderBatcher(self._flush_invalidate)
        self._unsubscribe_scheduler: Callable[[], None] = (
            scheduler.subscribe(lambda task: self._batch.request())
            if scheduler is not None
            else lambda: None
        )
        self._keys = keys
        self._output = output
        self._options = options if options is not None else TuiOptions()
        self._clock: Clock = clock if clock is not None else SystemClock()
        #: 最近一次 ``/sessions`` 列出的会话。序号只在这一次清单里有效。
        self._session_choices: list[SessionSummary] = []
        #: 当前会话文件的绝对路径，用于在清单里标出"哪一份是现在这份"。
        self._session_current_path: str | None = None
        #: 回退选择框里的位置与它的显示文本，序号与 ``/rewind <序号>`` 一致。
        #: 显示文本随清单一次算好：每帧重建会和流式输出抢同一段时间。
        self._rewind_menu: tuple[tuple[RewindTarget, str], ...] = ()
        #: 已报过同名冲突的技能名。冲突只提示一次，避免每次敲命令都刷屏。
        self._reported_skill_conflicts: set[str] = set()

        self._model = TuiModel(
            model=session.model,
            theme=self._options.theme,
            color=self._options.color,
            permission_mode=self._permission_mode(),
            statusline_fields=statusline_fields,
        )
        # 带着旧会话启动时（``-c`` / ``--session``），记录区一建立就是上一轮的末尾。
        self._model.replay(session.agent.state.messages)
        self._termination = TerminationHandler()
        self._unsubscribe: Callable[[], None] | None = None
        self._turn_task: asyncio.Task[None] | None = None
        self._watch_task: asyncio.Task[None] | None = None
        self._turn_started_at: float | None = None
        self._spinner_index = 0
        self._exit_code = 0
        self._overlay: str | None = None
        self._selected_model_index = 0
        #: ``/effort`` 自己输出反馈时，抑制事件通道重复打印同一条切换提示。
        self._suppress_thinking_notice = False
        self._completion: tuple[CompletionItem, ...] = ()
        self._completion_selected = 0
        #: 记录区的滚动位置；``None`` 表示跟随末尾。``before_render`` 每帧把它
        #: 写进窗口与内容控件的光标行，避免 prompt_toolkit 把位置拉回顶部。
        self._scroll_top: int | None = None
        #: 审批或提问浮层的滚动位置。卡片高度超过终端时，PageUp/PageDown 调整它。
        self._prompt_scroll = 0
        self._faux = getattr(session.agent, "_faux", None)
        self._approval: _ApprovalPending | None = None
        self._question: _QuestionPending | None = None
        self._banner = self._banner_lines() if self._options.banner else ()
        # 上下文统计要遍历整棵会话树；流式增量每片都算会把事件循环拖住。
        self._status_at = 0.0
        #: 已经问过审批的那一版计划（版本号 + 提交时间）。换会话时重置。
        state = session.plan_mode.state if session.plan_mode is not None else None
        self._plan_prompted: tuple[int, str | None] | None = (
            (state.revision, state.updated_at) if state is not None and state.has_plan else None
        )

        self._buffer = Buffer(
            completer=_CommandCompleter(self._completions_for),
            complete_while_typing=False,
            multiline=False,
            on_text_changed=self._on_input_changed,
        )
        self._buffer.accept_handler = self._on_buffer_accept
        self._history_window: Window | None = None
        self._history_control: RichControl | None = None
        self._overlay_window: Window | None = None
        self._overlay_control: RichControl | None = None
        self._input_window: Window | None = None
        self._activity_control: RichControl | None = None
        self._app: Application[int] | None = None

    # ------------------------------------------------------------ 只读状态

    def _permission_mode(self) -> str:
        engine = self._session.permission_engine
        if engine is None:
            return "off"
        return mode_display(engine.settings.mode, engine.settings.restriction)

    def _banner_lines(self) -> tuple[str, ...]:
        model = f"{self._session.model.provider}/{self._session.model.id}"
        cwd = self._session.session.get_cwd()
        return (
            f"braid {__version__} · {model}",
            cwd,
            "/help 查看命令 · Ctrl+C 中断 · Ctrl+D 退出",
        )

    @property
    def session(self) -> AgentSession:
        return self._session

    @property
    def model(self) -> TuiModel:
        return self._model

    @property
    def completion(self) -> CompletionView:
        return CompletionView(items=self._completion, selected=self._completion_selected)

    def notify(self, text: str, role: str = "warn") -> None:
        """把后台诊断写进记录区，刷新交给渲染批处理。"""
        self._model.on_notice(text, role=role)
        self._invalidate()

    @property
    def application(self) -> Application[int]:
        if self._app is None:
            raise RuntimeError("Application 尚未装配，先调用 build_application()")
        return self._app

    # ------------------------------------------------------------ 控件树

    def build_application(self) -> Application[int]:
        """装配完整控件树，返回 Application。重复调用返回同一实例。"""
        if self._app is not None:
            return self._app
        self._history_control = RichControl(self._history_source)
        self._history_window = Window(
            self._history_control,
            wrap_lines=False,
            allow_scroll_beyond_bottom=True,
            height=Dimension(weight=1),
        )
        plan_window = Window(
            RichControl(self._plan_source),
            wrap_lines=False,
            height=Dimension(min=1, max=self._options.activity_height),
        )
        status_window = Window(
            RichControl(self._status_source),
            wrap_lines=False,
            height=1,
            style="class:status",
        )
        # Codex CLI 风格：执行中的标识独占状态栏与输入框之间的一行，空闲时整行收起。
        self._activity_control = RichControl(self._activity_source)
        activity_window = Window(
            self._activity_control,
            wrap_lines=False,
            height=1,
        )
        prompt_window = Window(
            FormattedTextControl([("class:accent", "braid> ")], focusable=False),
            width=7,
            height=Dimension(min=1, max=1),
        )
        input_window = Window(
            BufferControl(buffer=self._buffer),
            height=Dimension(min=1, max=1),
        )
        self._input_window = input_window
        # Claude Code 风格：输入框用可见边框圈起来，提示与内容都在框内。
        input_box = Frame(
            VSplit([prompt_window, input_window]),
            title=" 消息 ",
            height=3,
        )
        self._overlay_control = RichControl(self._overlay_source, focusable=True)
        overlay_window = Window(
            self._overlay_control,
            wrap_lines=False,
        )
        self._overlay_window = overlay_window
        root = FloatContainer(
            content=HSplit(
                [
                    self._history_window,
                    ConditionalContainer(plan_window, filter=Condition(self._plan_visible)),
                    status_window,
                    ConditionalContainer(activity_window, filter=Condition(self._activity_visible)),
                    input_box,
                ]
            ),
            floats=[
                Float(
                    content=ConditionalContainer(
                        overlay_window, filter=Condition(self._overlay_active)
                    ),
                    # 输入框 3 行、状态栏 1 行；浮层画在它们上方，不遮挡焦点控件。
                    bottom=4,
                    left=1,
                    right=1,
                    height=self._overlay_height,
                )
            ],
        )
        self._app = Application(
            layout=Layout(root, focused_element=input_window),
            key_bindings=self._build_key_bindings(),
            style=build_style(self._options.theme),
            full_screen=True,
            mouse_support=False,
            erase_when_done=True,
            min_redraw_interval=0.016,
            max_render_postpone_time=0.01,
            terminal_size_polling_interval=0.5,
            before_render=self._before_render,
            after_render=self._after_render,
            input=self._keys,
            output=self._output,
        )
        return self._app

    # ------------------------------------------------------------ 内容来源

    def _history_source(self, width: int) -> tuple[Hashable, list[FragmentLine]]:
        snapshot = self._model.snapshot()
        blocks = transcript_blocks(snapshot, banner=self._banner)
        if snapshot.streaming_answer and blocks and blocks[-1].kind == "answer":
            blocks = (
                *blocks[:-1],
                RenderBlock(kind="answer", text=blocks[-1].text, state="streaming"),
            )
        lines = render_blocks(
            blocks, width=width, theme=self._options.theme, color=self._options.color
        )
        return (snapshot.revision, self._banner, width), lines

    def _plan_source(self, width: int) -> tuple[Hashable, list[FragmentLine]]:
        snapshot = self._model.snapshot()
        block = plan_block(snapshot)
        if block is None:
            return (snapshot.revision, width), [[]]
        lines = render_blocks(
            (block,), width=width, theme=self._options.theme, color=self._options.color
        )
        return (snapshot.revision, width), lines

    def _status_source(self, width: int) -> tuple[Hashable, list[FragmentLine]]:
        snapshot = self._model.snapshot()
        lines = render_blocks(
            (status_block(snapshot),),
            width=width,
            theme=self._options.theme,
            color=self._options.color,
        )
        return (snapshot.revision, width), lines

    def _activity_source(self, width: int) -> tuple[Hashable, list[FragmentLine]]:
        view = self._activity_view()
        if view is None:
            return ("idle",), [[]]
        block = activity_block(view)
        lines = render_blocks(
            (block,), width=width, theme=self._options.theme, color=self._options.color
        )
        # 键里带 spinner 帧与秒级耗时：同一条阶段文案也会随节拍重绘。
        return ((block.label, block.state, block.text), width), lines

    def _activity_visible(self) -> bool:
        return self._turn_task is not None and not self._turn_task.done()

    def _activity_view(self) -> ActivityView | None:
        if not self._activity_visible() or self._turn_started_at is None:
            return None
        return ActivityView(
            frame=SPINNER_FRAMES[self._spinner_index % len(SPINNER_FRAMES)],
            label=self._activity_label(),
            elapsed_seconds=time.monotonic() - self._turn_started_at,
        )

    def _activity_label(self) -> str:
        """按当前最具体的事实给出阶段文案，越靠前越能解释"在等什么"。"""
        if self._approval is not None:
            return "等待权限确认"
        if self._question is not None:
            return "等待回答"
        snapshot = self._model.snapshot()
        for card in reversed(snapshot.tool_cards):
            if card.status == "running":
                return f"执行 {card.label.split()[0]}"
        if snapshot.thinking is not None:
            return "思考中"
        if snapshot.streaming_answer:
            return "生成回答"
        return "准备工作区"

    def _overlay_source(self, width: int) -> tuple[Hashable, list[FragmentLine]]:
        blocks = overlay_blocks(self._render_state())
        lines = render_blocks(
            blocks, width=width, theme=self._options.theme, color=self._options.color
        )
        return (blocks, width), lines

    def _render_state(self) -> TuiRenderState:
        return TuiRenderState(
            color=self._options.color,
            overlay=self._overlay,
            completion=self._completion,
            completion_selected=self._completion_selected,
            completion_capacity=max(1, self._options.activity_height - 1),
            model_options=tuple(self._model_options()),
            effort_options=tuple(self._effort_options()),
            permission_mode_options=tuple(self._permission_mode_options()),
            session_options=tuple(self._session_options()),
            rewind_options=tuple(self._rewind_options()),
            rewind_capacity=_REWIND_LIST_LIMIT,
            selection_selected=self._selected_model_index,
            selection_current=(
                f"{self._session.model.provider}/{self._session.model.id}"
                if self._overlay == "models"
                else (
                    self._session.thinking_level
                    if self._overlay == "effort"
                    else (
                        self._permission_mode_current()
                        if self._overlay == "permission-mode"
                        else ""
                    )
                )
            ),
            selection_detail=(
                self._effort_detail()
                if self._overlay == "effort"
                else (self._permission_mode_detail() if self._overlay == "permission-mode" else "")
            ),
            prompt=self._prompt_view(),
            mcp=self._mcp_view(),
            rules=self._rules_view(),
            banner=self._banner,
            activity=self._activity_view(),
        )

    def _prompt_view(self) -> PromptView | None:
        if self._approval is not None:
            pending = self._approval
            return self._with_prompt_note(
                PromptView(
                    kind="approval",
                    title="权限请求",
                    lines=prompt_lines(pending.prompt),
                    options=tuple(_APPROVAL_LABELS.get(scope, scope) for scope in pending.options),
                    selected=pending.selected,
                    hint=(
                        "↑↓ 选择 · Enter 确认 · y 一次 / s 本会话 / p 项目规则 / n 拒绝 · Esc 拒绝"
                    ),
                )
            )
        if self._question is not None:
            pending = self._question
            request = pending.request
            lines = [request.question]
            if request.header:
                lines.insert(0, request.header)
            options: list[str] = []
            for option in request.options:
                label = option.label
                if option.description:
                    label = f"{label}（{option.description}）"
                options.append(label)
            hint = (
                "↑↓ 选择 · Tab 多选 · Enter 确认 · 直接输入文字回答 · Esc 取消"
                if request.multiple
                else "↑↓ 选择 · Enter 确认 · 直接输入文字回答 · Esc 取消"
            )
            return self._with_prompt_note(
                PromptView(
                    kind="question",
                    title="提问",
                    lines=tuple(lines),
                    options=tuple(options),
                    selected=pending.selected,
                    checked=tuple(sorted(pending.checked)),
                    multiple=request.multiple,
                    hint=hint,
                )
            )
        return None

    def _with_prompt_note(self, view: PromptView) -> PromptView:
        """卡片超出可用高度时，在正文顶部写明滚动方式。"""
        if not self._prompt_overflows(view):
            return view
        return replace(view, note="内容超出屏幕，PageUp/PageDown 滚动")

    def _prompt_overflows(self, view: PromptView) -> bool:
        _, rows = self._terminal_size()
        limit = max(1, rows - 5)
        probe = TuiRenderState(color=self._options.color, prompt=view)
        count = overlay_line_count(probe, width=self._overlay_width(), theme=self._options.theme)
        return count > limit

    def _mcp_view(self) -> McpPanelView | None:
        if self._overlay != "mcp" or self._mcp_panel is None:
            return None
        return self._mcp_panel.view(self._mcp_page_size())

    def _rules_view(self) -> PermissionRulesView | None:
        if self._overlay != "rules" or self._rules_panel is None:
            return None
        return self._rules_panel.view(self._mcp_page_size())

    def _mcp_page_size(self) -> int:
        """浮层去掉边框、提示与消息行之后可用的正文行数。"""
        _, rows = self._terminal_size()
        return max(4, rows - 11)

    def _plan_visible(self) -> bool:
        return self._model.snapshot().plan is not None

    def _overlay_active(self) -> bool:
        return (
            self._overlay is not None
            or bool(self._completion)
            or self._approval is not None
            or self._question is not None
        )

    def _terminal_size(self) -> tuple[int, int]:
        if self._app is None:
            return (80, 24)
        size = self._app.output.get_size()
        return (size.columns, size.rows)

    def _overlay_width(self) -> int:
        columns, _ = self._terminal_size()
        return max(8, columns - 2)

    def _overlay_height(self) -> int:
        """浮层高度取实际渲染行数，封顶在状态栏与输入框之上。"""
        _, rows = self._terminal_size()
        count = overlay_line_count(
            self._render_state(),
            width=self._overlay_width(),
            theme=self._options.theme,
        )
        return max(1, min(count, max(1, rows - 5)))

    def _before_render(self, app: Application[int]) -> None:
        """每帧把记录区与浮层的滚动位置写进对应窗口与内容控件。

        跟随末尾时取当前内容的最后一行；否则用用户指定的位置。内容行数从
        控件当前帧取，窗口高度沿用上一帧：流式输出在同一帧里增长几十行时，
        只用上一帧的 ``content_height`` 会让视口停在旧底部。
        """
        self._sync_history_scroll(app)
        self._sync_prompt_scroll(app)

    def _sync_history_scroll(self, app: Application[int]) -> None:
        window = self._history_window
        control = self._history_control
        if window is None or control is None:
            return
        info = window.render_info
        if info is None:
            app.invalidate()
            return
        content_height = control.line_count(info.window_width)
        max_scroll = max(0, content_height - info.window_height)
        if self._scroll_top is None:
            target = max_scroll
        else:
            target = max(0, min(self._scroll_top, max_scroll))
            if target >= max_scroll:
                self._scroll_top = None
        window.vertical_scroll = target
        control.scroll_hint = target

    def _sync_prompt_scroll(self, app: Application[int]) -> None:
        """审批或提问卡片超过窗口高度时，把用户指定的位置写进浮层。"""
        window = self._overlay_window
        control = self._overlay_control
        if window is None or control is None:
            return
        if self._approval is None and self._question is None:
            self._prompt_scroll = 0
            window.vertical_scroll = 0
            control.scroll_hint = 0
            return
        info = window.render_info
        if info is None:
            app.invalidate()
            return
        content_height = control.line_count(info.window_width)
        max_scroll = max(0, content_height - info.window_height)
        self._prompt_scroll = max(0, min(self._prompt_scroll, max_scroll))
        window.vertical_scroll = self._prompt_scroll
        control.scroll_hint = self._prompt_scroll

    def _prompt_scroll_by(self, delta: int) -> bool:
        """审批或提问等待中，PageUp/PageDown 滚动卡片。返回是否消费了按键。"""
        if self._approval is None and self._question is None:
            return False
        window = self._overlay_window
        control = self._overlay_control
        if window is None or control is None:
            return True
        info = window.render_info
        if info is None:
            return True
        content_height = control.line_count(info.window_width)
        max_scroll = max(0, content_height - info.window_height)
        self._prompt_scroll = max(0, min(max_scroll, self._prompt_scroll + delta))
        window.vertical_scroll = self._prompt_scroll
        control.scroll_hint = self._prompt_scroll
        self._invalidate()
        return True

    def _scroll_by(self, delta: int) -> None:
        window = self._history_window
        control = self._history_control
        if window is None or control is None:
            return
        info = window.render_info
        if info is None:
            return
        content_height = control.line_count(info.window_width)
        max_scroll = max(0, content_height - info.window_height)
        current = info.vertical_scroll
        target = max(0, min(max_scroll, current + delta))
        self._scroll_top = None if target >= max_scroll else target
        window.vertical_scroll = target
        control.scroll_hint = target
        self._invalidate()

    def _invalidate(self) -> None:
        self._batch.request()

    def _flush_invalidate(self) -> None:
        with suppress(RuntimeError):
            get_app().invalidate()

    def _after_render(self, app: Application[int]) -> None:
        """第一帧画完后启动后台初始化，保证首次界面先出现。"""
        del app
        if self._render_started:
            return
        self._render_started = True
        if self._monitor is not None:
            self._monitor.mark("tui_first_render")
        if self._on_ready is not None:
            self._on_ready()

    def _on_input_changed(self, buffer: Buffer) -> None:
        """输入变化时刷新补全；审批等待中允许 y/s/n 直达。"""
        if self._approval is not None:
            spec = buffer.text.strip().lower()
            if spec in ("y", "s", "n"):
                buffer.text = ""
                self._resolve_approval(spec)
                return
        items = self._completions_for(buffer.text)
        if items == self._completion:
            return
        self._completion = items
        self._completion_selected = 0
        self._invalidate()

    # ------------------------------------------------------------ 键绑定

    def _build_key_bindings(self) -> KeyBindings:
        kb = KeyBindings()
        km = self._options.keymap

        @kb.add("c-c", eager=True)
        async def cancel(event: KeyPressEvent) -> None:
            if self._approval is not None:
                self._resolve_approval("n")
                return
            if self._question is not None:
                self._cancel_question()
                return
            if self._turn_task is not None and not self._turn_task.done():
                await self._session.abort()
            else:
                event.app.exit(result=0)

        @kb.add("c-d", eager=True)
        def exit_app(event: KeyPressEvent) -> None:
            event.app.exit(result=0)

        @kb.add("up", eager=True)
        def scroll_up(event: KeyPressEvent) -> None:
            del event
            if self._move_selection(-1):
                return
            if self._overlay is not None:
                self._overlay_move(-1)
                return
            if self._completion:
                self._complete_move(-1)
                return
            self._scroll_by(-1)

        @kb.add("down", eager=True)
        def scroll_down(event: KeyPressEvent) -> None:
            del event
            if self._move_selection(1):
                return
            if self._overlay is not None:
                self._overlay_move(1)
                return
            if self._completion:
                self._complete_move(1)
                return
            self._scroll_by(1)

        # 只在选择浮层打开时接管 Enter；无浮层时不匹配，让 Buffer 的
        # accept_handler 照常提交消息（不能无条件绑定，否则会吞掉提交）。
        @kb.add("enter", filter=Condition(self._overlay_selecting), eager=True)
        def confirm_selection(event: KeyPressEvent) -> None:
            event.app.create_background_task(self._overlay_confirm())

        @kb.add("tab", eager=True)
        def accept_completion(event: KeyPressEvent) -> None:
            del event
            if self._question is not None:
                if self._question.request.multiple:
                    self._question.toggle()
                    self._invalidate()
                return
            if self._approval is not None:
                self._resolve_approval("")
                return
            if self._overlay is not None:
                self._overlay_confirm_sync()
                return
            if self._completion:
                self._complete_accept()

        @kb.add("pageup", eager=True)
        def page_up(event: KeyPressEvent) -> None:
            del event
            if self._prompt_scroll_by(-10):
                return
            if self._mcp_open():
                self._mcp_page(-1)
                return
            self._scroll_by(-10)

        @kb.add("pagedown", eager=True)
        def page_down(event: KeyPressEvent) -> None:
            del event
            if self._prompt_scroll_by(10):
                return
            if self._mcp_open():
                self._mcp_page(1)
                return
            self._scroll_by(10)

        @kb.add("e", filter=Condition(self._mcp_open), eager=True)
        def mcp_toggle(event: KeyPressEvent) -> None:
            del event
            self._mcp_shortcut("e")

        @kb.add("r", filter=Condition(self._mcp_open), eager=True)
        def mcp_reconnect(event: KeyPressEvent) -> None:
            del event
            self._mcp_shortcut("r")

        @kb.add("f", filter=Condition(self._mcp_open), eager=True)
        def mcp_refresh(event: KeyPressEvent) -> None:
            del event
            self._mcp_shortcut("f")

        @kb.add("h", filter=Condition(self._mcp_open), eager=True)
        def mcp_history(event: KeyPressEvent) -> None:
            del event
            self._mcp_shortcut("h")

        @kb.add("l", filter=Condition(self._mcp_open), eager=True)
        def mcp_load(event: KeyPressEvent) -> None:
            del event
            self._mcp_shortcut("l")

        @kb.add("L", filter=Condition(self._mcp_open), eager=True)
        def mcp_reload(event: KeyPressEvent) -> None:
            del event
            self._mcp_shortcut("L")

        @kb.add("D", filter=Condition(self._rules_open), eager=True)
        def rules_delete(event: KeyPressEvent) -> None:
            del event
            self._rules_shortcut("D")

        @kb.add("M", filter=Condition(self._rules_open), eager=True)
        def rules_move(event: KeyPressEvent) -> None:
            del event
            self._rules_shortcut("M")

        @kb.add("S", filter=Condition(self._rules_open), eager=True)
        def rules_scope(event: KeyPressEvent) -> None:
            del event
            self._rules_shortcut("S")

        for key in ("1", "2", "3"):

            @kb.add(key, filter=Condition(self._rules_open), eager=True)
            def rules_effect(event: KeyPressEvent, pressed: str = key) -> None:
                del event
                self._rules_shortcut(pressed)

        @kb.add("c-t", eager=True)
        def toggle_thinking(event: KeyPressEvent) -> None:
            del event
            self._model.toggle_thinking()
            # 展开或收起会改变记录高度；回到跟随末尾，末尾内容立即可见。
            self._scroll_top = None
            self._invalidate()

        @kb.add(km.expand_tool, eager=True)
        def expand_tool(event: KeyPressEvent) -> None:
            del event
            cards = self._model.snapshot().tool_cards
            if cards:
                self._model.toggle_tool(cards[-1].call_id)
                self._scroll_top = None
                self._invalidate()

        @kb.add("escape", eager=True)
        def dismiss(event: KeyPressEvent) -> None:
            del event
            if self._approval is not None:
                self._resolve_approval("n")
                return
            if self._question is not None:
                self._cancel_question()
                return
            if self._mcp_open():
                if self._mcp_panel is not None and self._mcp_panel.back():
                    self._invalidate()
                    return
                self._close_mcp_panel()
                return
            if self._rules_open():
                self._close_rules_panel()
                return
            self._overlay = None
            self._selected_model_index = 0
            self._rewind_menu = ()
            self._completion = ()
            self._completion_selected = 0
            self._invalidate()

        return kb

    def _move_selection(self, delta: int) -> bool:
        """审批或提问等待中，↑↓ 移动高亮项。返回是否消费了按键。"""
        if self._approval is not None:
            total = len(self._approval.options)
            if total:
                self._approval.selected = (self._approval.selected + delta) % total
                self._invalidate()
            return True
        if self._question is not None:
            total = len(self._question.request.options)
            if total:
                self._question.selected = (self._question.selected + delta) % total
                self._invalidate()
            return True
        return False

    # ------------------------------------------------------------ 选择浮层

    def _overlay_selecting(self) -> bool:
        return self._overlay in (
            "models",
            "effort",
            "permission-mode",
            "sessions",
            "rewind",
            "mcp",
        )

    def _overlay_options(self) -> tuple[str, ...]:
        if self._overlay == "effort":
            return tuple(self._effort_options())
        if self._overlay == "permission-mode":
            return tuple(self._permission_mode_options())
        if self._overlay == "sessions":
            return tuple(self._session_options())
        if self._overlay == "rewind":
            return tuple(self._rewind_options())
        return tuple(self._model_options())

    def _effort_options(self) -> tuple[str, ...]:
        """``auto`` 加当前模型声明支持的档位。"""
        return ("auto", *get_supported_thinking_levels(self._session.model))

    def _effort_detail(self) -> str:
        """选择框顶部同时说明保存的选择与当前实际发送值。"""
        effort = self._session.effort
        effective = self._session.thinking_level
        if effort == effective:
            return f"实际生效 {effective}"
        return f"当前选择 {effort} · 实际生效 {effective}"

    def _effort_feedback(self) -> str:
        """选择后的固定反馈；``auto`` 需要把解析结果一起说出来。"""
        effort = self._session.effort
        effective = self._session.thinking_level
        if effort == "auto":
            return f"思考强度：auto（当前 {effective}）"
        if effort == effective:
            return f"思考强度：{effort}"
        return f"思考强度：{effort}（当前 {effective}）"

    def _permission_mode_options(self) -> tuple[str, ...]:
        """模式名与一句话说明；确认时按同一顺序取回模式名。"""
        return tuple(f"{mode:<8} {mode_label(mode)}" for mode in PERMISSION_MODES)

    def _permission_mode_current(self) -> str:
        engine = self._session.permission_engine
        if engine is None:
            return ""
        return f"{engine.settings.mode:<8} {mode_label(engine.settings.mode)}"

    def _permission_mode_detail(self) -> str:
        engine = self._session.permission_engine
        if engine is None:
            return ""
        return f"当前限制：{restriction_label(engine.settings.restriction)}"

    def _open_permission_mode_overlay(self) -> None:
        engine = self._session.permission_engine
        if engine is None:
            self._model.on_notice("本次运行没有装配权限引擎", role="err")
            return
        current = engine.settings.mode
        self._overlay = "permission-mode"
        self._selected_model_index = (
            PERMISSION_MODES.index(current) if current in PERMISSION_MODES else 0
        )
        self._completion = ()
        self._completion_selected = 0

    def _set_permission_mode(self, mode: PermissionMode) -> None:
        """切换模式并刷新状态栏；失败信息由命令层统一给出。"""
        self._run_permission_command(f"mode {mode}")
        self._refresh_status()

    async def _set_effort(self, selection: EffortSelection) -> None:
        """设置思考强度并输出一次反馈，事件通道不再重复提示。"""
        self._suppress_thinking_notice = True
        try:
            await self._session.set_effort(selection)
        except Exception as exc:
            self._model.on_notice(f"思考强度切换失败：{exc}", role="err")
            self._invalidate()
            return
        finally:
            self._suppress_thinking_notice = False
        self._model.on_notice(self._effort_feedback())

    def _overlay_move(self, delta: int) -> None:
        """在选择框内循环移动高亮项。"""
        if self._overlay == "rules" and self._rules_panel is not None:
            self._rules_panel.move(delta)
            self._invalidate()
            return
        if self._mcp_open():
            if self._mcp_panel is not None:
                self._mcp_panel.move(delta)
            self._invalidate()
            return
        options = self._overlay_options()
        if not options:
            return
        self._selected_model_index = (self._selected_model_index + delta) % len(options)
        self._invalidate()

    async def _overlay_confirm(self) -> None:
        """Enter：确认高亮项。模型框切模型，会话框切会话，回退框问范围再回退。"""
        if self._mcp_open():
            if self._mcp_panel is None:
                return
            action = self._mcp_panel.activate()
            if action is None:
                self._invalidate()
                return
            await self._run_mcp_action(action)
            return
        options = self._overlay_options()
        if self._overlay == "models" and options:
            index = min(self._selected_model_index, len(options) - 1)
            await self._switch_model(options[index])
        elif self._overlay == "effort" and options:
            index = min(self._selected_model_index, len(options) - 1)
            await self._set_effort(cast(EffortSelection, options[index]))
        elif self._overlay == "permission-mode" and options:
            index = min(self._selected_model_index, len(PERMISSION_MODES) - 1)
            self._overlay = None
            self._selected_model_index = 0
            self._set_permission_mode(PERMISSION_MODES[index])
            self._invalidate()
            return
        elif self._overlay == "sessions" and self._session_choices:
            index = min(self._selected_model_index, len(self._session_choices) - 1)
            self._overlay = None
            self._selected_model_index = 0
            await self._resume_session(index + 1)
            return
        elif self._overlay == "rewind" and self._rewind_menu:
            index = min(self._selected_model_index, len(self._rewind_menu) - 1)
            target = self._rewind_menu[index][0]
            self._overlay = None
            self._selected_model_index = 0
            self._rewind_menu = ()
            self._invalidate()
            await self._rewind_to(target)
            return
        self._overlay = None
        self._selected_model_index = 0
        self._invalidate()

    def _overlay_confirm_sync(self) -> None:
        """Tab：与 Enter 同义的确认。"""
        if self._overlay in ("models", "effort", "permission-mode", "sessions", "rewind", "mcp"):
            self.application.create_background_task(self._overlay_confirm())
        else:
            self._overlay = None
            self._selected_model_index = 0
            self._invalidate()

    # ------------------------------------------------------------ MCP 面板

    def _mcp_open(self) -> bool:
        return self._overlay == "mcp" and self._mcp_panel is not None

    def _open_mcp_panel(self) -> None:
        from braid_coding_agent.mcp.tui_panel import McpPanel

        self._mcp_panel = McpPanel(self._mcp)
        self._overlay = "mcp"
        self._selected_model_index = 0
        self._completion = ()
        self._completion_selected = 0
        if self._overlay_window is not None:
            self.application.layout.focus(self._overlay_window)
        self._invalidate()

    def _close_mcp_panel(self) -> None:
        self._mcp_panel = None
        self._overlay = None
        if self._input_window is not None:
            self.application.layout.focus(self._input_window)
        self._invalidate()

    def _mcp_page(self, direction: int) -> None:
        if self._mcp_panel is not None:
            self._mcp_panel.page(direction, self._mcp_page_size())
        self._invalidate()

    def _mcp_shortcut(self, key: str) -> None:
        if self._mcp_panel is None:
            return
        action = self._mcp_panel.shortcut(key)
        if action is not None:
            self.application.create_background_task(self._run_mcp_action(action))
        self._invalidate()

    async def _run_mcp_action(self, action: McpPanelAction) -> None:
        panel = self._mcp_panel
        runtime = self._mcp
        if panel is None or runtime is None:
            return
        if action.verb == "reload":
            await runtime.reload()
            panel.refresh()
            panel.set_message("已重新读取配置")
            self._invalidate()
            return
        if action.server is None:
            raise ValueError("MCP 动作缺少服务器名")
        if action.verb == "toggle":
            current = runtime.status(action.server)
            if current.state == "disabled":
                status = await runtime.enable(action.server)
            else:
                status = await runtime.disable(action.server)
        elif action.verb == "reconnect":
            status = await runtime.reconnect(action.server)
        else:
            status = await runtime.refresh(action.server)
        panel.refresh()
        message = f"{status.name} → {status.state}"
        if action.verb == "toggle":
            message = f"{message}（仅本次会话）"
        if status.error:
            message = f"{message}（{' '.join(status.error.split())}）"
        panel.set_message(message)
        self._invalidate()

    # ------------------------------------------------------------ 补全导航

    def _complete_move(self, delta: int) -> None:
        """在候选间循环移动选中项，浮层高亮随之更新。"""
        if not self._completion:
            return
        self._completion_selected = (self._completion_selected + delta) % len(self._completion)
        self._invalidate()

    def _complete_accept(self) -> None:
        """用选中候选替换当前行内命令 token，并把光标放到末尾。"""
        if not self._completion:
            return
        chosen = self._completion[self._completion_selected]
        self._buffer.text = chosen.insert
        self._buffer.cursor_position = len(self._buffer.text)
        self._completion = ()
        self._completion_selected = 0
        self._invalidate()

    # ------------------------------------------------------------ 提交与回合

    def _on_buffer_accept(self, buffer: Buffer) -> bool:
        text = buffer.text
        buffer.text = ""
        self._completion = ()
        self._completion_selected = 0
        if self._approval is not None:
            self._resolve_approval(text)
            return True
        if self._question is not None:
            self._resolve_question(text)
            return True
        if self._rules_open():
            if text.startswith("/"):
                self._close_rules_panel()
                self.application.create_background_task(
                    self._handle_command(parse_tui_command(text))
                )
                return True
            self._run_rules_text(text)
            return True
        if text.strip():
            self.application.create_background_task(self._submit(text))
        return True

    async def _submit(self, value: str) -> None:
        text = value.strip()
        if text.startswith("/"):
            await self._handle_command(parse_tui_command(text))
            return
        # 用户消息只由 session 派发的 MessageStartEvent(UserMessage) 写入历史。
        await self._turn(text)

    async def _turn(self, text: str, *, skill: tuple[str, str] | None = None) -> None:
        task = asyncio.current_task()
        self._turn_task = task
        self._turn_started_at = time.monotonic()
        self._spinner_index = 0
        if not self._first_turn_marked:
            self._first_turn_marked = True
            if self._monitor is not None:
                self._monitor.mark("first_turn_start")
        self._invalidate()
        try:
            if skill is None:
                await self._session.prompt(text)
            else:
                await self._session.invoke_skill(*skill)
            await self._ask_plan_decision()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._model.on_notice(str(exc) or type(exc).__name__, role="err")
            self._invalidate()
        finally:
            self._turn_task = None
            self._turn_started_at = None
            self._invalidate()

    def _load_skill_command(self, name: str) -> None:
        """``/skill <名字>``：只把正文装进上下文，不立即执行。"""
        if not name:
            self._model.on_notice("用法：/skill <名字>，或 /<名字> 直接调用", role="err")
            return
        try:
            doc = self._session.load_skill(name)
        except (RuntimeError, ValueError, PermissionError) as exc:
            self._model.on_notice(str(exc), role="err")
            return
        self._model.on_notice(f"已加载技能 {doc.name}，下一回合模型可见")

    async def _invoke_skill(self, name: str, args: str) -> None:
        """``/<技能名>``：加载正文并立刻跑一次 run。"""
        if not name:
            self._model.on_notice("用法：/<技能名> [参数]；/skills 查看清单", role="err")
            return
        self._model.on_notice(f"调用技能 {name}" + (f"（{args}）" if args else ""))
        await self._turn(args, skill=(name, args))

    # ------------------------------------------------------------ 规划模式

    async def _handle_plan(self, args: str) -> None:
        """``/plan`` 子命令：进入、查看、批准、退出，或带目标进入。"""
        mode = self._session.plan_mode
        if mode is None:
            self._model.on_notice("本次运行没有装配规划模式", role="warn")
            return
        if self._turn_task is not None:
            # TUI 在生成期间仍然读键；模式切换只在两次 run 之间成立。
            self._model.on_notice("正在运行，等这一轮结束再切换规划模式", role="warn")
            return
        text = args.strip()
        action = text.partition(" ")[0].lower()
        if action in ("off", "exit", "quit"):
            if not mode.active and not mode.state.has_plan:
                self._model.on_notice("当前不在规划模式")
                return
            state = await self._session.leave_plan_mode()
            self._model.on_notice(f"已退出规划模式，只读限制恢复为 {state.restore_mode}")
            return
        if action in ("approve", "ok"):
            if not mode.state.has_plan:
                self._model.on_notice("还没有可批准的计划", role="err")
                return
            state = await self._session.approve_plan()
            self._model.on_notice(
                f"已批准第 {state.revision} 版计划，只读限制恢复为 {state.restore_mode}", role="ok"
            )
            self.application.create_background_task(self._turn("计划已获批准，按计划开始实施。"))
            return
        if action == "show":
            if not mode.state.has_plan:
                self._model.on_notice("还没有计划")
            else:
                self._model.on_plan_mode(mode.state, "submitted")
            return
        goal = text
        state = await self._session.enter_plan_mode(goal)
        if goal:
            self._model.on_notice(f"已进入规划模式（只读）：{goal}")
            self.application.create_background_task(self._turn(goal))
        else:
            self._model.on_notice("已进入规划模式（只读）：直接说出目标，模型会探索后提交计划")
        self._model.on_plan_mode(state, "entered")

    async def _ask_plan_decision(self) -> None:
        """回合结束后审批刚提交的计划。

        审批放在回合边界：批准会切换权限模式，而系统提示词里的规划段落按回合算，
        同一次 run 里换模式会让提示词与权限打架。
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
        answer = await self.request_question(request, None)
        if answer.cancelled:
            self._model.on_notice("计划保持待批；/plan approve 可批准，/plan off 可退出")
            return
        intent = plan_command_intent(answer.custom)
        if intent == "approve" or PLAN_APPROVAL_APPROVE in answer.selected:
            approved = await self._session.approve_plan()
            self._model.on_notice(
                f"已批准第 {approved.revision} 版计划，只读限制恢复为 {approved.restore_mode}",
                role="ok",
            )
            await self._turn("计划已获批准，按计划开始实施。")
            return
        if intent == "off" or PLAN_APPROVAL_EXIT in answer.selected:
            left = await self._session.leave_plan_mode()
            self._model.on_notice(f"已退出规划模式，只读限制恢复为 {left.restore_mode}")
            return
        if answer.custom.strip().startswith("/"):
            self._model.on_notice(
                "审批浮层只接受序号或修改意见；命令请在输入行执行（计划保持待批）", role="warn"
            )
            return
        note = answer.custom.strip()
        if not note:
            self._model.on_notice("保持规划模式；直接说出要改什么，或 /plan off 退出")
            return
        await mode.revise()
        await self._turn(f"计划需要修改：{note}")

    # ------------------------------------------------------------ 审批与提问

    async def request_approval(
        self, prompt: PermissionPrompt, signal: CancelToken | None
    ) -> ApprovalAnswer:
        """权限引擎的交互通道：浮层里裁决，返回批准范围。

        等待期间的取消来源有三处：界面的 y/s/n 与 Esc、Ctrl+C、以及回合被
        终止时 ``signal`` 变为已取消。三者都只会 resolve 一次。
        """
        loop = asyncio.get_running_loop()
        pending = _ApprovalPending(prompt=prompt, future=loop.create_future())
        self._approval = pending
        self._prompt_scroll = 0
        self._overlay = "approval"
        self._invalidate()
        watcher = asyncio.create_task(self._watch_cancel(signal, lambda: pending.resolve("deny")))
        try:
            return await pending.future
        finally:
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)
            if self._approval is pending:
                self._approval = None
            self._prompt_scroll = 0
            self._overlay = None
            self._invalidate()

    async def request_question(
        self, request: QuestionRequest, signal: CancelToken | None
    ) -> QuestionAnswer:
        """提问工具的交互通道：选项中选，或直接输入文字作答。"""
        loop = asyncio.get_running_loop()
        pending = _QuestionPending(request=request, future=loop.create_future())
        self._question = pending
        self._prompt_scroll = 0
        self._overlay = "question"
        self._invalidate()
        watcher = asyncio.create_task(
            self._watch_cancel(signal, lambda: pending.resolve(QuestionAnswer(cancelled=True)))
        )
        try:
            return await pending.future
        finally:
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)
            if self._question is pending:
                self._question = None
            self._prompt_scroll = 0
            self._overlay = None
            self._invalidate()

    async def _watch_cancel(self, signal: CancelToken | None, action: Callable[[], None]) -> None:
        """轮询取消令牌。``CancelToken`` 只有标志位，没有事件回调。"""
        if signal is None:
            return
        while not signal.cancelled:
            await asyncio.sleep(0.05)
        action()

    def _resolve_approval(self, text: str) -> None:
        pending = self._approval
        if pending is None:
            return
        spec = text.strip().lower()
        if spec in ("n", "no", "deny"):
            scope = "deny"
        elif spec in ("s", "session"):
            scope = "session"
        elif spec in ("p", "project") and "project" in pending.options:
            scope = "project"
        elif spec in ("y", "yes"):
            scope = pending.options[pending.selected] if pending.options else "once"
        else:
            scope = pending.options[pending.selected] if pending.options else "once"
        pending.resolve(scope)
        self._approval = None
        self._prompt_scroll = 0
        self._overlay = None
        self._invalidate()

    def _resolve_question(self, text: str) -> None:
        pending = self._question
        if pending is None:
            return
        answer = self._parse_question(pending, text)
        pending.resolve(answer)
        self._question = None
        self._prompt_scroll = 0
        self._overlay = None
        self._invalidate()

    def _cancel_question(self) -> None:
        pending = self._question
        if pending is None:
            return
        pending.resolve(QuestionAnswer(cancelled=True))
        self._question = None
        self._prompt_scroll = 0
        self._overlay = None
        self._invalidate()

    @staticmethod
    def _parse_question(pending: _QuestionPending, text: str) -> QuestionAnswer:
        """解析提问回答，规则与行式 REPL 一致。

        全部是合法序号 → 按选项回答；其余非空输入 → 原样作为补充文本；
        空输入 → 用高亮项（多选时用已勾选项），都没有就取消。
        """
        spec = text.strip()
        options = pending.request.options
        if spec:
            tokens = [token for token in re.split(r"[,，、\s]+", spec) if token]
            if tokens and all(token.isdigit() for token in tokens):
                values = [int(token) for token in tokens]
                if all(1 <= value <= len(options) for value in values):
                    if not pending.request.multiple:
                        values = values[:1]
                    labels: list[str] = []
                    for value in values:
                        label = options[value - 1].label
                        if label not in labels:
                            labels.append(label)
                    return QuestionAnswer(selected=tuple(labels))
            return QuestionAnswer(custom=spec)
        if pending.request.multiple and pending.checked:
            checked_labels = tuple(options[index].label for index in sorted(pending.checked))
            return QuestionAnswer(selected=checked_labels)
        if options:
            return QuestionAnswer(selected=(options[pending.selected].label,))
        return QuestionAnswer(cancelled=True)

    # ------------------------------------------------------------ 事件

    def _on_event(self, event: Any) -> None:
        if self._suppress_thinking_notice and isinstance(event, ThinkingLevelChangedEvent):
            return
        self._model.handle_event(event)
        now = time.monotonic()
        if now - self._status_at >= 0.25:
            self._refresh_status()
            self._status_at = now
        self._invalidate()

    def _refresh_status(self) -> None:
        status = self._session.context_status()
        background = 0
        if self._subagents is not None:
            background = len(self._subagents.registry.running_background())
        totals = status.totals
        prompt_tokens = totals.input + totals.cache_read + totals.cache_write
        self._model.on_context(
            percent=status.percent,
            cost=totals.cost_total,
            tool_count=status.tool_count,
            background=background,
            permission_mode=self._permission_mode(),
            used_tokens=status.tokens,
            context_remaining=max(status.context_window - status.tokens, 0),
            context_window=status.context_window,
            cache_hit=totals.cache_hit_rate if prompt_tokens else None,
        )

    # ------------------------------------------------------------ 命令

    async def _handle_command(self, command: TuiCommand | None) -> None:
        if command is None:
            self._model.on_notice("无法解析命令")
            self._invalidate()
            return
        name = command.name
        if name == "quit":
            self.application.exit(result=0)
            return
        if name == "help":
            self._model.on_markdown(_HELP_MARKDOWN)
        elif name in ("models", "model"):
            if name == "model" and command.args:
                await self._switch_model(command.args)
            else:
                self._overlay = "models"
                self._selected_model_index = 0
        elif name == "effort":
            if command.args:
                if command.args != "auto" and command.args not in EXTENDED_THINKING_LEVELS:
                    self._model.on_notice(
                        f"不支持的推理强度：{command.args}"
                        f"（可用：auto / {' / '.join(EXTENDED_THINKING_LEVELS)}）"
                    )
                else:
                    await self._set_effort(command.args)
            else:
                self._overlay = "effort"
                options = self._effort_options()
                effective = self._session.thinking_level
                self._selected_model_index = options.index(effective) if effective in options else 0
        elif name in ("sessions", "resume"):
            await self._handle_resume(command.args)
        elif name == "diff":
            await self._show_diff(command.args)
        elif name == "plan":
            await self._handle_plan(command.args)
        elif name == "mcp":
            if command.args.strip():
                from braid_coding_agent.mcp.panel import run_panel

                self._model.on_markdown(await run_panel(self._mcp, command.args))
            else:
                self._open_mcp_panel()
        elif name == "monitor":
            from braid_coding_agent.startup.report import format_monitor_report

            columns, _ = self._terminal_size()
            self._model.on_plain(
                format_monitor_report(
                    self._monitor,
                    self._scheduler,
                    command.args,
                    width=max(20, columns - 2),
                )
            )
        elif name == "status":
            self._refresh_status()
            self._model.on_markdown(self._status_markdown())
        elif name == "context":
            self._refresh_status()
            self._model.on_markdown(self._context_markdown())
        elif name == "memory":
            await self._run_memory_command(command.args)
        elif name == "statusline":
            self._run_statusline_command(command.args)
        elif name == "permission":
            self._run_permission_command(command.args)
        elif name == "permission-mode":
            text = command.args.strip()
            if text:
                self._run_permission_command(f"mode {text}")
                self._refresh_status()
            else:
                self._open_permission_mode_overlay()
        elif name == "permission-rules":
            self._run_permission_rules_command(command.args)
        elif name == "agents":
            await self._show_agents(command.args)
        elif name == "tasks":
            await self._show_tasks(command.args)
        elif name == "background":
            await self._run_background(command.args)
        elif name == "clear":
            await self._clear_session()
        elif name == "rewind":
            await self._handle_rewind(command.args)
        elif name == "compact":
            self._model.on_notice("压缩请在 --simple 模式下使用")
        elif name == "skills":
            self._show_skills(command.args)
        elif name == "skill":
            self._load_skill_command(command.args.strip())
        elif name in self._skill_specs():
            await self._invoke_skill(name, command.args)
        else:
            self._model.on_notice(f"未知命令：/{name}")
        self._invalidate()

    def _completions_for(self, text: str) -> tuple[CompletionItem, ...]:
        """输入行 → 补全候选：内建命令加上当前会话可见的技能。"""
        return command_completions(text, self._skill_items())

    def _skill_items(self) -> tuple[CompletionItem, ...]:
        """技能的补全候选。技能名与 TUI 命令同名时不暴露成 ``/名字``。"""
        reserved = set(TUI_COMMAND_NAMES)
        return tuple(
            CompletionItem(candidate.insert.removeprefix("/"), candidate.hint, candidate.summary)
            for candidate in skill_completions(self._session.skills_loader, reserved)
        )

    def _skill_specs(self) -> dict[str, CommandSpec]:
        reserved = set(TUI_COMMAND_NAMES)
        loader = self._session.skills_loader
        for name in conflicting_skill_names(loader, reserved):
            if name not in self._reported_skill_conflicts:
                self._reported_skill_conflicts.add(name)
                self._model.on_notice(
                    f"技能 {name!r} 与已有命令同名，不能作为 /{name} 调用；改用 /skill {name}",
                    role="err",
                )
        return skill_specs(loader, reserved)

    def _show_skills(self, args: str) -> None:
        """``/skills``：把技能清单渲染成表格，来源、调用方式与约束各占一列。"""
        loader = self._session.skills_loader
        if loader is None:
            self._model.on_notice("本次运行没有装配 Skills", role="warn")
            return
        loader.refresh()
        docs = loader.documents
        if not docs:
            self._model.on_notice(
                "没有发现技能：在 ~/.braid/skills/<名字>/SKILL.md 或 "
                "<项目>/.braid/skills/<名字>/SKILL.md 放一份即可"
            )
            return
        keyword = args.strip().lower()
        reserved = set(TUI_COMMAND_NAMES)
        shown = [
            doc
            for doc in docs
            if not keyword or keyword in doc.name or keyword in doc.description.lower()
        ]
        if not shown:
            self._model.on_notice(f"没有匹配 {args.strip()!r} 的技能")
            return
        lines = ["| 技能 | 来源 | 调用 | 说明 |", "|---|---|---|---|"]
        for doc in shown:
            if not doc.user_invocable:
                how = "仅模型"
            elif doc.disable_model_invocation:
                how = "仅显式"
            elif doc.name in reserved:
                how = "`/skill`"
            else:
                how = f"`/{doc.name}`"
            description = doc.description.replace("|", "\\|")
            lines.append(f"| `{doc.name}` | {doc.source} | {how} | {description} |")
        self._model.on_markdown("\n".join(lines))
        if not keyword:
            self._model.on_notice(
                f"共 {len(docs)} 个技能：/名字 直接调用，/skill <名字> 只加载正文"
            )
        for warning in loader.diagnostics:
            role = "err" if warning.kind == "collision" else "warn"
            self._model.on_notice(f"{warning.kind}: {warning.message}", role=role)

    def _run_permission_command(self, args: str) -> None:
        engine = self._session.permission_engine
        if engine is None:
            self._model.on_notice("本次运行没有装配权限引擎", role="err")
            return
        try:
            parsed = parse_permission_command(args)
        except PermissionCommandError as exc:
            self._model.on_notice(str(exc), role="err")
            return
        result = execute_permission_command(parsed, engine)
        for role, text in result.lines:
            if role == "error":
                self._model.on_notice(text, role="err")
            elif role == "dim":
                self._model.on_notice(text, role="muted")
            else:
                self._model.on_notice(text)

    def _run_permission_rules_command(self, args: str) -> None:
        engine = self._session.permission_engine
        if engine is None:
            self._model.on_notice("本次运行没有装配权限引擎", role="err")
            return
        if self._rules_panel is None:
            self._rules_panel = PermissionRulesPanel(engine)
        if args.strip():
            self._run_rules_text(args)
        self._overlay = "rules"
        self._completion = ()
        self._completion_selected = 0
        self._invalidate()

    def _rules_open(self) -> bool:
        return self._overlay == "rules" and self._rules_panel is not None

    def _close_rules_panel(self) -> None:
        self._rules_panel = None
        self._overlay = None
        if self._input_window is not None:
            self.application.layout.focus(self._input_window)
        self._invalidate()

    def _rules_shortcut(self, key: str) -> None:
        panel = self._rules_panel
        if panel is None:
            return
        try:
            if key == "D":
                panel.remove()
            elif key == "M":
                panel.move_selected(panel.effect)
            elif key == "S":
                panel.cycle_scope()
            elif key in ("1", "2", "3"):
                panel.set_effect(_RULE_EFFECT_KEYS[key])
        except PermissionRulesError as exc:
            panel.set_message(str(exc))
        self._invalidate()

    def _run_rules_text(self, text: str) -> None:
        panel = self._rules_panel
        if panel is None:
            return
        stripped = text.strip()
        if not stripped:
            return
        try:
            verb = stripped.split(maxsplit=1)[0].lower()
            if verb in ("allow", "ask", "deny", "remove", "move", "scope", "effect", "list"):
                panel.command(stripped)
            else:
                panel.add(stripped)
        except PermissionRulesError as exc:
            panel.set_message(str(exc))
        self._invalidate()

    def _status_markdown(self) -> str:
        status = self._session.context_status()
        model = f"{self._session.model.provider}/{self._session.model.id}"
        session_dir = self._session.session.get_session_dir() or "内存会话"
        rows = [
            ("模型", f"`{model}`"),
            ("上下文", f"{status.percent:.1f}%"),
            ("费用", f"${status.totals.cost_total:.4f}"),
            ("缓存命中", f"{status.totals.cache_hit_rate:.1%}"),
            ("工具调用", str(status.tool_count)),
            ("权限模式", self._permission_mode()),
            ("会话", f"`{session_dir}`"),
        ]
        lines = ["| 项目 | 值 |", "|---|---|"]
        lines.extend(f"| {name} | {value} |" for name, value in rows)
        return "\n".join(lines)

    def _context_markdown(self) -> str:
        """``/context``：把上下文总量拆成互不重叠的来源，并给出压缩余量。"""
        status = self._session.context_status()
        breakdown = self._session.context_breakdown(
            subagent_names=self._subagent_names(),
            mcp_servers=self._mcp_server_names(),
        )
        rows = self._breakdown_rows(breakdown)
        rows.append(
            (
                "上下文总量",
                f"{breakdown.total_tokens} tokens · {status.percent:.1f}%"
                f"（usage {status.usage_tokens} + 估算 {status.trailing_tokens}）",
            )
        )
        rows.append(("上下文窗口", f"{status.context_window} tokens"))
        if status.threshold is not None and status.remaining_tokens is not None:
            rows.append(("自动压缩", f"触发线 {status.threshold} · 剩余 {status.remaining_tokens}"))
        if status.queue_length:
            rows.append(("待注入消息", str(status.queue_length)))
        memory_status = self._session.memory_status()
        if memory_status is not None:
            counts = " · ".join(
                f"{SCOPE_LABELS[item.scope]} {item.count}" for item in memory_status.scopes
            )
            rows.append(
                (
                    "记忆加载",
                    f"{counts} · 注入 {memory_status.injected_count} 条"
                    f" · {memory_status.injected_chars} 字符",
                )
            )
            if memory_status.retrieval_mode != "core":
                rows.append(
                    (
                        "记忆检索",
                        f"{memory_status.retrieval_mode} · 命中 {memory_status.retrieved_count} 条"
                        f" · 约 {memory_status.retrieved_tokens} tokens"
                        + (" · 索引待修复" if memory_status.index_dirty else ""),
                    )
                )
        lines = ["| 项目 | 值 |", "|---|---|"]
        lines.extend(f"| {name} | {value} |" for name, value in rows)
        return "\n".join(lines)

    async def _run_memory_command(self, args: str) -> None:
        """``/memory``：TUI 里用非交互参数执行同一套存储操作。"""
        context = self._session.memory
        if context is None:
            self._model.on_notice("本次运行没有装配 Core Memory", role="warn")
            return
        store = context.store
        text = args.strip()
        if not text:
            self._model.on_markdown(self._memory_help_markdown())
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
                self._model.on_notice(durable_unavailable_message(), role="warn")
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
            await run_durable_command(
                service,
                action,
                rest,
                _DurablePresenter(self._model),
            )
            return
        try:
            match action:
                case "list":
                    scope = self._memory_scope_arg(rest)
                    entries = store.list_entries(scope)
                    if not entries:
                        self._model.on_notice("没有记忆")
                        return
                    lines = ["| 记忆 | 范围 | 类别 | 内容 |", "|---|---|---|---|"]
                    for entry in entries:
                        content = entry.first_line.replace("|", "\\|")
                        lines.append(
                            f"| `{entry.id}` | {SCOPE_LABELS[entry.scope]} | "
                            f"{KIND_LABELS[entry.kind]} | {content} |"
                        )
                    self._model.on_markdown("\n".join(lines))
                    self._show_memory_diagnostics(store.diagnostics)
                case "show":
                    if not rest:
                        raise MemoryValidationError("用法：/memory show <id>")
                    entry = store.get(rest)
                    path = store.path_for(entry.scope) / f"{entry.id}.md"
                    self._model.on_markdown(
                        "\n".join(
                            f"- {line}" if line else ""
                            for line in format_detail_lines(entry, path=str(path))
                        )
                    )
                case "add":
                    if not store.access.writable:
                        raise MemoryError("当前会话只能读取记忆，不能新增")
                    scope, kind, content, tags, importance = parse_add_args(rest)
                    entry = store.add(
                        content=content,
                        kind=kind,
                        scope=scope,
                        tags=tags,
                        importance=importance,
                        confidence=1.0,
                    )
                    self._model.on_notice(f"已新增记忆 {entry.id}（{SCOPE_LABELS[entry.scope]}）")
                case "edit":
                    if not store.access.writable:
                        raise MemoryError("当前会话只能读取记忆，不能修改")
                    memory_id, _, content = rest.partition(" ")
                    if not memory_id or not content.strip():
                        raise MemoryValidationError("用法：/memory edit <id> <新内容>")
                    if durable_available():
                        from braid_coding_agent.memory.durable_commands import (
                            DurableCommandService,
                        )
                        from braid_durable import DurableError

                        service = DurableCommandService(
                            session=self._session,
                            models=self._models,
                            clock=self._clock,
                        )
                        try:
                            updated = await service.update(
                                memory_id,
                                content=content.strip(),
                                reason="用户从 /memory edit 修改",
                            )
                        except DurableError as exc:
                            raise MemoryError(str(exc)) from exc
                        self._model.on_notice(f"已更新记忆 {updated.id}")
                        return
                    updated = store.update(memory_id, content=content.strip())
                    self._model.on_notice(f"已更新记忆 {updated.id}")
                case "delete":
                    if not store.access.writable:
                        raise MemoryError("当前会话只能读取记忆，不能删除")
                    confirm = rest.endswith("--yes")
                    memory_id = rest.removesuffix("--yes").strip()
                    if not memory_id:
                        raise MemoryValidationError("用法：/memory delete <id> --yes")
                    if not confirm:
                        raise MemoryValidationError("删除需要确认：/memory delete <id> --yes")
                    if durable_available():
                        from braid_coding_agent.memory.durable_commands import (
                            DurableCommandService,
                        )
                        from braid_durable import DurableError

                        service = DurableCommandService(
                            session=self._session,
                            models=self._models,
                            clock=self._clock,
                        )
                        try:
                            await service.purge(memory_id, "用户从 /memory delete 永久删除")
                        except DurableError as exc:
                            raise MemoryError(str(exc)) from exc
                        self._model.on_notice(f"已永久删除记忆 {memory_id} 及其派生索引")
                        return
                    deleted = store.delete(memory_id)
                    self._model.on_notice(f"已删除记忆 {deleted.id}")
                case "search":
                    if not rest:
                        raise MemoryValidationError("用法：/memory search <查询>")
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
                        await run_durable_command(
                            service,
                            "search",
                            rest,
                            _DurablePresenter(self._model),
                        )
                        return
                    hits = store.search(rest, limit=20)
                    if not hits:
                        self._model.on_notice(f"没有匹配 {rest!r} 的记忆")
                        return
                    lines = ["| 分数 | 记忆 | 范围 | 内容 |", "|---|---|---|---|"]
                    for hit in hits:
                        content = hit.entry.first_line.replace("|", "\\|")
                        lines.append(
                            f"| {hit.score:.2f} | `{hit.entry.id}` | "
                            f"{SCOPE_LABELS[hit.entry.scope]} | {content} |"
                        )
                    self._model.on_markdown("\n".join(lines))
                case "reload":
                    report = store.reload()
                    self._model.on_notice(f"已重新加载 {report.total} 条记忆")
                    self._show_memory_diagnostics(report.diagnostics)
                case "scope":
                    status = context.status()
                    lines = ["| 范围 | 条数 | 权限 | 路径 |", "|---|---|---|---|"]
                    for item in status.scopes:
                        lines.append(
                            f"| {SCOPE_LABELS[item.scope]} | {item.count} | "
                            f"{'可写' if item.writable else '只读'} | `{item.path}` |"
                        )
                    self._model.on_markdown("\n".join(lines))
                    self._model.on_notice(
                        f"当前注入：{status.injected_count} 条 · {status.injected_chars} 字符"
                    )
                    self._show_memory_diagnostics(status.diagnostics)
                case _:
                    raise MemoryValidationError(f"未知的 /memory 子命令：{action}")
        except MemoryError as exc:
            self._model.on_notice(str(exc), role="err")

    def _show_memory_diagnostics(self, diagnostics: tuple[MemoryDiagnostic, ...]) -> None:
        if not diagnostics:
            return
        self._model.on_notice(
            f"跳过 {len(diagnostics)} 个异常记忆文件（用 /memory reload 复检）",
            role="warn",
        )
        for item in diagnostics[:3]:
            self._model.on_notice(f"{item.path}：{item.message}", role="warn")

    def _memory_help_markdown(self) -> str:
        from braid_coding_agent.memory.durable_support import (
            durable_available,
            durable_unavailable_message,
        )

        kinds = " / ".join(f"`{kind}`={KIND_LABELS[kind]}" for kind in MEMORY_KINDS)
        durable_hint = "" if durable_available() else f"> {durable_unavailable_message()}\n\n"
        return (
            "| 命令 | 说明 |\n|---|---|\n"
            "| `/memory list [范围]` | 列出记忆 |\n"
            "| `/memory show <id>` | 查看详情 |\n"
            "| `/memory add [范围] [类别] <内容>` | 新增记忆，可加 "
            "`--tags a,b`、`--importance 0.8` |\n"
            "| `/memory edit <id> <内容>` | 修改内容 |\n"
            "| `/memory delete <id> --yes` | 删除记忆 |\n"
            "| `/memory search <查询> [--scope S] [--kind K] [--tag T] [--limit N] [--rerank]` "
            "| 高级检索 |\n"
            "| `/memory reload` | 重新读取磁盘 |\n"
            "| `/memory scope` | 查看范围与路径 |\n"
            "| `/memory extract [范围] [--last N]` | 从当前会话提取候选 |\n"
            "| `/memory extractions [范围]` | 列出提取记录 |\n"
            "| `/memory extraction <提取 id>` | 查看提取记录与候选 |\n"
            "| `/memory candidates [范围] [状态]` | 列出候选记忆 |\n"
            "| `/memory consolidate [范围] [候选 id ...]` | 生成整合提案 |\n"
            "| `/memory proposals [范围] [状态]` | 列出整合提案 |\n"
            "| `/memory proposal <提案 id>` | 查看提案、Diff 与执行结果 |\n"
            "| `/memory approve <候选 id\\|提案 id>` | 批准候选或执行提案 |\n"
            "| `/memory reject <候选 id\\|提案 id> <原因>` | 拒绝候选或提案 |\n"
            "| `/memory conflicts [范围]` | 查看冲突提案 |\n"
            "| `/memory history <id>` | 查看来源与历史变更 |\n"
            "| `/memory archive <id> [原因]` | 归档记忆 |\n"
            "| `/memory restore <id> [原因]` | 恢复记忆 |\n"
            "| `/memory rebuild-index` | 重建全文与向量索引 |\n"
            "| `/memory maintenance [--apply]` | 检查或执行生命周期维护 |\n"
            "| `/memory stats [范围]` | 查看 Durable 状态计数 |\n"
            "| `/memory automation status\\|run\\|pause\\|resume\\|history\\|cancel` "
            "| 管理自动提取与整合任务 |\n"
            "| `/memory curator run\\|status\\|report\\|history\\|schedule` "
            "| 执行或排队记忆质量检查 |\n"
            "| `/memory policy show\\|list\\|validate` | 查看或校验自动化策略 |\n"
            "| `/memory quality` | 查看记忆质量与协作指标 |\n"
            "| `/memory sharing list\\|grant\\|revoke\\|status` | 管理共享授权 |\n"
            "| `/memory contributions [show <id>]` | 查看 Agent 贡献 |\n\n"
            f"{durable_hint}"
            f"类别：{kinds}"
        )

    @staticmethod
    def _memory_scope_arg(text: str) -> MemoryScope | None:
        value = text.strip()
        if not value:
            return None
        if value not in STORED_MEMORY_SCOPES:
            raise MemoryValidationError(f"未知的记忆范围：{value}")
        return value

    @staticmethod
    def _breakdown_rows(breakdown: ContextBreakdown) -> list[tuple[str, str]]:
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
        return rows

    def _run_statusline_command(self, args: str) -> None:
        """查看可选字段，或把当前会话的状态栏改成给定字段与顺序。"""
        text = args.strip()
        if not text:
            lines = ["| 字段 | 说明 |", "|---|---|"]
            lines.extend(f"| `{field.key}` | {field.summary} |" for field in STATUS_FIELDS)
            self._model.on_markdown("\n".join(lines))
            current = " · ".join(self._model.statusline_fields)
            self._model.on_notice(f"当前状态栏字段：{current}")
            self._model.on_notice(
                "用法：/statusline model,cost · /statusline reset；"
                "写入 ~/.braid/settings.json 的 statusline.fields 可跨会话生效"
            )
            return
        if text.lower() == "reset":
            self._model.set_statusline_fields(DEFAULT_STATUS_FIELDS)
            self._model.on_notice(f"状态栏字段：已恢复默认（{' · '.join(DEFAULT_STATUS_FIELDS)}）")
            self._refresh_status()
            return
        try:
            fields = parse_status_fields(text)
        except ValueError as exc:
            self._model.on_notice(str(exc), role="err")
            return
        self._model.set_statusline_fields(fields)
        self._model.on_notice(f"状态栏字段：{' · '.join(fields)}")
        self._refresh_status()

    def _subagent_names(self) -> tuple[str, ...]:
        if self._subagents is None:
            return ()
        return tuple(spec.name for spec in self._subagents.specs())

    def _mcp_server_names(self) -> tuple[str, ...]:
        if self._mcp is None:
            return ()
        return tuple(status.name for status in self._mcp.statuses())

    # -------------------------------------------------------- 子代理命令

    async def _show_agents(self, args: str) -> None:
        runtime = self._subagents
        if runtime is None:
            self._model.on_notice("本次运行没有装配子代理运行时，/agents 不可用", role="warn")
            return
        text = args.strip()
        if text == "reload":
            try:
                scan = runtime.reload()
            except RuntimeError as exc:
                self._model.on_notice(str(exc), role="err")
                return
            self._model.on_notice(f"已重新扫描子代理定义，共 {len(scan.specs)} 个")
        elif text.startswith("create "):
            self._create_agent_definition(text[len("create ") :].strip())
            return
        elif text.startswith("switch "):
            await self._resume_path(os.path.expanduser(text[len("switch ") :].strip()))
            return
        elif text.startswith("show "):
            text = text[len("show ") :].strip()
        elif text and text != "list":
            task = runtime.registry.get(text)
            if task is None:
                self._model.on_notice(f"没有任务 {text}；用 /tasks 查看任务号", role="err")
                return
            self._model.on_notice(task.result_text())
            return
        self._model.on_markdown(self._agents_markdown(runtime))
        if runtime.definition_diagnostics:
            self._model.on_markdown(self._diagnostics_markdown(runtime))
        tasks = runtime.registry.tasks()
        if tasks:
            self._model.on_markdown(self._tasks_markdown(runtime))
        else:
            self._model.on_notice(
                "还没有派生过子代理；模型用 task 工具派生，/background 分离整个会话"
            )

    def _agents_markdown(self, runtime: SubagentRuntime) -> str:
        lines = ["| 子代理 | 工具 | 权限 | 说明 |", "|---|---|---|---|"]
        for spec in runtime.specs():
            tools = "继承父会话" if spec.tools is None else (", ".join(spec.tools) or "无")
            extras: list[str] = [tools]
            if spec.disallowed_tools:
                extras.append("排除 " + ", ".join(spec.disallowed_tools))
            if spec.skills:
                extras.append("技能 " + ", ".join(spec.skills))
            if spec.isolation != "inherit":
                extras.append(f"隔离 {spec.isolation}")
            description = spec.description.replace("|", "\\|")
            permission = spec.permission_label or spec.permission_mode or "inherit"
            lines.append(f"| `{spec.name}` | {' · '.join(extras)} | {permission} | {description} |")
        return "\n".join(lines)

    def _diagnostics_markdown(self, runtime: SubagentRuntime) -> str:
        lines = ["| 定义问题 | 说明 |", "|---|---|"]
        for issue in runtime.definition_diagnostics:
            kind = "跳过" if issue.kind == "skipped" else "忽略"
            message = issue.message.replace("|", "\\|")
            lines.append(f"| `{issue.path}`（{kind}） | {message} |")
        return "\n".join(lines)

    def _tasks_markdown(self, runtime: SubagentRuntime) -> str:
        lines = ["| 任务 | 子代理 | 状态 | 结果 |", "|---|---|---|---|"]
        for task in runtime.registry.tasks():
            detail = task.error if task.status in ("failed", "cancelled") else task.summary
            detail = (detail or task.cwd).replace("\n", " ")[:60].replace("|", "\\|")
            location = "后台" if task.background else "同步"
            lines.append(f"| `{task.id}` | {task.agent} | {task.status}（{location}） | {detail} |")
        return "\n".join(lines)

    async def _show_tasks(self, args: str) -> None:
        runtime = self._subagents
        if runtime is None:
            self._model.on_notice("本次运行没有装配子代理运行时，/tasks 不可用", role="warn")
            return
        text = args.strip()
        if text and text != "list":
            await self._task_action(runtime, text)
            return
        tasks = runtime.registry.tasks()
        if not tasks:
            self._model.on_notice("还没有派生过子代理")
            return
        self._model.on_markdown(self._tasks_markdown(runtime))
        for task in tasks:
            if task.worktree:
                self._model.on_notice(
                    f"{task.id} 工作树 {task.worktree}（{task.branch or '未知'}）"
                )
            if task.session_file:
                self._model.on_notice(f"{task.id} 子会话 {task.session_file}")
        self._model.on_notice(
            "/tasks show <任务号> 看完整结果，cancel 取消，send 追加消息，clear 清理已结束记录"
        )

    async def _task_action(self, runtime: SubagentRuntime, text: str) -> None:
        command, _, rest = text.partition(" ")
        rest = rest.strip()
        if command == "show" or (command not in ("cancel", "send", "clear") and not rest):
            task_id = rest if command == "show" else command
            task = runtime.registry.get(task_id)
            if task is None:
                self._model.on_notice(f"没有任务 {task_id}；用 /tasks 查看任务号", role="err")
                return
            self._model.on_notice(task.result_text())
            return
        if command == "cancel":
            self._model.on_notice(runtime.cancel(rest))
            return
        if command == "send":
            task_id, _, message = rest.partition(" ")
            if not task_id or not message.strip():
                self._model.on_notice("用法：/tasks send <任务号> <消息>", role="err")
                return
            self._model.on_notice(await runtime.send(task_id, message.strip()))
            return
        if command == "clear":
            removed = runtime.clear_finished()
            if removed:
                self._model.on_notice(f"已清理 {len(removed)} 条已结束的任务：{', '.join(removed)}")
            else:
                self._model.on_notice("没有可清理的已结束任务")
            return
        self._model.on_notice(
            "用法：/tasks [list|show <任务号>|cancel <任务号>|send <任务号> <消息>|clear]",
            role="err",
        )

    def _create_agent_definition(self, name: str) -> None:
        if not is_valid_agent_name(name):
            self._model.on_notice(
                "名字只能用小写字母、数字、下划线与连字符，且以字母开头", role="err"
            )
            return
        from braid_coding_agent.config import PROJECT_CONFIG_DIR

        directory = Path(self._session.session.get_cwd()) / PROJECT_CONFIG_DIR / "agents"
        path = directory / f"{name}.md"
        if path.exists():
            self._model.on_notice(f"{path} 已经存在；直接编辑它，或换一个名字", role="err")
            return
        directory.mkdir(parents=True, exist_ok=True)
        path.write_text(agent_template(name), encoding="utf-8")
        self._model.on_notice(f"已创建子代理定义 {path}；编辑后执行 /agents reload")

    async def _run_background(self, args: str) -> None:
        runtime = self._subagents
        if runtime is None:
            self._model.on_notice("本次运行没有装配子代理运行时，/background 不可用", role="warn")
            return
        prompt = args.strip()
        if not prompt:
            self._model.on_notice(
                "用法：/background <任务描述>；会把当前会话的完整转录克隆到后台继续执行",
                role="err",
            )
            return

        async def notify(task: SubagentTask) -> None:
            if self._session.is_disposed:
                return
            await self._session.follow_up(
                f"[后台会话结果 · {task.id}]\n{task.result_text()}\n请把结果汇总给用户。"
            )
            self._model.on_notice(f"后台会话 {task.id} 已完成，结果已排队")

        try:
            task = await runtime.start_detached(session=self._session, prompt=prompt, notify=notify)
        except (RuntimeError, ValueError) as exc:
            self._model.on_notice(str(exc), role="err")
            return
        self._model.on_notice(
            f"后台会话 {task.id} 已启动；共享工作目录，完成时结果会作为排队消息注入"
        )

    async def _show_diff(self, args: str) -> None:
        """``/diff``：把会话基线到当前工作区的差异放进记录，交给 Rich 高亮。"""
        mode = args.strip()
        if mode:
            self._model.on_notice(f"/diff 只接受空参数（收到：{mode}）；完整 git 差异请用 --simple")
            return
        checkpoints = self._session.checkpoints
        if checkpoints is None:
            self._model.on_notice("检查点未启用：无法读取本次会话改动", role="warn")
            return
        try:
            diff = await checkpoints.diff(max_lines=TuiModel.DIFF_MAX_LINES)
        except (CheckpointError, GitError) as exc:
            self._model.on_notice(f"无法读取会话改动：{exc}", role="err")
            return
        if not diff.changes:
            self._model.on_notice("本次会话没有改动文件")
            return
        seen = "、".join(change.path for change in diff.changes[:4])
        suffix = f" 等 {len(diff.changes)} 个文件" if len(diff.changes) > 4 else ""
        self._model.on_diff(diff.patch, f"{len(diff.changes)} 个文件：{seen}{suffix}")
        self._scroll_top = None

    async def _switch_model(self, spec: str) -> None:
        provider, _, model_id = spec.partition("/")
        if not model_id:
            model_id, provider = provider, self._session.model.provider
        try:
            await self._session.set_model(provider, model_id)
            self._model.on_model_changed(self._session.model)
        except (ValueError, KeyError) as exc:
            self._model.on_notice(str(exc), role="err")

    async def _clear_session(self) -> None:
        """开始一个新会话：沿用当前会话的 cwd 与落盘策略。"""
        current = self._session.session
        if current.is_persisted():
            manager = SessionManager.create(
                current.get_cwd(), current.get_session_dir(), clock=self._clock
            )
        else:
            manager = SessionManager.in_memory(current.get_cwd(), clock=self._clock)
        await self._switch_session(manager)

    async def _switch_session(self, manager: SessionManager) -> None:
        """换一棵会话树，并迁移事件订阅、模型状态与计划面板。"""
        if self._build_session is None:
            self._model.on_notice("当前入口不支持换会话", role="warn")
            return
        old = self._session
        new = self._build_session(manager)
        if self._unsubscribe is not None:
            self._unsubscribe()
        await old.dispose()
        self._session = new
        self._unsubscribe = new.subscribe(self._on_event)
        # 记录区按新会话的转录重画：切到一份旧会话之后，屏幕上要是那份会话的内容，
        # 新会话（``/clear``）的转录里只有基线系统消息，画出来就是空的。
        self._model.replay(new.agent.state.messages)
        self._model.on_model_changed(new.model)
        # 回退清单属于旧会话的轮次，换会话之后就失效了。
        self._rewind_menu = ()
        # 新会话有自己的规划模式状态：审批记录跟着会话走。
        state = new.plan_mode.state if new.plan_mode is not None else None
        self._plan_prompted = (
            (state.revision, state.updated_at) if state is not None and state.has_plan else None
        )
        if state is not None:
            self._model.reset_plan_mode(state)
        self._banner = self._banner_lines() if self._options.banner else ()
        self._scroll_top = None
        self._spinner_index = 0
        self._refresh_status()
        self._invalidate()

    # ------------------------------------------------------------ 会话列表

    async def _handle_resume(self, args: str) -> None:
        """``/resume [序号|会话文件]``：不带参数弹出清单，带参数直接切过去。

        序号只在刚列过清单之后有效：会话目录随时可能多出新的文件，"第 3 个"过一会儿
        就指到别处去了，静默切错比要求重新列一遍代价大得多。
        """
        text = args.strip()
        if not text:
            await self._open_session_list()
            return
        if text.isdigit():
            if not self._session_choices:
                self._model.on_notice("先用 /resume 列出会话，再用序号选择", role="warn")
                return
            index = int(text)
            if not 1 <= index <= len(self._session_choices):
                self._model.on_notice(
                    f"序号要在 1 到 {len(self._session_choices)} 之间", role="err"
                )
                return
            await self._resume_session(index)
            return
        await self._resume_path(os.path.expanduser(text))

    async def _open_session_list(self) -> None:
        """``/resume`` 不带参数：列出会话目录里的会话，Enter 切过去。"""
        if not self._session.session.is_persisted():
            self._model.on_notice("内存会话没有会话目录，无法列出其他会话", role="warn")
            return
        session_dir = self._session.session.get_session_dir()
        if not session_dir:
            self._model.on_notice("内存会话没有会话目录，无法列出其他会话", role="warn")
            return
        try:
            listing = await asyncio.to_thread(list_sessions, session_dir, limit=_SESSION_LIST_LIMIT)
        except OSError as exc:
            self._model.on_notice(f"无法读取会话目录 {session_dir}：{exc}", role="err")
            return
        if not listing.sessions:
            self._model.on_notice(f"这个目录里还没有会话：{session_dir}")
            return
        current = self._session.session.get_session_file()
        current_path = os.path.abspath(current) if current is not None else None
        self._session_choices = list(listing.sessions)
        self._session_current_path = current_path
        self._overlay = "sessions"
        self._selected_model_index = 0
        if listing.skipped:
            self._model.on_notice(f"另有 {len(listing.skipped)} 个会话文件读不出来", role="muted")
        self._invalidate()

    async def _resume_session(self, index: int) -> None:
        """切到清单里的第 ``index`` 份会话。"""
        if not 1 <= index <= len(self._session_choices):
            return
        choice = self._session_choices[index - 1]
        if self._session_current_path == choice.path:
            self._model.on_notice("已经是当前会话")
            return
        try:
            manager = SessionManager.open(choice.path)
        except SessionLockedError as exc:
            self._model.on_notice(str(exc), role="err")
            return
        except (OSError, ValueError) as exc:
            self._model.on_notice(f"无法打开会话 {choice.path}：{exc}", role="err")
            return
        await self._switch_session(manager)
        self._model.on_notice(f"已切换到 {choice.title()}")
        self._session_choices = []

    async def _resume_path(self, path: str) -> None:
        """按文件路径切到另一份会话。"""
        if not Path(path).exists():
            self._model.on_notice(f"会话文件不存在：{path}", role="err")
            return
        current = self._session.session.get_session_file()
        if current is not None and os.path.abspath(path) == os.path.abspath(current):
            self._model.on_notice("已经是当前会话")
            return
        try:
            manager = SessionManager.open(path)
        except SessionLockedError as exc:
            self._model.on_notice(str(exc), role="err")
            return
        except (OSError, ValueError) as exc:
            self._model.on_notice(f"无法打开会话 {path}：{exc}", role="err")
            return
        await self._switch_session(manager)
        self._model.on_notice(f"已切换到 {Path(path).name}")
        # 序号属于上一份清单，换了会话之后不再成立。
        self._session_choices = []

    # ------------------------------------------------------------ 回退

    async def _handle_rewind(self, args: str) -> None:
        """``/rewind``：不带参数弹出可选择的轮次清单，带序号则直接回退到那一轮之前。

        清单与 ``/sessions`` 同一套按键：↑↓ 选、Enter 确认、Esc 取消。回退范围仍然
        要问一次：整树恢复会删掉目标快照之后新增的文件，不能替用户默认。
        """
        if self._turn_task is not None and not self._turn_task.done():
            self._model.on_notice("正在运行，等这一轮结束再回退", role="warn")
            return
        targets = await build_targets(self._session)
        if not targets:
            self._model.on_notice("当前会话还没有可回退的用户提问")
            return
        text = args.strip()
        if not text:
            self._rewind_menu = tuple((target, target.menu_label()) for target in targets)
            self._overlay = "rewind"
            # 默认停在最近一轮：用户想撤掉的通常是他刚说完的那句。
            self._selected_model_index = len(targets) - 1
            self._invalidate()
            return
        tokens = text.split()
        try:
            mode = parse_mode_flags(tokens[1:])
        except ValueError as exc:
            self._model.on_notice(str(exc), role="err")
            return
        if not tokens[0].isdigit():
            self._model.on_notice(f"回退位置要给序号（1 到 {len(targets)}）", role="err")
            return
        index = int(tokens[0])
        if not 1 <= index <= len(targets):
            self._model.on_notice(f"序号要在 1 到 {len(targets)} 之间", role="err")
            return
        await self._rewind_to(targets[index - 1], mode)

    async def _rewind_to(self, target: RewindTarget, mode: RewindMode | None = None) -> None:
        """对选中的位置执行回退。没给范围时先问一次。"""
        if mode is None:
            mode = await self._ask_rewind_mode(target)
            if mode is None:
                self._model.on_notice("已取消，什么都没改")
                return
        elif mode in ("files", "all") and not target.can_restore_files:
            self._model.on_notice(
                f"第 {target.index} 轮没有文件快照，只能回退对话（--conversation）", role="err"
            )
            return
        try:
            outcome = await apply_rewind(self._session, target, mode=mode)
        except (RewindError, CheckpointError, GitError) as exc:
            self._model.on_notice(f"回退失败：{exc}", role="err")
            return
        # 记录区按回退后的转录重画：留着被放弃那几轮的内容，用户会以为它们还在。
        self._model.replay(self._session.agent.state.messages)
        self._model.on_notice(outcome.summary())
        self._model.on_notice("当前对话已按回退后的路径重建；被放弃的内容仍在会话文件里")
        self._scroll_top = None
        self._invalidate()

    async def _ask_rewind_mode(self, target: RewindTarget) -> RewindMode | None:
        """问一次回退范围。返回 ``None`` 表示取消。"""
        self._model.on_notice(f"回退到第 {target.index} 轮提问之前（{target.preview}）")
        self._model.on_notice(f"放弃 {target.dropped_messages} 条消息")
        options = [QuestionOption("只回退对话")]
        if target.can_restore_files:
            changes = await file_preview(self._session, target)
            if changes:
                self._model.on_notice(f"文件：{len(changes)} 个会被改动{change_breakdown(changes)}")
            options.append(QuestionOption("对话与文件", "工作区恢复到那一轮开始前的快照"))
        answer = await self.request_question(
            QuestionRequest(question="回退范围", options=tuple(options), header="回退"),
            None,
        )
        if answer.cancelled or answer.is_empty:
            return None
        if answer.selected and answer.selected[0] == "对话与文件":
            return "all"
        if answer.selected and answer.selected[0] == "只回退对话":
            return "conversation"
        return None

    # ------------------------------------------------------------ 选项来源

    def _model_options(self) -> list[str]:
        options = [f"{m.provider}/{m.id}" for m in self._models.list_models()]
        current = f"{self._session.model.provider}/{self._session.model.id}"
        # 当前模型必须出现在选择框里并标 ●（活动状态可见），即便它来自脚本/
        # 会话记录而不在目录清单中。
        if current not in options:
            options.insert(0, current)
        return options

    def _session_options(self) -> list[str]:
        if not self._session_choices:
            return ["（没有列出会话：先用 /sessions 打开列表）"]
        current = self._session_current_path
        options: list[str] = []
        for item in self._session_choices:
            marker = "●" if current == item.path else " "
            options.append(f"{marker} {item.describe()}")
        return options

    def _rewind_options(self) -> list[str]:
        return [label for _, label in self._rewind_menu]

    # ------------------------------------------------------------ 主循环与信号

    async def run(self, initial: str | None = None) -> int:
        """跑到 EOF / ``/quit`` / 空闲 Ctrl+C。返回应用退出码。"""
        app = self.build_application()
        self._unsubscribe = self._session.subscribe(self._on_event)
        self._refresh_status()
        self._termination.install()
        if initial:
            app.create_background_task(self._turn(initial))
        if self._termination.installed:
            self._watch_task = app.create_background_task(self._watch_termination())
        # spinner 与耗时按固定节拍推进；空闲时只唤醒、不重绘。
        activity_task = app.create_background_task(self._tick_activity())
        try:
            self._exit_code = await app.run_async()
        finally:
            self._batch.close()
            self._unsubscribe_scheduler()
            activity_task.cancel()
            await asyncio.gather(activity_task, return_exceptions=True)
            if self._watch_task is not None:
                self._watch_task.cancel()
                await asyncio.gather(self._watch_task, return_exceptions=True)
            if self._turn_task is not None and not self._turn_task.done():
                self._turn_task.cancel()
                await asyncio.gather(self._turn_task, return_exceptions=True)
            await app.cancel_and_wait_for_background_tasks()
            self._termination.close()
            await shutdown_session(self._session, unsubscribe=self._unsubscribe)
            self._unsubscribe = None
        return self._exit_code

    async def _tick_activity(self) -> None:
        """回合进行中推进 spinner 与耗时。回合外不触发重绘。"""
        while True:
            await asyncio.sleep(ACTIVITY_TICK_SECONDS)
            if not self._activity_visible():
                continue
            self._spinner_index = (self._spinner_index + 1) % len(SPINNER_FRAMES)
            self._invalidate()

    async def _watch_termination(self) -> None:
        signum = await self._termination.wait()
        self._exit_code = self._termination.exit_code
        if self._turn_task is not None and not self._turn_task.done():
            await self._session.abort()
        self.application.exit(result=self._exit_code)
        # signum 已经记录到 TerminationHandler，这里只负责唤醒收尾。
        del signum
