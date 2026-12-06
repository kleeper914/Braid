"""子代理定义文件：YAML/TOML frontmatter、目录层级与容错加载。"""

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
from braid_coding_agent.subagents.settings import SubagentSpec, resolve_tools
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
    background = definition_by_name(BUILTIN_SPECS, "background")
    assert explore is not None and general is not None and background is not None
    assert explore.tools == ("read", "grep", "find", "ls")
    assert explore.permission_mode == "default"
    assert explore.restriction == "read-only"
    assert general.permission_mode == "full"
    assert "write" in general.tools and "bash" in general.tools
    assert background.tools is None
    assert background.isolation == "none"
    assert all(spec.system_prompt.strip() for spec in BUILTIN_SPECS)


def test_frontmatter_and_body_are_split() -> None:
    spec = parse_definition(definition(), where="reviewer.md", known_tools=KNOWN)
    assert spec.name == "reviewer"
    assert spec.description == "审阅改动"
    assert spec.system_prompt == "你是一名审阅者。只读文件，给出结论。"
    assert spec.tools == ("read", "grep")
    assert spec.permission_mode == "default"
    assert spec.restriction == "read-only"
    assert spec.permission_label == "read-only"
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


def test_unknown_frontmatter_key_is_ignored_and_reported() -> None:
    issues = []
    spec = parse_definition(
        definition(extra="max_depth = 5\n"),
        where="bad.md",
        known_tools=KNOWN,
        diagnostics=issues,
    )
    assert spec.name == "reviewer"
    assert spec.tools == ("read", "grep")
    assert [issue.kind for issue in issues] == ["ignored"]
    assert "max_depth" in issues[0].message
    assert issues[0].path == "bad.md"


def test_unknown_tool_is_dropped_and_reported() -> None:
    issues = []
    spec = parse_definition(
        definition(tools='["read", "rm_rf"]'),
        where="bad.md",
        known_tools=KNOWN,
        diagnostics=issues,
    )
    assert spec.tools == ("read",)
    assert "rm_rf" in issues[0].message
    assert "已忽略" in issues[0].message


def test_invalid_permission_mode_falls_back_to_inherit() -> None:
    issues = []
    spec = parse_definition(
        definition(permission_mode="root"),
        where="bad.md",
        known_tools=KNOWN,
        diagnostics=issues,
    )
    assert spec.permission_mode is None
    assert "permissionMode" in issues[0].message


def test_empty_system_prompt_fails() -> None:
    with pytest.raises(DefinitionError) as excinfo:
        parse_definition(definition(body="   "), where="bad.md", known_tools=KNOWN)
    assert "系统提示词" in str(excinfo.value)


def test_invalid_name_falls_back_to_the_file_stem() -> None:
    issues = []
    spec = parse_definition(
        definition(name="../escape"),
        where="bad.md",
        known_tools=KNOWN,
        diagnostics=issues,
    )
    assert spec.name == "bad"
    assert "name" in issues[0].message
    assert "按文件名" in issues[0].message


def test_missing_name_uses_the_file_stem() -> None:
    issues = []
    spec = parse_definition(
        "---\ndescription: 没有名字\ntools: [read]\n---\n你只读文件。\n",
        where="helper.md",
        known_tools=KNOWN,
        diagnostics=issues,
    )
    assert spec.name == "helper"
    assert "name" in issues[0].message


def test_non_string_frontmatter_keys_are_ignored() -> None:
    issues = []
    spec = parse_definition(
        "---\n1: 数字键\n~: 空键\nname: helper\ndescription: 键类型不对\ntools: [read]\n---\n"
        "你只读文件。\n",
        where="helper.md",
        known_tools=KNOWN,
        diagnostics=issues,
    )
    assert spec.name == "helper"
    assert spec.tools == ("read",)
    assert [issue.kind for issue in issues] == ["ignored"]
    assert "1" in issues[0].message


def test_missing_description_falls_back_to_the_body_first_line() -> None:
    issues = []
    spec = parse_definition(
        "---\nname: helper\ntools: [read]\n---\n你只读文件，负责定位实现。\n第二行说明。\n",
        where="helper.md",
        known_tools=KNOWN,
        diagnostics=issues,
    )
    assert spec.description == "你只读文件，负责定位实现。"
    assert "description" in issues[0].message


