"""子代理定义文件：TOML frontmatter、目录层级与失败关闭。"""

from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

from braid_coding_agent.subagents.definitions import (
    BUILTIN_SPECS,
    DefinitionError,
    definition_by_name,
    load_definitions,
    parse_definition,
)
from braid_coding_agent.tools import BUILTIN_TOOL_NAMES

KNOWN = tuple(BUILTIN_TOOL_NAMES)


def definition(
    *,
    name: str = "reviewer",
    description: str = "审阅改动",
    tools: str = '["read", "grep"]',
    permission_mode: str = "read-only",
    extra: str = "",
    body: str = "你是一名审阅者。只读文件，给出结论。",
) -> str:
    return textwrap.dedent(
        f"""
        +++
        name = "{name}"
        description = "{description}"
        tools = {tools}
        permission_mode = "{permission_mode}"
        {extra}
        +++
        {body}
        """
    ).lstrip()


def test_builtin_agents_are_read_only_explore_and_writable_general() -> None:
    explore = definition_by_name(BUILTIN_SPECS, "explore")
    general = definition_by_name(BUILTIN_SPECS, "general")
    assert explore is not None and general is not None
    assert explore.tools == ("read", "grep", "find", "ls")
    assert explore.permission_mode == "read-only"
    assert general.permission_mode == "full"
    assert "write" in general.tools and "bash" in general.tools
    assert all(spec.system_prompt.strip() for spec in BUILTIN_SPECS)


def test_frontmatter_and_body_are_split() -> None:
    spec = parse_definition(definition(), where="reviewer.md", known_tools=KNOWN)
    assert spec.name == "reviewer"
    assert spec.description == "审阅改动"
    assert spec.system_prompt == "你是一名审阅者。只读文件，给出结论。"
    assert spec.tools == ("read", "grep")
    assert spec.permission_mode == "read-only"
    assert spec.model is None
    assert spec.max_turns > 0
    assert spec.source == "reviewer.md"


def test_model_and_max_turns_are_optional() -> None:
    spec = parse_definition(
        definition(extra='model = "deepseek/deepseek-chat"\nmax_turns = 7\n'),
        where="reviewer.md",
        known_tools=KNOWN,
    )
    assert spec.model == "deepseek/deepseek-chat"
    assert spec.max_turns == 7


def test_missing_frontmatter_fails_with_the_file_name() -> None:
    with pytest.raises(DefinitionError) as excinfo:
        parse_definition("只是一段提示词", where="bare.md", known_tools=KNOWN)
    assert "bare.md" in str(excinfo.value)


def test_unknown_frontmatter_key_fails() -> None:
    with pytest.raises(DefinitionError) as excinfo:
        parse_definition(definition(extra="max_depth = 5\n"), where="bad.md", known_tools=KNOWN)
    assert "max_depth" in str(excinfo.value)
    assert "bad.md" in str(excinfo.value)


def test_unknown_tool_fails() -> None:
    with pytest.raises(DefinitionError) as excinfo:
        parse_definition(definition(tools='["read", "rm_rf"]'), where="bad.md", known_tools=KNOWN)
    assert "rm_rf" in str(excinfo.value)


def test_invalid_permission_mode_fails() -> None:
    with pytest.raises(DefinitionError) as excinfo:
        parse_definition(definition(permission_mode="root"), where="bad.md", known_tools=KNOWN)
    assert "permission_mode" in str(excinfo.value)


def test_empty_system_prompt_fails() -> None:
    with pytest.raises(DefinitionError) as excinfo:
        parse_definition(definition(body="   "), where="bad.md", known_tools=KNOWN)
    assert "系统提示词" in str(excinfo.value)


def test_invalid_name_fails() -> None:
    with pytest.raises(DefinitionError) as excinfo:
        parse_definition(definition(name="../escape"), where="bad.md", known_tools=KNOWN)
    assert "name" in str(excinfo.value)


def test_project_definition_overrides_global_and_builtin(tmp_path: Path) -> None:
    agent_dir = tmp_path / "agent"
    project = tmp_path / "project"
    (agent_dir / "agents").mkdir(parents=True)
    (project / ".braid" / "agents").mkdir(parents=True)
    (agent_dir / "agents" / "reviewer.md").write_text(
        definition(description="全局审阅"), encoding="utf-8"
    )
    (project / ".braid" / "agents" / "reviewer.md").write_text(
        definition(description="项目审阅"), encoding="utf-8"
    )
    (project / ".braid" / "agents" / "explore.md").write_text(
        definition(name="explore", description="项目探索"), encoding="utf-8"
    )
    specs = load_definitions(agent_dir=agent_dir, cwd=str(project), known_tools=KNOWN)
    assert definition_by_name(specs, "reviewer").description == "项目审阅"  # type: ignore[union-attr]
    assert definition_by_name(specs, "explore").description == "项目探索"  # type: ignore[union-attr]
    assert len([spec for spec in specs if spec.name == "reviewer"]) == 1
    assert definition_by_name(specs, "general").source == "builtin"  # type: ignore[union-attr]


def test_broken_file_in_a_directory_stops_loading(tmp_path: Path) -> None:
    agent_dir = tmp_path / "agent"
    project = tmp_path / "project"
    (agent_dir / "agents").mkdir(parents=True)
    project.mkdir(parents=True)
    (agent_dir / "agents" / "broken.md").write_text("+++\nname = [\n", encoding="utf-8")
    with pytest.raises(DefinitionError) as excinfo:
        load_definitions(agent_dir=agent_dir, cwd=str(project), known_tools=KNOWN)
    assert "broken.md" in str(excinfo.value)


def test_absent_directories_are_normal(tmp_path: Path) -> None:
    specs = load_definitions(
        agent_dir=tmp_path / "agent", cwd=str(tmp_path / "project"), known_tools=KNOWN
    )
    assert specs == BUILTIN_SPECS
