"""``settings.json`` 的路径、版本检查、模板与旧目录搬迁。

全局配置位于 ``~/.braid/settings.json``，项目配置位于 ``<cwd>/.braid/settings.json``。
两份文件使用同一套 JSON 结构，项目文件覆盖全局文件里的同名字段。``config_version``
记录文件格式版本，当前只接受版本 1；缺失时按当前版本处理。

早期版本的全局目录是 ``~/.braid/agent/``，后来去掉这一层。``plan_legacy_moves``
把旧目录里的条目逐个搬到 ``~/.braid/``，目标已存在的条目记为冲突：两份不同的
``settings.json`` 都可能包含用户手写的内容，覆盖任何一份都会丢东西。
"""

from __future__ import annotations

import json
import shutil
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from braid_ai.types import JsonValue

#: 全局配置文件（相对全局目录）与项目配置目录（相对工作目录）。
CONFIG_FILE_NAME = "settings.json"
PROJECT_CONFIG_DIR = ".braid"

#: 当前程序能读写的配置版本。
CURRENT_CONFIG_VERSION = 1

#: 旧版全局目录里多出来的那一层，迁移时把它下面的条目搬上来。
LEGACY_AGENT_SUBDIR = "agent"


class ConfigFileError(ValueError):
    """配置文件版本不可读。消息带文件路径。"""


@dataclass(slots=True, frozen=True)
class LegacyMove:
    """一条"旧位置 → 新位置"的搬迁。"""

    source: Path
    target: Path


def _read_json(path: Path) -> JsonValue:
    try:
        text = path.read_bytes().decode("utf-8-sig")
    except OSError as exc:
        raise ConfigFileError(f"{path}: 无法读取配置文件：{exc}") from exc
    except UnicodeDecodeError as exc:
        raise ConfigFileError(f"{path}: 配置文件不是 UTF-8：{exc}") from exc
    try:
        return cast("JsonValue", json.loads(text))
    except ValueError as exc:
        raise ConfigFileError(f"{path}: 不是合法的 JSON：{exc}") from exc


def document_version(document: Mapping[str, object], *, where: str) -> int:
    """读一份已解析配置的版本号。缺失时返回当前版本。"""
    value = document.get("config_version")
    if value is None:
        return CURRENT_CONFIG_VERSION
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ConfigFileError(f"{where}: config_version 必须是正整数，收到 {value!r}")
    if value > CURRENT_CONFIG_VERSION:
        raise ConfigFileError(
            f"{where}: 配置版本 {value} 高于本程序支持的 {CURRENT_CONFIG_VERSION}"
            "（它由更新的 braid 写入）；先升级 braid 再读这份配置"
        )
    return value


def file_version(path: Path) -> int | None:
    """磁盘上一份配置的版本号；文件不存在返回 ``None``。"""
    if not path.is_file():
        return None
    parsed = _read_json(path)
    if not isinstance(parsed, dict):
        raise ConfigFileError(f"{path}: 顶层必须是 JSON 对象")
    return document_version(parsed, where=str(path))


# ------------------------------------------------------------------ 旧目录


def plan_legacy_moves(agent_dir: Path) -> tuple[tuple[LegacyMove, ...], tuple[str, ...]]:
    """列出 ``~/.braid/agent/`` 的搬迁计划与冲突。

    返回 ``(可搬迁的条目, 冲突说明)``。冲突指目标位置已经有同名条目；调用方应当
    在有任何冲突时整体停下，不做部分搬迁。
    """
    legacy = agent_dir / LEGACY_AGENT_SUBDIR
    if not legacy.is_dir():
        return (), ()
    moves: list[LegacyMove] = []
    conflicts: list[str] = []
    for entry in sorted(legacy.iterdir()):
        target = agent_dir / entry.name
        if target.exists():
            conflicts.append(f"{target} 已存在（旧位置 {entry}）")
        else:
            moves.append(LegacyMove(source=entry, target=target))
    return tuple(moves), tuple(conflicts)


def apply_legacy_moves(moves: Iterable[LegacyMove]) -> tuple[Path, ...]:
    """执行搬迁，返回实际搬动的目标路径。

    搬完不删旧目录：迁移只做"把东西放到新位置"，删目录留给用户。空目录不占空间，
    自动删掉一个用户可能还想留着查看的目录，属于不可逆的动作。
    """
    moved: list[Path] = []
    for move in moves:
        shutil.move(str(move.source), str(move.target))
        moved.append(move.target)
    return tuple(moved)


def legacy_dir_has_entries(agent_dir: Path) -> bool:
    """旧布局目录是否还有没搬走的条目。空目录不算。"""
    legacy = agent_dir / LEGACY_AGENT_SUBDIR
    return legacy.is_dir() and any(legacy.iterdir())


# ------------------------------------------------------------------ 模板

#: ``braid setup`` 与 ``braid config init`` 写出的内容。
CONFIG_TEMPLATE = """\
{
  "config_version": 1,
  "effortLevel": "auto",
  "retry": {
    "enabled": true,
    "max_retries": 3,
    "base_delay_ms": 2000,
    "max_agent_delay_ms": 60000
  },
  "compaction": {
    "enabled": true,
    "reserve_tokens": 16384,
    "keep_recent_tokens": 20000
  },
  "statusline": {
    "fields": [
      "model",
      "context-used",
      "cost",
      "tools",
      "permission",
      "plan",
      "background"
    ]
  },
  "permission": {
    "mode": "default",
    "reviewer": {
      "enabled": true,
      "model": null,
      "thinking_level": "minimal"
    }
  },
  "sandbox": {
    "mode": "workspace-write"
  },
  "mcp": {
    "loading": "lazy",
    "tool_token_budget": 4000,
    "connect_timeout_s": 15,
    "call_timeout_s": 60,
    "cache": true
  },
  "memory": {
    "enabled": true,
    "max_injected_chars": 6000,
    "baseline_limit": 8,
    "retrieval_limit": 8,
    "baseline_importance": 0.75,
    "retrieval": {
      "mode": "hybrid",
      "top_k": 8,
      "candidate_k": 40,
      "rerank_enabled": false,
      "rerank_candidates": 20,
      "context_token_budget": 1500,
      "embedding": {
        "enabled": true,
        "provider": "local-hash",
        "model": "local-hash-v1",
        "dimension": 256,
        "min_score": 0.05,
        "batch_size": 64
      },
      "hybrid": {
        "rrf_k": 60,
        "keyword_weight": 0.8,
        "fulltext_weight": 1.0,
        "semantic_weight": 1.0,
        "importance_weight": 0.15,
        "confidence_weight": 0.05,
        "min_score": 0.0
      }
    },
    "decay": {
      "enabled": true,
      "half_life_days": 90,
      "floor": 0.2,
      "access_boost": 0.05,
      "max_access_count": 20
    },
    "lifecycle": {
      "default_valid_days": null,
      "archive_after_days": 180,
      "archive_importance_threshold": 0.25
    }
  }
}
"""


def template_text() -> str:
    """默认配置模板。写出的文件必须能被 :func:`braid_coding_agent.config.load_config` 读懂。"""
    return CONFIG_TEMPLATE


__all__ = [
    "CONFIG_FILE_NAME",
    "CONFIG_TEMPLATE",
    "CURRENT_CONFIG_VERSION",
    "LEGACY_AGENT_SUBDIR",
    "PROJECT_CONFIG_DIR",
    "ConfigFileError",
    "LegacyMove",
    "apply_legacy_moves",
    "document_version",
    "file_version",
    "legacy_dir_has_entries",
    "plan_legacy_moves",
    "template_text",
]