def test_non_string_hook_keys_are_ignored_and_the_rest_load() -> None:
    issues = []
    spec = parse_definition(
        yaml_definition(extra="hooks:\n  1: echo skip\n  Stop: echo done\n"),
        where="bad.md",
        known_tools=KNOWN,
        diagnostics=issues,
    )
    assert spec.hooks == {"Stop": "echo done"}
    assert any("hooks" in issue.message for issue in issues)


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
    scan = load_definitions(agent_dir=agent_dir, cwd=str(project), known_tools=KNOWN)
    specs = scan.specs
    assert definition_by_name(specs, "reviewer").description == "项目审阅"  # type: ignore[union-attr]
    assert definition_by_name(specs, "explore").description == "项目探索"  # type: ignore[union-attr]
    assert len([spec for spec in specs if spec.name == "reviewer"]) == 1
    assert definition_by_name(specs, "general").source == "builtin"  # type: ignore[union-attr]


def test_broken_file_is_skipped_and_the_rest_still_loads(tmp_path: Path) -> None:
    agent_dir = tmp_path / "agent"
    project = tmp_path / "project"
    (agent_dir / "agents").mkdir(parents=True)
    (project / ".braid" / "agents").mkdir(parents=True)
    (agent_dir / "agents" / "broken.md").write_text("+++\nname = [\n", encoding="utf-8")
    (agent_dir / "agents" / "helper.md").write_text(definition(name="helper"), encoding="utf-8")

    scan = load_definitions(agent_dir=agent_dir, cwd=str(project), known_tools=KNOWN)

    assert definition_by_name(scan.specs, "helper") is not None
    assert [issue.kind for issue in scan.diagnostics] == ["skipped"]
    assert "broken.md" in scan.diagnostics[0].path
    assert "frontmatter" in scan.diagnostics[0].message


def test_file_with_unknown_fields_still_loads_through_the_directory_scan(
    tmp_path: Path,
) -> None:
    agent_dir = tmp_path / "agent"
    project = tmp_path / "project"
    (project / ".braid" / "agents").mkdir(parents=True)
    (project / ".braid" / "agents" / "colorful.md").write_text(
        "---\nname: colorful\ndescription: 带未知字段\ncolor: blue\ntools: [read]\n---\n"
        "你只读文件。\n",
        encoding="utf-8",
    )

    scan = load_definitions(agent_dir=agent_dir, cwd=str(project), known_tools=KNOWN)

    assert definition_by_name(scan.specs, "colorful") is not None
    assert [issue.kind for issue in scan.diagnostics] == ["ignored"]
    assert "color" in scan.diagnostics[0].message


def test_absent_directories_are_normal(tmp_path: Path) -> None:
    scan = load_definitions(
        agent_dir=tmp_path / "agent", cwd=str(tmp_path / "project"), known_tools=KNOWN
    )
    assert scan.specs == BUILTIN_SPECS
    assert scan.diagnostics == ()


def yaml_definition(
    *,
    name: str = "reviewer",
    description: str = "审阅改动",
    extra: str = "",
    body: str = "你是一名审阅者。只读文件，给出结论。",
) -> str:
    """一份 YAML frontmatter 的定义，供新字段测试复用。"""
    return (
        "---\n"
        f"name: {name}\n"
        f"description: {description}\n"
        "tools: [read, grep]\n"
        "permissionMode: read-only\n"
        "maxTurns: 9\n"
        f"{extra}"
        "---\n"
        f"{body}\n"
    )


def test_yaml_frontmatter_parses_all_supported_fields() -> None:
    spec = parse_definition(
        yaml_definition(
            extra=(
                "disallowedTools: [bash]\n"
                "skills: [lint, review]\n"
                "mcpServers: [filesystem]\n"
                "memory: project\n"
                "isolation: worktree\n"
                "hooks:\n"
                "  Stop: echo done\n"
                "  PreToolUse: [echo pre]\n"
            )
        ),
        where="reviewer.md",
        known_tools=KNOWN,
    )
    assert spec.name == "reviewer"
    assert spec.tools == ("read", "grep")
    assert spec.disallowed_tools == ("bash",)
    assert spec.skills == ("lint", "review")
    assert spec.mcp_servers == ("filesystem",)
    assert spec.memory == "project"
    assert spec.isolation == "worktree"
    assert spec.hooks == {"Stop": "echo done", "PreToolUse": ["echo pre"]}


