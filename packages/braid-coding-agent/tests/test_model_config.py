"""配置里的模型目录：内置条目、四层文件的合并与字段校验。

这一层是纯数据，所以断言直接对着 :class:`AgentConfig` 写：哪些 provider、每个模型的
上下文与输出上限、默认值来自哪份文件、写错的字段报什么错。进程级行为在
``tests/cli/test_model_catalog.py``，配置层级与优先级在 ``test_config_layers.py``。
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from braid_ai import AnthropicProvider, FakeClock
from braid_ai.providers.openai_compat import OpenAICompatProvider
from braid_coding_agent.config import (
    BUILTIN_SOURCE,
    CONFIG_FILE_NAME,
    AgentConfig,
    ConfigError,
    ProviderEntry,
    create_models,
    load_config,
)


def write(path: Path, document: dict[str, object]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


def load(tmp_path: Path) -> AgentConfig:
    return load_config(agent_dir=tmp_path / "agent", cwd=str(tmp_path), env={})


def provider_of(config: AgentConfig, provider_id: str) -> ProviderEntry:
    entry = config.provider(provider_id)
    assert entry is not None
    return entry


def test_builtin_catalog_needs_no_config_file(tmp_path: Path) -> None:
    config = load(tmp_path)

    assert config.sources == ()
    assert config.default_model is None
    assert config.default_model_source == BUILTIN_SOURCE
    assert config.model_specs() == [
        "deepseek/deepseek-flash",
        "deepseek/deepseek-v4-pro",
        "openai/gpt-6.1-sol",
        "openai/gpt-6.1-terra",
        "openai/gpt-6-astra",
        "openai/gpt-6-sol",
        "openai/gpt-6-luna",
    ]

    deepseek = config.find("deepseek", "deepseek-flash")
    assert deepseek is not None
    assert deepseek.context_window == 1_048_576
    assert deepseek.max_tokens == 393_216
    assert deepseek.cost.input == 0.15
    # 端点声明的是 low/high/max，目录如实抄下来（P-109）：钳制只能落在这三档。
    assert deepseek.reasoning is True
    assert deepseek.thinking_levels == ("off", "low", "high", "max")

    openai = config.find("openai", "gpt-6.1-sol")
    assert openai is not None
    assert openai.context_window == 1_050_000
    assert openai.thinking_levels == ("low", "medium", "high", "xhigh", "max")
    assert openai.default_effort == "medium"


def test_project_file_adds_a_provider_and_model(tmp_path: Path) -> None:
    write(
        tmp_path / ".braid" / CONFIG_FILE_NAME,
        {
            "providers": {
                "local": {
                    "base_url": "http://127.0.0.1:8000/v1",
                    "env_key": "LOCAL_API_KEY",
                }
            },
            "models": {
                "local/qwen2.5-coder-32b": {
                    "name": "Qwen2.5 Coder",
                    "context_window": 32768,
                    "max_tokens": 4096,
                }
            },
        },
    )

    config = load(tmp_path)

    assert config.provider_ids() == ["deepseek", "openai", "local"]
    model = config.find("local", "qwen2.5-coder-32b")
    assert model is not None
    assert model.name == "Qwen2.5 Coder"
    assert model.context_window == 32_768
    assert model.max_tokens == 4096
    # 没写的字段取保守默认：只吃文本、不声明思考、单价为 0。
    assert model.input == ["text"]
    assert model.reasoning is False
    assert model.cost.output == 0.0
    assert config.sources == (str(tmp_path / ".braid" / CONFIG_FILE_NAME),)


def test_model_entry_overrides_only_the_fields_it_writes(tmp_path: Path) -> None:
    write(
        tmp_path / ".braid" / CONFIG_FILE_NAME,
        {"models": {"deepseek/deepseek-flash": {"context_window": 64000}}},
    )

    model = load(tmp_path).find("deepseek", "deepseek-flash")

    assert model is not None
    assert model.context_window == 64_000
    # 其余字段沿用内置条目，不需要抄一遍。
    assert model.max_tokens == 393_216
    assert model.name == "DeepSeek V4.1 Flash"
    assert model.cost.output == 0.6
    assert model.thinking_levels == ("off", "low", "high", "max")


def test_project_provider_block_overrides_the_global_block(tmp_path: Path) -> None:
    write(
        tmp_path / "agent" / CONFIG_FILE_NAME,
        {
            "providers": {
                "deepseek": {
                    "base_url": "http://127.0.0.1:8000/v1",
                    "max_tokens_field": "max_completion_tokens",
                }
            }
        },
    )
    write(
        tmp_path / ".braid" / CONFIG_FILE_NAME,
        {"providers": {"deepseek": {"env_key": "MY_DEEPSEEK_KEY"}}},
    )

    entry = provider_of(load(tmp_path), "deepseek")

    assert entry.base_url == "http://127.0.0.1:8000/v1"
    assert entry.env_key == "MY_DEEPSEEK_KEY"
    assert entry.max_tokens_field == "max_completion_tokens"


def test_defaults_are_read_from_both_files(tmp_path: Path) -> None:
    write(
        tmp_path / "agent" / CONFIG_FILE_NAME,
        {
            "default_model": "deepseek/deepseek-flash",
            "default_thinking": "low",
        },
    )
    write(
        tmp_path / ".braid" / CONFIG_FILE_NAME,
        {"default_thinking": "high"},
    )

    config = load(tmp_path)

    assert config.default_model == "deepseek/deepseek-flash"
    assert config.default_thinking == "high"
    # 默认模型的来源指向真正写它的那份文件：`/models` 用它回答"为什么是这个模型"。
    assert config.default_model_source == str(tmp_path / "agent" / CONFIG_FILE_NAME)
    assert config.default_thinking_source == str(tmp_path / ".braid" / CONFIG_FILE_NAME)


def test_unknown_provider_field_is_rejected(tmp_path: Path) -> None:
    path = write(
        tmp_path / ".braid" / CONFIG_FILE_NAME,
        {"providers": {"deepseek": {"baseUrl": "https://example.com"}}},
    )

    with pytest.raises(
        ConfigError, match=re.escape(f"{path}: providers.deepseek: 未知字段 baseUrl")
    ):
        load(tmp_path)


def test_provider_model_shorthand_requires_string_ids(tmp_path: Path) -> None:
    """``providers.x.models`` 只接受模型 id 字符串，完整条目写在顶层 ``models`` 里。"""
    write(
        tmp_path / ".braid" / CONFIG_FILE_NAME,
        {
            "providers": {
                "deepseek": {
                    "base_url": "http://127.0.0.1:8000/v1",
                    "models": [{"id": "x", "context_window": 8000, "max_tokens": 1000}],
                }
            }
        },
    )

    with pytest.raises(ConfigError, match="必须是非空字符串"):
        load(tmp_path)


def test_unknown_model_field_is_rejected(tmp_path: Path) -> None:
    write(
        tmp_path / ".braid" / CONFIG_FILE_NAME,
        {"models": {"deepseek/deepseek-flash": {"contextWindow": 128000}}},
    )

    with pytest.raises(ConfigError, match="未知字段 contextWindow"):
        load(tmp_path)


def test_model_key_must_name_a_provider(tmp_path: Path) -> None:
    write(
        tmp_path / ".braid" / CONFIG_FILE_NAME,
        {"models": {"deepseek-flash": {"context_window": 128000, "max_tokens": 8192}}},
    )

    with pytest.raises(ConfigError, match='模型键要写成 "provider/模型 id"'):
        load(tmp_path)


def test_model_key_must_name_a_declared_provider(tmp_path: Path) -> None:
    path = write(
        tmp_path / ".braid" / CONFIG_FILE_NAME,
        {"models": {"nowhere/m": {"context_window": 128000, "max_tokens": 8192}}},
    )

    with pytest.raises(
        ConfigError, match=re.escape(f'{path}: models."nowhere/m" 的 provider nowhere 没有声明')
    ):
        load(tmp_path)


def test_context_window_is_required(tmp_path: Path) -> None:
    path = write(
        tmp_path / ".braid" / CONFIG_FILE_NAME,
        {"models": {"deepseek/brand-new": {"max_tokens": 4096}}},
    )

    # 错误指向真正写了这条模型的那份文件，而不是内置目录。
    with pytest.raises(
        ConfigError, match=re.escape(f'{path}: models."deepseek/brand-new".context_window')
    ):
        load(tmp_path)


def test_max_tokens_is_required(tmp_path: Path) -> None:
    path = write(
        tmp_path / ".braid" / CONFIG_FILE_NAME,
        {"models": {"deepseek/brand-new": {"context_window": 128000}}},
    )

    with pytest.raises(
        ConfigError, match=re.escape(f'{path}: models."deepseek/brand-new".max_tokens')
    ):
        load(tmp_path)


@pytest.mark.parametrize("value", [0, -1, 1.5, "128000"])
def test_context_window_must_be_a_positive_integer(tmp_path: Path, value: object) -> None:
    write(
        tmp_path / ".braid" / CONFIG_FILE_NAME,
        {"models": {"deepseek/deepseek-flash": {"context_window": value}}},
    )

    with pytest.raises(ConfigError, match="必须是正整数"):
        load(tmp_path)


def test_max_tokens_field_has_two_legal_values(tmp_path: Path) -> None:
    write(
        tmp_path / ".braid" / CONFIG_FILE_NAME,
        {"providers": {"deepseek": {"max_tokens_field": "max_output_tokens"}}},
    )

    with pytest.raises(ConfigError, match="只支持 max_tokens、max_completion_tokens"):
        load(tmp_path)


def test_unknown_input_modality_is_rejected(tmp_path: Path) -> None:
    write(
        tmp_path / ".braid" / CONFIG_FILE_NAME,
        {"models": {"deepseek/deepseek-flash": {"input": ["text", "audio"]}}},
    )

    with pytest.raises(ConfigError, match="只支持 text、image"):
        load(tmp_path)


def test_negative_cost_is_rejected(tmp_path: Path) -> None:
    write(
        tmp_path / ".braid" / CONFIG_FILE_NAME,
        {"models": {"deepseek/deepseek-flash": {"cost_input": -1.0}}},
    )

    with pytest.raises(ConfigError, match="必须是非负数字"):
        load(tmp_path)


def test_unknown_cost_field_is_rejected(tmp_path: Path) -> None:
    write(
        tmp_path / ".braid" / CONFIG_FILE_NAME,
        {"models": {"deepseek/deepseek-flash": {"cost_per_request": 0.01}}},
    )

    with pytest.raises(ConfigError, match="未知字段 cost_per_request"):
        load(tmp_path)


def test_malformed_json_names_the_file(tmp_path: Path) -> None:
    path = tmp_path / ".braid" / CONFIG_FILE_NAME
    path.parent.mkdir(parents=True)
    path.write_text('{"providers":', encoding="utf-8")

    with pytest.raises(ConfigError, match=f"{path}: 不是合法的 JSON"):
        load(tmp_path)


def test_model_entry_must_be_an_object(tmp_path: Path) -> None:
    """模型条目只能是 JSON 对象；标量或数组在合并之前就报错。"""
    write(
        tmp_path / ".braid" / CONFIG_FILE_NAME,
        {"models": {"deepseek/deepseek-flash": "auto"}},
    )

    with pytest.raises(ConfigError, match="必须是 JSON 对象"):
        load(tmp_path)


def test_faux_provider_cannot_be_declared(tmp_path: Path) -> None:
    write(
        tmp_path / ".braid" / CONFIG_FILE_NAME,
        {"providers": {"faux": {"base_url": "http://127.0.0.1:1/v1"}}},
    )

    with pytest.raises(ConfigError, match="faux 是测试专用 provider"):
        load(tmp_path)


def test_thinking_levels_can_be_declared(tmp_path: Path) -> None:
    write(
        tmp_path / ".braid" / CONFIG_FILE_NAME,
        {"models": {"deepseek/deepseek-flash": {"thinking_levels": ["off", "high"]}}},
    )

    model = load(tmp_path).find("deepseek", "deepseek-flash")

    assert model is not None
    assert model.thinking_levels == ("off", "high")


def test_flat_settings_forward_thinking_fields(tmp_path: Path) -> None:
    write(
        tmp_path / ".braid" / CONFIG_FILE_NAME,
        {
            "base_url": "http://127.0.0.1:8000/v1",
            "env_key": "LOCAL_API_KEY",
            "model": "thinker",
            "context_window": 32768,
            "max_tokens": 4096,
            "reasoning": True,
            "thinking_levels": ["off", "low", "high"],
            "effort": "low",
            "default_effort": "low",
        },
    )

    config = load(tmp_path)
    model = config.find("custom", "thinker")

    assert model is not None
    assert model.reasoning is True
    assert model.thinking_levels == ("off", "low", "high")
    assert model.default_effort == "low"
    assert config.configured_effort("custom/thinker") == "low"


def test_model_id_infers_thinking_profile(tmp_path: Path) -> None:
    write(
        tmp_path / ".braid" / CONFIG_FILE_NAME,
        {
            "base_url": "http://127.0.0.1:8000/v1",
            "env_key": "LOCAL_API_KEY",
            "model": "deepseek-v4-flash",
            "context_window": 256000,
            "max_tokens": 131072,
        },
    )

    model = load(tmp_path).find("custom", "deepseek-v4-flash")

    assert model is not None
    assert model.reasoning is True
    assert model.thinking_levels == ("off", "low", "high", "max")
    assert model.default_effort == "high"


def test_explicit_reasoning_false_disables_model_id_inference(tmp_path: Path) -> None:
    write(
        tmp_path / ".braid" / CONFIG_FILE_NAME,
        {
            "base_url": "http://127.0.0.1:8000/v1",
            "env_key": "LOCAL_API_KEY",
            "model": "deepseek-v4-flash",
            "context_window": 256000,
            "max_tokens": 131072,
            "reasoning": False,
        },
    )

    model = load(tmp_path).find("custom", "deepseek-v4-flash")

    assert model is not None
    assert model.reasoning is False
    assert model.thinking_levels == ()
    assert model.default_effort is None


def test_explicit_thinking_levels_override_model_id_inference(tmp_path: Path) -> None:
    write(
        tmp_path / ".braid" / CONFIG_FILE_NAME,
        {
            "base_url": "http://127.0.0.1:8000/v1",
            "env_key": "LOCAL_API_KEY",
            "model": "deepseek-v4-flash",
            "context_window": 256000,
            "max_tokens": 131072,
            "thinking_levels": ["off", "low"],
        },
    )

    model = load(tmp_path).find("custom", "deepseek-v4-flash")

    assert model is not None
    assert model.reasoning is True
    assert model.thinking_levels == ("off", "low")
    assert model.default_effort is None


def test_thinking_levels_need_reasoning(tmp_path: Path) -> None:
    write(
        tmp_path / ".braid" / CONFIG_FILE_NAME,
        {
            "models": {
                "deepseek/no-thinking": {
                    "context_window": 8000,
                    "max_tokens": 1000,
                    "reasoning": False,
                    "thinking_levels": ["off", "high"],
                }
            }
        },
    )

    with pytest.raises(ConfigError, match="reasoning=false 的模型没有思考档位"):
        load(tmp_path)


def test_unknown_thinking_level_is_rejected(tmp_path: Path) -> None:
    write(
        tmp_path / ".braid" / CONFIG_FILE_NAME,
        {"models": {"deepseek/deepseek-flash": {"thinking_levels": ["off", "extreme"]}}},
    )

    with pytest.raises(ConfigError, match="只支持 off、minimal"):
        load(tmp_path)


def test_duplicate_thinking_level_is_rejected(tmp_path: Path) -> None:
    write(
        tmp_path / ".braid" / CONFIG_FILE_NAME,
        {"models": {"deepseek/deepseek-flash": {"thinking_levels": ["off", "high", "high"]}}},
    )

    with pytest.raises(ConfigError, match="档位 high 重复了"):
        load(tmp_path)


def test_discover_flags_are_read(tmp_path: Path) -> None:
    write(
        tmp_path / ".braid" / CONFIG_FILE_NAME,
        {
            "providers": {
                "local": {
                    "base_url": "http://127.0.0.1:8000/v1",
                    "discover": True,
                    "discover_context_window": 32000,
                    "discover_max_tokens": 4000,
                }
            },
            "models": {"local/one": {"context_window": 8000, "max_tokens": 1000}},
        },
    )

    entry = provider_of(load(tmp_path), "local")

    assert entry.discover is True
    assert entry.discover_context_window == 32_000
    assert entry.discover_max_tokens == 4000


def test_builtin_deepseek_is_discoverable_but_openai_is_not(tmp_path: Path) -> None:
    """DeepSeek 的 ``/models`` 带完整元数据，OpenAI 的只回 id 清单。"""
    config = load(tmp_path)

    assert provider_of(config, "deepseek").discover is True
    assert provider_of(config, "openai").discover is False


def test_anthropic_provider_is_registered_with_its_adapter(tmp_path: Path) -> None:
    write(
        tmp_path / ".braid" / CONFIG_FILE_NAME,
        {
            "providers": {
                "claude": {
                    "base_url": "https://api.anthropic.com",
                    "api": "anthropic-messages",
                    "env_key": "CLAUDE_KEY",
                }
            },
            "models": {
                "claude/claude-sonnet-4-6": {
                    "context_window": 200000,
                    "max_tokens": 8192,
                    "reasoning": True,
                }
            },
        },
    )
    config = load(tmp_path)

    entry = provider_of(config, "claude")
    assert entry.api == "anthropic-messages"
    assert [model.api for model in entry.models] == ["anthropic-messages"]

    models = create_models(config, clock=FakeClock(now=1_760_000_000_000, monotonic=0))
    provider = models.get_provider("claude")
    assert isinstance(provider, AnthropicProvider)
    assert provider.env_keys == ("CLAUDE_KEY",)
    # 默认断点跟着配置走进适配器，不需要再写一行配置就能命中缓存。
    assert provider.config.cache_breakpoints == ("tools", "system", "messages")


def test_cache_breakpoints_are_read_from_the_provider_block(tmp_path: Path) -> None:
    write(
        tmp_path / ".braid" / CONFIG_FILE_NAME,
        {
            "providers": {
                "claude": {
                    "base_url": "https://api.anthropic.com",
                    "api": "anthropic-messages",
                    "cache_breakpoints": ["system", "messages"],
                }
            },
            "models": {
                "claude/claude-sonnet-4-6": {
                    "context_window": 200000,
                    "max_tokens": 8192,
                }
            },
        },
    )
    config = load(tmp_path)

    assert provider_of(config, "claude").cache_breakpoints == ("system", "messages")

    models = create_models(config, clock=FakeClock(now=1_760_000_000_000, monotonic=0))
    provider = models.get_provider("claude")
    assert isinstance(provider, AnthropicProvider)
    assert provider.config.cache_breakpoints == ("system", "messages")


def test_disabled_cache_breakpoints_are_kept_as_an_empty_tuple(tmp_path: Path) -> None:
    write(
        tmp_path / ".braid" / CONFIG_FILE_NAME,
        {
            "providers": {
                "claude": {
                    "base_url": "https://api.anthropic.com",
                    "api": "anthropic-messages",
                    "cache_breakpoints": [],
                }
            },
            "models": {
                "claude/claude-sonnet-4-6": {
                    "context_window": 200000,
                    "max_tokens": 8192,
                }
            },
        },
    )

    assert provider_of(load(tmp_path), "claude").cache_breakpoints == ()


def test_unknown_cache_anchor_is_rejected(tmp_path: Path) -> None:
    write(
        tmp_path / ".braid" / CONFIG_FILE_NAME,
        {
            "providers": {
                "claude": {
                    "base_url": "https://api.anthropic.com",
                    "api": "anthropic-messages",
                    "cache_breakpoints": ["history"],
                }
            },
            "models": {
                "claude/claude-sonnet-4-6": {
                    "context_window": 200000,
                    "max_tokens": 8192,
                }
            },
        },
    )

    with pytest.raises(ConfigError, match="cache_breakpoints"):
        load(tmp_path)


def test_unknown_api_is_rejected(tmp_path: Path) -> None:
    write(
        tmp_path / ".braid" / CONFIG_FILE_NAME,
        {
            "providers": {
                "custom": {
                    "base_url": "https://example.test/v1",
                    "api": "gemini-generate",
                }
            },
            "models": {"custom/one": {"context_window": 8000, "max_tokens": 1000}},
        },
    )

    with pytest.raises(ConfigError, match="api"):
        load(tmp_path)


def test_anthropic_provider_cannot_discover_models(tmp_path: Path) -> None:
    """发现那条路只认 OpenAI 的模型清单；写错了要在配置期报出来。"""
    write(
        tmp_path / ".braid" / CONFIG_FILE_NAME,
        {
            "providers": {
                "claude": {
                    "base_url": "https://api.anthropic.com",
                    "api": "anthropic-messages",
                    "discover": True,
                }
            },
            "models": {
                "claude/claude-sonnet-4-6": {
                    "context_window": 200000,
                    "max_tokens": 8192,
                }
            },
        },
    )

    with pytest.raises(ConfigError, match="discover"):
        load(tmp_path)


def test_provider_without_base_url_is_rejected(tmp_path: Path) -> None:
    write(
        tmp_path / ".braid" / CONFIG_FILE_NAME,
        {
            "providers": {"mystery": {}},
            "models": {"mystery/x": {"context_window": 8000, "max_tokens": 1000}},
        },
    )

    with pytest.raises(ConfigError, match=r"providers\.mystery\.base_url: 必填"):
        load(tmp_path)


def test_provider_without_models_is_rejected(tmp_path: Path) -> None:
    write(
        tmp_path / ".braid" / CONFIG_FILE_NAME,
        {"providers": {"mystery": {"base_url": "https://example.com/v1"}}},
    )

    with pytest.raises(ConfigError, match=r"providers\.mystery: 至少要声明一个模型"):
        load(tmp_path)


def test_default_model_must_exist(tmp_path: Path) -> None:
    write(
        tmp_path / ".braid" / CONFIG_FILE_NAME,
        {"default_model": "deepseek/deepseek-chta"},
    )

    with pytest.raises(ConfigError, match="不在模型目录里"):
        load(tmp_path)


def test_default_model_must_be_provider_qualified(tmp_path: Path) -> None:
    write(
        tmp_path / ".braid" / CONFIG_FILE_NAME,
        {"default_model": "deepseek-chat"},
    )

    with pytest.raises(ConfigError, match="要写成 provider/id"):
        load(tmp_path)


def test_unknown_top_level_section_is_rejected(tmp_path: Path) -> None:
    write(
        tmp_path / ".braid" / CONFIG_FILE_NAME,
        {"unknown_section": {"id": "deepseek-flash"}},
    )

    with pytest.raises(ConfigError, match="未知的配置项 unknown_section"):
        load(tmp_path)


def test_missing_explicit_config_file_is_rejected(tmp_path: Path) -> None:
    missing = tmp_path / "nope.json"

    with pytest.raises(ConfigError, match=f"{missing}: 配置文件不存在"):
        load_config(
            agent_dir=tmp_path / "agent",
            cwd=str(tmp_path),
            extra_files=(missing,),
            env={},
        )


def test_create_models_registers_every_provider(tmp_path: Path) -> None:
    write(
        tmp_path / ".braid" / CONFIG_FILE_NAME,
        {
            "providers": {
                "local": {
                    "base_url": "http://127.0.0.1:8000/v1",
                    "max_tokens_field": "max_completion_tokens",
                }
            },
            "models": {"local/local-model": {"context_window": 8000, "max_tokens": 1000}},
        },
    )
    config = load(tmp_path)

    models = create_models(config, clock=FakeClock(now=1_760_000_000_000, monotonic=0))

    assert [model.id for model in models.list_models()] == [
        "deepseek-flash",
        "deepseek-v4-pro",
        "gpt-6.1-sol",
        "gpt-6.1-terra",
        "gpt-6-astra",
        "gpt-6-sol",
        "gpt-6-luna",
        "local-model",
    ]
    local = models.get_provider("local")
    assert local is not None
    # 免密端点：env_key 缺省时声明空清单，凭证解析不会要求环境变量。
    assert local.env_keys == ()
    # max_tokens_field 落在 Provider 的请求配置上（它决定请求体里那个字段叫什么）。
    assert isinstance(local, OpenAICompatProvider)
    assert local.config.max_tokens_field == "max_completion_tokens"
    deepseek = models.get_provider("deepseek")
    assert deepseek is not None
    assert deepseek.env_keys == ("DEEPSEEK_API_KEY",)
