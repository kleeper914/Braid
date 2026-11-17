"""真实端点实测：模型会不会用 ``lsp`` / ``verify`` / ``format``，以及用对之后拿到什么。

默认被 ``-m "not network"`` 排除。运行方式（会花真钱）::

    uv run --env-file .env pytest packages/braid-coding-agent/tests/tools/test_s43_tools_live.py \
        -m network -q -s

**每个用例的请求预算：5 次（硬上限）**。第 6 次直接抛错，宁可失败也不超支。
三个用例各自覆盖一条最小链路：

1. ``lsp`` 报出类型错误 → 模型用 ``edit`` 修掉；
2. ``verify`` 失败 → 模型 ``write`` 补上缺失文件 → ``verify`` 通过；
3. ``format`` 真的改写了文件。

离线测试能证明工具本身正确，证明不了模型会不会选它、看不看得懂它的输出——那正是
这三条用例要测的。
"""

from __future__ import annotations

import asyncio
import os
import shutil
import tempfile
from collections.abc import Iterator, Sequence
from pathlib import Path

import pytest

from braid_agent import AgentContext, AgentLoopConfig, AgentMessage, agent_loop, tool_declarations
from braid_agent.tools import AgentTool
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
    SystemMessage,
    TextContent,
    ToolCall,
    ToolResultMessage,
    UserMessage,
)
from braid_coding_agent.formatting import FormatSettings, create_format_tool
from braid_coding_agent.lsp import LspManager, LspServerSettings, LspSettings, create_lsp_tool
from braid_coding_agent.prompt import build_system_prompt_sections
from braid_coding_agent.tools import (
    PROMPT_GUIDELINES,
    PROMPT_SNIPPETS,
    create_edit_tool,
    create_read_tool,
    create_write_tool,
)
from braid_coding_agent.tools.operations import LocalShellOperations
from braid_coding_agent.verify import (
    VerifyCommand,
    VerifyRunner,
    VerifySettings,
    create_verify_tool,
)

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
MAX_REQUESTS = 5
MAX_TOKENS = 320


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


async def run_live(
    tools: Sequence[AgentTool], prompt: str, cwd: Path
) -> tuple[list[AgentMessage], int]:
    """跑一次真实的 agent_loop，返回新消息与请求次数。"""
    names = [tool.name for tool in tools]
    sections = build_system_prompt_sections(
        cwd=str(cwd),
        selected_tools=names,
        tool_snippets={name: PROMPT_SNIPPETS[name] for name in names},
        tool_guidelines={name: PROMPT_GUIDELINES[name] for name in names},
    )
    models = live_models()
    requests = {"n": 0}

    def counting_stream(model: Model, context: object, options: object) -> object:
        requests["n"] += 1
        if requests["n"] > MAX_REQUESTS:
            raise RuntimeError(f"实测请求数超过上限 {MAX_REQUESTS}，已中止")
        return models.stream(model, context, options)  # type: ignore[arg-type]

    context = AgentContext(
        messages=[
            SystemMessage(
                timestamp=0,
                content="",
                sections=sections,
                tools_added=tool_declarations(list(tools)),
            )
        ],
        tools=list(tools),
    )
    config = AgentLoopConfig(
        model=DEEPSEEK,
        convert_to_llm=to_llm,
        stream_options=SimpleStreamOptions(max_tokens=MAX_TOKENS, temperature=0.0),
    )
    stream = agent_loop(
        [UserMessage(timestamp=0, content=prompt)],
        context,
        config,
        stream_fn=counting_stream,  # type: ignore[arg-type]
    )
    async with asyncio.timeout(300):
        async for _event in stream:
            pass
    return await stream.result(), requests["n"]


def calls_to(messages: Sequence[AgentMessage], name: str) -> list[ToolCall]:
    return [
        block
        for message in messages
        if isinstance(message, AssistantMessage)
        for block in message.content
        if isinstance(block, ToolCall) and block.name == name
    ]


def results_of(messages: Sequence[AgentMessage], name: str) -> list[ToolResultMessage]:
    return [
        message
        for message in messages
        if isinstance(message, ToolResultMessage) and message.tool_name == name
    ]


def require_key() -> None:
    if not os.environ.get(API_KEY_ENV):
        pytest.skip(f"没有 {API_KEY_ENV}：用 uv run --env-file .env ... -m network 运行")


@pytest.fixture()
def workdir() -> Iterator[Path]:
    with tempfile.TemporaryDirectory() as tmp:
        yield Path(tmp)


