"""技能作为斜杠命令：注册表、补全、解析与调用链路。

这一层测的是"用户敲的字符怎么变成技能正文进上下文"。全部走真实目录树与真实的
``Repl`` 主循环，模型侧用 faux provider，因此能断言"这一次调用真的发起了一次 run"。
"""

from __future__ import annotations

import asyncio
import io
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest

from braid_agent import Agent
from braid_agent.tools import AgentTool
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
from braid_coding_agent.modes.repl import PromptToolkitInput, Repl, ReplOptions
from braid_coding_agent.modes.repl_commands import CommandError, CommandSpec, parse_slash_command
from braid_coding_agent.modes.skill_commands import (
    conflicting_skill_names,
    skill_completions,
    skill_specs,
)
from braid_coding_agent.render import RenderStyle, StreamRenderer
from braid_coding_agent.session import AgentSession, PromptBuilder, SessionManager
from braid_coding_agent.skills.loader import SkillsLoader

sys.path.insert(0, str(Path(__file__).resolve().parent))
from skill_files import write_skill

T0 = 1_760_000_000_000


class _Input:
    def __init__(self, lines: list[str]) -> None:
        self.lines = lines

    async def read_line(self, prompt: str) -> str | None:
        del prompt
        await asyncio.sleep(0)
        return self.lines.pop(0) if self.lines else None

    def close(self) -> None:
        pass


def _model() -> Model:
    return Model(
        id="faux-1",
        name="faux-1",
        api="faux",
        provider="faux",
        base_url="http://localhost:0",
        reasoning=True,
        thinking_levels=("off",),
        input=["text"],
        cost=ModelCost(),
        context_window=128_000,
        max_tokens=4096,
    )


def _stub_read_tool() -> AgentTool:
    async def execute(tool_call_id: str, args: object, signal: object, on_update: object) -> object:
        del tool_call_id, args, signal, on_update
        raise AssertionError("stub tool should never execute")

    return AgentTool(
        name="read",
        label="read",
        description="Read file contents",
        parameters={"type": "object", "properties": {}},
        execute=execute,  # type: ignore[arg-type]
    )


@dataclass(slots=True)
class _Harness:
    repl: Repl
    out: io.StringIO
    loader: SkillsLoader
    faux: FauxProvider


def _build(workspace: Path, responses: list[str], lines: list[str]) -> _Harness:
    clock = FakeClock(now=T0, monotonic=0)
    faux = FauxProvider(chunk_size=(4, 4), clock=clock, models=(_model(),))
    faux.set_responses([faux_message([TextContent(text=text)]) for text in responses])
    models = Models(auth=EnvAuthResolver({}))
    models.set_provider(faux)
    manager = SessionManager.create(str(workspace), str(workspace / "sessions"), clock=clock)
    loader = SkillsLoader(cwd=workspace, agent_dir=workspace / "agent")
    builder = PromptBuilder(
        cwd=str(workspace),
        tools=[_stub_read_tool()],
        tool_snippets={"read": "Read file contents"},
        tool_guidelines={},
        skills=loader.prompt_skills(),
        clock=clock,
    )
    selected = models.get_model("faux", "faux-1")
    assert selected is not None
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
        skills_loader=loader,
    )
    out = io.StringIO()
    renderer = StreamRenderer(out, style=RenderStyle(width=100, color=False), live=False)
    repl = Repl(
        session=session,
        build_session=lambda target: session,
        models=models,
        input=_Input(lines),
        output=out,
        renderer=renderer,
        options=ReplOptions(width=100, color=False, banner=False),
        clock=clock,
    )
    return _Harness(repl=repl, out=out, loader=loader, faux=faux)


def _user_texts(repl: Repl) -> list[str]:
    """模型实际收到的 user 角色文本，按顺序。"""
    messages = convert_to_llm(list(repl.session.session.build_projection().messages))
    texts: list[str] = []
    for message in messages:
        if message.role != "user":
            continue
        content = message.content
        if isinstance(content, str):
            texts.append(content)
            continue
        for block in content:
            if isinstance(block, TextContent):
                texts.append(block.text)
    return texts


# ------------------------------------------------------------------ 注册表


def test_skill_specs_expose_user_invocable_skills(workspace: Path) -> None:
    write_skill(
        workspace / ".braid" / "skills",
        "deploy",
        description="部署到生产",
        extra="argument-hint: [环境]\n",
    )
    loader = SkillsLoader(cwd=workspace, agent_dir=workspace / "agent")
    specs = skill_specs(loader)
    assert set(specs) == {"deploy"}
    assert specs["deploy"].usage == "/deploy [环境]"
    assert specs["deploy"].summary == "部署到生产"
    assert specs["deploy"].takes_args is True


def test_skill_specs_skip_hidden_and_shadowed_names(workspace: Path) -> None:
    write_skill(
        workspace / ".braid" / "skills",
        "model-only",
        description="只给模型",
        extra="user-invocable: false\n",
    )
    write_skill(workspace / ".braid" / "skills", "help", description="与内建命令同名")
    write_skill(workspace / ".braid" / "skills", "usable", description="正常")
    loader = SkillsLoader(cwd=workspace, agent_dir=workspace / "agent")

    specs = skill_specs(loader)
    assert set(specs) == {"usable"}
    assert conflicting_skill_names(loader) == ("help",)


def test_skill_completions_carry_summary_and_hint(workspace: Path) -> None:
    write_skill(
        workspace / ".braid" / "skills",
        "code-review",
        description="审查代码",
        extra="argument-hint: [pr-number]\n",
    )
    loader = SkillsLoader(cwd=workspace, agent_dir=workspace / "agent")
    candidates = skill_completions(loader)
    assert len(candidates) == 1
    assert candidates[0].insert == "/code-review"
    assert candidates[0].hint == "/code-review [pr-number]"
    assert candidates[0].summary == "审查代码"


