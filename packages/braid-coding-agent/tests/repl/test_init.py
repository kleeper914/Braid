"""``/init`` 与 ``/context``：真实目录扫描、独立模型请求、diff 确认与增量写入。

独立请求用 Faux Provider 的脚本响应，主会话与普通对话共用同一个 provider：
这样既能证明请求真的发出了，也能证明它没有写进主会话转录。
"""

from __future__ import annotations

import asyncio
import io
import json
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
    TextContent,
    UserMessage,
    faux_message,
)
from braid_coding_agent.messages import convert_to_llm
from braid_coding_agent.modes.repl import Repl, ReplOptions
from braid_coding_agent.prompt.project_context import ProjectContext
from braid_coding_agent.render import RenderStyle, StreamRenderer
from braid_coding_agent.session import AgentSession, PromptBuilder, SessionManager

T0 = 1_760_000_000_000

MAKEFILE = """verify:
\tuv run ruff check .
\tuv run pyright
\tuv run pytest -q

test:
\tuv run pytest -q
"""

PYPROJECT = """[project]
name = "demo"

[tool.pytest.ini_options]
testpaths = ["tests"]

[tool.ruff]
line-length = 100
"""

DRAFT = "## 项目约定\n\n- 使用 Python 3.12，注释用中文。\n"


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
        reasoning=False,
        input=["text"],
        cost=ModelCost(),
        context_window=128_000,
        max_tokens=4096,
    )


def build_repl(
    workdir: Path,
    lines: Sequence[str],
    responses: Sequence[str] = (),
    *,
    max_total_chars: int | None = None,
) -> tuple[Repl, io.StringIO]:
    clock = FakeClock(now=T0, monotonic=0)
    faux = FauxProvider(chunk_size=(4, 4), clock=clock, models=(model("faux-1"),))
    faux.set_responses([faux_message([TextContent(text=text)]) for text in responses])
    models = Models(auth=EnvAuthResolver({}))
    models.set_provider(faux)
    manager = SessionManager.create(str(workdir), str(workdir / "sessions"), clock=clock)
    kwargs = {} if max_total_chars is None else {"max_total_chars": max_total_chars}
    project_context = ProjectContext(cwd=str(workdir), clock=clock, **kwargs)
    builder = PromptBuilder(
        cwd=str(workdir),
        tools=[],
        tool_snippets={},
        tool_guidelines={},
        context_files=project_context.files,
        clock=clock,
    )

    def session_for(target: SessionManager) -> AgentSession:
        agent = Agent(
            stream_fn=models.stream,
            model=faux.get_model("faux-1"),
            clock=clock,
            convert_to_llm=convert_to_llm,
        )
        return AgentSession(
            agent=agent,
            session=target,
            models=models,
            prompt_builder=builder,
            clock=clock,
            project_context=project_context,
        )

    session = session_for(manager)
    out = io.StringIO()
    renderer = StreamRenderer(out, style=RenderStyle(width=100, color=False), live=False)
    repl = Repl(
        session=session,
        build_session=session_for,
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
    (path / "Makefile").write_text(MAKEFILE, encoding="utf-8")
    (path / "pyproject.toml").write_text(PYPROJECT, encoding="utf-8")
    (path / "tests").mkdir()
    return path


def session_records(repl: Repl) -> list[dict[str, object]]:
    path = repl.session.session.get_session_file()
    assert path is not None
    return [
        json.loads(line)
        for line in Path(path).read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


async def test_init_shows_diff_and_keeps_disk_unchanged_when_rejected(workdir: Path) -> None:
    repl, out = build_repl(workdir, ["/init", "n", "/quit"], [DRAFT])

    assert await repl.run() == 0
    output = out.getvalue()

    assert "uv run pytest -q" in output
    assert "uv run ruff check ." in output
    assert "uv run pyright" in output
    assert "+" in output
    assert not (workdir / "AGENTS.md").exists()
    assert "未写入" in output


async def test_init_writes_draft_and_saves_a_custom_entry(workdir: Path) -> None:
    repl, out = build_repl(workdir, ["/init", "y", "/quit"], [DRAFT])

    assert await repl.run() == 0

    rules = (workdir / "AGENTS.md").read_text(encoding="utf-8")
    assert "使用 Python 3.12" in rules
    assert "uv run pytest -q" in rules
    assert "已写入" in out.getvalue()

    records = session_records(repl)
    customs = [record for record in records if record.get("customType") == "init_rules"]
    assert len(customs) == 1
    assert customs[0]["data"]["applied"] is True
    assert "uv run pytest -q" in str(customs[0]["data"])

    # 独立请求没有变成主转录里的用户消息；整个 REPL 没有发过普通提问。
    user_messages = [
        message for message in repl.session.agent.state.messages if isinstance(message, UserMessage)
    ]
    assert user_messages == []


async def test_init_appends_to_existing_rules_without_overwriting(workdir: Path) -> None:
    original = "# 原有规则\n\n- 不要删除这一行。\n"
    (workdir / "AGENTS.md").write_text(original, encoding="utf-8")
    repl, _ = build_repl(workdir, ["/init", "y", "/quit"], [DRAFT])

    assert await repl.run() == 0

    updated = (workdir / "AGENTS.md").read_text(encoding="utf-8")
    assert updated.startswith(original)
    assert "不要删除这一行" in updated
    assert "使用 Python 3.12" in updated
    assert len(updated) > len(original)


async def test_init_accepts_uppercase_confirmation(workdir: Path) -> None:
    repl, _ = build_repl(workdir, ["/init", "Y", "/quit"], [DRAFT])

    assert await repl.run() == 0
    assert (workdir / "AGENTS.md").exists()


async def test_init_treats_eof_as_a_rejection(workdir: Path) -> None:
    repl, out = build_repl(workdir, ["/init"], [DRAFT])

    assert await repl.run() == 0
    assert not (workdir / "AGENTS.md").exists()
    assert "未写入" in out.getvalue()


async def test_context_lists_chars_truncation_and_change_time(workdir: Path) -> None:
    (workdir / "AGENTS.md").write_text("A" * 200, encoding="utf-8")
    repl, out = build_repl(workdir, ["/context", "/quit"], max_total_chars=40)
    project_context = repl.session.project_context
    assert project_context is not None
    (workdir / "AGENTS.md").write_text("B" * 200, encoding="utf-8")
    assert project_context.refresh() is True

    assert await repl.run() == 0
    output = out.getvalue()

    assert "AGENTS.md" in output
    assert "字符" in output
    assert "已截断" in output
    assert "原文 200 字符" in output
    assert "最近变化" in output
    assert "未变化" not in output
