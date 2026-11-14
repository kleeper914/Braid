"""S35 的 CLI 边界：``instructions``、两个隔离开关与装配期失败关闭。

断言落在会话文件的首条系统消息上：它是"模型实际收到什么"的唯一证据，
JSON 事件流里没有系统消息（见 ``test_project_context.py`` 的模块文档）。
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

from braid_ai import SystemMessage, system_message_text

ROOT = Path(__file__).resolve().parents[2]
HELLO = ROOT / "fixtures" / "scripts" / "hello.json"
PATH_PATTERN = re.compile(r'<project_instructions path="([^"]+)">')


def run_cli(
    *args: str, home: Path, cwd: Path | None = None, stdin: str | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "braid_coding_agent.cli", *args],
        input=stdin,
        capture_output=True,
        text=True,
        cwd=str(cwd or ROOT),
        env={**os.environ, "HOME": str(home)},
        timeout=60.0,
    )


def write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def prompt_once(project: Path, home: Path, sessions: Path, *extra: str) -> Path:
    args = [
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
        *extra,
    ]
    result = run_cli(*args, home=home)
    assert result.returncode == 0, result.stderr
    files = sorted(sessions.rglob("*.jsonl"))
    assert len(files) == 1, files
    return files[0]


def first_sections(session_file: Path) -> dict[str, str]:
    records = [
        json.loads(line)
        for line in session_file.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    return next(
        record["message"]["sections"]
        for record in records
        if record["type"] == "message" and record["message"]["role"] == "system"
    )


def config_file(root: Path, *patterns: str) -> Path:
    body = "instructions = [" + ", ".join(json.dumps(item) for item in patterns) + "]\n"
    return write(root / "rules.toml", body)


def tree(root: Path) -> tuple[Path, Path, Path, Path, Path]:
    repo = root / "repo"
    package = repo / "packages" / "app"
    outer = write(repo / "AGENTS.md", "仓库规则")
    inner = write(package / "AGENTS.md", "包规则")
    # instructions 里的相对路径以 cwd（这里是 package）为基准。
    first = write(package / "docs" / "a.md", "额外规则 A")
    second = write(package / "docs" / "b.md", "额外规则 B")
    return package, outer, inner, first, second


def test_instructions_follow_the_layered_agents_files() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        package, outer, inner, first, second = tree(root)
        config = config_file(root, "docs/*.md")

        session = prompt_once(package, root / "home", root / "sessions", "--config", str(config))
        context = first_sections(session)["project_context"]

        assert PATH_PATTERN.findall(context) == [
            str(outer.resolve()),
            str(inner.resolve()),
            str(first.resolve()),
            str(second.resolve()),
        ]
        assert context.index("仓库规则") < context.index("包规则")
        assert context.index("包规则") < context.index("额外规则 A")
        assert context.index("额外规则 A") < context.index("额外规则 B")
        wire_sections: dict[str, str | None] = dict(first_sections(session))
        assert "额外规则 A" in system_message_text(
            SystemMessage(timestamp=0, content="", sections=wire_sections)
        )


def test_no_instructions_keeps_project_rules_only() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        package, _, _, first, second = tree(root)
        config = config_file(root, "docs/*.md")

        session = prompt_once(
            package,
            root / "home",
            root / "sessions",
            "--config",
            str(config),
            "--no-instructions",
        )
        context = first_sections(session)["project_context"]

        assert "包规则" in context
        assert "额外规则 A" not in context
        assert str(first.resolve()) not in context
        assert str(second.resolve()) not in context


def test_no_project_context_keeps_instructions_only() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        package, outer, inner, _, _ = tree(root)
        config = config_file(root, "docs/*.md")

        session = prompt_once(
            package,
            root / "home",
            root / "sessions",
            "--config",
            str(config),
            "--no-project-context",
        )
        context = first_sections(session)["project_context"]

        assert "额外规则 A" in context
        assert "仓库规则" not in context
        assert "包规则" not in context
        assert str(outer.resolve()) not in context
        assert str(inner.resolve()) not in context


def test_both_switches_remove_the_section() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        package, _, _, _, _ = tree(root)
        config = config_file(root, "docs/*.md")

        session = prompt_once(
            package,
            root / "home",
            root / "sessions",
            "--config",
            str(config),
            "--no-project-context",
            "--no-instructions",
        )

        assert "project_context" not in first_sections(session)


def test_instruction_glob_that_matches_nothing_does_not_fail() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        package, _, _, _, _ = tree(root)
        config = config_file(root, "missing/*.md")

        session = prompt_once(package, root / "home", root / "sessions", "--config", str(config))

        assert "包规则" in first_sections(session)["project_context"]


def test_missing_literal_instruction_fails_before_a_session_exists() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        project = root / "project"
        project.mkdir()
        config = config_file(root, "CONTRIBUTING.md")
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
            "--config",
            str(config),
            home=root / "home",
        )

        assert result.returncode == 1
        assert result.stdout == ""
        assert "CONTRIBUTING.md" in result.stderr
        assert "不存在" in result.stderr
        assert not list(sessions.rglob("*.jsonl")), "装配失败不该留下会话文件"


def test_help_lists_the_instruction_switch() -> None:
    result = run_cli("--help", home=ROOT)

    assert result.returncode == 0
    assert "--no-instructions" in result.stdout
    assert "--no-project-context" in result.stdout


def test_repl_context_lists_the_loaded_files() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        project = root / "project"
        write(project / "AGENTS.md", "REPL 项目规则")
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
            stdin="/context\n/quit\n",
            home=root / "home",
        )

        assert result.returncode == 0, result.stderr
        assert "AGENTS.md" in result.stdout
        assert "字符" in result.stdout
