"""S43 三个工具在系统提示词里的两节：``tools`` 的一行与 ``rules`` 的条目。

提示词是模型行为的唯一来源：工具存在但提示词不提，模型不会用；提示词提了但工具
不存在，模型会反复调用一个做不成的工具。这两条由"只列真的创建出来的工具"保证，
这里的用例锁住文字本身。
"""

from __future__ import annotations

from braid_coding_agent.prompt import build_system_prompt_sections
from braid_coding_agent.tools import (
    BUILTIN_TOOL_NAMES,
    PROMPT_GUIDELINES,
    PROMPT_SNIPPETS,
)

CWD = "/workspace/project"


def sections(*tools: str) -> dict[str, str]:
    selected = list(tools)
    return build_system_prompt_sections(
        cwd=CWD,
        selected_tools=selected,
        tool_snippets={name: PROMPT_SNIPPETS[name] for name in selected},
        tool_guidelines={name: PROMPT_GUIDELINES[name] for name in selected},
    )


def test_the_three_tools_have_a_prompt_entry() -> None:
    for name in ("lsp", "verify", "format"):
        assert name in BUILTIN_TOOL_NAMES
        assert PROMPT_SNIPPETS[name]
        assert PROMPT_GUIDELINES[name]


def test_tool_section_lists_them_with_their_snippet() -> None:
    built = sections("read", "lsp", "verify", "format")
    for name in ("lsp", "verify", "format"):
        assert f"- {name}: {PROMPT_SNIPPETS[name]}" in built["tools"]


def test_rules_tell_the_model_to_verify_before_claiming_success() -> None:
    built = sections("read", "edit", "verify")
    assert "run verify and report its result" in built["rules"]
    assert "never describe a check as passing" in built["rules"]


def test_rules_ask_for_diagnostics_after_an_edit() -> None:
    built = sections("read", "edit", "lsp")
    assert "action=diagnostics" in built["rules"]


def test_rules_are_absent_when_the_tools_are_not_installed() -> None:
    """没有这三个工具时，提示词不该留下它们的要求。"""
    built = sections("read", "edit")
    assert "run verify" not in built["rules"]
    assert "action=diagnostics" not in built["rules"]
    assert "- verify:" not in built["tools"]
