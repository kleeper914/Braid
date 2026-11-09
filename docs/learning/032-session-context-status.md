# 032 — 上下文占用与会话状态：把"模型为什么变慢"变成可读的数字

> 对应切片：S27（`plan/2026-10-30-existing-defects.md`）
> 实现：`packages/braid-coding-agent/src/braid_coding_agent/session/status.py`（数据结构与 wire）、
> `session/agent_session.py`（`context_status()`、`ContextWarningEvent`、`AgentSettledEvent.usage`）、
> `modes/repl_commands.py` 与 `modes/repl.py`（`/status`、`/context`、TTY 状态行）、
> `render/stream.py`（状态行与提示渲染）、`modes/rpc.py`（`get_state` 四组新字段）、
> `modes/json_mode.py`（`agent_settled.usage`、`context_warning`）
> 上游：`pi/packages/coding-agent/src/core/slash-commands.ts:19-44`、
> `src/modes/interactive/interactive-mode.ts:3156-3219,6689-6768`、
> `src/modes/interactive/components/footer.ts:25,62,102-155,157-212`、
> `src/core/agent-session.ts:4243-4295,4297-4340`、
> `src/core/usage-totals.ts:4-10,27,63-99`、
> `src/core/extensions/types.ts:306-312`、
> `src/modes/rpc/rpc-types.ts:59,96-109,197`、`src/modes/rpc/rpc-mode.ts:448-464,593-595`、
> `docs/rpc-commands.md:526-567`、`src/core/compaction/compaction.ts:120-130,267-270`
> 外部事实：Claude Code 状态栏文档（`https://code.claude.com/docs/en/statusline`）、
> Codex CLI 命令参考中关于 `/status` 与 `tui.status_line` 的说明（检索日期 2026-11-08）
> 前置阅读：[014](./014-agent-session-orchestration.md)（会话对象与事件）、
> [017](./017-compaction.md)（上下文估算与压缩阈值）、
> [018](./018-repl-interactive.md)（行式 REPL 的三层边界）、
> [019](./019-rpc-mode.md)（RPC 协议）

---

## 1. 上游与成熟工具怎样呈现会话状态

### 1.1 Pi：`/session` 给详单，footer 给常驻数字

`BUILTIN_SLASH_COMMANDS`（`core/slash-commands.ts:19-44`）没有 `/status`、`/context`、
`/cost`。承担"状态呈现"的是 `/session`（第 31 行，说明文字 *Show session info and stats*）与
`/compact`。分发写在 `setupEditorSubmitHandler()` 的一串 `if`（`interactive-mode.ts:3156-3219`），
`/session` 分支在 3215 行调用 `handleSessionCommand()`（`:6689-6768`）。

`handleSessionCommand()` 读两份数据：`session.getSessionStats()` 与
`getUsageCostBreakdown(entries)`，输出消息数、Tokens（Input/Cached/Uncached/Output/Total）、
Cache Warming、`Total: $x.xxx`，再按 `provider/model` 分组列出各段费用。
`getSessionStats()` 定义在 `core/agent-session.ts:4243-4295`，返回类型 `SessionStats`
（`:342-360`）含 `tokens{input,output,cacheRead,cacheWrite,total}`、`cost` 与
`contextUsage`。它的注释写明遍历**全部** entries，包括被压缩掉的历史，理由是这些数字要
反映"实际被计费的全部历史"。累加逻辑在 `core/usage-totals.ts:4-10,27`，按模型分组的
费用分解在同文件 `:63-99`。

上下文占用单独算。`getContextUsage()`（`agent-session.ts:4297-4340`）取当前模型的
`contextWindow`，对 `buildSessionProjection()` 的结果调 `estimateProjectedContextTokens()`，
返回 `{tokens, contextWindow, percent}`（`core/extensions/types.ts:306-312`）。压缩之后
还没有新的助手 usage 时，`tokens` 与 `percent` 都是 `null`，界面显示 `?`。

