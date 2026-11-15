"""会话接线：write/edit 执行前留快照，bash 前后记工作区，回合边界开合。

这里驱动的是真实的 ``AgentSession`` + 真实的工具 + 脚本化模型，只有模型是假的。
"""

from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from braid_agent import Agent
from braid_ai import (
    EnvAuthResolver,
    FakeClock,
    FauxProvider,
    Model,
    ModelCost,
    Models,
    faux_message,
    faux_tool_call,
)
from braid_coding_agent.checkpoint import CheckpointSettings, CheckpointStore
from braid_coding_agent.compaction import CompactionSettings
from braid_coding_agent.messages import convert_to_llm
from braid_coding_agent.session import AgentSession, PromptBuilder, SessionManager
from braid_coding_agent.session.entries import CompactionEntry, SessionMessageEntry
from braid_coding_agent.tools import PROMPT_SNIPPETS, create_encoding_tools
from braid_coding_agent.tools.output_store import ToolOutputStore

T0 = 1_760_000_000_000
CHUNK = (4, 4)


def model() -> Model:
    return Model(
        id="faux-1",
        name="faux-1",
        api="faux",
        provider="faux",
        base_url="http://localhost:0",
        reasoning=False,
        input=["text"],
        cost=ModelCost(),
        context_window=128_000,
        max_tokens=4_096,
    )


def calls_tool(name: str, arguments: dict[str, Any], call_id: str = "call_1") -> Any:
    return faux_message([faux_tool_call(name, arguments, id=call_id)], stop_reason="toolUse")


@dataclass(slots=True)
class Harness:
    session: AgentSession
    store: CheckpointStore
    faux: FauxProvider
    root: Path


def build(
    tmp_path: Path,
    *,
    settings: CheckpointSettings | None = None,
    compaction: CompactionSettings | None = None,
) -> Harness:
    root = tmp_path / "work"
    root.mkdir()
    subprocess.run(("git", "init", "-q", "."), cwd=root, check=True)
    (root / "app.py").write_text("print('v1')\n", encoding="utf-8")
    clock = FakeClock(now=T0, monotonic=0)
    agent_model = model()
    faux = FauxProvider(chunk_size=CHUNK, clock=clock, models=(agent_model,))
    models = Models(auth=EnvAuthResolver({}))
    models.set_provider(faux)
    manager = SessionManager.create(str(root), str(tmp_path / "sessions"), clock=clock)
    tools = create_encoding_tools(
        str(root), output_store=ToolOutputStore(str(tmp_path / "outputs"))
    )
    builder = PromptBuilder(
        cwd=str(root),
        tools=tools,
        tool_snippets=dict(PROMPT_SNIPPETS),
        tool_guidelines={},
        clock=clock,
    )
    agent = Agent(
        stream_fn=models.stream, model=agent_model, clock=clock, convert_to_llm=convert_to_llm
    )
    store = CheckpointStore(
        cwd=str(root),
        session_dir=str(tmp_path / "sessions"),
        session_id=manager.get_session_id(),
        clock=clock,
        settings=settings if settings is not None else CheckpointSettings(),
    )
    session = AgentSession(
        agent=agent,
        session=manager,
        models=models,
        prompt_builder=builder,
        clock=clock,
        checkpoints=store,
        compaction_settings=compaction,
    )
    return Harness(session=session, store=store, faux=faux, root=root)


def respond(harness: Harness, *responses: object) -> None:
    harness.faux.set_responses(list(responses))  # type: ignore[arg-type]


async def test_write_turn_is_recorded_and_undoable(tmp_path: Path) -> None:
    harness = build(tmp_path)
    respond(
        harness,
        calls_tool("write", {"path": "notes.txt", "content": "hello\n"}),
        faux_message("写好了。"),
    )
    await harness.session.prompt("写一个文件")

    assert (harness.root / "notes.txt").exists()
    status = harness.store.status()
    assert status.turns == 1
    assert status.undoable == 1

    result = await harness.store.undo()
    assert result.applied
    assert not (harness.root / "notes.txt").exists()


async def test_edit_keeps_the_pre_image(tmp_path: Path) -> None:
    harness = build(tmp_path)
    respond(
        harness,
        calls_tool(
            "edit",
            {"path": "app.py", "edits": [{"oldText": "v1", "newText": "v2"}]},
        ),
        faux_message("改好了。"),
    )
    await harness.session.prompt("改一下 app.py")
    assert (harness.root / "app.py").read_text(encoding="utf-8") == "print('v2')\n"

    turn = harness.store.turns[-1]
    assert [change.path for change in turn.changes] == ["app.py"]
    assert turn.changes[0].before is not None
    assert turn.changes[0].after is not None
    assert turn.changes[0].before != turn.changes[0].after

    await harness.store.undo()
    assert (harness.root / "app.py").read_text(encoding="utf-8") == "print('v1')\n"


