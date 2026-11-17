"""系统提示词分节：渲染、校验、差分。

这里断言的全部是
**模型能看见的文本**，所以一旦 golden 变了，必须能说清"哪一节为什么变"。

golden 在 ``fixtures/prompts/default_prompt.txt``：固定 ``cwd``、固定七个工具、
不带上下文文件与技能。它固定的是默认形状，不是某个人的项目内容。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from braid_ai import SystemMessage, system_message_text
from braid_ai.transcript import get_current_system_message
from braid_coding_agent.prompt import (
    DEFAULT_SELECTED_TOOLS,
    ContextFile,
    PromptDocs,
    Skill,
    build_system_prompt,
    build_system_prompt_sections,
    diff_system_prompt_sections,
    format_skills_for_prompt,
)
from braid_coding_agent.tools import ENCODING_TOOL_NAMES, PROMPT_GUIDELINES, PROMPT_SNIPPETS

FIXTURES = Path(__file__).resolve().parents[4] / "fixtures" / "prompts"
CWD = "/work/demo"


def sections_of(**overrides: object) -> dict[str, str]:
    options: dict[str, object] = {
        "cwd": CWD,
        "selected_tools": list(ENCODING_TOOL_NAMES),
        "tool_snippets": PROMPT_SNIPPETS,
        "tool_guidelines": PROMPT_GUIDELINES,
    }
    options.update(overrides)
    return build_system_prompt_sections(**options)  # type: ignore[arg-type]


# ------------------------------------------------------------------- golden


def test_default_prompt_matches_golden() -> None:
    rendered = build_system_prompt(
        cwd=CWD,
        selected_tools=list(ENCODING_TOOL_NAMES),
        tool_snippets=PROMPT_SNIPPETS,
        tool_guidelines=PROMPT_GUIDELINES,
    )
    expected = (FIXTURES / "default_prompt.txt").read_text(encoding="utf-8")
    assert f"{rendered}\n" == expected


def test_default_selected_tools_match_the_encoding_set() -> None:
    """默认工具集是四个最常用的；全量编码工具是另一份常量，两者不该混用。"""
    assert DEFAULT_SELECTED_TOOLS == ("read", "bash", "edit", "write")


# ------------------------------------------------------------------- 结构


def test_section_order_is_the_contract() -> None:
    order = list(
        sections_of(
            append_system_prompt="补充",
            context_files=[ContextFile(path="/work/demo/AGENTS.md", content="规则")],
            docs=PromptDocs(readme="/r.md", docs="/docs", examples="/examples"),
            skills=[Skill(name="s", description="d", file_path="/s/SKILL.md")],
            sections={"extra": "额外"},
        )
    )
    assert order == [
        "preamble",
        "tools",
        "rules",
        "docs",
        "addendum",
        "project_context",
        "skills",
        "cwd",
        "extra",
    ]


def test_every_section_but_preamble_is_tagged() -> None:
    """标签是"按名字打补丁"的前提：没有标签，增量更新就无处落笔。"""
    sections = sections_of()
    assert not sections["preamble"].startswith("<preamble>")
    assert sections["tools"].startswith("<tools>\n")
    assert sections["tools"].endswith("\n</tools>")
    assert sections["rules"].startswith("<rules>\n")
    assert sections["cwd"] == f"<cwd>\n{CWD}\n</cwd>"


def test_custom_prompt_replaces_only_the_preamble() -> None:
    sections = sections_of(custom_prompt="你是审稿人。")
    assert sections["preamble"] == "你是审稿人。"
    assert "tools" in sections
    assert "rules" in sections


def test_append_system_prompt_lands_in_addendum() -> None:
    sections = sections_of(append_system_prompt="不要改测试。")
    assert sections["addendum"] == "<addendum>\n不要改测试。\n</addendum>"


def test_cwd_backslashes_are_normalised() -> None:
    sections = sections_of(cwd="C:\\work\\demo")
    assert sections["cwd"] == "<cwd>\nC:/work/demo\n</cwd>"


def test_docs_section_is_absent_without_paths() -> None:
    """ppi 不自带产品文档；不给路径就不渲染这一节，免得指一堆不存在的文件。"""
    assert "docs" not in sections_of()


def test_docs_section_uses_given_paths() -> None:
    sections = sections_of(docs=PromptDocs(readme="/r/README.md", docs="/r/docs", examples="/r/ex"))
    assert "/r/README.md" in sections["docs"]
    assert "/r/ex" in sections["docs"]


# ------------------------------------------------------------------- tools 节


def test_tools_without_snippet_are_not_listed() -> None:
    sections = sections_of(selected_tools=["read", "mystery"], tool_snippets={"read": "Read"})
    assert "- read: Read" in sections["tools"]
    assert "mystery" not in sections["tools"]


def test_no_visible_tool_renders_none() -> None:
    sections = sections_of(selected_tools=["read"], tool_snippets={})
    assert sections["tools"].startswith("<tools>\n(none)\n")


# ------------------------------------------------------------------- rules 节


def test_rules_are_deduplicated_and_keep_order() -> None:
    sections = sections_of(
        selected_tools=["read"],
        tool_guidelines={"read": ["第一条", " 第一条 ", "", "第二条"]},
    )
    body = sections["rules"]
    assert body.count("- 第一条") == 1
    assert body.index("第一条") < body.index("第二条")
    assert "- Be concise in your responses" in body


def test_bash_without_search_tools_adds_the_fallback_rule() -> None:
    only_bash = sections_of(selected_tools=["bash"], tool_guidelines={})
    assert "Use bash for file operations like ls, rg, find" in only_bash["rules"]

    with_ls = sections_of(selected_tools=["bash", "ls"], tool_guidelines={})
    assert "Use bash for file operations like ls, rg, find" not in with_ls["rules"]


# ------------------------------------------------------------------- 校验


@pytest.mark.parametrize("name", ["Preamble", "with space", "带中文", "1st", "_x", "a.b"])
def test_invalid_section_names_are_rejected(name: str) -> None:
    with pytest.raises(ValueError, match="非法的系统提示词分节名"):
        sections_of(sections={name: "x"})


def test_preamble_is_a_reserved_section_name() -> None:
    with pytest.raises(ValueError, match="非法的系统提示词分节名"):
        sections_of(sections={"preamble": "x"})


def test_empty_extra_sections_are_dropped() -> None:
    """空内容会渲染成空壳标签，白占上下文；直接不入表。"""
    sections = sections_of(sections={"extra": ""})
    assert "extra" not in sections


# ------------------------------------------------------------------- 技能


def test_skills_are_listed_when_a_reader_exists() -> None:
    sections = sections_of(
        skills=[Skill(name="pdf", description="处理 PDF", file_path="/skills/pdf/SKILL.md")]
    )
    assert "<available_skills>" in sections["skills"]
    assert "<name>pdf</name>" in sections["skills"]
    assert "Use the read tool" in sections["skills"]


def test_skills_hint_names_bash_when_read_is_missing() -> None:
    sections = sections_of(
        selected_tools=["bash"],
        skills=[Skill(name="pdf", description="d", file_path="/p/SKILL.md")],
    )
    assert "Use bash" in sections["skills"]


def test_skills_hint_names_skill_tool_when_only_skill_reader_exists() -> None:
    sections = sections_of(
        selected_tools=["skill"],
        skills=[Skill(name="pdf", description="d", file_path="/p/SKILL.md")],
    )
    assert "Use the skill tool" in sections["skills"]


def test_skills_section_is_dropped_without_a_reader() -> None:
    """没有能读文件的工具时列出技能路径，只会诱使模型调用不存在的工具。"""
    sections = sections_of(
        selected_tools=["edit"],
        skills=[Skill(name="pdf", description="d", file_path="/p/SKILL.md")],
    )
    assert "skills" not in sections


def test_skills_without_model_invocation_are_hidden() -> None:
    prompt = format_skills_for_prompt(
        [
            Skill(name="visible", description="d", file_path="/a/SKILL.md"),
            Skill(
                name="hidden",
                description="d",
                file_path="/b/SKILL.md",
                disable_model_invocation=True,
            ),
        ],
        "read",
    )
    assert "<name>visible</name>" in prompt
    assert "hidden" not in prompt


def test_skill_text_is_xml_escaped() -> None:
    """技能名里的 ``<`` 会把整块 XML 变成另一棵树；转义是硬要求。"""
    prompt = format_skills_for_prompt(
        [Skill(name="a<b&c", description='say "hi"', file_path="/p/SKILL.md")], "read"
    )
    assert "<name>a&lt;b&amp;c</name>" in prompt
    assert "&quot;hi&quot;" in prompt


# ------------------------------------------------------------------- 差分


def test_diff_returns_none_when_nothing_changed() -> None:
    current = sections_of()
    assert diff_system_prompt_sections(dict(current), current) is None


def test_diff_reports_changed_and_new_sections() -> None:
    previous = sections_of()
    current = sections_of(cwd="/work/other", append_system_prompt="新增")
    patch = diff_system_prompt_sections(previous, current)
    assert patch is not None
    assert patch["cwd"] == "<cwd>\n/work/other\n</cwd>"
    assert patch["addendum"] == "<addendum>\n新增\n</addendum>"
    assert "preamble" not in patch


def test_diff_removes_sections_with_none() -> None:
    previous = sections_of(append_system_prompt="旧的")
    current = sections_of()
    patch = diff_system_prompt_sections(previous, current)
    assert patch == {"addendum": None}


def test_patch_replays_into_the_current_prompt() -> None:
    """把补丁打进转录再重放，得到的分节必须等于直接渲染的分节。

    这条是"提示词是数据"的验收：补丁与全文两条路径不能有偏差。
    """
    previous = sections_of()
    current = sections_of(cwd="/work/other", append_system_prompt="新增")
    patch = diff_system_prompt_sections(previous, current)
    assert patch is not None

    replay = get_current_system_message(
        [
            SystemMessage(timestamp=0, content="", sections=dict(previous)),
            SystemMessage(timestamp=1, content="", sections=patch),
        ]
    )
    assert replay is not None
    assert replay.sections == dict(current)


def test_patching_an_existing_section_keeps_the_section_order() -> None:
    """只换内容、不增删节时，重放顺序与首次渲染完全一致。

    新增的节只能追加在末尾——这是 ``sections`` 的插入顺序决定的，也是为什么
    分节集合要稳定：顺序一变，模型看到的上下文顺序就变了。
    """
    previous = sections_of()
    current = sections_of(cwd="/work/other")
    patch = diff_system_prompt_sections(previous, current)
    assert patch is not None

    replay = get_current_system_message(
        [
            SystemMessage(timestamp=0, content="", sections=dict(previous)),
            SystemMessage(timestamp=1, content="", sections=patch),
        ]
    )
    assert replay is not None
    assert list(replay.sections or {}) == list(current)
    assert system_message_text(replay) == system_message_text(
        SystemMessage(timestamp=0, content="", sections=dict(current))
    )


def test_builtin_rules_mention_untrusted_content() -> None:
    """有外部工具时，规则节必须写明 ``<untrusted-content>`` 是数据。"""
    with_external = sections_of(selected_tools=[*ENCODING_TOOL_NAMES, "webfetch"])
    assert "<untrusted-content>" in with_external["rules"]

    mcp_only = sections_of(selected_tools=[*ENCODING_TOOL_NAMES, "mcp__remote__add"])
    assert "<untrusted-content>" in mcp_only["rules"]

    without = sections_of()
    assert "<untrusted-content>" not in without["rules"]
