"""SkillsLoader：发现路径、frontmatter 解析、冲突、刷新、权限检查。

这些测试全部在真实目录树上跑，因为发现路径的顺序与覆盖是本切片的契约本身。
"""

from __future__ import annotations

from pathlib import Path

from skill_files import write_skill

from braid_coding_agent.permissions.engine import PermissionEngine, PermissionSettings
from braid_coding_agent.skills.loader import (
    PROJECT_SKILLS_DIRNAME,
    USER_SKILLS_DIRNAME,
    SkillDocument,
    SkillsLoader,
    check_skill_access,
    parse_skill_document,
)


def test_parse_yaml_frontmatter() -> None:
    text = (
        "---\n"
        "name: pdf-form\n"
        "description: 填写 PDF 表单\n"
        "disable-model-invocation: true\n"
        "allowed-tools: [read, bash]\n"
        "---\n"
        "# 正文\n\n步骤。"
    )
    doc, diagnostics = parse_skill_document(text, source="project", path="/x/SKILL.md")
    assert doc is not None
    assert doc.name == "pdf-form"
    assert doc.description == "填写 PDF 表单"
    assert doc.disable_model_invocation is True
    assert doc.allowed_tools == ("read", "bash")
    assert doc.body.strip() == "# 正文\n\n步骤。"
    assert diagnostics == ()


def test_parse_toml_frontmatter_for_project_convention() -> None:
    text = (
        "+++\n"
        'name = "commit"\n'
        'description = "生成提交"\n'
        'allowed-tools = ["read", "bash"]\n'
        "+++\n"
        "正文"
    )
    doc, _ = parse_skill_document(text, source="project", path="/x/SKILL.md")
    assert doc is not None
    assert doc.name == "commit"
    assert doc.allowed_tools == ("read", "bash")


def test_argument_hint_and_user_invocable_are_parsed() -> None:
    text = (
        "---\n"
        "name: review\n"
        "description: 审查代码\n"
        "argument-hint: [pr-number]\n"
        "user-invocable: false\n"
        "---\n"
        "正文"
    )
    doc, diagnostics = parse_skill_document(text, source="project", path="/x/SKILL.md")
    assert doc is not None
    assert doc.argument_hint == "[pr-number]"
    assert doc.user_invocable is False
    assert diagnostics == ()


def test_new_permission_mode_does_not_require_a_legacy_restriction() -> None:
    text = "---\ndescription: 自动审核\npermission: auto\n---\n正文"
    doc, diagnostics = parse_skill_document(text, source="project", path="/x/SKILL.md")

    assert doc is not None
    assert doc.permission == "auto"
    assert doc.restriction is None
    assert diagnostics == ()


def test_legacy_permission_mode_is_split_into_mode_and_restriction() -> None:
    text = "---\ndescription: 只读技能\npermission: read-only\n---\n正文"
    doc, diagnostics = parse_skill_document(text, source="project", path="/x/SKILL.md")

    assert doc is not None
    assert doc.permission == "default"
    assert doc.restriction == "read-only"
    assert diagnostics == ()


def test_invocation_flags_default_to_both_sides_allowed() -> None:
    doc, _ = parse_skill_document(
        "---\ndescription: 默认\n---\n正文", source="project", path="/x/SKILL.md"
    )
    assert doc is not None
    assert doc.user_invocable is True
    assert doc.argument_hint is None


def test_both_directions_closed_is_rejected_with_diagnostic() -> None:
    """两个开关同时关上，模型与用户都拿不到这份技能，等于写错了。"""
    text = (
        "---\n"
        "description: 谁都调不到\n"
        "disable-model-invocation: true\n"
        "user-invocable: false\n"
        "---\n正文"
    )
    doc, diagnostics = parse_skill_document(text, source="project", path="/x/SKILL.md")
    assert doc is None
    assert any("无法" in str(item.message) for item in diagnostics)


def test_argument_hint_must_be_a_string() -> None:
    doc, diagnostics = parse_skill_document(
        "---\ndescription: 坏提示\nargument-hint: [1, 2]\n---\n正文",
        source="project",
        path="/x/SKILL.md",
    )
    assert doc is None
    assert any("argument-hint" in item.message for item in diagnostics)


def test_name_defaults_to_parent_directory() -> None:
    text = "---\ndescription: 没有名字\n---\n正文"
    doc, _ = parse_skill_document(text, source="project", path="/skills/my-skill/SKILL.md")
    assert doc is not None
    assert doc.name == "my-skill"


