"""真实端点实测：产品装配的自动重试在 DeepSeek 上生效。

```bash
uv run --env-file .env pytest tests/cli/test_auto_retry_live.py -m network -q -s
```

**真实请求预算：2 次，硬上限 5 次**（由 :data:`MAX_REAL_REQUESTS` 在代理与用例里共同执行）。
两条用例各证明一件离线测试证明不了的事：

1. 默认开启重试之后，一次正常的真实请求不会误触发退避：事件流里没有
   ``auto_retry_*``，回答是 ``stop``，退出码 0。
2. 瞬时故障真的会被产品装配恢复：本地代理第一次回 503，第二次把同一份请求
   **用 .env 注入的 ``DEEPSEEK_API_KEY``** 转发到 DeepSeek；CLI 发出
   ``auto_retry_start`` / ``auto_retry_end(success=true)``，用户拿到完整回答。

真实端点不会稳定地产出 503，所以第一跳由本地代理制造；转发那一跳的请求头、
SSE 响应与密钥都来自真实端点，不是假响应。每次实测的真实请求数不超过 5。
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
from typing import Any

import httpx
import pytest

pytestmark = pytest.mark.network

ROOT = Path(__file__).resolve().parents[2]
API_KEY_ENV = "DEEPSEEK_API_KEY"
UPSTREAM_URL = "https://api.deepseek.com/v1/chat/completions"
MODEL = "deepseek/deepseek-flash"
PROMPT = "用不超过 15 个字说明什么是自动重试。不要使用任何工具。"

#: 真实请求硬上限。代理在到顶后不再转发，用例也会断言计数不超。
MAX_REAL_REQUESTS = 5
real_requests = {"n": 0}


def project_config(port: int) -> str:
    return json.dumps(
        {
            "providers": {"deepseek": {"base_url": f"http://127.0.0.1:{port}/v1"}},
            "retry": {"max_retries": 2, "base_delay_ms": 1},
        }
    )


def require_key() -> str:
    key = os.environ.get(API_KEY_ENV)
    if not key:
        pytest.skip(f"没有 {API_KEY_ENV}：用 uv run --env-file .env ... -m network 运行")
    return key


def records(result: subprocess.CompletedProcess[str]) -> list[dict[str, Any]]:
    return [json.loads(line) for line in result.stdout.splitlines() if line.strip()]


def of_type(items: list[dict[str, Any]], kind: str) -> list[dict[str, Any]]:
    return [item for item in items if item.get("type") == kind]


def final_assistant(items: list[dict[str, Any]]) -> dict[str, Any]:
    assistants = [
        record["message"]
        for record in of_type(items, "message_end")
        if record["message"]["role"] == "assistant"
    ]
    return assistants[-1]


def text_of(message: dict[str, Any]) -> str:
    return "".join(
        str(block.get("text", "")) for block in message["content"] if block.get("type") == "text"
    )


def run_cli(*args: str, project: Path, timeout: float = 300.0) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "braid_coding_agent.cli",
            "--model",
            MODEL,
            "--max-tokens",
            "256",
            "--no-session",
            "--no-context-files",
            "--cwd",
            str(project),
            *args,
        ],
        capture_output=True,
        text=True,
        cwd=ROOT,
        env={**os.environ, "BRAID_AGENT_DIR": str(project / "agent-dir")},
        timeout=timeout,
    )


class _RelayState:
    """代理的观察记录。测试进程与 HTTP 线程共享同一个实例。"""

    def __init__(self, api_key: str) -> None:
        self.api_key = api_key
        self.received: list[str] = []
        self.forwarded = 0
        self.key_matched = False


def _make_handler(state: _RelayState) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        """第一跳固定 503，之后把请求原样转发到真实 DeepSeek。"""

        def do_POST(self) -> None:
            body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            state.received.append(self.path)
            if len(state.received) == 1:
                payload = json.dumps({"error": {"message": "Service Unavailable"}}).encode()
                self.send_response(503)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
            state.key_matched = self.headers.get("Authorization") == f"Bearer {state.api_key}"
            if real_requests["n"] >= MAX_REAL_REQUESTS:
                self.send_error(429, "real request budget exhausted")
                return
            real_requests["n"] += 1
            state.forwarded += 1
            self._relay(body)

        def _relay(self, body: bytes) -> None:
            headers = {
                "Authorization": f"Bearer {state.api_key}",
                "Content-Type": "application/json",
                "Accept": "text/event-stream",
            }
            with (
                httpx.Client(timeout=180.0) as client,
                client.stream("POST", UPSTREAM_URL, content=body, headers=headers) as upstream,
            ):
                self.send_response(upstream.status_code)
                self.send_header(
                    "Content-Type", upstream.headers.get("content-type", "text/event-stream")
                )
                self.end_headers()
                for chunk in upstream.iter_bytes():
                    self.wfile.write(chunk)
                    self.wfile.flush()

        def log_message(self, format: str, *args: object) -> None:
            pass

    return Handler


@contextmanager
def relay_endpoint(state: _RelayState) -> Iterator[int]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(state))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield int(server.server_address[1])
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5.0)


def test_default_wiring_leaves_a_successful_real_request_untouched(tmp_path: Path) -> None:
    require_key()
    assert real_requests["n"] < MAX_REAL_REQUESTS, "实测请求数超过硬上限"
    real_requests["n"] += 1

    project = tmp_path / "project"
    project.mkdir()
    result = run_cli("--mode", "json", PROMPT, project=project)

    assert result.returncode == 0, result.stderr
    items = records(result)
    assert of_type(items, "auto_retry_start") == []
    assert of_type(items, "auto_retry_end") == []
    assert [item["willRetry"] for item in of_type(items, "agent_end")] == [False]
    answer = final_assistant(items)
    assert answer["stopReason"] == "stop"
    assert text_of(answer).strip()
    usage = answer["usage"]
    assert int(usage["output"]) <= 256
    print(
        f"\n[live] 成功路径：真实请求 {real_requests['n']} 次，stopReason={answer['stopReason']}，"
        f"input={usage['input']} output={usage['output']} 回答={text_of(answer)!r}"
    )


def test_product_retry_recovers_from_a_transient_503_with_the_real_key(tmp_path: Path) -> None:
    api_key = require_key()
    state = _RelayState(api_key)
    project = tmp_path / "project"
    config = project / ".braid" / "settings.json"
    config.parent.mkdir(parents=True)
    with relay_endpoint(state) as port:
        config.write_text(project_config(port), encoding="utf-8")
        result = run_cli("--mode", "json", PROMPT, project=project)

    assert result.returncode == 0, result.stderr
    items = records(result)
    starts = of_type(items, "auto_retry_start")
    assert [(item["attempt"], item["maxAttempts"], item["delayMs"]) for item in starts] == [
        (1, 2, 1)
    ]
    assert "503" in str(starts[0]["errorMessage"])
    assert of_type(items, "auto_retry_end") == [
        {"type": "auto_retry_end", "success": True, "attempt": 1}
    ]
    assert [item["willRetry"] for item in of_type(items, "agent_end")] == [True, False]
    answer = final_assistant(items)
    assert answer["stopReason"] == "stop"
    assert text_of(answer).strip()
    assert state.received == ["/v1/chat/completions", "/v1/chat/completions"]
    assert state.forwarded == 1
    assert state.key_matched, "转发到真实端点时没有带上 .env 里的密钥"
    assert real_requests["n"] <= MAX_REAL_REQUESTS, "实测请求数超过硬上限"
    usage = answer["usage"]
    print(
        f"\n[live] 重试路径：代理收到 {len(state.received)} 次请求（首跳 503），"
        f"真实转发 {state.forwarded} 次，真实端点累计 {real_requests['n']} 次，"
        f"stopReason={answer['stopReason']}，"
        f"input={usage['input']} output={usage['output']} 回答={text_of(answer)!r}"
    )
