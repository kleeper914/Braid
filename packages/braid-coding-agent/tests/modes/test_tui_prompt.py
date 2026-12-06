"""权限确认与提问通道：浮层状态机与答案解析。

这些用例不启动 Application：通道方法本身只依赖事件循环与界面状态，无头直接
驱动就能覆盖"批准范围怎么算、提问怎么解析、取消怎么收尾"。真实按键与浮层
可见性在 tests/cli/test_tui_pty_e2e.py 覆盖。
"""

from __future__ import annotations

import asyncio

from tui_helpers import build_tui

from braid_ai.cancel import CancelToken
from braid_coding_agent.modes.tui_render import PromptView
from braid_coding_agent.permissions.engine import PermissionPrompt, PermissionRequest
from braid_coding_agent.questions import QuestionOption, QuestionRequest

CWD = "/virtual/workspace"


def _prompt() -> PermissionPrompt:
    request = PermissionRequest(
        tool_name="bash",
        tool_call_id="call_b1",
        args={"command": "echo hi"},
        cwd=CWD,
        paths=(),
        command="echo hi",
        external=False,
        fingerprint="fp-1",
    )
    return PermissionPrompt(
        request=request,
        reason="需要执行命令",
        rule="bash.default",
        mode="accept-edits",
    )


def _question(multiple: bool = False) -> QuestionRequest:
    return QuestionRequest(
        question="修改哪个文件？",
        options=(
            QuestionOption("a.py", "主文件"),
            QuestionOption("b.py"),
            QuestionOption("c.py"),
        ),
        multiple=multiple,
        header="文件选择",
    )


def _long_prompt() -> PermissionPrompt:
    request = PermissionRequest(
        tool_name="write",
        tool_call_id="call_long",
        args={"content": "x" * 4000, "path": f"{CWD}/long.py"},
        cwd=CWD,
        paths=(f"{CWD}/long.py",),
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


async def test_approval_returns_selected_scope() -> None:
    tui = build_tui(output=_output())
    task = asyncio.create_task(tui.request_approval(_prompt(), None))
    await asyncio.sleep(0)
    assert tui._approval is not None
    tui._resolve_approval("s")
    answer = await task
    assert answer.scope == "session"
    assert tui._approval is None


async def test_approval_enter_takes_highlighted_option() -> None:
    """Enter（空输入）取高亮项；↑↓ 已经把高亮移到拒绝时，Enter 就是拒绝。"""
    tui = build_tui(output=_output())
    task = asyncio.create_task(tui.request_approval(_prompt(), None))
    await asyncio.sleep(0)
    assert tui._approval is not None
    tui._approval.selected = 2
    tui._resolve_approval("")
    answer = await task
    assert answer.scope == "deny"
    assert "终端拒绝" in answer.note


async def test_approval_escape_is_deny() -> None:
    tui = build_tui(output=_output())
    task = asyncio.create_task(tui.request_approval(_prompt(), None))
    await asyncio.sleep(0)
    tui._resolve_approval("n")
    answer = await task
    assert answer.scope == "deny"


async def test_approval_honors_cancel_token() -> None:
    """回合被终止时 signal 变为已取消，等待中的批准按拒绝收尾。"""
    tui = build_tui(output=_output())
    signal = CancelToken()
    task = asyncio.create_task(tui.request_approval(_prompt(), signal))
    await asyncio.sleep(0.12)
    signal.cancel("用户中断")
    answer = await asyncio.wait_for(task, timeout=2)
    assert answer.scope == "deny"
    assert tui._approval is None


async def test_approval_overlay_exposes_prompt_and_options() -> None:
    tui = build_tui(output=_output())
    task = asyncio.create_task(tui.request_approval(_prompt(), None))
    await asyncio.sleep(0)
    view = tui._prompt_view()
    assert isinstance(view, PromptView)
    assert view.kind == "approval"
    assert "echo hi" in "\n".join(view.lines)
    assert view.options == ("允许一次", "本会话内允许", "拒绝")
    assert "Enter 确认" in view.hint
    tui._resolve_approval("y")
    await task


async def test_long_approval_adds_scroll_note_and_caps_card_height() -> None:
    tui = build_tui(output=_output())
    task = asyncio.create_task(tui.request_approval(_long_prompt(), None))
    await asyncio.sleep(0)
    view = tui._prompt_view()
    assert isinstance(view, PromptView)
    assert "PageUp/PageDown" in view.note
    assert tui._overlay_height() == 19
    tui._resolve_approval("y")
    await task


async def test_short_approval_has_no_scroll_note() -> None:
    tui = build_tui(output=_output())
    task = asyncio.create_task(tui.request_approval(_prompt(), None))
    await asyncio.sleep(0)
    view = tui._prompt_view()
    assert isinstance(view, PromptView)
    assert view.note == ""
    tui._resolve_approval("y")
    await task


async def test_new_approval_resets_scroll_position() -> None:
    tui = build_tui(output=_output())
    task = asyncio.create_task(tui.request_approval(_long_prompt(), None))
    await asyncio.sleep(0)
    tui._prompt_scroll = 7
    tui._resolve_approval("y")
    await task
    assert tui._prompt_scroll == 0

    task = asyncio.create_task(tui.request_approval(_long_prompt(), None))
    await asyncio.sleep(0)
    assert tui._prompt_scroll == 0
    tui._resolve_approval("y")
    await task


async def test_question_returns_checked_labels_for_multiple() -> None:
    tui = build_tui(output=_output())
    task = asyncio.create_task(tui.request_question(_question(multiple=True), None))
    await asyncio.sleep(0)
    assert tui._question is not None
    tui._question.selected = 1
    tui._question.toggle()
    tui._question.selected = 2
    tui._question.toggle()
    tui._resolve_question("")
    answer = await task
    assert answer.selected == ("b.py", "c.py")
    assert answer.custom == ""


async def test_question_accepts_numbers_and_deduplicates() -> None:
    tui = build_tui(output=_output())
    task = asyncio.create_task(tui.request_question(_question(multiple=True), None))
    await asyncio.sleep(0)
    tui._resolve_question("3,3,1")
    answer = await task
    assert answer.selected == ("c.py", "a.py")


async def test_question_single_select_keeps_first_number() -> None:
    tui = build_tui(output=_output())
    task = asyncio.create_task(tui.request_question(_question(multiple=False), None))
    await asyncio.sleep(0)
    tui._resolve_question("2,3")
    answer = await task
    assert answer.selected == ("b.py",)


async def test_question_custom_text_wins_over_options() -> None:
    tui = build_tui(output=_output())
    task = asyncio.create_task(tui.request_question(_question(), None))
    await asyncio.sleep(0)
    tui._resolve_question("用 d.py 更好")
    answer = await task
    assert answer.custom == "用 d.py 更好"
    assert answer.selected == ()


async def test_question_escape_cancels() -> None:
    tui = build_tui(output=_output())
    task = asyncio.create_task(tui.request_question(_question(), None))
    await asyncio.sleep(0)
    tui._cancel_question()
    answer = await task
    assert answer.cancelled is True


async def test_question_overlay_marks_multiple_and_hint() -> None:
    tui = build_tui(output=_output())
    task = asyncio.create_task(tui.request_question(_question(multiple=True), None))
    await asyncio.sleep(0)
    view = tui._prompt_view()
    assert isinstance(view, PromptView)
    assert view.kind == "question"
    assert view.multiple is True
    assert "Tab 多选" in view.hint
    assert view.options[0] == "a.py（主文件）"
    tui._cancel_question()
    await task


def _output() -> object:
    from prompt_toolkit.output import DummyOutput

    return DummyOutput()
