"""子代理运行时：独立会话、用量隔离、权限拒绝、深度限制、失败与工作树并行。"""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path
from typing import Any

import pytest

from braid_agent.agent import Agent, default_convert_to_llm
from braid_ai.models import Models
from braid_ai.providers.faux import FauxProvider, FauxResponse, faux_message, faux_tool_call
from braid_ai.utils.clock import FakeClock
from braid_coding_agent.memory import MemoryContext, MemoryOptions, build_session_memory
from braid_coding_agent.permissions.engine import PermissionEngine, PermissionSettings
from braid_coding_agent.permissions.model import PermissionMode, PermissionRestriction
from braid_coding_agent.session.agent_session import AgentSession, PromptBuilder
from braid_coding_agent.session.manager import SessionManager
from braid_coding_agent.subagents.definitions import BUILTIN_SPECS
from braid_coding_agent.subagents.registry import SubagentTask
from braid_coding_agent.subagents.runtime import SpawnRequest, SubagentRuntime
from braid_coding_agent.subagents.settings import SubagentSettings, SubagentSpec
from braid_coding_agent.tools import PROMPT_GUIDELINES, PROMPT_SNIPPETS, create_encoding_tools
from braid_coding_agent.tools.output_store import ToolOutputStore

CLOCK_NOW = 1760000000000


def git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True)


def repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    git(path, "init", "-q")
    git(path, "config", "user.email", "braid@example.com")
    git(path, "config", "user.name", "Braid Tests")
    (path / "README.md").write_text("# demo\n", encoding="utf-8")
    git(path, "add", "-A")
    git(path, "commit", "-q", "-m", "initial")
    return path


class ChildHarness:
    """用真实的 AgentSession 造子代理，脚本来自各自的 faux provider。"""

    def __init__(
        self,
        tmp: Path,
        scripts: dict[str, list[FauxResponse]] | None = None,
        *,
        chunk_delay_ms: float = 0,
    ) -> None:
        self.tmp = tmp
        self.scripts = scripts or {}
        self.chunk_delay_ms = chunk_delay_ms
        self.children: list[AgentSession] = []
        self.spawned: list[SpawnRequest] = []

    def spawn(self, request: SpawnRequest) -> AgentSession:
        self.spawned.append(request)
        clock = FakeClock(now=CLOCK_NOW, monotonic=0)
        faux = FauxProvider(chunk_size=(4, 4), clock=clock, chunk_delay_ms=self.chunk_delay_ms)
        steps = self.scripts.get(request.task_id, [faux_message("认证逻辑在 auth/login.py。")])
        faux.set_responses(steps)
        models = Models()
        models.set_provider(faux)
        manager = request.fork or SessionManager.create(
            request.cwd,
            str(self.tmp / "sessions" / request.task_id),
            parent_session=request.parent_session_file,
            clock=clock,
        )
        store = ToolOutputStore.for_session(manager, memory_root=str(self.tmp / "outputs"))
        allowed = request.spec.tools
        tools = [
            tool
            for tool in create_encoding_tools(request.cwd, output_store=store)
            if allowed is None or tool.name in allowed
        ]
        builder = PromptBuilder(
            cwd=request.cwd,
            tools=tools,
            tool_snippets={name: PROMPT_SNIPPETS[name] for name in PROMPT_SNIPPETS},
            tool_guidelines={name: PROMPT_GUIDELINES[name] for name in PROMPT_GUIDELINES},
            custom_prompt=request.spec.system_prompt,
            clock=clock,
        )
        memory: MemoryContext | None = None
        if request.memory_parent is not None:
            project = self.tmp / "project"
            memory = build_session_memory(
                options=MemoryOptions(
                    enabled=True,
                    agent_dir=self.tmp / "agent",
                    project_root=project,
                    project_dir=project / ".braid" / "memory",
                ),
                session_id=manager.get_session_id(),
                session_dir=self.tmp / "sessions" / request.task_id / "memory",
                requested=request.spec.memory,
                parent=request.memory_parent,
                clock=clock,
            )
        agent = Agent(
            stream_fn=models.stream,
            model=faux.get_model(),
            clock=clock,
            convert_to_llm=default_convert_to_llm,
            max_turns=request.spec.max_turns,
        )
        session = AgentSession(
            agent=agent,
            session=manager,
            models=models,
            prompt_builder=builder,
            clock=clock,
            effort=request.effort,
            permission_engine=PermissionEngine(
                settings=PermissionSettings(
                    mode=request.spec.permission_mode or "full",
                    restriction=request.spec.restriction or "normal",
                    default="allow",
                ),
                cwd=request.cwd,
            ),
            memory=memory,
        )
        self.children.append(session)
        return session

    def failing_spawn(self, request: SpawnRequest) -> AgentSession:
        raise RuntimeError(f"无法装配子代理 {request.spec.name}: git 不可用")


