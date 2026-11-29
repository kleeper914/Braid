"""渲染层：把会话事件变成终端上可以读的行。

不做全屏 TUI，渲染策略退化成三条规则：

1. **只追加**：助手文本、思考提示、工具摘要都编译成"一次写一行"，不用光标上移；
2. **状态行可以原地覆盖**：工具执行期间写一行不带换行的聚合状态（几个工具在跑、
   最近两个的名字、spinner），每次重画都用 ``\\r`` + ``\\x1b[K`` 覆盖同一行；
   输出被重定向到文件时（``live=False``）不写状态行，只留每个工具结束时的摘要行；
3. **权威校正**：流式阶段按 delta 追加，``message_end`` 到达的官方消息才是事实；
   两者文本不一致时补一条校正行，而不是假装流式内容就是最终内容。

## 为什么状态行是聚合的

一批工具调用是并发执行的（见 ``braid_agent.loop`` 的并发执行器），``tool_execution_end``
按完成顺序到达。行式渲染只有**一行**可以原地改写，于是并发的工具共用一行聚合状态：
数量 + 最近两个标签 + spinner，每个工具结束时擦掉这行、追加它自己的摘要、再画回
剩下的。这样第二个工具开始时不会把第一个的状态挤到同一行，第一个结束时也不会
连带擦掉第二个。

## 为什么 spinner 由调用方推进

渲染器不读时钟（它只消费事件），测试才能对着确定的一帧断言。真实终端里一个跑了
30 秒的 ``bash`` 需要看得见的进展，所以 :meth:`StreamRenderer.tick` 由交互模式按固定
节拍调一次；非 TTY 下它是空操作。

## 为什么折行要按显示宽度

``len("你好")`` 是 2，终端上占 4 列；``len("🙂")`` 是 1，终端上占 2 列。用 ``len``
折行会让中文与 emoji 的行在 80 列终端里溢出。这里用 :func:`wcwidth.wcswidth`
量宽度，并在没有空格可断时按列硬断——
CJK 段落本来就没有空格可用。

## 为什么渲染器不认识 Session

它只消费 :data:`braid_coding_agent.session.agent_session.SessionEvent`，不持有会话、
不发请求、不读时钟。这一层可以被单元测试直接喂事件序列（见
``packages/braid-coding-agent/tests/repl/test_render.py``），也可以在
``braid_coding_agent.modes.repl`` 里作为唯一的输出出口。

## 主题与面板

``RenderStyle.theme`` 提供浅色与深色两套 truecolor 配色，``color`` 为假时所有面板
方法退化成纯文本行。命令面板的左列按 ``display_width`` 补齐，含中文的 usage 也落在
同一列。底部状态行原地覆盖：写任何内容之前先擦掉它，内容输出完成后再重画；工具
状态行在跑时占用同一行。输入前由 ``end_footer()`` 收尾，提示符从下一行开始。
"""

from __future__ import annotations

import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TextIO

from wcwidth import wcwidth

from braid_agent.tools import AgentToolResult
from braid_agent.types import (
    AgentEndEvent,
    LoopGuardTriggeredEvent,
    MessageEndEvent,
    MessageStartEvent,
    MessageUpdateEvent,
    ToolExecutionEndEvent,
    ToolExecutionStartEvent,
)
from braid_ai.types import (
    AssistantMessage,
    JsonValue,
    TextContent,
    TextDeltaEvent,
    TextEndEvent,
    TextStartEvent,
    ThinkingDeltaEvent,
    ThinkingEndEvent,
    ThinkingStartEvent,
    ToolCallDeltaEvent,
    ToolCallEndEvent,
    ToolCallStartEvent,
)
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
    ToolResultCleanupEvent,
)
from braid_coding_agent.tools.truncate import format_size

from .theme import (
    LIGHT_THEME,
    Theme,
    display_width,
    pad_to_width,
    paint,
    progress_bar,
)

__all__ = [
    "RenderStyle",
    "StreamRenderer",
    "display_width",
    "summarize_args",
    "wrap_text",
]

#: 旧的角色名映射到主题角色。调用点沿用 ``dim`` / ``red`` 这类名字，
#: 颜色值统一从 :class:`~braid_coding_agent.render.theme.Theme` 读取。
_ROLE_ALIASES: dict[str, str] = {
    "dim": "muted",
    "bold": "accent",
    "red": "err",
    "green": "ok",
    "yellow": "warn",
    "cyan": "user",
}

