"""渲染：折行、流式追加、思考折叠、工具摘要、权威校正。

全部喂事件序列，不碰终端、不碰会话：这一层唯一的输入是 ``SessionEvent``。
输出比对一律 ``color=False``（也没有 ANSI），这样"去掉颜色后的行"就是断言对象。
"""

from __future__ import annotations

import io

from braid_agent.tools import AgentToolResult
from braid_agent.types import (
    LoopGuardTriggeredEvent,
    MessageEndEvent,
    MessageStartEvent,
    MessageUpdateEvent,
    ToolExecutionEndEvent,
    ToolExecutionStartEvent,
)
from braid_ai.types import (
    AssistantMessage,
    TextContent,
    TextDeltaEvent,
    TextEndEvent,
    TextStartEvent,
    ThinkingDeltaEvent,
    ThinkingEndEvent,
    ThinkingStartEvent,
)
from braid_coding_agent.render import (
    RenderStyle,
    StreamRenderer,
    display_width,
    summarize_args,
    wrap_text,
)
from braid_coding_agent.session.agent_session import (
    CompletionEvidenceEvent,
    ContextWarningEvent,
)

T0 = 1_760_000_000_000


def make_renderer(*, width: int = 80, live: bool = False) -> tuple[StreamRenderer, io.StringIO]:
    out = io.StringIO()
    renderer = StreamRenderer(out, style=RenderStyle(width=width, color=False), live=live)
    return renderer, out


def lines(out: io.StringIO) -> list[str]:
    return out.getvalue().splitlines()


def feed_text(renderer: StreamRenderer, text: str, *, chunk: int = 3) -> AssistantMessage:
    """按 delta 喂一条纯文本助手消息，并在结束前发 ``message_end``。"""
    message = AssistantMessage(timestamp=T0, content=[TextContent(text="")], stop_reason="pending")
    block = message.content[0]
    assert isinstance(block, TextContent)
    renderer.handle(MessageStartEvent(message=message))
    for start in range(0, len(text), chunk):
        piece = text[start : start + chunk]
        block.text += piece
        renderer.handle(
            MessageUpdateEvent(
                message=message,
                assistant_message_event=TextDeltaEvent(
                    content_index=0, delta=piece, partial=message
                ),
            )
        )
    renderer.handle(
        MessageUpdateEvent(
            message=message,
            assistant_message_event=TextEndEvent(
                content_index=0, content=block.text, partial=message
            ),
        )
    )
    message.stop_reason = "stop"
    renderer.handle(MessageEndEvent(message=message))
    return message


# ------------------------------------------------------------------ 宽度与折行


def test_display_width_counts_columns_not_characters() -> None:
    assert display_width("abc") == 3
    assert display_width("你好") == 4
    assert display_width("🙂") == 2


def test_wrap_breaks_cjk_by_columns() -> None:
    text = "这是一个很长的中文句子用来验证折行"
    wrapped = wrap_text(text, 10)
    assert all(display_width(line) <= 10 for line in wrapped)
    assert "".join(wrapped) == text
    assert len(wrapped) > 1


def test_wrap_prefers_spaces_for_latin_text() -> None:
    assert wrap_text("alpha beta gamma", 11) == ["alpha beta", "gamma"]


def test_wrap_keeps_explicit_newlines() -> None:
    assert wrap_text("第一行\n\n第二行", 20) == ["第一行", "", "第二行"]


# ---------------------------------------------------------------------- 流式


def test_streamed_text_is_buffered_until_width() -> None:
    """delta 逐字到达，但只有攒够一行才输出——不能每个 delta 一行。"""
    renderer, out = make_renderer(width=6)
    feed_text(renderer, "一二三四五六七", chunk=1)
    assert lines(out) == ["一二三", "四五六", "七"]


def test_streamed_latin_text_breaks_at_spaces() -> None:
    """流式折行不能把英文单词劈开：``Ctrl+C`` 断成 ``Ct`` / ``rl+C`` 是读不下去的。"""
    renderer, out = make_renderer(width=8)
    feed_text(renderer, "alpha beta gamma", chunk=3)
    assert lines(out) == ["alpha", "beta", "gamma"]


