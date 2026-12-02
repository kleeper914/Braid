"""S40 的 CLI 边界：task 工具、独立会话、只读拒绝、深度、后台工作树与 /agents。

全部离线（faux 脚本）。真实端点由 ``tests/cli/test_subagents_live.py`` 单独承担。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

import pytest
from _rpc_process import RpcProcess

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "fixtures" / "scripts"
TASK = SCRIPTS / "s40_task.json"
UNKNOWN = SCRIPTS / "s40_task_unknown.json"
READ_ONLY = SCRIPTS / "s40_task_readonly.json"
BACKGROUND = SCRIPTS / "s40_task_background.json"


def run_cli(
    *args: str, home: Path, cwd: Path | None = None, stdin: str | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "braid_coding_agent.cli", *args],
        input=stdin,
        capture_output=True,
        text=True,
        cwd=str(cwd or ROOT),
        env={**os.environ, "HOME": str(home), "BRAID_AGENT_DIR": str(home / "agent")},
        timeout=120.0,
    )


def write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True)


def make_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    git(path, "init", "-q")
    git(path, "config", "user.email", "braid@example.com")
    git(path, "config", "user.name", "Braid Tests")
    write(path / "README.md", "# demo\n")
    git(path, "add", "-A")
    git(path, "commit", "-q", "-m", "initial")
    return path


def jsonl(result: subprocess.CompletedProcess[str]) -> list[dict[str, Any]]:
    return [
        json.loads(line)
        for line in result.stdout.splitlines()
        if line.strip() and line.startswith("{")
    ]


def task_end(result: subprocess.CompletedProcess[str]) -> dict[str, Any]:
    ends = [
        record
        for record in jsonl(result)
        if record.get("type") == "tool_execution_end" and record.get("toolName") == "task"
    ]
    assert len(ends) == 1, f"应当只有一次 task 工具结果，实际 {len(ends)} 次"
    return ends[0]


def result_text(record: dict[str, Any]) -> str:
    content = record.get("result", {}).get("content", [])
    return "".join(str(item.get("text", "")) for item in content)


def session_files(root: Path) -> list[Path]:
    return sorted(root.rglob("*.jsonl"))


def base_args(project: Path, sessions: Path, script: Path) -> list[str]:
    return [
        "--mode",
        "json",
        "请查一下项目",
        "--model",
        "faux/faux-1",
        "--script",
        str(script),
        "--cwd",
        str(project),
        "--session-dir",
        str(sessions),
        "--no-context-files",
        "--no-checkpoint",
    ]


# ------------------------------------------------------------ 验收 1、2


def test_sync_task_adds_one_tool_result_and_a_separate_child_session() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        project, home, sessions = root / "project", root / "home", root / "sessions"
        write(project / "notes.txt", "第一行\n")

        result = run_cli(*base_args(project, sessions, TASK), home=home)
        assert result.returncode == 0, result.stderr
        records = jsonl(result)

        end = task_end(result)
        assert end["isError"] is False
        text = result_text(end)
        assert "子代理结论" in text
        assert "task-1" in text
        assert "notes.txt" in text  # 关键文件路径来自子代理的 read 调用
        details = end["result"]["details"]
        assert details["agent"] == "explore"
        assert details["status"] == "completed"
        assert details["depth"] == 1
        assert details["usage"]["totalTokens"] > 0
        assert "usage" not in end["result"]  # 子代理账单不挂在父会话的 toolResult 上

        # 主会话只多了一条 task 的工具结果；子代理自己调用的 read 不在父转录里。
        tool_names = [
            record.get("toolName")
            for record in records
            if record.get("type") == "tool_execution_start"
        ]
        assert tool_names == ["task"]

        child = home / "agent" / "subagents" / "task-1"
        child_files = session_files(child)
        assert len(child_files) == 1
        child_text = child_files[0].read_text(encoding="utf-8")
        assert "第一行" in child_text  # 子代理真的读了文件
        assert "read" in child_text

        parent_files = session_files(sessions)
        assert len(parent_files) == 1
        parent_text = parent_files[0].read_text(encoding="utf-8")
        assert "第一行" not in parent_text  # 文件内容没有灌进父上下文
        assert "call_child_read" not in parent_text  # 子代理的工具调用不在父转录里
        assert details["sessionFile"].endswith(".jsonl")


def test_parent_usage_excludes_the_child_usage() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        project, home, sessions = root / "project", root / "home", root / "sessions"
        write(project / "notes.txt", "第一行\n")
        result = run_cli(*base_args(project, sessions, TASK), home=home)
        assert result.returncode == 0, result.stderr

        records = jsonl(result)
        parent_assistants = [
            record["message"]
            for record in records
            if record.get("type") == "message_end"
            and record.get("message", {}).get("role") == "assistant"
        ]
        assert len(parent_assistants) == 2  # 主代理两次请求
        parent_total = sum(int(item["usage"]["totalTokens"]) for item in parent_assistants)
        settled = [record for record in records if record.get("type") == "agent_settled"]
        assert settled and settled[0]["usage"]["totalTokens"] == parent_total
        details = task_end(result)["result"]["details"]
        assert details["usage"]["totalTokens"] > 0  # 子代理的账单独存在 details 里


# ------------------------------------------------------------ 验收 3


def test_read_only_child_edit_is_denied() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        project, home, sessions = root / "project", root / "home", root / "sessions"
        write(project / "notes.txt", "第一行\n")
        write(
            project / ".braid" / "agents" / "reader.md",
            """+++