#: 面板左列的显示宽度；中文 usage 按 ``display_width`` 补齐后两列才对齐。
_PANEL_LEFT_WIDTH = 26

#: 工具参数里最值得显示给用户的键，按优先级排列。
_ARG_KEYS: tuple[str, ...] = ("path", "command", "pattern", "file_path", "query", "url")

#: 聚合状态行的 spinner 帧。只在交互终端里出现，纯文本输出里不存在。
_SPINNER_FRAMES: tuple[str, ...] = ("⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏")

#: 聚合状态行里单个工具标签的最大显示宽度。两个标签加上前缀要能落在一行里。
_STATUS_LABEL_WIDTH = 28

#: 压缩开始的提示语。三种触发原因的说法不同：手动是"我在等"，阈值是"快满了"，
#: 溢出是"已经撞上了，压缩后重试"。
_COMPACTION_START_TEXT: dict[str, str] = {
    "manual": "手动压缩中…",
    "threshold": "上下文接近上限，自动压缩中…",
    "overflow": "上下文溢出，压缩后重试…",
}


def _guard_text(event: LoopGuardTriggeredEvent) -> str:
    """护栏事件 → 一行中文。数字放在最前面，用户一眼看到"卡在哪"。

    三种护栏的后果不同，说法也不同：重复调用拦下的是一次调用（run 继续），
    另外两种是整次 run 到此为止。
    """
    if event.guard == "repeated_tool_call":
        return (
            f"连续 {event.repeats} 次相同的 {event.tool_name} 调用，已拦下这一次"
            "（run 继续，模型会看到拦截原因）"
        )
    if event.guard == "request_budget":
        return f"请求预算用尽（{event.used}/{event.limit}），本次 run 结束"
    return f"回合上限用尽（{event.used}/{event.limit}），本次 run 结束"


@dataclass(slots=True)
class RenderStyle:
    """渲染参数。``color`` 为假时输出纯文本，``theme`` 提供交互终端的配色。"""

    width: int = 80
    color: bool = True
    theme: Theme = LIGHT_THEME


# ------------------------------------------------------------------ 宽度与折行


def wrap_text(text: str, width: int) -> list[str]:
    """按显示宽度折行；保留原有换行，空行折成空串。"""
    if width <= 0:
        return [text]
    lines: list[str] = []
    for raw in text.split("\n"):
        lines.extend(_wrap_line(raw, width))
    return lines


def _wrap_line(line: str, width: int) -> list[str]:
    """单行折行：有空格时按词断，没有空格（CJK 段落）时按列硬断。"""
    if line == "":
        return [""]
    lines: list[str] = []
    current: list[str] = []
    current_width = 0
    for char in line:
        char_width = max(wcwidth(char), 1)
        if current and current_width + char_width > width:
            cut = _last_space_index(current)
            if cut > 0:
                lines.append("".join(current[:cut]))
                current = current[cut + 1 :]
                current_width = sum(max(wcwidth(item), 1) for item in current)
            else:
                lines.append("".join(current))
                current = []
                current_width = 0
        current.append(char)
        current_width += char_width
    if current or not lines:
        lines.append("".join(current))
    return lines


def _last_space_index(chars: list[str]) -> int:
    for index in range(len(chars) - 1, -1, -1):
        if chars[index] == " ":
            return index
    return -1


# ------------------------------------------------------------------ 工具摘要


def summarize_args(args: Mapping[str, JsonValue]) -> str:
    """从工具参数里挑一个最能说明"它在干什么"的值，截断到 40 列。

    显示的永远是模型给出的原文（``tool_execution_start.args``），不是修补后的参数：
    调试时想知道"模型到底说了什么"，而结果里的 ``details`` 记录的是执行用的参数。
    """
    for key in _ARG_KEYS:
        value = args.get(key)
        if isinstance(value, str) and value.strip():
            return _clip(value.strip(), 40)
    for key, value in args.items():
        if isinstance(value, str) and value.strip():
            return f"{key}={_clip(value.strip(), 32)}"
    return ""


def _clip(text: str, width: int) -> str:
    """按显示宽度截断，超长补省略号。"""
    if display_width(text) <= width:
        return text
    kept: list[str] = []
    used = 0
    for char in text:
        char_width = max(wcwidth(char), 1)
        if used + char_width > width - 1:
            break
        kept.append(char)
        used += char_width
    return "".join(kept) + "…"


