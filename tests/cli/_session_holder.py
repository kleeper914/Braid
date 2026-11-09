"""占住一个会话文件的跨进程锁，供 ``test_session_lock.py`` 使用。

用法：``python _session_holder.py <会话文件>``。启动后往 stdout 打一行
``READY <pid>``，然后等 stdin 上的一行（或 EOF）再退出——退出即释放锁。

文件名不以 ``test_`` 开头，pytest 不会收集它。这里真的开一个 ``SessionManager``，
所以测的是产品代码的锁，不是测试自己模拟出来的锁。
"""

from __future__ import annotations

import os
import sys

from braid_coding_agent.session import SessionManager


def main() -> int:
    manager = SessionManager.open(sys.argv[1])
    print(f"READY {os.getpid()} {manager.get_session_id()}", flush=True)
    sys.stdin.readline()
    manager.release_lock()
    return 0


if __name__ == "__main__":
    sys.exit(main())