常驻数字在 `FooterComponent`（`modes/interactive/components/footer.ts:62`）。`render()`
（`:157-212`）拼出 `↑input ↓output R cacheRead W cacheWrite CHxx.x%`、`$cost` 与
`xx.x%/窗口 (auto)`；`percent > 90` 用 error 色、`> 70` 用 warning 色（`:205-211`）。
`getSessionStats()`（footer 的同名方法，`:102-155`）按 `sessionId/leafId/entryCount` 缓存，
避免每次重画都遍历整棵树。

RPC 侧分成两条命令。`RpcSessionState`（`rpc-types.ts:96-109`）只有模型、思考级别、
运行状态、队列数量、消息数量、会话文件等字段，`get_state`（`rpc-mode.ts:448-464`）照它
构造。用量与上下文放在单独的 `get_session_stats`（`rpc-types.ts:59,197`；
`rpc-mode.ts:593-595`），文档 `docs/rpc-commands.md:526-567` 说明了
`tokens` / `cost` / `contextUsage{tokens,contextWindow,percent}` 的形状，以及压缩后
`tokens` 为 `null` 的情形。

```mermaid
flowchart LR
  E[(SessionManager<br>全部 entries)] --> ST[getSessionStats<br>累计账单]
  P[buildSessionProjection] --> CU[getContextUsage<br>当前占用]
  ST --> CMD[/session 命令<br>详单/]
  CU --> FT[FooterComponent<br>常驻百分比/]
  ST --> RPC1[get_session_stats]
  CU --> RPC1
  FT --> COLOR[&gt;70 warning<br>&gt;90 error]
```

### 1.2 Claude Code：诊断、账单、常驻显示三条通道

Claude Code 把三类信息拆成三个入口。`/context` 画出上下文窗口的彩色网格，并按类别
（系统提示、系统工具、MCP 工具、记忆文件、消息、空闲）列出占用；`/cost`（与 `/usage`、
`/tokens` 同为累计账单入口）给出本次会话的 token 与花费；`statusLine` 是用户自己配置的
脚本，Claude Code 通过 stdin 把会话 JSON 交给它，字段里有
`context_window.used_percentage` 与 `cost.total_cost_usd`。官方状态栏文档明确写出
"Want to monitor context window usage as you work"与"Need to track session costs"是
两个并列的用途。

自动压缩的触发线也进入了界面。`/context` 网格里标出 Autocompact Buffer，那是留给
当前回答的预留空间；接近上限时输入框上方会显示 `X% until auto-compact`（开启自动
压缩）或 `Context low (X% remaining) - Run /compact`（关闭时）。官方状态栏文档还
给出 `context_window.remaining_percentage`，把剩余比例直接交给用户脚本。

### 1.3 Codex CLI：`/status` 一屏给全，footer 给一个百分比

Codex CLI 的 `/status` 显示当前模型、审批策略、可写目录、token 用量与剩余上下文容量，
其中上下文行形如 `82% left (60K used / 272K)`。`/usage` 单独查账号侧的日/周用量。
`/statusline` 交互式挑选 footer 字段，可选 `context-remaining`、`context-used`、
`context-window-size`、`used-tokens`，配置落在 `tui.status_line`。自动压缩阈值取
"窗口的 90%"与 `model_auto_compact_token_limit` 里较小的那个，因此用户调低阈值可以提前
压缩，调高则受 90% 上限约束。

### 1.4 三条共同点

| 共同点 | Pi | Claude Code | Codex CLI | 本切片 |
|---|---|---|---|---|
| 当前占用与累计账单分开 | footer 与 `/session` | `/context` 与 `/cost` | `/status` 里的两行与 `/usage` | `/context` 与 `/status` 的账单段 |
| 常驻数字与按需详单分层 | footer 百分比 / `/session` 详单 | statusline / `/context` 网格 | footer 百分比 / `/status` 面板 | TTY 状态行 / `/status`、`/context` |
| 接近压缩给出"还剩多少" | 只有 70/90 颜色，没有数值 | `X% until auto-compact` | `82% context left` | `context_warning` 事件给剩余 token 与比例 |

三处成熟实现都把"现在装了多少"与"一共花了多少"当成两个量。原因在账单结构里：
上下文每轮重发，累计用量只增不减；压缩之后前者会大幅下降，后者不动。Pi 的 footer 用
`estimateProjectedContextTokens()`（usage 为主、字符估算补尾），Codex 的 `used-tokens`
取会话累计，Claude Code 的状态栏脚本也要自己去转录里读最后一条 assistant 的 usage。