def _result_size(result: AgentToolResult) -> str:
    """工具结果的可见内容体积；只算文本块，图片按块数报。"""
    text_bytes = 0
    images = 0
    for block in result.content:
        if isinstance(block, TextContent):
            text_bytes += len(block.text.encode("utf-8"))
        else:
            images += 1
    if images:
        return f"{format_size(text_bytes)}+{images}img"
    return format_size(text_bytes)


# ------------------------------------------------------------------ 行写入器


@dataclass(slots=True)
class _LineWriter:
    """流式文本的"未完成行"缓冲：够一行就吐出去，剩下的留着等下一个 delta。

    流式文本不能整段等 ``message_end`` 再打印（那样等于没有流式），也不能每个 delta
    都补一个换行（那样一句话被切成十几行）。折行状态因此必须跨 delta 保持。
    """

    emit: Callable[[str], None]
    width: int
    _current: list[str] = field(default_factory=list[str])
    _current_width: int = 0

    def feed(self, text: str) -> None:
        for char in text:
            if char == "\n":
                self._flush_line()
                continue
            char_width = max(wcwidth(char), 1)
            while self._current and self._current_width + char_width > self.width:
                self._break_line()
            self._current.append(char)
            self._current_width += char_width

    def finish(self) -> None:
        """收尾：把残留的半行吐出去（``message_end``/``text_end`` 调用）。"""
        if self._current:
            self._flush_line()

    def _break_line(self) -> None:
        """一行满了：有空格就在最后一个空格处断（不拆开英文单词），否则按列硬断。

        CJK 段落没有空格，所以中文永远是硬断——这与终端自己的折行行为一致。
        英文与路径反而必须按词断，否则 ``Ctrl+C`` 会被劈成 ``Ct`` / ``rl+C``。
        """
        cut = _last_space_index(self._current)
        if cut > 0:
            head = "".join(self._current[:cut])
            rest = self._current[cut + 1 :]
        else:
            head = "".join(self._current)
            rest = []
        self.emit(head)
        self._current = rest
        self._current_width = sum(max(wcwidth(item), 1) for item in rest)

    def _flush_line(self) -> None:
        line = "".join(self._current)
        self._current = []
        self._current_width = 0
        self.emit(line)


# ------------------------------------------------------------------- 渲染器