def test_message_with_trailing_newline_ends_cleanly() -> None:
    renderer, out = make_renderer(width=20)
    feed_text(renderer, "第一行\n第二行")
    assert lines(out) == ["第一行", "第二行"]


def test_thinking_is_folded_into_one_line() -> None:
    renderer, out = make_renderer(width=80)
    message = AssistantMessage(timestamp=T0, content=[], stop_reason="pending")
    renderer.handle(MessageStartEvent(message=message))
    renderer.handle(
        MessageUpdateEvent(
            message=message,
            assistant_message_event=ThinkingStartEvent(content_index=0, partial=message),
        )
    )
    for piece in ("先想", "一想", "再说"):
        renderer.handle(
            MessageUpdateEvent(
                message=message,
                assistant_message_event=ThinkingDeltaEvent(
                    content_index=0, delta=piece, partial=message
                ),
            )
        )
    renderer.handle(
        MessageUpdateEvent(
            message=message,
            assistant_message_event=ThinkingEndEvent(
                content_index=0, content="先想一想再说", partial=message
            ),
        )
    )
    assert lines(out) == ["· 思考 6 字（已折叠）"]


# ---------------------------------------------------------------------- 工具


def test_tool_call_collapses_to_one_summary_line() -> None:
    renderer, out = make_renderer(width=80)
    renderer.handle(
        ToolExecutionStartEvent(tool_call_id="c1", tool_name="read", args={"path": "notes.txt"})
    )
    renderer.handle(
        ToolExecutionEndEvent(
            tool_call_id="c1",
            tool_name="read",
            result=AgentToolResult(content=[TextContent(text="x" * 18)]),
            is_error=False,
            duration_ms=12,
        )
    )
    assert lines(out) == ["✓ read notes.txt · 12ms · 18B"]


def test_failed_tool_marks_error_and_omits_missing_duration() -> None:
    renderer, out = make_renderer(width=80)
    renderer.handle(
        ToolExecutionStartEvent(tool_call_id="c9", tool_name="bash", args={"command": "false"})
    )
    renderer.handle(
        ToolExecutionEndEvent(
            tool_call_id="c9",
            tool_name="bash",
            result=AgentToolResult(content=[TextContent(text="Command exited with code 1")]),
            is_error=True,
            duration_ms=None,
        )
    )
    assert lines(out) == ["✗ bash false · 26B"]


def test_parallel_tools_keep_their_own_labels() -> None:
    """结束事件按完成顺序到达：摘要必须按 id 找回自己的参数。"""
    renderer, out = make_renderer(width=80)
    renderer.handle(
        ToolExecutionStartEvent(tool_call_id="a", tool_name="read", args={"path": "a.txt"})
    )
    renderer.handle(
        ToolExecutionStartEvent(tool_call_id="b", tool_name="read", args={"path": "b.txt"})
    )
    renderer.handle(
        ToolExecutionEndEvent(
            tool_call_id="b",
            tool_name="read",
            result=AgentToolResult(content=[TextContent(text="b")]),
            is_error=False,
            duration_ms=1,
        )
    )
    renderer.handle(
        ToolExecutionEndEvent(
            tool_call_id="a",
            tool_name="read",
            result=AgentToolResult(content=[TextContent(text="a")]),
            is_error=False,
            duration_ms=2,
        )
    )
    assert lines(out) == ["✓ read b.txt · 1ms · 1B", "✓ read a.txt · 2ms · 1B"]


def test_summarize_args_prefers_path_and_truncates() -> None:
    assert summarize_args({"path": "src/main.py", "offset": 10}) == "src/main.py"
    assert summarize_args({"command": "ls -la"}) == "ls -la"
    assert summarize_args({"offset": 10}) == ""
    long = summarize_args({"path": "a" * 100})
    assert long.endswith("…")
    assert display_width(long) == 40


