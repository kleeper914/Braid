"""全屏 TUI 模式：把会话接到一个固定底栏的全屏终端界面。

布局用 :class:`braid_tui.Screen`：历史滚动区在上，活动卡片（思考 + 工具）与
状态栏在中，输入框恒定在最后一行。事件订阅把 :class:`TuiModel` 的快照重画到
这块屏幕上：思考过程只在小卡里滚动展示末尾几行，每个工具一张独立卡片，计划
面板随 ``PlanUpdateEvent`` 实时刷新。

这一层只做"输入 → 会话动作 → 重画"的编排，不实现第二套回合判断：是否再来一轮
由 :class:`~braid_coding_agent.session.agent_session.AgentSession` 决定，行式 REPL
与全屏 TUI 共用同一个会话装配闭包。

输入源抽象成 :class:`KeySource`（``read_key()``），测试注入脚本键序列，真实终端
用 :class:`TerminalKeys` 在 raw mode 下读键并识别方向键/折叠键。SIGWINCH 触发
一次按新尺寸的重排；Ctrl+C 在 run 中取消当前回合、空闲时退出。
"""

from __future__ import annotations

import asyncio
import os
import signal
import termios
import threading
import tty
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol, TextIO

from braid_ai import Models
from braid_ai.utils.clock import Clock, SystemClock
from braid_coding_agent.render.theme import LIGHT_THEME, Theme
from braid_coding_agent.session.agent_session import AgentSession, SessionEvent
from braid_coding_agent.session.manager import SessionManager
from braid_tui import (
    Card,
    Component,
    Container,
    FixedHeight,
    Input,
    Renderer,
    Screen,
    StatusBar,
    Terminal,
    Text,
)

from .lifecycle import TerminationHandler, shutdown_session
from .tui_model import (
    CompletionItem,
    TuiCommand,
    TuiKeyMap,
    TuiModel,
    TuiSnapshot,
    command_completions,
    parse_tui_command,
)

__all__ = ["KeySource", "TerminalKeys", "Tui", "TuiOptions"]

APP_NAME = "braid"


# ------------------------------------------------------------------ 输入源


class KeySource(Protocol):
    """一次读一个键；EOF 用 ``None`` 表示。"""

    async def read_key(self) -> str | None: ...

    def close(self) -> None: ...


class TerminalKeys(KeySource):
    """真实终端的原始键流：raw mode 读字节，UTF-8 解码，方向键转转义序列。"""

    def __init__(self, stream: TextIO) -> None:
        self._stream = stream
        self._fd = stream.fileno()
        self._saved: Any = None  # termios.tcgetattr 返回不透明属性列表
        self._queue: asyncio.Queue[str | None] = asyncio.Queue()
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._closed = False

    def start(self) -> None:
        """进入 raw mode 并启动守护读线程。

        事件循环只能从 ``start`` 所在的循环线程取；读线程里调
        ``asyncio.get_running_loop()`` 会抛 "no running event loop"。
        """
        self._loop = asyncio.get_running_loop()
        self._saved = termios.tcgetattr(self._fd)
        tty.setraw(self._fd)
        self._thread = threading.Thread(target=self._pump, name="braid-tui-keys", daemon=True)
        self._thread.start()

    def _pump(self) -> None:
        loop = self._loop
        assert loop is not None  # _pump 只在 start() 之后启动
        try:
            while not self._closed:
                raw = os.read(self._fd, 32)
                if not raw:
                    loop.call_soon_threadsafe(self._queue.put_nowait, None)
                    return
                for key in _decode_keys(raw):
                    loop.call_soon_threadsafe(self._queue.put_nowait, key)
        except OSError:
            loop.call_soon_threadsafe(self._queue.put_nowait, None)

    async def read_key(self) -> str | None:
        return await self._queue.get()

    def close(self) -> None:
        self._closed = True
        if self._saved is not None:
            termios.tcsetattr(self._fd, termios.TCSADRAIN, self._saved)
            self._saved = None

    def push_resize(self) -> None:
        """SIGWINCH 回调：塞一个特殊键，主循环据此重排。"""
        self._queue.put_nowait(_RESIZE_KEY)


_RESIZE_KEY = "\x1b[tui:resize"


def _decode_keys(raw: bytes) -> list[str]:
    """把原始字节切成键：UTF-8 多字节按字符聚合，CSI 序列整段返回。"""
    text = raw.decode("utf-8", errors="replace")
    keys: list[str] = []
    i = 0
    while i < len(text):
        ch = text[i]
        if ch == "\x1b" and i + 1 < len(text) and text[i + 1] == "[":
            end = i + 2
            while end < len(text) and not ("\x40" <= text[end] <= "\x7e"):
                end += 1
            keys.append(text[i : end + 1])
            i = end + 1
        else:
            keys.append(ch)
            i += 1
    return keys