"距离自动压缩还剩多少"在三家里有两种口径：Claude Code 用预留 token 算出触发线后报
百分比，Codex 报窗口剩余百分比，Pi 只做颜色分级。缺陷计划 S27 第 6 条要求"压缩阈值
剩余不足 20% 时发出提示事件"，这是 Python 侧新增能力，上游没有现成实现可照搬。

---

## 2. 本次做了什么

### 2.1 数据结构与取数入口

新增 `session/status.py`，放两个 frozen dataclass 与五个 wire 函数：

- `SessionTotals`：整段会话的累计用量（input / output / cacheRead / cacheWrite /
  totalTokens）与五档费用。`from_entries()` 遍历 `SessionManager.get_entries()`，计入
  助手消息、压缩摘要、分支摘要与 `usage` 条目（缓存预热），  跳过工具结果里内联的
  usage。后者属于工具内部调用，并进主对话会让"这次对话花了多少"失去意义。
- `ContextStatus`：模型、窗口、`usageTokens` / `trailingTokens` / `tokens` / `percent`、
  压缩开关与三个阈值数字、累计用量、工具名列表、队列长度。
- `usage_wire` / `cost_wire` / `context_wire` / `tools_wire` / `status_wire_parts`：
  一处定义形状，RPC 与 JSON 共用。

取数集中在 `AgentSession.context_status()`。只有会话对象同时持有模型目录、会话树、
压缩设置、工具表与待注入队列；把取数放进 `status.py` 会让两个模块互相依赖。

```mermaid
flowchart TB
  M[agent.state.model<br>context_window] --> CS[AgentSession.context_status]
  PR[SessionManager.build_projection<br>+ get_branch] --> EST[estimate_projected_context_tokens]
  EST --> CS
  SET[compaction_settings<br>reserve_tokens] --> CS
  EN[SessionManager.get_entries] --> TOT[SessionTotals.from_entries]
  TOT --> CS
  TL[_effective_tools] --> CS
  Q[steering + follow_up] --> CS
  CS --> REPL[/status /context/]
  CS --> RPCW[get_state 四组字段]
  CS --> SETTLE[agent_settled.usage]
  CS --> WARN[context_warning 事件]
```

### 2.2 上下文体积与压缩阈值

体积沿用压缩模块已有的 `estimate_projected_context_tokens(projection, branch)`
（`compaction/prepare.py:237-279`）。它比 `estimate_context_tokens()` 多一层校正：最后一条
自报 usage 对应的条目若比最近的 `context_edit` / `compaction` 旧，那份 usage 描述的是
"编辑前的世界"，于是退回纯字符估算。状态查询与压缩触发因此共用同一个数字，不会出现
"界面说还剩很多、系统已经在压缩"的分歧。

阈值口径与 `should_compact()`（`compaction/tokens.py:197-205`）保持一致：

```text
threshold        = max(context_window - reserve_tokens, 0)
remaining_tokens = threshold - tokens
near_limit       = threshold > 0 且 remaining_tokens <= threshold × 0.2
```

`remaining_tokens` 允许为负，表示上下文已经越过触发线。`near_limit` 的分母是触发线
而不是整个窗口，回答的是"离下一次压缩还有多少可用空间"。自动压缩关闭时三个数字全是
`None`，wire 里写成 JSON `null`；界面直接写"自动压缩：关"，不显示一条不存在的触发线。

### 2.3 累计账单的两个口径

仓库里原本有 `SessionUsage`（`agent_session.py:184-212`），由 `SessionRecorder` 在
`message_end` 上累加。它只覆盖本进程，恢复出来的历史会凭空消失。S27 没有改它，
新增的 `SessionTotals` 遍历会话树的全部条目，与 Pi 的 `getSessionStats()` 同口径。
两个数字各有用途：前者回答"这次进程记了多少"，后者回答"这段会话一共花了多少"。
`/status`、`get_state` 与 `agent_settled` 用的都是后者。

`total_tokens` 为 0 时按四个分量相加补齐（Provider 不填这个字段时的常见情形），
算法与 `calculate_context_tokens()` 一致。

