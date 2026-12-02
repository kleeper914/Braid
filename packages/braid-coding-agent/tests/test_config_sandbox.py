"""配置里的 ``sandbox``：取值、覆盖顺序、数组整体替换与严格校验。

与权限规则表不同，沙箱的数组字段（``allow_domains`` 等）是**整体替换**：用户想"删掉
一条域名"时，拼接语义会让他删不掉。逐字段覆盖的只有标量。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from braid_coding_agent.config import ConfigError, load_config
from braid_coding_agent.sandbox.policy import SandboxSettings


def write(path: Path, document: dict[str, object]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


def load(tmp_path: Path, *extra: Path) -> SandboxSettings:
    return load_config(
        agent_dir=tmp_path / "agent", cwd=str(tmp_path), extra_files=extra, env={}
    ).sandbox


def test_defaults_do_nothing(tmp_path: Path) -> None:
    settings = load(tmp_path)
    # 默认不干预：沙箱要求系统提供可用的后端，而"起不来"不该是默认体验。
    assert settings.mode == "off"
    assert settings.network == "proxy"
    assert settings.backend == "auto"
    assert settings.read == "all"
    assert settings.allow_domains == ()
    assert settings.writable_paths == ()
    assert settings.executable is None


def test_sandbox_table_is_parsed(tmp_path: Path) -> None:
    extra = write(
        tmp_path / "sandbox.json",
        {
            "sandbox": {
                "mode": "workspace-write",
                "network": "deny",
                "read": "workspace",
                "allow_domains": ["api.deepseek.com", "*.example.com"],
                "deny_domains": ["secret.example.com"],
                "writable_paths": ["/tmp/build"],
                "readable_paths": ["/tmp/shared"],
                "executable": "/opt/homebrew/bin/bwrap",
            }
        },
    )
    settings = load(tmp_path, extra)
    assert settings.mode == "workspace-write"
    assert settings.network == "deny"
    assert settings.read == "workspace"
    assert settings.allow_domains == ("api.deepseek.com", "*.example.com")
    assert settings.deny_domains == ("secret.example.com",)
    assert settings.writable_paths == ("/tmp/build",)
    assert settings.readable_paths == ("/tmp/shared",)
    assert settings.executable == "/opt/homebrew/bin/bwrap"


def test_project_file_overrides_global_scalars(tmp_path: Path) -> None:
    write(
        tmp_path / "agent" / "settings.json",
        {"sandbox": {"mode": "read-only", "network": "deny"}},
    )
    write(
        tmp_path / ".braid" / "settings.json",
        {"sandbox": {"mode": "workspace-write"}},
    )
    settings = load(tmp_path)
    assert settings.mode == "workspace-write"
    # 项目文件没写的字段沿用全局值。
    assert settings.network == "deny"


def test_arrays_replace_instead_of_appending(tmp_path: Path) -> None:
    write(
        tmp_path / "agent" / "settings.json",
        {"sandbox": {"allow_domains": ["a.example", "b.example"]}},
    )
    write(
        tmp_path / ".braid" / "settings.json",
        {"sandbox": {"allow_domains": ["c.example"]}},
    )
    assert load(tmp_path).allow_domains == ("c.example",)


@pytest.mark.parametrize(
    ("document", "fragment"),
    [
        ({"sandbox": {"mode": "bogus"}}, "sandbox.mode"),
        ({"sandbox": {"network": "sometimes"}}, "sandbox.network"),
        ({"sandbox": {"read": "world"}}, "sandbox.read"),
        ({"sandbox": {"backend": "landlock"}}, "sandbox.backend"),
        ({"sandbox": {"allow_domains": "api.example"}}, "sandbox.allow_domains"),
        ({"sandbox": {"allow_domains": [1]}}, "sandbox.allow_domains[0]"),
        ({"sandbox": {"executable": ""}}, "sandbox.executable"),
        ({"sandbox": {"mode": "workspace-write", "unknown": 1}}, "未知字段"),
    ],
)
def test_invalid_values_fail_with_the_key_name(
    tmp_path: Path, document: dict[str, object], fragment: str
) -> None:
    extra = write(tmp_path / "bad.json", document)
    with pytest.raises(ConfigError) as excinfo:
        load(tmp_path, extra)
    assert fragment in str(excinfo.value)


def test_network_only_without_a_network_policy_is_rejected(tmp_path: Path) -> None:
    extra = write(
        tmp_path / "bad.json",
        {"sandbox": {"mode": "network-only", "network": "allow"}},
    )
    with pytest.raises(ConfigError) as excinfo:
        load(tmp_path, extra)
    # 那个组合等于"打开沙箱但什么都不做"，写错的人需要看到为什么。
    assert "network-only" in str(excinfo.value)
