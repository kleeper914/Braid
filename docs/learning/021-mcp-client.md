# 021 — MCP 客户端：把"外部工具服务器"接进 Harness 的最后一块生态拼图

对应切片 **S19**（PLAN §5）。上游参考 `pi/packages/mcp`（约 3.3k 行，Tier B），
本切片新增 `packages/braid-mcp`，约 1100 行生产代码 + 900 行测试。

## 1. 原项目如何实现

### 1.1 一条连接上同时跑着三股流

MCP 客户端与上游 `agent.ts`（S08）最大的差别在"双向"：Agent 循环是模型到工具的
单向推进，MCP 连接上客户端和服务端都在发请求。`client.ts`（621 行）同时处理：

```mermaid
flowchart LR
    subgraph 出站
        A["request(method, params)"] --> B["pending Map<br/>id → Future"]
        B --> C["transport.send"]
    end
    subgraph 入站
        T["transport.onMessage"] --> D{"是什么消息？"}
        D -->|"带 id + result/error"| B
        D -->|"带 id + method"| E["requestHandlers<br/>ping / roots/list"]
        D -->|"只有 method"| F["notificationListeners"]
    end
```

出站的每个请求在 `pending` 里挂一条 `PendingRequest`，入站的响应按 id 配对。
服务端也可以反过来向客户端发请求（`ping`、`roots/list`），客户端用
`requestHandlers` 应答；通知（进度、取消、工具列表变更）走监听器广播。

### 1.2 一条请求的三条死法，汇合到同一个出口

`PendingRequest` 的 Future 有三种提前结算的路径，全部汇合到 `cancelPending`：

| 死法 | 触发 | 通知服务端？ |
|---|---|---|
| 超时 | `setTimeout(timeoutMs)` 到点 | 是（`notifications/cancelled`，reason="Request timed out"） |
| 调用方取消 | AbortSignal abort | 是（reason 透传） |
| 连接关闭 | 传输 close 或崩溃 | 否（对端已经没了） |

`initialize` 是唯一的例外：`cancellable=false`，超时不发撤回通知。握手没有
退路，服务端不会理解"撤回一个还没完成的握手"。

每条请求还带一个 `sendController`（AbortController）：请求结算后置位，传输
在写入前检查，保证"没人等的消息"不会被迟到地分发出去。

### 1.3 stdio 传输的三个生死细节

`transports/stdio.ts`（216 行）管一个子进程，细节都在关闭和诊断上：

1. **framing 是一行一个 JSON**，`\n` 分帧、容忍行尾 `\r`。LSP 的
   `Content-Length` 头在这里是移植时最常见的错误来源。
2. **stderr 截留尾部 64 KiB**。服务端的报错全写在 stderr，不截留的话，
   调用方只能看到"超时"，看不到原因。
3. **关闭是退让链**：关 stdin 给服务端 500ms 自行退出，超时 SIGTERM，
   再等 `close_timeout_ms`（默认 2s）后 SIGKILL。整个进程组一起杀
   （`detached: true` + `process.kill(-pid)`），否则经 `npx`/`uvx` 启动的
   服务端会留下孤儿。

进程崩溃（stdout EOF）是另一条关闭路径：残余缓冲按"不完整消息"报错，
然后播报 close。等待中的请求由客户端在 close 事件里统一标记失败。

### 1.4 内容映射：五种块折叠成两种

LLM 接口只收文本和图片。`content.ts` 的 `toLlmContent` 把 MCP 的五类内容块
折叠过去：文本、图片原样透传；内嵌文本资源解包成文本，内嵌图片资源解包成
图片；音频、二进制资源、资源链接降级为占位文本。结果没有内容块但带
`structuredContent` 时，把它序列化成 JSON 文本兜底（规范要求服务端自己镜像，
实测有服务端不做）。

### 1.5 分页跟随与两条防线

`listAll` 自动跟随 `nextCursor`，带两条防线：重复 cursor 报错（服务端失控）、
页数到 `MAX_LIST_PAGES`（1000）仍不结束报错（cursor 循环）。部分服务端用
`null` 或空串结束分页，视同没有下一页。

## 2. 本次做了什么

### 2.1 文件映射

