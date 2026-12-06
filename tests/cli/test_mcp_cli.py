"""CLI 端到端：MCP 服务器真的接进了产品（faux 离线 + 真实子进程）。

缺陷的形状是"MCP 客户端写得完整，但没有一个用户入口"，所以断言必须落在进程之外：

1. **声明**：会话文件里第一条系统消息的 ``toolsAdded`` 含 ``mcp__fake__add``；
2. **执行**：JSON 事件流里出现 ``tool_execution_end``，模型收到工具结果 "7"；
3. **选择**：``--mcp`` 只启用指名的服务器，``--no-mcp`` 一个都不连；
4. **取消**：Ctrl+C 之后那条 MCP 调用立刻以 aborted 结果收尾，进程退出码 130；
5. **收尾**：进程退出后 fake server 子进程不在了（pid 文件 + ``os.kill(pid, 0)``）；
6. **状态**：REPL 的 ``/mcp`` 与 RPC 的 ``mcp_status`` 报出服务器、状态与工具数。

所有用例把 ``HOME`` 指到临时目录：``~/.braid/mcp.json`` 属于用户个人配置，
让它参与断言会让测试依赖跑测试那个人的机器。
"""

from __future__ import annotations

import json
import os
import queue
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = ROOT / "fixtures" / "mcp" / "fake_server.py"
MCP_ADD = ROOT / "fixtures" / "scripts" / "mcp_add.json"
MCP_HANG = ROOT / "fixtures" / "scripts" / "mcp_hang.json"
HELLO = ROOT / "fixtures" / "scripts" / "hello.json"
MODEL = "faux/faux-1"


class Workspace:
    """一次用例的临时工作区：项目目录、HOME、会话目录。"""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.project = root / "project"
        self.project.mkdir()
        self.home = root / "home"
        self.home.mkdir()
        self.sessions = root / "sessions"

    def config(self, servers: dict[str, object]) -> Path:
        path = self.project / ".braid" / "mcp.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps({"mcpServers": servers}, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        return path

    def args(self, script: Path) -> list[str]:
        """公共参数：faux 模型、脚本、项目目录、不读 AGENTS.md。

        ``--trust-mcp`` 是这些用例的共同前提：它们测的是"连上之后工具能否用"，
        不是信任确认本身（那道门由 ``test_mcp_trust.py`` 单独覆盖）。
        """
        return [
            "--model",
            MODEL,
            "--script",
            str(script),
            "--cwd",
            str(self.project),
            "--no-context-files",
            "--trust-mcp",
            "--permission-mode",
            "full",
        ]

    def session_files(self) -> list[Path]:
        return sorted(self.sessions.rglob("*.jsonl"))


@pytest.fixture()
def workspace() -> Iterator[Workspace]:
    with tempfile.TemporaryDirectory() as tmp:
        yield Workspace(Path(tmp))


def server_entry(*, env: dict[str, str] | None = None) -> dict[str, object]:
    return {
        "command": sys.executable,
        "args": [str(FIXTURE)],
        "env": env or {},
        "loading": "eager",
    }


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
        timeout=120.0,
    )


def events(stdout: str) -> list[dict[str, object]]:
    return [json.loads(line) for line in stdout.splitlines() if line.strip()]


def tool_ends(records: list[dict[str, object]], name: str) -> list[dict[str, object]]:
    return [
        record
        for record in records
        if record["type"] == "tool_execution_end" and record["toolName"] == name
    ]


def text_of(result: dict[str, object]) -> str:
    blocks = result["content"]  # type: ignore[index]
    return "".join(str(block["text"]) for block in blocks if block["type"] == "text")  # type: ignore[index]


