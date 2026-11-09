# 027 — MCP 进产品装配：把外部工具服务器变成"用户能打开的一个开关"

> 对应切片：S25（`plan/2026-10-30-existing-defects.md`）
> 实现：`packages/braid-coding-agent/src/braid_coding_agent/mcp/config.py`（读配置）、
> `mcp/runtime.py`（连接状态机、工具适配、扩展装配）、
> `mcp/__init__.py`（对外面）、
> `packages/braid-coding-agent/src/braid_coding_agent/cli.py:79-90,194-196,732-755,817-828,1008-1010`
> （`--mcp` / `--no-mcp`、连接时机、清理）
> 上游：`pi/packages/coding-agent/src/extensions/mcp/config.ts`（两个配置文件的合并）、
> `extensions/mcp/runtime.ts:139-454`（`McpServerConnection` 的状态机与惰性重连）、
> `extensions/mcp/tools.ts:84-96,180-330`（命名、描述、schema、结果映射）、
> `extensions/mcp/index.ts:370-470,1240-1260`（注册、`session_shutdown`）
> 前置阅读：[021](./021-mcp-client.md)（协议客户端本身）、
> [020](./020-extensions.md)（扩展的注册面与 `session_shutdown`）、
> [014](./014-agent-session-orchestration.md)（工具集合与 `dispose`）

---

## 1. 原项目如何实现

### 1.1 上游把 MCP 做成一个扩展

`pi` 的 MCP 支持整个住在 `coding-agent/src/extensions/mcp/` 里，与用户自己写的
Python/TS 扩展走同一套注册面：`pi.registerTool()` 注册工具，`pi.on("session_shutdown", …)`
关连接。内核（`agent` 包）不知道 MCP 的存在，`mcp` 包也不知道 `AgentTool` 的存在。

这条边界的价值在于**能力可以撤掉**：`/mcp` 里禁用一台服务器，等价于把它的工具从
注册表里拿掉，内核不需要"禁用 MCP"这种特例分支。

```mermaid
flowchart LR
  subgraph 内核
    L[Agent Loop]
    S[AgentSession]
  end
  subgraph 扩展层
    R[ExtensionRunner]
    M[McpRuntime]
  end
  subgraph 外部
    C[McpClient]
    P[子进程服务端]
  end
  S -- "可执行工具集合" --> L
  R -- "register_tool / session_shutdown" --> S
  M -- "activate(api)" --> R
  M -- "call_tool(cancel, timeout)" --> C
  C <-- "JSON-RPC over stdio" --> P
```

### 1.2 配置：两个文件，按名字覆盖

`loadMcpConfig()`（`config.ts:146-166`）读 `~/.braid/agent/mcp.json` 与
`<cwd>/.braid/mcp.json`，形状是其它 MCP 客户端共用的 `mcpServers` 对象。项目条目
**整体替换**同名全局条目；只有 `enabled` / `exposure` / `toolExposure` 三个键可以
单独覆盖（`isOverride`，`config.ts:78-81`）。

读取失败不抛异常：`errors: string[]` 收起来给 `/mcp` 显示，其余条目照常连接
（`readConfigFile`，`config.ts:92-140`）。这个选择与"配置文件写错就该停下"相反，理由是
MCP 是**一批**外部进程，一条写坏不该让其余十九个也用不了。

### 1.3 连接：一台服务器一个状态机，断了就惰性重连

`McpServerConnection`（`runtime.ts:139`）持有 `state`：
`connecting → connected → disconnected / failed / needs-auth → closed`。
两个细节值得抄：

1. **`getClient()` 是惰性的**（`runtime.ts:237-243`）：当前客户端不是 connected 就
   重新 `open()`。REPL 换会话、服务端重启、OAuth 过期都靠这一条兜住，调用方不需要
   "先 ping 一下"。
2. **连接失败不致命**（`connectFailed`，`runtime.ts:409-418`）：状态记 `failed`，
   错误文本拼上服务端的 stderr 尾部（`STDERR_TAIL_CHARS = 2000`），会话继续。

