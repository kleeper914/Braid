"""Braid 的 Python SDK：把 HTTP 接口包成对象调用。

```python
from braid_coding_agent.sdk import BraidClient

with BraidClient("http://127.0.0.1:4096", token="...") as client:
    session = client.create_session(name="演示")
    print(client.run(session.id, "介绍一下这个仓库").text)
```

同步与异步两个客户端的方法名、参数与返回值一致。事件体的字段由服务端定义，
SDK 只负责搬运：新增一个事件类型不需要改 SDK。
"""

from braid_coding_agent.sdk.async_client import AsyncBraidClient, AsyncEventStream
from braid_coding_agent.sdk.client import DEFAULT_BASE_URL, BraidClient, EventStream
from braid_coding_agent.sdk.errors import BraidApiError
from braid_coding_agent.sdk.events import Event
from braid_coding_agent.sdk.types import RunResult, Session

__all__ = [
    "DEFAULT_BASE_URL",
    "AsyncBraidClient",
    "AsyncEventStream",
    "BraidApiError",
    "BraidClient",
    "Event",
    "EventStream",
    "RunResult",
    "Session",
]