name = "reader"
description = "只读审阅，但声明了 write 以便验证权限拒绝"
tools = ["read", "write"]
permission_mode = "read-only"
+++
你是只读审阅者。不要修改任何文件。
""",
        )

        result = run_cli(*base_args(project, sessions, READ_ONLY), home=home)
        assert result.returncode == 0, result.stderr
        assert task_end(result)["isError"] is False
        child_files = session_files(home / "agent" / "subagents" / "task-1")
        assert len(child_files) == 1
        transcript = child_files[0].read_text(encoding="utf-8")
        assert "权限拒绝" in transcript
        assert "read-only" in transcript
        assert not (project / "leak.txt").exists()


# ------------------------------------------------------------ 验收 5


def test_unknown_agent_is_an_error_and_the_main_run_continues() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        project, home, sessions = root / "project", root / "home", root / "sessions"
        result = run_cli(*base_args(project, sessions, UNKNOWN), home=home)
        assert result.returncode == 0, result.stderr
        end = task_end(result)
        assert end["isError"] is True
        assert "no_such_agent" in result_text(end)
        finals = [
            record["message"]
            for record in jsonl(result)
            if record.get("type") == "message_end"
            and record.get("message", {}).get("role") == "assistant"
            and record["message"].get("stopReason") == "stop"
        ]
        assert finals and "没有可用的子代理" in json.dumps(finals, ensure_ascii=False)
        assert session_files(home / "agent" / "subagents") == []


# ------------------------------------------------------------ 深度


def test_default_depth_one_leaves_no_task_tool_in_the_child() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        project, home, sessions = root / "project", root / "home", root / "sessions"
        write(project / "notes.txt", "第一行\n")
        result = run_cli(*base_args(project, sessions, TASK), home=home)
        assert result.returncode == 0, result.stderr
        child = session_files(home / "agent" / "subagents" / "task-1")[0]
        first = json.loads(child.read_text(encoding="utf-8").splitlines()[1])
        declared = [item["name"] for item in first["message"].get("toolsAdded", [])]
        assert declared == ["read", "grep", "find", "ls"]
        assert "task" not in declared
        assert file_mentions(child, "你是一名只读探索子代理")


def test_max_depth_two_gives_the_child_a_task_tool() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        project, home, sessions = root / "project", root / "home", root / "sessions"
        write(project / "notes.txt", "第一行\n")
        # 白名单是唯一的边界：要嵌套派生，就必须显式把 task 放进子代理的工具集合。
        write(
            project / ".braid" / "agents" / "explore.md",
            """---