def first_system_message(workspace: Workspace) -> dict[str, object]:
    """落盘的会话文件里第一条系统消息：那是模型实际收到的基线。

    文件第一行是会话头（``{"type": "session", ...}``），系统消息是紧随其后的那条。
    """
    files = workspace.session_files()
    assert len(files) == 1, files
    records = [
        json.loads(line)
        for line in files[0].read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    systems = [
        record["message"]
        for record in records
        if record["type"] == "message" and record["message"]["role"] == "system"
    ]
    assert systems, systems
    return systems[0]  # type: ignore[no-any-return]


class LineReader:
    """一个进程 stdout 的行读取器：一个线程喂队列，调用方按行取。

    单线程是必须的：同一根管道上开两个读取线程会把输出劈成两半，
    "等标记"之后的"读剩余"就再也读不到前面的行。
    """

    def __init__(self, stream: object) -> None:
        self._lines: queue.Queue[str | None] = queue.Queue()
        self._stream = stream
        thread = threading.Thread(target=self._pump, daemon=True)
        thread.start()

    def _pump(self) -> None:
        stream = self._stream
        assert hasattr(stream, "readline")
        for line in iter(stream.readline, ""):  # type: ignore[attr-defined]
            self._lines.put(line)
        self._lines.put(None)

    def read_until(self, marker: str, timeout: float = 30.0) -> list[str]:
        """读到出现 ``marker`` 的那一行为止。"""
        collected: list[str] = []
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                line = self._lines.get(timeout=max(0.05, deadline - time.monotonic()))
            except queue.Empty:
                break
            if line is None:
                break
            collected.append(line)
            if marker in line:
                return collected
        raise AssertionError(f"没等到 {marker}，已经读到：{''.join(collected)[-2000:]}")

    def drain(self, timeout: float = 30.0) -> list[str]:
        """读到 EOF 为止。"""
        collected: list[str] = []
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                line = self._lines.get(timeout=max(0.05, deadline - time.monotonic()))
            except queue.Empty:
                break
            if line is None:
                break
            collected.append(line)
        return collected


def pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


# ------------------------------------------------------------------ 声明与执行


def test_mcp_tools_are_declared_and_callable(workspace: Workspace) -> None:
    workspace.config({"fake": server_entry()})
    result = run_cli(
        "--mode",
        "json",
        *workspace.args(MCP_ADD),
        "--session-dir",
        str(workspace.sessions),
        "算一下 3+4",
        home=workspace.home,
    )

    assert result.returncode == 0, result.stderr
    records = events(result.stdout)

    # 模型收到工具结果 "7"——这一条证明调用真的打到了子进程。
    ends = tool_ends(records, "mcp__fake__add")
    assert len(ends) == 1
    assert ends[0]["isError"] is False
    result_text = text_of(ends[0]["result"])  # type: ignore[arg-type]
    assert '<untrusted-content source="mcp:fake/add">' in result_text
    assert "\n7\n" in result_text

    # 转录里也是同一份内容，且带结构化结果与服务端来源。
    tool_results = [
        record
        for record in records
        if record["type"] == "message_end" and record["message"]["role"] == "toolResult"  # type: ignore[index]
    ]
    assert len(tool_results) == 1
    message = tool_results[0]["message"]  # type: ignore[index]
    assert message["toolName"] == "mcp__fake__add"  # type: ignore[index]
    assert message["details"] == {"server": "fake", "tool": "add"}  # type: ignore[index]

    # 最终回答来自第二回合：模型看得到工具结果。
    final = [record for record in records if record["type"] == "message_end"][-1]
    assert final["message"]["stopReason"] == "stop"  # type: ignore[index]
    assert "7" in text_of(final["message"])  # type: ignore[arg-type]

    # 工具声明进了系统提示词基线：模型之所以会调用，是因为声明里有它。
    declared = [tool["name"] for tool in first_system_message(workspace)["toolsAdded"]]  # type: ignore[union-attr,index]
    assert "mcp__fake__add" in declared
    assert "read" in declared


def test_tool_description_reaches_the_system_prompt(workspace: Workspace) -> None:
    """工具的说明文本进 ``tools`` 节：模型靠它判断"这个工具能干什么"。"""
    workspace.config({"fake": server_entry()})
    result = run_cli(
        *workspace.args(MCP_ADD),
        "--session-dir",
        str(workspace.sessions),
        "算一下 3+4",
        home=workspace.home,
    )
    assert result.returncode == 0, result.stderr

    sections = first_system_message(workspace)["sections"]
    tools_section = sections["tools"]  # type: ignore[index]
    assert "mcp__fake__add" in tools_section
    assert "两数相加" in tools_section


# ---------------------------------------------------------------------- 选择


def test_no_mcp_flag_leaves_the_tool_unavailable(workspace: Workspace) -> None:
    workspace.config({"fake": server_entry()})
    result = run_cli(
        "--mode",
        "json",
        *workspace.args(MCP_ADD),
        "--no-mcp",
        "--no-session",
        "算一下 3+4",
        home=workspace.home,
    )

    assert result.returncode == 0, result.stderr
    ends = tool_ends(events(result.stdout), "mcp__fake__add")
    assert len(ends) == 1
    assert ends[0]["isError"] is True
    assert "not found" in text_of(ends[0]["result"])  # type: ignore[arg-type]


def test_mcp_flag_selects_only_the_named_server(workspace: Workspace) -> None:
    workspace.config(
        {
            "fake": server_entry(),
            "broken": {"command": str(workspace.root / "no-such-binary")},
        }
    )
    result = run_cli(
        "--mode",
        "json",
        *workspace.args(MCP_ADD),
        "--mcp",
        "fake",
        "--no-session",
        "算一下 3+4",
        home=workspace.home,
    )

    assert result.returncode == 0, result.stderr
    # 只连了 fake：没被选中的服务器不该被尝试连接，也就不该有它的失败日志。
    assert "broken" not in result.stderr
    assert tool_ends(events(result.stdout), "mcp__fake__add")[0]["isError"] is False


def test_tools_whitelist_can_include_mcp_names(workspace: Workspace) -> None:
    """``--tools`` 的取值空间包含 ``mcp__…``：白名单必须能点名外部工具。"""
    workspace.config({"fake": server_entry()})
    result = run_cli(
        "--mode",
        "json",
        *workspace.args(MCP_ADD),
        "--tools",
        "read,mcp__fake__add",
        "--no-session",
        "算一下 3+4",
        home=workspace.home,
    )

    assert result.returncode == 0, result.stderr
    assert tool_ends(events(result.stdout), "mcp__fake__add")[0]["isError"] is False


def test_tools_whitelist_drops_mcp_tools_not_listed(workspace: Workspace) -> None:
    """白名单里没有的 MCP 工具不注册：它的调用应该得到 not found。"""
    workspace.config({"fake": server_entry()})
    result = run_cli(
        "--mode",
        "json",
        *workspace.args(MCP_ADD),
        "--tools",
        "read",
        "--no-session",
        "算一下 3+4",
        home=workspace.home,
    )

    assert result.returncode == 0, result.stderr
    ends = tool_ends(events(result.stdout), "mcp__fake__add")
    assert len(ends) == 1
    assert ends[0]["isError"] is True
    assert "not found" in text_of(ends[0]["result"])  # type: ignore[arg-type]


def test_unknown_mcp_name_is_a_cli_error(workspace: Workspace) -> None:
    workspace.config({"fake": server_entry()})
    result = run_cli(
        "-p",
        "hi",
        *workspace.args(MCP_ADD),
        "--mcp",
        "nope",
        "--no-session",
        home=workspace.home,
    )

    assert result.returncode == 1
    assert "未知 MCP 服务器: nope" in result.stderr
    assert "fake" in result.stderr


def test_broken_config_is_reported_and_the_run_continues(workspace: Workspace) -> None:
    path = workspace.project / ".braid" / "mcp.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not json", encoding="utf-8")

    result = run_cli(
        "-p",
        "你好",
        "--model",
        MODEL,
        "--script",
        str(HELLO),
        "--cwd",
        str(workspace.project),
        "--no-session",
        home=workspace.home,
    )

    assert result.returncode == 0, result.stderr
    assert "无法读取 MCP 配置" in result.stderr
    assert "你好" in result.stdout


