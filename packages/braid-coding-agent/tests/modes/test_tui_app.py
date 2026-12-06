"""S44 优化：prompt_toolkit 全屏 TUI 的无头驱动测试。

用 create_pipe_input + DummyOutput 跑真实 Application 的事件循环，
断言回合期间按键仍可读、Ctrl+C 中断与长历史滚动。不用 mock 或假按键对象。
"""

from __future__ import annotations

import asyncio
import time

from tui_helpers import build_tui

from braid_ai import TextContent, faux_message
from braid_coding_agent.modes.tui_model import parse_tui_command
from braid_coding_agent.permissions.engine import (
    PermissionEngine,
    PermissionPrompt,
    PermissionRequest,
    PermissionSettings,
)
from braid_coding_agent.sandbox.backend import SandboxUnavailableError


async def test_application_builds_with_headless_io() -> None:
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    with create_pipe_input() as pipe:
        tui = build_tui(DummyOutput(), pipe=pipe)
        app = tui.build_application()
        assert app.full_screen is True
        assert tui.application is app


async def test_turn_task_runs_in_background_while_keys_stay_readable() -> None:
    """prompt() 在后台任务里，Application 事件循环仍可读键。"""
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    with create_pipe_input() as pipe:
        tui = build_tui(DummyOutput(), pipe=pipe)
        tui._faux.set_responses([faux_message([TextContent(text="后台回合回答。")])])
        app = tui.build_application()

        async def submit_and_check() -> None:
            await asyncio.sleep(0)
            task = app.create_background_task(tui._submit("生成一段回答"))
            for _ in range(100):
                if task.done():
                    break
                await asyncio.sleep(0.01)
            assert task.done(), "后台回合应当完成"
            assert any("后台回合回答" in line for line in tui.model.snapshot().history_lines)
            app.exit(result=0)

        app.create_background_task(submit_and_check())
        pipe.send_text("\x04")  # Ctrl+D 退出
        code = await asyncio.wait_for(app.run_async(), timeout=5)
        assert code == 0


async def test_long_history_scroll_keeps_tail_and_reaches_top() -> None:
    """记录区真的能滚：PageUp 上移十行，PageDown 回到底部继续跟随。"""
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    with create_pipe_input() as pipe:
        tui = build_tui(DummyOutput(), pipe=pipe)
        for index in range(60):
            tui.model.on_notice(f"第 {index} 行通知，用来撑满记录区")
        app = tui.build_application()

        async def drive() -> None:
            await asyncio.sleep(0.2)
            window = tui._history_window
            assert window is not None
            info = window.render_info
            assert info is not None
            tail = info.vertical_scroll
            assert tail > 0, "内容超过一屏时应停在末尾"

            pipe.send_text("\x1b[5~")  # PageUp
            await asyncio.sleep(0.2)
            info = window.render_info
            assert info is not None
            assert info.vertical_scroll == max(0, tail - 10), "PageUp 应上移十行"

            pipe.send_text("\x1b[5~")
            await asyncio.sleep(0.2)
            info = window.render_info
            assert info is not None
            assert info.vertical_scroll == max(0, tail - 20), "连续 PageUp 应继续上移"

            pipe.send_text("\x1b[6~")  # PageDown
            await asyncio.sleep(0.2)
            info = window.render_info
            assert info is not None
            assert info.vertical_scroll > max(0, tail - 20), "PageDown 应下移"

            tui._scroll_by(10)
            await asyncio.sleep(0.2)
            assert tui._scroll_top is None, "回到末尾后应恢复跟随"
            app.exit(result=0)

        app.create_background_task(drive())
        assert await app.run_async() == 0


def _long_prompt() -> PermissionPrompt:
    request = PermissionRequest(
        tool_name="write",
        tool_call_id="call_long",
        args={"content": "x" * 4000, "path": "/virtual/workspace/long.py"},
        cwd="/virtual/workspace",
        paths=("/virtual/workspace/long.py",),
        command=None,
        external=False,
        fingerprint="fp-long",
    )
    return PermissionPrompt(
        request=request,
        reason="写入长文件",
        rule="write.default",
        mode="default",
    )