# ---------------------------------------------------------------- 终态与校正


def test_message_end_corrects_divergent_streamed_text() -> None:
    """Provider 在 ``text_end`` 改了文本：屏幕不能停在那半句上。"""
    renderer, out = make_renderer(width=40)
    message = AssistantMessage(timestamp=T0, content=[TextContent(text="")], stop_reason="pending")
    block = message.content[0]
    assert isinstance(block, TextContent)
    renderer.handle(MessageStartEvent(message=message))
    block.text = "流式版本"
    renderer.handle(
        MessageUpdateEvent(
            message=message,
            assistant_message_event=TextDeltaEvent(
                content_index=0, delta="流式版本", partial=message
            ),
        )
    )
    message.content = [TextContent(text="权威版本")]
    message.stop_reason = "stop"
    renderer.handle(MessageEndEvent(message=message))
    assert lines(out) == ["流式版本", "· 流式内容与最终消息不一致，以下为完整回答：", "权威版本"]


def test_aborted_and_truncated_messages_are_visible() -> None:
    aborted, out = make_renderer()
    aborted.handle(
        MessageEndEvent(
            message=AssistantMessage(timestamp=T0, stop_reason="aborted", error_message="Aborted")
        )
    )
    assert lines(out) == ["[错误] 已取消"]

    truncated, out2 = make_renderer()
    truncated.handle(MessageEndEvent(message=AssistantMessage(timestamp=T0, stop_reason="length")))
    assert lines(out2) == ["· 回答被输出长度上限截断"]


# ------------------------------------------------------------------ 原地状态


def test_live_mode_overwrites_the_status_line() -> None:
    """交互终端里状态行被覆盖成摘要；非交互时只有摘要（见上一个测试）。"""
    renderer, out = make_renderer(width=80, live=True)
    renderer.handle(
        ToolExecutionStartEvent(tool_call_id="c1", tool_name="read", args={"path": "a.txt"})
    )
    renderer.handle(
        ToolExecutionEndEvent(
            tool_call_id="c1",
            tool_name="read",
            result=AgentToolResult(content=[TextContent(text="x")]),
            is_error=False,
            duration_ms=3,
        )
    )
    raw = out.getvalue()
    assert raw.startswith("· 1 个工具运行中：read a.txt ⠋ ")
    assert "\r\x1b[K" in raw
    assert raw.endswith("✓ read a.txt · 3ms · 1B\n")


def test_live_status_is_closed_before_other_output() -> None:
    """状态行还没收尾就来了别的事件：先换行，别让后续输出接在它后面。"""
    renderer, out = make_renderer(width=80, live=True)
    renderer.handle(
        ToolExecutionStartEvent(tool_call_id="c1", tool_name="bash", args={"command": "sleep 9"})
    )
    renderer.notice("用户又输入了一行")
    assert out.getvalue() == "· 1 个工具运行中：bash sleep 9 ⠋ \n· 用户又输入了一行\n"


# ------------------------------------------------------- 并发工具状态行


def test_second_concurrent_tool_rewrites_the_same_status_line() -> None:
    """两个工具同时跑：第二行不追加新行，而是把同一行改成"2 个工具运行中"。"""
    renderer, out = make_renderer(width=80, live=True)
    renderer.handle(
        ToolExecutionStartEvent(tool_call_id="a", tool_name="read", args={"path": "a.txt"})
    )
    renderer.handle(
        ToolExecutionStartEvent(tool_call_id="b", tool_name="bash", args={"command": "ls"})
    )
    raw = out.getvalue()
    assert raw == (
        "· 1 个工具运行中：read a.txt ⠋ \r\x1b[K· 2 个工具运行中：read a.txt、bash ls ⠋ "
    )
    assert "\n" not in raw