def test_missing_description_is_rejected_with_diagnostic() -> None:
    doc, diagnostics = parse_skill_document(
        "---\nname: broken\n---\n正文", source="project", path="/x/SKILL.md"
    )
    assert doc is None
    assert any("description" in str(item.message) for item in diagnostics)


def test_bad_frontmatter_is_reported_not_silently_dropped() -> None:
    doc, diagnostics = parse_skill_document(
        "---\nname: [unclosed\n---\n正文", source="project", path="/x/SKILL.md"
    )
    assert doc is None
    assert diagnostics


def test_no_frontmatter_is_not_a_skill() -> None:
    doc, _ = parse_skill_document("# 只是文档\n", source="project", path="/x/SKILL.md")
    assert doc is None


def test_project_skill_is_discovered(workspace: Path) -> None:
    write_skill(workspace / PROJECT_SKILLS_DIRNAME, "review-code", description="审查代码")
    loader = SkillsLoader(cwd=workspace, agent_dir=workspace / "agent")
    names = [doc.name for doc in loader.documents]
    assert "review-code" in names


def test_claude_compat_directory_is_discovered(workspace: Path) -> None:
    write_skill(workspace / ".claude" / "skills", "claude-skill", description="兼容技能")
    loader = SkillsLoader(cwd=workspace, agent_dir=workspace / "agent")
    names = [doc.name for doc in loader.documents]
    assert "claude-skill" in names


def test_user_skill_is_discovered(workspace: Path) -> None:
    write_skill(workspace / "agent" / USER_SKILLS_DIRNAME, "user-skill", description="全局技能")
    loader = SkillsLoader(cwd=workspace, agent_dir=workspace / "agent")
    names = [doc.name for doc in loader.documents]
    assert "user-skill" in names


def test_only_config_root_user_skills_are_scanned(workspace: Path) -> None:
    """全局技能只从配置根 ~/.braid/skills 读，父目录不再是第二个用户级来源。"""
    project = workspace / "project"
    project.mkdir()
    braid_home = workspace / "home" / ".braid"
    write_skill(workspace / "home" / USER_SKILLS_DIRNAME, "from-parent", description="父目录")
    write_skill(braid_home / USER_SKILLS_DIRNAME, "from-config-root", description="配置根")
    loader = SkillsLoader(cwd=project, agent_dir=braid_home)
    names = {doc.name for doc in loader.documents}

    assert "from-config-root" in names
    assert "from-parent" not in names


def test_project_skill_wins_collision_with_warning(workspace: Path) -> None:
    write_skill(
        workspace / "agent" / USER_SKILLS_DIRNAME,
        "same",
        description="全局版本",
        body="全局正文",
    )
    write_skill(
        workspace / PROJECT_SKILLS_DIRNAME,
        "same",
        description="项目版本",
        body="项目正文",
    )
    loader = SkillsLoader(cwd=workspace, agent_dir=workspace / "agent")
    docs = [doc for doc in loader.documents if doc.name == "same"]
    assert len(docs) == 1
    assert docs[0].description == "项目版本"
    assert docs[0].source == "project"
    assert any(w.kind == "collision" and "same" in w.message for w in loader.diagnostics)


def test_disable_model_invocation_hidden_from_prompt_but_visible_to_user(workspace: Path) -> None:
    write_skill(
        workspace / PROJECT_SKILLS_DIRNAME,
        "manual-only",
        description="只显式加载",
        extra="disable-model-invocation: true\n",
    )
    write_skill(workspace / PROJECT_SKILLS_DIRNAME, "normal", description="正常技能")
    loader = SkillsLoader(cwd=workspace, agent_dir=workspace / "agent")
    prompt_names = [skill.name for skill in loader.prompt_skills()]
    assert "normal" in prompt_names
    assert "manual-only" not in prompt_names
    user_names = [doc.name for doc in loader.documents]
    assert "manual-only" in user_names


def test_refresh_detects_file_change(workspace: Path) -> None:
    write_skill(workspace / PROJECT_SKILLS_DIRNAME, "evolving", description="旧说明")
    loader = SkillsLoader(cwd=workspace, agent_dir=workspace / "agent")
    digest_before = loader.digest
    assert loader.refresh() is False
    assert loader.digest == digest_before
    write_skill(workspace / PROJECT_SKILLS_DIRNAME, "evolving", description="新说明", body="新正文")
    assert loader.refresh() is True
    assert loader.digest != digest_before
    docs = [doc for doc in loader.documents if doc.name == "evolving"]
    assert docs[0].description == "新说明"


