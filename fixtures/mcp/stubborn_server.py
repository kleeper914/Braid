"""无视关闭的服务端：忽略 stdin EOF、忽略 SIGTERM，并孵化一个同样顽固的孙进程。

对应上游 ``stubborn-server.mjs``。close 的退让链（stdin → SIGTERM → SIGKILL）
只有遇到这种服务端才走到第三步；孙进程只有杀整个进程组才能清掉。
"""

from __future__ import annotations

import signal
import subprocess
import sys

# 忽略 SIGTERM：只有 SIGKILL 能带走它。
signal.signal(signal.SIGTERM, signal.SIG_IGN)

# 孙进程同样忽略 SIGTERM；pid 打到 stderr，测试用它验证孙进程也被清掉。
GRANDCHILD_CODE = (
    "import signal; signal.signal(signal.SIGTERM, signal.SIG_IGN)\nwhile True:\n    signal.pause()"
)

grandchild = subprocess.Popen(
    [sys.executable, "-c", GRANDCHILD_CODE],
    stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
)
print(f"grandchild {grandchild.pid}", file=sys.stderr, flush=True)

print("stubborn server ready", file=sys.stderr, flush=True)

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    if '"initialize"' in line and '"id"' in line:
        # 不解析 JSON 也没关系：原样取 id 回一个最小 initialize 结果。
        import json

        try:
            request = json.loads(line)
        except json.JSONDecodeError:
            continue
        response = {
            "jsonrpc": "2.0",
            "id": request.get("id"),
            "result": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "serverInfo": {"name": "stubborn-server", "version": "1.0.0"},
            },
        }
        sys.stdout.write(json.dumps(response) + "\n")
        sys.stdout.flush()

# stdin EOF 后继续活着（while 循环自然退出，但进程不退出）。
signal.pause()
