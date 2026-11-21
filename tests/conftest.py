"""根目录测试的公共设置：把共享测试服务器放进导入路径。

CLI 端到端用例需要一个**真的** Streamable HTTP MCP 服务端：它要能分配会话 id、
按 SSE 分帧、响应 GET 监听流与 DELETE。这份实现与 ``packages/braid-mcp/tests``
共用，避免两处协议细节各自演化。

``fixtures/web`` 是 webfetch / websearch 的内容服务器，``fixtures/pypi`` 是按 PyPI
JSON API 形状回包的索引服务器（``braid upgrade`` 用）。
"""

from __future__ import annotations

import sys
from pathlib import Path

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "mcp"
if str(FIXTURES) not in sys.path:
    sys.path.insert(0, str(FIXTURES))

WEB_FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "web"
if str(WEB_FIXTURES) not in sys.path:
    sys.path.insert(0, str(WEB_FIXTURES))

PYPI_FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "pypi"
if str(PYPI_FIXTURES) not in sys.path:
    sys.path.insert(0, str(PYPI_FIXTURES))
