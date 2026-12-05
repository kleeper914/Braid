"""新增 slash 命令：TUI 层行为与预留接口。

这一层只用 REPL 的两个契约（``ReplInput`` 与 ``SessionFactory``）搭 faux 会话，
命令的真实动作（导出文件、只读 git、会话树 fork）都在临时目录里跑，不碰网络。
"""

from __future__ import annotations

import asyncio
import io
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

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
)
from braid_ai.types import TextContent
from braid_coding_agent.messages import convert_to_llm
from braid_coding_agent.modes.repl import Repl, ReplOptions
from braid_coding_agent.modes.repl_commands import SPECS, parse_slash_command
from braid_coding_agent.permissions.engine import PermissionEngine, PermissionSettings
from braid_coding_agent.render import RenderStyle, StreamRenderer
from braid_coding_agent.session import AgentSession, PromptBuilder, SessionManager

T0 = 1_760_000_000_000

RESERVED_NAMES = (
    "memory",
    "btw",
    "review",
    "plugin",
)

#: S40 之后这两条命令已经实现；没接运行时时要给出明确的说明，而不是当成预留接口。
READY_SUBAGENT_NAMES = ("agents", "tasks")


@dataclass(slots=True)
class ScriptedInput:
    lines: list[str]

    async def read_line(self, prompt: str) -> str | None:
        del prompt
        await asyncio.sleep(0)
        return self.lines.pop(0) if self.lines else None

    def close(self) -> None:
        pass


def model(model_id: str) -> Model:
    return Model(
        id=model_id,
        name=model_id,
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


def session_for(
    target: SessionManager,
    models: Models,
    builder: PromptBuilder,
    clock: FakeClock,
    permission_engine: PermissionEngine | None = None,
) -> AgentSession:
    selected = models.get_model("faux", "faux-1")
    assert selected is not None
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
        permission_engine=permission_engine,
    )


def build_repl(
    workdir: Path,
    lines: Sequence[str],
    responses: Sequence[str] = (),
    permission_engine: PermissionEngine | None = None,
) -> tuple[Repl, io.StringIO]:
    clock = FakeClock(now=T0, monotonic=0)
    faux = FauxProvider(chunk_size=(4, 4), clock=clock, models=(model("faux-1"), model("faux-2")))
    faux.set_responses([faux_message([TextContent(text=text)]) for text in responses])
    models = Models(auth=EnvAuthResolver({}))
    models.set_provider(faux)
    manager = SessionManager.create(str(workdir), str(workdir / "sessions"), clock=clock)
    builder = PromptBuilder(
        cwd=str(workdir), tools=[], tool_snippets={}, tool_guidelines={}, clock=clock
    )
    session = session_for(manager, models, builder, clock, permission_engine)
    out = io.StringIO()
    renderer = StreamRenderer(out, style=RenderStyle(width=100, color=False), live=False)
    repl = Repl(
        session=session,
        build_session=lambda target: session_for(target, models, builder, clock, permission_engine),
        models=models,
        input=ScriptedInput(list(lines)),
        output=out,
        renderer=renderer,
        options=ReplOptions(width=100, color=False, banner=False),
        clock=clock,
    )
    return repl, out


@pytest.fixture()
def workdir(tmp_path: Path) -> Path:
    path = tmp_path / "project"
    path.mkdir()
    return path


async def test_context_lists_the_breakdown_sources(workdir: Path) -> None:
    repl, out = build_repl(workdir, [])

    repl._cmd_context()

    output = out.getvalue()
    assert "上下文明细：" in output
    assert "系统提示词" in output
    assert "合计" in output
    system_line = next(line for line in output.splitlines() if "系统提示词" in line)
    assert "tokens ·" in system_line
    assert "%" in system_line


async def test_statusline_command_updates_and_resets_fields(workdir: Path) -> None:
    repl, out = build_repl(workdir, [])

    await repl._handle_command(parse_slash_command("/statusline model,cost"))
    assert "状态栏字段" in out.getvalue()
    assert repl._status_line_text().startswith("faux/faux-1 · $0.0000")

    await repl._handle_command(parse_slash_command("/statusline reset"))
    reset_line = repl._status_line_text()
    assert "上下文 " in reset_line
    assert "工具 " in reset_line


