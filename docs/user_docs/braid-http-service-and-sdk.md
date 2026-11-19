# HTTP 服务与 SDK：让一个 Agent 被别的程序驱动

这篇文档讲 Braid 的第五个入口 `braid serve`。读完应当能回答四个问题：

1. 一个跑在终端里的 Agent，凭什么能被编辑器、Web 前端与脚本驱动？
2. 多客户端场景下，事件怎么保证按序、可补发、不拖住模型？
3. 权限批准这种"要等人回答"的交互，怎么跨请求完成？
4. HTTP、RPC 与 CLI 三种入口，凭什么保证行为一致？

文中路径对应 `packages/braid-coding-agent/src/braid_coding_agent/` 下的源码。

---

## 1. 这一层解决什么问题

CLI 的会话活在一次进程里。编辑器要在侧边栏显示对话、Web 前端要边生成边渲染、
CI 脚本要跑完一个任务再取结果。它们都不是终端，也不能各自实现一套 Agent 循环。

`braid serve` 把「会话」放进一个长驻进程，用 HTTP 暴露成资源：

| 调用方想要 | 对应的接口 |
|---|---|
| 开一个新对话 | `POST /sessions` |
| 接着上次的对话 | `GET /sessions` 找到 id，再 `GET /sessions/{id}` 打开 |
| 发一句话，边生成边看 | `POST /sessions/{id}/messages` + `GET /sessions/{id}/events` |
| 等它答完再取结果 | `POST /sessions/{id}/messages` 带 `wait: true` |
| 中途叫停 | `POST /sessions/{id}/abort` |
| 换模型、换思考级别、压缩上下文 | `PUT /model`、`PUT /thinking`、`POST /compact` |
| 看看改了哪些文件、撤回去 | `GET /diff`、`POST /undo`、`POST /redo` |
| 批准一次敏感工具调用 | 事件流里的 `permission_request` + `POST /permissions/{id}` |
| 读文件、搜代码 | `GET /files`、`GET /files/search`、`GET /files/find` |
| 开关一个 MCP 服务器 | `POST /mcp/{name}/enable` / `disable` |

一共 28 条路由、25 个路径。完整定义由服务自己生成，`GET /openapi.json` 就是文档。

```mermaid
flowchart LR
    subgraph Clients["调用方"]
        E["编辑器插件"]
        W["Web 前端"]
        S["脚本 / CI"]
    end
    subgraph Server["braid serve 进程"]
        H["HTTP 适配器<br/>线程池"]
        R["路由表<br/>28 条"]
        V["Service<br/>处理函数"]
        G["SessionRegistry<br/>会话注册表"]
        B["SessionHub<br/>事件缓冲 + 订阅者"]
        A["AgentSession<br/>Agent 循环"]
    end
    E -->|"HTTP + SSE"| H
    W -->|"HTTP + SSE"| H
    S -->|"HTTP"| H
    H --> R --> V --> G --> B --> A
    A -->|"SessionEvent"| B
    B -->|"帧"| H
```

### 用户看到的样子

启动时终端上只有一行 JSON 与一行提示：

```text
$ braid serve --port 4096 --token demo-token --model deepseek/deepseek-flash
{"type": "listening", "url": "http://127.0.0.1:4096", "host": "127.0.0.1", "port": 4096, "auth": "token"}
braid: 使用 Authorization: Bearer <token> 访问（令牌来自 --token 或 BRAID_SERVER_TOKEN）
```

之后所有交互从 HTTP 进来。下面是一次真实的 `curl` 往返（faux 模型，输出已截断，
端口按示例写成 4096；实际启动时以那一行 JSON 为准）。

