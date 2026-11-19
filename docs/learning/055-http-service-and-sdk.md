# S45 HTTP 服务与 SDK

把 Braid 从一个"只能被终端或父进程驱动的 CLI"变成一个"可以被编辑器、Web 前端与
脚本稳定驱动的服务"。这一层要让三件事同时成立：会话能在进程里长期活着，事件能
跨进程按序送达，失败的形状对客户端是可判定的。

## 1. 改动前的现状与流程

改动之前，能驱动 Braid 的入口只有四个：

| 入口 | 驱动方式 | 会话生命周期 |
|---|---|---|
| `braid` / `--repl` | 人在终端里逐行输入 | 进程内 |
| `braid -p` / `--mode json` | 命令行一条提示 | 一次往返 |
| `--mode rpc` | 父进程写 stdin 的 JSONL | 进程内 |
| `--tui` | 全键盘事件 | 进程内 |

`RpcServer` 已经证明了"会话可以被事件流驱动"，但它的传输是 stdin/stdout：只能被
一个父进程握着，不能远程连接，也没有类型化客户端。`AgentSession` 的装配逻辑写在
`cli.py` 的 `build_session` 闭包里，任何新入口要么复制一份装配，要么改 CLI。

`SessionHub`（多客户端、事件补发、慢消费者隔离）与 `SessionRegistry`（会话按需
打开、列表、删除）当时都不存在。

## 2. 本次改动的 Python 文件映射

### 装配抽离

| 文件 | 作用 |
|---|---|
| `braid_coding_agent/assembly.py`（新） | `AssemblyOptions`、`Channels`、`SessionAssembler`：CLI 与 HTTP 服务共用的唯一装配入口 |
| `cli.py` | 删掉 `build_session` 闭包与 `_rpc_new_session`，改成构造 `SessionAssembler`；新增 `serve` 通道与四个 serve 选项 |

`Channels` 是批准与提问的分派点。权限引擎与 `question` 工具在构造时就拿到回调，
而实现方（REPL、RPC、HTTP）总是晚于装配出现；`Channels` 让装配传一个稳定的对象，
实现方在构造完成后绑定真实现。没有绑定实现时按失败关闭处理。

### 服务端

| 文件 | 作用 |
|---|---|
| `server/router.py` | 路由表（方法 + 模板 + 请求体类型 + 查询参数声明）、路径匹配、`Response` / `SseStream` / `Frame` |
| `server/schema.py` | 从 dataclass 与类型注解生成 JSON Schema，并按同一份注解解码请求体 |
| `server/openapi.py` | 路由表 → OpenAPI 3.1 文档 |
| `server/hub.py` | `SessionHub`：事件序号、环形缓冲、订阅者队列、批准与提问通道、运行控制 |
| `server/registry.py` | `SessionRegistry`：创建、按需打开、列表（磁盘 + 内存）、分叉、删除 |
| `server/service.py` | 28 条路由的处理函数、`state_wire`、文件接口与 MCP 启停 |
| `server/http_server.py` | 标准库 `http.server` 适配器：请求分发、认证、JSON 响应、SSE 分块写出、CORS |
| `server/run.py` | `braid serve` 的启动流程：令牌校验、监听行、SIGTERM 收尾 |
| `mcp/runtime.py` | 新增 `enable` / `disable` 与 `close_on_session_shutdown` 开关 |

### SDK

| 文件 | 作用 |
|---|---|
| `sdk/wire.py` | 路径编码、查询参数清洗、JSON 收窄 |
| `sdk/events.py` | `Event`、增量 `FrameParser`、`text_of`、`last_assistant_text` |
| `sdk/types.py` | `Session`、`RunResult` |
| `sdk/errors.py` | `BraidApiError`（状态码 + 错误码 + details） |
| `sdk/client.py` | 同步 `BraidClient`、`EventStream` |
| `sdk/async_client.py` | 异步 `AsyncBraidClient`、`AsyncEventStream` |

### 顺带抽出的公共部分

| 改动 | 原因 |
|---|---|
| `modes/json_mode.model_to_wire` | RPC 与 HTTP 共用模型描述 |
| `modes/wire.py` | 检查点、撤销、diff、MCP 状态的 wire 形状，RPC 与 HTTP 共用 |
| `tools/grep.py` 的 `search_contents` / `format_hits` | `grep` 工具与 `GET /files/search` 共用匹配规则 |
| `tools/find.py` 的 `find_paths` | `find` 工具与 `GET /files/find` 共用遍历 |

## 3. 设计取舍

**服务端用标准库，SDK 用 httpx。** 服务端不需要路由框架：28 条路由、一种错误形状、
一个 SSE 出口，`http.server` 加一张显式路由表就够，省掉一整条依赖链与一套生命周期。
SDK 要同时提供同步与异步客户端，httpx 两种都有，并且已经在 `braid-ai` 里。

