"""``/memory`` 在行式 REPL 里真正执行增删改查。"""

from __future__ import annotations

import hashlib
import io
import re
from pathlib import Path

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
from braid_coding_agent.memory import (
    MemoryAccess,
    MemoryContext,
    MemoryOptions,
    build_memory_store,
)
from braid_coding_agent.memory.durable_adapter import CoreMemoryRepository
from braid_coding_agent.messages import convert_to_llm
from braid_coding_agent.modes.repl import Repl, ReplOptions
from braid_coding_agent.modes.repl_commands import parse_slash_command
from braid_coding_agent.render import RenderStyle, StreamRenderer
from braid_coding_agent.session import AgentSession, PromptBuilder, SessionManager
from braid_durable import (
    AgentIdentity,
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


class ScriptedInput:
    async def read_line(self, prompt: str) -> str | None:
        del prompt
        return None

    def close(self) -> None:
        pass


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
        max_tokens=4096,
    )


def build_repl(tmp_path: Path) -> tuple[Repl, io.StringIO, MemoryContext]:
    clock = FakeClock(now=T0, monotonic=0)
    selected = model()
    faux = FauxProvider(chunk_size=(4, 4), clock=clock, models=(selected,))
    faux.set_responses([faux_message("回答") for _ in range(4)])
    models = Models(auth=EnvAuthResolver({}))
    models.set_provider(faux)
    manager = SessionManager.in_memory(str(tmp_path / "workspace"), clock=clock)
    builder = PromptBuilder(
        cwd=str(tmp_path / "workspace"),
        tools=[],
        tool_snippets={},
        tool_guidelines={},
        clock=clock,
    )
    project = tmp_path / "workspace"
    store = build_memory_store(
        options=MemoryOptions(
            enabled=True,
            agent_dir=tmp_path / "agent",
            project_root=project,
            project_dir=project / ".braid" / "memory",
        ),
        session_id=manager.get_session_id(),
        session_dir=tmp_path / "agent" / "memory" / "sessions" / manager.get_session_id(),
        access=MemoryAccess(scopes=("user", "project", "session"), writable=True),
        clock=clock,
    )
    memory = MemoryContext(
        store,
        durable_database=tmp_path / "agent" / "durable" / "memory.db",
        project_root=project,
    )
    agent = Agent(
        stream_fn=models.stream,
        model=selected,
        clock=clock,
        convert_to_llm=convert_to_llm,
    )
    session = AgentSession(
        agent=agent,
        session=manager,
        models=models,
        prompt_builder=builder,
        clock=clock,
        memory=memory,
    )
    out = io.StringIO()
    renderer = StreamRenderer(out, style=RenderStyle(width=100, color=False), live=False)
    repl = Repl(
        session=session,
        build_session=lambda target: session,
        models=models,
        input=ScriptedInput(),
        output=out,
        renderer=renderer,
        options=ReplOptions(width=100, color=False, banner=False),
        clock=clock,
    )
    return repl, out, memory


async def run(repl: Repl, text: str) -> None:
    await repl._handle_command(parse_slash_command(text))


async def test_memory_command_executes_crud(tmp_path: Path) -> None:
    repl, out, memory = build_repl(tmp_path)

    await run(repl, "/memory")
    assert "可用范围" in out.getvalue()

    await run(repl, "/memory add project preference 用户偏好中文 --tags 语言 --importance 0.9")
    entries = memory.store.list_entries("project")
    assert len(entries) == 1
    item = entries[0]
    assert item.content == "用户偏好中文"
    assert item.tags == ("语言",)

    await run(repl, "/memory list project")
    assert item.id in out.getvalue()

    await run(repl, f"/memory show {item.id}")
    assert "用户偏好中文" in out.getvalue()

    await run(repl, "/memory search 中文")
    assert item.id in out.getvalue()

    await run(repl, f"/memory edit {item.id} 用户偏好简体中文")
    assert memory.store.get(item.id).content == "用户偏好简体中文"

    await run(repl, "/memory scope")
    assert "记忆范围" in out.getvalue()

    await run(repl, "/memory reload")
    assert "已重新加载 1 条记忆" in out.getvalue()

    await run(repl, f"/memory delete {item.id} --yes")
    assert memory.store.list_entries("project") == []


async def test_memory_command_without_store_explains(tmp_path: Path) -> None:
    repl, out, _ = build_repl(tmp_path)
    repl._session._memory = None  # pyright: ignore[reportPrivateUsage]

    await run(repl, "/memory")

    assert "没有装配 Core Memory" in out.getvalue()


async def test_context_command_shows_memory_usage(tmp_path: Path) -> None:
    repl, out, memory = build_repl(tmp_path)
    memory.store.add(
        content="项目使用 Ruff 检查代码",
        kind="fact",
        scope="project",
        importance=0.9,
    )
    await repl._session.prompt("Ruff 怎么用")
    out.seek(0)
    out.truncate(0)

    await run(repl, "/context")

    text = out.getvalue()
    assert "记忆：用户 0 · 项目 1 · 会话 0" in text
    assert "注入：1 条" in text
    assert "记忆" in text