```text
$ curl -s http://127.0.0.1:4096/health
{"status": "ok", "version": "0.1.0", "protocol": 1, "cwd": "...", "auth": "token", "liveSessions": 0}

$ curl -s -X POST http://127.0.0.1:4096/sessions \
    -H "Authorization: Bearer demo-token" -H "Content-Type: application/json" \
    -d '{"name":"演示会话"}'
{"session": {"id": "f37273f3-...", "name": "演示会话", "live": true, ...},
 "state": {"model": {...}, "messageCount": 1, "tools": {"count": 13, ...}, ...}}

$ curl -s -X POST http://127.0.0.1:4096/sessions/f37273f3-.../messages \
    -H "Authorization: Bearer demo-token" -H "Content-Type: application/json" \
    -d '{"text":"你好"}'
{"disposition": "started"}

$ curl -sN http://127.0.0.1:4096/sessions/f37273f3-.../events?since=0 \
    -H "Authorization: Bearer demo-token"
event: ready
data: {"sessionId": "f37273f3-...", "seq": 0}

id: 1
event: agent_start
data: {"seq": 1, "type": "agent_start"}

id: 2
event: turn_start
...
```

## 2. 一次「发消息并看它生成」的完整路径

```mermaid
sequenceDiagram
    participant C as 客户端
    participant H as HTTP 线程
    participant L as asyncio 循环
    participant S as AgentSession
    participant U as SessionHub

    C->>H: GET /sessions/{id}/events
    H->>L: run_coroutine_threadsafe(stream_events)
    L->>U: subscribe(since)
    U-->>L: Subscription（队列）
    L-->>H: SseStream
    H-->>C: 200 + event: ready
    C->>H: POST /sessions/{id}/messages
    H->>L: hub.prompt(text, wait=False)
    L->>S: asyncio.create_task(session.prompt(...))
    L-->>H: {"disposition": "started"}
    H-->>C: 200
    loop 每个事件
        S->>U: publish(wire)
        U->>U: seq += 1，入缓冲，投递到订阅者队列
        H->>U: subscription_frames()
        U-->>H: [(seq, type, json)]
        H-->>C: id: N / event: type / data: {...}
    end
    S->>U: agent_settled
    U-->>H: 最后一帧
    H-->>C: data: {"type": "agent_settled", ...}
```

两个关键决定藏在这张图里。

**先开事件流，再发消息。** 反过来的话，从「发送成功」到「订阅建立」之间产生的事件
会丢。SDK 的 `run()` 因此先 `events()`、读掉 `ready`、再 `send_message()`。

**响应对应「请求被接受」，不对应「模型答完」。** `POST /messages` 立刻返回
`started`，进度由事件流表达。这样客户端能在同一个会话上继续发 `abort`，与 RPC 的
`disposition: started` 是同一个契约。

## 3. 进程模型：一个循环，一批线程，两个方向

Agent 的全部状态活在同一个 asyncio 事件循环上，从转录、队列到取消令牌与重试退避。
HTTP 请求则来自 `ThreadingHTTPServer` 的线程池。

```mermaid
flowchart TB
    subgraph Threads["请求线程（每条请求一个）"]
        T1["读请求 → 匹配路由"]
        T2["等待结果 / 写响应"]
        T3["SSE：循环取帧 → 写 chunk"]
    end
    subgraph Loop["asyncio 事件循环（唯一）"]
        D["处理函数协程"]
        HUB["SessionHub<br/>seq / 缓冲 / 订阅者字典"]
        AG["AgentSession"]
    end
    T1 -->|"run_coroutine_threadsafe"| D
    D --> HUB
    HUB --> AG
    AG -->|"publish"| HUB
    HUB -->|"queue.Queue（线程安全）"| T3
    T2 -->|"future.result(timeout)"| T2
```

边界规则只有两条。

- **请求方向**：`asyncio.run_coroutine_threadsafe(coro, loop).result(timeout)`。
  请求线程阻塞等待，超时就取消协程并回 504。
- **事件方向**：`SessionHub.publish` 把事件放进每个订阅者的 `queue.Queue`。请求线程
  在 `subscription_frames()` 里取。`queue.Queue` 本身线程安全，这里没有共享可变
  状态需要加锁。

