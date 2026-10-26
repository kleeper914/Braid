"""S01 离线演示：把 Pi 的消息 JSON 读进 Python 对象，再原样写回。

    uv run python examples/s01_wire.py                    # 跑全部 fixture
    uv run python examples/s01_wire.py --fixture assistant_tool_call.json
    uv run python examples/s01_wire.py --show system_prompt_sections.json

不联网、不调用模型：这一片只验证"协议形状能不能无损穿过 Python"。
最后一段演示系统消息重放——把 ``content`` 和 ``sections`` 渲染成模型看到的提示词。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from pi_ai import (
    AssistantMessage,
    Message,
    SystemMessage,
    ToolResultMessage,
    UserMessage,
    content_text,
    message_from_wire,
    message_to_wire,
    system_message_text,
)

FIXTURE_DIR = Path(__file__).resolve().parents[1] / "fixtures" / "messages"


def summarize(message: Message) -> str:
    """一句话描述这条消息，用于表格输出。"""
    match message:
        case SystemMessage():
            sections = ",".join((message.sections or {}).keys()) or "-"
            tools = len(message.tools_added or [])
            return f"system  sections=[{sections}] toolsAdded={tools}"
        case UserMessage():
            kind = "str" if isinstance(message.content, str) else f"blocks({len(message.content)})"
            return f"user    content={kind} text={content_text(message.content)[:40]!r}"
        case AssistantMessage():
            kinds = ",".join(block.type for block in message.content) or "-"
            return f"assistant stop={message.stop_reason} blocks=[{kinds}] model={message.model}"
        case ToolResultMessage():
            flag = "error" if message.is_error else "ok"
            return (
                f"tool    {message.tool_name} ({flag}) text={content_text(message.content)[:40]!r}"
            )


def check(path: Path) -> bool:
    raw: object = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        print(f"{path.name}: 不是 JSON 对象")
        return False
    message = message_from_wire(raw)
    wire = message_to_wire(message)
    ok = wire == raw
    mark = "ok  " if ok else "DIFF"
    print(f"{mark} {path.name:34} {summarize(message)}")
    if not ok:
        print(f"     原: {json.dumps(raw, ensure_ascii=False, sort_keys=True)}")
        print(f"     回: {json.dumps(wire, ensure_ascii=False, sort_keys=True)}")
    return ok


def show(path: Path) -> None:
    raw: object = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise SystemExit(f"{path.name} 不是 JSON 对象")
    message = message_from_wire(raw)
    print(json.dumps(message_to_wire(message), indent=2, ensure_ascii=False))
    if isinstance(message, SystemMessage):
        print("\n--- 重放为提示词（content + sections）---")
        print(system_message_text(message))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="消息 JSON 往返演示（离线）")
    parser.add_argument("--fixture", help="只跑一个 fixture（文件名）")
    parser.add_argument("--show", help="读入后打印 wire 结构；系统消息还会打印重放结果")
    args = parser.parse_args(argv)

    if args.show:
        show(FIXTURE_DIR / args.show)
        return 0

    paths = [FIXTURE_DIR / args.fixture] if args.fixture else sorted(FIXTURE_DIR.glob("*.json"))
    results = [check(path) for path in paths]
    passed = sum(results)
    print(f"\n{passed}/{len(results)} 份 fixture 往返结构相等")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
