"""端点刷新：``--refresh-models`` 拉清单、写缓存、下次启动离线复用（进程级）。

端点由测试自己在本地起一个 HTTP 服务（只实现 ``GET /v1/models``），所以整条链路——
httpx 请求、JSON 解析、缓存落盘、``/models`` 的来源标记——都是真的，只有"供应商"是假的。
真实端点在 ``test_model_discovery_live.py``。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

PAYLOAD = {
    "object": "list",
    "data": [
        {
            "id": "discovered-one",
            "name": "Local Discovered",
            "context_window": 65536,
            "max_output_tokens": 8192,
            "input_modalities": ["text", "image"],
            "effort": {"supported_levels": ["low", "high"]},
        }
    ],
}


def config_document(port: int) -> dict[str, object]:
    return {
        "providers": {
            "local": {
                "base_url": f"http://127.0.0.1:{port}/v1",
                "discover": True,
            }
        },
        "models": {"local/hand-written": {"context_window": 8000, "max_tokens": 1000}},
    }


class _ModelsHandler(BaseHTTPRequestHandler):
    """只认 ``GET /v1/models`` 的最小端点。"""

    def do_GET(self) -> None:
        if self.path != "/v1/models":
            self.send_error(404)
            return
        body = json.dumps(PAYLOAD).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        pass


@contextmanager
def models_endpoint() -> Iterator[int]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _ModelsHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield int(server.server_address[1])
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5.0)


def run_cli(
    *args: str, home: Path, project: Path, stdin: str = "/models\n/quit\n"
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "braid_coding_agent.cli",
            "--repl",
            "--session-dir",
            str(home / "sessions"),
            "--no-context-files",
            "--cwd",
            str(project),
            *args,
        ],
        input=stdin,
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "HOME": str(home),
            "BRAID_AGENT_DIR": str(home / ".braid"),
            # 内置 deepseek 开着 discover：把这个 Key 抹成空串，测试才不会去碰真端点
            # （空串在 discovery 里等价于"没有设置"）。
            "DEEPSEEK_API_KEY": "",
            "PYTHON_KEYRING_BACKEND": "keyring.backends.fail.Keyring",
        },
        timeout=60.0,
    )


def write_project(project: Path, port: int) -> None:
    config = project / ".braid" / "settings.json"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(json.dumps(config_document(port)), encoding="utf-8")


def test_refresh_adds_endpoint_models_and_marks_their_origin(tmp_path: Path) -> None:
    project = tmp_path / "project"
    home = tmp_path / "home"
    with models_endpoint() as port:
        write_project(project, port)
        result = run_cli(
            "--model", "local/hand-written", "--refresh-models", home=home, project=project
        )

    assert result.returncode == 0, result.stderr
    assert "模型目录已刷新：新增 1 个模型" in result.stderr
    assert "local：新增 1 个（discovered-one）" in result.stderr
    # 手写条目仍在；刷进来的那条带来源标记。
    assert "local/hand-written" in result.stdout
    assert "local/discovered-one · Local Discovered · 上下文 65536 · 输出 8192" in result.stdout
    assert "端点刷新" in result.stdout

    cache = home / ".braid" / "models-cache.json"
    assert cache.is_file()
    cached = json.loads(cache.read_text(encoding="utf-8"))
    assert cached["providers"]["local"]["models"][0]["id"] == "discovered-one"


def test_cached_models_are_available_without_the_endpoint(tmp_path: Path) -> None:
    project = tmp_path / "project"
    home = tmp_path / "home"
    with models_endpoint() as port:
        write_project(project, port)
        first = run_cli(
            "--model", "local/hand-written", "--refresh-models", home=home, project=project
        )
    assert first.returncode == 0, first.stderr

    # 第二次不给 --refresh-models：端点已经关了，缓存顶上。
    second = run_cli("--model", "local/hand-written", home=home, project=project)

    assert second.returncode == 0, second.stderr
    assert "模型目录已刷新" not in second.stderr
    assert "local/discovered-one" in second.stdout


def test_refresh_reports_a_dead_endpoint_without_failing(tmp_path: Path) -> None:
    project = tmp_path / "project"
    home = tmp_path / "home"
    # 端口 9 是 discard 服务，本机不会监听：连接立即被拒。
    write_project(project, 9)

    result = run_cli(
        "--model", "local/hand-written", "--refresh-models", home=home, project=project
    )

    assert result.returncode == 0, result.stderr
    assert "local：失败" in result.stderr
    # 刷新失败不影响这次运行：手写条目照样列出来。
    assert "local/hand-written" in result.stdout


def test_thinking_levels_reach_the_state_view(tmp_path: Path) -> None:
    """刷新带来的档位要进会话持有的模型对象，RPC 的 ``get_state`` 能看到。"""
    project = tmp_path / "project"
    home = tmp_path / "home"
    with models_endpoint() as port:
        write_project(project, port)
        refresh = run_cli(
            "--model",
            "local/hand-written",
            "--refresh-models",
            home=home,
            project=project,
            stdin="/quit\n",
        )
        assert refresh.returncode == 0, refresh.stderr

        state = subprocess.run(
            [
                sys.executable,
                "-m",
                "braid_coding_agent.cli",
                "--mode",
                "rpc",
                "--no-context-files",
                "--cwd",
                str(project),
                "--model",
                "local/discovered-one",
                "--session-dir",
                str(home / "sessions"),
            ],
            input='{"id":"1","type":"get_state"}\n',
            capture_output=True,
            text=True,
            env={
                **os.environ,
                "HOME": str(home),
                "BRAID_AGENT_DIR": str(home / ".braid"),
                "PYTHON_KEYRING_BACKEND": "keyring.backends.fail.Keyring",
            },
            timeout=60.0,
        )

    assert state.returncode == 0, state.stderr
    record = next(json.loads(line) for line in state.stdout.splitlines() if '"get_state"' in line)
    assert record["data"]["model"]["thinkingLevels"] == ["off", "low", "high"]
    assert record["data"]["model"]["contextWindow"] == 65536


def test_help_mentions_the_refresh_flag(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()

    result = run_cli("--help", home=tmp_path / "home", project=project, stdin="")

    assert result.returncode == 0, result.stderr
    assert "--refresh-models" in result.stdout


def test_config_without_discover_is_never_contacted(tmp_path: Path) -> None:
    """没写 ``discover = true`` 的 provider 不该被刷新碰到。"""
    project = tmp_path / "project"
    home = tmp_path / "home"
    with models_endpoint() as port:
        config = project / ".braid" / "settings.json"
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text(
            json.dumps(
                {
                    "providers": {"local": {"base_url": f"http://127.0.0.1:{port}/v1"}},
                    "models": {
                        "local/hand-written": {
                            "context_window": 8000,
                            "max_tokens": 1000,
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        result = run_cli(
            "--model", "local/hand-written", "--refresh-models", home=home, project=project
        )

    assert result.returncode == 0, result.stderr
    # 内置 deepseek 开着 discover 但没有 Key，只会留一行"跳过"。
    assert "新增 0 个模型" in result.stderr
    assert "local/discovered-one" not in result.stdout