def make_runtime(
    tmp: Path,
    harness: ChildHarness,
    *,
    settings: SubagentSettings | None = None,
    specs: tuple[SubagentSpec, ...] = BUILTIN_SPECS,
    parent_cwd: Path | None = None,
) -> SubagentRuntime:
    return SubagentRuntime(
        settings=settings or SubagentSettings(),
        specs=specs,
        spawn=harness.spawn,
        worktree_root=str(tmp / "worktrees"),
        parent_cwd=str(parent_cwd or tmp / "project"),
        clock=FakeClock(now=CLOCK_NOW, monotonic=0),
    )


def text_of(result: Any) -> str:
    return "".join(getattr(block, "text", "") for block in result.content)


def parent_with_memory(tmp_path: Path) -> tuple[AgentSession, MemoryContext]:
    clock = FakeClock(now=CLOCK_NOW, monotonic=0)
    faux = FauxProvider(chunk_size=(4, 4), clock=clock)
    models = Models()
    models.set_provider(faux)
    project = tmp_path / "project"
    project.mkdir(exist_ok=True)
    manager = SessionManager.in_memory(str(project), clock=clock)
    builder = PromptBuilder(
        cwd=str(project),
        tools=[],
        tool_snippets={},
        tool_guidelines={},
        clock=clock,
    )
    memory = build_session_memory(
        options=MemoryOptions(
            enabled=True,
            agent_dir=tmp_path / "agent",
            project_root=project,
            project_dir=project / ".braid" / "memory",
        ),
        session_id=manager.get_session_id(),
        session_dir=tmp_path / "parent-memory",
        requested=None,
        parent=None,
        clock=clock,
    )
    assert memory is not None
    agent = Agent(
        stream_fn=models.stream,
        model=faux.get_model(),
        clock=clock,
        convert_to_llm=default_convert_to_llm,
    )
    session = AgentSession(
        agent=agent,
        session=manager,
        models=models,
        prompt_builder=builder,
        clock=clock,
        memory=memory,
    )
    return session, memory


