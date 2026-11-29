from __future__ import annotations

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
# 写技能的助手与技能测试共用一份，避免在不同测试目录里复制"足够像"的夹具。
sys.path.insert(0, str(HERE.parent / "skills"))
