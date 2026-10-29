"""S20 离线演示：最小差分渲染器的六幕闭环。

    uv run python examples/s20_tui.py

不联网、不需要 API Key：所有"屏幕"写在 :class:`~pi_tui.FakeTerminal`
（内存终端，默认 80x24），每幕末尾用断言检查渲染器契约。

演示六件事：

1. **流式差分**：Loader spinner + 文本逐段追加，打印每帧字节数——增量帧
   远小于全帧，这是差分渲染存在的理由；
2. **帧幂等**：同样状态渲染两次，第二次 0 字节（PLAN S20 契约 1）；
3. **resize**：40x10 → 100x30 触发全量重绘，内容按新宽度重排且不丢
   （契约 2）；
4. **宽字符**：中文/emoji 行宽 ≤ 终端宽度，列对齐不破（契约 3）；
5. **光标定位**：Input 键入，CURSOR_MARKER 被渲染器剥离并把硬件光标
   定位过去；
6. **滚动**：ScrollView 改 scrollTop 只重画视口内的行，不触发全量重绘
   （契约 4）。

传 ``--model provider/model`` 时接真实流式端点（需要 API Key，见 .env）::

    uv run --env-file .env python examples/s20_tui.py --model deepseek/deepseek-chat \\
        --prompt "用两句话解释什么是差分渲染"

流式 delta 直接喂给 ``Text.set_text``，每一帧都走与离线演示完全相同的
渲染路径——离线测试覆盖的行为就是线上行为。
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import time
from pathlib import Path

from pi_tui import (
    Container,
    FakeTerminal,
    Input,
    Loader,
    Renderer,
    ScrollView,
    StdoutTerminal,
    Text,
    strip_ansi,
    visible_width,
)

ROOT = Path(__file__).resolve().parents[1]

# 真实流式演示的可选依赖（pi-ai 在 workspace 里，导入放函数内以便离线零依赖）。
STREAM_WIDTH = 40
STREAM_HEIGHT = 14


def act1_streaming_diff() -> list[bool]:
    print("── 幕 1 流式差分：Loader 动画 + 文本逐段追加 " + "─" * 24)
    terminal = FakeTerminal(46, 12)
    renderer = Renderer(terminal)
    loader = Loader("thinking…", padding_x=1, padding_y=0)
    body = Text("", padding_x=1, padding_y=0)
    root = Container([Text("== S20 diff demo ==", padding_y=0), loader, body])
    renderer.render(root)
    first_frame = len(terminal.output)

    chunks = ["差分渲染器维护", "上一帧的行数组，", "每次只输出", "变化的行。"]
    frame_sizes: list[int] = []
    for chunk in chunks:
        body.set_text(body.text + chunk)
        frame_sizes.append(len(renderer.render(root)))
    # 单次 spinner 帧只重写一行（与首帧比：增量帧的最小形态）。
    terminal.reset_output()
    loader.advance()
    loader_frame = len(renderer.render(root))
    print(f"  首帧字节: {first_frame}")
    print(f"  追加帧字节: {frame_sizes}（单次 spinner 帧 {loader_frame}）")

    loader.set_message("done")
    loader.advance()
    renderer.render(root)
    final_lines = [strip_ansi(line).rstrip() for line in renderer.frame]
    for line in final_lines[:6]:
        print(f"  |{line}")

    checks = [
        first_frame > 0,
        all(0 < size < first_frame for size in frame_sizes),  # 每个增量帧 << 全帧
        "变化的行。"
        in "".join(line.strip() for line in final_lines),  # 文本完整（允许被 wrap 拆行）
        loader_frame < first_frame,  # spinner 动画帧（单行变化）最小
    ]
    report("幕 1", checks)
    return checks


def act2_idempotent() -> list[bool]:
    print("── 幕 2 帧幂等：同状态二次渲染零输出 " + "─" * 28)
    terminal = FakeTerminal(60, 20)
    renderer = Renderer(terminal)
    root = Text("stable content", padding_y=0)
    renderer.render(root)
    terminal.reset_output()
    second = renderer.render(root)
    print(f"  第二次渲染输出: {second!r}")
    checks = [second == "", terminal.output == ""]
    report("幕 2", checks)
    return checks


def act3_resize() -> list[bool]:
    print("── 幕 3 resize：40x10 → 100x30 全量重排不丢内容 " + "─" * 20)
    terminal = FakeTerminal(40, 10)
    renderer = Renderer(terminal)
    sentence = "the quick brown fox jumps over the lazy dog again and again and again"
    text = Text(sentence, padding_y=0)
    renderer.render(text)
    narrow_lines = len(renderer.frame)

    terminal.resize(100, 30)
    output = renderer.render(text)
    wide_lines = [strip_ansi(line).rstrip() for line in renderer.frame]
    wide_words = " ".join(wide_lines)
    clear = "\x1b[2J\x1b[H" in output
    print(f"  40 列: {narrow_lines} 行 → 100 列: {len(renderer.frame)} 行，clear-screen={clear}")
    print(f"  |{wide_lines[0]}")

    missing = [w for w in ("quick", "brown", "lazy", "again") if w not in wide_words]
    checks = [
        clear,
        len(renderer.frame) < narrow_lines,
        not missing,
        all(visible_width(line) <= 100 for line in renderer.frame),
    ]
    report("幕 3", checks)
    return checks


def act4_wide_chars() -> list[bool]:
    print("── 幕 4 宽字符：中文/emoji 列对齐 " + "─" * 32)
    terminal = FakeTerminal(20, 8)
    renderer = Renderer(terminal)
    text = Text("中文🎉测试🚀列对齐" * 4, padding_x=1, padding_y=0)
    renderer.render(text)
    lines = renderer.frame
    widths = [visible_width(line) for line in lines]
    joined = "".join(strip_ansi(line) for line in lines)
    for line in lines:
        print(f"  |{strip_ansi(line).rstrip()}")
    checks = [
        all(w <= 20 for w in widths),
        "中文" in joined,
        "🎉" in joined,
    ]
    report("幕 4", checks)
    return checks


def act5_input_cursor() -> list[bool]:
    print("── 幕 5 光标定位：Input 键入 + CURSOR_MARKER " + "─" * 22)
    terminal = FakeTerminal(40, 6)
    renderer = Renderer(terminal)
    inp = Input(prompt="> ", placeholder="type something", focused=True)
    root = Container([Text("input demo", padding_y=0), inp])
    renderer.render(root)
    marker = "\x1b_pi:c\x07"
    has_marker_position = "\x1b[3G" in terminal.output  # "> " 宽 2 → 第 3 列（1 起）
    typed: list[str] = []
    inp.on_submit = typed.append
    for ch in "你好 diff":
        inp.handle_input(ch)
    renderer.render(root)
    line = strip_ansi(renderer.frame[1])
    print(f"  输入后行内容: |{line.rstrip()}|")
    checks = [
        has_marker_position,
        marker not in "".join(renderer.frame),  # marker 已被剥离
        "你好 diff" in line,
        "\x1b[?25h" in terminal.output,  # 硬件光标被显示
    ]
    report("幕 5", checks)
    return checks


def act6_scrollview() -> list[bool]:
    print("── 幕 6 滚动：ScrollView 局部 diff，不全量重绘 " + "─" * 21)
    terminal = FakeTerminal(24, 10)
    renderer = Renderer(terminal)
    inner = Text("\n".join(f"row-{i:02d}" for i in range(30)), padding_x=0, padding_y=0)
    view = ScrollView(inner, viewport_height=5)
    renderer.render(view)
    full_before = renderer.full_renders
    view.scroll_by(3)
    output = renderer.render(view)
    visible = [strip_ansi(line).rstrip() for line in renderer.frame]
    print(f"  滚动后视口: {visible}")
    checks = [
        len(renderer.frame) == 5,  # 视口行数恒定
        renderer.full_renders == full_before,  # 无全量重绘
        "\x1b[2J\x1b[H" not in output,
        visible[0] == "row-03" and visible[-1] == "row-07",
    ]
    report("幕 6", checks)
    return checks


def report(act: str, checks: list[bool]) -> None:
    passed = sum(checks)
    mark = "ok  " if passed == len(checks) else "FAIL"
    print(f"  [{act}] {mark} {passed}/{len(checks)} 条检查通过\n")


def run_offline() -> int:
    checks: list[bool] = []
    for act in (
        act1_streaming_diff,
        act2_idempotent,
        act3_resize,
        act4_wide_chars,
        act5_input_cursor,
        act6_scrollview,
    ):
        checks.extend(act())
    print(f"共 {len(checks)} 条检查，通过 {sum(checks)} 条")
    return 0 if all(checks) else 1


# ---------------------------------------------------------------- 真实流式


async def run_stream(model_spec: str, prompt: str, width: int, height: int) -> int:
    from pi_ai import (
        Model,
        ModelCost,
        OpenAICompatConfig,
        OpenAICompatProvider,
        SimpleStreamOptions,
        TranscriptContext,
        UserMessage,
    )
    from pi_ai.types import DoneEvent, ErrorEvent, TextDeltaEvent

    presets = {
        "deepseek/deepseek-chat": Model(
            id="deepseek-chat",
            name="DeepSeek Chat",
            api="openai-completions",
            provider="deepseek",
            base_url="https://api.deepseek.com/v1",
            input=["text"],
            cost=ModelCost(input=0.27, output=1.1),
            context_window=64_000,
            max_tokens=8192,
        ),
        "openai/gpt-4o-mini": Model(
            id="gpt-4o-mini",
            name="GPT-4o mini",
            api="openai-completions",
            provider="openai",
            base_url="https://api.openai.com/v1",
            input=["text"],
            cost=ModelCost(input=0.15, output=0.6),
            context_window=128_000,
            max_tokens=16_384,
        ),
    }
    if model_spec not in presets:
        print(f"未知模型 {model_spec}，可选：{', '.join(presets)}", file=sys.stderr)
        return 2
    model = presets[model_spec]

    import os

    env_key = f"{model.provider.upper()}_API_KEY"
    api_key = os.environ.get(env_key)
    if not api_key:
        print(f"缺少 {env_key}：用 uv run --env-file .env 运行", file=sys.stderr)
        return 2

    # 非 tty 用内存终端（可 dump 帧内容）；tty 直接写真实终端。
    if sys.stdout.isatty():
        terminal: FakeTerminal | StdoutTerminal = StdoutTerminal()
        dump = False
    else:
        terminal = FakeTerminal(width, height)
        dump = True
    renderer = Renderer(terminal)
    body = Text("", padding_x=1, padding_y=0)
    loader = Loader("生成中…", padding_x=1, padding_y=0)
    root = Container([Text(f"== {model_spec} ==", padding_y=0), loader, body])
    renderer.render(root)

    provider = OpenAICompatProvider(OpenAICompatConfig(base_url=model.base_url, api_key=api_key))
    stream = provider.stream(
        model,
        TranscriptContext(
            messages=[UserMessage(timestamp=int(time.time() * 1000), content=prompt)]
        ),
        SimpleStreamOptions(max_tokens=512),
    )
    frames = 0
    text = ""
    async for event in stream:
        match event:
            case TextDeltaEvent(delta=delta):
                text += delta
                body.set_text(text)
                frames += 1
                if frames % 5 == 0:
                    loader.advance()
                renderer.render(root)
            case ErrorEvent():
                print(f"\n流式错误: {event.error.error_message}", file=sys.stderr)
            case DoneEvent():
                pass
    loader.set_message(f"done ({frames} 帧)")
    renderer.render(root)

    if dump:
        print("── 最终帧（strip ANSI） " + "─" * 30)
        for line in renderer.frame:
            print(f"|{strip_ansi(line).rstrip()}")
    message = await stream.result()
    usage = message.usage
    print(
        f"── {model_spec}: {frames} 帧, usage input={usage.input} output={usage.output},"
        f" cost=${usage.cost.total:.6f}"
    )
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="S20：最小差分渲染器演示（离线六幕 / --model 真实流式）"
    )
    parser.add_argument(
        "--model",
        default=None,
        help="真实流式演示：deepseek/deepseek-chat 或 openai/gpt-4o-mini（需要 .env 的 Key）",
    )
    parser.add_argument(
        "--prompt", default="用两句话解释什么是差分渲染。", help="真实流式的用户提示词"
    )
    parser.add_argument("--width", type=int, default=80, help="非 tty 终端宽度（默认 80）")
    parser.add_argument("--height", type=int, default=24, help="非 tty 终端高度（默认 24）")
    args = parser.parse_args()

    if args.model:
        return asyncio.run(run_stream(args.model, args.prompt, args.width, args.height))
    return run_offline()


if __name__ == "__main__":
    sys.exit(main())
