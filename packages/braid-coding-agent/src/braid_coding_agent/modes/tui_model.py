"""S44 全屏 TUI 的视图模型：会话事件归约成一组只读快照。

这一层是纯 Python（只依赖 braid_ai/braid_coding_agent 的类型与主题），不碰终端，
因此可以脱离真实 TTY 直接喂事件测试。它负责四件与界面直接相关的事：

1. 历史：用户消息、助手文本、折叠后的思考、工具摘要、通知；
2. 活动卡片：小思考卡（滚动保留末尾几行）与每个工具一张独立卡片；
3. 计划面板：``PlanUpdateEvent`` 一到就更新步骤与完成状态；
4. 状态栏：模型、上下文占用、费用、工具数、计划进度、权限模式、后台任务。

事件到动作的映射沿用 :mod:`braid_coding_agent.render.stream` 的语义：思考只渲染
滚动的小片段，工具生命周期由 ``tool_execution_*`` 播报，工具调用内容块本身不重复打印。
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import Literal

from braid_agent.tools import AgentToolResult
from braid_agent.types import (
    MessageEndEvent,
    MessageStartEvent,
    MessageUpdateEvent,
    ToolExecutionEndEvent,
    ToolExecutionStartEvent,
)
from braid_ai.types import (
    AssistantMessage,
    ContentBlock,
    JsonValue,
    Model,
    TextContent,
    TextDeltaEvent,
    TextEndEvent,
    TextStartEvent,
    ThinkingDeltaEvent,
    ThinkingEndEvent,
    ThinkingStartEvent,
    UserMessage,
)
from braid_coding_agent.render.history import history_entries
from braid_coding_agent.render.theme import LIGHT_THEME, Theme, paint
from braid_coding_agent.session.agent_session import (
    AgentEndWithRetryEvent,
    AgentSettledEvent,
    AutoRetryEndEvent,
    AutoRetryStartEvent,
    CompactionEndEvent,
    CompactionStartEvent,
    CompletionEvidenceEvent,
    ContextWarningEvent,
    ExtensionErrorEvent,
    ModelChangedEvent,
    PlanModeEvent,
    PlanUpdateEvent,
    QueueUpdateEvent,
    SessionEvent,
    SummarizationRetryAttemptStartEvent,
    SummarizationRetryFinishedEvent,
    SummarizationRetryScheduledEvent,
    ThinkingLevelChangedEvent,
    ToolResultCleanupEvent,
)
from braid_coding_agent.session.plan import PlanState
from braid_coding_agent.session.plan_mode import PlanModeReason, PlanModeState
from braid_coding_agent.statusline import (
    DEFAULT_STATUS_FIELDS,
    STATUS_FIELD_KEYS,
    StatusLineValues,
    render_status_line,
)

__all__ = [
    "TUI_COMMAND_NAMES",
    "ActivityEntry",
    "CompletionItem",
    "PlanView",
    "StatusView",
    "ToolCardView",
    "TranscriptEntry",
    "TuiCommand",
    "TuiKeyMap",
    "TuiModel",
    "TuiSnapshot",
    "command_completions",
    "parse_tui_command",
]

# 思考与工具结果可能夹带终端控制序列（ANSI SGR、光标移动、OSC 等）与 \x00，
# 直接塞进 FormattedText 会渲染成乱码。这里统一剥掉，只留可见字符与换行。
_ANSI_RE = re.compile(
    r"\x1b\[[0-?]*[ -/]*[@-~]"  # CSI
    r"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"  # OSC
    r"|\x1b[@-Z\\-_]"  # 两字符 ESC 序列
)
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def _clean_text(text: str) -> str:
    """去掉终端控制字符与 ANSI 转义，保留换行和制表符，输出可读纯文本。"""
    return _CONTROL_RE.sub("", _ANSI_RE.sub("", text))


# ------------------------------------------------------------------ 配置


@dataclass(slots=True, frozen=True)
class TuiKeyMap:
    """快捷键。默认值与行式 REPL 的常见绑定一致，允许逐项覆盖。"""

    cancel: str = "\x03"  # Ctrl+C
    exit: str = "\x04"  # Ctrl+D
    submit: str = "\r"
    scroll_up: str = "\x1b[A"
    scroll_down: str = "\x1b[B"
    page_up: str = "\x1b[5~"
    page_down: str = "\x1b[6~"
    # Ctrl+E：可打印字母一律留给输入框，避免 "e" 被快捷键吞掉。
    expand_tool: str = "\x05"
    focus_input: str = "\x1b"  # Esc
    accept_completion: str = "\t"  # Tab


@dataclass(slots=True, frozen=True)
class TuiCommand:
    """解析后的 TUI 斜杠命令。"""

    name: str
    args: str = ""


#: TUI 认识的命令名。技能名不能占用这些名字，否则会被解析成命令分词。
TUI_COMMAND_NAMES = (
    "help",
    "model",
    "models",
    "effort",
    "sessions",
    "diff",
    "plan",
    "status",
    "context",
    "memory",
    "mcp",
    "statusline",
    "permission",
    "permission-mode",
    "permission-rules",
    "agents",
    "tasks",
    "background",
    "clear",
    "resume",
    "rewind",
    "compact",
    "skills",
    "skill",
    "monitor",
    "quit",
)


def parse_tui_command(text: str) -> TuiCommand | None:
    """行首 ``/`` 才当命令；命令名大小写不敏感，参数取第一个空格后的原文。"""
    if not text.startswith("/"):
        return None
    body = text[1:].strip()
    if not body:
        return TuiCommand(name="help")
    name, _, args = body.partition(" ")
    name = name.lower()
    if name not in TUI_COMMAND_NAMES:
        return TuiCommand(name=name, args=args.strip())
    return TuiCommand(name=name, args=args.strip())


# ------------------------------------------------------------------ 补全


@dataclass(slots=True, frozen=True)
class CompletionItem:
    """一条命令候选项：命令名、用法提示与一句话说明。"""

    name: str
    usage: str
    summary: str

    @property
    def insert(self) -> str:
        """接受补全时写进输入行的文本：只有命令名。

        ``usage`` 里的参数是占位说明，插进输入行之后按回车会被当成真的参数。
        """
        return f"/{self.name}"


#: 补全候选。顺序即弹出列表顺序，与 :data:`TUI_COMMAND_NAMES` 对齐。
_COMPLETION_ITEMS: tuple[CompletionItem, ...] = (
    CompletionItem("help", "/help", "列出可用命令"),
    CompletionItem("model", "/model [provider/id]", "查看或切换模型"),
    CompletionItem("models", "/models", "查看模型目录与当前选中项"),
    CompletionItem("effort", "/effort [auto|档位]", "选择或直接设置思考强度"),
    CompletionItem("sessions", "/sessions", "查看并切换会话"),
    CompletionItem("diff", "/diff", "查看本次会话的文件改动"),
    CompletionItem("plan", "/plan [目标|show|approve|off]", "进入规划模式或查看、批准、退出"),
    CompletionItem("status", "/status", "查看会话状态与用量"),
    CompletionItem("context", "/context", "查看上下文占用与压缩阈值"),
    CompletionItem("memory", "/memory [子命令]", "管理用户、项目与会话记忆"),
    CompletionItem("mcp", "/mcp [子命令]", "打开 MCP 管理面板或查看服务器、工具与历史"),
    CompletionItem("statusline", "/statusline [字段,...|reset]", "查看或修改底部状态栏字段"),
    CompletionItem("permission", "/permission [子命令]", "查看或管理权限模式与规则"),
    CompletionItem(
        "permission-mode",
        "/permission-mode [default|auto|full]",
        "选择权限模式：请求批准、Reviewer 批准或完全访问",
    ),
    CompletionItem(
        "permission-rules",
        "/permission-rules [allow|ask|deny <规则>|remove <规则>]",
        "进入权限规则面板，调节三类规则",
    ),
    CompletionItem("agents", "/agents [list|reload|create <名字>]", "查看、创建、重载子代理定义"),
    CompletionItem("tasks", "/tasks [list|show|cancel|send|clear]", "查看与管理子代理任务"),
    CompletionItem("background", "/background <任务描述>", "把当前会话分离成后台 Agent"),
    CompletionItem("clear", "/clear", "开始一个新会话"),
    CompletionItem("resume", "/resume [序号|会话文件]", "选择要恢复的会话并显示它的记录"),
    CompletionItem(
        "rewind", "/rewind [序号] [--conversation|--files|--all]", "选择一轮历史提问回退过去"
    ),
    CompletionItem("compact", "/compact [要求]", "压缩当前上下文"),
    CompletionItem("skills", "/skills [关键词]", "列出可用技能与调用方式"),
    CompletionItem("skill", "/skill <名字>", "只加载技能正文，不立即执行"),
    CompletionItem("monitor", "/monitor [specs|tasks]", "查看启动检查点、指标与后台任务"),
    CompletionItem("quit", "/quit", "退出会话"),
)


def command_completions(
    value: str, extra: Sequence[CompletionItem] = ()
) -> tuple[CompletionItem, ...]:
    """当前输入行对应的命令候选。

    只在输入以 ``/`` 开头、且命令名还没带空格参数时给出候选；普通文本与
    已经在写参数的命令行（`"/model faux/..."`）都不弹补全，免得挡住输入。
    命令名大小写不敏感，匹配按补全表顺序。

    :param extra: 调用方追加的候选（技能）。排在命令之后，前缀匹配规则相同。
    """
    if not value.startswith("/"):
        return ()
    token = value[1:]
    if " " in token or "\t" in token:
        return ()
    prefix = token.lower()
    return tuple(item for item in (*_COMPLETION_ITEMS, *extra) if item.name.startswith(prefix))


# ------------------------------------------------------------------ 视图值


@dataclass(slots=True, frozen=True)
class ActivityEntry:
    """思考活动卡片：标题 + 当前可见的若干行。"""

    title: str
    lines: tuple[str, ...]
    max_lines: int
    #: 全文行数；卡片折叠时只展示末尾几行，标题用它说明还有多少内容。
    total_lines: int = 0
    expanded: bool = False


@dataclass(slots=True, frozen=True)
class ToolCardView:
    """工具卡片：调用 id 是稳定键，并发工具各占一张卡。"""

    call_id: str
    label: str
    status: Literal["running", "done", "error"]
    duration_ms: int | None = None
    detail: str = ""
    expanded: bool = False

    @property
    def marker(self) -> str:
        return {"running": "⠋", "done": "✓", "error": "✗"}[self.status]


@dataclass(slots=True, frozen=True)
class PlanView:
    """计划面板的只读投影。

    ``document`` 是规划模式提交的实施计划正文（Markdown 按行切好），``steps`` 是执行
    阶段的步骤表。两者可以同时存在：批准之后计划正文还在面板上，步骤表由
    ``update_plan`` 填。
    """

    revision: int
    total: int
    completed: int
    lines: tuple[str, ...]
    document: tuple[str, ...] = ()
    document_revision: int = 0
    mode: str = ""

    @classmethod
    def from_state(cls, state: PlanState) -> PlanView:
        return cls(
            revision=state.revision,
            total=state.total,
            completed=state.completed,
            lines=tuple(state.lines()),
        )


@dataclass(slots=True, frozen=True)
class TranscriptEntry:
    """按 Claude Code 风格逐条呈现的会话记录。

    ``kind`` 决定前缀与渲染方式；``text`` 永远是干净的可读文本，不含 ANSI 转义。
    ``answer`` 的文本是整段 Markdown 源（可以含换行），交给渲染层做富文本；
    其余种类按行存储，便于逐行核对。
    """

    kind: Literal["user", "thinking", "tool", "result", "answer", "notice", "plain", "diff"]
    text: str
    detail: str = ""
    #: 结果与通知的角色：``ok`` / ``warn`` / ``err``，空串表示普通文本。
    level: str = ""


@dataclass(slots=True, frozen=True)
class StatusView:
    """状态栏的结构化字段。

    渲染层按终端宽度决定保留哪些字段，``summary`` 保留拼接后的整串文本，
    供测试与不支持富渲染的出口使用。
    """

    model: str
    context_percent: float
    cost: float
    tool_count: int
    permission: str
    plan: str = ""
    background: int = 0
    used_tokens: int | None = None
    context_remaining: int | None = None
    context_window: int | None = None
    cache_hit: float | None = None
    fields: tuple[str, ...] = DEFAULT_STATUS_FIELDS

    @property
    def summary(self) -> str:
        values = StatusLineValues(
            model=self.model,
            context_percent=self.context_percent,
            cost=self.cost,
            tool_count=self.tool_count,
            permission=self.permission,
            plan=self.plan,
            background=self.background,
            used_tokens=self.used_tokens,
            context_remaining=self.context_remaining,
            context_window=self.context_window,
            cache_hit=self.cache_hit,
        )
        return render_status_line(values, self.fields, context_prefix="上下文 ")


@dataclass(slots=True, frozen=True)
class TuiSnapshot:
    """一次渲染所需的全部只读状态。"""

    history_lines: tuple[str, ...] = ()
    thinking: ActivityEntry | None = None
    thinking_max_lines: int = 4
    tool_cards: tuple[ToolCardView, ...] = ()
    plan: PlanView | None = None
    status: str = ""
    #: 尚未提交的流式文本。TextEndEvent 到达时转入 history_lines 并清空。
    streaming_answer: str = ""
    #: 单一可滚动的会话记录（用户、思考、工具、结果、回答、通知按时间顺序）。
    transcript: tuple[TranscriptEntry, ...] = ()
    #: 状态版本号：任何字段变化都会递增，渲染层用它判断缓存是否失效。
    revision: int = 0
    #: 状态栏的结构化投影；``status`` 是它的纯文本形式。
    status_view: StatusView | None = None
    #: 思考卡片是否展开全文。折叠时只显示末尾几行。
    thinking_expanded: bool = False


@dataclass(slots=True)
class _ToolState:
    call_id: str
    name: str
    args_text: str
    status: Literal["running", "done", "error"] = "running"
    duration_ms: int | None = None
    size: str = ""
    output_path: str | None = None
    expanded: bool = False


# ------------------------------------------------------------------ 视图模型


class TuiModel:
    """把会话事件归约为 :class:`TuiSnapshot`。所有 ``on_*`` 都是幂等语义。"""

    THINKING_TAIL_LINES = 4
    HISTORY_MAX_LINES = 400
    DIFF_MAX_LINES = 200

    def __init__(
        self,
        *,
        model: Model,
        theme: Theme = LIGHT_THEME,
        color: bool = False,
        permission_mode: str = "full",
        statusline_fields: tuple[str, ...] = DEFAULT_STATUS_FIELDS,
    ) -> None:
        self._model = model
        self._theme = theme
        self._color = color
        self._permission_mode = permission_mode
        self._statusline_fields = tuple(statusline_fields)
        self._history: list[str] = []
        self._transcript: list[TranscriptEntry] = []
        self._thinking_text: list[str] = []
        self._thinking_buffer: list[str] = []
        self._thinking_active = False
        #: transcript 里那条思考卡片的位置；卡片随增量增长，不产生碎片条目。
        self._thinking_entry: int | None = None
        self._thinking_expanded = False
        self._tools: dict[str, _ToolState] = {}
        self._tool_order: list[str] = []
        self._plan: PlanView | None = None
        #: 规划模式状态。计划正文放在 ``_plan_mode.plan``，面板把它与步骤表一起画。
        self._plan_mode = PlanModeState()
        self._context_percent = 0.0
        self._cost = 0.0
        self._tool_count = 0
        self._background = 0
        self._used_tokens: int | None = None
        self._context_remaining: int | None = None
        self._context_window: int | None = None
        self._cache_hit: float | None = None
        self._answer: list[str] = []
        self._answer_open = False
        self._answer_entry_open = False
        self._revision = 0

    # ------------------------------------------------------------ 工具方法

    def _bump(self) -> None:
        """标记状态已变化。渲染层以它作为缓存键，重复递增只会多失效一次。"""
        self._revision += 1

    def _paint(self, text: str, role: str, *, bold: bool = False) -> str:
        return paint(text, role, self._theme, bold=bold) if self._color else text

    def _history_append(self, text: str) -> None:
        for line in text.splitlines() or [""]:
            self._history.append(line)
        if len(self._history) > self.HISTORY_MAX_LINES:
            del self._history[: len(self._history) - self.HISTORY_MAX_LINES]

    def _transcript_append(
        self,
        kind: Literal["user", "thinking", "tool", "result", "answer", "notice", "plain", "diff"],
        text: str,
        detail: str = "",
        level: str = "",
    ) -> None:
        """追加一条会话记录；text 先清洗控制字符，天然防乱码。"""
        for line in _clean_text(text).splitlines() or [""]:
            self._transcript.append(
                TranscriptEntry(kind=kind, text=line, detail=detail, level=level)
            )
        self._trim_transcript()

    def _trim_transcript(self) -> None:
        overflow = len(self._transcript) - self.HISTORY_MAX_LINES
        if overflow <= 0:
            return
        del self._transcript[:overflow]
        if self._thinking_entry is not None:
            self._thinking_entry -= overflow
            if self._thinking_entry < 0:
                self._thinking_entry = None

    def _transcript_whole(self, kind: Literal["thinking", "answer"], text: str) -> None:
        """整段追加一条记录，不按换行拆分。

        思考与正文都以整段原文存放：拆行会让 Markdown 段落各自成块，折叠也失去意义。
        """
        self._transcript.append(TranscriptEntry(kind, _clean_text(text)))
        self._trim_transcript()

    # ------------------------------------------------------------ 语义入口

    def on_user(self, text: str) -> None:
        first, *rest = (text.splitlines() or [""])[:50]
        self._history_append(self._paint("▌ 用户 " + first, "user"))
        for line in rest:
            self._history_append(self._paint("    " + line, "user"))
        self._transcript_append("user", text)
        self._bump()

    def on_thinking(self, delta: str) -> None:
        """追加思考增量。

        整段思考只占一条记录，卡片随增量增长；卡片折叠时由渲染层取末尾几行，
        展开时显示全文。这样既不会产生成百上千条碎片记录，也不会把长思考
        全部挤进活动区。
        """
        self._thinking_active = True
        clean = _clean_text(delta)
        if clean:
            self._thinking_text.append(clean)
            text = "".join(self._thinking_text)
            if self._thinking_entry is not None and self._thinking_entry < len(self._transcript):
                self._transcript[self._thinking_entry] = TranscriptEntry("thinking", text)
            else:
                self._transcript.append(TranscriptEntry("thinking", text))
                self._thinking_entry = len(self._transcript) - 1
                self._trim_transcript()
            for line in clean.splitlines():
                if line:
                    self._thinking_buffer.append(line)
            if len(self._thinking_buffer) > self.THINKING_TAIL_LINES * 2:
                del self._thinking_buffer[: len(self._thinking_buffer) - self.THINKING_TAIL_LINES]
        self._bump()

    def on_thinking_end(self) -> None:
        chars = sum(len(chunk) for chunk in self._thinking_text)
        if chars:
            self._history_append(self._paint(f"◌ 思考 {chars} 字（已折叠）", "muted"))
        # 卡片内容已固化在会话记录里，活动标记与尾部缓冲到此清除。
        self._thinking_text = []
        self._thinking_buffer = []
        self._thinking_active = False
        self._thinking_entry = None
        self._bump()

    def toggle_thinking(self) -> None:
        """展开或收起思考卡片。展开后全文进入记录，由记录区滚动查看。"""
        self._thinking_expanded = not self._thinking_expanded
        self._bump()

    def on_text(self, delta: str) -> None:
        self._answer_open = True
        self._answer.append(delta)
        # 流式回答即时可见：并入会话记录末条 answer，避免每片都成新行。
        # answer 条目保存整段 Markdown 源，换行不能被拆成独立条目。
        clean = _clean_text(delta)
        if not clean:
            self._bump()
            return
        if self._answer_entry_open and self._transcript and self._transcript[-1].kind == "answer":
            last = self._transcript[-1]
            self._transcript[-1] = TranscriptEntry("answer", last.text + clean, last.detail)
        else:
            self._transcript.append(TranscriptEntry("answer", clean))
            self._answer_entry_open = True
            self._trim_transcript()
        self._bump()

    def on_text_end(self) -> None:
        if not self._answer:
            return
        text = "".join(self._answer)
        # 权威全文到达时用校正后的内容覆盖会话记录里的同一条 answer。
        if self._answer_entry_open and self._transcript and self._transcript[-1].kind == "answer":
            self._transcript[-1] = TranscriptEntry("answer", _clean_text(text), "")
        if text.strip():
            self._history_append(self._paint(text.rstrip(), "fg"))
        self._answer = []
        self._answer_open = False
        self._answer_entry_open = False
        self._bump()

    def on_tool_start(self, call_id: str, name: str, args: JsonValue) -> None:
        args_text = _summarize_args(args)
        previous = self._tools.get(call_id)
        expanded = previous.expanded if previous is not None else False
        self._tools[call_id] = _ToolState(
            call_id=call_id, name=name, args_text=args_text, expanded=expanded
        )
        if call_id not in self._tool_order:
            self._tool_order.append(call_id)
        self._transcript_append("tool", f"{name} {args_text}".strip(), detail=call_id)
        self._bump()

    def on_tool_end(
        self,
        call_id: str,
        *,
        duration_ms: int | None = None,
        size: str = "",
        output_path: str | None = None,
        is_error: bool = False,
    ) -> None:
        state = self._tools.get(call_id)
        if state is None:
            self.on_notice(f"工具 {call_id} 结束事件缺少开始事件，结果已忽略", role="warn")
            return
        state.status = "error" if is_error else "done"
        state.duration_ms = duration_ms
        state.size = size
        state.output_path = output_path
        metrics = [
            part for part in (f"{duration_ms}ms" if duration_ms is not None else "", size) if part
        ]
        label = f"{state.name} {state.args_text}".strip()
        mark = "✗" if is_error else "✓"
        line = f"{mark} {label}" + (f" · {' · '.join(metrics)}" if metrics else "")
        self._history_append(self._paint(line, "err" if is_error else "ok"))
        # Claude Code 风格：调用行保留 ●，结果用 ⎿ 缩进展示摘要。
        summary = " · ".join(filter(None, (*metrics, output_path or "", label)))
        self._transcript_append(
            "result", summary or "完成", detail=call_id, level="err" if is_error else "ok"
        )
        self._bump()

    def toggle_tool(self, call_id: str) -> None:
        state = self._tools.get(call_id)
        if state is not None:
            state.expanded = not state.expanded
            self._bump()

    def on_plan(self, state: PlanState) -> None:
        self._plan = None if state.is_empty else PlanView.from_state(state)
        self._bump()

    def on_plan_mode(self, state: PlanModeState, reason: PlanModeReason) -> None:
        """规划模式变化：更新面板内容，并把状态变化写进记录。

        计划正文进面板而不是记录：面板可以滚动、常驻，用户审批时它一直在屏幕上。
        状态变化（进入 / 批准 / 退出）写进记录，因为它们要留在时间线上。
        """
        self._plan_mode = state
        labels = {
            "entered": "已进入规划模式（只读）",
            "submitted": f"实施计划（第 {state.revision} 版）已提交，等待批准",
            "approved": f"已批准第 {state.revision} 版计划，规划模式退出",
            "revised": "计划待修改，保持规划模式",
            "left": "已退出规划模式",
        }
        text = labels.get(reason)
        if text is not None:
            role = "ok" if reason == "approved" else "warn" if reason == "revised" else "notice"
            self._transcript.append(TranscriptEntry("notice", text, role))
            self._trim_transcript()
        self._bump()

    def reset_plan_mode(self, state: PlanModeState) -> None:
        """换会话时静默接管新会话的规划模式状态：不往记录里补一条历史。"""
        self._plan_mode = state
        self._bump()

    def on_diff(self, patch: str, summary: str = "") -> None:
        """把会话改动放进可滚动记录，由渲染层做 diff 语法高亮。"""
        text = _clean_text(patch)
        lines = text.splitlines()
        if len(lines) > self.DIFF_MAX_LINES:
            lines = lines[: self.DIFF_MAX_LINES]
            lines.append(f"… 差异超过 {self.DIFF_MAX_LINES} 行，已截断")
        self._transcript.append(TranscriptEntry("diff", "\n".join(lines), summary))
        self._trim_transcript()
        self._bump()

    def on_model_changed(self, model: Model) -> None:
        self._model = model
        self._bump()

    def on_context(
        self,
        *,
        percent: float,
        cost: float,
        tool_count: int,
        background: int = 0,
        permission_mode: str | None = None,
        used_tokens: int | None = None,
        context_remaining: int | None = None,
        context_window: int | None = None,
        cache_hit: float | None = None,
    ) -> None:
        self._context_percent = percent
        self._cost = cost
        self._tool_count = tool_count
        self._background = background
        self._used_tokens = used_tokens
        self._context_remaining = context_remaining
        self._context_window = context_window
        self._cache_hit = cache_hit
        if permission_mode is not None:
            # 权限模式会在运行中被 /plan 与 /permission mode 改掉，状态栏必须跟着变。
            self._permission_mode = permission_mode
        self._bump()

    def set_statusline_fields(self, fields: tuple[str, ...]) -> None:
        """换一组状态栏字段。未知字段直接报错，不把错误留到渲染阶段。"""
        unknown = [name for name in fields if name not in STATUS_FIELD_KEYS]
        if unknown:
            raise ValueError(f"未知的状态栏字段：{'、'.join(unknown)}")
        if not fields:
            raise ValueError("状态栏至少保留一个字段")
        self._statusline_fields = tuple(fields)
        self._bump()

    @property
    def statusline_fields(self) -> tuple[str, ...]:
        """当前状态栏字段，按显示顺序。"""
        return self._statusline_fields

    def on_notice(self, text: str, *, role: str = "muted") -> None:
        self._history_append(self._paint(f"· {text}", role))
        self._transcript_append("notice", text, level=role)
        self._bump()

    def on_markdown(self, text: str) -> None:
        """把一段 Markdown（帮助、状态表）放进会话记录，由渲染层做富文本。"""
        self._transcript.append(TranscriptEntry("answer", _clean_text(text)))
        self._trim_transcript()
        self._bump()

    def on_plain(self, text: str) -> None:
        """把一段保留换行的纯文本放进会话记录。

        表格、启动报告与缩进文本走这条通道，Markdown 渲染器不会把单换行合并成
        空格，列宽对齐也不会被重新解释。
        """
        self._transcript.append(TranscriptEntry("plain", _clean_text(text)))
        self._trim_transcript()
        self._bump()

    def on_clear_history(self) -> None:
        self._history = []
        self._transcript = []
        self._thinking_text = []
        self._thinking_buffer = []
        self._thinking_active = False
        self._thinking_entry = None
        self._thinking_expanded = False
        self._tools = {}
        self._tool_order = []
        self._plan = None
        self._answer = []
        self._answer_open = False
        self._answer_entry_open = False
        self._bump()

    def replay(self, messages: Sequence[object]) -> None:
        """把一段历史转录重画到记录区（切换会话、回退之后）。

        条目由 :func:`~braid_coding_agent.render.history.history_entries` 统一切分，
        因此恢复出来的记录与当时那一轮的形状一致：用户发言、思考卡、工具调用行、
        工具结果行、正文都在。思考与正文保持整段原文（Markdown 与折叠由渲染层处理），
        其余条目按行拆分。
        """
        self.on_clear_history()
        for entry in history_entries(messages):
            if entry.kind == "user":
                self.on_user(entry.text)
            elif entry.kind == "thinking":
                self._transcript_whole("thinking", entry.text)
            elif entry.kind == "answer":
                self._transcript_whole("answer", entry.text)
            else:
                self._transcript_append(entry.kind, entry.text, level=entry.level)
        self._bump()

    # ------------------------------------------------------------ 事件入口

    def handle_event(self, event: SessionEvent) -> None:
        """作为 ``session.subscribe`` 的监听器：把真实事件翻成语义入口。"""
        self._bump()
        if isinstance(event, MessageStartEvent):
            if isinstance(event.message, AssistantMessage):
                # 新回合开始：上一回合未提交的内容已在 message_end 兜底提交。
                self._answer = []
                self._answer_open = True
                self._answer_entry_open = False
                self._thinking_text = []
                self._thinking_buffer = []
                self._thinking_active = False
                # 新回合的思考是一张新卡片，不与上一条记录合并。
                self._thinking_entry = None
            elif isinstance(event.message, UserMessage):
                self.on_user(_message_text(event.message))
            return
        if isinstance(event, MessageUpdateEvent):
            inner = event.assistant_message_event
            if isinstance(inner, ThinkingStartEvent):
                self._thinking_active = True
            elif isinstance(inner, ThinkingDeltaEvent):
                self.on_thinking(inner.delta)
            elif isinstance(inner, ThinkingEndEvent):
                self.on_thinking_end()
            elif isinstance(inner, TextStartEvent):
                # 只有上一块已经提交、没有未提交内容时才清空；否则保留累积文本。
                if not self._answer:
                    self._answer = []
                self._answer_open = True
            elif isinstance(inner, TextDeltaEvent):
                self.on_text(inner.delta)
            elif isinstance(inner, TextEndEvent):
                # content 是权威全文：用它校正增量累积的偏差后再提交。
                if inner.content:
                    self._answer = [inner.content]
                self.on_text_end()
            return
        if isinstance(event, MessageEndEvent):
            if isinstance(event.message, AssistantMessage) and self._answer_open:
                self.on_text_end()
            return
        if isinstance(event, ToolExecutionStartEvent):
            self.on_tool_start(event.tool_call_id, event.tool_name, event.args)
            return
        if isinstance(event, ToolExecutionEndEvent):
            size = _result_size(event.result)
            path = _output_path(event.result)
            self.on_tool_end(
                event.tool_call_id,
                duration_ms=event.duration_ms,
                size=size,
                output_path=path,
                is_error=event.is_error,
            )
            return
        if isinstance(event, PlanUpdateEvent):
            self.on_plan(event.state)
            return
        if isinstance(event, PlanModeEvent):
            self.on_plan_mode(event.state, event.reason)
            return
        if isinstance(event, ModelChangedEvent):
            self.on_model_changed(event.model)
            self.on_notice(f"模型切换为 {event.model.provider}/{event.model.id}")
            return
        if isinstance(event, AgentSettledEvent):
            self._thinking_active = False
            self._thinking_buffer = []
            return
        if isinstance(event, ThinkingLevelChangedEvent):
            self.on_notice(f"思考级别切换为 {event.level}")
            return
        if isinstance(event, SummarizationRetryScheduledEvent):
            self.on_notice(
                f"摘要重试 {event.attempt}/{event.max_attempts}（{event.delay_ms}ms 后）",
                role="warn",
            )
            return
        if isinstance(event, SummarizationRetryAttemptStartEvent):
            self.on_notice("摘要重试请求已发出", role="warn")
            return
        if isinstance(event, SummarizationRetryFinishedEvent):
            self.on_notice("摘要重试已结束")
            return
        if isinstance(event, AgentEndWithRetryEvent) and event.will_retry:
            self.on_notice("请求失败，准备自动重试…", role="warn")
            return
        if isinstance(event, AutoRetryStartEvent):
            self.on_notice(
                f"自动重试 {event.attempt}/{event.max_attempts}（{event.delay_ms}ms 后）",
                role="warn",
            )
            return
        if isinstance(event, AutoRetryEndEvent):
            self.on_notice(
                f"重试成功（第 {event.attempt} 次）" if event.success else "重试放弃",
                role="ok" if event.success else "err",
            )
            return
        if isinstance(event, CompactionStartEvent):
            self.on_notice("压缩中…", role="warn")
            return
        if isinstance(event, CompactionEndEvent):
            if event.aborted:
                self.on_notice("压缩已取消", role="err")
            elif event.error_message:
                self.on_notice(event.error_message, role="err")
            else:
                self.on_notice("压缩完成")
            return
        if isinstance(event, CompletionEvidenceEvent):
            if event.unverified:
                self.on_notice("改了文件但没有运行验证命令", role="warn")
            return
        if isinstance(event, ContextWarningEvent):
            self.on_notice(
                f"上下文接近上限：已用 {event.tokens}/{event.context_window} tokens",
                role="warn",
            )
            return
        if isinstance(event, ToolResultCleanupEvent):
            saved = event.chars_before - event.chars_after
            self.on_notice(f"已清理 {event.cleared} 条旧工具结果（省下 {saved} 字符）", role="warn")
            return
        if isinstance(event, ExtensionErrorEvent):
            self.on_notice(f"扩展 {event.extension} 失败：{event.error}", role="err")
            return
        if isinstance(event, QueueUpdateEvent):
            for text in (*event.steering, *event.follow_up):
                self.on_notice(f"已排队：{text[:60]}")
            return

    # ---------------------------------------------------------------- 快照

    def snapshot(self) -> TuiSnapshot:
        thinking: ActivityEntry | None = None
        if self._thinking_active and self._thinking_buffer:
            tail = self._thinking_buffer[-self.THINKING_TAIL_LINES :]
            full = "".join(self._thinking_text)
            thinking = ActivityEntry(
                title="✻ 思考",
                # 纯文本，不上 ANSI：样式交给渲染层，避免乱码。
                lines=tuple(_clean_text(line) for line in tail),
                max_lines=self.THINKING_TAIL_LINES,
                total_lines=len(full.splitlines()),
                expanded=self._thinking_expanded,
            )
        cards = tuple(
            ToolCardView(
                call_id=state.call_id,
                label=f"{state.name} {state.args_text}".strip(),
                status=state.status,
                duration_ms=state.duration_ms,
                detail=self._tool_detail(state),
                expanded=state.expanded,
            )
            for call_id in self._tool_order
            if (state := self._tools.get(call_id)) is not None
        )
        status_view = self._status_view()
        return TuiSnapshot(
            history_lines=tuple(self._history),
            thinking=thinking,
            thinking_max_lines=self.THINKING_TAIL_LINES,
            tool_cards=cards,
            plan=self._plan_panel(),
            status=status_view.summary,
            streaming_answer="".join(self._answer),
            transcript=tuple(self._transcript),
            revision=self._revision,
            status_view=status_view,
            thinking_expanded=self._thinking_expanded,
        )

    def _plan_panel(self) -> PlanView | None:
        """面板内容：实施计划正文 + 执行步骤表。两者都没有时返回 ``None``。"""
        document = tuple(self._plan_mode.plan.splitlines()) if self._plan_mode.has_plan else ()
        steps = self._plan
        if not document and steps is None:
            return None
        mode = ""
        if self._plan_mode.active:
            mode = "规划中"
        elif self._plan_mode.has_plan:
            mode = "已批准" if self._plan_mode.approved else "未批准"
        if steps is None:
            return PlanView(
                revision=self._plan_mode.revision,
                total=0,
                completed=0,
                lines=(),
                document=document,
                document_revision=self._plan_mode.revision,
                mode=mode,
            )
        return replace(
            steps,
            document=document,
            document_revision=self._plan_mode.revision,
            mode=mode,
        )

    def _tool_detail(self, state: _ToolState) -> str:
        if not state.expanded:
            return ""
        metrics = [
            part
            for part in (
                f"{state.duration_ms}ms" if state.duration_ms is not None else "",
                state.size,
            )
            if part
        ]
        parts = [f"参数 {state.args_text}" if state.args_text else "参数（无）"]
        if metrics:
            parts.append(" · ".join(metrics))
        if state.output_path:
            parts.append(f"输出 {state.output_path}")
        return " | ".join(parts)

    def _status_view(self) -> StatusView:
        return StatusView(
            model=f"{self._model.provider}/{self._model.id}",
            context_percent=self._context_percent,
            cost=self._cost,
            tool_count=self._tool_count,
            permission=self._permission_mode,
            plan=(f"计划 {self._plan.completed}/{self._plan.total}" if self._plan else ""),
            background=self._background,
            used_tokens=self._used_tokens,
            context_remaining=self._context_remaining,
            context_window=self._context_window,
            cache_hit=self._cache_hit,
            fields=self._statusline_fields,
        )


# ---------------------------------------------------------------- 工具函数


_ARG_KEYS = ("path", "command", "pattern", "file_path", "query", "url")


def _summarize_args(args: JsonValue) -> str:
    if isinstance(args, dict):
        for key in _ARG_KEYS:
            value = args.get(key)
            if isinstance(value, str) and value.strip():
                text = " ".join(value.split())
                return text[:40] + ("…" if len(text) > 40 else "")
    return ""


def _result_size(result: AgentToolResult) -> str:
    chars = sum(len(block.text) for block in result.content if isinstance(block, TextContent))
    if chars <= 0:
        return ""
    if chars < 1024:
        return f"{chars}B"
    return f"{chars / 1024:.1f}KB"


def _output_path(result: AgentToolResult) -> str | None:
    details = result.details
    if isinstance(details, dict):
        for key in ("outputFile", "path", "file"):
            value = details.get(key)
            if isinstance(value, str) and value:
                return value
    return None


def _message_text(message: UserMessage | AssistantMessage) -> str:
    content: Sequence[ContentBlock] | str = message.content
    if isinstance(content, str):
        return content
    return "".join(block.text for block in content if isinstance(block, TextContent))