不用 ASGI 是一个取舍：少一条依赖链、少一套应用生命周期，代价是并发模型要自己写。
`server/http_server.py` 就是那点代价。

## 4. 事件流：序号、缓冲与重连

SSE 的一帧长这样：

```text
id: 12
event: tool_execution_end
data: {"seq": 12, "type": "tool_execution_end", "toolCallId": "call_1", ...}
```

`id` 与服务端分配的 `seq` 是同一个数字。为什么两处都要？

- SSE 规范用 `id` 做 `Last-Event-ID`，浏览器自动带回来；
- 客户端解析 `data` 时不需要再读帧头，直接按 `data.seq` 排序与去重。

服务端每个会话保留最近 **1000** 条事件（`BUFFER_SIZE`）。重连按客户端给的起点分
三种情况：

| 客户端给的起点 | 服务端行为 |
|---|---|
| 不给 `since` | 只发 `ready`，之后是实时事件 |
| `since` 在缓冲范围内 | 先补发 `since` 之后的全部事件，再接实时 |
| `since` 早于缓冲最旧的一条 | 只发 `ready` 并带 `"truncated": true`，客户端重新拉状态 |

`ready` 永远是第一帧。

```json
{"sessionId": "...", "seq": 42}
```

### 慢客户端为什么被断开

RPC 的写出是 `await` 的：客户端读得慢，模型也跟着慢。那在单客户端下是对的，反压
应该传回生产端。HTTP 服务有多个客户端，一个卡住的浏览器不能拖住其他人和 Agent。

每个订阅者一个容量 512 的队列。队列满了之后按顺序做三件事。

1. 从订阅者字典里删掉它；
2. 挤掉队列里一条旧事件；
3. 放入一个 `None` 哨兵。

第 2 步容易漏：队列已满时 `put_nowait(None)` 会再次失败，读线程永远等不到结束信号，
连接就一直挂着收心跳。这个缺陷是测试 `test_slow_subscriber_is_dropped_instead_of_
blocking_the_session` 抓出来的。

空闲时每 15 秒发一行注释 `: keepalive`。浏览器会忽略注释，但 TCP 上确实有数据，
中间设备不会因为"太久没动静"掐连接。

## 5. 会话：从磁盘到内存

`SessionRegistry` 管两类会话：磁盘上的会话文件，和已经打开的 `SessionHub`。

```mermaid
stateDiagram-v2
    [*] --> OnDisk: braid serve 启动时只读目录
    OnDisk --> Live: GET /sessions/{id}<br/>或任何 /sessions/{id}/...
    Live --> Live: 消息、事件、批准
    Live --> OnDisk: DELETE /sessions/{id}
    Live --> [*]: 进程收到 SIGTERM<br/>dispose 后锁释放
```

- **列表**读磁盘：标题、消息数、最后活动时间都不在会话头里，要读完整份 JSONL。
  按 `(路径, mtime, size)` 缓存，重复调用不重复解析。
- **打开**取跨进程锁：同一个会话文件同一时刻只能有一个写入者。第二个进程拿到
  `409 conflict`（不是 404）：「别人正在写」和「不存在」是两件事。
- **删除**先释放（或取得）锁再删文件与检查点快照；正在跑的会话要求先 `abort`。
- **分叉**用 `SessionManager.fork(entryId)`：新文件只含根到该条目的路径，头里记住
  父会话路径。

`--no-session` 时注册表只保留内存会话：请求之间共享，进程退出即消失，磁盘上不留
任何文件。

两个同名字段的口径不同，读的时候留意：会话列表里的 `messageCount` 只数用户与助手
消息，`GET /state` 里的 `messageCount` 是转录条数（含系统提示词）。后者与 RPC 的
`get_state` 保持一致，客户端已经在按条数做进度显示。

