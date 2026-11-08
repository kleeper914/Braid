"""S09 离线演示：会话树与持久化。

    uv run python examples/s09_session.py
    uv run python examples/s09_session.py --replay fixtures/sessions/basic.jsonl

不联网、不需要 API Key。默认模式演示六件事：

1. **追加即建树**：每次 append 都成为当前叶子的孩子，会话文件逐行生长；
2. **纯设置条目不落盘**：出现 user/assistant 消息之前文件不存在；
3. **分支**：move_to 拨回早前条目再追加，旧分支原样保留；
4. **压缩是投影**：compaction 条目替换模型上下文里的旧区间，原始条目一个不动；
5. **fork / clone**：把一条路径复制成新会话，parentSession 指回源文件；
6. **重载恢复**：从磁盘重新打开，条目、树、上下文、label 全部一致。

--replay 模式打开 fixtures/sessions/basic.jsonl（带压缩、分支摘要、custom、label
的完整样例），打印头、树与当前上下文投影。
"""

from __future__ import annotations

import argparse
import os

from pi_ai.types import (
    AssistantMessage,
    SystemMessage,
    TextContent,
    Usage,
    UserMessage,
)
from pi_ai.utils.clock import FakeClock
from pi_coding_agent.session import (
    BranchSummaryMessage,
    CompactionEntry,
    CompactionSummaryMessage,
    SessionManager,
    SessionMessageEntry,
    SessionTreeNode,
)

#: 演示输出目录（已被 .gitignore 排除）。
DEMO_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".scratch", "s09-demo"
)

#: 演示起点：2026-01-05T09:30:00.000Z。FakeClock 让输出完全确定。
START_MS = 1_767_605_400_000


def user_msg(text: str, timestamp: int) -> UserMessage:
    return UserMessage(timestamp=timestamp, content=text)


def assistant_msg(text: str, timestamp: int) -> AssistantMessage:
    return AssistantMessage(
        timestamp=timestamp,
        content=[TextContent(text=text)],
        api="openai-completions",
        provider="deepseek",
        model="deepseek-chat",
        usage=Usage(input=100, output=20, total_tokens=120),
        stop_reason="stop",
    )


def describe(manager: SessionManager) -> str:
    """打印当前叶子的上下文投影。"""
    context = manager.build_context()
    parts = []
    for message in context.messages:
        if isinstance(message, SystemMessage):
            parts.append("system")
        elif isinstance(message, (CompactionSummaryMessage, BranchSummaryMessage)):
            parts.append(f"{message.role}({message.summary[:12]}…)")
        else:
            content = message.content
            if isinstance(content, str):
                parts.append(f"{message.role}:{content}")
            else:
                text = "".join(block.text for block in content if isinstance(block, TextContent))
                parts.append(f"{message.role}:{text}")
    model = f"{context.model.provider}/{context.model.model_id}" if context.model else "无"
    return f"    模型={model} 思考级别={context.thinking_level}\n    上下文={' → '.join(parts)}"


def print_tree(manager: SessionManager) -> None:
    def walk(node: SessionTreeNode, depth: int) -> None:
        entry = node.entry
        label = f"  [label={node.label}]" if node.label else ""
        role = ""
        if isinstance(entry, SessionMessageEntry):
            role = f" ({entry.message.role})"
        elif isinstance(entry, CompactionEntry):
            role = " (compaction)"
        print(f"{'    ' * depth}{entry.id}{role}{label}")
        for child in node.children:
            walk(child, depth + 1)

    for root in manager.get_tree():
        walk(root, 0)


