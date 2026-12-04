"""配置层级：内置默认值、全局、项目、``--config``、环境变量的覆盖顺序。

断言的是"最后一个写入者赢"这条规则在每一层上的具体表现，以及每一层出错时消息指向
哪里。字段级校验（必填、类型、未知字段）在 ``test_model_config.py``；进程边界上的
同一条规则在 ``tests/cli/test_config_layers.py``。
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from braid_coding_agent.compaction.prepare import CompactionSettings
from braid_coding_agent.compaction.tool_results import ToolResultCleanupSettings
from braid_coding_agent.config import (
    CONFIG_FILE_NAME,
    AgentConfig,
    ConfigError,
    RetrySettings,
    is_local_endpoint,
    load_config,
)


def write(path: Path, document: dict[str, object]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


def load(
    tmp_path: Path,
    *,
    extra_files: tuple[Path, ...] = (),
    env: dict[str, str] | None = None,
) -> AgentConfig:
    return load_config(
        agent_dir=tmp_path / "agent",
        cwd=str(tmp_path),
        extra_files=extra_files,
        env={} if env is None else env,
    )


def test_four_file_layers_apply_in_order(tmp_path: Path) -> None:
    global_file = write(
        tmp_path / "agent" / CONFIG_FILE_NAME, {"default_model": "openai/gpt-6.1-sol"}
    )
    project_file = write(
        tmp_path / ".braid" / CONFIG_FILE_NAME,
        {"default_model": "deepseek/deepseek-flash"},
    )
    first_extra = write(tmp_path / "first.json", {"default_model": "openai/gpt-6-sol"})
    second_extra = write(tmp_path / "second.json", {"default_model": "deepseek/deepseek-v4-pro"})

    config = load(tmp_path, extra_files=(first_extra, second_extra))

    assert config.default_model == "deepseek/deepseek-v4-pro"
    assert config.default_model_source == str(second_extra)
    # 读过的文件按顺序记下来，`/models` 与 `braid models` 直接展示这条链。
    assert config.sources == (
        str(global_file),
        str(project_file),
        str(first_extra),
        str(second_extra),
    )


def test_extra_file_patches_a_single_model_field(tmp_path: Path) -> None:
    write(
        tmp_path / ".braid" / CONFIG_FILE_NAME,
        {"models": {"deepseek/deepseek-flash": {"context_window": 64000}}},
    )
    extra = write(
        tmp_path / "tweak.json",
        {"models": {"deepseek/deepseek-flash": {"max_tokens": 4096}}},
    )

    model = load(tmp_path, extra_files=(extra,)).find("deepseek", "deepseek-flash")

    assert model is not None
    # 两个数字来自两份文件，其余字段仍是内置条目。
    assert model.context_window == 64_000
    assert model.max_tokens == 4096
    assert model.name == "DeepSeek V4.1 Flash"


def test_env_overrides_the_highest_file_layer(tmp_path: Path) -> None:
    extra = write(
        tmp_path / "extra.json",
        {
            "default_model": "deepseek/deepseek-flash",
            "default_thinking": "low",
        },
    )

    config = load(
        tmp_path,
        extra_files=(extra,),
        env={"BRAID_MODEL": "openai/gpt-6-luna", "BRAID_THINKING": "high"},
    )

    assert config.default_model == "openai/gpt-6-luna"
    assert config.default_thinking == "high"
    assert config.default_model_source == "环境变量 BRAID_MODEL"
    assert config.env_overrides == ("BRAID_MODEL", "BRAID_THINKING")


def test_effort_level_is_read_from_settings(tmp_path: Path) -> None:
    path = write(
        tmp_path / ".braid" / CONFIG_FILE_NAME,
        {"effortLevel": "high"},
    )

    config = load(tmp_path)

    assert config.effort == "high"
    assert config.effort_source == str(path)


def test_effort_level_wins_over_the_legacy_default_thinking(tmp_path: Path) -> None:
    write(
        tmp_path / ".braid" / CONFIG_FILE_NAME,
        {"default_thinking": "low", "effortLevel": "high"},
    )

    config = load(tmp_path)

    assert config.default_thinking == "low"
    assert config.effort == "high"


def test_model_effort_is_read_into_the_config_without_overwriting_the_model_default(
    tmp_path: Path,
) -> None:
    path = write(
        tmp_path / ".braid" / CONFIG_FILE_NAME,
        {"models": {"deepseek/deepseek-flash": {"effort": "max"}}},
    )

    config = load(tmp_path)
    model = config.find("deepseek", "deepseek-flash")

    assert model is not None
    assert model.default_effort == "high"
    assert config.model_efforts == {"deepseek/deepseek-flash": "max"}
    assert config.model_effort_source("deepseek/deepseek-flash") == str(path)


def test_model_effort_auto_keeps_the_builtin_default(tmp_path: Path) -> None:
    write(
        tmp_path / ".braid" / CONFIG_FILE_NAME,
        {"models": {"deepseek/deepseek-flash": {"effort": "auto"}}},
    )

    config = load(tmp_path)
    model = config.find("deepseek", "deepseek-flash")

    assert model is not None
    assert model.default_effort == "high"
    assert config.model_efforts == {"deepseek/deepseek-flash": "auto"}


def test_configured_effort_prefers_the_model_entry(tmp_path: Path) -> None:
    write(
        tmp_path / ".braid" / CONFIG_FILE_NAME,
        {
            "effortLevel": "high",
            "models": {"deepseek/deepseek-flash": {"effort": "low"}},
        },
    )

    config = load(tmp_path)

    assert config.configured_effort("deepseek/deepseek-flash") == "low"


def test_configured_effort_skips_auto_values(tmp_path: Path) -> None:
    write(
        tmp_path / ".braid" / CONFIG_FILE_NAME,
        {
            "effortLevel": "high",
            "models": {"deepseek/deepseek-flash": {"effort": "auto"}},
        },
    )

    config = load(tmp_path)

    assert config.configured_effort("deepseek/deepseek-flash") == "high"


def test_env_effort_overrides_the_file_effort_level(tmp_path: Path) -> None:
    write(tmp_path / ".braid" / CONFIG_FILE_NAME, {"effortLevel": "high"})

    config = load(tmp_path, env={"BRAID_THINKING": "low"})

    assert config.env_effort == "low"
    assert config.configured_effort("deepseek/deepseek-flash") == "low"


def test_env_auto_keeps_reading_the_file_effort_level(tmp_path: Path) -> None:
    write(tmp_path / ".braid" / CONFIG_FILE_NAME, {"effortLevel": "high"})

    config = load(tmp_path, env={"BRAID_THINKING": "auto"})

    assert config.env_effort == "auto"
    assert config.configured_effort("deepseek/deepseek-flash") == "high"


def test_effort_level_must_be_a_known_value(tmp_path: Path) -> None:
    write(tmp_path / ".braid" / CONFIG_FILE_NAME, {"effortLevel": "extreme"})

    with pytest.raises(ConfigError, match="只支持"):
        load(tmp_path)


def test_non_reasoning_model_rejects_a_concrete_effort(tmp_path: Path) -> None:
    write(
        tmp_path / ".braid" / CONFIG_FILE_NAME,
        {
            "providers": {"local": {"base_url": "http://127.0.0.1:8000/v1"}},
            "models": {
                "local/plain": {
                    "context_window": 32768,
                    "max_tokens": 4096,
                    "reasoning": False,
                    "effort": "high",
                }
            },
        },
    )

    with pytest.raises(ConfigError, match="只能使用 auto 或 off"):
        load(tmp_path)


@pytest.mark.parametrize("effort", ["auto", "off"])
def test_non_reasoning_model_accepts_auto_or_off(tmp_path: Path, effort: str) -> None:
    write(
        tmp_path / ".braid" / CONFIG_FILE_NAME,
        {
            "providers": {"local": {"base_url": "http://127.0.0.1:8000/v1"}},
            "models": {
                "local/plain": {
                    "context_window": 32768,
                    "max_tokens": 4096,
                    "reasoning": False,
                    "effort": effort,
                }
            },
        },
    )

    config = load(tmp_path)

    assert config.configured_effort("local/plain") in (None, "off")


def test_blank_env_var_means_no_override(tmp_path: Path) -> None:
    write(
        tmp_path / ".braid" / CONFIG_FILE_NAME,
        {"default_model": "deepseek/deepseek-flash"},
    )

    config = load(tmp_path, env={"BRAID_MODEL": "  "})

    assert config.default_model == "deepseek/deepseek-flash"
    assert config.env_overrides == ()


def test_env_model_must_exist_in_the_catalog(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="不在模型目录里"):
        load(tmp_path, env={"BRAID_MODEL": "deepseek/nope"})


def test_env_model_must_be_provider_qualified(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="要写成 provider/id"):
        load(tmp_path, env={"BRAID_MODEL": "deepseek-flash"})


def test_env_thinking_must_be_a_known_level(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match=re.escape("环境变量 BRAID_THINKING: 只支持")):
        load(tmp_path, env={"BRAID_THINKING": "extreme"})


#: 环境变量名 → ``RetrySettings`` 的字段名。
_FIELD_OF = {
    "BRAID_RETRY_ENABLED": "enabled",
    "BRAID_RETRY_MAX_RETRIES": "max_retries",
    "BRAID_RETRY_BASE_DELAY_MS": "base_delay_ms",
    "BRAID_RETRY_MAX_AGENT_DELAY_MS": "max_agent_delay_ms",
}


@pytest.mark.parametrize(
    ("name", "value", "expected"),
    [
        ("BRAID_RETRY_ENABLED", "false", False),
        ("BRAID_RETRY_MAX_RETRIES", "0", 0),
        ("BRAID_RETRY_BASE_DELAY_MS", "7", 7),
        ("BRAID_RETRY_MAX_AGENT_DELAY_MS", "9000", 9000),
    ],
)
def test_retry_env_vars_override_the_files(
    tmp_path: Path, name: str, value: str, expected: object
) -> None:
    write(
        tmp_path / ".braid" / CONFIG_FILE_NAME,
        {
            "retry": {
                "enabled": True,
                "max_retries": 5,
                "base_delay_ms": 2000,
                "max_agent_delay_ms": 60000,
            }
        },
    )

    config = load(tmp_path, env={name: value})

    assert getattr(config.retry, _FIELD_OF[name]) == expected


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("BRAID_RETRY_ENABLED", "maybe"),
        ("BRAID_RETRY_MAX_RETRIES", "three"),
        ("BRAID_RETRY_MAX_RETRIES", "-1"),
        ("BRAID_RETRY_MAX_AGENT_DELAY_MS", "0"),
    ],
)
def test_bad_retry_env_values_name_the_variable(tmp_path: Path, name: str, value: str) -> None:
    with pytest.raises(ConfigError, match=f"环境变量 {name}"):
        load(tmp_path, env={name: value})


def test_compaction_defaults_match_the_builtin_settings(tmp_path: Path) -> None:
    config = load(tmp_path)

    assert config.compaction == CompactionSettings()
    assert config.compaction.enabled is True
    assert config.compaction.reserve_tokens == 16_384
    assert config.compaction.keep_recent_tokens == 20_000


def test_compaction_section_overrides_every_field(tmp_path: Path) -> None:
    write(
        tmp_path / ".braid" / CONFIG_FILE_NAME,
        {
            "compaction": {
                "enabled": False,
                "reserve_tokens": 1000,
                "keep_recent_tokens": 2000,
            }
        },
    )

    config = load(tmp_path)

    assert config.compaction == CompactionSettings(
        enabled=False, reserve_tokens=1000, keep_recent_tokens=2000
    )


def test_compaction_env_vars_are_applied(tmp_path: Path) -> None:
    config = load(
        tmp_path,
        env={
            "BRAID_COMPACTION_ENABLED": "no",
            "BRAID_COMPACTION_RESERVE_TOKENS": "512",
            "BRAID_COMPACTION_KEEP_RECENT_TOKENS": "1024",
        },
    )

    assert config.compaction == CompactionSettings(
        enabled=False, reserve_tokens=512, keep_recent_tokens=1024
    )
    assert config.env_overrides == (
        "BRAID_COMPACTION_ENABLED",
        "BRAID_COMPACTION_RESERVE_TOKENS",
        "BRAID_COMPACTION_KEEP_RECENT_TOKENS",
    )


def test_unknown_compaction_field_names_the_file(tmp_path: Path) -> None:
    path = write(
        tmp_path / ".braid" / CONFIG_FILE_NAME,
        {"compaction": {"threshold": 1000}},
    )

    with pytest.raises(ConfigError, match=re.escape(f"{path}: compaction 里的未知字段 threshold")):
        load(tmp_path)


def test_tool_result_cleanup_defaults_follow_the_builtin_settings(tmp_path: Path) -> None:
    config = load(tmp_path)

    assert config.compaction.tool_results == ToolResultCleanupSettings()
    assert config.compaction.tool_results.enabled is True
    assert config.compaction.tool_results.keep_recent == 8
    assert config.compaction.tool_results.min_chars == 1_000
    assert config.compaction.tool_results.trigger_ratio == 0.6


def test_tool_result_cleanup_section_overrides_every_field(tmp_path: Path) -> None:
    write(
        tmp_path / ".braid" / CONFIG_FILE_NAME,
        {
            "compaction": {
                "tool_results": {
                    "enabled": False,
                    "keep_recent": 2,
                    "min_chars": 0,
                    "trigger_ratio": 0.25,
                }
            }
        },
    )

    config = load(tmp_path)

    assert config.compaction.tool_results == ToolResultCleanupSettings(
        enabled=False, keep_recent=2, min_chars=0, trigger_ratio=0.25
    )
    # 上层压缩设置保持默认：子表只改自己的字段。
    assert config.compaction.enabled is True
    assert config.compaction.reserve_tokens == 16_384


@pytest.mark.parametrize("value", [0, 1.5, -0.2, "0.5", True])
def test_tool_result_cleanup_rejects_a_bad_ratio(tmp_path: Path, value: object) -> None:
    path = write(
        tmp_path / ".braid" / CONFIG_FILE_NAME,
        {"compaction": {"tool_results": {"trigger_ratio": value}}},
    )

    with pytest.raises(
        ConfigError, match=re.escape(f"{path}: compaction.tool_results.trigger_ratio")
    ):
        load(tmp_path)


@pytest.mark.parametrize("field_name", ["keep_recent", "min_chars"])
def test_tool_result_cleanup_rejects_a_negative_count(tmp_path: Path, field_name: str) -> None:
    path = write(
        tmp_path / ".braid" / CONFIG_FILE_NAME,
        {"compaction": {"tool_results": {field_name: -1}}},
    )

    with pytest.raises(
        ConfigError, match=re.escape(f"{path}: compaction.tool_results.{field_name}")
    ):
        load(tmp_path)


def test_unknown_field_in_the_tool_result_cleanup_section_names_the_file(tmp_path: Path) -> None:
    path = write(
        tmp_path / ".braid" / CONFIG_FILE_NAME,
        {"compaction": {"tool_results": {"threshold": 3}}},
    )

    with pytest.raises(
        ConfigError,
        match=re.escape(f"{path}: compaction.tool_results: 未知字段 threshold"),
    ):
        load(tmp_path)


def test_tool_result_cleanup_must_be_a_table(tmp_path: Path) -> None:
    path = write(
        tmp_path / ".braid" / CONFIG_FILE_NAME,
        {"compaction": {"tool_results": 1}},
    )

    with pytest.raises(
        ConfigError, match=re.escape(f"{path}: compaction.tool_results: 必须是 JSON 对象")
    ):
        load(tmp_path)


def test_retry_and_compaction_survive_an_extra_file_without_them(tmp_path: Path) -> None:
    write(
        tmp_path / ".braid" / CONFIG_FILE_NAME,
        {
            "retry": {"max_retries": 1},
            "compaction": {"reserve_tokens": 512},
        },
    )
    extra = write(tmp_path / "extra.json", {"default_model": "deepseek/deepseek-flash"})

    config = load(tmp_path, extra_files=(extra,))

    assert config.retry == RetrySettings(max_retries=1)
    assert config.compaction.reserve_tokens == 512


def test_static_api_key_is_allowed_for_a_local_endpoint(tmp_path: Path) -> None:
    write(
        tmp_path / ".braid" / CONFIG_FILE_NAME,
        {
            "providers": {
                "local": {
                    "base_url": "http://127.0.0.1:8000/v1",
                    "api_key": "local-placeholder",
                }
            },
            "models": {"local/coder": {"context_window": 8000, "max_tokens": 1000}},
        },
    )

    entry = load(tmp_path).provider("local")

    assert entry is not None
    assert entry.api_key == "local-placeholder"


@pytest.mark.parametrize(
    "base_url",
    ["https://api.example.com/v1", "https://api.deepseek.com/v1", "http://10.0.0.5:8000/v1"],
)
def test_static_api_key_is_rejected_for_a_remote_endpoint(tmp_path: Path, base_url: str) -> None:
    write(
        tmp_path / ".braid" / CONFIG_FILE_NAME,
        {
            "providers": {"remote": {"base_url": base_url, "api_key": "sk-real-key"}},
            "models": {"remote/coder": {"context_window": 8000, "max_tokens": 1000}},
        },
    )

    with pytest.raises(ConfigError, match="静态密钥只允许用于本机端点"):
        load(tmp_path)


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("http://127.0.0.1:8000/v1", True),
        ("http://localhost:11434/v1", True),
        ("http://[::1]:8000/v1", True),
        ("https://api.deepseek.com/v1", False),
        ("not-a-url", False),
    ],
)
def test_is_local_endpoint(url: str, expected: bool) -> None:
    assert is_local_endpoint(url) is expected
