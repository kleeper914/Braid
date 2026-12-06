"""Rich 渲染层：把内容块翻成按行组织的终端片段。

Rich 负责 Markdown、代码高亮、Diff、Panel 与进度条；这一层把 Rich 渲染出的
``Segment`` 转成 prompt_toolkit 能直接消费的 ``(样式, 文本)`` 片段。样式用
inline 形式（``fg:#rrggbb bold``），不依赖预定义的样式类。

每次渲染都以终端宽度为输入：Rich 自己折行，prompt_toolkit 的窗口不再二次折行，
中英文混排与宽字符的宽度计算只发生一次。
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from itertools import pairwise
from typing import IO, TYPE_CHECKING, ClassVar, cast

from prompt_toolkit.formatted_text import FormattedText
from rich.color import Color
from rich.console import Console, ConsoleOptions, Group, JustifyMethod, RenderableType, RenderResult
from rich.panel import Panel
from rich.progress_bar import ProgressBar
from rich.segment import Segment
from rich.style import Style as RichStyle
from rich.syntax import Syntax
from rich.text import Text
from rich.theme import Theme as RichTheme
from wcwidth import wcswidth

from braid_coding_agent.render.theme import LIGHT_THEME, THEMES, Theme
from braid_coding_agent.statusline import StatusLineValues, render_status_line

from .tui_model import StatusView, TuiSnapshot
from .tui_render import (
    RenderBlock,
    TuiRenderState,
    overlay_blocks,
    plan_block,
    status_block,
    transcript_blocks,
)

if TYPE_CHECKING:
    from rich.markdown import Markdown

__all__ = [
    "completion_fragments",
    "overlay_line_count",
    "render_blocks",
    "render_snapshot",
    "style_for_rich",
    "to_formatted_text",
]

#: 片段只有二元组：样式字符串与文本。prompt_toolkit 的控件直接接受这种结构。
type Fragment = tuple[str, str]
type FragmentLine = list[Fragment]

#: 代码块与 Diff 用的高亮主题。两者都是深色底，在浅色与深色终端上都保持可读。
CODE_THEME = "monokai"
DIFF_THEME = "ansi_light"

#: 思考卡片折叠时保留的末尾行数。
THINKING_PREVIEW_LINES = 3


@lru_cache(maxsize=1)
def _left_markdown_class() -> type[Markdown]:
    """按需导入 Rich 的 Markdown 渲染器并造出左对齐子类。

    ``rich.markdown`` 会连带导入一整套 Markdown 元素与样式解析，超过 100 毫秒。
    首帧只有输入框与状态栏，第一次回答到达之前用不到它。
    """
    from rich.markdown import Heading, Markdown, MarkdownElement

    class _LeftHeading(Heading):
        """标题一律左对齐：会话记录里居中的一级标题会让整段文字错位。"""

        LEVEL_ALIGN: ClassVar[dict[str, JustifyMethod]] = {
            "h1": "left",
            "h2": "left",
            "h3": "left",
            "h4": "left",
            "h5": "left",
            "h6": "left",
        }

    class _LeftMarkdown(Markdown):
        elements: ClassVar[dict[str, type[MarkdownElement]]] = {
            **Markdown.elements,
            "heading_open": _LeftHeading,
        }

    return _LeftMarkdown


def _left_markdown(text: str) -> RenderableType:
    return _left_markdown_class()(text, code_theme=CODE_THEME, justify="left")


def _rich_theme(theme: Theme) -> RichTheme:
    """把 braid 的调色板映射到 Rich 的 Markdown 样式名。"""
    fg = theme.color("fg")
    muted = theme.color("muted")
    accent = theme.color("accent")
    user = theme.color("user")
    border = theme.color("border")
    return RichTheme(
        {
            "markdown.h1": RichStyle(bold=True, underline=True, color=fg),
            "markdown.h2": RichStyle(bold=True, color=fg),
            "markdown.h3": RichStyle(bold=True, color=fg),
            "markdown.h4": RichStyle(bold=True, color=muted),
            "markdown.h5": RichStyle(bold=True, color=muted),
            "markdown.h6": RichStyle(bold=True, color=muted),
            "markdown.item.bullet": RichStyle(color=accent),
            "markdown.item.number": RichStyle(color=accent),
            "markdown.code": RichStyle(color=accent, bold=True),
            "markdown.code_block": RichStyle(color=fg),
            "markdown.block_quote": RichStyle(color=muted),
            "markdown.link": RichStyle(color=user, underline=True),
            "markdown.link_url": RichStyle(color=muted),
            "markdown.hr": RichStyle(color=border),
            "markdown.table.header": RichStyle(bold=True, color=fg),
            "markdown.table.border": RichStyle(color=border),
            "markdown.emph": RichStyle(italic=True),
            "markdown.strong": RichStyle(bold=True),
        },
        inherit=True,
    )


class _Sink:
    """Console 的丢弃输出端：这里只用 ``render_lines``，不写任何字节。"""

    encoding = "utf-8"

    def write(self, text: str) -> int:
        return len(text)

    def flush(self) -> None:
        return None

    def isatty(self) -> bool:
        return True


@lru_cache(maxsize=16)
def _console(width: int, theme_name: str) -> Console:
    """按宽度与主题复用 Console。渲染只发生在事件循环线程，复用是安全的。"""
    return Console(
        file=cast("IO[str]", _Sink()),
        width=max(1, width),
        force_terminal=True,
        color_system="truecolor",
        theme=_rich_theme(THEMES[theme_name]),
        legacy_windows=False,
        safe_box=False,
        highlight=False,
    )


@lru_cache(maxsize=512)
def _hex(color: Color, foreground: bool) -> str:
    triplet = color.get_truecolor(foreground=foreground)
    return f"#{triplet.red:02x}{triplet.green:02x}{triplet.blue:02x}"


def style_for_rich(style: RichStyle | None) -> str:
    """Rich 的 Style 转成 prompt_toolkit 的 inline 样式字符串。

    两边支持的属性是同一组（bold/dim/italic/underline/blink/reverse/strike），
    颜色统一成 truecolor 十六进制，由 prompt_toolkit 按终端能力降级。
    """
    if style is None:
        return ""
    parts: list[str] = []
    if style.color is not None:
        parts.append(f"fg:{_hex(style.color, True)}")
    if style.bgcolor is not None:
        parts.append(f"bg:{_hex(style.bgcolor, False)}")
    for flag, name in (
        (style.bold, "bold"),
        (style.dim, "dim"),
        (style.italic, "italic"),
        (style.underline, "underline"),
        (style.blink, "blink"),
        (style.reverse, "reverse"),
        (style.strike, "strike"),
    ):
        if flag:
            parts.append(name)
    return " ".join(parts)


def _segments_to_line(segments: list[Segment]) -> FragmentLine:
    """把一行 Segment 合并成片段，并去掉行尾的纯空白填充。

    Rich 会把段落补齐到渲染宽度；终端里看不见，但会进入 golden 与宽度断言。
    带背景色的填充是代码块与面板的一部分，必须保留。
    """
    line: FragmentLine = []
    for segment in segments:
        if not segment.text:
            continue
        style = style_for_rich(segment.style)
        if line and line[-1][0] == style:
            line[-1] = (style, line[-1][1] + segment.text)
            continue
        line.append((style, segment.text))
    while line:
        style, text = line[-1]
        trimmed = text.rstrip()
        if trimmed == text:
            break
        if trimmed:
            line[-1] = (style, trimmed)
            break
        if "bg:" in style:
            break
        line.pop()
    return line


def _render(console: Console, renderable: RenderableType, width: int) -> list[FragmentLine]:
    options = console.options.update(width=max(1, width), height=None)
    segments = console.render_lines(renderable, options, pad=False)
    return [_segments_to_line(line) for line in segments]


def _trim(lines: list[FragmentLine]) -> list[FragmentLine]:
    """去掉块首尾的空行；块之间的间隔由 :func:`render_blocks` 统一插入。"""
    start = 0
    end = len(lines)
    while start < end and not "".join(text for _, text in lines[start]).strip():
        start += 1
    while end > start and not "".join(text for _, text in lines[end - 1]).strip():
        end -= 1
    return lines[start:end]


def _prefix(text: str, prefix: str, style: str, body: str) -> Text:
    """给多行文本加首行前缀，续行用等宽空白对齐。"""
    pad = " " * max(0, wcswidth(prefix))
    result = Text()
    for index, line in enumerate(text.splitlines() or [""]):
        if index:
            result.append("\n")
        result.append(prefix if index == 0 else pad, style=style)
        result.append(line, style=body)
    return result


def _notice_style(level: str, theme: Theme) -> str:
    role = level if level in ("ok", "warn", "err") else "muted"
    return theme.color(role)


def _plan_renderable(block: RenderBlock, width: int, theme: Theme) -> RenderableType:
    text = Text()
    title = "▤ 规划" if block.label == "规划中" else "▤ 计划"
    text.append(title, style=f"bold {theme.color('accent')}")
    if block.label:
        text.append(f" · {block.label}", style=theme.color("muted"))
    if block.total:
        text.append(f" {block.completed}/{block.total}", style=theme.color("muted"))
        text.append(f" · v{block.revision}", style=theme.color("muted"))
    bar_width = min(16, max(6, width // 4))
    if width >= 48 and block.total:
        text.append("  ")
        text.append("█" * round(block.completed / block.total * bar_width), style=theme.color("ok"))
        text.append(
            "░" * (bar_width - round(block.completed / block.total * bar_width)),
            style=theme.color("border"),
        )
    # 实施计划正文在上，执行步骤表在下：正文是"要做什么"，步骤表是"做到哪了"。
    # 批准之后正文仍然保留：执行期间要能回头对照计划，而不是只剩进度。
    if block.document:
        text.append("\n")
        text.append(block.document, style=theme.color("fg"))
    for line in block.lines:
        text.append("\n")
        if line.startswith("[x]"):
            text.append("✓ ", style=theme.color("ok"))
            text.append(line[3:].strip(), style=theme.color("muted"))
        elif line.startswith("[>]"):
            text.append("▸ ", style=theme.color("accent"))
            text.append(line[3:].strip(), style=f"bold {theme.color('fg')}")
        else:
            text.append("· ", style=theme.color("muted"))
            body = line[3:].strip() if line.startswith("[ ]") else line
            text.append(body, style=theme.color("muted"))
    return text


def _fit(text: str, max_width: int) -> str:
    """按显示宽度截断，不切断宽字符。"""
    if max_width <= 0:
        return ""
    if wcswidth(text) <= max_width:
        return text
    out = ""
    for char in text:
        if wcswidth(out + char) > max_width:
            break
        out += char
    return out


@dataclass(slots=True)
class _StatusEntry:
    """状态栏里的一个字段：键名、显示文本、颜色、加粗与占位宽度。"""

    key: str
    text: str
    style: str
    bold: bool = False
    width: int = 0


def _separator_width(previous: _StatusEntry, current: _StatusEntry) -> int:
    """字段之间的分隔：模型与进度条之间只留一个空格，其余用 `` · ``。"""
    if previous.key == "model" and current.key == "context-used":
        return 1
    return 3


def _entries_width(entries: list[_StatusEntry]) -> int:
    """整行宽度：字段宽度之和加上字段之间的分隔符。"""
    if not entries:
        return 0
    width = sum(entry.width for entry in entries)
    width += sum(_separator_width(previous, current) for previous, current in pairwise(entries))
    return width


class _StatusLine:
    """状态栏的一行。

    用 ``Segment`` 直接输出而不套 ``Table``：表格在窄终端会重新分配列宽并折行，
    状态栏必须严格占一行。
    """

    def __init__(
        self,
        theme: Theme,
        *,
        bar_width: int,
        percent: float,
        entries: tuple[_StatusEntry, ...],
    ) -> None:
        self.theme = theme
        self.bar_width = bar_width
        self.percent = percent
        self.entries = entries

    def __rich_console__(self, console: Console, options: ConsoleOptions) -> RenderResult:
        del options
        theme = self.theme
        for index, entry in enumerate(self.entries):
            if index:
                separator = " " if _separator_width(self.entries[index - 1], entry) == 1 else " · "
                yield Segment(separator, RichStyle(color=theme.color("muted")))
            if entry.key == "context-used" and self.bar_width:
                bar = ProgressBar(
                    total=100,
                    completed=self.percent,
                    width=self.bar_width,
                    style=theme.color("border"),
                    complete_style=theme.color("accent"),
                    finished_style=theme.color("accent"),
                )
                for line in console.render_lines(
                    bar,
                    console.options.update(width=self.bar_width, height=1),
                    pad=False,
                ):
                    yield from line
                yield Segment(" ", RichStyle())
            yield Segment(entry.text, RichStyle(color=entry.style, bold=entry.bold))


def _status_renderable(view: StatusView, width: int, theme: Theme) -> RenderableType:
    """单行状态栏：按字段清单拼接，宽度不足时从后往前丢弃字段。"""
    fg = theme.color("fg")
    muted = theme.color("muted")
    values = StatusLineValues(
        model=view.model,
        context_percent=view.context_percent,
        cost=view.cost,
        tool_count=view.tool_count,
        permission=view.permission,
        plan=view.plan,
        background=view.background,
        used_tokens=view.used_tokens,
        context_remaining=view.context_remaining,
        context_window=view.context_window,
        cache_hit=view.cache_hit,
    )
    limit = max(width - 1, 0)
    percent = max(0.0, min(100.0, view.context_percent))
    percent_text = f"{percent:.1f}%"
    bar_width = 8 if width >= 72 else 0
    styles = {
        "cost": muted,
        "tools": muted,
        "permission": muted,
        "plan": theme.color("ok"),
        "background": theme.color("warn"),
        "used-tokens": muted,
        "context-remaining": muted,
        "context-window": muted,
        "cache-hit": muted,
    }
    entries: list[_StatusEntry] = []
    for key in view.fields:
        match key:
            case "model":
                if not view.model:
                    continue
                entries.append(
                    _StatusEntry(
                        key=key,
                        text=view.model,
                        style=fg,
                        bold=True,
                        width=wcswidth(view.model),
                    )
                )
            case "context-used":
                extra = bar_width + 1 if bar_width else 0
                entries.append(
                    _StatusEntry(
                        key=key,
                        text=percent_text,
                        style=theme.color("accent"),
                        width=wcswidth(percent_text) + extra,
                    )
                )
            case _:
                text = render_status_line(values, (key,))
                if not text:
                    continue
                entries.append(
                    _StatusEntry(
                        key=key,
                        text=text,
                        style=styles.get(key, muted),
                        width=wcswidth(text),
                    )
                )
    if not entries:
        return Text("")
    if width < 24:
        first = entries[0]
        style = f"bold {fg}" if first.bold else first.style
        return Text(_fit(first.text, width), style=style)
    while _entries_width(entries) > limit:
        model_index = next(
            (index for index, entry in enumerate(entries) if entry.key == "model"), None
        )
        if len(entries) > 1 and entries[-1].key not in ("model", "context-used"):
            entries.pop()
            continue
        if model_index is not None and entries[model_index].width > 0:
            # 其他字段已经放不下时再压缩模型名，避免一上来就丢掉模型。
            entry = entries[model_index]
            overflow = _entries_width(entries) - limit
            new_width = max(0, entry.width - overflow)
            if new_width == 0:
                entries.pop(model_index)
                continue
            fitted = _fit(entry.text, new_width)
            entries[model_index] = _StatusEntry(
                key=entry.key,
                text=fitted,
                style=entry.style,
                bold=entry.bold,
                width=wcswidth(fitted),
            )
            continue
        if len(entries) > 1:
            entries.pop()
            continue
        entry = entries[0]
        fitted = _fit(entry.text, limit)
        entries[0] = _StatusEntry(
            key=entry.key,
            text=fitted,
            style=entry.style,
            bold=entry.bold,
            width=wcswidth(fitted),
        )
        break
    active_bar = 8 if width >= 72 and any(entry.key == "context-used" for entry in entries) else 0
    return _StatusLine(theme, bar_width=active_bar, percent=percent, entries=tuple(entries))


def _block_renderable(block: RenderBlock, theme: Theme, width: int) -> RenderableType | None:
    fg = theme.color("fg")
    muted = theme.color("muted")
    accent = theme.color("accent")
    border = theme.color("border")
    match block.kind:
        case "banner":
            body = Text()
            for index, line in enumerate(block.lines):
                if index:
                    body.append("\n")
                body.append(line, style=f"bold {fg}" if index == 0 else muted)
            return Panel(
                body,
                title=" braid ",
                title_align="left",
                border_style=border,
                padding=(0, 1),
            )
        case "user":
            return _prefix(block.text, "❯ ", theme.color("user"), theme.color("user"))
        case "thinking":
            lines = block.text.splitlines() or [""]
            expanded = block.state == "expanded"
            shown = lines if expanded else lines[-THINKING_PREVIEW_LINES:]
            body = Text()
            for index, line in enumerate(shown):
                if index:
                    body.append("\n")
                body.append(line, style=f"italic {muted}")
            if expanded or len(lines) > THINKING_PREVIEW_LINES:
                body.append("\n")
                hint = "Ctrl+T 收起" if expanded else f"Ctrl+T 展开全文（{len(lines)} 行）"
                body.append(hint, style=muted)
            return Panel(
                body,
                title=" ✻ 思考 ",
                title_align="left",
                border_style=border,
                padding=(0, 1),
            )
        case "tool":
            # 调用行始终用 ● 标记；运行中的 spinner 与错误颜色表达状态，
            # 不换掉标记字符，避免同一行在生命周期里跳动。
            style = theme.color("err") if block.state == "error" else accent
            marker = "⠋" if block.state == "running" else "●"
            text = _prefix(block.label or block.text, f"{marker} ", style, style)
            if block.duration_ms is not None:
                text.append(f" · {block.duration_ms}ms", style=muted)
            if block.detail:
                text.append("\n  ", style=muted)
                text.append(block.detail, style=muted)
            return text
        case "result":
            style = theme.color("err") if block.level == "err" else muted
            return _prefix(block.text, "  ⎿ ", style, style)
        case "answer":
            if block.state == "streaming":
                return Text(block.text, style=fg)
            if not block.text.strip():
                return None
            return _left_markdown(block.text)
        case "notice":
            style = _notice_style(block.level, theme)
            return _prefix(block.text, "· ", style, style)
        case "plain":
            return Text(block.text, style=fg)
        case "diff":
            header = Text()
            header.append("⎿ ", style=muted)
            header.append(block.detail or "本次会话的文件改动", style=muted)
            code = Syntax(
                block.text,
                "diff",
                theme=DIFF_THEME,
                line_numbers=False,
                word_wrap=True,
                padding=0,
                indent_guides=False,
            )
            return Group(header, code)
        case "plan":
            return _plan_renderable(block, width, theme)
        case "status":
            view = block.view
            if view is None:
                return Text(block.text, style=muted)
            return _status_renderable(view, width, theme)
        case "activity":
            body = Text()
            body.append(block.state or "⠋", style=f"bold {accent}")
            body.append(" ")
            body.append(block.label, style=fg)
            if block.text:
                body.append(f" · {block.text}", style=muted)
            if block.detail:
                body.append(f" · {block.detail}", style=muted)
            return body
        case "completion" | "rewind":
            body = Text()
            body.append(block.label, style=f"bold {accent}")
            body.append(f"  {block.detail}", style=muted)
            for index, line in enumerate(block.lines):
                body.append("\n")
                selected = index == block.selected
                body.append("▸ " if selected else "  ", style=accent)
                body.append(line, style=f"bold {fg}" if selected else fg)
            return body
        case "select":
            body = Text()
            body.append(block.label, style=f"bold {accent}")
            body.append(f"  {block.detail}", style=muted)
            for index, option in enumerate(block.lines):
                body.append("\n")
                selected = index == block.selected
                body.append("▸ " if selected else "  ", style=accent)
                body.append("● " if option == block.current else "○ ", style=theme.color("ok"))
                body.append(option, style=f"bold {fg}" if selected else fg)
            return body
        case "prompt":
            body = Text()
            if block.note:
                body.append(block.note, style=muted)
                if block.lines:
                    body.append("\n")
            for index, line in enumerate(block.lines):
                if index:
                    body.append("\n")
                body.append(line, style=fg)
            for index, option in enumerate(block.options):
                body.append("\n")
                if index == 0 and block.lines:
                    body.append("\n")
                selected = index == block.selected
                checked = index in block.checked
                body.append("▸ " if selected else "  ", style=accent)
                if block.multiple:
                    body.append(
                        "[x] " if checked else "[ ] ",
                        style=theme.color("ok") if checked else muted,
                    )
                body.append(option, style=f"bold {fg}" if selected else fg)
            if block.detail:
                body.append("\n\n")
                body.append(block.detail, style=muted)
            return Panel(
                body,
                title=f" {block.label} ",
                title_align="left",
                border_style=accent,
                padding=(0, 1),
            )
        case "mcp":
            body = Text()
            if block.text:
                body.append(block.text, style=theme.color("ok"))
                body.append("\n")
            for index, line in enumerate(block.lines):
                if index:
                    body.append("\n")
                selected = index == block.selected
                body.append("▸ " if selected else "  ", style=accent)
                body.append(line, style=f"bold {fg}" if selected else fg)
            if block.detail:
                body.append("\n\n")
                body.append(block.detail, style=muted)
            return Panel(
                body,
                title=f" {block.label} ",
                title_align="left",
                border_style=accent,
                padding=(0, 1),
            )
    return None


@lru_cache(maxsize=2048)
def _block_lines(
    block: RenderBlock, width: int, theme_name: str, color: bool
) -> tuple[tuple[Fragment, ...], ...]:
    """单个块的渲染结果。块的字段全部可哈希，因此可以直接做缓存键。"""
    theme = THEMES[theme_name]
    renderable = _block_renderable(block, theme, width)
    if renderable is None:
        return ()
    lines = _trim(_render(_console(width, theme_name), renderable, width))
    if not color:
        lines = [[("", text) for _, text in line] for line in lines]
    return tuple(tuple(line) for line in lines)


def render_blocks(
    blocks: tuple[RenderBlock, ...], *, width: int, theme: Theme, color: bool
) -> list[FragmentLine]:
    """按顺序渲染内容块，块之间插入一个空行。"""
    lines: list[FragmentLine] = []
    for block in blocks:
        chunk = _block_lines(block, max(1, width), theme.name, color)
        if not chunk:
            continue
        if lines:
            lines.append([])
        lines.extend([list(line) for line in chunk])
    return lines or [[]]


def render_snapshot(
    snapshot: TuiSnapshot, state: TuiRenderState, *, width: int, theme: Theme
) -> list[FragmentLine]:
    """把一份完整快照渲染成行：会话记录、计划、状态栏、浮层。

    这是 golden 断言与调试快照的唯一入口，四个区之间用空行分隔。
    """
    blocks = list(transcript_blocks(snapshot, banner=state.banner))
    if snapshot.streaming_answer and blocks and blocks[-1].kind == "answer":
        blocks[-1] = RenderBlock(kind="answer", text=blocks[-1].text, state="streaming")
    plan = plan_block(snapshot)
    if plan is not None:
        blocks.append(plan)
    blocks.append(status_block(snapshot))
    blocks.extend(overlay_blocks(state))
    return render_blocks(tuple(blocks), width=width, theme=theme, color=state.color)


def overlay_line_count(state: TuiRenderState, *, width: int, theme: Theme) -> int:
    """浮层的实际行数。布局高度用它，避免截断或留白。"""
    blocks = overlay_blocks(state)
    if not blocks:
        return 0
    return len(render_blocks(blocks, width=max(1, width), theme=theme, color=state.color))


def completion_fragments(state: TuiRenderState, theme: Theme = LIGHT_THEME) -> list[Fragment]:
    """浮层的纯文本片段，供不需要布局的断言与调试出口使用。"""
    lines = render_blocks(overlay_blocks(state), width=80, theme=theme, color=state.color)
    fragments: list[Fragment] = []
    for index, line in enumerate(lines):
        if index:
            fragments.append(("", "\n"))
        fragments.extend(line)
    return fragments


def to_formatted_text(
    snapshot: TuiSnapshot,
    state: TuiRenderState,
    *,
    width: int = 80,
    theme: Theme = LIGHT_THEME,
) -> FormattedText:
    lines = render_snapshot(snapshot, state, width=width, theme=theme)
    fragments: list[Fragment] = []
    for index, line in enumerate(lines):
        if index:
            fragments.append(("", "\n"))
        fragments.extend(line)
    return FormattedText(fragments)