def test_first_tool_end_keeps_the_second_on_the_status_line() -> None:
    """第一个工具结束时不能连带擦掉第二个：摘要之后要重画只剩它的状态行。"""
    renderer, out = make_renderer(width=80, live=True)
    renderer.handle(
        ToolExecutionStartEvent(tool_call_id="a", tool_name="read", args={"path": "a.txt"})
    )
    renderer.handle(
        ToolExecutionStartEvent(tool_call_id="b", tool_name="bash", args={"command": "ls"})
    )
    renderer.handle(
        ToolExecutionEndEvent(
            tool_call_id="a",
            tool_name="read",
            result=AgentToolResult(content=[TextContent(text="x")]),
            is_error=False,
            duration_ms=2,
        )
    )
    raw = out.getvalue()
    assert raw.endswith("✓ read a.txt · 2ms · 1B\n· 1 个工具运行中：bash ls ⠋ ")
    # 摘要独占一行：擦掉状态行之后才写它。
    assert "\r\x1b[K✓ read a.txt · 2ms · 1B\n" in raw

    # b 也结束时状态行收干净，屏幕最后一行是 b 的摘要。
    renderer.handle(
        ToolExecutionEndEvent(
            tool_call_id="b",
            tool_name="bash",
            result=AgentToolResult(content=[TextContent(text="ls")]),
            is_error=False,
            duration_ms=5,
        )
    )
    assert out.getvalue().endswith("\r\x1b[K✓ bash ls · 5ms · 2B\n")


def test_status_line_lists_only_the_two_most_recent_tools() -> None:
    """三个工具一起跑：数量是 3，名字只留最近启动的两个（一行放不下更多）。"""
    renderer, out = make_renderer(width=80, live=True)
    for call_id, path in (("a", "a.txt"), ("b", "b.txt"), ("c", "c.txt")):
        renderer.handle(
            ToolExecutionStartEvent(tool_call_id=call_id, tool_name="read", args={"path": path})
        )
    assert out.getvalue().endswith("· 3 个工具运行中：read b.txt、read c.txt ⠋ ")


def test_tick_advances_the_spinner_only_while_tools_run() -> None:
    """spinner 的节拍由调用方给：没有工具在跑时推进它不该写任何东西。"""
    renderer, out = make_renderer(width=80, live=True)
    renderer.tick()
    assert out.getvalue() == ""

    renderer.handle(
        ToolExecutionStartEvent(tool_call_id="a", tool_name="bash", args={"command": "sleep 1"})
    )
    renderer.tick()
    renderer.tick()
    assert out.getvalue().endswith("\r\x1b[K· 1 个工具运行中：bash sleep 1 ⠹ ")


def test_concurrent_tools_stay_silent_outside_a_tty() -> None:
    """非交互终端：状态行一个字都不写，只有每个工具自己的摘要（完成顺序）。"""
    renderer, out = make_renderer(width=80, live=False)
    renderer.handle(
        ToolExecutionStartEvent(tool_call_id="a", tool_name="read", args={"path": "a.txt"})
    )
    renderer.handle(
        ToolExecutionStartEvent(tool_call_id="b", tool_name="read", args={"path": "b.txt"})
    )
    renderer.tick()
    assert out.getvalue() == ""

    for call_id, path in (("b", "b.txt"), ("a", "a.txt")):
        renderer.handle(
            ToolExecutionEndEvent(
                tool_call_id=call_id,
                tool_name="read",
                result=AgentToolResult(content=[TextContent(text=path)]),
                is_error=False,
                duration_ms=1,
            )
        )
    assert lines(out) == ["✓ read b.txt · 1ms · 5B", "✓ read a.txt · 1ms · 5B"]
    assert "\r" not in out.getvalue() and "\x1b" not in out.getvalue()


# ------------------------------------------------------- 多文本块边界