### 2.4 五处呈现

| 位置 | 改动 | 形状 |
|---|---|---|
| REPL | `SPECS` 增加 `/status`、`/context`，别名 `ctx` | `/status` 给模型、思考、运行、转录、会话路径、三行上下文、累计用量、费用、工具；`/context` 只给三行上下文 |
| REPL 状态行 | `StreamRenderer.status_line()`，`message_end` 后输出 | `faux/faux-1 · 1234/128000 · $0.0000`，只在 TTY |
| RPC | `RpcServer._state()` 末尾 `update(status_wire_parts(...))` | `usage` / `context` / `cost` / `tools`，既有字段一个不少 |
| JSON | `AgentSettledEvent.usage` 序列化 | `agent_settled.usage` 是整段会话累计，客户端不必自己累加 `message_end` |
| 事件 | 新增 `ContextWarningEvent` | REPL 打印 `[注意] …`，JSON/RPC 事件流带 `tokens` / `threshold` / `remainingTokens` / `remainingPercent` |

行式 REPL 没有上游 footer 那样的固定区域。状态行与工具状态行共用屏幕最后一行，
所以 `status_line()` 写成一条**已经收尾的普通行**（先 `_close_status()`，再写一行带换行
的文本），由 `message_end` 触发，不与流式文本、工具状态或命令输出争同一行。非 TTY 时
整行省略，管道消费者拿到的是回答本身。`Repl._on_event()` 先调 `renderer.handle(event)`
收尾流式文本，再补状态行；顺序反过来会把状态行插进半句回答里。

### 2.5 提示事件的边沿触发

`_dispatch_context_warning()` 在 `_run` 的 `finally` 里跑，位置在
`completion_evidence` 之后、`agent_settled` 之前。同一份 `ContextStatus` 同时喂给提示
判定与收尾事件，避免重复遍历会话树。判定用 `self._context_warned` 做状态边沿：连续
两次 run 都接近时只在第一次发；压缩之后剩余空间恢复，标记复位，再接近时还能发一次。
事件只播报事实，压缩设置、阈值与触发时机全部留在 `CompactionSettings` 里。

```mermaid
sequenceDiagram
  participant U as 用户
  participant S as AgentSession
  participant L as 订阅者（REPL/JSON/RPC）
  U->>S: prompt(文本)
  S->>S: Agent 循环 + 落盘
  S->>S: context_status() 取快照
  alt 剩余空间跌破触发线的 20% 且此前未告警
    S->>L: context_warning(剩余 token / 比例)
  end
  S->>L: agent_settled(aborted, usage=累计账单)
```

---

## 3. 提炼出的 Agent 知识

### 3.1 "上下文占用"与"会话账单"是两个状态量

上下文占用是**下一次请求会发送多少**，每轮重发、压缩后下降；累计账单是**已经付了多少**，
只增不减。两者混在一个数字里，用户就无法解释"为什么压缩之后总费用还在涨"。三处成熟
实现都把它们分开呈现，本切片的 `/status` 也把"占用"与"累计用量"写成两行。这个划分
决定了数据结构：`ContextStatus` 里的 `tokens` 来自投影估算，`totals` 来自条目遍历，
两条取数路径互不复用。

### 3.2 状态呈现必须读投影，不能读内存转录

`agent.state.messages` 是"这次进程正在用的转录"，会话文件里的 `context_edit`、
压缩条目、分支切换都通过投影生效。压缩之后内存转录会被 `_refresh_finalized_context()`
覆盖，但跨进程恢复时它又是从投影重建的。用同一份 `estimate_projected_context_tokens()`
同时服务压缩触发与状态查询，是让"显示"与"行为"不分叉的关键。上游
`getContextUsage()` 走 `buildSessionProjection()` 也是这个理由。

### 3.3 常驻显示受终端能力约束

全屏 TUI 能把 footer 钉在固定的最后一行，行式 REPL 做不到：任何一次 `write` 都可能
接在那行后面。本切片把状态行退化成"每轮一条收尾行"，并把非 TTY 的输出整行省略。
协议通道（stdout 是 JSONL）尤其不能被状态行污染。`print_mode` 的既有纪律在这里同样
适用。可迁移的判断是：状态行的实现形态由渲染层的能力决定，数据接口
（`context_status()`）与它解耦。