def test_refresh_detects_flag_change_only(workspace: Path) -> None:
    """只改调用开关也要刷新：清单内容变了，正文与说明没变。"""
    write_skill(workspace / PROJECT_SKILLS_DIRNAME, "flags", description="开关")
    loader = SkillsLoader(cwd=workspace, agent_dir=workspace / "agent")
    digest_before = loader.digest
    write_skill(
        workspace / PROJECT_SKILLS_DIRNAME,
        "flags",
        description="开关",
        extra="disable-model-invocation: true\n",
    )
    assert loader.refresh() is True
    assert loader.digest != digest_before
    assert loader.prompt_skills() == ()


def test_find_by_name(workspace: Path) -> None:
    write_skill(workspace / PROJECT_SKILLS_DIRNAME, "lookup", body="SPECIAL_BODY")
    loader = SkillsLoader(cwd=workspace, agent_dir=workspace / "agent")
    found = loader.find("lookup")
    assert found is not None
    assert "SPECIAL_BODY" in found.body
    assert loader.find("missing") is None


def test_empty_sources_produce_empty_loader(workspace: Path) -> None:
    loader = SkillsLoader(cwd=workspace, agent_dir=workspace / "agent")
    assert loader.documents == ()
    assert loader.prompt_skills() == ()
    assert loader.diagnostics == ()


def test_prompt_skills_carry_file_path(workspace: Path) -> None:
    path = write_skill(workspace / PROJECT_SKILLS_DIRNAME, "path-demo", description="路径")
    loader = SkillsLoader(cwd=workspace, agent_dir=workspace / "agent")
    skills = loader.prompt_skills()
    assert len(skills) == 1
    assert skills[0].file_path == str(path.resolve())
    assert skills[0].description == "路径"


# ------------------------------------------------------------------ 权限检查


def _doc(tools: tuple[str, ...] = (), permission: str | None = None) -> SkillDocument:
    return SkillDocument(
        name="demo",
        description="d",
        file_path="/skills/demo/SKILL.md",
        base_dir="/skills/demo",
        source="project",
        disable_model_invocation=False,
        allowed_tools=tools,
        permission=permission,
        body="正文",
    )


def test_access_allows_when_no_requirements(workspace: Path) -> None:
    engine = PermissionEngine(settings=PermissionSettings(mode="full"), cwd=str(workspace))
    result = check_skill_access(_doc(), engine, cwd=str(workspace))
    assert result.allowed is True
    assert result.denied_tools == ()


def test_access_denies_tool_blocked_by_read_only_mode(workspace: Path) -> None:
    engine = PermissionEngine(
        settings=PermissionSettings(mode="default", restriction="read-only"),
        cwd=str(workspace),
    )
    result = check_skill_access(_doc(tools=("write",)), engine, cwd=str(workspace))
    assert result.allowed is False
    assert "write" in result.denied_tools


def test_access_allows_read_tool_in_read_only_mode(workspace: Path) -> None:
    engine = PermissionEngine(
        settings=PermissionSettings(mode="default", restriction="read-only"),
        cwd=str(workspace),
    )
    result = check_skill_access(_doc(tools=("read",)), engine, cwd=str(workspace))
    assert result.allowed is True


def test_access_denies_when_permission_mode_too_low(workspace: Path) -> None:
    engine = PermissionEngine(
        settings=PermissionSettings(mode="default", restriction="read-only"),
        cwd=str(workspace),
    )
    result = check_skill_access(_doc(permission="full"), engine, cwd=str(workspace))
    assert result.allowed is False
    assert result.reason


def test_access_allows_when_permission_mode_satisfied(workspace: Path) -> None:
    engine = PermissionEngine(settings=PermissionSettings(mode="full"), cwd=str(workspace))
    result = check_skill_access(_doc(permission="default"), engine, cwd=str(workspace))
    assert result.allowed is True


def test_access_denies_when_no_engine_but_requirements_exist(workspace: Path) -> None:
    """没有权限引擎却声明了需求时失败关闭，不能悄悄放行。"""
    result = check_skill_access(_doc(tools=("bash",)), None, cwd=str(workspace))
    assert result.allowed is False
