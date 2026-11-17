"""项目上下文文件：名字优先级、向上查找顺序、总长度上限。

测试全部在 ``workspace`` 里造目录树：上下文文件的行为是"沿父目录链找"，用真实路径
才能验证顺序；用 mock 文件系统只能验证"函数被调用了"。
"""

from __future__ import annotations

from pathlib import Path

from braid_coding_agent.prompt import (
    context_files as module,
)
from braid_coding_agent.prompt import load_context_file_from_dir, load_project_context_files


def write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


# ------------------------------------------------------------------ 单目录


def test_agents_md_is_found(workspace: Path) -> None:
    write(workspace / "AGENTS.md", "项目规则")
    found = load_context_file_from_dir(workspace)
    assert found is not None
    assert found.content == "项目规则"
    assert found.path == str(workspace / "AGENTS.md")


def test_override_wins_over_plain(workspace: Path) -> None:
    """``AGENTS.override.md`` 是给人临时盖掉规则用的，优先级最高。"""
    write(workspace / "AGENTS.override.md", "临时规则")
    write(workspace / "AGENTS.md", "常规规则")
    found = load_context_file_from_dir(workspace)
    assert found is not None
    assert found.content == "临时规则"


def test_claude_md_is_the_fallback(workspace: Path) -> None:
    """没有 AGENTS 系列时读 ``CLAUDE.md``：同一个仓库里常常两种都有。"""
    write(workspace / "CLAUDE.md", "Claude 规则")
    found = load_context_file_from_dir(workspace)
    assert found is not None
    assert found.content == "Claude 规则"


def test_uppercase_extension_is_recognised(workspace: Path) -> None:
    write(workspace / "AGENTS.MD", "大写扩展名")
    found = load_context_file_from_dir(workspace)
    assert found is not None
    assert found.content == "大写扩展名"


def test_directory_with_the_same_name_is_skipped(workspace: Path) -> None:
    """名字对但是目录：当成"没有"，不要让它把下一个候选挡住。"""
    (workspace / "AGENTS.md").mkdir()
    write(workspace / "CLAUDE.md", "备选")
    found = load_context_file_from_dir(workspace)
    assert found is not None
    assert found.content == "备选"


def test_missing_directory_returns_none(workspace: Path) -> None:
    assert load_context_file_from_dir(workspace / "nope") is None


def test_bom_is_stripped(workspace: Path) -> None:
    """带 BOM 的文件来自 Windows 编辑器；BOM 留在提示词开头会被模型当成正文。"""
    write(workspace / "AGENTS.md", "\ufeff规则")
    found = load_context_file_from_dir(workspace)
    assert found is not None
    assert found.content == "规则"


# ------------------------------------------------------------------ 向上查找


def test_ancestors_are_ordered_from_root_to_cwd(workspace: Path) -> None:
    """最外层先渲染，``cwd`` 自己那份最后——越具体的规则越靠后。"""
    root = workspace / "repo"
    nested = root / "packages" / "app"
    write(root / "AGENTS.md", "仓库级")
    write(nested / "AGENTS.md", "包级")

    files = load_project_context_files(nested)

    assert [item.content for item in files] == ["仓库级", "包级"]


def test_agent_dir_file_comes_first(workspace: Path) -> None:
    """全局 AGENTS.md 放在配置根（agent_dir 的父目录），最先渲染，代表用户级偏好。"""
    braid_home = workspace / "home" / ".braid"
    agent_dir = braid_home / "agent"
    project = workspace / "repo"
    write(braid_home / "AGENTS.md", "全局")
    write(project / "AGENTS.md", "项目")

    files = load_project_context_files(project, agent_dir=agent_dir)

    assert [item.content for item in files] == ["全局", "项目"]


def test_agents_md_inside_agent_dir_is_not_the_global_file(workspace: Path) -> None:
    """全局文件在 ~/.braid，不再从 ~/.braid/agent 读；老位置不应被当成全局偏好。"""
    braid_home = workspace / "home" / ".braid"
    agent_dir = braid_home / "agent"
    project = workspace / "repo"
    write(agent_dir / "AGENTS.md", "旧位置")
    write(project / "AGENTS.md", "项目")

    files = load_project_context_files(project, agent_dir=agent_dir)

    assert [item.content for item in files] == ["项目"]


def test_no_agent_dir_means_no_global_file(workspace: Path) -> None:
    project = workspace / "repo"
    write(project / "AGENTS.md", "项目")

    files = load_project_context_files(project)

    assert [item.content for item in files] == ["项目"]


def test_each_directory_contributes_at_most_one_file(workspace: Path) -> None:
    """同一目录里 AGENTS.md 与 CLAUDE.md 并存时只取优先的那个，不叠加。"""
    project = workspace / "repo"
    write(project / "AGENTS.md", "A")
    write(project / "CLAUDE.md", "C")

    files = load_project_context_files(project)

    assert [item.content for item in files] == ["A"]


def test_empty_file_is_kept(workspace: Path) -> None:
    """空文件也是"这个目录被声明过"，保留它让提示词形状与磁盘一致。"""
    project = workspace / "repo"
    write(project / "AGENTS.md", "")
    write(project.parent / "AGENTS.md", "外层")

    files = load_project_context_files(project)

    assert [item.content for item in files] == ["外层", ""]


# ------------------------------------------------------------------ 预算


def test_budget_truncates_the_outermost_file_first(workspace: Path) -> None:
    """超预算时先牺牲离 ``cwd`` 最远的那份：最具体的规则最不可替代。"""
    root = workspace / "repo"
    nested = root / "app"
    write(root / "AGENTS.md", "R" * 100)
    write(nested / "AGENTS.md", "N" * 100)

    files = load_project_context_files(nested, max_total_chars=130)

    assert files[-1].content == "N" * 100
    outer = files[0]
    assert outer.content.startswith("R" * 30)
    assert "[... truncated 70 characters ...]" in outer.content


def test_budget_drops_files_that_get_no_share(workspace: Path) -> None:
    root = workspace / "repo"
    nested = root / "app"
    write(root / "AGENTS.md", "R" * 100)
    write(nested / "AGENTS.md", "N" * 100)

    files = load_project_context_files(nested, max_total_chars=50)

    assert [item.content for item in files] == ["N" * 50 + "\n\n[... truncated 50 characters ...]"]


def test_zero_budget_means_unlimited(workspace: Path) -> None:
    project = workspace / "repo"
    write(project / "AGENTS.md", "X" * 500)

    files = load_project_context_files(project, max_total_chars=0)

    assert files[0].content == "X" * 500


def test_default_budget_is_used_when_unspecified() -> None:
    assert module.DEFAULT_MAX_TOTAL_CHARS > 0