def _visible_text(window: object) -> str:
    from prompt_toolkit.layout import Window

    assert isinstance(window, Window)
    info = window.render_info
    assert info is not None
    content = info.ui_content
    start = info.vertical_scroll
    end = min(start + info.window_height, content.line_count)
    return "\n".join(
        "".join(text for _, text in content.get_line(index)) for index in range(start, end)
    )


async def test_long_approval_card_scrolls_with_page_keys() -> None:
    """审批卡片超过终端高度时，PageUp/PageDown 滚动卡片，选项仍可选择。"""
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    with create_pipe_input() as pipe:
        tui = build_tui(DummyOutput(), pipe=pipe)
        app = tui.build_application()

        async def drive() -> None:
            await asyncio.sleep(0.2)
            task = asyncio.create_task(tui.request_approval(_long_prompt(), None))
            await asyncio.sleep(0.2)
            assert tui._approval is not None
            window = tui._overlay_window
            assert window is not None
            info = window.render_info
            assert info is not None
            assert info.window_height == 35, "卡片高度应封顶在终端行数减五行"
            assert tui._prompt_scroll == 0
            top = _visible_text(window)
            assert "工作：" in top
            assert "PageUp/PageDown" in top

            pipe.send_text("\x1b[6~")  # PageDown
            await asyncio.sleep(0.2)
            assert tui._prompt_scroll == 10
            assert _visible_text(window) != top, "PageDown 后应显示后面的正文"

            tui._prompt_scroll_by(1000)
            await asyncio.sleep(0.2)
            bottom = _visible_text(window)
            assert "允许一次" in bottom
            assert "拒绝" in bottom
            bottom_scroll = tui._prompt_scroll

            pipe.send_text("\x1b[B")  # Down
            await asyncio.sleep(0.1)
            assert tui._approval.selected == 1

            pipe.send_text("\x1b[5~")  # PageUp
            await asyncio.sleep(0.2)
            assert tui._prompt_scroll == max(0, bottom_scroll - 10)

            tui._resolve_approval("y")
            await task
            app.exit(result=0)

        app.create_background_task(drive())
        assert await asyncio.wait_for(app.run_async(), timeout=10) == 0


async def test_tool_thinking_answer_share_one_scrollable_transcript() -> None:
    """工具、思考、回答都在同一个可滚动的 transcript 窗口里。"""
    from prompt_toolkit.output import DummyOutput

    tui = build_tui(DummyOutput())
    tui.build_application()
    model = tui.model
    model.on_user("读文件")
    model.on_thinking("分析意图")
    model.on_tool_start("c1", "read", {"path": "notes.txt"})
    model.on_tool_end("c1", duration_ms=12, size="64B")
    model.on_text("文件是空的")
    model.on_text_end()

    snap = model.snapshot()
    assert [e.kind for e in snap.transcript] == ["user", "thinking", "tool", "result", "answer"]


async def test_ctrl_c_aborts_running_turn_without_leaving_app() -> None:
    """生成中按 Ctrl+C 只取消当前回合，界面继续接受输入。"""
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    with create_pipe_input() as pipe:
        tui = build_tui(DummyOutput(), pipe=pipe, chunk_delay_ms=50)
        tui._faux.set_responses([faux_message([TextContent(text="很长的回答" * 80)])])
        app = tui.build_application()

        async def drive() -> None:
            app.create_background_task(tui._submit("开始生成"))
            for _ in range(100):
                if tui._turn_task is not None:
                    break
                await asyncio.sleep(0.01)
            assert tui._turn_task is not None, "回合应已开始"
            pipe.send_text("\x03")
            for _ in range(100):
                if tui._turn_task is None:
                    break
                await asyncio.sleep(0.01)
            assert tui._turn_task is None, "Ctrl+C 应取消回合并释放任务引用"
            assert app.is_running is True, "取消回合不应退出界面"
            app.exit(result=0)

        app.create_background_task(drive())
        assert await asyncio.wait_for(app.run_async(), timeout=10) == 0


def test_activity_label_tracks_most_specific_phase() -> None:
    from prompt_toolkit.output import DummyOutput

    tui = build_tui(DummyOutput())
    tui.build_application()
    assert tui._activity_label() == "准备工作区"

    tui.model.on_thinking("分析需求")
    assert tui._activity_label() == "思考中"

    tui.model.on_tool_start("c1", "bash", {"command": "pytest"})
    assert tui._activity_label() == "执行 bash"

    tui.model.on_tool_end("c1", duration_ms=12, size="1KB")
    tui.model.on_thinking_end()
    tui.model.on_text("开始回答")
    assert tui._activity_label() == "生成回答"


