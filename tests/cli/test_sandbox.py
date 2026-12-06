"""CLI 端到端：沙箱在真实进程里的行为。

断言分三层，对应用户能看到的三种东西：

1. **启动**：要求的后端不可用时进程退出码 1，stderr 带修复建议，会话文件不产生
   （"拒绝了就别留下半个会话"）。
2. **执行**：``bash`` 的 ``structuredContent.sandbox`` 报出生效的边界；被代理拒绝的
   请求在工具结果文本里带着域名与原因，模型下一回合能据此改方案。
3. **界面**：``/sandbox`` 把模式、后端、允许列表与最近拒绝一次性摊开。

默认（``mode = "off"``）必须与今天完全一致：结果里没有 ``sandbox`` 字段，
命令以当前用户权限运行。
"""

from __future__ import annotations

import http.server
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
from collections.abc import Iterator
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
HELLO = ROOT / "fixtures" / "scripts" / "hello.json"
ENV_SCRIPT = ROOT / "fixtures" / "scripts" / "s37_sandbox_env.json"
CURL_SCRIPT = ROOT / "fixtures" / "scripts" / "s37_sandbox_curl.json"
LOCAL_SCRIPT = ROOT / "fixtures" / "scripts" / "s37_sandbox_local.json"
MODEL = "faux/faux-1"


class Workspace:
    """一次用例的临时工作区：项目目录、HOME 与会话目录。"""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.project = root / "project"
        self.project.mkdir()
        self.home = root / "home"
        self.home.mkdir()
        self.sessions = root / "sessions"

    def config(self, document: dict[str, object], *, project: bool = False) -> Path:
        base = self.project / ".braid" if project else self.home / ".braid"
        base.mkdir(parents=True, exist_ok=True)
        path = base / "settings.json"
        path.write_text(json.dumps(document), encoding="utf-8")
        return path

    def stub_backend(self, *, exit_code: int = 71) -> Path:
        """一个假的 sandbox-exec：探测时失败，用来验证失败关闭而无需真的沙箱。"""
        path = self.root / "broken-sandbox-exec"
        path.write_text(
            "#!/bin/sh\necho 'sandbox-exec: sandbox_apply: Operation not permitted' >&2\n"
            f"exit {exit_code}\n",
            encoding="utf-8",
        )
        path.chmod(path.stat().st_mode | stat.S_IXUSR)
        return path

    def base_args(self, script: Path) -> list[str]:
        return [
            "--model",
            MODEL,
            "--script",
            str(script),
            "--cwd",
            str(self.project),
            "--no-context-files",
            "--session-dir",
            str(self.sessions),
        ]

    def session_files(self) -> list[Path]:
        return sorted(self.sessions.rglob("*.jsonl"))


def run_cli(
    *args: str,
    home: Path,
    stdin: str | None = None,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "braid_coding_agent.cli", *args],
        input=stdin,
        capture_output=True,
        text=True,
        cwd=str(ROOT),
        env={**os.environ, "HOME": str(home), **(extra_env or {})},
        timeout=120.0,
    )


def events(stdout: str) -> list[dict[str, object]]:
    return [json.loads(line) for line in stdout.splitlines() if line.strip()]


def tool_end(records: list[dict[str, object]], name: str) -> dict[str, object]:
    matches = [
        record
        for record in records
        if record["type"] == "tool_execution_end" and record["toolName"] == name
    ]
    assert len(matches) == 1, matches
    return matches[0]


def result_text(record: dict[str, object]) -> str:
    result = record["result"]
    assert isinstance(result, dict)
    blocks = result["content"]
    assert isinstance(blocks, list)
    return "".join(str(block["text"]) for block in blocks if block["type"] == "text")


def structured(record: dict[str, object]) -> dict[str, object]:
    result = record["result"]
    assert isinstance(result, dict)
    payload = result.get("structuredContent")
    assert isinstance(payload, dict)
    return payload


@pytest.fixture
def workspace() -> Iterator[Workspace]:
    with tempfile.TemporaryDirectory() as tmp:
        yield Workspace(Path(tmp))


# ------------------------------------------------------------------ 启动与配置


def test_invalid_flag_value_is_rejected(workspace: Workspace) -> None:
    result = run_cli(
        "-p", "你好", *workspace.base_args(HELLO), "--sandbox", "bogus", home=workspace.home
    )
    assert result.returncode == 1
    assert "argument --sandbox: invalid choice: 'bogus'" in result.stderr


def test_invalid_config_value_names_the_key(workspace: Workspace) -> None:
    path = workspace.config({"sandbox": {"mode": "bogus"}})
    result = run_cli("-p", "你好", *workspace.base_args(HELLO), home=workspace.home)
    assert result.returncode == 1
    assert "sandbox.mode" in result.stderr
    assert str(path) in result.stderr


def test_unavailable_backend_refuses_to_start(workspace: Workspace) -> None:
    """沙箱要求后端，后端探测失败：退出码 1，说明原因与修复方式，不创建会话。"""
    stub = workspace.stub_backend()
    workspace.config({"sandbox": {"mode": "workspace-write", "executable": str(stub)}})
    result = run_cli("-p", "你好", *workspace.base_args(HELLO), home=workspace.home)

    assert result.returncode == 1
    assert "沙箱不可用" in result.stderr
    assert "sandbox_apply" in result.stderr
    assert "修复方式" in result.stderr
    # 启动就失败：不该留下一个"看起来跑过"的会话文件。
    assert workspace.session_files() == []
    assert result.stdout == ""


