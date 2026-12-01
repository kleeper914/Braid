"""子代理命令：``/agents``、``/tasks``、``/background`` 在 REPL 里的行为。"""

from __future__ import annotations

import asyncio
import io
from collections.abc import Sequence
from dataclasses import dataclass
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
from braid_ai.types import TextContent
from braid_coding_agent.messages import convert_to_llm
from braid_coding_agent.modes.repl import Repl, ReplOptions
from braid_coding_agent.modes.repl_commands import parse_slash_command
from braid_coding_agent.permissions.engine import PermissionEngine, PermissionSettings
from braid_coding_agent.render import RenderStyle, StreamRenderer
from braid_coding_agent.session import AgentSession, PromptBuilder, SessionManager
from braid_coding_agent.subagents.definitions import BUILTIN_SPECS
from braid_coding_agent.subagents.runtime import SpawnRequest, SubagentRuntime
from braid_coding_agent.subagents.settings import SubagentSettings

T0 = 1_760_000_000_000


@dataclass(slots=True)
class ScriptedInput:
    lines: list[str]

    async def read_line(self, prompt: str) -> str | None:
        del prompt
        await asyncio.sleep(0)
        return self.lines.pop(0) if self.lines else None

    def close(self) -> None:
        pass


def model() -> Model:
    return Model(
        id="faux-1",
        name="faux-1",
        api="faux",
        provider="faux",
        base_url="http://localhost:0",
        reasoning=True,
        thinking_levels=("off", "low", "medium", "high"),
        input=["text"],
        cost=ModelCost(),
        context_window=128_000,
        max_tokens=4096,
    )


def make_session(
    target: SessionManager, models: Models, clock: FakeClock, prompt: str = ""
) -> AgentSession:
    selected = models.get_model("faux", "faux-1")
    assert selected is not None
    builder = PromptBuilder(
        cwd=target.get_cwd(),
        tools=[],
        tool_snippets={},
        tool_guidelines={},
        custom_prompt=prompt,
        clock=clock,
    )
    agent = Agent(
        stream_fn=models.stream,
        model=selected,
        clock=clock,
        convert_to_llm=convert_to_llm,
    )
    return AgentSession(
        agent=agent,
        session=target,
        models=models,
        prompt_builder=builder,
        clock=clock,
        permission_engine=PermissionEngine(
            settings=PermissionSettings(mode="full", default="allow"),
            cwd=target.get_cwd(),
        ),
    )


class Harness:
    """一套 REPL 会话与子代理运行时，共享同一个 faux provider 与时钟。"""

    def __init__(self, workdir: Path, responses: Sequence[str]) -> None:
        self.workdir = workdir
        self.clock = FakeClock(now=T0, monotonic=0)
        self.faux = FauxProvider(chunk_size=(4, 4), clock=self.clock)
        self.faux.set_responses([faux_message([TextContent(text=text)]) for text in responses])
        self.models = Models(auth=EnvAuthResolver({}))
        self.models.set_provider(self.faux)
        manager = SessionManager.create(str(workdir), str(workdir / "sessions"), clock=self.clock)
        self.session = make_session(manager, self.models, self.clock)
        self.children: list[AgentSession] = []
        self.runtime = SubagentRuntime(
            settings=SubagentSettings(),
            specs=BUILTIN_SPECS,
            spawn=self._spawn,
            worktree_root=str(workdir / "worktrees"),
            parent_cwd=str(workdir),
            agent_dir=str(workdir / "global"),
            clock=self.clock,
        )
        self.out = io.StringIO()
        renderer = StreamRenderer(self.out, style=RenderStyle(width=100, color=False), live=False)
        self.repl = Repl(
            session=self.session,
            build_session=lambda target: make_session(target, self.models, self.clock),
            models=self.models,
            input=ScriptedInput([]),
            output=self.out,
            renderer=renderer,
            options=ReplOptions(width=100, color=False, banner=False),
            clock=self.clock,
            subagents=self.runtime,
        )

    def _spawn(self, request: SpawnRequest) -> AgentSession:
        target = request.fork or SessionManager.create(
            request.cwd,
            request.session_dir,
            parent_session=request.parent_session_file,
            clock=self.clock,
        )
        session = make_session(target, self.models, self.clock, prompt=request.spec.system_prompt)
        self.children.append(session)
        return session