连接成功之后才注册工具（`onTools` 回调 → `registerTools`，`index.ts:387`）。
`tools/list` 只对声明了 `tools` 能力的服务端发（`runtime.ts:381`）：只有
resources/prompts 的服务端会回 `-32601`，问了等于把一台好服务器判成失败。

### 1.4 工具适配：名字、描述、schema、取消

`createMcpToolName`（`tools.ts:84-96`）：`mcp__<server>__<tool>`，非
`[A-Za-z0-9_]` 替换成 `_`，超过 64 字符（各家 Provider 的硬上限）截断加 8 位 sha256
后缀。规范化会让 `a-b` 与 `a_b` 撞名，两个都加哈希后缀。只给后来者加，等于让
"谁拿到短名字"取决于工具列表顺序。

`createMcpToolDefinition`（`tools.ts:312-350`）把 Agent 的 `signal` 直接放进
`McpRequestOptions`：

```ts
const result = await client.callTool(tool.name, params, {
  signal, timeoutMs: options.timeoutMs, onProgress: …
});
```

这一行是整块接线的关键。没有它，Ctrl+C 之后调用方要等满整条请求超时（默认 60 秒），
用户看到的是"这个 CLI 卡住了"。

工具结果走 `convertMcpResult`（`tools.ts:266-300`）：文本超 20KB 掐中间并落盘全文，
二进制资源落盘，`isError` 变成 `isError: true` 的**结果**。

### 1.5 `notifications/tools/list_changed`

服务端可以随时改工具表。上游收到通知就重读 `tools/list`（`runtime.ts:430-444`），
再走一遍 `onTools` → `registerTools`；被撤下的工具以 `exposure: "hidden"` 重新注册
（工具无法真正注销），模型下一次请求看不到它们（`index.ts:456-462`）。

---

## 2. 本次做了什么

### 2.1 文件地图

| 文件 | 职责 | 与上游的对应 |
|---|---|---|
| `mcp/config.py` | 读两个 `mcp.json`、校验条目、展开 `${NAME}`、返回错误列表 | `core/mcp-servers.ts` + `extensions/mcp/config.ts` |
| `mcp/runtime.py` | `McpServerConnection`（连接/重连/刷新）与 `McpRuntime`（扩展：注册工具、`session_shutdown`、状态） | `extensions/mcp/runtime.ts` + `tools.ts` + `index.ts` 的注册部分 |
| `mcp/__init__.py` | 对外面：配置类型、运行时、命名函数 | — |
| `cli.py` | `--mcp NAME` / `--no-mcp`、装配顺序、stderr 诊断、`finally` 清理 | `main.ts` 的 MCP 装载 |
| `modes/repl_commands.py`、`modes/repl.py` | `/mcp` 命令 | `/mcp` 面板（上游是可选列表 UI） |
| `modes/rpc.py` | `mcp_status` 命令 | `rpc-commands.md` 的状态查询 |
| `extensions/api.py` | 新增 `unregister_tool(name)` | 上游用 `exposure: "hidden"` 表达同一件事 |

### 2.2 装配顺序：为什么 MCP 必须在 `--tools` 之前连上

```mermaid
sequenceDiagram
  participant CLI
  participant Config as mcp/config.py
  participant Runtime as McpRuntime
  participant Runner as ExtensionRunner
  participant Session as AgentSession
  CLI->>Config: load_mcp_config(~/.braid/agent, cwd)
  Config-->>CLI: servers + errors（错误写 stderr）
  CLI->>Runtime: McpRuntime(selected, cwd)
  CLI->>Runtime: await connect()（并发，逐台记账）
  Runtime-->>CLI: statuses()（失败只写 stderr）
  CLI->>CLI: --tools 校验（内建名 ∪ mcp 名）
  CLI->>Runtime: set_tool_filter(wanted)
  CLI->>Runner: await load(runtime)
  Runner->>Runtime: activate(api) → register_tool(...) + on("session_shutdown")
  CLI->>Session: AgentSession(...)（_refresh_tools 合并扩展工具）
  Session-->>CLI: 基线里的 toolsAdded 含 mcp__fake__add
```

反过来做（先建会话再连 MCP）会得到两种坏结果：`--tools mcp__fake__add` 被当成
未知工具直接退出；或者工具在第一次请求之后才出现，模型的系统提示词里没有它，
它永远不会被调用。