def test_missing_tools_means_inherit_and_disallowed_tools_still_apply() -> None:
    spec = parse_definition(
        "---\nname: helper\ndescription: 继承工具\ndisallowedTools: [write]\n---\n"
        "你继承父会话的工具。\n",
        where="helper.md",
        known_tools=KNOWN,
    )
    assert spec.tools is None
    assert resolve_tools(spec, ("read", "write", "bash")) == ("read", "bash")


def test_overlapping_tools_are_removed_from_the_whitelist() -> None:
    issues = []
    spec = parse_definition(
        yaml_definition(extra="disallowedTools: [grep]\n"),
        where="reviewer.md",
        known_tools=KNOWN,
        diagnostics=issues,
    )
    assert spec.tools == ("read",)
    assert spec.disallowed_tools == ("grep",)
    assert "grep" in issues[0].message


def test_permission_mode_inherit_and_empty_tool_list_are_supported() -> None:
    spec = parse_definition(
        "---\nname: quiet\ndescription: 无工具\npermissionMode: inherit\ntools: []\n---\n"
        "你没有工具。\n",
        where="quiet.md",
        known_tools=KNOWN,
    )
    assert spec.tools == ()
    assert spec.permission_mode is None


def test_invalid_memory_isolation_and_hooks_fall_back() -> None:
    memory_issues = []
    memory_spec = parse_definition(
        yaml_definition(extra="memory: shared\n"),
        where="bad.md",
        known_tools=KNOWN,
        diagnostics=memory_issues,
    )
    assert memory_spec.memory == "none"
    assert "memory" in memory_issues[0].message

    isolation_issues = []
    isolation_spec = parse_definition(
        yaml_definition(extra="isolation: container\n"),
        where="bad.md",
        known_tools=KNOWN,
        diagnostics=isolation_issues,
    )
    assert isolation_spec.isolation == "inherit"
    assert "isolation" in isolation_issues[0].message

    hooks_issues = []
    hooks_spec = parse_definition(
        yaml_definition(extra="hooks:\n  Stop: 3\n"),
        where="bad.md",
        known_tools=KNOWN,
        diagnostics=hooks_issues,
    )
    assert hooks_spec.hooks == {}
    assert "hooks.Stop" in hooks_issues[0].message


def test_mixed_frontmatter_aliases_keep_the_first_value() -> None:
    issues = []
    spec = parse_definition(
        yaml_definition(extra="max_turns: 3\n"),
        where="reviewer.md",
        known_tools=KNOWN,
        diagnostics=issues,
    )
    assert spec.max_turns == 9
    assert "maxTurns" in issues[0].message
    assert "保留第一次" in issues[0].message


def test_toml_legacy_definition_still_loads() -> None:
    text = textwrap.dedent(
        """
        +++
        name = "legacy"
        description = "旧格式"
        tools = ["read"]
        permission_mode = "read-only"
        max_turns = 5
        +++
        你是旧格式定义。
        """
    ).lstrip()
    spec = parse_definition(text, where="legacy.md", known_tools=KNOWN)
    assert spec.name == "legacy"
    assert spec.tools == ("read",)
    assert spec.permission_mode == "default"
    assert spec.restriction == "read-only"
    assert spec.permission_label == "read-only"
    assert spec.max_turns == 5


def test_resolve_tools_uses_the_whitelist_when_present() -> None:
    spec = SubagentSpec(
        name="reader",
        description="只读",
        system_prompt="只读。",
        tools=("read", "grep"),
        disallowed_tools=("grep",),
    )
    # 定义层会拒绝这种输入；纯函数仍然按"先白名单、再排除"给出确定结果。
    assert resolve_tools(spec, ("read", "write")) == ("read",)