async def test_durable_commands_review_and_apply_proposal(tmp_path: Path) -> None:
    repl, out, memory = build_repl(tmp_path)
    clock = StepClock()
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
        repository=CoreMemoryRepository(memory.store),
        extractor=FixedExtractor(draft),
        project_id=hashlib.sha256(str(tmp_path / "workspace").encode("utf-8")).hexdigest()[:16],
        session_id=memory.store.session_id,
        scopes=("user", "project", "session"),
        clock=clock,
    )
    conversation = Conversation(
        conversation_id="conv-1",
        turns=(
            ConversationTurn(
                turn_id="turn-1",
                role="user",
                content="我们团队每周五进行代码评审",
                timestamp=T0,
            ),
        ),
    )
    outcome = await durable.extract(conversation, scope="project")
    proposal = await durable.consolidate(candidate_ids=(outcome.candidates[0].id,))

    await run(repl, "/memory candidates project")
    assert outcome.candidates[0].id in out.getvalue()
    assert "团队每周五进行代码评审" in out.getvalue()

    await run(repl, f"/memory extraction {outcome.extraction.id}")
    assert f"提取 {outcome.extraction.id}" in out.getvalue()
    assert "来源可用：是" in out.getvalue()

    await run(repl, f"/memory proposal {proposal.proposal.id}")
    assert "整合提案" in out.getvalue()
    assert "团队每周五进行代码评审" in out.getvalue()

    await run(repl, f"/memory approve {proposal.proposal.id}")
    entries = memory.store.list_entries("project")
    assert len(entries) == 1
    assert entries[0].content == "团队每周五进行代码评审"

    await run(repl, f"/memory edit {entries[0].id} 团队每周六进行代码评审")
    assert "已更新记忆" in out.getvalue()

    await run(repl, f"/memory history {entries[0].id}")
    assert "extracted" in out.getvalue()
    assert "applied" in out.getvalue()
    assert "update" in out.getvalue()

    await run(repl, "/memory stats project")
    assert "Durable 记忆统计" in out.getvalue()
    assert "待处理冲突：0" in out.getvalue()

    await run(repl, f"/memory delete {entries[0].id} --yes")
    assert "已永久删除记忆" in out.getvalue()
    await run(repl, f"/memory delete {entries[0].id} --yes")
    assert out.getvalue().count("已永久删除记忆") == 2
    assert memory.store.list_entries("project") == []


async def test_durable_command_without_memory_context_explains(tmp_path: Path) -> None:
    repl, out, _ = build_repl(tmp_path)
    repl._session._memory = None  # pyright: ignore[reportPrivateUsage]

    await run(repl, "/memory stats")

    assert "没有装配 Core Memory" in out.getvalue()


async def test_phase4_management_commands(tmp_path: Path) -> None:
    repl, out, _ = build_repl(tmp_path)

    await run(repl, "/memory automation status")
    assert "记忆自动化" in out.getvalue()
    assert "自动化关闭" in out.getvalue()

    await run(repl, "/memory automation pause")
    assert "自动化已暂停" in out.getvalue()
    await run(repl, "/memory automation resume")
    assert "自动化已恢复" in out.getvalue()
    await run(repl, "/memory automation history")
    assert "自动化任务" in out.getvalue()
    await run(repl, "/memory automation run")
    assert "没有可执行的任务" in out.getvalue()

    await run(repl, "/memory policy show")
    assert "自动化策略" in out.getvalue()
    await run(repl, "/memory policy list")
    assert "allowed_kinds" in out.getvalue()
    await run(repl, "/memory policy validate")
    assert "策略有效" in out.getvalue()
    await run(repl, "/memory quality")
    assert "记忆质量指标" in out.getvalue()

    await run(repl, "/memory sharing grant subagent sub-2 project read,search")
    match = re.search(r"grant-[a-z0-9]+", out.getvalue())
    assert match is not None
    grant_id = match.group(0)
    await run(repl, "/memory sharing list")
    assert "sub-2" in out.getvalue()
    await run(repl, "/memory sharing status")
    assert "权限：" in out.getvalue()
    await run(repl, f"/memory sharing revoke {grant_id} 任务结束")
    assert "已撤销共享授权" in out.getvalue()

    manager = repl._session.memory._durable_manager()  # pyright: ignore[reportPrivateUsage]
    manager.grant(
        grantee_id="sub-1",
        grantee_kind="subagent",
        scope="project",
        permissions=("read", "contribute"),
    )
    contribution = manager.contribute(
        identity=AgentIdentity.subagent(
            "sub-1",
            parent_id="main-1",
            session_id=None,
        ),
        content="项目使用 uv 管理依赖",
        kind="fact",
        scope="project",
        evidence=(Evidence(turn_id="turn-1", quote="项目使用 uv 管理依赖"),),
    ).contribution
    await run(repl, "/memory contributions")
    assert contribution.id in out.getvalue()
    await run(repl, f"/memory contributions show {contribution.id}")
    assert "提交者 sub-1" in out.getvalue()

    await run(repl, "/memory curator schedule project")
    assert "已排队 Curator 任务" in out.getvalue()
    await run(repl, "/memory automation run")
    assert "curator succeeded" in out.getvalue()
    await run(repl, "/memory curator status")
    assert "Curator cur-" in out.getvalue()
    await run(repl, "/memory curator history")
    assert "Curator 运行记录" in out.getvalue()