name: explore
description: 允许继续派生的只读探索代理
tools: [read, grep, find, ls, task]
permissionMode: read-only
---
你是只读探索子代理，可以继续把独立的小任务派给别的子代理。
""",
        )
        config = write(root / "agents.json", json.dumps({"agents": {"max_depth": 2}}))
        result = run_cli(*base_args(project, sessions, TASK), "--config", str(config), home=home)
        assert result.returncode == 0, result.stderr
        child = session_files(home / "agent" / "subagents" / "task-1")[0]
        first = json.loads(child.read_text(encoding="utf-8").splitlines()[1])
        declared = [item["name"] for item in first["message"].get("toolsAdded", [])]
        assert "task" in declared


def file_mentions(path: Path, needle: str) -> bool:
    return needle in path.read_text(encoding="utf-8")


# ------------------------------------------------------------ 验收 4 与界面


def test_background_task_uses_a_worktree_and_reports_back() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        project, home, sessions = root / "project", root / "home", root / "sessions"
        make_repo(project)

        result = run_cli(*base_args(project, sessions, BACKGROUND), home=home)
        assert result.returncode == 0, result.stderr
        end = task_end(result)
        assert end["isError"] is False
        details = end["result"]["details"]
        assert details["status"] == "running"
        assert details["background"] is True
        worktree = Path(details["worktree"])
        assert worktree.is_dir()
        assert (worktree / "README.md").is_file()
        assert "后台" in result_text(end)

        # 后台任务在收尾处汇合，结果以 follow-up 回到主代理。
        parent_text = session_files(sessions)[0].read_text(encoding="utf-8")
        assert "后台子代理" in parent_text
        assert not list(project.glob("*.txt"))


def test_agents_and_tasks_commands_show_definitions_and_running_state() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        project, home, sessions = root / "project", root / "home", root / "sessions"
        make_repo(project)
        result = run_cli(
            "--repl",
            "--model",
            "faux/faux-1",
            "--script",
            str(BACKGROUND),
            "--cwd",
            str(project),
            "--session-dir",
            str(sessions),
            "--no-context-files",
            "--no-checkpoint",
            stdin=(
                "请查一下项目\n/agents\n/tasks\n/tasks show task-1\n/tasks clear\n/tasks\n/quit\n"
            ),
            home=home,
            cwd=ROOT,
        )
        assert result.returncode == 0, result.stderr
        out = result.stdout
        assert "explore" in out and "general" in out
        assert "只读探索" in out
        assert "task-1" in out
        assert "工作树" in out or "worktree" in out
        assert "已清理 1 条已结束的任务" in out
        assert "还没有派生过子代理" in out


def test_custom_definition_is_listed_and_overrides_a_builtin() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        project, home = root / "project", root / "home"
        write(
            project / ".braid" / "agents" / "explore.md",
            """+++