| 上游 | Python | 说明 |
|---|---|---|
| `protocol/jsonrpc.ts` | `protocol.py` | 消息对象、形状判定、错误码、四个异常 |
| `protocol/types.ts` | `types.py` | 握手/工具/结果的数据形状 + wire 解析 |
| `protocol/content.ts` | `content.py` | `to_llm_content` 及分派 |
| `transports/transport.ts` | `transports/base.py` | 传输协议、监听器簿记基类 |
| `transports/stdio.ts` | `transports/stdio.py` | 子进程传输 |
| `transports/in-memory.ts` + `testing/index.ts` | `tests/memory_transport.py` | 测试传输对，不进包面 |
| `client.ts` | `client.py` | 客户端全部逻辑 |

包依赖只有 `braid-ai`（`TextContent`/`ImageContent`、`CancelToken`），按 PLAN
要求不依赖 `braid-agent` 与 `braid-coding-agent`。"McpTool → AgentTool" 的适配层
属于使用方，`tests/test_mcp_agent.py` 与 `examples/s19_mcp.py` 各带一份
二十行的实现，上游把等价逻辑放在 coding-agent 的扩展运行时里。

### 2.2 结构性差异：AbortSignal 换成 CancelToken 之后多了一个轮询任务

TS 的 `AbortSignal` 支持被动监听 abort 事件；本仓库的 `CancelToken`
（`braid_ai/cancel.py`）是一个只读标志位，没有回调。每个带取消令牌的请求因此
挂一个 20ms 间隔的轮询观察任务，令牌置位后走与超时相同的 `cancelPending`
路径。代价是取消延迟最高 20ms、每请求多一个任务；收益是与 Harness 其余
部分的取消语义（"取消是数据"）完全一致，S06 的工具取消令牌可以原样传进来。

其余映射都走 PLAN §3.4 的既定路线：`setTimeout` 换 `loop.call_later`，
`EventEmitter` 换显式监听器列表，`Promise` 换 `asyncio.Future`，
`structuredClone` 换 `copy.deepcopy`（内存传输快照消息）。

### 2.3 分页：从 PLAN 的"单页 + TODO"升级为上游的自动跟随

PLAN S19 契约写"先支持单页，分页留 TODO + 测试"。实现按上游契约做了完整
跟随（重复 cursor 报错 + 页数上限 + `null`/`""` 收尾兼容）。这样处理的依据
是 PLAN §2.4 的一致性契约优先于单切片的简化，`listTools` 的外部行为在上游
就是"返回全部工具"，调用方不该感知 cursor。增量约 25 行，有独立测试覆盖
两条防线。

### 2.4 其余取舍

- **resources/prompts API 未做**。PLAN 非目标；`ServerCapabilities` 保留
  原始对象（`raw` 字典），后续要加资源 API 不需要改握手。
- **`send` 的取消检查**在写入前做一次（上游的 sendController 可在写中途
  abort）。asyncio 的 `stdin.write` 同步入缓冲，写中途取消没有意义。
- **错误监听器包了 try/except**（记日志）。上游的 `emitError` 不防护监听器
  异常，一次监听器抛错会顺着调用栈杀死 stdio 的读取任务，连接无声卡死。
- **服务端请求处理器必须是 async**。上游接受同步与 Promise 混合；Python
  侧统一 async 少一条隐式分派路径。

PARITY 记录见 P-75（取消轮询）、P-76（错误监听器防护）、P-77（处理器强制
async）。

## 3. 提炼出的 Agent 知识

1. **id 配对是所有 RPC 客户端的心脏。** 三条结算路径（超时、取消、关闭）
   必须汇合到同一个出口，每条路径都要做"Future 已结算就跳过"的幂等检查。
   漏一条，调用方就永远挂在 `await` 上。测试里最能暴露这类问题的是
   "服务端永不响应"用例：写这条测试之前，超时路径根本没被走到过。
2. **协议错误与工具错误分两层。** JSON-RPC `error`（方法不存在、传输断了）
   抛 `McpError`；工具语义失败（`isError: true`）是正常结果数据。模型两种
   都要能看到，但形态不同，适配层据此决定"抛给循环"还是"写进转录"。
3. **信任边界在映射层止步。** MCP 工具是外部代码，结果内容不可信，但
   `to_llm_content` 原样透传、不做净化。防注入是权限层与提示词层的职责，
   映射层只负责保真。schema 同理：原始 JSON Schema 直接交给 `jsonschema`，
   中间转 pydantic 只会丢字段。
4. **MCP 在 Pi 的架构里是"能力放边缘"的样本。** 内核（Agent 循环）对 MCP
   一无所知，工具经适配层进来后与内建工具完全同构。这就是 PLAN §1.4 机制
   11"扩展边界"的另一半：S18 的钩子让第三方代码介入内核，S19 的适配让外部
   进程变成工具，两者都不修改内核。

