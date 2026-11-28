"""真实端点实测：缓存用量统计与"取消不必等读超时"。

```bash
uv run pytest tests/cli/test_protocol_and_cost_live.py -m network -q -s
```

**请求预算：两个用例合计 3 次请求（硬上限 5）。** 第一个是一份真实会话的两轮提问，
第二个是一次被中途取消的请求。

凭证与端点来自真实的 ``~/.braid/settings.json``（不改 ``HOME``、不注入模型环境变量）。

为什么这两条要在真实端点上跑：缓存命中与否由服务端决定，注入的假数据证明不了
"``cache_read`` 真的从响应里读出来了"；取消的等待方式只有在真实的、会持续推帧的
SSE 连接上才有意义（离线用例用的是 mock 传输）。
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path
from typing import cast

import pytest

from braid_ai import (
    AnthropicConfig,
    AnthropicProvider,
    CancelToken,
    ErrorEvent,
    Model,
    Models,
    SimpleStreamOptions,
    StreamOptions,
    SystemMessage,
    TextContent,
    TranscriptContext,
    UserMessage,
)
from braid_ai.utils.clock import SystemClock
from braid_coding_agent.config import create_models, load_config
from braid_coding_agent.credentials import Credentials

pytestmark = pytest.mark.network

ROOT = Path(__file__).resolve().parents[2]

#: 每个用例的模型请求硬上限。超过即失败，宁可红也不要继续花钱。
MAX_REQUESTS = 5


def real_model_spec() -> str:
    """真实 ``~/.braid/settings.json`` 里的模型，拼成 ``provider/id``。"""
    path = Path.home() / ".braid" / "settings.json"
    if not path.is_file():
        pytest.skip(f"没有 {path}，请先写入 base_url / apikey / model")
    document = json.loads(path.read_text(encoding="utf-8"))
    model = document.get("model")
    if not model:
        pytest.skip("settings.json 里没有 model")
    assert document.get("apikey"), "settings.json 里没有 apikey"
    return f"custom/{model}"


def clean_env() -> dict[str, str]:
    """去掉可能改写配置来源的变量，让请求只能走 settings.json 那一条。"""
    return {
        key: value
        for key, value in os.environ.items()
        if key not in {"BRAID_AGENT_DIR", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "BRAID_MODEL"}
    }


@pytest.fixture()
def workdir() -> Iterator[Path]:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "work").mkdir()
        yield root


def session_files(workdir: Path) -> list[Path]:
    return sorted((workdir / "sessions").glob("*.jsonl"))


def records(path: Path) -> list[dict[str, object]]:
    return [
        json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()
    ]


def assistant_usages(path: Path) -> list[dict[str, object]]:
    usages: list[dict[str, object]] = []
    for record in records(path):
        if record.get("type") != "message":
            continue
        message = record.get("message")
        if not isinstance(message, dict):
            continue
        entry = cast("dict[str, object]", message)
        if entry.get("role") != "assistant":
            continue
        usage = entry.get("usage")
        if isinstance(usage, dict):
            usages.append(cast("dict[str, object]", usage))
    return usages


def test_cache_usage_is_reported_on_a_real_session(workdir: Path) -> None:
    """两轮提问后 ``/status`` 的缓存数字与会话文件里的一致。

    断言的是**统计口径**，不是"一定命中"：命中率由服务端的前缀缓存决定，换个网关
    就可能为 0。这里保证的是"从响应里读到的缓存字段真的进了累计"。
    """
    model = real_model_spec()
    script = "\n".join(
        [
            "用一句话说明什么是提示词缓存",
            "再用一句话说明它为什么省钱",
            "/status",
            "/quit",
        ]
    )
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "braid_coding_agent.cli",
            "--repl",
            "--no-context-files",
            "--no-mcp",
            "--no-retry",
            "--max-tokens",
            "256",
            "--tools",
            "read",
            "--session-dir",
            str(workdir / "sessions"),
            "--cwd",
            str(workdir / "work"),
            "--model",
            model,
        ],
        input=script + "\n",
        capture_output=True,
        text=True,
        cwd=str(ROOT),
        env=clean_env(),
        timeout=240.0,
    )
    assert result.returncode == 0, result.stderr
    assert "缓存命中" in result.stdout, result.stdout[-2000:]

    files = session_files(workdir)
    assert len(files) == 1, files
    usages = assistant_usages(files[0])
    assert len(usages) == 2, usages
    cache_read = sum(int(usage.get("cacheRead", 0)) for usage in usages)  # type: ignore[arg-type]
    cache_write = sum(int(usage.get("cacheWrite", 0)) for usage in usages)  # type: ignore[arg-type]
    fresh = sum(int(usage.get("input", 0)) for usage in usages)  # type: ignore[arg-type]
    prompt = fresh + cache_read + cache_write

    # /status 的那一行就是这三个数字算出来的。
    assert f"读 {cache_read} / 输入 {prompt} tokens" in result.stdout, result.stdout[-2000:]
    print(f"\n[live] 会话：{files[0].name}")
    print(
        f"[live] 用量：输入 {fresh} · 缓存读 {cache_read} · 缓存写 {cache_write}"
        f" · 命中率 {cache_read / prompt if prompt else 0:.1%}"
    )
    # 两轮提问 = 2 次请求，硬上限 5。
    assert len(usages) <= MAX_REQUESTS


async def test_a_real_stream_stops_shortly_after_cancellation(workdir: Path) -> None:
    """取消在"端点还在推帧"时就生效：不等读超时（那把默认 300 秒的刀砍在会话上）。

    做法是收到第一个文本增量就置位取消令牌，然后等流自己收尾。断言两件事：
    终态是 ``aborted``，以及从取消到收尾在几秒内完成。
    """
    specs = load_config(agent_dir=Path.home() / ".braid", cwd=str(workdir), env={})
    # 凭证链与 CLI 一致：环境变量 → 系统钥匙串 → settings.json 里的静态密钥。
    models: Models = create_models(
        specs, clock=SystemClock(), auth=Credentials(specs, env={}).resolver()
    )
    provider_id, _, model_id = real_model_spec().partition("/")
    model = models.get_model(provider_id, model_id)
    assert isinstance(model, Model), "settings.json 里的模型没有进注册表"

    token = CancelToken()
    stream = models.stream(
        model,
        TranscriptContext(
            messages=[UserMessage(timestamp=0, content="逐行输出 1 到 80，每行一个数字")]
        ),
        SimpleStreamOptions(signal=token, max_tokens=1024),
    )

    cancelled_at = 0.0
    events: list[object] = []
    async with asyncio.timeout(60):
        async for event in stream:
            events.append(event)
            if event.type == "text_delta" and not token.cancelled:  # type: ignore[attr-defined]
                token.cancel("test interruption")
                cancelled_at = time.monotonic()

    final = events[-1]
    assert isinstance(final, ErrorEvent), final
    assert final.reason == "aborted", final.error.error_message
    assert final.error.stop_reason == "aborted"
    elapsed = time.monotonic() - cancelled_at
    print(f"\n[live] 模型 {model.id} · 取消后收尾 {elapsed:.2f} 秒 · 事件 {len(events)} 个")
    assert elapsed < 10, f"取消之后等了 {elapsed:.1f} 秒，说明取消点还压在读取返回上"


async def test_the_anthropic_adapter_talks_to_the_real_gateway(workdir: Path) -> None:
    """Anthropic 协议在真实端点上跑通：请求被接受、SSE 帧被翻译、用量被读出来。

    用的是 ``settings.json`` 里的同一个网关与密钥，只把 ``api`` 换成
    ``anthropic-messages``：那个网关同时提供 ``/chat/completions`` 与 ``/messages``
    两个入口，这条用例证明第二个入口的请求形状与事件映射都是对的（字段写错时服务端
    只会静默忽略，靠离线断言很难发现）。
    """
    del workdir
    document = settings_document()
    model = Model(
        id=str(document["model"]),
        name=str(document["model"]),
        api="anthropic-messages",
        provider="gw",
        base_url=str(document["base_url"]),
        context_window=200_000,
        max_tokens=256,
    )
    provider = AnthropicProvider(
        AnthropicConfig(
            base_url=str(document["base_url"]),
            api_key=str(document["apikey"]),
            cache_breakpoints=("system", "messages"),
        ),
        provider_id="gw",
    )
    stream = provider.stream(
        model,
        TranscriptContext(
            messages=[
                SystemMessage(timestamp=0, content="你是一个极其简短的助手。"),
                UserMessage(timestamp=1, content="只回答两个字：收到"),
            ]
        ),
        StreamOptions(max_tokens=64),
    )

    events: list[object] = []
    async with asyncio.timeout(120):
        async for event in stream:
            events.append(event)
    final = await stream.result()

    kinds = [getattr(event, "type", "") for event in events]
    assert kinds[0] == "start", kinds
    assert kinds[-1] == "done", kinds
    text = "".join(block.text for block in final.content if isinstance(block, TextContent)).strip()
    assert text, events
    assert final.stop_reason in ("stop", "length")
    assert final.usage.input > 0
    print(f"\n[live] Anthropic 端点 · 事件 {kinds}")
    print(
        f"[live] 回答：{text[:40]} · 输入 {final.usage.input} · 输出 {final.usage.output}"
        f" · 缓存读 {final.usage.cache_read} · 缓存写 {final.usage.cache_write}"
    )


def settings_document() -> dict[str, object]:
    """真实 ``~/.braid/settings.json``。缺文件或字段时跳过，不让用例假通过。"""
    path = Path.home() / ".braid" / "settings.json"
    if not path.is_file():
        pytest.skip(f"没有 {path}，请先写入 base_url / apikey / model")
    document = json.loads(path.read_text(encoding="utf-8"))
    for key in ("base_url", "apikey", "model"):
        if not document.get(key):
            pytest.skip(f"settings.json 里没有 {key}")
    return cast("dict[str, object]", document)
