"""可选 ``braid-durable`` 的安装检测与提示。"""

from __future__ import annotations

import importlib.util

__all__ = ["DURABLE_ACTIONS", "durable_available", "durable_unavailable_message"]

DURABLE_ACTIONS: frozenset[str] = frozenset(
    {
        "extract",
        "extractions",
        "extraction",
        "candidates",
        "candidate",
        "approve",
        "reject",
        "consolidate",
        "proposals",
        "proposal",
        "conflicts",
        "history",
        "stats",
        "archive",
        "restore",
        "rebuild-index",
        "maintenance",
        "quality",
        "automation",
        "curator",
        "policy",
        "sharing",
        "contributions",
    }
)


def durable_available() -> bool:
    """当前解释器是否能导入 ``braid_durable``。"""
    return importlib.util.find_spec("braid_durable") is not None


def durable_unavailable_message() -> str:
    """高级记忆命令缺少可选包时的统一提示。"""
    return (
        "高级记忆管理需要可选包 braid-durable。"
        "可运行 uv sync --extra durable，或安装 braid-coding-agent[durable]。"
    )