async def test_shell_side_effects_belong_to_the_turn(tmp_path: Path) -> None:
    harness = build(tmp_path)
    respond(
        harness,
        calls_tool("bash", {"command": "mkdir -p out && echo generated > out/gen.txt"}),
        faux_message("生成了。"),
    )
    await harness.session.prompt("生成一个文件")
    assert (harness.root / "out" / "gen.txt").exists()

    turn = harness.store.turns[-1]
    assert [change.path for change in turn.changes] == ["out/gen.txt"]
    await harness.store.undo()
    assert not (harness.root / "out" / "gen.txt").exists()


async def test_bash_that_changes_nothing_records_no_change(tmp_path: Path) -> None:
    harness = build(tmp_path)
    respond(
        harness,
        calls_tool("bash", {"command": "git status --short"}),
        faux_message("查过了。"),
    )
    await harness.session.prompt("看一眼状态")
    assert harness.store.turns == ()
    assert not (await harness.store.undo()).applied


async def test_turn_boundary_closes_on_failure(tmp_path: Path) -> None:
    """模型请求失败也要把回合合上，否则下一次 begin_turn 会撞上"已有一个打开的回合"。"""
    harness = build(tmp_path)
    respond(harness, faux_message("不应该被用到", stop_reason="error"))
    await harness.session.prompt("随便问问")
    assert harness.store.status().turns == 0
    # 第二个回合照常能开。
    respond(harness, faux_message("好"))
    await harness.session.prompt("再问一句")


async def test_unreadable_target_blocks_the_edit(tmp_path: Path) -> None:
    """快照拿不到就拒绝执行：一次改不动的编辑好过一次撤不回的编辑。"""
    harness = build(tmp_path)
    locked = harness.root / "locked.py"
    locked.write_text("secret\n", encoding="utf-8")
    os.chmod(locked, 0o000)
    try:
        respond(
            harness,
            calls_tool(
                "edit",
                {"path": "locked.py", "edits": [{"oldText": "secret", "newText": "leaked"}]},
            ),
            faux_message("改不了。"),
        )
        await harness.session.prompt("改一下 locked.py")
    finally:
        os.chmod(locked, 0o644)
    assert locked.read_text(encoding="utf-8") == "secret\n"
    results = [
        entry.message
        for entry in harness.session.session.get_entries()
        if isinstance(entry, SessionMessageEntry)
    ]
    assert any("检查点" in str(getattr(message, "content", "")) for message in results)


async def test_undo_survives_compaction(tmp_path: Path) -> None:
    """压缩只改对话的投影，检查点在另一条轴上，撤销照样能用。"""
    harness = build(
        tmp_path,
        compaction=CompactionSettings(enabled=True, reserve_tokens=1_000, keep_recent_tokens=100),
    )
    respond(
        harness,
        calls_tool("write", {"path": "notes.txt", "content": "hello\n"}),
        faux_message("写好了。"),
        # 切点落在回合中间时摘要请求分两次：前缀一次、主体一次。
        faux_message("摘要：用户让助手写了一个文件。"),
        faux_message("摘要：这一回合的前半段。"),
    )
    await harness.session.prompt("写一个文件" + "q" * 160)
    assert (harness.root / "notes.txt").exists()

    await harness.session.compact()
    entries = harness.session.session.get_entries()
    assert any(isinstance(entry, CompactionEntry) for entry in entries)

    result = await harness.store.undo()
    assert result.applied
    assert not (harness.root / "notes.txt").exists()


@pytest.mark.parametrize("tool_name", ["read", "grep", "ls"])
async def test_read_only_tools_do_not_open_a_checkpoint_record(
    tmp_path: Path, tool_name: str
) -> None:
    harness = build(tmp_path)
    arguments: dict[str, Any] = {"path": "."} if tool_name == "ls" else {"path": "app.py"}
    if tool_name == "grep":
        arguments = {"pattern": "v1", "path": "."}
    respond(harness, calls_tool(tool_name, arguments), faux_message("看过了。"))
    await harness.session.prompt("看一眼")
    assert harness.store.turns == ()