def test_unreachable_server_is_reported_without_stopping_the_run(workspace: Workspace) -> None:
    workspace.config({"broken": {"command": str(workspace.root / "no-such-binary")}})

    result = run_cli(
        "-p",
        "你好",
        "--model",
        MODEL,
        "--script",
        str(HELLO),
        "--cwd",
        str(workspace.project),
        "--no-session",
        "--trust-mcp",
        home=workspace.home,
    )

    assert result.returncode == 0, result.stderr
    assert "MCP 服务器 broken 连接失败" in result.stderr
    assert "你好" in result.stdout


# ---------------------------------------------------------------------- 取消


def test_sigint_aborts_the_pending_mcp_call(workspace: Workspace) -> None:
    """Ctrl+C 打断正在等待的 MCP 请求：不打断的话进程会挂满 60 秒超时。"""
    pid_file = workspace.root / "server.pid"
    workspace.config({"fake": server_entry(env={"FAKE_MCP_PID_FILE": str(pid_file)})})
    process = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "braid_coding_agent.cli",
            "--mode",
            "json",
            *workspace.args(MCP_HANG),
            "--no-session",
            "调用 hang",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        cwd=str(ROOT),
        env={**os.environ, "HOME": str(workspace.home)},
    )
    assert process.stdout is not None
    reader = LineReader(process.stdout)
    try:
        started = reader.read_until('"tool_execution_start"')
        assert "mcp__fake__hang" in started[-1]
        pid = int(pid_file.read_text(encoding="utf-8"))

        sent_at = time.monotonic()
        process.send_signal(signal.SIGINT)
        rest = reader.drain()
        returncode = process.wait(timeout=30.0)
        elapsed = time.monotonic() - sent_at
    finally:
        if process.poll() is None:
            process.kill()
        process.wait(timeout=10.0)

    assert returncode == 130, "".join(started) + "".join(rest)
    # 默认请求超时是 60 秒：能在一秒级退出说明取消真的传到了 MCP 客户端。
    assert elapsed < 5.0, f"取消耗时 {elapsed:.1f}s"

    ends = tool_ends(events("".join(rest)), "mcp__fake__hang")
    assert len(ends) == 1
    assert ends[0]["isError"] is True
    assert "Aborted" in text_of(ends[0]["result"])  # type: ignore[arg-type]

    # 进程退出后子进程不残留。
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline and pid_alive(pid):
        time.sleep(0.05)
    assert not pid_alive(pid), f"MCP 子进程 {pid} 还活着"


