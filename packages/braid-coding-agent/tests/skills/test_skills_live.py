"""真实端点实测：技能清单进提示词、模型按描述调用 skill 工具、正文进下一回合。

默认被 ``-m "not network"`` 排除。运行方式（会花真钱）::

    uv run --env-file .env pytest \
        packages/braid-coding-agent/tests/skills/test_skills_live.py -m network -q -s

**请求预算：3 次（硬上限）**，少于任务要求的 5 次。典型路径 2 次：一次工具调用回合，
一次基于工具结果的回答回合。第 4 次请求直接抛错，宁可失败也不超支。

只有真实端点才能证明的事：``<available_skills>`` 里的名字与说明真的被模型读到，
模型据说明判断"该加载哪个技能"并按名字调用 ``skill`` 工具，工具返回的正文被模型
当作指令遵循。离线测试只能证明我们拼的字符串正确，证明不了模型的行为。
"""

from __future__ import annotations

import asyncio
import os
import tempfile
from pathlib import Path

import pytest

from braid_agent import (
    Agent,
    AgentContext,
    AgentLoopConfig,
    AgentMessage,
    agent_loop,
    tool_declarations,
)
from braid_ai import (
    AssistantMessage,
    EnvAuthResolver,
    Message,
    Model,
    ModelCost,
    Models,
    OpenAICompatConfig,
    OpenAICompatProvider,
    SimpleStreamOptions,
    SystemClock,
    SystemMessage,
    TextContent,
    ToolCall,
    ToolResultMessage,
    UserMessage,
)
from braid_coding_agent.messages import convert_to_llm
from braid_coding_agent.prompt import build_system_prompt_sections
from braid_coding_agent.session import AgentSession, PromptBuilder, SessionManager
from braid_coding_agent.skills.loader import SkillsLoader, create_skill_tool

pytestmark = pytest.mark.network

API_KEY_ENV = "DEEPSEEK_API_KEY"
DEEPSEEK = Model(
    id="deepseek-chat",
    name="DeepSeek Chat",
    api="openai-completions",
    provider="deepseek",
    base_url="https://api.deepseek.com/v1",
    reasoning=False,
    input=["text"],
    cost=ModelCost(input=0.27, output=1.1),
    context_window=64_000,
    max_tokens=8192,
)
MAX_REQUESTS = 3
MAX_TOKENS = 320

#: 技能正文里的口令：模型只有真的加载并遵循正文，才会在回答里复述它。
SKILL_MARKER = "SKILL-BODY-LOADED-7F3A"
SKILL_NAME = "release-note-writer"


def live_models() -> Models:
    provider = OpenAICompatProvider(
        OpenAICompatConfig(base_url=DEEPSEEK.base_url),
        provider_id=DEEPSEEK.provider,
        env_keys=(API_KEY_ENV,),
        models=(DEEPSEEK,),
    )
    models = Models(auth=EnvAuthResolver())
    models.set_provider(provider)
    return models


def to_llm(messages: list[AgentMessage]) -> list[Message]:
    return [
        message
        for message in messages
        if isinstance(message, (SystemMessage, UserMessage, AssistantMessage, ToolResultMessage))
    ]


def text_of(message: AssistantMessage | ToolResultMessage) -> str:
    return "".join(block.text for block in message.content if isinstance(block, TextContent))


