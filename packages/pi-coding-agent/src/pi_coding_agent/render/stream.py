"""渲染层：把会话事件变成终端上可以读的行（S16）。

对应上游 ``pi/packages/coding-agent/src/modes/interactive/`` 的组件思路——
``AssistantMessageComponent``（文本/思考）与 ``ToolExecutionComponent``（工具状态）——
还有 ``pi/packages/tui/src/components/loader.ts`` 的状态行。**不**逐行移植：上游的
组件树由 ``packages/tui`` 的差分渲染器驱动，每个组件记住自己占了几行，靠光标上移
重画实现"原地更新"。PLAN S16 明确不做全屏 TUI，所以渲染策略退化成三条规则：

1. **只追加**：助手文本、思考提示、工具摘要都编译成"一次写一行"，不用光标上移；
2. **状态行可以原地覆盖**：工具执行开始时写一行不带换行的状态，结束时用
   ``\\r`` + ``\\x1b[K`` 覆盖它——终端里看到的是"一行从 ``…`` 变成 ``✓``"；
   输出被重定向到文件时（``live=False``）不写状态行，只留最终的摘要行；
3. **权威校正**：流式阶段按 delta 追加，``message_end`` 到达的官方消息才是事实；
   两者文本不一致时补一条校正行，而不是假装流式内容就是最终内容。

## 为什么折行要按显示宽度

``len("你好")`` 是 2，终端上占 4 列；``len("🙂")`` 是 1，终端上占 2 列。用 ``len``
折行会让中文与 emoji 的行在 80 列终端里溢出。这里用 :func:`wcwidth.wcswidth`
量宽度（PLAN S16 的坑一栏指定了这一点），并在没有空格可断时按列硬断——
CJK 段落本来就没有空格可用。

## 为什么渲染器不认识 Session

它只消费 :data:`pi_coding_agent.session.agent_session.SessionEvent`，不持有会话、
不发请求、不读时钟。这一层可以被单元测试直接喂事件序列（见
``packages/pi-coding-agent/tests/repl/test_render.py``），也可以在
``pi_coding_agent.modes.repl`` 里作为唯一的输出出口。
"""

from __future__ import annotations

import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import TextIO

from wcwidth import wcswidth, wcwidth

from pi_agent.tools import AgentToolResult
from pi_agent.types import (
    AgentEndEvent,
    LoopGuardTriggeredEvent,
    MessageEndEvent,
    MessageStartEvent,
    MessageUpdateEvent,
    ToolExecutionEndEvent,
    ToolExecutionStartEvent,
)
from pi_ai.types import (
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
from pi_coding_agent.session.agent_session import (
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
    QueueUpdateEvent,
    SessionEvent,
)
from pi_coding_agent.tools.truncate import format_size

__all__ = [
    "RenderStyle",
    "StreamRenderer",
    "display_width",
    "summarize_args",
    "wrap_text",
]

#: ANSI 转义。颜色只由 :class:`RenderStyle` 决定，测试里关掉以便逐字比对。
_RESET = "\x1b[0m"
_COLORS: dict[str, str] = {
    "dim": "\x1b[2m",
    "bold": "\x1b[1m",
    "red": "\x1b[31m",
    "green": "\x1b[32m",
    "yellow": "\x1b[33m",
    "cyan": "\x1b[36m",
}

#: 工具参数里最值得显示给用户的键，按优先级排列（与 S10 的七个工具对齐）。
_ARG_KEYS: tuple[str, ...] = ("path", "command", "pattern", "file_path", "query", "url")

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
    """渲染参数。``width`` 是折行列数，``color`` 为假时输出纯文本。"""

    width: int = 80
    color: bool = True


# ------------------------------------------------------------------ 宽度与折行


def display_width(text: str) -> int:
    """字符串在等宽终端里占的列数。控制字符按 1 列算（正常文本里不会出现）。"""
    width = wcswidth(text)
    return width if width >= 0 else sum(max(wcwidth(char), 1) for char in text)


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
        #: ``toolCallId`` → 状态行标签。并发执行时只有 id 能对回参数。
        self._tool_labels: dict[str, str] = {}

    # ------------------------------------------------------------ 外部入口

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

    # ------------------------------------------------------------ 普通输出

    def write_line(self, text: str = "") -> None:
        """写一行（自动折行），不附加任何颜色。"""
        for line in wrap_text(text, self._style.width):
            self._write(line + "\n")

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
        self._write(self._paint(f"pi> {first}", "cyan") + "\n")
        for line in rest:
            self._write("    " + line + "\n")

    def status_line(self, text: str) -> None:
        """TTY 下输出一行状态；非 TTY 完全不写（S27）。

        行式 REPL 没有上游 footer 那样的固定区域：状态行与工具状态行共用屏幕最后
        一行。这里写成一条已经收尾的普通行，由 ``message_end`` 触发，因此不会与流式
        文本、工具状态或命令输出争同一行。非 TTY 时整行省略，管道消费者拿到的是
        回答本身，而不是每轮重复的进度信息。
        """
        self._close_status()
        if not self._live:
            return
        self._write(self._paint(f"· {text}", "dim") + "\n")

    # --------------------------------------------------------- 消息内部状态

    def _begin_message(self) -> None:
        self._close_status()
        self._streamed = {}
        self._thinking_chars = 0
        self._writer = _LineWriter(emit=self._write_stream_line, width=self._style.width)

    def _on_update(self, event: MessageUpdateEvent) -> None:
        inner = event.assistant_message_event
        if isinstance(inner, (TextStartEvent, TextEndEvent)):
            if isinstance(inner, TextEndEvent):
                self._streamed[inner.content_index] = inner.content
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
            self.notice(f"思考 {self._thinking_chars} 字（已折叠）")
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
        """记住这次调用的标签；交互终端里再写一行"正在跑"的状态。

        标签按 ``toolCallId`` 存：执行阶段是并发的，``tool_execution_end`` 按完成
        顺序到达，只有 id 能把摘要对回它自己的参数。
        """
        self._finish_text()
        label = f"{name} {summarize_args(args)}".strip()
        self._tool_labels[tool_call_id] = label
        if self._live:
            self._write(self._paint(f"· {label} ", "dim"))
            self._status_open = True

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
        """
        label = self._tool_labels.pop(tool_call_id, name)
        mark = "✗" if is_error else "✓"
        color = "red" if is_error else "green"
        metrics = [_result_size(result)]
        if duration_ms is not None:
            metrics.insert(0, f"{duration_ms}ms")
        line = self._paint(f"{mark} {label} · " + " · ".join(metrics), color)
        if self._status_open and self._live:
            # 覆盖刚才那行状态：\r 回到行首，\x1b[K 清到行尾。
            self._write("\r\x1b[K" + line + "\n")
        else:
            self._write(line + "\n")
        self._status_open = False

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

    def _write_stream_line(self, line: str) -> None:
        self._write(line + "\n")

    def _write(self, text: str) -> None:
        self._out.write(text)
        self._out.flush()

    def _paint(self, text: str, color: str) -> str:
        if not self._style.color:
            return text
        return f"{_COLORS[color]}{text}{_RESET}"