async def test_activity_line_appears_during_turn_and_clears_after() -> None:
    """回合进行中状态行可见，回合结束整行收起。"""
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    with create_pipe_input() as pipe:
        tui = build_tui(DummyOutput(), pipe=pipe, chunk_delay_ms=25)
        tui._faux.set_responses([faux_message([TextContent(text="回答内容" * 40)])])
        app = tui.build_application()

        async def drive() -> None:
            app.create_background_task(tui._submit("开始"))
            for _ in range(200):
                if tui._activity_visible():
                    break
                await asyncio.sleep(0.01)
            assert tui._activity_visible() is True
            view = tui._activity_view()
            assert view is not None
            assert view.frame in "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
            assert view.label in {"准备工作区", "思考中", "生成回答"}
            assert view.hint == "Ctrl+C 中断"

            for _ in range(300):
                if tui._turn_task is None:
                    break
                await asyncio.sleep(0.01)
            assert tui._activity_visible() is False
            assert tui._activity_view() is None
            app.exit(result=0)

        app.create_background_task(drive())
        assert await asyncio.wait_for(app.run_async(), timeout=15) == 0


async def test_activity_ticker_advances_spinner_and_elapsed() -> None:
    """节拍任务在回合中推进 spinner 帧，回合外不重绘。"""
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    with create_pipe_input() as pipe:
        tui = build_tui(DummyOutput(), pipe=pipe)
        app = tui.build_application()
        first_frame = tui._activity_view()
        assert first_frame is None

        async def drive() -> None:
            app.create_background_task(tui._tick_activity())
            tui._turn_task = asyncio.current_task()
            tui._turn_started_at = time.monotonic()
            start_index = tui._spinner_index
            await asyncio.sleep(0.35)
            assert tui._spinner_index != start_index, "spinner 应按节拍推进"
            view = tui._activity_view()
            assert view is not None
            assert view.elapsed_seconds > 0
            tui._turn_task = None
            await asyncio.sleep(0.15)
            assert tui._activity_view() is None
            app.exit(result=0)

        app.create_background_task(drive())
        assert await asyncio.wait_for(app.run_async(), timeout=10) == 0


async def test_permission_mode_command_opens_a_selection_overlay() -> None:
    from prompt_toolkit.output import DummyOutput

    engine = PermissionEngine(
        settings=PermissionSettings(mode="default"),
        cwd="/virtual/workspace",
    )
    tui = build_tui(DummyOutput(), permission_engine=engine)

    await tui._handle_command(parse_tui_command("/permission-mode"))

    state = tui._render_state()
    assert tui._overlay == "permission-mode"
    assert tui._selected_model_index == 0
    assert state.permission_mode_options[0].startswith("default")
    assert state.selection_current.startswith("default")
    assert "无额外限制" in state.selection_detail

    tui._overlay_move(1)
    await tui._overlay_confirm()

    assert engine.settings.mode == "auto"
    assert tui._overlay is None
    notices = [entry.text for entry in tui.model.snapshot().transcript]
    assert any("权限模式已切换：default → auto" in text for text in notices)


async def test_permission_mode_selection_keeps_the_mode_when_the_sandbox_refuses() -> None:
    from prompt_toolkit.output import DummyOutput

    engine = PermissionEngine(
        settings=PermissionSettings(mode="default"),
        cwd="/virtual/workspace",
    )

    def refuse(mode: str, restriction: str) -> None:
        del mode, restriction
        raise SandboxUnavailableError(
            backend="seatbelt",
            reason="沙箱后端不可用",
            hint="安装并授权 seatbelt",
        )

    engine.bind_mode_listener(refuse)
    tui = build_tui(DummyOutput(), permission_engine=engine)
    await tui._handle_command(parse_tui_command("/permission-mode"))
    tui._overlay_move(1)

    await tui._overlay_confirm()

    assert engine.settings.mode == "default"
    notices = [entry.text for entry in tui.model.snapshot().transcript]
    assert any("无法切换模式" in text for text in notices)
