"""TUI 的表现计划层：把只读快照翻成与终端无关的内容块。

这一层不导入 Rich，也不导入 prompt_toolkit：它只决定"显示哪些内容、每块属于
什么语义"。Rich 的具体渲染在 :mod:`tui_rich`，按键与布局在 :mod:`tui`。换成
Web 前端时，这一层可以原样复用。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from .tui_model import CompletionItem, StatusView, TuiSnapshot

if TYPE_CHECKING:
    from braid_coding_agent.mcp.tui_panel import McpPanelView
    from braid_coding_agent.permissions.panel import PermissionRulesView

__all__ = [
    "ActivityView",
    "BlockKind",
    "PromptView",
    "RenderBlock",
    "TuiRenderState",
    "activity_block",
    "format_elapsed",
    "overlay_blocks",
    "plan_block",
    "status_block",
    "transcript_blocks",
]

type BlockKind = Literal[
    "banner",
    "user",
    "thinking",
    "tool",
    "result",
    "answer",
    "notice",
    "plain",
    "diff",
    "plan",
    "status",
    "activity",
    "completion",
    "select",
    "rewind",
    "prompt",
    "mcp",
]


@dataclass(slots=True, frozen=True)
class RenderBlock:
    """一块待渲染的内容。

    每个 ``kind`` 只使用其中一部分字段，含义由渲染层解释：

    - ``lines``：多行内容（会话记录段落、计划步骤、横幅、候选、选项）
    - ``selected``：高亮项下标；``checked``：多选项下标；``multiple``：是否多选
    - ``completed`` / ``total``：进度；``revision``：计划版本
    - ``state``：工具状态；``duration_ms``：工具耗时
    - ``view``：结构化状态栏

    所有字段可哈希，渲染层可以把它当作缓存键。
    """

    kind: BlockKind
    text: str = ""
    label: str = ""
    detail: str = ""
    note: str = ""
    level: str = "muted"
    state: str = ""
    duration_ms: int | None = None
    lines: tuple[str, ...] = ()
    options: tuple[str, ...] = ()
    selected: int = 0
    checked: tuple[int, ...] = ()
    multiple: bool = False
    completed: int = 0
    total: int = 0
    revision: int = 0
    current: str = ""
    view: StatusView | None = None
    #: 计划面板的实施计划正文（Markdown 原文）与它的版本号。``lines`` 是执行步骤表。
    document: str = ""
    document_revision: int = 0


@dataclass(slots=True, frozen=True)
class PromptView:
    """浮层里的审批或提问。

    ``options`` 是可见选项的标签，``selected`` 是高亮项，``checked`` 是多选已选
    项。``hint`` 写明可用按键。
    """

    kind: Literal["approval", "question"]
    title: str
    lines: tuple[str, ...]
    options: tuple[str, ...] = ()
    selected: int = 0
    checked: tuple[int, ...] = ()
    multiple: bool = False
    hint: str = ""
    note: str = ""


@dataclass(slots=True, frozen=True)
class ActivityView:
    """执行中的活动标识：spinner 帧、阶段文案与已用时间。"""

    frame: str
    label: str
    elapsed_seconds: float
    hint: str = "Ctrl+C 中断"


def format_elapsed(seconds: float) -> str:
    """紧凑耗时：47s / 4m 07s / 1h 02m。"""
    total = max(0, int(seconds))
    if total < 60:
        return f"{total}s"
    minutes, secs = divmod(total, 60)
    if minutes < 60:
        return f"{minutes}m {secs:02d}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes:02d}m"


@dataclass(slots=True, frozen=True)
class TuiRenderState:
    """快照以外的界面状态：浮层、补全过程与终端颜色能力。"""

    color: bool = False
    overlay: str | None = None
    completion: tuple[CompletionItem, ...] = ()
    completion_selected: int = 0
    #: 浮层最多显示的候选行数；选中项用居中窗口保证始终可见。
    completion_capacity: int = 6
    model_options: tuple[str, ...] = ()
    #: 思考强度浮层的候选：``auto`` 加当前模型支持的档位。
    effort_options: tuple[str, ...] = ()
    #: 权限模式浮层的候选：模式名加一行说明。
    permission_mode_options: tuple[str, ...] = ()
    session_options: tuple[str, ...] = ()
    #: 回退清单的候选行与窗口容量。选中项居中，超过容量时只显示附近几条。
    rewind_options: tuple[str, ...] = ()
    rewind_capacity: int = 8
    #: 选择浮层（模型 / 会话）的高亮项与当前值。
    selection_selected: int = 0
    selection_current: str = ""
    #: 选择浮层的附加说明，例如思考强度的实际生效档位。
    selection_detail: str = ""
    notice: str = ""
    #: 审批 / 提问浮层；非空时优先于补全与选择框显示。
    prompt: PromptView | None = None
    #: MCP 管理面板的当前一帧；``overlay == "mcp"`` 时使用。
    mcp: McpPanelView | None = None
    #: 权限规则面板的当前一帧；``overlay == "rules"`` 时使用。
    rules: PermissionRulesView | None = None
    #: 启动横幅（版本、模型、快捷键），只在会话开始时的记录顶部出现。
    banner: tuple[str, ...] = ()
    #: 正在执行任务的标识；空闲时为 ``None``，对应的一行不占高度。
    activity: ActivityView | None = None


def transcript_blocks(
    snapshot: TuiSnapshot, *, banner: tuple[str, ...] = ()
) -> tuple[RenderBlock, ...]:
    """可滚动会话记录的内容块，按时间顺序。

    工具条目按 ``call_id`` 关联到工具卡，展开状态与耗时才能显示在同一行；
    找不到卡片的条目（例如历史会话回放）按纯文本渲染。思考条目带展开状态，
    ``Ctrl+T`` 只作用于最近的一条，历史思考保持折叠。
    """
    blocks: list[RenderBlock] = []
    if banner:
        blocks.append(RenderBlock(kind="banner", lines=banner))
    cards = {card.call_id: card for card in snapshot.tool_cards}
    last_thinking = -1
    for index, entry in enumerate(snapshot.transcript):
        if entry.kind == "thinking":
            last_thinking = index
    for index, entry in enumerate(snapshot.transcript):
        if entry.kind == "thinking":
            expanded = snapshot.thinking_expanded and index == last_thinking
            blocks.append(
                RenderBlock(
                    kind="thinking",
                    text=entry.text,
                    state="expanded" if expanded else "collapsed",
                )
            )
            continue
        if entry.kind == "tool" and entry.detail in cards:
            card = cards[entry.detail]
            blocks.append(
                RenderBlock(
                    kind="tool",
                    text=entry.text,
                    label=card.label,
                    state=card.status,
                    duration_ms=card.duration_ms,
                    detail=card.detail,
                )
            )
            continue
        blocks.append(
            RenderBlock(
                kind=entry.kind,
                text=entry.text,
                # 只有 diff 的 detail 是给人看的摘要；工具与结果的 detail 是
                # call_id，属于关联键，不能当正文渲染。
                detail=entry.detail if entry.kind == "diff" else "",
                level=entry.level,
            )
        )
    return tuple(blocks)


def plan_block(snapshot: TuiSnapshot) -> RenderBlock | None:
    plan = snapshot.plan
    if plan is None:
        return None
    return RenderBlock(
        kind="plan",
        lines=plan.lines,
        completed=plan.completed,
        total=plan.total,
        revision=plan.revision,
        label=plan.mode,
        document="\n".join(plan.document),
        document_revision=plan.document_revision,
    )


def status_block(snapshot: TuiSnapshot) -> RenderBlock:
    view = snapshot.status_view
    return RenderBlock(kind="status", text=snapshot.status, view=view)


def activity_block(view: ActivityView) -> RenderBlock:
    """执行中的那一行：spinner、阶段、耗时与中断提示。"""
    return RenderBlock(
        kind="activity",
        state=view.frame,
        label=view.label,
        text=format_elapsed(view.elapsed_seconds),
        detail=view.hint,
    )


def overlay_blocks(state: TuiRenderState) -> tuple[RenderBlock, ...]:
    """浮层内容：审批 / 提问优先，其次是 MCP 面板、模型、会话、回退与补全。"""
    if state.prompt is not None:
        prompt = state.prompt
        return (
            RenderBlock(
                kind="prompt",
                label=prompt.title,
                lines=prompt.lines,
                detail=prompt.hint,
                options=prompt.options,
                selected=prompt.selected,
                checked=prompt.checked,
                multiple=prompt.multiple,
                note=prompt.note,
            ),
        )
    if state.overlay == "mcp" and state.mcp is not None:
        panel = state.mcp
        return (
            RenderBlock(
                kind="mcp",
                label=panel.title,
                lines=panel.lines,
                selected=panel.selected,
                detail=panel.hint,
                text=panel.message,
            ),
        )
    if state.overlay == "rules" and state.rules is not None:
        panel = state.rules
        return (
            RenderBlock(
                kind="mcp",
                label=panel.title,
                lines=panel.lines,
                selected=panel.selected,
                detail=panel.hint,
                text=panel.message,
            ),
        )
    if state.overlay == "models":
        return (
            RenderBlock(
                kind="select",
                label="选择模型",
                detail="↑↓ 选择 · Enter 确认 · Esc 取消",
                lines=state.model_options,
                selected=state.selection_selected,
                current=state.selection_current,
            ),
        )
    if state.overlay == "effort":
        detail = "↑↓ 选择 · Enter 确认 · Esc 取消"
        if state.selection_detail:
            detail = f"{state.selection_detail} · {detail}"
        return (
            RenderBlock(
                kind="select",
                label="选择思考强度",
                detail=detail,
                lines=state.effort_options,
                selected=state.selection_selected,
                current=state.selection_current,
            ),
        )
    if state.overlay == "permission-mode":
        detail = "↑↓ 选择 · Enter 确认 · Esc 取消"
        if state.selection_detail:
            detail = f"{state.selection_detail} · {detail}"
        return (
            RenderBlock(
                kind="select",
                label="选择权限模式",
                detail=detail,
                lines=state.permission_mode_options,
                selected=state.selection_selected,
                current=state.selection_current,
            ),
        )
    if state.overlay == "sessions":
        return (
            RenderBlock(
                kind="select",
                label="选择会话",
                detail="↑↓ 选择 · Enter 确认 · Esc 取消",
                lines=state.session_options,
                selected=state.selection_selected,
                current=state.selection_current,
            ),
        )
    if state.overlay == "rewind":
        capacity = max(1, state.rewind_capacity)
        total = len(state.rewind_options)
        start = state.selection_selected - capacity // 2
        start = max(0, min(start, max(0, total - capacity)))
        window = state.rewind_options[start : start + capacity]
        return (
            RenderBlock(
                kind="rewind",
                label="回退到哪一轮提问",
                detail=f"↑↓ 选择 · Enter 确认 · Esc 取消 · 共 {total} 轮",
                lines=window,
                selected=state.selection_selected - start,
            ),
        )
    if state.completion:
        capacity = max(1, state.completion_capacity)
        total = len(state.completion)
        start = state.completion_selected - capacity // 2
        start = max(0, min(start, max(0, total - capacity)))
        window = state.completion[start : start + capacity]
        return (
            RenderBlock(
                kind="completion",
                label="命令补全",
                detail="Tab 接受 · ↑↓ 选择 · Esc 关闭",
                lines=tuple(f"{item.usage} — {item.summary}" for item in window),
                selected=state.completion_selected - start,
            ),
        )
    if state.notice:
        return (RenderBlock(kind="notice", text=state.notice),)
    return ()