## 4. 如何验证

### 4.1 离线契约测试（56 项）

```bash
uv run pytest packages/braid-mcp/tests tests/test_mcp_agent.py -q
```

结果：`56 passed`。分布：

| 文件 | 数量 | 覆盖 |
|---|---|---|
| `test_protocol.py` | 12 | 形状判定、wire 往返、错误码、异常携带 code/data |
| `test_content.py` | 4 | 五类块的映射 golden（对齐上游 content.test.ts） |
| `test_client.py` | 26 | 握手顺序、分页、超时/取消、进度续期、未知 id、关闭广播、roots 应答、畸形消息 |
| `test_stdio.py` | 11 | 真实子进程回环、stderr 截留、进程崩溃、坏行容错、顽固服务端的进程组清理 |
| `tests/test_mcp_agent.py` | 3 | 跨包：MCP 工具经 Agent 循环（faux）的声明、执行、isError 映射 |

fixture 在 `fixtures/mcp/`：`fake_server.py`（echo/add/fail_tool/hang +
`FAKE_MCP_EXIT_ON_CALL` 崩溃开关）、`stubborn_server.py`（忽略 stdin EOF 与
SIGTERM，孵化同样顽固的孙进程）、`garbage_server.py`（先吐一行坏 JSON）。

### 4.2 反向实验：删掉防护，确认测试真的会红

把 `_arm_timeout` 开头"取消旧句柄"的两行短路掉（进度续期退化为叠加定时器），
`test_progress_renews_timeout` 立即失败（`McpTimeoutError`，服务端总时长
80ms 超过 50ms 超时），恢复后回绿。这条防护有真实测试在守。

调试期间还撞上一个真 bug，留作"响应缺失"行为的活证据：测试服务端最初用
`error.message` 取 `McpError` 的消息，Python 异常没有这个属性，错误响应没发
出去，客户端按默认 30 秒超时才失败。表现为"测试突然慢了 30 秒"而不是报错
位置，这正是 1.2 节"漏一条结算路径，调用方就挂在 await 上"的现场版。

### 4.3 离线示例

```bash
uv run python examples/s19_mcp.py
```

七幕演示（握手、列工具、调用、内容映射、协议错误与超时、经 Agent 循环调用、
关闭），15 条检查全部通过。

### 4.4 真实端点实测（DeepSeek，2 次请求，限额 5 次以内）

```bash
uv run --env-file .env pytest tests/test_mcp_live.py -m network -q -s
```

凭证来自工作区 `.env`（`DEEPSEEK_API_KEY`，经 `uv run --env-file .env` 注入
进程环境）。MCP 层的验证（列工具、直调 `add`）打的是本地假服务端，零模型
请求；模型请求只有一轮工具往返：

```text
[live] 模型 deepseek/deepseek-chat，模型请求数 2/3
[live] 工具结果: '764'
[live] 最终回答: '384 加 380 等于 764。'
[live] usage.input: 316 -> 253（第二回合带上了工具结果）
[live] usage.output: 52 -> 10
1 passed in 2.81s
```

两次请求完成闭环：第一次模型按 MCP 的原始 schema 声明发起
`add(a=384, b=380)`；假服务端算出 `764`，经 `to_llm_content` 折成文本进转录；
第二次模型基于工具结果给出回答。`usage.input` 第二回合反而更小（316 → 253），
推测是服务端的缓存与计费口径所致，与本地断言无关，如实记录不断言。

### 4.5 全量验证与静态检查

```bash
uv run pytest -q          # 939 passed, 17 deselected（network 按默认约定跳过）
uv run ruff check .       # All checks passed!
uv run ruff format --check .  # 18 files already formatted
uv run pyright            # 0 errors, 0 warnings, 0 informations
```

### 4.6 尚未覆盖与已知限制

- Streamable HTTP 传输只留了协议接口（`McpTransport`），无实现（PLAN 非目标）。
- `notifications/tools/list_changed` 只有监听器通路，没有"自动重拉工具列表"
  的会话层逻辑（那属于 coding-agent 的 MCP 集成，本仓库未做该集成层）。
- 资源（resources）与提示词（prompts）API 未做。
- 取消令牌的轮询间隔 20ms 是固定值；若将来接入对延迟敏感的场景，需要给
  `CancelToken` 加事件再替换轮询。
