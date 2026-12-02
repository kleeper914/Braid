"""配置里的 ``instructions`` 数组：取值、层次覆盖与字段校验。

数组与 ``providers`` 的逐字段覆盖不同：一份文件写了 ``instructions`` 就整体
替换上一层的值。规则清单是"这次会话读哪几份"，把两层清单拼在一起会让删除一条
规则变得不可能。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from braid_coding_agent.config import ConfigError, load_config


def write(path: Path, document: dict[str, object]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


def load(tmp_path: Path) -> tuple[str, ...]:
    return load_config(agent_dir=tmp_path / "agent", cwd=str(tmp_path), env={}).instructions


def test_project_config_supplies_the_array(tmp_path: Path) -> None:
    write(
        tmp_path / ".braid" / "settings.json",
        {
            "instructions": [
                "CONTRIBUTING.md",
                "docs/guidelines.md",
                "packages/*/AGENTS.md",
            ]
        },
    )

    assert load(tmp_path) == (
        "CONTRIBUTING.md",
        "docs/guidelines.md",
        "packages/*/AGENTS.md",
    )


def test_later_file_replaces_the_earlier_array(tmp_path: Path) -> None:
    write(tmp_path / "agent" / "settings.json", {"instructions": ["global.md"]})
    write(tmp_path / ".braid" / "settings.json", {"instructions": ["project.md"]})

    assert load(tmp_path) == ("project.md",)


def test_extra_config_file_replaces_the_project_array(tmp_path: Path) -> None:
    write(tmp_path / ".braid" / "settings.json", {"instructions": ["project.md"]})
    extra = write(tmp_path / "extra.json", {"instructions": ["extra.md"]})

    config = load_config(
        agent_dir=tmp_path / "agent",
        cwd=str(tmp_path),
        extra_files=(extra,),
        env={},
    )

    assert config.instructions == ("extra.md",)


def test_empty_array_clears_the_previous_layer(tmp_path: Path) -> None:
    write(tmp_path / "agent" / "settings.json", {"instructions": ["global.md"]})
    write(tmp_path / ".braid" / "settings.json", {"instructions": []})

    assert load(tmp_path) == ()


def test_default_is_an_empty_tuple(tmp_path: Path) -> None:
    assert load(tmp_path) == ()


@pytest.mark.parametrize(
    "value",
    [
        "CONTRIBUTING.md",
        [1],
        [""],
        ["  "],
    ],
)
def test_malformed_arrays_are_rejected_with_the_file_and_key(tmp_path: Path, value: object) -> None:
    target = write(tmp_path / ".braid" / "settings.json", {"instructions": value})

    with pytest.raises(ConfigError) as caught:
        load_config(agent_dir=tmp_path / "agent", cwd=str(tmp_path), env={})

    assert "instructions" in str(caught.value)
    assert str(target) in str(caught.value)