async def test_live_lsp_diagnostics_lead_to_a_fix(workdir: Path) -> None:
    """``lsp`` → 诊断 → ``edit``：模型看得懂 ``文件:行:列 级别: 消息 [规则名]``。"""
    require_key()
    binary = shutil.which("pyright-langserver")
    if binary is None:
        pytest.skip("没有 pyright-langserver")
    (workdir / "pyproject.toml").write_text("[project]\nname='live'\n", encoding="utf-8")
    target = workdir / "calc.py"
    target.write_text('value: int = "text"\n', encoding="utf-8")

    manager = LspManager(
        LspSettings(
            servers=(
                LspServerSettings(
                    name="python",
                    command=(binary, "--stdio"),
                    extensions=(".py",),
                    language_id="python",
                    root_markers=("pyproject.toml",),
                    timeout_seconds=60.0,
                ),
            )
        ),
        cwd=str(workdir),
    )
    tools = [
        create_read_tool(str(workdir)),
        create_edit_tool(str(workdir)),
        create_lsp_tool(manager, cwd=str(workdir)),
    ]
    try:
        messages, requests = await run_live(
            tools,
            "calc.py 里有一处类型错误。用 lsp 的 diagnostics 动作查出来，"
            "然后用 edit 把值改成 0。改完用一句话说明。只使用 lsp、read、edit。",
            workdir,
        )
    finally:
        await manager.close()

    lsp_calls = calls_to(messages, "lsp")
    assert lsp_calls, "模型没有调用 lsp"
    lsp_results = results_of(messages, "lsp")
    assert lsp_results and lsp_results[0].is_error is False, text_of(lsp_results[0])
    assert "reportAssignmentType" in text_of(lsp_results[0])
    assert calls_to(messages, "edit"), "模型没有用 edit 修文件"
    assert target.read_text(encoding="utf-8").strip() == "value: int = 0", target.read_text(
        encoding="utf-8"
    )
    final = messages[-1]
    assert isinstance(final, AssistantMessage)
    assert final.stop_reason == "stop", final.error_message
    print(
        f"\n[live-s43-lsp] requests={requests} "
        f"lsp_args={[call.arguments for call in lsp_calls]} "
        f"fixed={target.read_text(encoding='utf-8').strip()!r}"
    )


async def test_live_verify_turns_a_missing_file_into_a_pass(workdir: Path) -> None:
    """``verify`` 失败 → ``write`` 补文件 → ``verify`` 通过。"""
    require_key()
    runner = VerifyRunner(
        VerifySettings(
            max_consecutive_failures=3,
            commands=(VerifyCommand("done-check", "test -f done.txt"),),
        ),
        cwd=str(workdir),
        shell=LocalShellOperations(),
    )
    tools = [
        create_write_tool(str(workdir)),
        create_verify_tool(runner),
    ]
    messages, requests = await run_live(
        tools,
        "先调用 verify 检查项目。如果失败，用 write 创建 done.txt（内容写 ready），"
        "然后再调用一次 verify。最后用一句话报告结果。只使用 verify 和 write。",
        workdir,
    )

    verify_calls = calls_to(messages, "verify")
    assert len(verify_calls) >= 2, f"模型只调用了 {len(verify_calls)} 次 verify"
    outcomes = results_of(messages, "verify")
    assert outcomes[0].is_error is True, text_of(outcomes[0])
    assert "failed (exit 1)" in text_of(outcomes[0])
    assert outcomes[-1].is_error is False, text_of(outcomes[-1])
    assert "1/1 passed" in text_of(outcomes[-1])
    assert (workdir / "done.txt").read_text(encoding="utf-8").strip() == "ready"
    final = messages[-1]
    assert isinstance(final, AssistantMessage)
    assert final.stop_reason == "stop", final.error_message
    print(
        f"\n[live-s43-verify] requests={requests} verify_calls={len(verify_calls)} "
        f"first={text_of(outcomes[0]).splitlines()[0]!r} "
        f"last={text_of(outcomes[-1]).splitlines()[0]!r}"
    )


async def test_live_format_rewrites_a_messy_file(workdir: Path) -> None:
    """``format`` 真的把 ``ruff format`` 跑在模型指定的文件上。"""
    require_key()
    if shutil.which("ruff") is None:
        pytest.skip("没有 ruff")
    target = workdir / "messy.py"
    target.write_text("def f( a,b ):\n    return  a+b\n", encoding="utf-8")
    tools = [
        create_format_tool(
            FormatSettings(commands={".py": ("ruff", "format", "{path}")}),
            cwd=str(workdir),
        )
    ]
    messages, requests = await run_live(
        tools,
        "用 format 格式化 messy.py，然后用一句话告诉我退出码和文件有没有变化。",
        workdir,
    )
    format_calls = calls_to(messages, "format")
    assert format_calls, "模型没有调用 format"
    outcomes = results_of(messages, "format")
    assert outcomes[0].is_error is False, text_of(outcomes[0])
    assert "changed" in text_of(outcomes[0])
    assert target.read_text(encoding="utf-8") == "def f(a, b):\n    return a + b\n"
    final = messages[-1]
    assert isinstance(final, AssistantMessage)
    assert final.stop_reason == "stop", final.error_message
    print(
        f"\n[live-s43-format] requests={requests} result={text_of(outcomes[0]).splitlines()[0]!r}"
    )