### 3.4 提示事件按状态边沿发

"剩余不足 20%"是一个持续成立的条件。按条件发事件会让每一轮、每一次工具结果都刷一条
提示，把警告变成噪音。按"从不告警变成告警"的边沿发，并在条件解除时复位，既保留一次
有效提醒，也允许压缩之后再次提醒。S24 的完成证据追问用同样的"只问一次"规则，
两处都属于同一类护栏：提示本身也要有上界。

### 3.5 常见陷阱

- **拿 `SessionRecorder.usage` 当会话账单**：恢复会话后数字归零，用户看到"昨天白跑了"。
- **阈值按窗口百分比算**：`window=1M`、`reserve=384K` 的模型，触发线远低于窗口，
  按窗口算出的"还剩多少"会严重高估。
- **`total_tokens` 为 0 时直接当 0**：部分 Provider 只填四个分量，账单会少一截。
- **状态行抢同一行**：工具状态行、流式半行、命令输出都在屏幕最后一行，写入顺序
  错了会把状态文本并进模型回答。
- **把工具结果内联的 usage 并进主对话**：工具内部调用模型的账单会混进"这次对话花了多少"。

---

## 4. 与 Pi 的差异及取舍

| 编号 | 差异 | 理由与代价 |
|---|---|---|
| P-116 | 上游用 `/session` + footer + `get_session_stats` 三处承载，本仓库用 `/status` + `/context` + TTY 状态行 + `get_state` 四组字段 | 缺陷计划要求 `/status` 与 `/context` 两个入口、`get_state` 保持既有字段并扩展。合并之后一次查询就能拿到模型、上下文与账单。代价：与上游 RPC 客户端的 `get_session_stats` 命令不通用 |
| P-117 | 压缩阈值与剩余空间进界面；上游 footer 只显示 `percent/window (auto)` | 用户要判断"是否即将压缩"，百分比对得上窗口也对不上触发线（预留可能占窗口三成）。代价：多两个数字要解释 |
| P-118 | 上游压缩后若无新的助手 usage，`tokens` 与 `percent` 为 `null`；本仓库退回纯字符估算，始终给数值 | `estimate_projected_context_tokens()` 已经有这层校正，压缩触发走的是同一条路径。代价：压缩刚结束时显示的数字偏高，会高估占用 |
| P-119 | 新增 `context_warning` 事件；上游只有 footer 的 70/90 颜色分级 | 事件能进 JSON/RPC 协议，程序化客户端可以据此提示；颜色做不到。代价：阈值 20% 是 Python 侧自定值，与 Claude Code 的 13K buffer、Codex 的 90% 上限都不同 |
| P-120 | TTY 状态行是每轮 `message_end` 后的一行，非 TTY 整行省略；上游是常驻 footer | 行式 REPL 没有固定区域，状态行与工具状态行会争同一行。代价：终端上会多出一行，交互画面不如全屏 TUI 稳定 |
| P-121 | `agent_settled` 带整段会话的累计 usage；上游该事件只有 `aborted` | 客户端不必自己累加 `message_end`，与 RPC `get_state.usage` 取同一份快照。代价：事件体积多了五个整数，长会话里每条收尾事件都要算一次条目遍历 |

---

## 5. 如何验证

本阶段离线测试（80 条，包含库层、命令解析、渲染、REPL 进程、RPC 与 JSON 进程）：

```bash
TMPDIR=/Users/roy/Workspace/ppi-tmp/sandbox uv run pytest -q \
  packages/braid-coding-agent/tests/session/test_context_status.py \
  packages/braid-coding-agent/tests/repl/test_commands.py \
  packages/braid-coding-agent/tests/repl/test_render.py \
  tests/cli/test_session_status.py \
  tests/cli/test_session_status_protocol.py
```

```text
80 passed in 2.74s
```