async def run_command(harness: Harness, text: str) -> None:
    command = parse_slash_command(text)
    assert command is not None
    await harness.repl._handle_command(command)


async def test_agents_create_writes_a_template_and_reload_finds_it(tmp_path: Path) -> None:
    workdir = tmp_path / "project"
    workdir.mkdir()
    harness = Harness(workdir, ["你好，我在。"])

    await run_command(harness, "/agents create reviewer")
    path = workdir / ".braid" / "agents" / "reviewer.md"
    assert path.is_file()
    assert "name: reviewer" in path.read_text(encoding="utf-8")

    await run_command(harness, "/agents reload")
    assert "reviewer" in [spec.name for spec in harness.runtime.specs()]
    assert "已重新扫描子代理定义" in harness.out.getvalue()


async def test_agents_create_refuses_to_overwrite(tmp_path: Path) -> None:
    workdir = tmp_path / "project"
    workdir.mkdir()
    harness = Harness(workdir, [])

    await run_command(harness, "/agents create reviewer")
    await run_command(harness, "/agents create reviewer")

    assert "已经存在" in harness.out.getvalue()


async def test_tasks_show_cancel_and_clear(tmp_path: Path) -> None:
    workdir = tmp_path / "project"
    workdir.mkdir()
    harness = Harness(workdir, [])
    task = harness.runtime.registry.create(
        agent="general", prompt="慢任务", background=True, depth=1, cwd=str(workdir)
    )
    handle = asyncio.create_task(asyncio.sleep(30))
    harness.runtime.registry.attach(task.id, handle)

    await run_command(harness, "/tasks")
    assert task.id in harness.out.getvalue()
    assert "正在运行" not in harness.out.getvalue()

    await run_command(harness, f"/tasks cancel {task.id}")
    assert f"已取消任务 {task.id}" in harness.out.getvalue()
    await asyncio.gather(handle, return_exceptions=True)

    await run_command(harness, f"/tasks show {task.id}")
    assert "状态 cancelled" in harness.out.getvalue()

    await run_command(harness, "/tasks clear")
    assert "已清理 1 条已结束的任务" in harness.out.getvalue()
    assert harness.runtime.registry.get(task.id) is None


async def test_tasks_send_reports_a_finished_task(tmp_path: Path) -> None:
    workdir = tmp_path / "project"
    workdir.mkdir()
    harness = Harness(workdir, [])
    task = harness.runtime.registry.create(
        agent="general", prompt="完成", background=True, depth=1, cwd=str(workdir)
    )
    harness.runtime.registry.finish(task.id, status="completed", summary="完成")

    await run_command(harness, f"/tasks send {task.id} 继续")

    assert "不能再发送消息" in harness.out.getvalue()


async def test_background_clones_the_session_and_queues_the_result(tmp_path: Path) -> None:
    workdir = tmp_path / "project"
    workdir.mkdir()
    harness = Harness(workdir, ["你好，我在。", "后台完成。"])
    await harness.repl._turn("你好")

    await run_command(harness, "/background 继续做完")

    task = harness.runtime.registry.get("task-1")
    assert task is not None
    handle = harness.runtime.registry.handle(task.id)
    assert handle is not None
    await handle

    assert task.status == "completed"
    assert task.summary == "后台完成。"
    assert task.session_file is not None
    transcript = Path(task.session_file).read_text(encoding="utf-8")
    assert "你好" in transcript
    assert "继续做完" in transcript
    assert harness.session.agent.has_queued_messages()  # 结果已排进主会话
    assert "后台会话 task-1 已启动" in harness.out.getvalue()


async def test_background_requires_a_description(tmp_path: Path) -> None:
    workdir = tmp_path / "project"
    workdir.mkdir()
    harness = Harness(workdir, [])

    await run_command(harness, "/background")

    assert "用法：/background" in harness.out.getvalue()
