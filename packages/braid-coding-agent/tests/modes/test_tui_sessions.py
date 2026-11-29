"""TUI 的会话体验：``/sessions`` 的清单与切换，``/rewind`` 的选择框、范围提问与记录区重画。

无头驱动：命令处理器直接 await，提问浮层用 ``_resolve_question`` 作答。真实终端里的
按键路径由 ``tests/cli/test_tui_pty_e2e.py`` 覆盖，这里只验状态迁移与提示文本。
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from pathlib import Path

from prompt_toolkit.output import DummyOutput

from braid_agent import Agent
from braid_ai import (
    EnvAuthResolver,
    FakeClock,
    FauxProvider,
    Model,
    ModelCost,
    Models,
    faux_message,
)
from braid_ai.types import (
    AssistantMessage,
    TextContent,
    ThinkingContent,
    ToolCall,
    ToolResultMessage,
    Usage,
    UserMessage,
)
from braid_coding_agent.messages import convert_to_llm
from braid_coding_agent.modes.tui import Tui, TuiOptions
from braid_coding_agent.render.theme import LIGHT_THEME
from braid_coding_agent.session import AgentSession, PromptBuilder, SessionManager

T0 = 1_760_000_000_000


def catalog_model(model_id: str = "faux-1") -> Model:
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


def seed_session(root: Path, session_dir: Path, now_ms: int, name: str, question: str) -> Path:
    """造一份别的会话，返回文件路径。"""
    manager = SessionManager.create(
        str(root), str(session_dir), clock=FakeClock(now=now_ms), session_id=name
    )
    manager.append_message(UserMessage(timestamp=now_ms, content=question))
    manager.append_message(
        AssistantMessage(
            timestamp=now_ms + 1,
            content=[TextContent(text="旧回答")],
            api="faux",
            provider="faux",
            model="faux-1",
            usage=Usage(input=1, output=1, total_tokens=2),
            stop_reason="stop",
        )
    )
    path = manager.get_session_file()
    assert path is not None
    manager.release_lock()
    return Path(path)


def seed_session_with_tools(
    root: Path, session_dir: Path, now_ms: int, name: str, question: str
) -> Path:
    """造一份带工具调用的会话：恢复时工具行与结果行都要回到记录区。"""
    manager = SessionManager.create(
        str(root), str(session_dir), clock=FakeClock(now=now_ms), session_id=name
    )
    manager.append_message(UserMessage(timestamp=now_ms, content=question))
    manager.append_message(
        AssistantMessage(
            timestamp=now_ms + 1,
            content=[
                ThinkingContent(thinking="先看看文件"),
                ToolCall(id="call_1", name="read", arguments={"path": "a.txt"}),
            ],
            api="faux",
            provider="faux",
            model="faux-1",
            usage=Usage(input=1, output=1, total_tokens=2),
            stop_reason="toolUse",
        )
    )
    manager.append_message(
        ToolResultMessage(
            tool_call_id="call_1",
            tool_name="read",
            timestamp=now_ms + 2,
            content=[TextContent(text="hello\n")],
            duration_ms=12,
        )
    )
    manager.append_message(
        AssistantMessage(
            timestamp=now_ms + 3,
            content=[TextContent(text="文件里是 hello。")],
            api="faux",
            provider="faux",
            model="faux-1",
            usage=Usage(input=1, output=1, total_tokens=2),
            stop_reason="stop",
        )
    )
    path = manager.get_session_file()
    assert path is not None
    manager.release_lock()
    return Path(path)


def build_tui(
    root: Path,
    *,
    seeded: Sequence[tuple[str, str]] = (),
    memory: bool = False,
    pipe: object = None,
    restored: Path | None = None,
) -> tuple[Tui, FauxProvider]:
    clock = FakeClock(now=T0, monotonic=0)
    faux = FauxProvider(chunk_size=(4, 4), clock=clock, models=(catalog_model(),))
    models = Models(auth=EnvAuthResolver({}))
    models.set_provider(faux)
    session_dir = root / "sessions"
    for index, (name, question) in enumerate(seeded):
        seed_session(root, session_dir, T0 + index * 1000, name, question)
    if restored is not None:
        manager = SessionManager.open(str(restored))
    elif memory:
        manager = SessionManager.in_memory(str(root), clock=clock)
    else:
        manager = SessionManager.create(str(root), str(session_dir), clock=clock)
    builder = PromptBuilder(
        cwd=str(root), tools=[], tool_snippets={}, tool_guidelines={}, clock=clock
    )
    selected = models.get_model("faux", "faux-1")
    assert selected is not None

    def make(target: SessionManager) -> AgentSession:
        agent = Agent(
            stream_fn=models.stream, model=selected, clock=clock, convert_to_llm=convert_to_llm
        )
        return AgentSession(
            agent=agent, session=target, models=models, prompt_builder=builder, clock=clock
        )

    tui = Tui(
        session=make(manager),
        build_session=make,
        models=models,
        keys=pipe,
        output=DummyOutput(),
        options=TuiOptions(theme=LIGHT_THEME, color=False),
        clock=clock,
    )
    return tui, faux


def notices(tui: Tui) -> list[str]:
    """记录区里的通知行，按出现顺序。"""
    return [entry.text for entry in tui._model.snapshot().transcript if entry.kind == "notice"]


def transcript_text(tui: Tui) -> str:
    return "\n".join(entry.text for entry in tui._model.snapshot().transcript)


async def test_sessions_command_lists_sessions_newest_first(tmp_path: Path) -> None:
    tui, _ = build_tui(tmp_path, seeded=[("older", "早一点的会话"), ("newer", "近一点的会话")])
    await tui._open_session_list()

    assert tui._overlay == "sessions"
    options = tui._overlay_options()
    assert len(options) == 2
    assert "近一点的会话" in options[0], "最近活动的排第一"
    assert "早一点的会话" in options[1]


async def test_sessions_command_on_a_memory_session_explains(tmp_path: Path) -> None:
    tui, _ = build_tui(tmp_path, memory=True)
    await tui._open_session_list()
    assert any("内存会话没有会话目录" in line for line in notices(tui))


async def test_confirming_a_session_switches_to_it(tmp_path: Path) -> None:
    target = seed_session(tmp_path, tmp_path / "sessions", T0 + 5000, "target", "要切过去的会话")
    tui, _ = build_tui(tmp_path)
    await tui._open_session_list()
    before = tui._session.session.get_session_file()
    assert before is not None and not Path(before).exists()  # 当前会话还没落盘

    tui._selected_model_index = 0
    await tui._overlay_confirm()

    current = tui._session.session.get_session_file()
    assert current is not None
    assert Path(current).resolve() == target.resolve()
    assert any("已切换到" in line for line in notices(tui))


async def test_resume_opens_the_session_picker(tmp_path: Path) -> None:
    """``/resume`` 在全屏界面里也要能选，不能只指向 ``--simple``。"""
    tui, _ = build_tui(tmp_path, seeded=[("older", "早一点的会话")])
    await tui._submit("/resume")

    assert tui._overlay == "sessions"
    assert "早一点的会话" in tui._overlay_options()[0]


async def test_switching_a_session_repaints_its_conversation(tmp_path: Path) -> None:
    seed_session(tmp_path, tmp_path / "sessions", T0 + 5000, "target", "要切过去的会话")
    tui, _ = build_tui(tmp_path)
    await tui._submit("/resume")
    await tui._overlay_confirm()

    text = transcript_text(tui)
    assert "要切过去的会话" in text
    assert "旧回答" in text


async def test_repainting_a_session_keeps_tool_calls_and_results(tmp_path: Path) -> None:
    seed_session_with_tools(tmp_path, tmp_path / "sessions", T0 + 5000, "target", "读一下 a.txt")
    tui, _ = build_tui(tmp_path)
    await tui._submit("/resume")
    await tui._overlay_confirm()

    entries = tui._model.snapshot().transcript
    kinds = [entry.kind for entry in entries]
    assert kinds[:4] == ["user", "thinking", "tool", "result"]
    assert "read a.txt" in transcript_text(tui)
    assert "文件里是 hello。" in transcript_text(tui)


async def test_resume_by_path_switches_without_a_listing(tmp_path: Path) -> None:
    target = seed_session(tmp_path, tmp_path / "sessions", T0 + 5000, "target", "按路径切过去")
    tui, _ = build_tui(tmp_path)
    await tui._submit(f"/resume {target}")

    current = tui._session.session.get_session_file()
    assert current is not None
    assert Path(current).resolve() == target.resolve()
    assert "按路径切过去" in transcript_text(tui)


async def test_resume_by_index_needs_a_listing_first(tmp_path: Path) -> None:
    seed_session(tmp_path, tmp_path / "sessions", T0 + 5000, "target", "别的会话")
    tui, _ = build_tui(tmp_path)
    await tui._submit("/resume 1")

    assert any("先用 /resume 列出会话" in line for line in notices(tui))


async def test_resume_index_out_of_range_is_rejected(tmp_path: Path) -> None:
    seed_session(tmp_path, tmp_path / "sessions", T0 + 5000, "target", "别的会话")
    tui, _ = build_tui(tmp_path)
    await tui._submit("/resume")
    await tui._submit("/resume 9")

    assert any("序号要在 1 到 1 之间" in line for line in notices(tui))


async def test_starting_on_a_restored_session_shows_its_history(tmp_path: Path) -> None:
    """``braid -c`` 进全屏界面时，记录区应该已经在上一轮对话的末尾。"""
    target = seed_session(tmp_path, tmp_path / "sessions", T0 + 5000, "target", "上次的问题")
    tui, _ = build_tui(tmp_path, restored=target)

    text = transcript_text(tui)
    assert "上次的问题" in text
    assert "旧回答" in text


async def test_rewind_opens_the_picker_with_every_turn(tmp_path: Path) -> None:
    """不带参数的 /rewind 直接弹出清单，光标停在最近一轮。"""
    tui, faux = build_tui(tmp_path)
    faux.set_responses([faux_message([TextContent(text="回答一。")])])
    await tui._session.prompt("第一问")
    faux.set_responses([faux_message([TextContent(text="回答二。")])])
    await tui._session.prompt("第二问")

    await tui._handle_rewind("")

    assert tui._overlay == "rewind"
    options = tui._overlay_options()
    assert len(options) == 2
    assert "第一问" in options[0]
    assert "第二问" in options[1]
    assert tui._selected_model_index == 1, "默认高亮最近一轮"
    assert tui._overlay_selecting() is True, "浮层打开时 Enter 归选择框"


async def test_picking_a_position_asks_scope_then_rewinds(tmp_path: Path) -> None:
    """↑↓ 选一轮，Enter 确认后问范围，答完就回退。"""
    tui, faux = build_tui(tmp_path)
    faux.set_responses([faux_message([TextContent(text="回答一。")])])
    await tui._session.prompt("第一问")
    faux.set_responses([faux_message([TextContent(text="回答二。")])])
    await tui._session.prompt("第二问")

    await tui._handle_rewind("")
    tui._overlay_move(-1)
    task = asyncio.create_task(tui._overlay_confirm())
    for _ in range(100):
        if tui._question is not None:
            break
        await asyncio.sleep(0.01)
    assert tui._question is not None
    tui._resolve_question("1")
    await task

    assert tui._overlay is None
    assert tui._rewind_menu == ()
    assert any("已回退到第 1 轮提问之前" in line for line in notices(tui))
    text = transcript_text(tui)
    assert "第二问" not in text
    assert "回答二。" not in text


async def test_escape_closes_the_picker_without_rewinding(tmp_path: Path) -> None:
    """Esc 是逃逸通道：浮层关掉，对话与文件都不动。"""
    from prompt_toolkit.input import create_pipe_input

    with create_pipe_input() as pipe:
        tui, faux = build_tui(tmp_path, pipe=pipe)
        faux.set_responses([faux_message([TextContent(text="回答一。")])])
        await tui._session.prompt("第一问")
        before = len(tui._session.agent.state.messages)
        app = tui.build_application()

        async def drive() -> None:
            await tui._handle_rewind("")
            assert tui._overlay == "rewind"
            pipe.send_text("\x1b")
            for _ in range(100):
                if tui._overlay is None:
                    break
                await asyncio.sleep(0.01)
            assert tui._overlay is None
            assert tui._rewind_menu == ()
            assert not any("已回退" in line for line in notices(tui))
            assert len(tui._session.agent.state.messages) == before
            app.exit(result=0)

        app.create_background_task(drive())
        pipe.send_text("\x04")
        assert await app.run_async() == 0


async def test_rewind_asks_scope_through_the_question_overlay(tmp_path: Path) -> None:
    tui, faux = build_tui(tmp_path)
    faux.set_responses([faux_message([TextContent(text="回答一。")])])
    await tui._session.prompt("第一问")
    faux.set_responses([faux_message([TextContent(text="回答二。")])])
    await tui._session.prompt("第二问")

    task = asyncio.create_task(tui._handle_rewind("1"))
    for _ in range(100):
        if tui._question is not None:
            break
        await asyncio.sleep(0.01)
    assert tui._question is not None, "回退范围必须问一次"
    labels = [option.label for option in tui._question.request.options]
    assert labels == ["只回退对话"], "没有文件快照时只给一个选项"
    tui._resolve_question("1")
    await task

    assert any("已回退到第 1 轮提问之前" in line for line in notices(tui))
    # 记录区按回退后的转录重画：第二轮的内容不该还在。
    text = transcript_text(tui)
    assert "第二问" not in text
    assert "回答二。" not in text
    assert "已回退到第 1 轮提问之前" in text


async def test_rewind_picker_accepts_keys_end_to_end(tmp_path: Path) -> None:
    """真实按键路径：↑ 移动、Enter 确认、再 Enter 选中范围，全程不敲序号。"""
    from prompt_toolkit.input import create_pipe_input

    async def wait_for(predicate: Callable[[], bool]) -> None:
        for _ in range(200):
            if predicate():
                return
            await asyncio.sleep(0.01)
        raise AssertionError("等待界面状态超时")

    with create_pipe_input() as pipe:
        tui, faux = build_tui(tmp_path, pipe=pipe)
        faux.set_responses([faux_message([TextContent(text="回答一。")])])
        await tui._session.prompt("第一问")
        faux.set_responses([faux_message([TextContent(text="回答二。")])])
        await tui._session.prompt("第二问")
        app = tui.build_application()

        async def drive() -> None:
            await tui._submit("/rewind")
            await wait_for(lambda: tui._overlay == "rewind")
            assert tui._selected_model_index == 1, "刚打开时高亮最近一轮"

            pipe.send_text("\x1b[A")
            await wait_for(lambda: tui._selected_model_index == 0)

            pipe.send_text("\r")
            await wait_for(lambda: tui._question is not None)
            assert "回退到第 1 轮提问之前" in "".join(notices(tui))

            pipe.send_text("\r")
            await wait_for(lambda: any("已回退" in line for line in notices(tui)))
            assert tui._overlay is None
            assert "第二问" not in transcript_text(tui)
            app.exit(result=0)

        app.create_background_task(drive())
        pipe.send_text("\x04")
        assert await app.run_async() == 0


async def test_rewind_with_explicit_scope_skips_the_question(tmp_path: Path) -> None:
    tui, faux = build_tui(tmp_path)
    faux.set_responses([faux_message([TextContent(text="回答一。")])])
    await tui._session.prompt("第一问")

    await tui._handle_rewind("1 --conversation")
    assert tui._question is None
    assert any("已回退到第 1 轮提问之前" in line for line in notices(tui))


async def test_rewind_without_targets_explains(tmp_path: Path) -> None:
    tui, _ = build_tui(tmp_path)
    await tui._handle_rewind("")
    assert any("还没有可回退的用户提问" in line for line in notices(tui))