### 2.3 与上游的四处差异

1. **只支持本地 stdio。** `url` 条目在读配置阶段直接报错。代价：想接 HTTP MCP
   服务器的用户现在没有入口（PARITY P-96）。
2. **没有 `exposure` / `toolExposure`。** 上游四个暴露级别（codemode / deferred /
   direct / hidden）里，本仓库只有"直接声明给模型"这一种，所以这些键被忽略；
   工具被服务端撤下时走 `unregister_tool` 真正移除（PARITY P-97）。
3. **`close()` 之后状态回到 `idle`。** 上游的 `closed` 表示"这台服务器在本
   进程内不再使用"；本仓库的 REPL 有 `/clear`，它会释放旧会话并触发
   `session_shutdown`，之后同一个运行时还要服务新会话。所以 `close()` 杀子进程、
   状态回 `idle`，下一次调用重连（与上游 `getClient()` 的惰性重连同效）。
4. **`enabled: false` 支持，项目条目不支持只覆盖这三个键。** 项目文件里写
   `{"enabled": false}` 会把整条全局条目替换成一条没有 `command` 的条目并报错。
   上游的 override 语义需要 `enabled` 的写入路径（`/mcp` 的启用/禁用），本切片
   没有面板，先不引入半套规则（PARITY P-98）。

### 2.4 工具形状

| 字段 | 取值 | 理由 |
|---|---|---|
| `name` | `mcp__<server>__<tool>`，规范化 + 64 字符上限 + 哈希后缀 | 与上游、Claude Code 同一约定；模型能看出工具来自外部 |
| `label` | `<server>/<tool>` | 给人看；终端渲染用它 |
| `description` | 服务端原文，截到 1024 字符 | 外部服务器可以用十万字描述占满上下文 |
| `parameters` | 服务端 `inputSchema`，缺 `type` 补 `object`、缺 `properties` 补 `{}` | 部分 Provider 拒收没有 `properties` 的对象 schema |
| `execute` | `call_tool(name, args, McpRequestOptions(cancel=signal, timeout_ms=…))` | 取消要真的传下去 |
| 结果 `details` | `{"server": …, "tool": …}` | UI 与日志要能追到来源 |
| 结果 `structured_content` | `CallToolResult.structured_content` | 程序化调用方用它，模型看不到 |
| 结果 `is_error` | `CallToolResult.is_error` | MCP 语义失败是数据 |

### 2.5 状态呈现

- REPL `/mcp`：每台服务器一行 `名字 · 状态 · 工具数 · 最近错误`；
- RPC `mcp_status`：`{"servers": [{name, state, toolCount, tools, error?}]}`；
- 连接失败在 stderr 留一行，退出码不变：少了一批工具，任务本身没失败。

---

## 3. 提炼出的 Agent 知识

### 3.1 "能调用的工具"与"模型知道能调用"是两件事

`AgentSession._effective_tools` 决定**能执行什么**，转录里的系统消息
（`toolsAdded`）决定**模型以为能执行什么**。MCP 第一次接线最容易错的地方就在
这里：工具注册进注册表，但基线已经算好，模型根本不知道它存在。

本切片的装配顺序把这件事变成结构性的：连接在会话创建之前完成，注册在
`PromptBuilder.baseline()` 之前完成。`tests/cli/test_mcp_cli.py` 的第一条用例直接
断言落盘会话的第一条系统消息里有 `mcp__fake__add`，它验证的是"模型看得见"这一侧。

### 3.2 外部工具的取消要穿过三层边界

取消有四条完全不同的实现路径，长度差别巨大：

```mermaid
flowchart TD
  A[用户按 Ctrl+C] --> B[Agent.abort → CancelToken.cancel]
  B --> C{取消怎么到 MCP 请求}
  C -- "丢掉 signal" --> D[等满 60s 请求超时<br/>用户以为卡死]
  C -- "只取消 Task" --> E[CancelledError 穿透<br/>transcript 缺一条结果]
  C -- "传 CancelToken" --> F[20ms 轮询 → McpAbortError<br/>工具结果是 is_error + Aborted]
```

