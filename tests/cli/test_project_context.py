"""S22 CLI 项目上下文：``AGENTS.md`` / ``CLAUDE.md`` 真的进了请求（faux 离线）。

缺陷的形状是"库层有完整实现，产品装配没调用它"，所以断言点必须落在进程之外：

- **会话文件**：第一条系统消息的 ``sections.project_context``。JSON 模式的事件流里
  没有系统消息（它是转录的基线，不是事件），落盘文件才是"模型实际收到什么"的证据；
- **恢复后的补丁**：第二次跑同一会话时，新出现的系统消息只带 ``project_context``
  这一节——说明差异计算把它当成一次真实变化，而不是重发整份提示词；
- **REPL**：同一条装配路径，落盘内容与 print 模式一致。

所有用例把 ``HOME`` 指到临时目录：``~/.pi/agent/AGENTS.md`` 属于用户个人偏好，
让它参与断言会让测试依赖跑测试那个人的 dotfiles。
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from pi_ai import SystemMessage, system_message_text

ROOT = Path(__file__).resolve().parents[2]
HELLO = ROOT / "fixtures" / "scripts" / "hello.json"

PATH_PATTERN = re.compile(r'<project_instructions path="([^"]+)">')


def run_cli(
    *args: str, home: Path, cwd: Path | None = None, stdin: str | None = None
) -> subprocess.CompletedProcess[str]:
    """跑一次 CLI 进程。``HOME`` 必须显式给出，理由见模块文档。"""
    return subprocess.run(
        [sys.executable, "-m", "pi_coding_agent.cli", *args],
        input=stdin,
        capture_output=True,
        text=True,
        cwd=str(cwd or ROOT),
        env={**os.environ, "HOME": str(home)},
        timeout=60.0,
    )


def prompt_once(
    project: Path,
    home: Path,
    sessions: Path,
    *extra: str,
    cwd_flag: bool = True,
) -> Path:
    """faux 单发一次提示，返回落盘的会话文件。

    ``cwd_flag=False`` 时不传 ``--cwd``，由进程工作目录决定项目根——这条路径同样
    要覆盖，因为绝大多数用户就是 ``cd 仓库 && pi-py -p ...``。
    """
    args = ["-p", "hi", "--model", "faux/faux-1", "--script", str(HELLO)]
    args += ["--session-dir", str(sessions)]
    if cwd_flag:
        args += ["--cwd", str(project)]
    args += list(extra)
    result = run_cli(*args, home=home, cwd=None if cwd_flag else project)
    assert result.returncode == 0, result.stderr
    files = sorted(sessions.rglob("*.jsonl"))
    assert len(files) == 1, files
    return files[0]


def system_sections(session_file: Path) -> list[dict[str, str]]:
    """会话文件里全部系统消息的分节表，按写入顺序。"""
    records = [
        json.loads(line)
        for line in session_file.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    return [
        record["message"]["sections"]
        for record in records
        if record["type"] == "message" and record["message"]["role"] == "system"
    ]


def rendered_request(sections: dict[str, str]) -> str:
    """把一条系统消息渲染成 Provider 实际发出的提示词文本。

    分节是存储形态，Provider 看到的是重放后的整段字符串；两者用同一个函数渲染
    （``pi_ai.wire.system_message_text``），所以这里断言的就是"请求文本包含规则"。
    """
    return system_message_text(SystemMessage(timestamp=0, content="", sections=sections))


def write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


# ------------------------------------------------------------------ 加载


def test_agents_md_reaches_the_first_system_message() -> None:
    """默认工作目录（``cd 仓库 && pi-py``）也要加载：这是最常见的用法。"""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        project = root / "project"
        write(project / "AGENTS.md", "# 项目规则\n\n- 回答必须提到 S22-SMOKE。\n")

        session = prompt_once(
            project, home=root / "home", sessions=root / "sessions", cwd_flag=False
        )
        sections = system_sections(session)
        assert len(sections) == 1
        context = sections[0]["project_context"]
        assert f'<project_instructions path="{project.resolve() / "AGENTS.md"}">' in context
        assert "S22-SMOKE" in context

        # 渲染成请求文本之后规则仍在，并且排在工具规则之后（越具体的越靠后）。
        request = rendered_request(sections[0])
        assert "S22-SMOKE" in request
        assert request.index("<rules>") < request.index("<project_context>")


def test_claude_md_is_used_when_agents_md_is_absent() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        project = root / "project"
        write(project / "CLAUDE.md", "CLAUDE 规则：只用 pytest。\n")

        session = prompt_once(project, home=root / "home", sessions=root / "sessions")

        assert "只用 pytest" in system_sections(session)[0]["project_context"]


def test_order_is_global_then_outer_then_inner() -> None:
    """全局 → 最外层 → ``cwd``：越具体的规则越靠近末尾。"""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        home = root / "home"
        project = root / "repo"
        package = project / "pkg"
        global_file = write(home / ".pi" / "agent" / "AGENTS.md", "全局规则\n")
        outer = write(project / "AGENTS.md", "仓库规则\n")
        inner = write(package / "AGENTS.md", "包规则\n")

        session = prompt_once(package, home=home, sessions=root / "sessions")

        context = system_sections(session)[0]["project_context"]
        assert PATH_PATTERN.findall(context) == [
            str(global_file.resolve()),
            str(outer.resolve()),
            str(inner.resolve()),
        ]
        assert context.index("全局规则") < context.index("仓库规则") < context.index("包规则")


@pytest.mark.parametrize("flag", ["--no-context-files", "-nc", "--no-project-context"])
def test_disable_flags_remove_the_section(flag: str) -> None:
    """三种写法是同一个开关：上游的 ``--no-context-files`` 与计划文档里的名字。"""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        project = root / "project"
        write(project / "AGENTS.md", "这条规则不该出现\n")

        session = prompt_once(project, root / "home", root / "sessions", flag)

        assert "project_context" not in system_sections(session)[0]


# -------------------------------------------------------------- 追加提示词


def test_append_system_prompt_takes_text_and_file() -> None:
    """字面文本与文件正文都进 ``addendum``，多次追加按给出顺序拼接。"""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        project = root / "project"
        write(project / "AGENTS.md", "项目规则\n")
        extra = write(root / "extra.md", "\ufeff文件里的追加规则\n")

        session = prompt_once(
            project,
            root / "home",
            root / "sessions",
            "--append-system-prompt",
            "字面追加指令。",
            "--append-system-prompt",
            str(extra),
        )

        sections = system_sections(session)[0]
        addendum = sections["addendum"]
        assert "字面追加指令。" in addendum
        assert "文件里的追加规则" in addendum
        assert "\ufeff" not in addendum, "BOM 会变成提示词里的一个不可见字符"
        assert addendum.index("字面追加指令。") < addendum.index("文件里的追加规则")
        # 用户临时补的话排在项目规则之前。
        keys = list(sections)
        assert keys.index("addendum") < keys.index("project_context")


def test_missing_append_prompt_file_is_literal_text() -> None:
    """路径不存在时按字面文本处理（上游同一语义）：选项的取值首先是文本。"""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        project = root / "project"
        project.mkdir()

        session = prompt_once(
            project,
            root / "home",
            root / "sessions",
            "--append-system-prompt",
            "不存在的路径.md",
        )

        assert "不存在的路径.md" in system_sections(session)[0]["addendum"]


def test_unreadable_append_prompt_file_is_a_cli_error() -> None:
    """读不出来就报错退出：静默退回"把文件名当提示词"会让模型行为莫名变化。"""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        project = root / "project"
        project.mkdir()
        broken = root / "broken.md"
        broken.write_bytes(b"\xff\xfe\x00bad")
        sessions = root / "sessions"

        result = run_cli(
            "-p",
            "hi",
            "--model",
            "faux/faux-1",
            "--script",
            str(HELLO),
            "--cwd",
            str(project),
            "--session-dir",
            str(sessions),
            "--append-system-prompt",
            str(broken),
            home=root / "home",
        )

        assert result.returncode == 1
        assert result.stdout == ""
        assert "--append-system-prompt" in result.stderr
        assert not list(sessions.rglob("*.jsonl")), "装配失败不该留下会话文件"


# ------------------------------------------------------------------ 恢复


def test_resume_patches_project_context_in() -> None:
    """先禁用再恢复：新系统消息只带 ``project_context`` 一节，不重发整份提示词。"""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        project = root / "project"
        write(project / "AGENTS.md", "恢复之后才生效的规则\n")
        home = root / "home"
        sessions = root / "sessions"

        session = prompt_once(project, home, sessions, "--no-context-files")
        assert "project_context" not in system_sections(session)[0]

        result = run_cli(
            "-p",
            "hi",
            "--model",
            "faux/faux-1",
            "--script",
            str(HELLO),
            "--session",
            str(session),
            "--cwd",
            str(project),
            home=home,
        )
        assert result.returncode == 0, result.stderr

        first, patch = system_sections(session)
        assert "project_context" not in first
        assert list(patch) == ["project_context"]
        assert "恢复之后才生效的规则" in patch["project_context"]


def test_repl_session_records_project_context() -> None:
    """REPL 与 print 走同一条装配，落盘内容一致。"""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        project = root / "project"
        write(project / "AGENTS.md", "REPL 也要读到的规则\n")
        sessions = root / "sessions"

        result = run_cli(
            "--repl",
            "--model",
            "faux/faux-1",
            "--script",
            str(HELLO),
            "--cwd",
            str(project),
            "--session-dir",
            str(sessions),
            stdin="hi\n/quit\n",
            home=root / "home",
        )
        assert result.returncode == 0, result.stderr

        files = sorted(sessions.rglob("*.jsonl"))
        assert len(files) == 1
        assert "REPL 也要读到的规则" in system_sections(files[0])[0]["project_context"]


# ------------------------------------------------------------------ 参数面


def test_help_lists_the_new_flags() -> None:
    result = run_cli("--help", home=ROOT)
    assert result.returncode == 0
    for flag in ("--no-context-files", "-nc", "--no-project-context", "--append-system-prompt"):
        assert flag in result.stdout