# ------------------------------------------------------------------ 选项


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


# ------------------------------------------------------------------ 主类


class Tui:
    """一次全屏交互会话的输入循环。

    :param session: 初始会话，只通过公开动作使用。
    :param build_session: 换会话（``/clear``、``/resume``）时的装配回调。
    :param models: 模型目录，``/models`` 用它列清单。
    :param keys: 键输入源。脚本测试注入 :class:`ScriptedKeys` 形状的对象；真实入口
        传 :class:`TerminalKeys`。
    :param terminal: 终端抽象。测试注入 :class:`~braid_tui.FakeTerminal`。
    :param options: 主题、颜色、快捷键与活动区高度。
    """

    def __init__(
        self,
        *,
        session: AgentSession,
        build_session: Callable[[SessionManager], AgentSession],
        models: Models,
        keys: KeySource,
        terminal: Terminal | None = None,
        options: TuiOptions | None = None,
        clock: Clock | None = None,
    ) -> None:
        self._session = session
        self._build_session = build_session
        self._models = models
        self._keys = keys
        self._terminal: Terminal = terminal if terminal is not None else _stdout_terminal()
        self._options = options if options is not None else TuiOptions()
        self._clock: Clock = clock if clock is not None else SystemClock()
        self._renderer = Renderer(self._terminal)
        self._model = TuiModel(
            model=session.model,
            theme=self._options.theme,
            color=self._options.color,
            permission_mode=self._permission_mode(),
        )
        self._input = Input(prompt="braid> ", placeholder="输入消息或 /help", focused=True)
        self._input.on_submit = lambda value: None  # run 循环自行处理提交
        self._history_text = Text("", padding_x=0, padding_y=0)
        self._history_view = _ScrollAdapter(self._history_text)
        self._activity_cards: list[Card] = []
        self._activity_area = FixedHeight(Container([]), height=self._options.activity_height)
        self._status = StatusBar("")
        self._screen = Screen(
            history=self._history_view,
            activity=self._activity_area,
            status=self._status,
            input=self._input,
            input_height=1,
        )
        self._unsubscribe: Callable[[], None] | None = None
        self._exit_requested = False
        self._running = False
        self._run_task: asyncio.Task[None] | None = None
        self._ticker: asyncio.Task[None] | None = None
        self._termination = TerminationHandler()
        self._selected_model_index = 0
        self._overlay: str | None = None  # "models" | "sessions"
        self._completion: tuple[CompletionItem, ...] = ()
        self._completion_selected = 0
        self._faux = getattr(self._session.agent, "_faux", None)  # 测试注入用

    # ------------------------------------------------------------ 只读状态

    @property
    def session(self) -> AgentSession:
        return self._session

    @property
    def renderer(self) -> Renderer:
        return self._renderer

    @property
    def model(self) -> TuiModel:
        return self._model

    @property
    def screen(self) -> Screen:
        return self._screen

    @property
    def input(self) -> Input:
        return self._input

    @property
    def completion(self) -> CompletionView:
        return CompletionView(
            items=self._completion,
            selected=self._completion_selected,
        )

    # ---------------------------------------------------------------- 主循环

    async def run(self, initial: str | None = None) -> int:
        """跑到 EOF / ``/quit`` / 空闲 Ctrl+C。正常退出返回 0。"""
        self._unsubscribe = self._session.subscribe(self._on_event)
        self._refresh_status()
        if isinstance(self._keys, TerminalKeys):
            self._keys.start()
        self._install_signals()
        try:
            self.render_frame(force=True)
            if initial:
                await self._turn(initial)
            while not self._exit_requested:
                key = await self._keys.read_key()
                if key is None:
                    break
                await self._handle_key(key)
        finally:
            self._keys.close()
            self._remove_signals()
            await self._stop_ticker()
            await self._cancel_run()
            await shutdown_session(self._session, unsubscribe=self._unsubscribe, flush=self._flush)
            self._unsubscribe = None
        return 0

    def _flush(self) -> None:
        write = getattr(self._terminal, "write", None)
        del write

    # ---------------------------------------------------------------- 渲染

    def render_frame(self, *, force: bool = False) -> str:
        """把模型快照画成一帧，返回渲染器写出的字节串。"""
        self._terminal_rows_cols()
        snapshot = self._model.snapshot()
        self._sync_history(snapshot)
        self._sync_activity(snapshot)
        self._status.set_text(snapshot.status)
        if self._overlay == "models":
            self._screen.set_overlay(self._models_overlay(snapshot))
        elif self._overlay == "sessions":
            self._screen.set_overlay(self._sessions_overlay())
        elif self._completion:
            self._screen.set_overlay(self._completion_overlay())
        else:
            self._screen.set_overlay(None)
        return self._renderer.render(self._screen, force=force)

    def _terminal_rows_cols(self) -> None:
        self._screen.layout(rows=self._terminal.rows)

    def _sync_history(self, snapshot: TuiSnapshot) -> None:
        text = "\n".join(snapshot.history_lines)
        self._history_text.set_text(text)

    def _sync_activity(self, snapshot: TuiSnapshot) -> None:
        cards: list[Card] = []
        if snapshot.plan is not None:
            plan_lines = [
                f"计划 v{snapshot.plan.revision} · {snapshot.plan.completed}/{snapshot.plan.total}",
                *snapshot.plan.lines,
            ]
            cards.append(
                Card(
                    "任务计划",
                    lines=list(plan_lines),
                    collapsed=False,
                    max_lines=len(plan_lines),
                )
            )
        if snapshot.thinking is not None:
            cards.append(
                Card(
                    snapshot.thinking.title,
                    lines=list(snapshot.thinking.lines),
                    collapsed=False,
                    max_lines=snapshot.thinking_max_lines,
                )
            )
        for tool in snapshot.tool_cards:
            lines = [tool.detail] if tool.detail else []
            cards.append(
                Card(
                    f"{tool.marker} {tool.label}",
                    lines=lines,
                    collapsed=not tool.expanded,
                    max_lines=3,
                )
            )
        self._activity_cards = cards
        self._activity_area = FixedHeight(
            Container(list(cards)), height=self._options.activity_height
        )
        # Screen 持有旧 area，替换它。
        self._screen.set_activity(self._activity_area)

    # ---------------------------------------------------------------- 事件

    def _on_event(self, event: SessionEvent) -> None:
        self._model.handle_event(event)
        self._refresh_status()
        if not self._running:
            self.render_frame()

    def _refresh_status(self) -> None:
        status = self._session.context_status()
        background = 0
        runtime = getattr(self._session, "subagents", None)
        if runtime is not None:
            registry = getattr(runtime, "registry", None)
            if registry is not None:
                background = len(registry.running_background())
        self._model.on_context(
            percent=status.percent,
            cost=status.totals.cost_total,
            tool_count=status.tool_count,
            background=background,
        )

    def _permission_mode(self) -> str:
        engine = self._session.permission_engine
        if engine is None:
            return "off"
        return str(getattr(engine.settings, "mode", "off"))

    # ---------------------------------------------------------------- 键处理

    async def _handle_key(self, key: str) -> None:
        km = self._options.keymap
        if key == _RESIZE_KEY:
            self.render_frame(force=True)
            return
        if key == km.cancel:
            if self._running:
                await self._session.abort()
            else:
                self._exit_requested = True
            return
        if key == km.exit:
            self._exit_requested = True
            return
        if self._overlay is not None:
            await self._handle_overlay_key(key)
            return
        # 补全弹窗优先接收导航键：↑↓ 移动选中项，Tab 接受，Esc 关闭。
        if self._completion:
            if key in (km.scroll_up, km.scroll_down):
                delta = -1 if key == km.scroll_up else 1
                self._completion_selected = (self._completion_selected + delta) % len(
                    self._completion
                )
                self.render_frame()
                return
            if key == km.accept_completion:
                chosen = self._completion[self._completion_selected]
                # 命令 token 是输入开头的 "/名字"；删掉已敲的命令名、插入选中项，
                # 光标随插入文本移到末尾（prompt_toolkit start_position 语义）。
                typed = self._input.value
                token = typed[1:] if typed.startswith("/") else typed
                self._input.replace_before_cursor(len(token), chosen.name)
                self._set_completion(())
                self.render_frame()
                return
            if key == km.focus_input:
                self._set_completion(())
                self.render_frame()
                return
        if key == km.scroll_up:
            self._history_view.scroll_by(-1)
            self.render_frame()
            return
        if key == km.scroll_down:
            self._history_view.scroll_by(1)
            self.render_frame()
            return
        if key == km.expand_tool:
            cards = self._model.snapshot().tool_cards
            if cards:
                self._model.toggle_tool(cards[0].call_id)
                self.render_frame()
            return
        if key == km.submit:
            value = self._input.value
            self._input.clear()
            self._set_completion(())
            if value.strip():
                await self._submit(value)
            else:
                self.render_frame()
            return
        self._input.handle_input(key)
        self._set_completion(command_completions(self._input.value))
        self.render_frame()

    def _set_completion(self, items: tuple[CompletionItem, ...]) -> None:
        """更新候选项并把选中项钳制在合法范围。"""
        self._completion = items
        if not items:
            self._completion_selected = 0
        elif self._completion_selected >= len(items):
            self._completion_selected = len(items) - 1

    async def _submit(self, value: str) -> None:
        text = value.strip()
        if text.startswith("/"):
            await self._handle_command(parse_tui_command(text))
            return
        self._model.on_user(text)
        await self._turn(text)

    async def _turn(self, text: str) -> None:
        self._running = True
        self._ticker = asyncio.create_task(self._tick())
        try:
            await self._session.prompt(text)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # 交互界面把失败变成一行提示，不吐 traceback
            self._model.on_notice(str(exc) or type(exc).__name__, role="err")
        finally:
            await self._stop_ticker()
            self._running = False
            self.render_frame()

    async def _tick(self) -> None:
        try:
            while True:
                await asyncio.sleep(0.12)
                if not self._exit_requested:
                    self.render_frame()
        except asyncio.CancelledError:
            return

    async def _stop_ticker(self) -> None:
        if self._ticker is not None:
            self._ticker.cancel()
            await asyncio.gather(self._ticker, return_exceptions=True)
            self._ticker = None

    async def _cancel_run(self) -> None:
        if self._run_task is not None:
            self._run_task.cancel()
            await asyncio.gather(self._run_task, return_exceptions=True)
            self._run_task = None

    # ---------------------------------------------------------------- 命令

    async def _handle_command(self, command: TuiCommand | None) -> None:
        if command is None:
            self._model.on_notice("无法解析命令")
            self.render_frame()
            return
        name = command.name
        if name == "quit":
            self._exit_requested = True
            self.render_frame()
            return
        if name == "help":
            self._model.on_notice(
                "命令：/models /sessions /diff /model /plan /status /clear /quit"
                " · 输入 / 出补全，↑↓ 选、Tab 接受、Esc 关"
            )
        elif name in ("models", "model"):
            if name == "model" and command.args:
                await self._switch_model(command.args)
            else:
                self._overlay = "models"
                self._selected_model_index = 0
        elif name == "sessions":
            self._overlay = "sessions"
            self._selected_model_index = 0
        elif name == "diff":
            self._model.on_notice("/diff 在 TUI 中显示最近改动的摘要（完整差异用 --simple）")
        elif name == "plan":
            plan = self._session.plan
            if plan is None or plan.state.is_empty:
                self._model.on_notice("还没有计划")
            else:
                self._model.on_plan(plan.state)
        elif name in ("status", "context"):
            self._refresh_status()
        elif name == "clear":
            self._model.on_clear_history()
        elif name == "resume":
            self._model.on_notice("/resume 请在 --simple 模式下使用")
        elif name == "compact":
            self._model.on_notice("压缩请在 --simple 模式下使用")
        else:
            self._model.on_notice(f"未知命令：/{name}")
        self.render_frame()

    async def _switch_model(self, spec: str) -> None:
        provider, _, model_id = spec.partition("/")
        if not model_id:
            model_id, provider = provider, self._session.model.provider
        try:
            await self._session.set_model(provider, model_id)
            self._model.on_model_changed(self._session.model)
        except (ValueError, KeyError) as exc:
            self._model.on_notice(str(exc), role="err")

    # ---------------------------------------------------------------- 浮层

    def _model_options(self) -> list[str]:
        options = [f"{m.provider}/{m.id}" for m in self._models.list_models()]
        return options or [f"{self._session.model.provider}/{self._session.model.id}"]

    def _session_options(self) -> list[str]:
        session_dir = self._session.session.get_session_dir()
        if not session_dir or not os.path.isdir(session_dir):
            return ["（当前会话）"]
        try:
            names: list[str] = os.listdir(session_dir)
        except OSError:
            return ["（当前会话）"]
        files = sorted((name for name in names if name.endswith(".jsonl")), reverse=True)
        return files[:8] or ["（当前会话）"]

    def _models_overlay(self, snapshot: TuiSnapshot) -> Component:
        options = self._model_options()
        self._selected_model_index = max(0, min(self._selected_model_index, len(options) - 1))
        lines: list[str] = []
        current = f"{self._session.model.provider}/{self._session.model.id}"
        for i, option in enumerate(options):
            marker = "●" if option == current else "○"
            cursor = "▸" if i == self._selected_model_index else " "
            lines.append(f"{cursor} {marker} {option}")
        card = Card("选择模型", lines=lines, collapsed=False, max_lines=4)
        return FixedHeight(card, height=self._options.activity_height)

    def _completion_overlay(self) -> Component:
        """命令补全浮层：占用活动区，↑↓ 选择、Tab 接受、Esc 关闭。

        候选多于活动区高度时只显示选中项附近的一窗，保证高亮始终可见。
        """
        capacity = max(1, self._options.activity_height - 2)  # 扣掉卡片上下边框
        start = self._completion_selected - capacity // 2
        start = max(0, min(start, max(0, len(self._completion) - capacity)))
        window = self._completion[start : start + capacity]
        lines: list[str] = []
        for offset, item in enumerate(window):
            index = start + offset
            marker = "▸" if index == self._completion_selected else " "
            hint = f"{item.usage:<22}{item.summary}"
            lines.append(f"{marker} {hint}")
        card = Card(
            "命令补全 · ↑↓ 选择 · Tab 接受 · Esc 关闭",
            lines=lines,
            collapsed=False,
            max_lines=capacity,
        )
        return FixedHeight(card, height=self._options.activity_height)

    def _sessions_overlay(self) -> Component:
        options = self._session_options()
        lines: list[str] = []
        for i, option in enumerate(options):
            cursor = "▸" if i == self._selected_model_index else " "
            lines.append(f"{cursor} {option}")
        card = Card("会话列表", lines=lines, collapsed=False, max_lines=4)
        return FixedHeight(card, height=self._options.activity_height)

    async def _handle_overlay_key(self, key: str) -> None:
        km = self._options.keymap
        options = self._model_options() if self._overlay == "models" else self._session_options()
        if key == km.scroll_up:
            self._selected_model_index = max(0, self._selected_model_index - 1)
        elif key == km.scroll_down:
            self._selected_model_index = min(len(options) - 1, self._selected_model_index + 1)
        elif key == km.focus_input or key == "\x1b":
            self._overlay = None
        elif key == km.submit:
            if self._overlay == "models" and options:
                await self._switch_model(options[self._selected_model_index])
            self._overlay = None
        self.render_frame()

    # ---------------------------------------------------------------- 信号

    def _install_signals(self) -> None:
        self._termination.install()
        try:
            loop = asyncio.get_running_loop()
            loop.add_signal_handler(signal.SIGWINCH, self._on_resize)
        except (NotImplementedError, RuntimeError, ValueError):
            pass

    def _remove_signals(self) -> None:
        self._termination.close()
        try:
            loop = asyncio.get_running_loop()
            loop.remove_signal_handler(signal.SIGWINCH)
        except (NotImplementedError, RuntimeError, ValueError):
            pass

    def _on_resize(self) -> None:
        if isinstance(self._keys, TerminalKeys):
            self._keys.push_resize()

    # ---------------------------------------------------------------- 内部