def run_demo() -> None:
    os.makedirs(DEMO_DIR, exist_ok=True)
    clock = FakeClock(now=START_MS)
    manager = SessionManager.create("/workspace/demo", DEMO_DIR, clock=clock)

    counter = {"n": 0}

    def advance() -> int:
        counter["n"] += 1
        clock.advance(1000)
        return clock.now_ms()

    print("== 1. 追加即建树（第一条 user 消息出现前文件不存在）")
    sys_id = manager.append_message(SystemMessage(timestamp=0, content="回答保持简短。"))
    print(
        f"    系统消息条目 {sys_id}，文件存在？{os.path.exists(manager.get_session_file() or '')}"
    )
    u1 = manager.append_message(user_msg("什么是会话树？", advance()))
    a1 = manager.append_message(
        assistant_msg("把对话存成一棵 JSONL 树，每条记录指向上一条。", advance())
    )
    session_file = manager.get_session_file()
    assert session_file is not None
    print(f"    会话文件：{os.path.relpath(session_file, os.path.dirname(DEMO_DIR))}")
    with open(session_file, encoding="utf-8") as handle:
        line_count = len(handle.read().splitlines())
    print(f"    文件行数：{line_count}")

    print("== 2. 分支：拨回用户消息，换一个问法")
    manager.move_to(u1)
    a1_alt = manager.append_message(assistant_msg("一种追加式 JSONL 树结构。", advance()))
    print(f"    u1 的孩子数：{len(manager.get_children(u1))}（旧分支 {a1} 仍在文件里）")
    print(describe(manager))

    print("== 3. 压缩：摘要替换旧区间，原始条目不动")
    manager.append_message(user_msg("继续：它如何支持分支？", advance()))
    manager.append_message(
        assistant_msg("每条记录有 id 和 parentId，拨回旧节点再追加即可。", advance())
    )
    compaction_id = manager.append_compaction(
        summary="讨论了会话树的定义与分支机制。", first_kept_entry_id=a1_alt, tokens_before=800
    )
    print(f"    压缩条目 {compaction_id}，条目总数={manager.get_entry_count()}（没有被删除的条目）")
    print(describe(manager))
    second = manager.build_context().messages[1]
    print(f"    压缩摘要角色={second.role}（旧区间只留摘要，系统消息折进检查点）")

    print("== 4. fork / clone")
    forked = manager.fork(a1_alt)
    forked_file = forked.get_session_file()
    assert forked_file is not None
    forked_header = forked.get_header()
    assert forked_header is not None
    print(f"    fork 的新文件：{os.path.relpath(forked_file, os.path.dirname(DEMO_DIR))}")
    print(f"    fork 头的 parentSession 指回源文件？{forked_header.parent_session == session_file}")
    print(f"    fork 保留条目：{[entry.id for entry in forked.get_entries()]}")
    cloned = manager.clone()
    cloned_header = cloned.get_header()
    assert cloned_header is not None
    print(
        f"    clone 的 parentSession 与 fork 一致？{cloned_header.parent_session == session_file}"
    )

    print("== 5. 重载恢复：磁盘 → 全新的 SessionManager")
    # 会话文件同一时刻只能有一个写入者（S30）：交接之前把锁放掉。进程退出时内核也
    # 会释放，这里显式放手是为了让示例在同一进程里演示"重启后重新打开"。
    manager.release_lock()
    resumed = SessionManager.open(session_file, clock=FakeClock(now=START_MS))
    print(f"    条目数一致？{resumed.get_entry_count() == manager.get_entry_count()}")
    print(f"    叶子一致？{resumed.leaf_id == manager.leaf_id}")
    resumed_ids = [node.entry.id for node in resumed.get_tree()]
    manager_ids = [node.entry.id for node in manager.get_tree()]
    print(f"    树一致？{resumed_ids == manager_ids}")
    print("    重载后的树：")
    print_tree(resumed)
    print(describe(resumed))


def run_replay(path: str) -> None:
    manager = SessionManager.open(path)
    header = manager.get_header()
    assert header is not None
    print(f"会话 id={header.id} version={header.version} cwd={header.cwd}")
    print(f"条目数={manager.get_entry_count()} 叶子={manager.leaf_id}")
    print("树：")
    print_tree(manager)
    print("当前叶子的上下文投影：")
    print(describe(manager))
    kept = [entry.id for entry in manager.build_context_entries()]
    print(f"压缩感知的活动条目链：{' → '.join(kept)}")


def main() -> int:
    parser = argparse.ArgumentParser(description="S09 会话树与持久化演示")
    parser.add_argument("--replay", help="打开一个会话 JSONL 文件并打印其树与上下文")
    args = parser.parse_args()
    if args.replay:
        run_replay(args.replay)
    else:
        run_demo()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
