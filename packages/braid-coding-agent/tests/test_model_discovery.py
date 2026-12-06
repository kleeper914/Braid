"""端点刷新：解析 ``GET /models``、补齐缺失元数据、缓存与合并。

全部离线：HTTP 层用 ``httpx.MockTransport`` 喂固定响应，真实端点在
``tests/cli/test_model_discovery_live.py``。

内置的 ``deepseek`` 也开着 ``discover``，所以每条用例都用一份空环境加一个独占的钥匙串
服务名：测试进程若带着真实 Key（环境变量或钥匙串）跑起来，刷新就会去访问真端点。
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest

from braid_coding_agent.config import (
    CONFIG_FILE_NAME,
    AgentConfig,
    ProviderEntry,
    load_config,
)
from braid_coding_agent.credentials import Credentials, SystemKeychain
from braid_coding_agent.discovery import (
    CACHE_FILE_NAME,
    ProviderRefresh,
    RefreshReport,
    merge_cached,
    parse_models_payload,
    refresh_catalog,
)

#: 每次导入都换一个服务名：不会读到开发机上真实登录过的 Key。
KEYCHAIN_SERVICE = f"braid-test-{uuid.uuid4().hex}"

DEEPSEEK_SHAPED = {
    "object": "list",
    "data": [
        {
            "id": "deepseek-flash",
            "name": "DeepSeek-V4.1-Flash",
            "context_window": 1_048_576,
            "max_output_tokens": 393_216,
            "input_modalities": ["text", "image"],
            "effort": {"supported_levels": ["low", "high", "max"], "default": "high"},
        },
        {
            "id": "deepseek-v4-pro",
            "name": "DeepSeek-V4-Pro",
            "context_window": 1_048_576,
            "max_output_tokens": 393_216,
            "input_modalities": ["text"],
            "effort": {"supported_levels": ["low", "high", "max"]},
        },
    ],
}


def write(path: Path, document: dict[str, object]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


def credentials_for(config: AgentConfig) -> Credentials:
    return Credentials(config, env={}, keychain=SystemKeychain(service=KEYCHAIN_SERVICE))


def catalog_with(tmp_path: Path, document: dict[str, object]) -> AgentConfig:
    write(tmp_path / ".braid" / CONFIG_FILE_NAME, document)
    return load_config(agent_dir=tmp_path / "agent", cwd=str(tmp_path), env={})


def local_catalog(tmp_path: Path, *, fallbacks: bool = False) -> AgentConfig:
    provider: dict[str, object] = {
        "base_url": "http://127.0.0.1:9/v1",
        "discover": True,
    }
    if fallbacks:
        provider["discover_context_window"] = 32000
        provider["discover_max_tokens"] = 4000
    return catalog_with(
        tmp_path,
        {
            "providers": {"local": provider},
            "models": {"local/hand-written": {"context_window": 8000, "max_tokens": 1000}},
        },
    )


def client_returning(payload: object, *, status: int = 200) -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json=payload)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def local_result(report: RefreshReport) -> ProviderRefresh:
    return next(item for item in report.providers if item.provider_id == "local")


@pytest.fixture
def isolated_keychain() -> Iterator[SystemKeychain]:
    """一个独占服务名的真钥匙串，用完把写进去的条目删掉。"""
    store = SystemKeychain(service=KEYCHAIN_SERVICE)
    if not store.available:
        pytest.skip("这台机器没有可用的系统钥匙串后端")
    yield store
    for account in ("local", "deepseek"):
        store.delete(account)


async def test_refresh_adopts_endpoint_metadata(tmp_path: Path) -> None:
    config = local_catalog(tmp_path)

    async with client_returning(DEEPSEEK_SHAPED) as client:
        merged, report = await refresh_catalog(
            config,
            agent_dir=tmp_path / "agent",
            credentials=credentials_for(config),
            client=client,
        )

    flash = merged.find("local", "deepseek-flash")
    assert flash is not None
    assert flash.context_window == 1_048_576
    assert flash.max_tokens == 393_216
    assert flash.input == ["text", "image"]
    # 端点声明了档位就说明它会思考，off 一定要在（表示"请求里不带思考参数"）。
    assert flash.reasoning is True
    assert flash.thinking_levels == ("off", "low", "high", "max")
    assert flash.default_effort == "high"
    # 目录里手写的那条还在，新条目追加在后面。
    assert merged.find("local", "hand-written") is not None
    assert merged.is_discovered("local", "deepseek-flash") is True
    assert merged.is_discovered("local", "hand-written") is False

    assert local_result(report).added == tuple(
        model for model in merged.providers[-1].models if model.id != "hand-written"
    )
    assert report.added_count == 2
    assert report.lines()[0].startswith("模型目录已刷新：新增 2 个模型")


def test_endpoint_effort_levels_do_not_duplicate_off() -> None:
    entry = ProviderEntry(
        id="local",
        base_url="http://127.0.0.1:9/v1",
        env_key=None,
        max_tokens_field="max_tokens",
        models=(),
        discover_context_window=8192,
        discover_max_tokens=4096,
    )

    models, _ = parse_models_payload(
        {
            "data": [
                {
                    "id": "thinker",
                    "context_window": 32768,
                    "max_output_tokens": 4096,
                    "effort": {
                        "supported_levels": ["off", "low", "high"],
                        "default": "high",
                    },
                }
            ]
        },
        entry=entry,
    )

    assert models[0].thinking_levels == ("off", "low", "high")
    assert models[0].default_effort == "high"


def test_model_id_profile_fills_missing_endpoint_effort() -> None:
    entry = ProviderEntry(
        id="local",
        base_url="http://127.0.0.1:9/v1",
        env_key=None,
        max_tokens_field="max_tokens",
        models=(),
        discover_context_window=8192,
        discover_max_tokens=4096,
    )

    models, _ = parse_models_payload(
        {
            "data": [
                {
                    "id": "deepseek-v4-flash",
                    "context_window": 256000,
                    "max_output_tokens": 131072,
                }
            ]
        },
        entry=entry,
    )

    assert models[0].reasoning is True
    assert models[0].thinking_levels == ("off", "low", "high", "max")
    assert models[0].default_effort == "high"


async def test_refresh_uses_provider_fallbacks_for_a_bare_list(tmp_path: Path) -> None:
    config = local_catalog(tmp_path, fallbacks=True)
    bare = {"data": [{"id": "some-model", "object": "model", "owned_by": "local"}]}

    async with client_returning(bare) as client:
        merged, _ = await refresh_catalog(
            config,
            agent_dir=tmp_path / "agent",
            credentials=credentials_for(config),
            client=client,
        )

    model = merged.find("local", "some-model")
    assert model is not None
    assert model.context_window == 32_000
    assert model.max_tokens == 4000
    # 端点没声明能力，按"只吃文本、不思考"处理。
    assert model.input == ["text"]
    assert model.reasoning is False
    assert model.thinking_levels == ()


async def test_refresh_skips_models_without_metadata(tmp_path: Path) -> None:
    config = local_catalog(tmp_path)
    bare = {"data": [{"id": "embedding-3"}, {"id": "gpt-x", "context_window": 8000}]}

    async with client_returning(bare) as client:
        merged, report = await refresh_catalog(
            config,
            agent_dir=tmp_path / "agent",
            credentials=credentials_for(config),
            client=client,
        )

    assert merged.find("local", "embedding-3") is None
    assert merged.find("local", "gpt-x") is None
    notes = local_result(report).notes
    assert any("embedding-3" in note for note in notes)
    assert any("gpt-x" in note and "输出上限" in note for note in notes)


async def test_configured_values_win_over_the_endpoint(tmp_path: Path) -> None:
    config = local_catalog(tmp_path)
    payload = {
        "data": [{"id": "hand-written", "context_window": 999_999, "max_output_tokens": 999_999}]
    }

    async with client_returning(payload) as client:
        merged, report = await refresh_catalog(
            config,
            agent_dir=tmp_path / "agent",
            credentials=credentials_for(config),
            client=client,
        )

    model = merged.find("local", "hand-written")
    assert model is not None
    assert model.context_window == 8000
    assert local_result(report).added == ()


async def test_cache_round_trip_feeds_the_next_start(tmp_path: Path) -> None:
    config = local_catalog(tmp_path)

    async with client_returning(DEEPSEEK_SHAPED) as client:
        await refresh_catalog(
            config,
            agent_dir=tmp_path / "agent",
            credentials=credentials_for(config),
            client=client,
        )

    cache = json.loads((tmp_path / "agent" / CACHE_FILE_NAME).read_text(encoding="utf-8"))
    assert cache["version"] == 1
    assert [m["id"] for m in cache["providers"]["local"]["models"]] == [
        "deepseek-flash",
        "deepseek-v4-pro",
    ]

    # 新进程：只有配置，没有网络，缓存把刷出来的条目补回来。
    fresh = local_catalog(tmp_path)
    assert fresh.find("local", "deepseek-flash") is None
    merged = merge_cached(fresh, agent_dir=tmp_path / "agent")
    cached = merged.find("local", "deepseek-flash")
    assert cached is not None
    assert cached.default_effort == "high"
    assert merged.is_discovered("local", "deepseek-flash") is True


async def test_http_error_is_reported_and_cache_survives(tmp_path: Path) -> None:
    config = local_catalog(tmp_path)
    async with client_returning(DEEPSEEK_SHAPED) as client:
        await refresh_catalog(
            config,
            agent_dir=tmp_path / "agent",
            credentials=credentials_for(config),
            client=client,
        )

    async with client_returning({"error": "bad key"}, status=401) as client:
        _merged, report = await refresh_catalog(
            config,
            agent_dir=tmp_path / "agent",
            credentials=credentials_for(config),
            client=client,
        )

    failed = local_result(report)
    assert failed.error is not None
    assert "HTTP 401" in failed.error
    assert any("local：失败 HTTP 401" in line for line in report.lines())
    # 上一次成功的清单还在缓存里，不该因为这次 401 消失。
    assert merge_cached(config, agent_dir=tmp_path / "agent").find("local", "deepseek-flash")


async def test_missing_env_key_skips_without_a_request(tmp_path: Path) -> None:
    config = catalog_with(
        tmp_path,
        {
            "providers": {
                "local": {
                    "base_url": "http://127.0.0.1:9/v1",
                    "env_key": "LOCAL_API_KEY",
                    "discover": True,
                }
            },
            "models": {"local/hand-written": {"context_window": 8000, "max_tokens": 1000}},
        },
    )
    called: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        called.append(request)
        return httpx.Response(200, json=DEEPSEEK_SHAPED)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        merged, report = await refresh_catalog(
            config,
            agent_dir=tmp_path / "agent",
            credentials=credentials_for(config),
            client=client,
        )

    assert called == []
    assert merged.find("local", "hand-written") is not None
    assert any("LOCAL_API_KEY" in note for note in local_result(report).notes)


async def test_a_keychain_secret_is_enough_for_the_refresh(
    tmp_path: Path, isolated_keychain: SystemKeychain
) -> None:
    """凭证链与请求路径共用同一份解析：钥匙串里有一条就够，不必设环境变量。"""
    config = catalog_with(
        tmp_path,
        {
            "providers": {
                "local": {
                    "base_url": "http://127.0.0.1:9/v1",
                    "env_key": "LOCAL_API_KEY",
                    "discover": True,
                }
            },
            "models": {"local/hand-written": {"context_window": 8000, "max_tokens": 1000}},
        },
    )
    isolated_keychain.set("local", "keychain-secret")
    headers: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        headers.append(request.headers.get("authorization", ""))
        return httpx.Response(200, json=DEEPSEEK_SHAPED)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        await refresh_catalog(
            config,
            agent_dir=tmp_path / "agent",
            credentials=Credentials(config, env={}, keychain=isolated_keychain),
            client=client,
        )

    assert headers == ["Bearer keychain-secret"]


async def test_only_discover_providers_are_contacted(tmp_path: Path) -> None:
    config = local_catalog(tmp_path)
    called: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        called.append(str(request.url))
        return httpx.Response(200, json=DEEPSEEK_SHAPED)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        _, report = await refresh_catalog(
            config,
            agent_dir=tmp_path / "agent",
            credentials=credentials_for(config),
            client=client,
        )

    # 内置 openai 没开 discover，不在请求之列；deepseek 开着但没有凭证，被跳过。
    assert called == ["http://127.0.0.1:9/v1/models"]
    assert [item.provider_id for item in report.providers] == ["deepseek", "local"]


def test_corrupt_cache_is_ignored(tmp_path: Path) -> None:
    config = local_catalog(tmp_path)
    cache = tmp_path / "agent" / CACHE_FILE_NAME
    cache.parent.mkdir(parents=True)
    cache.write_text("{ not json", encoding="utf-8")

    merged = merge_cached(config, agent_dir=tmp_path / "agent")

    assert merged.model_specs() == config.model_specs()


def test_parse_rejects_a_document_without_data() -> None:
    entry = ProviderEntry(
        id="local",
        base_url="http://127.0.0.1:9/v1",
        env_key=None,
        max_tokens_field="max_tokens",
        models=(),
    )

    with pytest.raises(ValueError, match="data"):
        parse_models_payload({"object": "list"}, entry=entry)