## 6. 批准与提问：跨请求的异步交互

权限引擎判定为 `ask` 时，模型的一次工具调用会停在这里等回答。HTTP 没有 stdin，
所以这条交互必须拆成「事件 + 后续请求」：

```mermaid
sequenceDiagram
    participant A as Agent 循环
    participant P as PermissionEngine
    participant U as SessionHub
    participant C as 客户端
    A->>P: authorize(tool_call)
    P->>U: request_approval(prompt)
    U->>U: 挂起 Future，登记 requestId
    U-->>C: 事件 permission_request<br/>{requestId, tool, args, options}
    C->>U: POST /sessions/{id}/permissions/{requestId}
    U->>U: Future.set_result(scope)
    U-->>C: 事件 permission_response
    P-->>A: allow / deny
```

三个部分必须一起存在。

1. **事件流里的请求**：客户端知道要问什么；
2. **按 `requestId` 索引的挂起表**：回答能找到等待者；
3. **失败关闭的收尾路径**：客户端离线，运行被取消，会话关闭，或者等待超时，四种
   情况都必须把 Future 收成拒绝，否则模型会停在一个永远不醒的 `await` 上。

每个会话一份 `Channels`。共用一个进程级通道，请求就失去了归属，客户端不知道该把
批准界面画在哪个会话上。

`question` 工具走同一条路：`question_request` 事件 + `POST /questions/{requestId}`。
空回答按取消处理，与 REPL 的空行语义一致。

## 7. 安全边界

| 边界 | 做法 |
|---|---|
| 谁能访问 | `Authorization: Bearer <token>`，`secrets.compare_digest` 比较 |
| 令牌从哪来 | `--token` 或 `BRAID_SERVER_TOKEN`；监听非本机地址时**必须**有令牌，否则拒绝启动 |
| 探活 | `/health` 不需要令牌，供进程管理器使用 |
| 文件读哪 | `/files` 只允许工作区内路径，`realpath` 后比较前缀，越界 403 |
| 请求体多大 | 超过 32MB 直接 413，不读进内存 |
| 浏览器跨域 | 默认不允许；`--cors-origin` 显式列出（`*` 表示任意来源） |
| 客户端断开 | SSE 的 `BrokenPipeError`/`ConnectionResetError` 按断开处理，不记成服务端缺陷 |

默认只监听 `127.0.0.1`，这是安全默认值。这个 HTTP 服务能读写工作区、执行命令，
在没有令牌的情况下暴露到局域网，等于把机器交出去。

## 8. SDK：两个层次

```python
from braid_coding_agent.sdk import BraidClient

with BraidClient("http://127.0.0.1:4096", token="local-dev") as client:
    session = client.create_session(name="重构登录模块")

    # 粗粒度：发一句话，等它答完
    result = client.run(session.id, "先读一下 src/auth.py，告诉我它做了什么")
    print(result.text)

    # 细粒度：自己消费事件流
    stream = client.events(session.id)
    try:
        frames = iter(stream)
        next(frames)                      # ready
        client.send_message(session.id, "改成支持刷新令牌")
        for event in frames:
            if event.type == "tool_execution_start":
                print("调用工具：", event.data["toolName"])
            if event.type == "permission_request":
                client.answer_permission(session.id, event.data["requestId"], "once")
            if event.type == "agent_settled":
                break
    finally:
        stream.close()
```

异步版本方法名与参数完全一致：

```python
from braid_coding_agent.sdk import AsyncBraidClient

async with AsyncBraidClient("http://127.0.0.1:4096", token="local-dev") as client:
    session = await client.create_session()
    async for event in await client.events(session.id):
        ...
```

### 为什么 `run()` 要"先开流再发消息"

```text
错误顺序：send_message → events       中间产生的事件丢了
正确顺序：events → ready → send_message → 消费事件
```

### 超时策略

