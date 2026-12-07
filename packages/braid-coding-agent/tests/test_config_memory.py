"""配置里的 ``memory``：默认值、嵌套覆盖与严格校验。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from braid_coding_agent.config import ConfigError, load_config
from braid_coding_agent.settings import MemorySettings
from braid_durable import AutomationPolicy, DurableMemoryConfig


def write(path: Path, document: dict[str, object]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


def load(tmp_path: Path, *extra: Path) -> MemorySettings:
    return load_config(
        agent_dir=tmp_path / "agent", cwd=str(tmp_path), extra_files=extra, env={}
    ).memory


def test_defaults_work_without_external_services(tmp_path: Path) -> None:
    settings = load(tmp_path)

    assert settings.enabled is True
    assert settings.retrieval.mode == "hybrid"
    assert settings.retrieval.embedding.provider == "local-hash"
    assert settings.retrieval.context_token_budget == 1_500
    assert settings.decay.enabled is True
    assert settings.lifecycle.archive_after_days == 180


def test_nested_memory_table_is_parsed(tmp_path: Path) -> None:
    extra = write(
        tmp_path / "memory.json",
        {
            "memory": {
                "max_injected_chars": 2_000,
                "baseline_limit": 3,
                "retrieval_limit": 5,
                "baseline_importance": 0.6,
                "retrieval": {
                    "mode": "fulltext",
                    "top_k": 5,
                    "candidate_k": 20,
                    "rerank_enabled": True,
                    "context_token_budget": 900,
                    "embedding": {"enabled": False, "dimension": 64},
                    "hybrid": {"rrf_k": 30, "keyword_weight": 0.5},
                },
                "decay": {
                    "half_life_days": 30,
                    "floor": 0.1,
                    "category_half_life_days": {"preference": 365},
                },
                "lifecycle": {
                    "default_valid_days": 30,
                    "archive_after_days": 90,
                    "archive_importance_threshold": 0.3,
                },
                "automation": {
                    "enabled": True,
                    "event_triggers": ["manual", "scheduler"],
                    "allowed_scopes": ["project"],
                    "allowed_kinds": ["fact", "decision"],
                    "auto_apply": True,
                    "auto_apply_scopes": ["project"],
                    "auto_apply_kinds": ["fact"],
                    "auto_apply_operations": ["add"],
                    "require_approval": ["user_scope", "preference"],
                    "curator_auto_archive": True,
                    "curator_max_findings": 50,
                    "curator_min_interval_seconds": 600,
                },
            }
        },
    )
    settings = load(tmp_path, extra)

    assert settings.max_injected_chars == 2_000
    assert settings.retrieval.mode == "fulltext"
    assert settings.retrieval.rerank_enabled is True
    assert settings.retrieval.embedding.enabled is False
    assert settings.retrieval.embedding.dimension == 64
    assert settings.retrieval.hybrid.rrf_k == 30
    assert settings.decay.category_half_life_days == (("preference", 365.0),)
    assert settings.lifecycle.default_valid_days == 30
    assert settings.automation.enabled is True
    assert settings.automation.event_triggers == ("manual", "scheduler")
    assert settings.automation.allowed_kinds == ("fact", "decision")
    assert settings.automation.auto_apply is True
    assert settings.automation.require_approval == ("user_scope", "preference")
    assert settings.automation.curator_max_findings == 50
    assert settings.automation.curator_min_interval_seconds == 600

    config = settings.to_durable_config()
    assert isinstance(config, DurableMemoryConfig)
    assert config.retrieval.mode == "fulltext"
    assert config.decay.category_half_life_days == (("preference", 365.0),)

    policy = settings.automation.to_policy()
    assert isinstance(policy, AutomationPolicy)
    assert policy.allowed_kinds == ("fact", "decision")
    assert policy.auto_apply is True
    assert policy.curator_max_findings == 50


@pytest.mark.parametrize(
    "document",
    [
        {"memory": {"retrieval": {"mode": "fuzzy"}}},
        {"memory": {"retrieval": {"top_k": 0}}},
        {"memory": {"retrieval": {"top_k": 10, "candidate_k": 5}}},
        {"memory": {"decay": {"category_half_life_days": {"unknown": 10}}}},
        {"memory": {"unknown": True}},
        {"memory": {"enabled": "yes"}},
        {"memory": {"automation": {"event_triggers": ["unknown"]}}},
        {"memory": {"automation": {"allowed_kinds": ["unknown"]}}},
        {"memory": {"automation": {"auto_apply": True}}},
    ],
)
def test_invalid_memory_settings_are_rejected(tmp_path: Path, document: dict[str, object]) -> None:
    extra = write(tmp_path / "bad.json", document)

    with pytest.raises(ConfigError):
        load(tmp_path, extra)