class StreamRenderer:
    """把一次会话的事件流写成终端行。

    :param out: 输出流（默认 stdout）。测试传 ``io.StringIO``。
    :param style: 折行宽度与颜色开关。
    :param live: 是否为交互终端。为真时工具状态行用 ``\\r`` 原地覆盖；为假时
        只输出最终摘要行——管道/日志里每个工具两行是噪音。
    """

    def __init__(
        self,
        out: TextIO | None = None,
        *,
        style: RenderStyle | None = None,
        live: bool = False,
    ) -> None:
        self._out: TextIO = out if out is not None else sys.stdout
        self._style = style if style is not None else RenderStyle()
        self._live = live
        self._writer: _LineWriter | None = None
        #: 本条助手消息里每个内容块已经流出去的文本（按 contentIndex）。
        self._streamed: dict[int, str] = {}
        self._thinking_chars = 0
        self._status_open = False
        #: ``toolCallId`` → 标签，按启动顺序排列。并发执行时只有 id 能对回参数，
        #: 聚合状态行也靠它算"现在有几个在跑、最近两个是谁"。
        self._running_tools: dict[str, str] = {}
        #: spinner 当前帧。只有 :meth:`tick` 推进它，事件渲染永远落在同一帧上。
        self._spinner = 0
        #: 底部状态行的文本，以及它是否停在屏幕最后一行。
        self._footer_text: str | None = None
        self._footer_open = False

    # ------------------------------------------------------------ 外部入口

    @property
    def live(self) -> bool:
        """是否在交互终端里原地改写状态行。交互模式据此决定要不要起 spinner 任务。"""
        return self._live

    @property
    def visual(self) -> bool:
        """是否启用主题色与面板装饰。管道输出保持纯文本。"""
        return self._style.color

    def tick(self) -> None:
        """让聚合状态行的 spinner 走一格。没有工具在跑时什么都不做。

        节拍由调用方给（交互模式按固定间隔调）：渲染器自己不读时钟，否则每一帧
        输出都带上"什么时候渲染的"这个不可复现的输入，快照测试就没法写。
        """
        if not self._live or not self._running_tools:
            return
        self._spinner = (self._spinner + 1) % len(_SPINNER_FRAMES)
        self._render_status()

    def handle(self, event: SessionEvent) -> None:
        """一条会话事件 → 输出。未知事件（未来的扩展事件）静默忽略。"""
        if isinstance(event, AgentEndWithRetryEvent):
            if event.will_retry:
                self.notice("请求失败，准备自动重试…")
            return
        if isinstance(event, AgentEndEvent):
            return
        if isinstance(event, AgentSettledEvent):
            self._close_status()
            return
        if isinstance(event, MessageStartEvent):
            if isinstance(event.message, AssistantMessage):
                self._begin_message()
            return
        if isinstance(event, MessageUpdateEvent):
            self._on_update(event)
            return
        if isinstance(event, MessageEndEvent):
            self._on_message_end(event.message)
            return
        if isinstance(event, ToolExecutionStartEvent):
            self._on_tool_start(event.tool_call_id, event.tool_name, event.args)
            return
        if isinstance(event, ToolExecutionEndEvent):
            self._on_tool_end(
                event.tool_call_id, event.tool_name, event.result, event.is_error, event.duration_ms
            )
            return
        if isinstance(event, AutoRetryStartEvent):
            self.notice(
                f"自动重试 {event.attempt}/{event.max_attempts}"
                f"（{event.delay_ms}ms 后）：{_clip(event.error_message, 60)}"
            )
            return
        if isinstance(event, AutoRetryEndEvent):
            if event.success:
                self.notice(f"重试成功（第 {event.attempt} 次）")
            else:
                self.error(f"重试放弃：{_clip(event.final_error or '未知错误', 80)}")
            return
        if isinstance(event, CompactionStartEvent):
            self.notice(_COMPACTION_START_TEXT.get(event.reason, "压缩中…"))
            return
        if isinstance(event, CompactionEndEvent):
            self._on_compaction_end(event)
            return
        if isinstance(event, QueueUpdateEvent):
            for text in event.steering:
                self.notice(f"已排队（steer）：{_clip(text, 60)}")
            for text in event.follow_up:
                self.notice(f"已排队（follow-up）：{_clip(text, 60)}")
            return
        if isinstance(event, ModelChangedEvent):
            self.notice(f"模型切换为 {event.model.provider}/{event.model.id}")
            return
        if isinstance(event, ExtensionErrorEvent):
            # 隔离不等于静默：扩展失败了要说出来，否则用户以为那条规则还生效。
            self.notice(f"扩展 {event.extension} 在 {event.event} 上失败：{_clip(event.error, 80)}")
            return
        if isinstance(event, LoopGuardTriggeredEvent):
            self.warning(_guard_text(event))
            return
        if isinstance(event, CompletionEvidenceEvent):
            self._on_completion_evidence(event)
            return
        if isinstance(event, ContextWarningEvent):
            self.warning(
                f"上下文接近自动压缩：已用 {event.tokens}/{event.context_window} tokens，"
                f"距触发线 {event.threshold} 还剩 {event.remaining_tokens} tokens"
                f"（{event.remaining_percent:.1f}%）"
            )
            return
        if isinstance(event, ToolResultCleanupEvent):
            self.notice(
                f"已清理 {event.cleared} 条旧工具结果"
                f"（{event.chars_before}→{event.chars_after} 字符）"
            )
            return
        if isinstance(event, PlanUpdateEvent):
            self._on_plan_update(event)
            return
        if isinstance(event, PlanModeEvent):
            self._on_plan_mode(event)
            return

    # ------------------------------------------------------------ 普通输出

    def write_line(self, text: str = "", role: str | None = None) -> None:
        """写一行（自动折行），``role`` 在交互终端里决定颜色。"""
        for line in wrap_text(text, self._style.width):
            painted = self._paint(line, role) if role is not None and self.visual else line
            self._write(painted + "\n")

    def notice(self, text: str) -> None:
        """提示信息：暗色、单行、可以随时忽略。"""
        self._close_status()
        self._write(self._paint(f"· {text}", "dim") + "\n")

    def warning(self, text: str) -> None:
        """警告：值得看一眼，但没有失败。护栏与未验证结论走这一档。"""
        self._close_status()
        self._write(self._paint(f"[注意] {text}", "yellow") + "\n")

    def error(self, text: str) -> None:
        """错误信息：红色，出现在它该出现的位置（不换到下一个提示符之后）。"""
        self._close_status()
        self._write(self._paint(f"[错误] {text}", "red") + "\n")

    def write_user(self, text: str) -> None:
        """回显一条用户输入。

        交互终端里 ``prompt_toolkit`` 已经把输入那行留在屏幕上了，但脚本化的
        stdin（管道/测试）没有——统一在这里回显，两种来源的输出形状才一致。
        """
        self._close_status()
        first, *rest = wrap_text(text, max(self._style.width - 4, 8))
        if self.visual:
            self._write(self._paint("▌ 用户", "user") + " " + first + "\n")
        else:
            self._write(self._paint(f"braid> {first}", "cyan") + "\n")
        for line in rest:
            self._write("    " + line + "\n")

    def status_line(self, text: str) -> None:
        """TTY 下原地刷新底部状态行；非 TTY 完全不写。

        输出任何内容之前先擦掉状态行，内容输出完成后再重画。工具状态行在跑时占用
        同一行，此时状态行让位。纯文本输出整行省略，管道消费方只看到回答与命令输出。
        """
        self._close_status()
        if not self._live or not self.visual:
            return
        if self._footer_open and text == self._footer_text:
            return
        self._clear_footer()
        if self._running_tools:
            return
        self._write_raw("\r\x1b[K" + self._paint(f"· {text}", "accent"))
        self._footer_open = True
        self._footer_text = text

    def end_footer(self) -> None:
        """输入前把状态行收尾，提示符从下一行开始。"""
        if self._footer_open:
            self._write_raw("\n")
            self._footer_open = False

    # -------------------------------------------------------------- 面板

    def section(self, title: str, subtitle: str | None = None) -> None:
        """命令面板标题。纯文本输出保持原来的标题行。"""
        self._close_status()
        if not self.visual:
            self.write_line(title)
            if subtitle:
                self.notice(subtitle)
            return
        self._write(self._paint(title, "accent", bold=True) + "\n")
        if subtitle:
            self._write(self._paint(subtitle, "muted") + "\n")
        self.rule()

    def rule(self) -> None:
        """交互终端里画一条分隔线；纯文本输出不增加行。"""
        if not self.visual:
            return
        self._write(self._paint("─" * self._style.width, "border") + "\n")

    def key_value(self, pairs: Sequence[tuple[str, str]]) -> None:
        """两列键值。键按显示宽度补齐，中文标签也在同一列起始。"""
        for key, value in pairs:
            if self.visual:
                self._write(self._paint(pad_to_width(key, 12), "muted") + " " + value + "\n")
            else:
                self._write(f"· {key} {value}\n")

    def progress(self, label: str, percent: float, detail: str) -> None:
        """上下文占用。纯文本输出保留百分比与明细。"""
        self._close_status()
        if not self.visual:
            self.notice(f"{label}：{detail} · {percent:.1f}%")
            return
        bar = self._paint(progress_bar(percent), "warn" if percent >= 80 else "accent")
        self._write(
            self._paint(label, "muted") + "  " + bar + f"  {percent:.1f}%  " + detail + "\n"
        )

    def panel_row(self, left: str, right: str, *, tag: str | None = None) -> None:
        """两列面板行；左列按显示宽度补齐，状态标记放在右列。"""
        self._close_status()
        padded = pad_to_width(left, _PANEL_LEFT_WIDTH)
        marked = f"[{tag}] {right}" if tag else right
        if self.visual:
            self._write(
                self._paint("· ", "muted")
                + self._paint(padded, "fg")
                + " "
                + self._paint(marked, "muted")
                + "\n"
            )
        else:
            self._write(f"· {padded} {marked}\n")

    # --------------------------------------------------------- 消息内部状态

    def _begin_message(self) -> None:
        self._close_status()
        self._streamed = {}
        self._thinking_chars = 0
        self._writer = _LineWriter(emit=self._write_stream_line, width=self._style.width)

    def _on_update(self, event: MessageUpdateEvent) -> None:
        inner = event.assistant_message_event
        if isinstance(inner, TextStartEvent):
            # 新的文本块从新的一行开始：上一个块可能停在半行（没有以换行结尾），
            # 不先收尾两个块会在终端里连成一句。
            self._finish_text()
            return
        if isinstance(inner, TextEndEvent):
            self._streamed[inner.content_index] = inner.content
            # 块结束就是行结束：后面无论是第二个文本块还是工具摘要，都不该接在这行后面。
            self._finish_text()
            return
        if isinstance(inner, TextDeltaEvent):
            self._streamed[inner.content_index] = (
                self._streamed.get(inner.content_index, "") + inner.delta
            )
            self._feed(inner.delta)
            return
        if isinstance(inner, ThinkingStartEvent):
            self._close_status()
            self._finish_text()
            self._thinking_chars = 0
            return
        if isinstance(inner, ThinkingDeltaEvent):
            self._thinking_chars += len(inner.delta)
            return
        if isinstance(inner, ThinkingEndEvent):
            prefix = "◌ " if self.visual else ""
            self.notice(f"{prefix}思考 {self._thinking_chars} 字（已折叠）")
            return
        if isinstance(inner, (ToolCallStartEvent, ToolCallEndEvent, ToolCallDeltaEvent)):
            # 工具调用的生命周期由 tool_execution_* 事件播报：那里有执行状态与耗时，
            # 这里再打印一次 "正在生成参数" 只会让屏幕滚动。
            return

    def _on_message_end(self, message: object) -> None:
        if not isinstance(message, AssistantMessage):
            return
        self._close_status()
        self._finish_text()
        for index, block in enumerate(message.content):
            if not isinstance(block, TextContent):
                continue
            streamed = self._streamed.get(index)
            if streamed is not None and streamed != block.text and block.text:
                # 流式内容与官方消息不一致：Provider 改了文本、或 end 事件晚到。
                # 权威消息才是模型真的说了什么，补一条完整版本，别让屏幕留住半句。
                self.notice("流式内容与最终消息不一致，以下为完整回答：")
                for line in wrap_text(block.text, self._style.width):
                    self._write(line + "\n")
        if message.stop_reason == "error":
            self.error(message.error_message or "请求失败")
        elif message.stop_reason == "aborted":
            self.error("已取消")
        elif message.stop_reason == "length":
            self.notice("回答被输出长度上限截断")
        self._streamed = {}
        self._thinking_chars = 0

    # ------------------------------------------------------------- 工具状态

    def _on_tool_start(self, tool_call_id: str, name: str, args: Mapping[str, JsonValue]) -> None:
        """记下这次调用，交互终端里再重画聚合状态行。

        标签按 ``toolCallId`` 存：执行阶段是并发的，``tool_execution_end`` 按完成
        顺序到达，只有 id 能把摘要对回它自己的参数。
        """
        self._finish_text()
        label = f"{name} {summarize_args(args)}".strip()
        self._running_tools[tool_call_id] = label
        self._render_status()

    def _on_tool_end(
        self,
        tool_call_id: str,
        name: str,
        result: AgentToolResult,
        is_error: bool,
        duration_ms: int | None,
    ) -> None:
        """折叠成一行摘要：``✓ read notes.txt · 12ms · 1.2KB``。

        摘要带参数（而不是只有工具名）：这一行是用户回头翻记录时唯一的线索，
        ``✓ read`` 后面不跟路径就等于什么都没说。

        顺序是"擦掉聚合状态行 → 写摘要 → 重画剩下那些"。反过来会先写摘要再擦，
        擦的时候连摘要一起擦掉；只擦不重画，则还在跑的第二个工具就没有状态了。
        """
        label = self._running_tools.pop(tool_call_id, name)
        mark = "✗" if is_error else "✓"
        color = "red" if is_error else "green"
        metrics = [_result_size(result)]
        if duration_ms is not None:
            metrics.insert(0, f"{duration_ms}ms")
        line = self._paint(f"{mark} {label} · " + " · ".join(metrics), color)
        if self._status_open:
            # \r 回到行首，\x1b[K 清到行尾：这一行本来就是状态，用完就该消失。
            self._write("\r\x1b[K")
            self._status_open = False
        self._write(line + "\n")
        self._render_status()

    def _on_compaction_end(self, event: CompactionEndEvent) -> None:
        if event.aborted:
            self.error("压缩已取消")
            return
        if event.result is None:
            self.error(event.error_message or "压缩失败")
            return
        after = event.result.estimated_tokens_after
        tail = f" → 约 {after} tokens" if after is not None else ""
        self.notice(f"压缩完成：{event.result.tokens_before} tokens{tail}")

    def _on_completion_evidence(self, event: CompletionEvidenceEvent) -> None:
        """改了文件却没有验证：说出结论缺什么，而不是替用户判定对错。"""
        if not event.unverified:
            return
        files = "、".join(event.modified_paths[:3])
        more = f" 等 {len(event.modified_paths)} 个文件" if len(event.modified_paths) > 3 else ""
        self.warning(f"未验证：改了 {files}{more}，这次 run 没有执行任何验证命令")

    def _on_plan_update(self, event: PlanUpdateEvent) -> None:
        """计划每次真实变化都完整重印一遍。

        行式渲染没有"原地更新第 3 行"的能力，也不该有：终端回滚时用户翻到的每一版
        计划都是当时的事实。清空计划时只说一句——一份空列表印出来等于噪音。
        """
        self._close_status()
        state = event.state
        if state.is_empty:
            self.notice("计划已清空")
            return
        header = (
            f"计划（第 {state.revision} 版 · {state.completed}/{state.total} 完成"
            + (f" · 正在做：{state.current.step}" if state.current is not None else "")
            + "）："
        )
        self._write(self._paint(f"· {header}", "dim") + "\n")
        for line in state.lines():
            self._write("  " + line + "\n")

    def _on_plan_mode(self, event: PlanModeEvent) -> None:
        """规划模式的状态变化。

        计划正文在这里完整印一遍：审批提示只说"以上计划是否批准"，用户要先看到计划
        才能回答。其余几个状态只印一行——它们是模式的开关，不是内容。
        """
        self._close_status()
        state = event.state
        if event.reason == "submitted":
            header = f"实施计划（第 {state.revision} 版"
            header += f" · {state.goal}）" if state.goal else "）"
            self._write(self._paint(f"· {header}：", "dim") + "\n")
            for line in state.plan.splitlines():
                self.write_line(line)
            self._write(
                self._paint("· 计划已提交，等待批准；批准之前不会产生任何文件改动", "dim") + "\n"
            )
            return
        labels = {
            "entered": "已进入规划模式（只读）",
            "approved": f"已批准第 {state.revision} 版计划，规划模式已退出",
            "revised": f"保持规划模式，第 {state.revision} 版计划待修改",
            "left": "已退出规划模式",
        }
        self.notice(labels.get(event.reason, "规划模式状态变化"))

    # ---------------------------------------------------------------- 底层

    def _feed(self, text: str) -> None:
        if self._writer is None:
            self._begin_message()
        assert self._writer is not None
        self._writer.feed(text)

    def _finish_text(self) -> None:
        if self._writer is not None:
            self._writer.finish()
            self._writer = None

    def _close_status(self) -> None:
        """状态行没收尾就换行——否则后续输出会接在它后面。"""
        if self._status_open:
            self._write("\n")
            self._status_open = False

    def _render_status(self) -> None:
        """重画聚合状态行。非交互终端不写（重定向到文件时 ``\\r`` 是乱码）。

        已经有一行状态时用 ``\\r\\x1b[K`` 原地替换，否则新起一行——两种情况写出的
        东西必须让用户看到"同一行在变"，而不是每来一个工具就多一行。
        """
        if not self._live or not self._running_tools:
            return
        prefix = "\r\x1b[K" if self._status_open else ""
        self._write(prefix + self._paint(f"· {self._status_text()} ", "dim"))
        self._status_open = True

    def _status_text(self) -> str:
        """状态行正文：``2 个工具运行中：read a.txt、bash ls ⠋``。

        只列最近启动的两个：行式渲染只有一行，工具再多也只能挑最相关的两个；
        总数放在最前面，用户仍然知道"还有几个没结束"。
        """
        labels = list(self._running_tools.values())
        shown = "、".join(_clip(label, _STATUS_LABEL_WIDTH) for label in labels[-2:])
        return f"{len(labels)} 个工具运行中：{shown} {_SPINNER_FRAMES[self._spinner]}"

    def _write_stream_line(self, line: str) -> None:
        self._write(line + "\n")

    def _clear_footer(self) -> None:
        if self._footer_open:
            self._write_raw("\r\x1b[K")
            self._footer_open = False

    def _write(self, text: str) -> None:
        self._clear_footer()
        self._write_raw(text)

    def _write_raw(self, text: str) -> None:
        self._out.write(text)
        self._out.flush()

    def _paint(self, text: str, color: str, *, bold: bool = False) -> str:
        if not self._style.color:
            return text
        role = _ROLE_ALIASES.get(color, color)
        return paint(text, role, self._style.theme, bold=bold or color == "bold")