name = "explore"
description = "项目定制探索代理"
tools = ["read", "ls"]
permission_mode = "read-only"
+++
你是项目定制的探索子代理。
""",
        )
        result = run_cli(
            "--repl",
            "--model",
            "faux/faux-1",
            "--script",
            str(SCRIPTS / "hello.json"),
            "--cwd",
            str(project),
            "--no-session",
            "--no-context-files",
            "--no-checkpoint",
            stdin="/agents\n/quit\n",
            home=home,
            cwd=ROOT,
        )
        assert result.returncode == 0, result.stderr
        assert "项目定制探索代理" in result.stdout
        assert "read, ls" in result.stdout


def test_task_can_be_selected_by_the_tools_whitelist() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        project, home, sessions = root / "project", root / "home", root / "sessions"
        write(project / "notes.txt", "第一行\n")
        result = run_cli(*base_args(project, sessions, TASK), "--tools", "task,read", home=home)
        assert result.returncode == 0, result.stderr
        assert task_end(result)["isError"] is False


def test_agents_task_id_shows_the_full_result() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        project, home = root / "project", root / "home"
        write(project / "notes.txt", "第一行\n")
        result = run_cli(
            "--repl",
            "--model",
            "faux/faux-1",
            "--script",
            str(TASK),
            "--cwd",
            str(project),
            "--no-session",
            "--no-context-files",
            "--no-checkpoint",
            stdin="请查一下项目\n/agents task-1\n/quit\n",
            home=home,
            cwd=ROOT,
        )
        assert result.returncode == 0, result.stderr
        assert "子代理任务 task-1" in result.stdout
        assert "摘要：" in result.stdout
        assert "子代理用量" in result.stdout


def test_rpc_get_agents_reports_definitions_settings_and_tasks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """RPC 客户端用一个命令就能拿到定义、运行参数与任务状态。"""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        project, home = root / "project", root / "home"
        write(project / "notes.txt", "第一行\n")
        monkeypatch.setenv("BRAID_AGENT_DIR", str(home / "agent"))

        rpc = RpcProcess(
            "--model",
            "faux/faux-1",
            "--script",
            str(TASK),
            "--cwd",
            str(project),
            "--no-session",
            "--no-context-files",
            "--no-checkpoint",
        )
        try:
            rpc.send({"id": "a1", "type": "get_agents"})
            first = rpc.read_until(
                lambda record: record.get("type") == "response" and record.get("id") == "a1"
            )
            assert first["success"] is True
            data = first["data"]
            assert data["available"] is True
            assert [item["name"] for item in data["agents"]] == [
                "explore",
                "general",
                "background",
            ]
            assert data["settings"]["maxDepth"] == 1
            assert data["tasks"] == []
            assert data["definitionDiagnostics"] == []

            rpc.send({"id": "p", "type": "prompt", "message": "请查一下 notes.txt"})
            rpc.read_until(lambda record: record.get("type") == "agent_settled")
            rpc.send({"id": "a2", "type": "get_agents"})
            second = rpc.read_until(
                lambda record: record.get("type") == "response" and record.get("id") == "a2"
            )
            tasks = second["data"]["tasks"]
            assert len(tasks) == 1
            assert tasks[0]["taskId"] == "task-1"
            assert tasks[0]["status"] == "completed"
            assert tasks[0]["sessionFile"].endswith(".jsonl")
        finally:
            assert rpc.close() == 0


def test_default_tool_set_has_sixteen_tools_including_task() -> None:
    from braid_coding_agent.tools import BUILTIN_TOOL_NAMES

    assert BUILTIN_TOOL_NAMES[-1] == "task"
    assert len(BUILTIN_TOOL_NAMES) == 16
    assert {"lsp", "verify", "format"} <= set(BUILTIN_TOOL_NAMES)


# ------------------------------------------------------------ YAML 定义与字段


def delegation_script(root: Path, agent: str) -> Path:
    """一次最小派生：父代理调用 task，子代理回答，父代理收尾。"""
    return write(
        root / "script.json",
        json.dumps(
            {
                "provider": {"seed": 0, "chunk_size": [4, 4]},
                "script": [
                    {
                        "tool_calls": [
                            {
                                "id": "call_task",
                                "name": "task",
                                "arguments": {"agent": agent, "prompt": "读一下项目"},
                            }
                        ],
                        "stop_reason": "toolUse",
                    },
                    {"text": "子代理完成。"},
                    {"text": "父代理收尾。"},
                ],
            },
            ensure_ascii=False,
        ),
    )


def child_tools(home: Path) -> list[str]:
    child = session_files(home / "agent" / "subagents" / "task-1")[0]
    first = json.loads(child.read_text(encoding="utf-8").splitlines()[1])
    return [item["name"] for item in first["message"].get("toolsAdded", [])]


def test_yaml_definition_inherits_tools_and_honours_disallowed() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        project, home, sessions = root / "project", root / "home", root / "sessions"
        write(project / "notes.txt", "第一行\n")
        write(
            project / ".braid" / "agents" / "worker.md",
            """---
name: worker
description: 能读写文件但不能运行命令
disallowedTools: [bash]
permissionMode: inherit
---
你是项目助手，读完文件后给出结论。
""",
        )
        script = delegation_script(root, "worker")

        result = run_cli(*base_args(project, sessions, script), home=home)

        assert result.returncode == 0, result.stderr
        declared = child_tools(home)
        # tools 缺省时继承父会话，disallowedTools 再从中扣除。
        assert "read" in declared and "write" in declared
        assert "bash" not in declared
        assert "task" not in declared  # 深度 1 不再派生


def test_empty_tools_whitelist_removes_every_tool() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        project, home, sessions = root / "project", root / "home", root / "sessions"
        write(project / "notes.txt", "第一行\n")
        write(
            project / ".braid" / "agents" / "worker.md",
            """---
