"""TUI 的高级记忆命令：查看候选、批准提案与统计。"""

from __future__ import annotations

import hashlib
from pathlib import Path

from prompt_toolkit.output import DummyOutput
from tui_helpers import build_tui

from braid_coding_agent.memory import (
    MemoryAccess,
    MemoryContext,
    MemoryOptions,
    build_memory_store,
)
from braid_coding_agent.memory.durable_adapter import CoreMemoryRepository
from braid_coding_agent.modes.tui import Tui
from braid_coding_agent.modes.tui_model import parse_tui_command
from braid_durable import (
    CandidateDraft,
    Conversation,
    ConversationTurn,
    DurableDatabase,
    DurableMemoryManager,
    Evidence,
    ExtractionRequest,
    ExtractionResponse,
)

T0 = 1_760_000_000_000


class StepClock:
    def __init__(self, now: int = T0) -> None:
        self._now = now

    def now_ms(self) -> int:
        self._now += 1
        return self._now


class FixedExtractor:
    name = "fixed"

    def __init__(self, draft: CandidateDraft) -> None:
        self.draft = draft

    async def extract(self, request: ExtractionRequest) -> ExtractionResponse:
        del request
        return ExtractionResponse(candidates=(self.draft,))


def transcript_text(tui: Tui) -> str:
    return "\n".join(entry.text for entry in tui.model.snapshot().transcript)


async def test_tui_durable_commands_show_and_apply_proposal(tmp_path: Path) -> None:
    clock = StepClock()
    project = tmp_path / "workspace"
    store = build_memory_store(
        options=MemoryOptions(
            enabled=True,
            agent_dir=tmp_path / "agent",
            project_root=project,
            project_dir=project / ".braid" / "memory",
        ),
        session_id="session-1",
        session_dir=tmp_path / "agent" / "sessions" / "session-1" / "memory",
        access=MemoryAccess(scopes=("user", "project", "session"), writable=True),
        clock=clock,
    )
    memory = MemoryContext(
        store,
        durable_database=tmp_path / "agent" / "durable" / "memory.db",
        project_root=project,
    )
    draft = CandidateDraft(
        content="团队每周五进行代码评审",
        kind="workflow",
        scope="project",
        importance=0.8,
        confidence=0.9,
        source_kind="user",
        evidence=(
            Evidence(
                turn_id="turn-1",
                quote="我们团队每周五进行代码评审",
            ),
        ),
    )
    durable = DurableMemoryManager(
        database=DurableDatabase(tmp_path / "agent" / "durable" / "memory.db"),
        repository=CoreMemoryRepository(store),
        extractor=FixedExtractor(draft),
        project_id=hashlib.sha256(str(project).encode("utf-8")).hexdigest()[:16],
        session_id=store.session_id,
        scopes=("user", "project", "session"),
        clock=clock,
    )
    outcome = await durable.extract(
        Conversation(
            conversation_id="conv-1",
            turns=(
                ConversationTurn(
                    turn_id="turn-1",
                    role="user",
                    content="我们团队每周五进行代码评审",
                    timestamp=T0,
                ),
            ),
        ),
        scope="project",
    )
    proposal = await durable.consolidate(candidate_ids=(outcome.candidates[0].id,))
    tui = build_tui(DummyOutput(), memory=memory)
    tui.build_application()

    await tui._handle_command(parse_tui_command("/memory candidates project"))
    assert outcome.candidates[0].id in transcript_text(tui)
    assert "团队每周五进行代码评审" in transcript_text(tui)

    await tui._handle_command(parse_tui_command(f"/memory approve {proposal.proposal.id}"))
    entries = store.list_entries("project")
    assert len(entries) == 1
    assert entries[0].content == "团队每周五进行代码评审"
    assert "执行结果" in transcript_text(tui)

    await tui._handle_command(parse_tui_command("/memory stats project"))
    assert "Durable 记忆统计" in transcript_text(tui)
    assert "生命周期" in transcript_text(tui)

    memory_id = entries[0].id
    await tui._handle_command(parse_tui_command("/memory search 代码评审"))
    assert memory_id in transcript_text(tui)

    await tui._handle_command(parse_tui_command(f"/memory edit {memory_id} 团队每周六进行代码评审"))
    assert "已更新记忆" in transcript_text(tui)

    await tui._handle_command(parse_tui_command(f"/memory archive {memory_id} 项目结束"))
    assert "已归档记忆" in transcript_text(tui)
    await tui._handle_command(parse_tui_command("/memory search 代码评审"))
    assert "没有匹配" in transcript_text(tui)

    await tui._handle_command(parse_tui_command(f"/memory history {memory_id}"))
    assert "版本：" in transcript_text(tui)
    assert "update" in transcript_text(tui)
    assert "archive" in transcript_text(tui)

    await tui._handle_command(parse_tui_command(f"/memory restore {memory_id} 项目恢复"))
    assert "已恢复记忆" in transcript_text(tui)

    await tui._handle_command(parse_tui_command("/memory rebuild-index"))
    assert "检索索引重建" in transcript_text(tui)

    await tui._handle_command(parse_tui_command("/memory maintenance"))
    assert "记忆生命周期维护" in transcript_text(tui)

    await tui._handle_command(parse_tui_command(f"/memory delete {memory_id} --yes"))
    assert "已永久删除记忆" in transcript_text(tui)
    assert store.list_entries("project") == []