class _ScrollAdapter(Component):
    """把 Text 包成"可滚动 + 定高视口"的组件。"""

    def __init__(self, text: Text) -> None:
        self._text = text
        self._scroll_top = 0
        self._viewport = 10

    def update_layout(self, *, viewport_height: int) -> None:
        self._viewport = max(1, viewport_height)
        self._clamp()

    def scroll_by(self, lines: int) -> int:
        content = len(self._text.render(80))
        max_top = max(0, content - self._viewport)
        old = self._scroll_top
        self._scroll_top = max(0, min(max_top, old + lines))
        return self._scroll_top - old

    def _clamp(self) -> None:
        content = len(self._text.render(80))
        self._scroll_top = max(0, min(max(0, content - self._viewport), self._scroll_top))

    def render(self, width: int) -> list[str]:
        lines = self._text.render(width)
        self._clamp()
        visible = lines[self._scroll_top : self._scroll_top + self._viewport]
        return visible

    def invalidate(self) -> None:
        self._text.invalidate()


class _StdoutTerminal:
    """StdoutTerminal 的本地别名，避免顶层 import 造成循环。"""

    def __init__(self) -> None:
        from braid_tui import StdoutTerminal

        self._impl = StdoutTerminal()

    def write(self, data: str) -> None:
        self._impl.write(data)

    @property
    def columns(self) -> int:
        return self._impl.columns

    @property
    def rows(self) -> int:
        return self._impl.rows


def _stdout_terminal() -> Terminal:
    return _StdoutTerminal()