# ---------------------------------------------------------------------- 状态


def test_repl_mcp_command_lists_servers(workspace: Workspace) -> None:
    workspace.config({"fake": server_entry()})
    result = run_cli(
        "--repl",
        *workspace.args(HELLO),
        "--no-session",
        stdin="/mcp\n/quit\n",
        home=workspace.home,
    )

    assert result.returncode == 0, result.stderr
    assert "MCP 服务器（1 个）" in result.stdout
    assert "fake" in result.stdout
    assert "ready" in result.stdout
    assert "工具 4" in result.stdout


def test_repl_clear_reconnects_the_mcp_server(workspace: Workspace) -> None:
    """``/clear`` 释放旧会话会关掉 MCP 连接；下一次调用必须自己连回来。

    这条用例固定"``close()`` 之后是 ``idle`` 而不是终态"这个设计：如果运行时不
    重连，``/clear`` 之后的工具调用会拿到"未连接"的错误，而不是结果 "7"。
    """
    workspace.config({"fake": server_entry()})
    result = run_cli(
        "--repl",
        *workspace.args(MCP_ADD),
        "--no-session",
        stdin="/clear\n算一下 3+4\n/quit\n",
        home=workspace.home,
    )

    assert result.returncode == 0, result.stderr
    assert "3 加 4 等于 7。" in result.stdout
    assert "mcp__fake__add" in result.stdout


def test_repl_mcp_command_without_servers_explains_where_to_configure(
    workspace: Workspace,
) -> None:
    result = run_cli(
        "--repl",
        *workspace.args(HELLO),
        "--no-session",
        stdin="/mcp\n/quit\n",
        home=workspace.home,
    )

    assert result.returncode == 0, result.stderr
    assert "没有配置 MCP 服务器" in result.stdout


def test_rpc_mcp_status_reports_state_and_tool_count(workspace: Workspace) -> None:
    workspace.config({"fake": server_entry()})
    result = run_cli(
        "--mode",
        "rpc",
        *workspace.args(HELLO),
        "--no-session",
        stdin='{"id":"1","type":"mcp_status"}\n',
        home=workspace.home,
    )

    assert result.returncode == 0, result.stderr
    responses = [
        record
        for record in events(result.stdout)
        if record.get("type") == "response" and record.get("command") == "mcp_status"
    ]
    assert len(responses) == 1
    assert responses[0]["success"] is True
    servers = responses[0]["data"]["servers"]  # type: ignore[index]
    assert len(servers) == 1
    assert servers[0]["name"] == "fake"
    assert servers[0]["state"] == "ready"
    assert servers[0]["toolCount"] == 4
    assert servers[0]["tools"] == [
        "mcp__fake__echo",
        "mcp__fake__add",
        "mcp__fake__fail_tool",
        "mcp__fake__hang",
    ]
    assert "error" not in servers[0]