覆盖的四条验收：两次 faux 请求后 `/status` 的累计用量与会话文件里逐条助手 usage
相等（`test_status_matches_the_usage_written_into_the_session_file`）；预置 60k token
上下文后 `/context` 给出 `触发线 111616 tokens · 剩余 51616 tokens`
（`test_60k_context_shows_the_threshold_and_the_remaining_space`）；
`get_state` 四组字段的键与值类型固定且两轮之后账单累加
（`test_get_state_fields_are_type_stable_and_accumulate`）；非 TTY 输出没有 `\x1b`、
`\r`，也没有只在 TTY 出现的状态行（`test_non_tty_output_has_no_ansi_and_no_status_line`）。

`context_warning` 的真实路径也走通了：预置一份 40 万字符的历史，faux 下一轮自报约
10 万 input token，剩余空间跌破触发线的 20%，终端出现
`[注意] 上下文接近自动压缩 … 距触发线 111616`
（`test_context_warning_is_printed_when_the_threshold_is_near`）。

全量测试与完整验证：

```bash
TMPDIR=/Users/roy/Workspace/ppi-tmp/sandbox uv run pytest -q
TMPDIR=/Users/roy/Workspace/ppi-tmp/sandbox make verify
```

```text
uv run ruff check .             All checks passed!
uv run ruff format --check .    227 files already formatted
uv run pyright                  0 errors, 0 warnings, 0 informations
uv run pytest -q                1263 passed, 34 deselected in 44.33s
```

`TMPDIR` 指向工作区同级的临时根：沙箱拦截系统临时目录里 `pytest-of-root` 的创建，
而临时目录落在项目内部时 `load_project_context_files` 会沿父目录读到工作区的
`AGENTS.md`，让 7 条上下文文件用例拿到多余的输入。同一个临时根只能跑一次，
pytest 再次创建已存在的 `pytest-of-unknown` 目录时沙箱会回 `FileExistsError`，
所以全量测试与 `make verify` 各用一个新建的目录。

真实端点实测（`.env` 里的 DeepSeek 密钥，3 次请求，硬上限 5）：

```bash
uv run --env-file .env pytest tests/cli/test_session_status_live.py -m network -q -s
```

```text
[live] JSON requests=2 input=2025 output=120 cacheRead=1792 total=3937 two_round_inputs=[1886, 139]
[live] RPC requests=3 input=221 output=63 cacheRead=1664 cost=$0.000076 context=1948/1048576 threshold=1032192
2 passed in 4.53s
```

第一条证明 `agent_settled.usage` 与两条 `message_end` 的服务端计数逐项相等，第二轮
`input=139` 与首轮 `input=1886` 的差额来自前缀缓存（`cacheRead=1792`）。第二条证明
`get_state` 的数字来自真实账单：`contextWindow=1048576`、`threshold=1032192`
正好是窗口减去 16384 预留，`cost.total=$0.000076`，`tokens=1948` 等于
`usageTokens + trailingTokens`。

图谱同步：

```bash
graphify update .                         # 复现 [Errno 17] EEXIST
graphify extract . --code-only            # 6362 nodes, 19283 edges
python3 ~/.workbuddy/skills/graphify-codebase/scripts/graph_status.py "$PWD"
```

```text
code_files_newer_than_graph: 0
fresh: yes
```

### 尚未覆盖与已知限制

- `PromptToolkitInput` 的真实交互终端没有专门测过。测试用管道驱动 REPL，状态行的
  TTY 行为由 `StreamRenderer(live=True)` 的单元用例固定；真实终端里光标与提示符的
  相对位置仍需人工观察。
- 上下文体积是混合估算：最后一条助手消息之前按 Provider 自报，之后按 `chars/4`
  保守估算。中文内容会高估，压缩刚结束时因为退回纯字符估算会偏高。真实精确的
  占用只有服务端能给。
- `cost` 完全依赖 Provider 在 `usage.cost` 里填的金额。faux 全填 0，因此离线测试里的
  费用恒为 `$0.0000`；真实端点实测拿到了 `$0.000076`。
- `context_warning` 的 20% 是本仓库自定值，没有做可配置化；`--no-session` 的单发
  print 模式不启用压缩，因此不会发这条事件。
- `get_state` 的四组新字段是本仓库协议，上游客户端按 `get_session_stats` 解析的
  代码需要改写。
