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
from braid_coding_agent.permissions.engine import PermissionEngine, PermissionSettings
from braid_coding_agent.permissions.model import PermissionMode
from braid_coding_agent.session.agent_session import AgentSession, PromptBuilder
from braid_coding_agent.session.manager import SessionManager
from braid_coding_agent.subagents.definitions import BUILTIN_SPECS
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

    def __init__(self, tmp: Path, scripts: dict[str, list[FauxResponse]] | None = None) -> None:
        self.tmp = tmp
        self.scripts = scripts or {}
        self.children: list[AgentSession] = []
        self.spawned: list[SpawnRequest] = []

    def spawn(self, request: SpawnRequest) -> AgentSession:
        self.spawned.append(request)
        clock = FakeClock(now=CLOCK_NOW, monotonic=0)
        faux = FauxProvider(chunk_size=(4, 4), clock=clock)
        steps = self.scripts.get(request.task_id, [faux_message("认证逻辑在 auth/login.py。")])
        faux.set_responses(steps)
        models = Models()
        models.set_provider(faux)
        manager = SessionManager.create(
            request.cwd, str(self.tmp / "sessions" / request.task_id), clock=clock
        )
        store = ToolOutputStore.for_session(manager, memory_root=str(self.tmp / "outputs"))
        tools = [
            tool
            for tool in create_encoding_tools(request.cwd, output_store=store)
            if tool.name in request.spec.tools
        ]
        builder = PromptBuilder(
            cwd=request.cwd,
            tools=tools,
            tool_snippets={name: PROMPT_SNIPPETS[name] for name in PROMPT_SNIPPETS},
            tool_guidelines={name: PROMPT_GUIDELINES[name] for name in PROMPT_GUIDELINES},
            custom_prompt=request.spec.system_prompt,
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
            permission_engine=PermissionEngine(
                settings=PermissionSettings(mode=request.spec.permission_mode, default="allow"),
                cwd=request.cwd,
            ),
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
    assert usage["totalTokens"] > 0

    task = runtime.registry.get("task-1")
    assert task is not None
    assert task.session_file is not None
    assert Path(task.session_file).is_file()  # 独立会话文件真实落盘
    assert "auth/login.py" in Path(task.session_file).read_text(encoding="utf-8")
    assert harness.children[0].session.get_session_file() == task.session_file
    assert harness.children[0].is_disposed  # 子会话已经收尾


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
        permission_mode="read-only",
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


def test_agents_wire_exposes_the_two_builtin_definitions(tmp_path: Path) -> None:
    harness = ChildHarness(tmp_path)
    runtime = make_runtime(tmp_path, harness)
    wire = runtime.agents_wire()
    assert [item["name"] for item in wire] == ["explore", "general"]
    assert wire[0]["permissionMode"] == "read-only"
    assert wire[1]["permissionMode"] == "full"


@pytest.mark.parametrize(
    ("parent", "requested", "expected"),
    [
        ("read-only", "full", "read-only"),
        ("plan", "full", "plan"),
        ("accept-edits", "full", "accept-edits"),
        ("full", "read-only", "read-only"),
        ("full", "full", "full"),
    ],
)
def test_child_mode_never_exceeds_the_parent_mode(
    parent: str, requested: str, expected: str
) -> None:
    from braid_coding_agent.subagents.settings import clamp_permission_mode

    assert clamp_permission_mode(parent, requested) == expected  # type: ignore[arg-type]


def make_parent(tmp_path: Path, mode: PermissionMode) -> AgentSession:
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
        permission_engine=PermissionEngine(
            settings=PermissionSettings(mode=mode, default="allow"), cwd=str(tmp_path)
        ),
    )


@pytest.mark.parametrize("mode", ["plan", "read-only", "accept-edits"])
async def test_spawn_request_carries_the_live_parent_mode(
    tmp_path: Path, mode: PermissionMode
) -> None:
    """子代理拿到的模式基准是父会话**当前**的模式，不是启动配置里的那份。

    父会话在运行中进了规划模式或改成只读时，子代理不能还按启动时的宽松模式跑。
    """
    harness = ChildHarness(tmp_path)
    runtime = make_runtime(tmp_path, harness)
    owner = runtime.new_owner(depth=0)
    owner.session = make_parent(tmp_path, mode)

    await runtime.execute(
        agent="explore", prompt="找认证代码", background=False, owner=owner, signal=None
    )

    assert harness.spawned and harness.spawned[0].permission_mode == mode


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