def test_full_mode_skips_the_sandbox_boundary(workspace: Workspace) -> None:
    result = run_cli(
        "--mode",
        "json",
        "你好",
        *workspace.base_args(ENV_SCRIPT),
        "--permission-mode",
        "full",
        home=workspace.home,
    )
    assert result.returncode == 0, result.stderr
    payload = structured(tool_end(events(result.stdout), "bash"))
    assert "sandbox" not in payload
    # 全量权限模式不注入代理；``BRAID_SANDBOX=off`` 告诉命令当前没有边界。
    assert "MODE=off\n" in str(payload["output"])
    assert "PROXY=\n" in str(payload["output"])


# ---------------------------------------------------------------- 执行与结果面


def test_network_only_reports_the_boundary(workspace: Workspace) -> None:
    result = run_cli(
        "--mode",
        "json",
        "你好",
        *workspace.base_args(ENV_SCRIPT),
        "--permission-mode",
        "full",
        "--sandbox",
        "network-only",
        home=workspace.home,
    )
    assert result.returncode == 0, result.stderr
    payload = structured(tool_end(events(result.stdout), "bash"))
    sandbox = payload["sandbox"]
    assert isinstance(sandbox, dict)
    assert sandbox["mode"] == "network-only"
    assert sandbox["filesystem"] == "unconfined"
    assert sandbox["network"] == "proxy"
    assert str(sandbox["proxy"]).startswith("http://127.0.0.1:")
    # 环境变量真的进了子进程：代理不是"写在配置里"而是"接进了命令"。
    assert "MODE=network-only" in str(payload["output"])
    assert f"PROXY={sandbox['proxy']}" in str(payload["output"])


@pytest.mark.skipif(shutil.which("curl") is None, reason="需要 curl 才能发起请求")
def test_denied_request_reaches_the_model_as_a_readable_error(workspace: Workspace) -> None:
    workspace.config({"sandbox": {"mode": "network-only", "network": "deny"}})
    result = run_cli(
        "--mode",
        "json",
        "你好",
        *workspace.base_args(CURL_SCRIPT),
        "--permission-mode",
        "full",
        "--sandbox",
        "network-only",
        home=workspace.home,
    )
    assert result.returncode == 0, result.stderr
    record = tool_end(events(result.stdout), "bash")
    assert record["isError"] is True
    text = result_text(record)
    assert "network requests denied" in text
    assert "example.com:80" in text
    payload = structured(record)
    sandbox = payload["sandbox"]
    assert isinstance(sandbox, dict)
    assert sandbox["network"] == "deny"
    denials = sandbox["network_denials"]
    assert isinstance(denials, list)
    assert denials and denials[0]["host"] == "example.com"


@pytest.mark.skipif(shutil.which("curl") is None, reason="需要 curl 才能发起请求")
def test_allow_domain_flag_opens_the_gate(workspace: Workspace) -> None:
    """把本机端口显式加进白名单后，同一条命令能通——策略不是"全关"。"""

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # BaseHTTPRequestHandler 的接口名，不能改名
            self.send_response(200)
            self.send_header("Content-Length", "9")
            self.end_headers()
            self.wfile.write(b"whitelist")

        def log_message(self, *_args: object) -> None:
            return

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    port = int(server.server_address[1])
    try:
        result = run_cli(
            "--mode",
            "json",
            "你好",
            *workspace.base_args(LOCAL_SCRIPT),
            "--permission-mode",
            "full",
            "--sandbox",
            "network-only",
            "--sandbox-allow-domain",
            "127.0.0.1",
            home=workspace.home,
            extra_env={"TARGET_PORT": str(port)},
        )
    finally:
        server.shutdown()
    assert result.returncode == 0, result.stderr
    record = tool_end(events(result.stdout), "bash")
    assert record["isError"] is False
    assert "whitelist" in result_text(record)


# -------------------------------------------------------------------- 界面面


def test_slash_sandbox_reports_off(workspace: Workspace) -> None:
    result = run_cli(
        "--repl",
        *workspace.base_args(HELLO),
        "--permission-mode",
        "full",
        "--no-session",
        home=workspace.home,
        stdin="/sandbox\n/quit\n",
    )
    assert result.returncode == 0, result.stderr
    assert "未启用" in result.stdout


def test_slash_sandbox_lists_policy_and_hints(workspace: Workspace) -> None:
    result = run_cli(
        "--repl",
        *workspace.base_args(HELLO),
        "--permission-mode",
        "full",
        "--no-session",
        "--sandbox",
        "network-only",
        home=workspace.home,
        stdin="/sandbox\n/quit\n",
    )
    assert result.returncode == 0, result.stderr
    assert "network-only" in result.stdout
    assert "允许域名" in result.stdout
    # 模型 API 域名自动在允许列表里：沙箱开着也能跑调用模型的脚本。
    assert "api.deepseek.com" in result.stdout
    assert "仅出口过滤" in result.stdout