默认读超时是 `None`：一次 Agent 回合可能跑几分钟，SSE 在两次事件之间也会安静很久
（心跳 15 秒一次，但客户端可能只是在等模型）。连接超时仍是 10 秒，连不上本机服务
应该立刻失败。

## 9. 与 RPC 共用什么

| 共用项 | 位置 | 意义 |
|---|---|---|
| 会话装配 | `assembly.py` 的 `SessionAssembler` | 工具、权限、提示词、时钟只有一份 |
| 事件 wire 形状 | `modes/json_mode.session_event_to_wire` | `--mode json`、RPC 与 SSE 的事件体完全相同 |
| 消息 wire 形状 | `transcript_message_to_wire` | 事件流与转录接口给同一份编码 |
| 状态字段 | `session/status.py` | `get_state` 与 `GET /state` 字段一致 |
| 检查点/撤销/diff/MCP 状态 | `modes/wire.py` | 两个通道的客户端共用解析器 |
| 终止信号收尾 | `modes/lifecycle` | SIGTERM 取消运行、写回会话、退出码 143 |

`braid serve` 因此复用主命令的解析器：模型与工具白名单，权限模式与沙箱，MCP 与
会话目录，全部与 `braid -p` 是同一套参数。另写一份，两个入口的行为迟早分叉。

## 10. 面试高频追问

**Q：为什么不用 WebSocket？**
事件是单向的（服务端 → 客户端），批准与提问用普通 POST 回答已经足够。WebSocket
会多一套连接状态、握手与心跳协议，换不来任何能力。SSE 在 HTTP/1.1 上就是
chunked 流，中间设备与代理都认识。

浏览器里读这条流要用 `fetch` 加 `ReadableStream`，别用 `EventSource`：后者不能
设置 `Authorization` 头，而这个服务不接受把令牌放进 URL。逐行解析 `data:` 与
`event:` 的代码不到二十行，SDK 的 `FrameParser` 就是一份参考实现。

**Q：为什么事件要编号？**
序号有三个用途。客户端按它排序，断线时用它说明从哪里补，重复投递时用它去重。
没有序号，"我收到的最后一条是哪个"就无法表达，重连只能全量重拉。

**Q：事件缓冲为什么是有界环形？**
长会话的事件数量没有上界。无界缓冲会让一个跑了一天的会话吃满内存。1000 条足够
覆盖一次正常断线重连；超出就明确告诉客户端 `truncated`，让它重新拉状态，而不是
假装补齐。

**Q：一个客户端卡住会怎样？**
它的队列满 512 条后被摘掉，连接收到断开哨兵后关闭，其他客户端与 Agent 不受影响。
多客户端场景与 RPC 的区别就在这里：RPC 的反压应该传回模型，HTTP 的不应该。

**Q：为什么每个会话一份批准通道？**
批准请求要进入这个会话的事件流，回答要按会话路由。进程级通道没法回答"这是哪个
会话在等批准"，客户端也无从画界面。

**Q：模型正在跑的时候又收到一条消息怎么办？**
默认 409。想排队就用 `behavior: "steer"`（当前回合内插话）或 `"followUp"`（本回合
结束后接着跑），与 RPC 的 `streamingBehavior` 是同一套语义。

**Q：`wait: true` 与事件流有区别吗？**
底层是同一次 run。`wait: true` 只是让 HTTP 请求挂到 `agent_settled` 再返回，适合
脚本；事件流适合 UI。两者可以同时用：一个客户端等结果，另一个客户端看进度。

**Q：服务端崩了，会话会丢吗？**
不会。每次 `message_end` 都落盘（这是 `AgentSession` 既有的行为），会话文件是追加
式 JSONL。重启后 `GET /sessions` 从磁盘列出来，`GET /sessions/{id}` 打开继续。
进程被 `SIGKILL` 时最后的半行会被 `load_entries_from_file` 忽略并修复。