async def test_statusline_command_reports_unknown_fields(workdir: Path) -> None:
    repl, out = build_repl(workdir, [])

    await repl._handle_command(parse_slash_command("/statusline unknown"))

    assert "未知的状态栏字段" in out.getvalue()


def init_git_repo(workdir: Path) -> None:
    subprocess.run(["git", "init", "-q", str(workdir)], check=True)
    tracked = workdir / "a.txt"
    tracked.write_text("原内容\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(workdir), "add", "a.txt"], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(workdir),
            "-c",
            "user.name=test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-q",
            "-m",
            "init",
        ],
        check=True,
    )
    tracked.write_text("改过的内容\n", encoding="utf-8")


async def test_help_groups_ready_and_reserved_commands(workdir: Path) -> None:
    repl, out = build_repl(workdir, ["/help", "/quit"])
    assert await repl.run() == 0
    output = out.getvalue()
    assert "可用命令：" in output
    assert "预留接口" in output
    for spec in SPECS:
        assert spec.usage in output


@pytest.mark.parametrize("name", RESERVED_NAMES)
async def test_reserved_commands_explain_the_missing_capability(workdir: Path, name: str) -> None:
    repl, out = build_repl(workdir, [f"/{name}", "/quit"])
    assert await repl.run() == 0
    output = out.getvalue()
    assert f"/{name}" in output
    assert "只保留指令接口" in output


@pytest.mark.parametrize("name", READY_SUBAGENT_NAMES)
async def test_subagent_commands_report_the_missing_runtime(workdir: Path, name: str) -> None:
    repl, out = build_repl(workdir, [f"/{name}", "/quit"])
    assert await repl.run() == 0
    output = out.getvalue()
    assert f"/{name}" in output
    assert "没有装配子代理运行时" in output


async def test_permissions_command_reports_the_mode(workdir: Path) -> None:
    engine = PermissionEngine(
        settings=PermissionSettings(mode="default", restriction="read-only"),
        cwd=str(workdir),
    )

    repl, out = build_repl(
        workdir,
        [
            "/permissions",
            "/permission-mode auto",
            "/permissions reset",
            "/permissions nonsense",
            "/quit",
        ],
        permission_engine=engine,
    )

    assert await repl.run() == 0
    output = out.getvalue()
    assert "权限模式 default（read-only）" in output
    assert "权限模式已切换：default → auto" in output
    assert "规则" in output
    assert "已清空本会话批准" in output
    assert "未知子命令 nonsense" in output


async def test_permissions_command_without_an_engine_says_so(workdir: Path) -> None:
    repl, out = build_repl(workdir, ["/permissions", "/quit"])

    assert await repl.run() == 0
    assert "本次运行没有装配权限引擎" in out.getvalue()


async def test_permission_mode_without_args_offers_numbered_selection(workdir: Path) -> None:
    engine = PermissionEngine(
        settings=PermissionSettings(mode="default"),
        cwd=str(workdir),
    )
    repl, out = build_repl(
        workdir,
        ["/permission-mode", "2", "/quit"],
        permission_engine=engine,
    )

    assert await repl.run() == 0
    output = out.getvalue()
    assert "选择权限模式" in output
    assert "1. default（当前）" in output
    assert "2. auto" in output
    assert engine.settings.mode == "auto"
    assert "权限模式已切换：default → auto" in output


async def test_permission_mode_selection_rejects_an_invalid_index(workdir: Path) -> None:
    engine = PermissionEngine(
        settings=PermissionSettings(mode="default"),
        cwd=str(workdir),
    )
    repl, out = build_repl(
        workdir,
        ["/permission-mode", "9", "/quit"],
        permission_engine=engine,
    )

    assert await repl.run() == 0
    output = out.getvalue()
    assert "序号要在 1 到 3 之间" in output
    assert engine.settings.mode == "default"


