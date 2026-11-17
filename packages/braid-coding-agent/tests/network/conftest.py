"""网络工具测试的公共设置：``fixtures/web`` 进导入路径。

``fixtures/web/server.py`` 是一个真实的内容服务器，包内测试与 CLI 端到端测试都用
它：重定向、内容类型、搜索 provider 的响应形状都必须走真实 HTTP。
"""

from __future__ import annotations

import sys
from pathlib import Path

FIXTURES = Path(__file__).resolve().parents[4] / "fixtures" / "web"
if str(FIXTURES) not in sys.path:
    sys.path.insert(0, str(FIXTURES))