**Q：两个编辑器同时打开一个会话会怎样？**
第二个进程/实例拿到 `409 conflict`。会话文件有跨进程独占锁：两个写入者各自维护
"当前叶子"，追加出来的是两棵交错的树。

**Q：为什么服务端用标准库，SDK 反而用 httpx？**
服务端只需要"读请求、匹配路由、写响应、流式写 chunk"，标准库够用，少一条依赖链。
SDK 要同时提供同步与异步客户端、连接池、超时与流式读取，httpx 已经做完了这些，
而且 `braid-ai` 已经在用它。

**Q：怎么保证 HTTP 与 RPC 的行为一致？**
装配函数、事件 wire 函数、状态字段与收尾序列都是共用的：`SessionAssembler`、
`session_event_to_wire`、`session/status.py` 与 `modes/lifecycle`。测试上还有一条
对照：RPC 的契约测试与 HTTP 的端到端测试断言同一组字段名（`disposition`、
`agent_settled`、`permission_request`、`seq`）。

## 11. 排错

| 现象 | 原因 | 处理 |
|---|---|---|
| 启动直接退出，提示"必须配置令牌" | 监听非本机地址但没给令牌 | 加 `--token` 或设 `BRAID_SERVER_TOKEN` |
| 所有请求 401 | 令牌不对，或客户端没带 `Authorization` | 用 `curl -H "Authorization: Bearer ..."` 验证 |
| `GET /sessions/{id}` 返回 409 | 另一个进程正持有这个会话文件 | 关掉那个进程，或换一个会话 |
| SSE 只收到 `ready` 且 `truncated` | 客户端要的起点早于缓冲 | 重新 `GET /state` 与 `/messages` |
| `POST /messages` 返回 409 busy | 上一次 run 还没结束 | 等 `agent_settled`，或发 `abort` |
| `POST /mcp/{name}/enable` 返回 409 | 启动时没有连接任何 MCP 服务器 | 启动时不要加 `--no-mcp`，并在 `mcp.json` 里配置 |
| 浏览器请求被拒 | 没配 CORS | 加 `--cors-origin http://localhost:5173` |
| 服务收到 SIGTERM 后退出码 143 | 正常 | 143 = 128 + SIGTERM，与 RPC 一致 |

## 12. 实测记录

真实端点用 `deepseek/deepseek-flash`，请求上限 2 次，不给工具：

```bash
TMPDIR="$(mktemp -d /Users/roy/Workspace/ppi-tmp/s45-live-XXXXXX)" \
  uv run --env-file .env pytest tests/serve/test_serve_live.py -m network -q -s
```

```
[live] request 1/2 text='我收到了你的这条消息，已经准备好按你的指示继续工作。'
        usage={'input': 190, 'output': 29, 'cacheRead': 0, 'cacheWrite': 0, 'totalTokens': 219}
        tokens=219
[live] request 2/2 disposition=completed messageCount=5
1 passed in 3.44s
```

两次请求分别走「异步发送 + 事件流」与「`wait: true` 阻塞」，证明用量回传、会话落盘
与服务停止后的文件可读性。离线部分由 86 个用例覆盖：认证与 SSE 补发，会话 CRUD 与
持久化，abort 与 MCP 启停，以及 SDK 解析。`make verify` 全量 2289 passed。

## 13. 已知限制

- 一个服务进程对应一个工作区（`cwd` 在启动时定稿）。
- 事件补发窗口是最近 1000 条，更久的断线要重新拉状态。
- `/files` 拒绝超过 32MB 的文件：这个接口把整个文件读进内存。
- 没有多用户与速率限制，令牌是单一共享密钥。
- `/files/search` 与 `/files/find` 在事件循环上做磁盘遍历，超大仓库下会短暂占住
  循环。
- SDK 不校验事件体字段：服务端新增事件类型不需要发 SDK 版本。
- 请求体只支持 `Content-Length`，不支持 `Transfer-Encoding: chunked` 的上传。
