"""技能测试共用的写文件工具。放在独立模块里，测试文件按顶层模块收集也能导入。"""

from __future__ import annotations

from pathlib import Path


def write_skill(
    root: Path,
    name: str,
    *,
    description: str = "一条技能说明",
    body: str = "# 技能正文\n\n按步骤操作。",
    extra: str = "",
    delimiter: str = "---",
) -> Path:
    """在 ``root/<name>/SKILL.md`` 写一份技能，返回文件路径。"""
    folder = root / name
    folder.mkdir(parents=True, exist_ok=True)
    text = f"{delimiter}\nname: {name}\ndescription: {description}\n{extra}{delimiter}\n{body}"
    path = folder / "SKILL.md"
    path.write_text(text, encoding="utf-8")
    return path
