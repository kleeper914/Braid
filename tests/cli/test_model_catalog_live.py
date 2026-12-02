"""真实端点实测：目录里声明的条目真的能发出请求。

```bash
uv run --env-file .env pytest tests/cli/test_model_catalog_live.py -m network -q -s
```

**请求预算：2 次（硬上限 3）。**

1. **内置条目** ``deepseek/deepseek-flash``：JSON 模式下回答的 ``model`` 字段必须是这个 id，
   ``stopReason`` 是 ``stop``。这条同时证明目录里的 ``max_tokens``（393216）没有让请求被
   服务端拒绝。
2. **只存在于配置文件的 provider**（``ds-alt``，同一个 DeepSeek 端点、不同 provider id）：
   同一条提示。缺陷的原始形态是 "未知 provider: ds-alt（当前注册: faux, deepseek）"，
   这条一旦返回回答，说明 settings.json 真的造出了 Provider 并解析到了凭证。

离线用例只能证明目录被读进了注册表；端到端是否打得通只有真实请求能回答。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.network

ROOT = Path(__file__).resolve().parents[2]
API_KEY_ENV = "DEEPSEEK_API_KEY"

#: 硬性请求上限。超过它直接断言失败，宁可测试红也不要继续花钱。
MAX_REQUESTS = 3

QUESTION = "用一句话说明什么是模型目录，不要使用任何工具。"

ALT_PROVIDER = {
    "providers": {
        "ds-alt": {
            "base_url": "https://api.deepseek.com/v1",
            "env_key": "DEEPSEEK_API_KEY",
        }
    },
    "models": {
        "ds-alt/deepseek-flash": {
            "name": "DeepSeek V4.1 Flash (配置声明)",
            "context_window": 1048576,
            "max_tokens": 8192,
        }
    },
}

requests = {"n": 0}


def run_cli(
    *args: str, home: Path, project: Path, agent_dir: Path | None = None
) -> subprocess.CompletedProcess[str]:
    requests["n"] += 1
    assert requests["n"] <= MAX_REQUESTS, f"实测请求数超过上限 {MAX_REQUESTS}，已中止"
    return subprocess.run(
        [sys.executable, "-m", "braid_coding_agent.cli", *args],
        capture_output=True,
        text=True,
        cwd=str(project),
        env={
            **os.environ,
            "HOME": str(home),
            "BRAID_AGENT_DIR": str(agent_dir if agent_dir is not None else home / ".braid"),
        },
        timeout=300.0,
    )


def final_assistant(result: subprocess.CompletedProcess[str]) -> dict[str, object]:
    records = [json.loads(line) for line in result.stdout.splitlines() if line.strip()]
    messages = [
        record
        for record in records
        if record["type"] == "message_end" and record["message"]["role"] == "assistant"
    ]
    assert messages, result.stdout[-2000:]
    return messages[-1]["message"]  # type: ignore[no-any-return]


def text_of(message: dict[str, object]) -> str:
    blocks = message["content"]
    assert isinstance(blocks, list)
    return "".join(str(block["text"]) for block in blocks if block["type"] == "text")  # type: ignore[index]


@pytest.mark.skipif(not os.environ.get(API_KEY_ENV), reason=f"没有 {API_KEY_ENV}")
def test_builtin_entry_serves_a_real_request(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()

    result = run_cli(
        "--mode",
        "json",
        QUESTION,
        "--model",
        "deepseek/deepseek-flash",
        "--no-session",
        "--no-context-files",
        home=tmp_path / "home",
        project=project,
    )
    assert result.returncode == 0, result.stderr

    message = final_assistant(result)
    assert message["model"] == "deepseek-flash"
    assert message["stopReason"] == "stop"
    assert text_of(message).strip(), "回答是空的"

    usage = message["usage"]
    assert isinstance(usage, dict)
    print(
        f"\n[live] 内置条目 requests={requests['n']} "
        f"input={usage['input']} output={usage['output']}"
    )


@pytest.mark.skipif(not os.environ.get(API_KEY_ENV), reason=f"没有 {API_KEY_ENV}")
def test_provider_from_config_file_serves_a_real_request(tmp_path: Path) -> None:
    project = tmp_path / "project"
    config = project / ".braid" / "settings.json"
    config.parent.mkdir(parents=True)
    config.write_text(json.dumps(ALT_PROVIDER), encoding="utf-8")

    result = run_cli(
        "--mode",
        "json",
        QUESTION,
        "--model",
        "ds-alt/deepseek-flash",
        "--no-session",
        "--no-context-files",
        home=tmp_path / "home",
        project=project,
    )
    assert result.returncode == 0, result.stderr

    message = final_assistant(result)
    assert message["provider"] == "ds-alt"
    assert message["stopReason"] == "stop"
    assert text_of(message).strip(), "回答是空的"
    usage = message["usage"]
    assert isinstance(usage, dict)
    print(
        f"\n[live] 配置声明的 provider requests={requests['n']} "
        f"input={usage['input']} output={usage['output']}"
    )
