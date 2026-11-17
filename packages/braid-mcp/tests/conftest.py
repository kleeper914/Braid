"""包内测试的公共设置：把 ``fixtures/mcp`` 放进导入路径。

``fixtures/mcp/http_server.py`` 是一个真实的 Streamable HTTP 服务端，包内测试与
根目录的 CLI 端到端测试都用它。放在 fixtures 而不是某个包的 tests 下，是为了让
两处导入同一份实现——复制一份"足够像"的服务端会让线格式的差异悄悄漂移。
"""

from __future__ import annotations

import sys
from pathlib import Path

FIXTURES = Path(__file__).resolve().parents[3] / "fixtures" / "mcp"
if str(FIXTURES) not in sys.path:
    sys.path.insert(0, str(FIXTURES))