name: worker
description: 没有工具，只能靠已有上下文回答
tools: []
---
你没有任何工具，只能根据提示词回答。
""",
        )
        script = delegation_script(root, "worker")

        result = run_cli(*base_args(project, sessions, script), home=home)

        assert result.returncode == 0, result.stderr
        assert child_tools(home) == []


def test_unknown_tool_name_is_dropped_and_the_run_continues() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        project, home, sessions = root / "project", root / "home", root / "sessions"
        write(project / "notes.txt", "第一行\n")
        write(
            project / ".braid" / "agents" / "worker.md",
            """---
name: worker
description: 写了一个不存在的工具
tools: [teleport]
---
你只读文件。
""",
        )
        script = delegation_script(root, "worker")

        result = run_cli(*base_args(project, sessions, script), home=home)

        assert result.returncode == 0, result.stderr
        assert "teleport" in result.stderr
        assert "worker.md" in result.stderr
        assert child_tools(home) == []


def test_broken_definition_does_not_block_repl_startup() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        project, home = root / "project", root / "home"
        write(
            project / ".braid" / "agents" / "broken.md",
            "---\nname: [\n---\n坏掉的 YAML。\n",
        )
        write(
            project / ".braid" / "agents" / "colorful.md",
            """---
name: colorful
description: 带未知字段的定义
color: blue
tools: [read]
---
你只读文件。
""",
        )

        result = run_cli(
            "--repl",
            "--model",
            "faux/faux-1",
            "--script",
            str(SCRIPTS / "hello.json"),
            "--cwd",
            str(project),
            "--no-session",
            "--no-context-files",
            "--no-checkpoint",
            stdin="/agents\n/quit\n",
            home=home,
            cwd=ROOT,
        )

        assert result.returncode == 0, result.stderr
        assert "colorful" in result.stdout
        assert "定义问题" in result.stdout
        assert "broken.md" in result.stderr
        assert "color" in result.stderr


def test_skills_field_preloads_the_skill_body_into_the_system_prompt() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        project, home, sessions = root / "project", root / "home", root / "sessions"
        write(project / "notes.txt", "第一行\n")
        write(
            home / "agent" / "skills" / "review-style" / "SKILL.md",
            """---
name: review-style
description: 审查时的输出格式
---
审查结论先用一句话给出，再列出关键文件。
""",
        )
        write(
            project / ".braid" / "agents" / "worker.md",
            """---
name: worker
description: 带预加载技能的项目助手
tools: [read]
skills: [review-style]
---
你是审查助手。
""",
        )
        script = delegation_script(root, "worker")

        result = run_cli(*base_args(project, sessions, script), home=home)

        assert result.returncode == 0, result.stderr
        child = session_files(home / "agent" / "subagents" / "task-1")[0]
        transcript = child.read_text(encoding="utf-8")
        assert "review-style" in transcript
        assert "审查结论先用一句话给出" in transcript


def test_agents_create_writes_a_yaml_template_and_reload_finds_it() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        project, home = root / "project", root / "home"
        project.mkdir()
        result = run_cli(
            "--repl",
            "--model",
            "faux/faux-1",
            "--script",
            str(SCRIPTS / "hello.json"),
            "--cwd",
            str(project),
            "--no-session",
            "--no-context-files",
            "--no-checkpoint",
            stdin="/agents create reviewer\n/agents reload\n/agents\n/quit\n",
            home=home,
            cwd=ROOT,
        )

        assert result.returncode == 0, result.stderr
        path = project / ".braid" / "agents" / "reviewer.md"
        assert path.is_file()
        text = path.read_text(encoding="utf-8")
        assert "name: reviewer" in text
        assert "disallowedTools" in text
        assert "isolation" in text
        assert "已创建子代理定义" in result.stdout
        assert "reviewer" in result.stdout.split("已重新扫描")[-1]