第三条才是对的：取消的产物是一条 `is_error` 的工具结果，由工具结果承载。
`braid_mcp` 的 `CancelToken` 没有回调，只能轮询，代价是 20ms 的检测间隔。
实测取消耗时 21ms（三次取样，见 §4.3）。

反向实验（§4.4）证明这条接线是可测的：把 `cancel=signal` 换成 `cancel=None`，
进程级用例从"1 秒退出"变成"卡满 60 秒"。

### 3.3 生命周期钩子必须按"最坏情况"设计

`session_shutdown` 在本仓库里有三个触发点：print 模式的 `finally`、REPL 的
`/quit`、RPC 的 stdin EOF。MCP 客户端挂在这个钩子上，因为**子进程持有
管道**：父进程退出后，还在等 stdin 的子进程会变成孤儿，`StdioTransport` 的退让链
（stdin → SIGTERM → SIGKILL，整组发送）只有在显式 `close()` 时才跑。

`tests/cli/test_mcp_cli.py::test_sigint_aborts_the_pending_mcp_call` 用 pid 文件
断言"进程没了，子进程也没了"。这条断言比"退出码是 130"更有价值：退出码只说明
CLI 结束了，pid 说明 `dispose → session_shutdown → close` 这条链真的走完了。

### 3.4 外部内容的三个上限

MCP 服务端是不可信输入源。三条上限各自防一种事故：

| 上限 | 值 | 防什么 |
|---|---|---|
| 工具名长度 | 64 字符 | Provider 直接拒收过长工具名，整个请求失败 |
| 工具描述长度 | 1024 字符 | 一台服务器用超长描述占满系统提示词，挤掉项目规则 |
| 单条请求超时 | 默认 60 秒，按服务器可配 | 无响应的服务端把整个 run 挂死 |

工具**结果**的长度上限本切片没有做（上游有 20KB 掐中间 + 落盘全文，见 P-100）。
它是下一个值得补的点：一条 100KB 的工具结果会把上下文一次性推过压缩阈值。

### 3.5 失败隔离的粒度是"一台服务器"

三类失败各归各的：

- **配置写错**：那条条目不生效，stderr 一行，其余条目正常；
- **连不上**：状态 `failed` + 原因，工具不存在，会话照跑；
- **调用失败**：`is_error` 工具结果进转录，模型看得到"为什么失败"，循环继续
  （与 008 的结论一致：工具失败是消息）。

唯一不隔离的是 `--mcp` 指名了一台不存在的服务器：用户明确要的东西给不出来，
退出码 1 比"静默少一批工具"清楚。

---

## 4. 如何验证

### 4.1 离线：包级契约

```bash
uv run pytest packages/braid-coding-agent/tests/mcp -q
```

覆盖：配置解析（15 条）、运行时（19 条）。其中：

- `test_long_descriptions_are_cut_to_the_limit`：4000 字描述 → 1024 + `…`；
- `test_cancel_returns_aborted_within_100ms`：`hang` 工具 + 20ms 后取消，
  断言 `McpAbortError` 且总耗时 < 100ms；
- `test_list_changed_refreshes_the_registered_tools`：服务端把工具表换成
  `["add"]` 后，`echo` 从注册表消失；
- `test_list_changed_reaches_the_model_on_the_next_request`：同一次变化在下一条
  系统消息里变成 `toolsRemoved`（运行时层与循环层的接缝）；
- `test_dispose_shuts_down_the_mcp_child_process`：真实 `AgentSession.dispose()`
  之后，子进程 pid 不再存活。

### 4.2 进程级：CLI 端到端

```bash
uv run pytest tests/cli/test_mcp_cli.py -q
```

14 条用例，全部跑真实子进程（`fixtures/mcp/fake_server.py`）：