def test_each_text_block_starts_on_its_own_line() -> None:
    """协议允许一条消息有多个文本块：块之间必须在行边界上分开。"""
    renderer, out = make_renderer(width=80)
    message = AssistantMessage(
        timestamp=T0,
        content=[TextContent(text=""), TextContent(text="")],
        stop_reason="pending",
    )
    renderer.handle(MessageStartEvent(message=message))
    for index, text in ((0, "第一段。"), (1, "第二段。")):
        block = message.content[index]
        assert isinstance(block, TextContent)
        renderer.handle(
            MessageUpdateEvent(
                message=message,
                assistant_message_event=TextStartEvent(content_index=index, partial=message),
            )
        )
        block.text = text
        renderer.handle(
            MessageUpdateEvent(
                message=message,
                assistant_message_event=TextDeltaEvent(
                    content_index=index, delta=text, partial=message
                ),
            )
        )
        renderer.handle(
            MessageUpdateEvent(
                message=message,
                assistant_message_event=TextEndEvent(
                    content_index=index, content=text, partial=message
                ),
            )
        )
    message.stop_reason = "stop"
    renderer.handle(MessageEndEvent(message=message))
    assert lines(out) == ["第一段。", "第二段。"]


def test_text_end_leaves_a_finished_line_for_what_follows() -> None:
    """块结束就是行结束：紧随其后的工具摘要不能挂在半句回答后面。"""
    renderer, out = make_renderer(width=80)
    message = AssistantMessage(timestamp=T0, content=[TextContent(text="")], stop_reason="pending")
    block = message.content[0]
    assert isinstance(block, TextContent)
    renderer.handle(MessageStartEvent(message=message))
    renderer.handle(
        MessageUpdateEvent(
            message=message,
            assistant_message_event=TextStartEvent(content_index=0, partial=message),
        )
    )
    block.text = "我先读一下"
    renderer.handle(
        MessageUpdateEvent(
            message=message,
            assistant_message_event=TextDeltaEvent(
                content_index=0, delta="我先读一下", partial=message
            ),
        )
    )
    renderer.handle(
        MessageUpdateEvent(
            message=message,
            assistant_message_event=TextEndEvent(
                content_index=0, content="我先读一下", partial=message
            ),
        )
    )
    message.stop_reason = "stop"
    renderer.handle(MessageEndEvent(message=message))
    renderer.handle(
        ToolExecutionStartEvent(tool_call_id="c1", tool_name="read", args={"path": "a.txt"})
    )
    renderer.handle(
        ToolExecutionEndEvent(
            tool_call_id="c1",
            tool_name="read",
            result=AgentToolResult(content=[TextContent(text="x")]),
            is_error=False,
            duration_ms=1,
        )
    )
    assert lines(out) == ["我先读一下", "✓ read a.txt · 1ms · 1B"]


# -------------------------------------------------------------------- 快照


def test_snapshot_text_and_tool_at_eighty_columns() -> None:
    """80 列的固定快照：一句中文回答 + 一次工具调用。

    换行位置、摘要格式、状态行"有无"都在这一份里固定下来；改渲染格式必须改这里，
    这样"输出变了"永远是一个显式决定。
    """
    renderer, out = make_renderer(width=80)
    feed_text(renderer, "我先读一下 notes.txt，然后告诉你它讲的是什么。", chunk=5)
    renderer.handle(
        ToolExecutionStartEvent(tool_call_id="call_1", tool_name="read", args={"path": "notes.txt"})
    )
    renderer.handle(
        ToolExecutionEndEvent(
            tool_call_id="call_1",
            tool_name="read",
            result=AgentToolResult(content=[TextContent(text="x" * 2048)]),
            is_error=False,
            duration_ms=7,
        )
    )
    assert lines(out) == [
        "我先读一下 notes.txt，然后告诉你它讲的是什么。",
        "✓ read notes.txt · 7ms · 2.0KB",
    ]


# ------------------------------------------------------------ 护栏与完成证据


def test_guard_event_is_a_warning_line() -> None:
    """护栏不是错误：run 结束得有理有据，用"注意"而不是"错误"。"""
    renderer, out = make_renderer()
    renderer.handle(LoopGuardTriggeredEvent(guard="max_turns", message="x", limit=2, used=2))
    assert lines(out) == ["[注意] 回合上限用尽（2/2），本次 run 结束"]


