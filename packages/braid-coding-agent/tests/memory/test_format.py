"""记忆文件格式：人工编辑后的常见写法仍能读取。"""

from __future__ import annotations

from braid_coding_agent.memory.format import load_memory


def test_unquoted_timestamp_is_accepted() -> None:
    text = """\
---
id: mem-abc123
kind: fact
scope: project
source:
  kind: user
  session_id: null
  detail: ''
created_at: 2026-12-06T00:00:00Z
updated_at: 2026-12-06T00:00:00Z
importance: 0.8
confidence: 1.0
tags: []
---

项目使用 Ruff
"""

    entry = load_memory(
        text,
        scope="project",
        expected_id="mem-abc123",
        path="mem-abc123.md",
    )

    assert entry.content == "项目使用 Ruff"
    assert entry.created_at > 0