**请求线程 → 事件循环的单向投递。** 会话的全部状态活在一个 asyncio 循环上；HTTP
请求来自 `ThreadingHTTPServer` 的线程。适配器把处理函数协程投递到循环上执行
（`run_coroutine_threadsafe`），请求线程等结果。SSE 反向走：事件在循环上产生，
投进订阅者的线程安全队列，请求线程按帧写出。这条边界只有两个方向，没有共享可变
状态。

**慢客户端断开，不反压模型。** RPC 的写出是 `await` 的，慢消费者会让模型一起慢；
那是单客户端的正确行为。HTTP 服务有多个客户端，一个卡住的浏览器不能拖住其他人和
Agent。每个订阅者一个有界队列（512 条），满了就摘掉订阅者并塞一个"断开"哨兵。
这一步要先挤掉队列里的一条旧事件：队列已满时哨兵也放不进去，连接会一直挂着收心跳。

**事件必须编号，并且留一段历史。** SSE 的 `id` 就是会话内单调序号，同时写进
`data.seq`。服务端保留最近 1000 条：客户端重连时带 `Last-Event-ID`（或 `?since=N`）
就能补发。补不齐时回一个 `ready` 并标 `truncated: true`，让客户端重新拉状态，
不假装补齐。

**每个会话一份 `Channels`。** 批准请求要作为事件进入这个会话的流，回答从
`POST /sessions/{id}/permissions/{requestId}` 进来。共用一个进程级通道，请求就
失去了归属，客户端也不知道该把它画在哪个会话上。

**多会话共用一份 MCP 运行时。** `McpRuntime` 原先在 `session_shutdown` 时关闭全部
连接，这对 CLI 正确（一个进程一个主会话），对服务端是缺陷（一个会话结束会让别人的
工具消失）。新增 `close_on_session_shutdown` 开关，服务端设成 `False`，进程收尾时
显式关闭。

**`enable` / `disable` 要清空工具表。** 断开连接时如果不清理 `connection.tools`，
`_register_server` 会把旧工具当成"当前工具"重新注册一遍，`disable` 看起来毫无效果。
这个缺陷是新增的 `test_enable_and_disable_swap_the_registered_tools` 抓出来的。

**请求体校验与文档读同一份注解。** 请求体是 dataclass，字段说明放在
`field(metadata=...)`。OpenAPI 文档与运行时解码都从它生成。未知字段直接 400：
拼错的 `modelId` 被静默忽略，调用方会以为切换成功了。

**路径必须落在工作区里。** `/files` 是唯一一个直接读磁盘的接口。相对路径按
`realpath` 解析后比较前缀。工作区里的一条符号链接可以指向 `/etc`，只比字面路径
会放过这种逃逸。

**`braid serve` 复用主命令的解析器。** 它只多四个选项（`--host` / `--port` /
`--token` / `--cors-origin`），其余参数与其他通道完全相同：模型与工具白名单，
权限模式与沙箱，MCP 与会话目录。另写一份解析器，装配参数就会慢慢分叉。

## 4. 提炼出的 Agent 知识

**服务化要给"会话"找到一个比进程更长的生命周期。** CLI 的会话活在一次进程里；
服务端的会话必须能跨请求、跨客户端、跨进程重启存在。`sessions` 目录与文件锁在这里
从"可选持久化"变成了协议的一部分：`GET /sessions` 列的是磁盘，
`POST /sessions/{id}/...` 打开的是同一份文件。

**事件流之所以可靠，是因为事件带序号、服务端留了缓冲、客户端有重连语义。**
SSE、WebSocket 与 stdio 都能送事件；能补发的只有带序号与缓冲的那一种。这也是把
`seq` 写进事件体而不是只放在 SSE 的 `id` 里的原因：客户端解析 JSON 时不需要额外
读帧头。

**多客户端把"反压"从优点变成了风险。** 单客户端时，写不出去就该让生产端慢下来；
多客户端时，一个客户端写不出去只应该影响它自己。两种语义需要两套实现，不能共用
一个 `await` 写出。

**批准是一次跨请求的异步交互。** 它需要三样东西同时存在：事件流里的请求、一张按
`requestId` 索引的挂起表、一个能在客户端离线或超时或取消时收尾的失败关闭路径。
缺一样，模型就会停在一个永远不醒的 `await` 上。

**共用的装配函数是"行为一致"的技术前提。** 工具集与权限模式、提示词分节，只要有
一处自己装配，两个入口的行为就会在某个用户不常走的分支上分叉。那种分叉通常只在
出问题的时候才被发现。

## 5. 如何验证

静态检查与全量测试：

```bash
cd /Users/roy/Workspace/ppi
TMPDIR="$(mktemp -d /Users/roy/Workspace/ppi-tmp/s45-verify-XXXXXX)" make verify
```

真实输出：

```
uv run ruff check .
All checks passed!
uv run ruff format --check .
443 files already formatted
uv run pyright
0 errors, 0 warnings, 0 informations
uv run pytest -q
2289 passed, 4 skipped, 63 deselected in 250.24s (0:04:10)
```