| 用例 | 断言的核心事实 |
|---|---|
| `test_mcp_tools_are_declared_and_callable` | 会话文件 `toolsAdded` 含 `mcp__fake__add`；事件流工具结果 "7" |
| `test_tool_description_reaches_the_system_prompt` | `tools` 节里有工具名与"两数相加" |
| `test_no_mcp_flag_leaves_the_tool_unavailable` | `--no-mcp` 时调用得到 `not found` |
| `test_mcp_flag_selects_only_the_named_server` | 未被选中的服务器不被连接 |
| `test_tools_whitelist_can_include_mcp_names` | `--tools read,mcp__fake__add` 仍能调用 |
| `test_tools_whitelist_drops_mcp_tools_not_listed` | `--tools read` 时该工具不注册 |
| `test_unknown_mcp_name_is_a_cli_error` | 退出码 1，错误文本列出可用名字 |
| `test_broken_config_is_reported_and_the_run_continues` | 坏 JSON 只影响 MCP |
| `test_unreachable_server_is_reported_without_stopping_the_run` | 连接失败写 stderr，任务正常完成 |
| `test_sigint_aborts_the_pending_mcp_call` | 退出码 130、`Aborted` 结果、子进程消失 |
| `test_repl_mcp_command_lists_servers` | `/mcp` 输出状态与工具数 |
| `test_repl_clear_reconnects_the_mcp_server` | `/clear` 关掉的连接在下一次调用时自己连回来 |
| `test_repl_mcp_command_without_servers_explains_where_to_configure` | 没配置时给出配置位置 |
| `test_rpc_mcp_status_reports_state_and_tool_count` | `mcp_status` 的 wire 字段 |

### 4.3 真实端点

```bash
uv run --env-file .env pytest tests/cli/test_mcp_cli_live.py -m network -q -s
```

一次进程、两次模型请求。断言的是"真实模型自己决定调用"，没有 faux 脚本：

```text
[live] MCP 工具往返 runs=1 stops=stop input=156 output=11
[live] 回答：3 加 4 的结果是 7。
1 passed in 2.00s
```

同一提示单跑一次 CLI（`--mode json`，只看两条助手消息的用量）：

```text
toolUse {'input': 6446, 'output': 57, 'cacheRead': 256, ...}  ['mcp__fake__add']
TOOL mcp__fake__add [{'type': 'text', 'text': '7'}] False
stop    {'input': 244, 'output': 11, 'cacheRead': 6528, ...}  ['3 加 4 的结果是 7。']
```

第一次请求 6446 个输入 token：系统提示词、七个内建工具与四个 MCP 工具的声明都在里面，
所以模型能按名字 `mcp__fake__add` 直接调用；第二次请求命中前缀缓存（`cacheRead`
6528），只补了 244 个新 token。

取消耗时（本地一次性测量：建连接、调 `hang`、20ms 后 `CancelToken.cancel`，三次取样）：
`21ms / 21ms / 21ms`，异常类型 `McpAbortError`。轮询间隔是 20ms，其余是一次事件
循环调度。

### 4.4 反向实验

| 改动 | 变红的用例 | 现象 |
|---|---|---|
| `McpRequestOptions(cancel=signal)` → `cancel=None` | `test_cancel_returns_aborted_within_100ms`、`test_sigint_aborts_the_pending_mcp_call` | 前者得到 `McpTimeoutError`（5 秒后），后者进程卡满 60 秒，`wait(timeout=30)` 直接超时 |
| 删掉 `api.on("session_shutdown", …)` | `test_dispose_shuts_down_the_mcp_child_process` | `dispose()` 之后子进程仍然存活 |
| 删掉 `client.on_notification(TOOLS_LIST_CHANGED, …)` | `test_list_changed_refreshes_the_registered_tools` | 工具表停在连接时的那份 |
| 把 `api.unregister_tool(name)` 换成空操作 | `test_list_changed_refreshes_the_registered_tools`、`test_list_changed_reaches_the_model_on_the_next_request` | 注册表里仍有 `echo`，下一条系统消息的 `toolsRemoved` 是空列表 |

### 4.5 已知限制

- 没有 `resources` / `prompts` / `sampling`：只有 `tools`；
- 没有 `url` 传输与 OAuth（P-96），配置里写 `url` 会报错；
- 工具结果没有长度上限（§3.4）；
- 服务端 `instructions` 读进来了（`connection.instructions`）但没有进提示词，
  上游把它作为命名空间的说明放在 `mcp_servers` 节（P-99）；
- 没有 `/mcp` 的启用/禁用/重连动作，只有只读状态；重连靠"下一次调用"隐式发生。