async def test_effort_shows_and_sets_thinking_level(workdir: Path) -> None:
    repl, out = build_repl(workdir, ["/effort", "5", "/effort high", "/quit"])
    assert await repl.run() == 0
    output = out.getvalue()
    assert "选择思考强度" in output
    assert "当前选择：auto" in output
    assert "回车选择当前生效档位 off" in output
    assert "推理强度：off" in output
    assert "推理强度：high" in output
    assert repl.session.thinking_level == "high"


async def test_effort_without_arguments_opens_a_selector(workdir: Path) -> None:
    repl, out = build_repl(workdir, ["/effort", "auto", "/quit"])

    assert await repl.run() == 0
    output = out.getvalue()
    assert "选择思考强度" in output
    assert "auto" in output
    assert repl.session.effort == "auto"
    assert repl.session.thinking_level == "off"


async def test_effort_selector_enter_accepts_the_effective_level(workdir: Path) -> None:
    repl, out = build_repl(workdir, ["/effort", "", "/quit"])

    assert await repl.run() == 0
    output = out.getvalue()
    assert "回车选择当前生效档位 off" in output
    assert "推理强度：off" in output
    assert repl.session.effort == "off"
    assert repl.session.thinking_level == "off"


async def test_effort_selector_eof_cancels(workdir: Path) -> None:
    repl, out = build_repl(workdir, ["/effort"])

    assert await repl.run() == 0
    assert "已取消" in out.getvalue()
    assert repl.session.effort == "auto"
    assert repl.session.thinking_level == "off"


async def test_effort_rejects_unknown_level(workdir: Path) -> None:
    repl, out = build_repl(workdir, ["/effort extreme", "/quit"])
    assert await repl.run() == 0
    assert "不支持的推理强度" in out.getvalue()
    assert repl.session.thinking_level == "off"


async def test_status_reports_the_cache_hit_rate(workdir: Path) -> None:
    """缓存用量在 ``/status`` 里有一行：命中率 + 分子分母，别只剩两个绝对数字。"""
    repl, out = build_repl(workdir, ["你好", "/status", "/quit"], ["你好，我在。"])

    assert await repl.run() == 0
    output = out.getvalue()
    assert "缓存命中" in output
    assert "读 0 / 输入" in output


async def test_export_writes_transcript_to_markdown(workdir: Path) -> None:
    target = workdir / "对话.md"
    repl, out = build_repl(workdir, ["你好", f"/export {target}", "/quit"], ["你好，我在。"])
    assert await repl.run() == 0
    text = target.read_text(encoding="utf-8")
    assert "## 用户" in text
    assert "你好" in text
    assert "## 助手" in text
    assert "你好，我在。" in text
    assert "已导出" in out.getvalue()


async def test_diff_shows_working_tree_changes(workdir: Path) -> None:
    init_git_repo(workdir)
    repl, out = build_repl(workdir, ["/diff", "/quit"])
    assert await repl.run() == 0
    output = out.getvalue()
    assert "a.txt" in output
    assert "改过的内容" in output


async def test_diff_reports_a_non_git_directory(workdir: Path) -> None:
    repl, out = build_repl(workdir, ["/diff", "/quit"])
    assert await repl.run() == 0
    assert "无法查看代码更改" in out.getvalue()


async def test_branch_lists_and_forks_a_session(workdir: Path) -> None:
    repl, out = build_repl(workdir, ["第一问", "/branch", "/branch 1", "/quit"], ["回答一"])
    original = repl.session.session.get_session_file()
    assert await repl.run() == 0
    output = out.getvalue()
    assert "分支点" in output
    assert "第一问" in output
    assert repl.session.session.get_session_file() != original


async def test_hooks_lists_extensions_and_event_names(workdir: Path) -> None:
    repl, out = build_repl(workdir, ["/hooks", "/quit"])
    assert await repl.run() == 0
    output = out.getvalue()
    assert "Hook 配置" in output
    assert "没有独立的 hook 配置文件" in output
    assert "before_tool_call" in output