4 项 skip 是本机缺内核沙箱后端（`sandbox-exec` 探测失败），与本切片无关；63 项
deselected 是 `-m "not network"` 默认排除的真实端点用例（比上一片多 1 项，即本片
新增的 live 用例）。

本切片新增 104 个用例，按目录分开跑：

```bash
TMPDIR="$(mktemp -d /Users/roy/Workspace/ppi-tmp/s45-new-XXXXXX)" \
  uv run pytest -q \
  tests/serve tests/cli/test_serve_args.py \
  packages/braid-coding-agent/tests/server \
  packages/braid-coding-agent/tests/sdk \
  packages/braid-coding-agent/tests/mcp/test_runtime.py
```

```
86 passed, 1 deselected（serve + 参数 + server + sdk；deselected 是 live 用例）
50 passed（mcp/test_runtime.py，含新增的 3 个启停用例）
```

这些用例覆盖以下行为。

- **路由与请求体**：字面量优先匹配、405 的 `Allow`、`{sessionId}` 取值；未知字段、
  缺必填、类型错误（含 `bool` 冒充 `int`）都报字段路径。
- **hub**：序号单调、缓冲有界、`since` 只补发之后的事件、太旧的 `since` 报错、
  慢订阅者被摘掉并收到断开哨兵、关闭时通知全部订阅者、批准与提问的挂起/回答/404。
- **进程级 HTTP**：`/health` 免令牌、其余 401、OpenAPI 从路由生成、SSE 帧带
  `id`/`event`、`since` 与 `Last-Event-ID` 等价、会话 CRUD、`wait=true` 与异步发送、
  busy 时 409、abort 后 `agent_settled.aborted` 为真、模型切换、文件读取/搜索/查找、
  越界路径 403、无 MCP 时 409。
- **持久化**：重启后会话出现在列表里并可恢复；删除同时删文件；`--no-session` 不写
  磁盘；两个服务进程打开同一个会话得到 409。
- **SDK**：多行 `data`、注释心跳、无空行收尾的尾帧、非对象载荷、`seq` 优先级、
  同步与异步两条 `run`。

## 6. 真实端点实测结果

用 `.env` 里的 `DEEPSEEK_API_KEY`，模型 `deepseek/deepseek-flash`，**请求硬上限 2 次**，
不给工具（`--tools ""`）、`--max-tokens 200`。

```bash
TMPDIR="$(mktemp -d /Users/roy/Workspace/ppi-tmp/s45-live-XXXXXX)" \
  uv run --env-file .env pytest tests/serve/test_serve_live.py -m network -q -s
```

真实输出：

```
[live] request 1/2 text='我收到了你的这条消息，已经准备好按你的指示继续工作。'
        usage={'input': 190, 'output': 29, 'cacheRead': 0, 'cacheWrite': 0, 'totalTokens': 219}
        tokens=219
[live] request 2/2 disposition=completed messageCount=5
        file=.../2026-11-19T04-11-09-147Z_41b861df-....jsonl
1 passed in 3.44s
```

实测证明三件离线测不到的事：真实模型请求能在 HTTP 路径上跑完并触发
`agent_settled`；用量与上下文占用真的回传到客户端（`usage.output=29`、
`tokens=219`）；服务停止后会话文件仍能被 `SessionManager.open` 打开，读到两条
助手消息。

## 7. 尚未覆盖与已知限制

- **一个服务进程对应一个工作区。** `cwd` 在启动时定稿，`POST /sessions` 不接受
  跨目录。要支持多目录，需要按目录重建工具、沙箱与 MCP，属于另一个切片。
- **SSE 只有"最近 1000 条"的补发窗口。** 更久的断线需要客户端重新拉状态，
  服务端用 `ready.truncated` 明确告知。
- **没有 WebSocket。** 事件是单向的，批准与提问已经用普通 POST 回答；再加一条
  双向通道不会减少请求，只会多一套连接状态。
- **请求处理在事件循环上执行。** `/files/search` 与 `/files/find` 的磁盘遍历会
  短暂占住循环；与模型请求本身相比可以忽略，但大仓库下值得挪进线程。`/files`
  对超过 32MB 的文件直接返回 413，避免把整个文件读进内存。
- **浏览器端不能直接用 `EventSource`。** 它不支持自定义请求头，而这个服务只接受
  `Authorization`；Web 前端要用 `fetch` 加 `ReadableStream` 读同一份帧。
- **没有速率限制与多用户。** 令牌是单一共享密钥，权限模型是"拿到令牌就能用"。
  多用户需要每用户凭证与会话隔离。
- **SDK 不校验事件体字段。** 事件类型与字段由服务端定义，SDK 只搬运；这是为了
  让服务端新增事件不需要发 SDK 版本。
- **TUI 与 REPL 尚未接入 HTTP 服务。** 它们仍走进程内会话；HTTP 的价值在外部
  程序驱动，接入编辑器是下一步。