def test_parse_slash_command_accepts_skill_spec(workspace: Path) -> None:
    write_skill(workspace / ".braid" / "skills", "deploy", description="部署")
    loader = SkillsLoader(cwd=workspace, agent_dir=workspace / "agent")
    command = parse_slash_command("/deploy 生产环境", skill_specs(loader))
    assert command is not None
    assert command.name == "deploy"
    assert command.args == "生产环境"


def test_builtin_command_wins_over_same_named_skill() -> None:
    """内建命令优先：同名技能进了扩展表也遮不住 ``/help``。"""
    shadow = {"help": CommandSpec("help", "/help [目标]", "技能冒充帮助", takes_args=True)}
    command = parse_slash_command("/help", shadow)
    assert command is not None
    assert command.name == "help"
    with pytest.raises(CommandError):
        parse_slash_command("/help 参数", shadow)


# ------------------------------------------------------------------ REPL 调用


async def test_slash_skill_loads_body_and_runs_one_turn(workspace: Path) -> None:
    write_skill(
        workspace / ".braid" / "skills",
        "deploy",
        description="部署到生产",
        body="DEPLOY_BODY_MARKER",
    )
    harness = _build(workspace, ["已按技能执行"], ["/deploy 现在就发", "/quit"])
    assert await harness.repl.run() == 0

    assert harness.faux.state.call_count == 1
    texts = _user_texts(harness.repl)
    assert any("DEPLOY_BODY_MARKER" in text for text in texts)
    assert texts[-1] == "现在就发", "技能正文之后应跟着这次调用给出的参数"
    assert "调用技能 deploy" in harness.out.getvalue()


async def test_slash_skill_without_arguments_runs_the_skill_turn(workspace: Path) -> None:
    """不带参数也要发起一次 run：正文本身就是这一轮的指令。"""
    write_skill(
        workspace / ".braid" / "skills",
        "triage",
        description="分诊",
        body="TRIAGE_BODY_MARKER",
    )
    harness = _build(workspace, ["按分诊流程处理"], ["/triage", "/quit"])
    assert await harness.repl.run() == 0

    assert harness.faux.state.call_count == 1
    texts = _user_texts(harness.repl)
    assert any("TRIAGE_BODY_MARKER" in text for text in texts)


async def test_slash_skill_refuses_user_invocable_false(workspace: Path) -> None:
    write_skill(
        workspace / ".braid" / "skills",
        "background",
        description="只给模型",
        extra="user-invocable: false\n",
    )
    harness = _build(workspace, [], ["/skill background", "/quit"])
    assert await harness.repl.run() == 0
    assert harness.faux.state.call_count == 0
    assert "只能由模型加载" in harness.out.getvalue()


async def test_slash_skill_unknown_name_stays_unknown_command(workspace: Path) -> None:
    harness = _build(workspace, [], ["/nope", "/quit"])
    assert await harness.repl.run() == 0
    assert "未知命令" in harness.out.getvalue()
    assert harness.faux.state.call_count == 0


async def test_skills_command_lists_call_hint_and_conflicts(workspace: Path) -> None:
    write_skill(workspace / ".braid" / "skills", "deploy", description="部署到生产")
    write_skill(
        workspace / "agent" / "skills",
        "global-one",
        description="全局技能",
        extra="disable-model-invocation: true\n",
    )
    harness = _build(workspace, [], ["/skills", "/quit"])
    assert await harness.repl.run() == 0
    text = harness.out.getvalue()
    assert "deploy [project] 模型可调用" in text
    assert "global-one [user] 仅显式" in text
    assert "共 2 个技能：用 /<名字> 直接调用" in text


async def test_skills_command_filters_by_keyword(workspace: Path) -> None:
    write_skill(workspace / ".braid" / "skills", "deploy", description="部署到生产")
    write_skill(workspace / ".braid" / "skills", "release", description="撰写发布说明")
    harness = _build(workspace, [], ["/skills 发布", "/quit"])
    assert await harness.repl.run() == 0
    text = harness.out.getvalue()
    assert "release" in text
    assert "deploy" not in text


async def test_skills_command_marks_model_only_skills(workspace: Path) -> None:
    write_skill(
        workspace / ".braid" / "skills",
        "background",
        description="只给模型",
        extra="user-invocable: false\n",
    )
    harness = _build(workspace, [], ["/skills", "/quit"])
    assert await harness.repl.run() == 0
    assert "仅模型" in harness.out.getvalue()


async def test_conflicting_skill_name_is_reported_once(workspace: Path) -> None:
    write_skill(workspace / ".braid" / "skills", "help", description="与内置同名")
    harness = _build(workspace, [], ["/help", "/help", "/quit"])
    assert await harness.repl.run() == 0
    text = harness.out.getvalue()
    assert text.count("不能作为 /help 调用") == 1


# ------------------------------------------------------------------ 补全


def test_prompt_toolkit_completer_offers_skills(workspace: Path) -> None:
    """补全源是动态的：技能在输入过程中被重新扫描后立刻出现在候选里。"""
    from prompt_toolkit.document import Document
    from prompt_toolkit.output import DummyOutput

    write_skill(workspace / ".braid" / "skills", "deploy", description="部署到生产")
    loader = SkillsLoader(cwd=workspace, agent_dir=workspace / "agent")
    source = PromptToolkitInput(commands=lambda: skill_completions(loader), output=DummyOutput())
    completions = list(source._session.completer.get_completions(Document("/dep"), None))
    assert [item.text for item in completions] == ["/deploy"]
    assert completions[0].display_meta_text == "部署到生产"
