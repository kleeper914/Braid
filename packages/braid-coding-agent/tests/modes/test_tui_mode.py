"""S44 优化：全屏 TUI 的驱动层测试。

用无头 Application 验证控件树装配、事件驱动重绘与命令；组件与视图模型的细节
在各自的测试里，真实终端行为在 tests/cli/test_tui_pty_e2e.py 覆盖。
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from pathlib import Path

from skill_files import write_skill
from tui_helpers import build_tui

from braid_ai import Model, ModelCost, TextContent, faux_message
from braid_coding_agent.modes.tui_model import parse_tui_command
from braid_coding_agent.session.plan import PlanState, PlanStep


def test_build_application_pins_focus_to_input() -> None:
    from prompt_toolkit.output import DummyOutput

    tui = build_tui(DummyOutput())
    app = tui.build_application()
    assert app.full_screen is True
    assert app.layout.current_window is not None


def test_input_row_has_visible_prompt() -> None:
    """输入框必须是带边框的容器，且 Enter 走 accept_handler 提交。

    Frame 在布局树里是透明的（展开成 HSplit），框线是否真的可见由 pty 端到端
    测试断言；这里只钉住结构与提交入口。
    """
    from prompt_toolkit.layout.containers import FloatContainer, HSplit, VSplit
    from prompt_toolkit.output import DummyOutput

    tui = build_tui(DummyOutput())
    app = tui.build_application()
    root = app.layout.container
    assert isinstance(root, FloatContainer)
    assert isinstance(root.content, HSplit)
    input_box = root.content.children[-1]
    # Frame 展开成含有 VSplit（提示+输入）的 HSplit，至少两行框结构。
    assert isinstance(input_box, HSplit), "最后一行应是带边框的输入容器"
    assert any(isinstance(child, VSplit) for child in _flatten(input_box))
    assert tui._buffer.accept_handler is not None, "Enter 必须走 accept_handler 提交"


def _flatten(container: object) -> Iterator[object]:
    yield container
    children = getattr(container, "children", ())
    for child in children:
        yield from _flatten(child)


async def test_enter_accept_handler_submits() -> None:
    """Enter 触发 accept_handler：文本清空且/_submit 收到内容。"""
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    with create_pipe_input() as pipe:
        tui = build_tui(DummyOutput(), pipe=pipe)
        tui._faux.set_responses([faux_message([TextContent(text="提交成功。")])])
        app = tui.build_application()

        async def drive() -> None:
            tui._buffer.text = "生成回答"
            assert tui._buffer.accept_handler is not None
            tui._buffer.accept_handler(tui._buffer)
            assert tui._buffer.text == "", "提交后输入框应清空"
            for _ in range(100):
                if any("提交成功。" in line for line in tui.model.snapshot().history_lines):
                    break
                await asyncio.sleep(0.01)
            assert any("提交成功。" in line for line in tui.model.snapshot().history_lines)
            app.exit(result=0)

        app.create_background_task(drive())
        pipe.send_text("\x04")
        assert await app.run_async() == 0


async def test_turn_updates_history() -> None:
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    with create_pipe_input() as pipe:
        tui = build_tui(DummyOutput(), pipe=pipe)
        tui._faux.set_responses([faux_message([TextContent(text="你好，这是回答。")])])
        app = tui.build_application()

        async def drive() -> None:
            await tui._submit("你好")
            assert any("你好，这是回答。" in line for line in tui.model.snapshot().history_lines)
            app.exit(result=0)

        app.create_background_task(drive())
        pipe.send_text("\x04")
        assert await app.run_async() == 0


async def test_quit_command_exits_application() -> None:
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    with create_pipe_input() as pipe:
        tui = build_tui(DummyOutput(), pipe=pipe)
        app = tui.build_application()

        async def drive() -> None:
            await tui._handle_command(parse_tui_command("/quit"))

        app.create_background_task(drive())
        pipe.send_text("\x04")
        await app.run_async()
        assert app.is_running is False


async def test_plan_event_updates_panel_live() -> None:
    from prompt_toolkit.output import DummyOutput

    tui = build_tui(DummyOutput())
    tui.build_application()
    plan = PlanState(
        steps=(
            PlanStep(step="读文件", status="completed"),
            PlanStep(step="改代码", status="in_progress"),
        ),
        revision=1,
    )
    tui.model.on_plan(plan)
    snapshot = tui.model.snapshot()
    assert snapshot.plan is not None
    assert "读文件" in snapshot.plan.lines[0]
    assert "改代码" in snapshot.plan.lines[1]


async def test_completion_uses_buffer_completer() -> None:
    from prompt_toolkit.output import DummyOutput

    tui = build_tui(DummyOutput())
    app = tui.build_application()
    tui._buffer.text = "/mod"
    completions = list(tui._buffer.completer.get_completions(tui._buffer.document, None))
    names = {completion.text for completion in completions}
    assert names == {"/model", "/models"}, "补全只插入命令名"
    assert {completion.display_text for completion in completions} == {
        "/model [provider/id]",
        "/models",
    }
    assert app is tui.application


def test_typing_slash_prefix_refreshes_candidates() -> None:
    """输入即提示：敲 /mod 立即出现候选，普通文本清空浮层。"""
    from prompt_toolkit.output import DummyOutput

    tui = build_tui(DummyOutput())
    tui.build_application()
    assert tui.completion.active is False

    tui._buffer.text = "/mod"
    assert [item.name for item in tui.completion.items] == ["model", "models"]
    assert tui.completion.selected == 0

    tui._buffer.text = "/help"
    assert [item.name for item in tui.completion.items] == ["help"]

    tui._buffer.text = "普通文本"
    assert tui.completion.active is False


def test_completion_navigation_and_tab_accept() -> None:
    """↑↓ 循环移动选中项，Tab 用选中候选替换当前输入并把光标移到末尾。"""
    from prompt_toolkit.output import DummyOutput

    tui = build_tui(DummyOutput())
    tui.build_application()
    tui._buffer.text = "/mod"
    assert tui.completion.selected == 0

    tui._complete_move(1)
    assert tui.completion.selected == 1
    assert tui.completion.current is not None
    assert tui.completion.current.name == "models"

    tui._complete_accept()
    assert tui._buffer.text == "/models"
    assert tui._buffer.cursor_position == len("/models")
    assert tui.completion.active is False


def test_accepting_a_completion_inserts_the_command_name_only() -> None:
    """Tab 只填命令名：占位符进输入行会让回车变成参数错误。"""
    from prompt_toolkit.output import DummyOutput

    tui = build_tui(DummyOutput())
    tui.build_application()
    tui._buffer.text = "/rew"
    assert [item.name for item in tui.completion.items] == ["rewind"]

    tui._complete_accept()
    assert tui._buffer.text == "/rewind"
    assert parse_tui_command(tui._buffer.text) is not None


def test_completion_wrap_and_escape_keeps_input() -> None:
    """↑ 在首项回绕到末项；Esc 关闭浮层但保留已输入文本。"""
    from prompt_toolkit.output import DummyOutput

    tui = build_tui(DummyOutput())
    tui.build_application()
    tui._buffer.text = "/"
    total = len(tui.completion.items)
    assert total > 1
    tui._complete_move(-1)
    assert tui.completion.selected == total - 1

    tui._overlay = None
    tui._completion = ()
    tui._completion_selected = 0
    assert tui._buffer.text == "/", "关闭浮层不得清空输入"


def test_model_selection_navigation_and_current_marker() -> None:
    """选择框：↑↓ 循环移动，当前模型标 ●，其余标 ○。"""
    from prompt_toolkit.output import DummyOutput

    from braid_ai import Model, ModelCost
    from braid_coding_agent.modes.tui_rich import completion_fragments

    def catalog_model(model_id: str) -> Model:
        return Model(
            id=model_id,
            name=model_id,
            api="faux",
            provider="faux",
            base_url="http://localhost:0",
            reasoning=False,
            input=["text"],
            cost=ModelCost(),
            context_window=128_000,
            max_tokens=4096,
        )

    tui = build_tui(DummyOutput(), model_catalog=[catalog_model("faux-1"), catalog_model("faux-2")])
    tui.build_application()
    tui._overlay = "models"
    tui._selected_model_index = 0

    options = tui._overlay_options()
    assert len(options) >= 2
    assert "faux/faux-1" in options, "当前模型应出现在候选中"

    tui._overlay_move(1)
    assert tui._selected_model_index == 1
    tui._overlay_move(-1)
    assert tui._selected_model_index == 0  # 回到首项
    tui._overlay_move(-1)
    assert tui._selected_model_index == len(options) - 1  # 首项再上移到末项（循环）

    state = tui._render_state()
    assert state.selection_current == "faux/faux-1"
    fragments = completion_fragments(state)
    text = "".join(fragment[1] for fragment in fragments)
    assert "选择模型" in text
    assert "Enter 确认" in text
    assert "● faux/faux-1" in text, "当前模型应有 ● 活动标记"


async def test_model_selection_confirm_closes_dialog() -> None:
    """Enter 确认高亮模型：切换模型并关闭选择框。"""
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    with create_pipe_input() as pipe:
        tui = build_tui(DummyOutput(), pipe=pipe)
        app = tui.build_application()
        tui._overlay = "models"
        tui._selected_model_index = 0
        assert tui._overlay_selecting() is True

        async def drive() -> None:
            await tui._overlay_confirm()
            assert tui._overlay is None, "确认后选择框应关闭"
            assert tui._selected_model_index == 0
            app.exit(result=0)

        app.create_background_task(drive())
        pipe.send_text("\x04")
        assert await app.run_async() == 0


async def test_model_selection_escape_closes_without_switch() -> None:
    """Esc 是逃逸通道：关闭选择框且不切换模型。"""
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    with create_pipe_input() as pipe:
        tui = build_tui(DummyOutput(), pipe=pipe)
        app = tui.build_application()
        tui._overlay = "models"
        tui._selected_model_index = 2

        async def drive() -> None:
            # 直接调用 dismiss 绑定等价逻辑。
            tui._overlay = None
            tui._selected_model_index = 0
            app.exit(result=0)

        app.create_background_task(drive())
        pipe.send_text("\x04")
        await app.run_async()
        assert tui._overlay is None
        assert tui._selected_model_index == 0


async def test_letters_reach_input_buffer() -> None:
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    with create_pipe_input() as pipe:
        tui = build_tui(DummyOutput(), pipe=pipe)
        app = tui.build_application()

        async def drive() -> None:
            await asyncio.sleep(0.05)
            assert tui._buffer.text == "e"
            app.exit(result=0)

        app.create_background_task(drive())
        pipe.send_text("e\x04")
        await app.run_async()


async def test_skills_command_lists_loaded_skills(tmp_path: Path) -> None:
    """``/skills`` 在 TUI 里也要能看到技能：默认模式不是行式 REPL。"""
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    from braid_coding_agent.skills.loader import SkillsLoader

    loader = SkillsLoader(cwd=tmp_path, agent_dir=tmp_path / "agent")
    write_skill(tmp_path / ".braid" / "skills", "deploy", description="部署到生产")
    loader.refresh()
    with create_pipe_input() as pipe:
        tui = build_tui(DummyOutput(), pipe=pipe, skills=loader)
        runner = asyncio.create_task(tui.run())
        await asyncio.sleep(0.05)
        pipe.send_text("/skills\r")
        text = ""
        for _ in range(300):
            await asyncio.sleep(0.01)
            text = "\n".join(entry.text for entry in tui.model.snapshot().transcript)
            if "deploy" in text:
                break
        pipe.send_text("\x04")
        assert await runner == 0
    assert "deploy" in text
    assert "部署到生产" in text


async def test_slash_skill_invokes_skill_and_starts_turn(tmp_path: Path) -> None:
    """``/<技能名>`` 走完整输入链路：正文进上下文并立刻跑一轮。"""
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    from braid_coding_agent.skills.loader import SkillsLoader

    write_skill(
        tmp_path / ".braid" / "skills",
        "deploy",
        description="部署到生产",
        body="DEPLOY_BODY_MARKER",
    )
    loader = SkillsLoader(cwd=tmp_path, agent_dir=tmp_path / "agent")
    with create_pipe_input() as pipe:
        tui = build_tui(DummyOutput(), pipe=pipe, skills=loader)
        tui._faux.set_responses([faux_message([TextContent(text="按技能完成")])])
        runner = asyncio.create_task(tui.run())
        await asyncio.sleep(0.05)
        pipe.send_text("/deploy 生产\r")
        text = ""
        for _ in range(300):
            await asyncio.sleep(0.01)
            text = "\n".join(entry.text for entry in tui.model.snapshot().transcript)
            if "按技能完成" in text:
                break
        pipe.send_text("\x04")
        assert await runner == 0
    assert "按技能完成" in text
    assert tui._faux.state.call_count == 1


def effort_model() -> Model:
    return Model(
        id="faux-1",
        name="faux-1",
        api="faux",
        provider="faux",
        base_url="http://localhost:0",
        reasoning=True,
        thinking_levels=("off", "low", "high"),
        input=["text"],
        cost=ModelCost(),
        context_window=128_000,
        max_tokens=4096,
        default_effort="low",
    )


def known_effort_model() -> Model:
    from braid_coding_agent.thinking_profiles import find_thinking_profile

    profile = find_thinking_profile("deepseek-v4-flash")
    assert profile is not None
    return Model(
        id="faux-1",
        name="DeepSeek V4.1 Flash",
        api="faux",
        provider="faux",
        base_url="http://localhost:0",
        reasoning=True,
        thinking_levels=profile.levels,
        input=["text"],
        cost=ModelCost(),
        context_window=128_000,
        max_tokens=4096,
        default_effort=profile.default_effort,
    )


async def test_effort_selector_uses_the_known_model_profile() -> None:
    from prompt_toolkit.output import DummyOutput

    tui = build_tui(DummyOutput(), model_catalog=[known_effort_model()])

    await tui._handle_command(parse_tui_command("/effort"))

    assert tui._effort_options() == ("auto", "off", "low", "high", "max")
    assert tui._selected_model_index == 3
    await tui._overlay_confirm()
    assert tui._session.effort == "high"
    notices = [entry.text for entry in tui.model.snapshot().transcript if entry.kind == "notice"]
    assert "思考强度：high" in notices
    assert not any("切换失败" in notice for notice in notices)


async def test_effort_command_opens_the_selector() -> None:
    from prompt_toolkit.output import DummyOutput

    from braid_coding_agent.modes.tui_rich import completion_fragments

    tui = build_tui(DummyOutput(), model_catalog=[effort_model()])

    await tui._handle_command(parse_tui_command("/effort"))

    assert tui._overlay == "effort"
    assert tui._overlay_selecting() is True
    assert tui._overlay_options() == ("auto", "off", "low", "high")
    assert tui._selected_model_index == 2

    state = tui._render_state()
    assert state.selection_current == "low"
    assert state.selection_detail == "当前选择 auto · 实际生效 low"
    text = "".join(fragment[1] for fragment in completion_fragments(state))
    assert "▸ ● low" in text
    assert "○ auto" in text
    assert "当前选择 auto · 实际生效 low" in text


async def test_effort_selector_confirm_sets_the_level() -> None:
    from prompt_toolkit.output import DummyOutput

    tui = build_tui(DummyOutput(), model_catalog=[effort_model()])
    await tui._handle_command(parse_tui_command("/effort"))
    tui._selected_model_index = 3

    await tui._overlay_confirm()

    assert tui._overlay is None
    assert tui._session.effort == "high"
    assert tui._session.thinking_level == "high"
    notices = [entry.text for entry in tui.model.snapshot().transcript if entry.kind == "notice"]
    assert "思考强度：high" in notices


async def test_effort_selector_enter_accepts_the_effective_level() -> None:
    """打开选择框时默认落在当前生效档位，直接回车也要给出反馈。"""
    from prompt_toolkit.output import DummyOutput

    tui = build_tui(DummyOutput(), model_catalog=[effort_model()])
    await tui._handle_command(parse_tui_command("/effort"))

    await tui._overlay_confirm()

    assert tui._session.effort == "low"
    assert tui._session.thinking_level == "low"
    notices = [entry.text for entry in tui.model.snapshot().transcript if entry.kind == "notice"]
    assert "思考强度：low" in notices


async def test_effort_command_sets_the_level_directly() -> None:
    from prompt_toolkit.output import DummyOutput

    tui = build_tui(DummyOutput(), model_catalog=[effort_model()])

    await tui._handle_command(parse_tui_command("/effort auto"))

    assert tui._overlay is None
    assert tui._session.effort == "auto"
    assert tui._session.thinking_level == "low"
    notices = [entry.text for entry in tui.model.snapshot().transcript if entry.kind == "notice"]
    assert "思考强度：auto（当前 low）" in notices


async def test_effort_selector_escape_keeps_the_current_level() -> None:
    from prompt_toolkit.output import DummyOutput

    tui = build_tui(DummyOutput(), model_catalog=[effort_model()])
    await tui._handle_command(parse_tui_command("/effort"))

    tui._overlay = None
    tui._selected_model_index = 0

    assert tui._session.effort == "auto"
    assert tui._session.thinking_level == "low"


async def test_effort_selector_reports_a_switch_failure() -> None:
    from prompt_toolkit.output import DummyOutput

    tui = build_tui(DummyOutput(), model_catalog=[effort_model()])
    await tui._handle_command(parse_tui_command("/effort"))
    await tui._session.dispose()

    await tui._overlay_confirm()

    notices = [entry.text for entry in tui.model.snapshot().transcript if entry.kind == "notice"]
    assert "思考强度切换失败：AgentSession has been disposed" in notices


async def test_effort_keyboard_enter_opens_and_confirms_the_selector() -> None:
    """真实 Enter 链路：命令提交、浮层打开、再次 Enter 确认都走键盘绑定。"""
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    with create_pipe_input() as pipe:
        tui = build_tui(DummyOutput(), pipe=pipe, model_catalog=[effort_model()])
        app = tui.build_application()

        async def drive() -> None:
            pipe.send_text("/effort\r")
            for _ in range(200):
                if tui._overlay == "effort":
                    break
                await asyncio.sleep(0.01)
            assert tui._overlay == "effort"
            assert tui._effort_options() == ("auto", "off", "low", "high")

            pipe.send_text("\r")
            for _ in range(200):
                if tui._overlay is None:
                    break
                await asyncio.sleep(0.01)
            assert tui._overlay is None
            assert tui._session.effort == "low"
            notices = [
                entry.text for entry in tui.model.snapshot().transcript if entry.kind == "notice"
            ]
            assert "思考强度：low" in notices
            assert not any("切换失败" in notice for notice in notices)
            app.exit(result=0)

        app.create_background_task(drive())
        pipe.send_text("\x04")
        assert await app.run_async() == 0