def test_repeated_tool_call_says_the_run_continues() -> None:
    renderer, out = make_renderer()
    renderer.handle(
        LoopGuardTriggeredEvent(
            guard="repeated_tool_call", message="x", tool_name="bash", repeats=3
        )
    )
    text = lines(out)[0]
    assert text.startswith("[注意] 连续 3 次相同的 bash 调用")
    assert "run 继续" in text


def test_request_budget_has_its_own_wording() -> None:
    renderer, out = make_renderer()
    renderer.handle(
        LoopGuardTriggeredEvent(guard="request_budget", message="x", limit=200, used=200)
    )
    assert lines(out) == ["[注意] 请求预算用尽（200/200），本次 run 结束"]


def test_unverified_completion_is_reported() -> None:
    renderer, out = make_renderer()
    renderer.handle(
        CompletionEvidenceEvent(
            modified_paths=["src/app.py"],
            verification_commands=[],
            reminder_sent=True,
            unverified=True,
        )
    )
    assert lines(out) == ["[注意] 未验证：改了 src/app.py，这次 run 没有执行任何验证命令"]


def test_verified_completion_is_silent() -> None:
    """跑过验证就什么都不说：正常路径不该多一行噪音。"""
    renderer, out = make_renderer()
    renderer.handle(
        CompletionEvidenceEvent(
            modified_paths=["a.py"],
            verification_commands=["uv run pytest -q"],
            reminder_sent=False,
            unverified=False,
        )
    )
    assert out.getvalue() == ""


def test_unverified_with_many_files_lists_the_count() -> None:
    renderer, out = make_renderer()
    renderer.handle(
        CompletionEvidenceEvent(
            modified_paths=["a.py", "b.py", "c.py", "d.py"],
            verification_commands=[],
            reminder_sent=True,
            unverified=True,
        )
    )
    assert "a.py、b.py、c.py 等 4 个文件" in lines(out)[0]


# ------------------------------------------------------------------ 状态呈现


def test_status_line_is_silent_outside_a_tty() -> None:
    """非 TTY 完全不写状态行：管道消费方只该看到回答与命令输出。"""
    renderer, out = make_renderer(live=False)
    renderer.status_line("faux/faux-1 · 1234/128000 · $0.0000")
    assert out.getvalue() == ""


def test_status_line_refreshes_the_footer_in_place_on_a_tty() -> None:
    """TTY 下状态行原地覆盖，后续输出先擦掉它。"""
    out = io.StringIO()
    renderer = StreamRenderer(out, style=RenderStyle(width=80, color=True), live=True)
    renderer.status_line("faux/faux-1 · 1234/128000 · $0.0000")
    value = out.getvalue()
    assert value.startswith("\r\x1b[K\x1b[38;2;")
    assert not value.endswith("\n")
    assert "1234/128000" in value
    assert "$0.0000" in value

    renderer.write_line("下一行")
    assert out.getvalue().count("\r\x1b[K") == 2
    assert out.getvalue().endswith("下一行\n")


def test_status_line_closes_an_open_tool_status() -> None:
    """工具状态还没换行时，状态行先把它收起来，不接在同一行后面。"""
    renderer, out = make_renderer(live=True)
    renderer.handle(
        ToolExecutionStartEvent(tool_call_id="c1", tool_name="read", args={"path": "notes.txt"})
    )
    renderer.status_line("faux/faux-1 · 10/128000 · $0.0000")
    value = out.getvalue()
    assert "\n" in value
    assert value.count("\x1b") == 0  # color=False，纯文本


def test_context_warning_is_reported() -> None:
    renderer, out = make_renderer()
    renderer.handle(
        ContextWarningEvent(
            context_window=128000,
            tokens=100000,
            threshold=111616,
            remaining_tokens=11616,
            remaining_percent=10.4,
        )
    )
    expected = (
        "[注意] 上下文接近自动压缩：已用 100000/128000 tokens，"
        "距触发线 111616 还剩 11616 tokens（10.4%）"
    )
    assert lines(out) == [expected]