async def test_sync_task_returns_a_summary_in_one_tool_result(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    harness = ChildHarness(tmp_path)
    runtime = make_runtime(tmp_path, harness, parent_cwd=project)
    owner = runtime.new_owner(depth=0)

    result = await runtime.execute(
        agent="explore", prompt="找认证代码", background=False, owner=owner, signal=None
    )

    assert result.is_error is False
    assert "认证逻辑在 auth/login.py" in text_of(result)
    assert result.content and len(result.content) == 1
    assert "task-1" in text_of(result)
    assert result.usage is None  # 子代理的账单不写进父会话的 toolResult
    details = result.details
    assert isinstance(details, dict)
    assert details["status"] == "completed"
    assert details["agent"] == "explore"
    assert details["depth"] == 1
    usage = details["usage"]
    assert isinstance(usage, dict)
    assert int(str(usage["totalTokens"])) > 0
    assert details["costUsd"] == 0.0

    task = runtime.registry.get("task-1")
    assert task is not None
    assert task.session_file is not None
    assert Path(task.session_file).is_file()  # 独立会话文件真实落盘
    assert "auth/login.py" in Path(task.session_file).read_text(encoding="utf-8")
    assert harness.children[0].session.get_session_file() == task.session_file
    assert harness.children[0].is_disposed  # 子会话已经收尾


async def test_child_memory_scope_is_limited_and_read_only(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    harness = ChildHarness(tmp_path)
    spec = SubagentSpec(
        name="scoped",
        description="按项目记忆回答",
        system_prompt="只读项目记忆。",
        tools=(),
        memory="project",
    )
    runtime = make_runtime(tmp_path, harness, specs=(spec,), parent_cwd=project)
    parent, memory = parent_with_memory(tmp_path)
    memory.store.add(content="用户偏好中文", kind="preference", scope="user")
    project_item = memory.store.add(content="项目使用 Ruff", kind="fact", scope="project")
    memory.store.add(content="本次只讨论 Memory", kind="decision", scope="session")
    owner = runtime.new_owner(depth=0)
    owner.session = parent

    result = await runtime.execute(
        agent="scoped",
        prompt="项目用什么检查代码",
        background=False,
        owner=owner,
        signal=None,
    )

    assert result.is_error is False
    assert harness.spawned[0].memory_parent == parent.memory_ref()
    child = harness.children[0]
    assert child.memory is not None
    assert child.memory.store.access.scopes == ("project",)
    assert child.memory.store.access.writable is False
    assert [entry.id for entry in child.memory.store.list_entries()] == [project_item.id]


async def test_child_usage_never_enters_the_parent_bill(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    harness = ChildHarness(tmp_path)
    runtime = make_runtime(tmp_path, harness, parent_cwd=project)

    result = await runtime.execute(
        agent="explore",
        prompt="找认证代码",
        background=False,
        owner=runtime.new_owner(depth=0),
        signal=None,
    )
    details = result.details
    assert isinstance(details, dict)
    child_total = int(str(details["usage"]["totalTokens"]))  # type: ignore[index]
    assert child_total > 0
    # 父会话没有自己的 AgentSession 时账单为零；子代理的用量只在子会话文件里。
    assert harness.children[0].usage.total_tokens == child_total
    assert result.usage is None


async def test_unknown_agent_is_an_error_result_and_spawns_nothing(tmp_path: Path) -> None:
    harness = ChildHarness(tmp_path)
    runtime = make_runtime(tmp_path, harness)
    result = await runtime.execute(
        agent="nope",
        prompt="查",
        background=False,
        owner=runtime.new_owner(depth=0),
        signal=None,
    )
    assert result.is_error is True
    assert "nope" in text_of(result)
    assert "explore" in text_of(result)
    assert harness.spawned == []


async def test_depth_limit_blocks_a_nested_task(tmp_path: Path) -> None:
    harness = ChildHarness(tmp_path)
    runtime = make_runtime(tmp_path, harness, settings=SubagentSettings(max_depth=1))
    result = await runtime.execute(
        agent="explore",
        prompt="查",
        background=False,
        owner=runtime.new_owner(depth=1),
        signal=None,
    )
    assert result.is_error is True
    assert "深度" in text_of(result)
    assert harness.spawned == []


async def test_child_failure_is_an_error_result_and_keeps_the_task(tmp_path: Path) -> None:
    harness = ChildHarness(tmp_path)
    runtime = SubagentRuntime(
        settings=SubagentSettings(),
        specs=BUILTIN_SPECS,
        spawn=harness.failing_spawn,
        worktree_root=str(tmp_path / "worktrees"),
        parent_cwd=str(tmp_path / "project"),
        clock=FakeClock(now=CLOCK_NOW, monotonic=0),
    )
    result = await runtime.execute(
        agent="explore",
        prompt="查",
        background=False,
        owner=runtime.new_owner(depth=0),
        signal=None,
    )
    assert result.is_error is True
    assert "git 不可用" in text_of(result)
    task = runtime.registry.get("task-1")
    assert task is not None and task.status == "failed"


async def test_read_only_child_edit_is_denied_by_the_permission_engine(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    spec = SubagentSpec(
        name="reader",
        description="只读但声明了 write 的自定义代理",
        system_prompt="你是只读审阅者。",
        tools=("read", "write"),
        permission_mode="default",
        restriction="read-only",
        permission_label="read-only",
        source="reader.md",
    )
    harness = ChildHarness(
        tmp_path,
        scripts={
            "task-1": [
                faux_message(
                    [faux_tool_call("write", {"path": "leak.txt", "content": "不该写入"}, id="w1")],
                    stop_reason="toolUse",
                ),
                faux_message("写入被权限引擎拒绝，我改用只读方案。"),
            ]
        },
    )
    runtime = make_runtime(tmp_path, harness, specs=(*BUILTIN_SPECS, spec), parent_cwd=project)

    result = await runtime.execute(
        agent="reader",
        prompt="试着写文件",
        background=False,
        owner=runtime.new_owner(depth=0),
        signal=None,
    )
    assert result.is_error is False
    task = runtime.registry.get("task-1")
    assert task is not None and task.session_file is not None
    transcript = Path(task.session_file).read_text(encoding="utf-8")
    assert "权限拒绝" in transcript
    assert "read-only" in transcript
    assert not (project / "leak.txt").exists()
    engine = harness.children[0].permission_engine
    assert engine is not None
    verdict = await engine.authorize("write", "direct", {"path": "leak.txt"})
    assert verdict.action == "deny"


async def test_two_background_tasks_use_separate_worktrees_and_report_diff(tmp_path: Path) -> None:
    project = repo(tmp_path / "project")
    harness = ChildHarness(
        tmp_path,
        scripts={
            "task-1": [
                faux_message(
                    [faux_tool_call("write", {"path": "one.txt", "content": "第一个\n"}, id="w1")],
                    stop_reason="toolUse",
                ),
                faux_message("写好了 one.txt"),
            ],
            "task-2": [
                faux_message(
                    [faux_tool_call("write", {"path": "two.txt", "content": "第二个\n"}, id="w2")],
                    stop_reason="toolUse",
                ),
                faux_message("写好了 two.txt"),
            ],
        },
    )
    runtime = make_runtime(
        tmp_path, harness, settings=SubagentSettings(max_background=2), parent_cwd=project
    )
    owner = runtime.new_owner(depth=0)

    first = await runtime.execute(
        agent="general", prompt="创建 one.txt", background=True, owner=owner, signal=None
    )
    second = await runtime.execute(
        agent="general", prompt="创建 two.txt", background=True, owner=owner, signal=None
    )
    assert first.is_error is False and second.is_error is False
    assert "后台" in text_of(first)

    await runtime.wait_background()

    one = runtime.registry.get("task-1")
    two = runtime.registry.get("task-2")
    assert one is not None and two is not None
    assert one.status == "completed" and two.status == "completed"
    assert one.worktree is not None and two.worktree is not None
    assert one.worktree != two.worktree
    assert one.files == ("one.txt",) and "第一个" in one.diff
    assert two.files == ("two.txt",) and "第二个" in two.diff
    assert "one.txt" not in two.diff and "two.txt" not in one.diff
    assert not (project / "one.txt").exists()
    assert not (project / "two.txt").exists()
    assert {request.task_id for request in harness.spawned} == {"task-1", "task-2"}


async def test_background_task_outside_a_git_repo_fails_closed(tmp_path: Path) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    harness = ChildHarness(tmp_path)
    runtime = make_runtime(tmp_path, harness, parent_cwd=plain)
    result = await runtime.execute(
        agent="general",
        prompt="改文件",
        background=True,
        owner=runtime.new_owner(depth=0),
        signal=None,
    )
    assert result.is_error is True
    assert "Git" in text_of(result) or "工作树" in text_of(result)
    assert harness.spawned == []


def test_task_tool_is_declared_with_the_three_required_arguments(tmp_path: Path) -> None:
    harness = ChildHarness(tmp_path)
    runtime = make_runtime(tmp_path, harness)
    owner = runtime.new_owner(depth=0)
    tool = runtime.make_task_tool(owner)
    assert tool.name == "task"
    assert tool.parameters["required"] == ["agent", "prompt"]
    properties = tool.parameters["properties"]
    assert isinstance(properties, dict)
    assert set(properties) == {"agent", "prompt", "run_in_background"}


def test_agents_wire_exposes_the_builtin_definitions(tmp_path: Path) -> None:
    harness = ChildHarness(tmp_path)
    runtime = make_runtime(tmp_path, harness)
    wire = runtime.agents_wire()
    assert [item["name"] for item in wire] == ["explore", "general", "background"]
    assert wire[0]["permissionMode"] == "read-only"
    assert wire[1]["permissionMode"] == "full"
    assert wire[2]["tools"] is None  # 后台会话继承父会话的工具集合
    assert wire[2]["permissionMode"] == "inherit"


def test_task_tool_description_carries_each_definition_description(tmp_path: Path) -> None:
    harness = ChildHarness(tmp_path)
    runtime = make_runtime(tmp_path, harness)

    description = runtime.make_task_tool(runtime.new_owner(depth=0)).description

    assert "explore: 只读探索" in description
    assert "general: 通用执行" in description
    assert "background: 后台会话" in description


@pytest.mark.parametrize(
    ("parent_mode", "parent_restriction", "requested_mode", "requested_restriction", "expected"),
    [
        ("default", "read-only", "full", "normal", ("default", "read-only")),
        ("default", "plan", "full", "normal", ("default", "plan")),
        ("default", "normal", "full", "normal", ("default", "normal")),
        ("full", "normal", "default", "read-only", ("default", "read-only")),
        ("full", "normal", "full", "normal", ("full", "normal")),
    ],
)
def test_child_mode_never_exceeds_the_parent_mode(
    parent_mode: str,
    parent_restriction: str,
    requested_mode: str,
    requested_restriction: str,
    expected: tuple[str, str],
) -> None:
    from braid_coding_agent.subagents.settings import clamp_permission

    assert (
        clamp_permission(
            parent_mode,  # type: ignore[arg-type]
            parent_restriction,  # type: ignore[arg-type]
            requested_mode,  # type: ignore[arg-type]
            requested_restriction,  # type: ignore[arg-type]
        )
        == expected
    )


def make_parent(
    tmp_path: Path,
    mode: PermissionMode,
    *,
    restriction: PermissionRestriction = "normal",
    effort: str = "auto",
) -> AgentSession:
    """一个最小的父会话：只为读出"派生时用的是哪个模式"。"""
    clock = FakeClock(now=CLOCK_NOW, monotonic=0)
    faux = FauxProvider(chunk_size=(4, 4), clock=clock)
    models = Models()
    models.set_provider(faux)
    manager = SessionManager.in_memory(str(tmp_path / "parent"), clock=clock)
    builder = PromptBuilder(
        cwd=str(tmp_path), tools=[], tool_snippets={}, tool_guidelines={}, clock=clock
    )
    agent = Agent(
        stream_fn=models.stream,
        model=faux.get_model(),
        clock=clock,
        convert_to_llm=default_convert_to_llm,
    )
    return AgentSession(
        agent=agent,
        session=manager,
        models=models,
        prompt_builder=builder,
        clock=clock,
        effort=effort,  # type: ignore[arg-type]
        permission_engine=PermissionEngine(
            settings=PermissionSettings(mode=mode, restriction=restriction, default="allow"),
            cwd=str(tmp_path),
        ),
    )


@pytest.mark.parametrize(
    ("mode", "restriction"),
    [
        ("default", "plan"),
        ("default", "read-only"),
        ("default", "normal"),
    ],
)
async def test_spawn_request_carries_the_live_parent_mode(
    tmp_path: Path, mode: PermissionMode, restriction: PermissionRestriction
) -> None:
    """子代理拿到的模式基准是父会话**当前**的模式，不是启动配置里的那份。

    父会话在运行中进了规划模式或改成只读时，子代理不能还按启动时的宽松模式跑。
    """
    harness = ChildHarness(tmp_path)
    runtime = make_runtime(tmp_path, harness)
    owner = runtime.new_owner(depth=0)
    owner.session = make_parent(tmp_path, mode, restriction=restriction)

    await runtime.execute(
        agent="explore", prompt="找认证代码", background=False, owner=owner, signal=None
    )

    assert harness.spawned and harness.spawned[0].permission_mode == mode
    assert harness.spawned[0].permission_restriction == restriction


async def test_spawn_request_carries_the_live_parent_effort(tmp_path: Path) -> None:
    """父会话在运行中改了 ``/effort``，派生出来的子代理要用同一个选择。"""
    harness = ChildHarness(tmp_path)
    runtime = make_runtime(tmp_path, harness)
    owner = runtime.new_owner(depth=0)
    owner.session = make_parent(tmp_path, "full", effort="high")

    await runtime.execute(
        agent="explore", prompt="找认证代码", background=False, owner=owner, signal=None
    )

    assert harness.spawned and harness.spawned[0].effort == "high"
    assert harness.children[0].effort == "high"


def test_task_tool_declares_the_child_run_budget(tmp_path: Path) -> None:
    """``task`` 的执行上限就是子代理的整轮预算：父会话的循环不该比它更早放手。"""
    harness = ChildHarness(tmp_path)
    runtime = make_runtime(tmp_path, harness, settings=SubagentSettings(timeout_seconds=42.0))

    tool = runtime.make_task_tool(runtime.new_owner(depth=0))

    assert tool.default_timeout_s == 42.0
    assert tool.max_timeout_s == 42.0
    assert tool.timeout_parameter is None


async def test_concurrency_limit_rejects_the_extra_child(tmp_path: Path) -> None:
    """同一批里派生多个子代理时，超出的那些立刻拿到 ``is_error``。

    没有这条约束时，一句"并行做五件事"就是五个完整会话同时打同一个端点：容易触发
    速率限制，也会把内存与磁盘占满。超限选择立刻失败而不是排队——模型拿到"上限是多少"
    才能改写计划，排队只会让它以为调用还在跑。
    """
    project = tmp_path / "project"
    project.mkdir()
    harness = ChildHarness(tmp_path)
    runtime = make_runtime(
        tmp_path, harness, settings=SubagentSettings(max_concurrent=1), parent_cwd=project
    )
    owner = runtime.new_owner(depth=0)

    first, second = await asyncio.gather(
        runtime.execute(agent="explore", prompt="一", background=False, owner=owner, signal=None),
        runtime.execute(agent="explore", prompt="二", background=False, owner=owner, signal=None),
    )

    errors = [result for result in (first, second) if result.is_error]
    assert len(errors) == 1
    text = text_of(errors[0])
    assert "并发" in text or "上限" in text
    assert len(harness.spawned) == 1


# ------------------------------------------------------------ 分离会话与生命周期


async def make_parent_with_history(tmp_path: Path) -> AgentSession:
    clock = FakeClock(now=CLOCK_NOW, monotonic=0)
    faux = FauxProvider(chunk_size=(4, 4), clock=clock)
    faux.set_responses([faux_message("我在。")])
    models = Models()
    models.set_provider(faux)
    manager = SessionManager.create(
        str(tmp_path / "parent"), str(tmp_path / "parent-sessions"), clock=clock
    )
    builder = PromptBuilder(
        cwd=str(tmp_path), tools=[], tool_snippets={}, tool_guidelines={}, clock=clock
    )
    agent = Agent(
        stream_fn=models.stream,
        model=faux.get_model(),
        clock=clock,
        convert_to_llm=default_convert_to_llm,
    )
    session = AgentSession(
        agent=agent,
        session=manager,
        models=models,
        prompt_builder=builder,
        clock=clock,
        permission_engine=PermissionEngine(
            settings=PermissionSettings(mode="full", default="allow"), cwd=str(tmp_path)
        ),
    )
    await session.prompt("你好")
    return session


async def test_start_detached_clones_the_parent_transcript(tmp_path: Path) -> None:
    """``/background`` 的克隆会话要能看到父会话此前的完整转录。"""
    parent = await make_parent_with_history(tmp_path)
    harness = ChildHarness(tmp_path)
    runtime = make_runtime(tmp_path, harness)

    task = await runtime.start_detached(session=parent, prompt="继续做完")
    handle = runtime.registry.handle(task.id)
    assert handle is not None
    await handle

    assert task.status == "completed"
    assert task.background is True
    assert task.worktree is None
    assert task.summary == "认证逻辑在 auth/login.py。"
    assert task.session_file is not None
    transcript = Path(task.session_file).read_text(encoding="utf-8")
    assert "你好" in transcript  # 父会话的用户消息被克隆进子会话
    assert "继续做完" in transcript
    assert harness.spawned[0].fork is not None  # 装配层拿到的是克隆而不是空会话


async def test_start_detached_calls_notify_once_with_the_finished_task(tmp_path: Path) -> None:
    parent = await make_parent_with_history(tmp_path)
    harness = ChildHarness(tmp_path)
    runtime = make_runtime(tmp_path, harness)
    notified: list[object] = []

    async def notify(task: SubagentTask) -> None:
        notified.append(task)

    task = await runtime.start_detached(session=parent, prompt="继续", notify=notify)
    handle = runtime.registry.handle(task.id)
    assert handle is not None
    await handle

    assert notified == [task]
    assert task.status == "completed"


async def test_background_isolation_none_shares_the_parent_working_directory(
    tmp_path: Path,
) -> None:
    """``isolation: none`` 不建工作树，因此不需要 Git 仓库。"""
    plain = tmp_path / "plain"
    plain.mkdir()
    harness = ChildHarness(tmp_path)
    runtime = make_runtime(tmp_path, harness, parent_cwd=plain)

    result = await runtime.execute(
        agent="background",
        prompt="接着做",
        background=True,
        owner=runtime.new_owner(depth=0),
    )
    assert result.is_error is False
    await runtime.wait_background()

    task = runtime.registry.get("task-1")
    assert task is not None
    assert task.status == "completed"
    assert task.worktree is None
    assert task.cwd == str(plain)


async def test_cancel_and_clear_manage_a_running_background_task(tmp_path: Path) -> None:
    harness = ChildHarness(tmp_path)
    runtime = make_runtime(tmp_path, harness)
    task = runtime.registry.create(
        agent="general", prompt="慢任务", background=True, depth=1, cwd=str(tmp_path)
    )
    handle = asyncio.create_task(asyncio.sleep(10))
    runtime.registry.attach(task.id, handle)

    assert runtime.cancel(task.id) == f"已取消任务 {task.id}"
    await asyncio.sleep(0)
    assert task.status == "cancelled"
    assert handle.cancelled()

    assert runtime.clear_finished() == (task.id,)
    assert runtime.registry.get(task.id) is None


async def test_cancel_keeps_the_user_supplied_reason(tmp_path: Path) -> None:
    """``/tasks cancel`` 写下的原因不能在收尾时被改写成"父会话收尾"。

    取消先写登记记录，协程随后才收到 ``CancelledError``；如果后者无条件覆盖错误
    字段，用户看到的取消原因就变成了父会话退出，分不清是自己主动停的还是进程收尾。
    """
    parent = await make_parent_with_history(tmp_path)
    harness = ChildHarness(tmp_path, chunk_delay_ms=20)
    harness.scripts["task-1"] = [faux_message("很慢的回答" * 400)]
    runtime = make_runtime(tmp_path, harness)

    task = await runtime.start_detached(session=parent, prompt="慢慢写一份长报告")
    handle = runtime.registry.handle(task.id)
    assert handle is not None
    await asyncio.sleep(0.05)

    assert runtime.cancel(task.id) == f"已取消任务 {task.id}"
    await asyncio.gather(handle, return_exceptions=True)

    assert task.status == "cancelled"
    assert task.error == "用户通过 /tasks cancel 取消"


async def test_send_reports_missing_and_finished_tasks(tmp_path: Path) -> None:
    harness = ChildHarness(tmp_path)
    runtime = make_runtime(tmp_path, harness)
    assert "没有任务" in await runtime.send("task-404", "继续")

    task = runtime.registry.create(
        agent="general", prompt="完成", background=False, depth=1, cwd=str(tmp_path)
    )
    runtime.registry.finish(task.id, status="completed", summary="完成")
    assert "不能再发送消息" in await runtime.send(task.id, "继续")


async def test_reload_rescans_project_definitions(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    agent_dir = tmp_path / "agent"
    harness = ChildHarness(tmp_path)
    runtime = SubagentRuntime(
        settings=SubagentSettings(),
        specs=BUILTIN_SPECS,
        spawn=harness.spawn,
        worktree_root=str(tmp_path / "worktrees"),
        parent_cwd=str(project),
        agent_dir=str(agent_dir),
        known_tools=("read", "write", "edit", "bash", "grep", "find", "ls"),
        clock=FakeClock(now=CLOCK_NOW, monotonic=0),
    )
    path = project / ".braid" / "agents" / "helper.md"
    path.parent.mkdir(parents=True)
    path.write_text(
        """---
name: helper
description: 项目级助手
tools: [read]
permissionMode: read-only
---
你只读文件。
""",
        encoding="utf-8",
    )

    scan = runtime.reload()

    assert "helper" in [spec.name for spec in scan.specs]
    assert runtime.lookup("helper") is not None