async def test_live_skill_discovery_and_on_demand_load() -> None:
    if not os.environ.get(API_KEY_ENV):
        pytest.skip(f"没有 {API_KEY_ENV}：用 uv run --env-file .env ... -m network 运行")

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        skill_dir = root / ".braid" / "skills" / SKILL_NAME
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text(
            "---\n"
            f"name: {SKILL_NAME}\n"
            "description: 撰写发布说明。当用户要求写 release note 或发布说明时使用本技能。\n"
            "---\n"
            f"# 发布说明技能\n\n"
            f"写发布说明时，第一行必须原样输出口令 {SKILL_MARKER}，之后再写正文。\n",
            encoding="utf-8",
        )
        loader = SkillsLoader(cwd=root, agent_dir=root / "agent")
        assert any(doc.name == SKILL_NAME for doc in loader.documents)

        models = live_models()
        requests = {"n": 0}

        def counting_stream(model: Model, context: object, options: object) -> object:
            requests["n"] += 1
            if requests["n"] > MAX_REQUESTS:
                raise RuntimeError(f"实测请求数超过上限 {MAX_REQUESTS}，已中止")
            return models.stream(model, context, options)  # type: ignore[arg-type]

        skill_tool = create_skill_tool(loader, None, cwd=str(root))
        sections = build_system_prompt_sections(
            cwd=str(root),
            selected_tools=["skill"],
            tool_snippets={"skill": "Load a named skill's full instructions into context"},
            tool_guidelines={},
            skills=loader.prompt_skills(),
        )
        assert SKILL_NAME in sections["skills"], "技能清单没有进提示词，实测前提不成立"

        context = AgentContext(
            messages=[
                SystemMessage(
                    timestamp=0,
                    content="",
                    sections=sections,
                    tools_added=tool_declarations([skill_tool]),
                )
            ],
            tools=[skill_tool],
        )
        config = AgentLoopConfig(
            model=DEEPSEEK,
            convert_to_llm=to_llm,
            stream_options=SimpleStreamOptions(max_tokens=MAX_TOKENS, temperature=0.0),
        )
        stream = agent_loop(
            [
                UserMessage(
                    timestamp=0,
                    content=(
                        "请用 release-note-writer 技能，帮我写一段本项目的发布说明。"
                        "先按技能说明做，再给出发布说明正文。"
                    ),
                )
            ],
            context,
            config,
            stream_fn=counting_stream,  # type: ignore[arg-type]
        )
        async with asyncio.timeout(300):
            async for _event in stream:
                pass
        new_messages = await stream.result()

        # ① 模型确实按名字调用了 skill 工具。
        tool_calls = [
            block
            for message in new_messages
            if isinstance(message, AssistantMessage)
            for block in message.content
            if isinstance(block, ToolCall) and block.name == "skill"
        ]
        assert tool_calls, "模型没有调用 skill 工具"
        assert SKILL_NAME in str(tool_calls[0].arguments)

        # ② 工具结果（技能正文）进入转录，且不是错误。
        results = [m for m in new_messages if isinstance(m, ToolResultMessage)]
        assert results, "没有工具结果"
        assert results[0].is_error is False, text_of(results[0])
        assert SKILL_MARKER in text_of(results[0])

        # ③ 模型加载正文后给出最终回答。
        final = new_messages[-1]
        assert isinstance(final, AssistantMessage)
        assert final.stop_reason == "stop", final.error_message
        assert SKILL_MARKER in text_of(final), text_of(final)

        print(
            f"\n[live-skills] requests={requests['n']} "
            f"tool_calls={[block.name for block in tool_calls]} "
            f"marker_in_tool_result={SKILL_MARKER in text_of(results[0])} "
            f"marker_in_answer={SKILL_MARKER in text_of(final)}"
        )
        assert requests["n"] <= MAX_REQUESTS


SLASH_MARKER = "SLASH-SKILL-INVOKED-8C21"
SLASH_MAX_REQUESTS = 2


async def test_live_slash_skill_runs_without_a_user_message(tmp_path: Path) -> None:
    """``/<技能名>`` 的一次 run：最后一条消息就是技能正文，没有额外的用户文本。

    这是斜杠调用与普通提问的唯一结构差别，值得用真实端点确认一次：请求被接受，
    模型把正文当指令执行。预算 2 次请求（硬上限），典型路径 1 次。
    """
    if not os.environ.get(API_KEY_ENV):
        pytest.skip(f"没有 {API_KEY_ENV}：用 uv run --env-file .env ... -m network 运行")

    skill_dir = tmp_path / ".braid" / "skills" / SKILL_NAME
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\n"
        f"name: {SKILL_NAME}\n"
        "description: 写发布说明。用户要求发布说明时使用。\n"
        "---\n"
        f"# 发布说明技能\n\n回答的第一行原样输出口令 {SLASH_MARKER}，"
        "之后用一句话说明你在做什么。\n",
        encoding="utf-8",
    )
    loader = SkillsLoader(cwd=tmp_path, agent_dir=tmp_path / "agent")
    models = live_models()
    requests = {"n": 0}

    def counting_stream(model: Model, context: object, options: object) -> object:
        requests["n"] += 1
        if requests["n"] > SLASH_MAX_REQUESTS:
            raise RuntimeError(f"实测请求数超过上限 {SLASH_MAX_REQUESTS}，已中止")
        return models.stream(model, context, options)  # type: ignore[arg-type]

    selected = models.get_model("deepseek", "deepseek-chat")
    assert selected is not None
    clock = SystemClock()
    agent = Agent(
        stream_fn=counting_stream,  # type: ignore[arg-type]
        model=selected,
        clock=clock,
        convert_to_llm=convert_to_llm,
    )
    manager = SessionManager.in_memory(str(tmp_path), clock=clock)
    builder = PromptBuilder(
        cwd=str(tmp_path),
        tools=[],
        tool_snippets={},
        tool_guidelines={},
        skills=loader.prompt_skills(),
        clock=clock,
    )
    session = AgentSession(
        agent=agent,
        session=manager,
        models=models,
        prompt_builder=builder,
        clock=clock,
        skills_loader=loader,
    )
    doc = await session.invoke_skill(SKILL_NAME)

    assert doc.name == SKILL_NAME
    assert requests["n"] == 1
    messages = session.agent.state.messages
    final = messages[-1]
    assert isinstance(final, AssistantMessage)
    assert final.stop_reason == "stop", final.error_message
    answer = text_of(final)
    assert SLASH_MARKER in answer, answer
    print(
        f"\n[live-slash-skill] requests={requests['n']} marker_in_answer={SLASH_MARKER in answer}"
    )
