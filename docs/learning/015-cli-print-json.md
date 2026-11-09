# 015 — CLI：print 与 JSON 模式，把库变成进程

对应切片 **S13**（PLAN §5 P4）。上游参照：

- `pi/packages/coding-agent/src/cli/args.ts` — 参数解析与帮助文本
- `pi/packages/coding-agent/src/modes/print-mode.ts` — 单发模式的运行骨架
- `pi/packages/coding-agent/src/modes/json-event.ts` — 事件 → wire 形状
- `pi/packages/coding-agent/docs/json.md` — JSON 协议规范（官方文档，权威）

Python 侧交付三个文件：

| 上游 | Python | 职责 |
|---|---|---|
| `cli/args.ts` + `main.ts` | `braid_coding_agent/cli.py` | 参数解析、装配、SIGINT |
| `modes/print-mode.ts` | `braid_coding_agent/modes/print_mode.py` | 订阅、发提示、输出与退出码 |
| `modes/json-event.ts` | `braid_coding_agent/modes/json_mode.py` | `SessionEvent` → JSONL wire dict |

---

## 1. 原项目如何实现

### 1.1 两个模式，一条骨架

`print-mode.ts` 的 `runPrintMode(runtimeHost, options)` 同时服务两种输出：

```mermaid
flowchart TD
    A[runPrintMode] --> B{mode?}
    B -->|json| C["第一行: session header<br/>getHeader() 非空才发"]
    C --> D[订阅 session 事件<br/>JSON.stringify&#40;toJsonEvent&#41; 逐行写 stdout]
    B -->|text| E[不订阅，静默执行]
    D --> F[await session.prompt&#40;...&#41;<br/>initialMessage 先发，messages 逐条]
    E --> F
    F --> G{mode?}
    G -->|text| H[读转录最后一条助手消息<br/>stopReason=error/aborted → stderr + 1<br/>length → stderr 告警 + 1<br/>正常 → 文本块逐行 stdout]
    G -->|json| I[事件已在执行中流完]
    H --> J[finally: dispose + flush<br/>返回 exitCode]
    I --> J
```

三条设计决定值得注意：

1. **订阅先于 prompt**。`rebindSession()` 在发第一条消息之前把事件监听挂上，
   所以 JSON 模式的第一条 `message_start`（用户消息）一定出现在流里。
2. **header 只在有会话文件时发**。`getHeader()` 对内存会话（`inMemory()` 走
   `newSession()`）同样返回头——头是内存里 `fileEntries` 的第一条，只是不落盘。
   这一点容易想错：`--no-session` 的 JSON 流**有** header。
3. **错误是退出码而不是异常**。`prompt` 抛出的任何异常在 `catch` 里写成
   stderr 一行、退出码 1；`stopReason` 为 `error`/`aborted`/`length` 的助手消息
   走同样路径。进程的"失败"只有一种表达：非零退出码 + stderr。

### 1.2 json-event.ts：只裁 `message_update`

`toJsonEvent` 对所有事件直通，唯独 `message_update` 重建为三个字段：

```typescript
{ type: "message_update", usage: event.message.usage, assistantMessageEvent: toJsonAssistantMessageEvent(...) }
```

嵌套的 provider 事件剥掉 `partial`（体积随流增长的累积快照），唯独
`toolcall_start` 特判——从 `partial.content[contentIndex]` 把 `id` 与 `toolName`
提到顶层，消费方才有工具生命周期的关联键。两种坏输入显式抛异常：
`message.role !== "assistant"`、toolcall 位置上内容块类型不对。

docs/json.md 里给了协议的完整事件表。设计动机写在函数 docstring：
流体积要保持线性——`message_start` 给初始消息、delta 负责构建、`message_end`
给权威终态，中间任何一点携带累积快照都会让 O(delta) 的流变成 O(轮数²)。

### 1.3 args.ts：手写单遍扫描

三十多个 flag 逐个 `else if`，三条 argparse 给不了的行为藏在细节里：

- `-p` **吞掉**紧随其后的位置参数作提示（`-p "hello"` 一条命令完成单发）；
- `--` 之后全部按位置参数处理（支持以 `-` 开头的提示文本）；
- `@` 前缀收集 `fileArgs`；未知 `--flag=value` 收进 `unknownFlags` 交给扩展。

## 2. 本次做了什么

### 2.1 文件映射与实现选择

- **`json_mode.py` 是纯函数模块**：`session_event_to_wire(SessionEvent) -> dict`
  与 `session_header_to_wire(SessionManager) -> dict | None`，不碰 I/O。这样
  S17 的 RPC 可以直接复用（RPC 用同一套事件形状、没有 header）。字段名转
  camelCase（`toolCallId`/`toolResults`/`contentIndex`…），与会话文件 wire 格式
  与上游 JSON 协议逐字段对齐；消息序列化直接走 `braid_ai.wire.message_to_wire`，
  `ToolCall` 单块的 wire 用"包一条单块助手消息"借道同一路径生成，保证 JSON 模式
  与会话文件对同一调用的编码永远一致。
- **`print_mode.py` 收敛为三件事**：订阅、逐条 prompt、输出与退出码。
  上游的扩展绑定（`bindExtensions`）、`AgentSessionRuntime`、SIGTERM 143 都不在
  本切片（S18/S16）；上游的 `output-guard` 背压包在 Python 里由
  `print(..., flush=True)` 的阻塞写天然形成——管道消费方读不走，写就阻塞，
  生产端自然慢下来。
- **`cli.py` 三段式**：`parse_args`（对齐上游单遍扫描）→ 装配（provider/model、
  会话、工具白名单、PromptBuilder、Agent、AgentSession）→ `run_print_mode`。
  装配里两个 provider：faux（`--script` 灌响应脚本）与 DeepSeek（真实端点，
  凭证从进程环境读）。默认模型是 faux，不给 `--script` 得到用法指引——离线回归
  与真实实测都不会误发请求。

### 2.2 与上游的差异（含理由）

1. **SIGINT 替代上游的 SIGTERM/SIGHUP 处理**。上游 print 模式注册 SIGTERM(143)/
   SIGHUP(129)；SIGINT 交给 Node 默认行为。Python 侧按 PLAN 契约显式实现 SIGINT：
   第一次取消当前 run（`loop.add_signal_handler` → `session.abort()`）、输出已产生
   的事件、退出码 130；第二次 `os._exit(130)` 强退（幂等）。abort 任务保存在列表里——
   asyncio 只持弱引用，无人引用的任务可能被 GC。
2. **`--script` 是 Python 侧的测试专用入口**（PLAN 修订第 3 条）。格式：
   `{"provider": {...}, "script": [{"text": ..., "stop_reason": ...}, ...]}`，
   逻辑全部在 `cli.py` 的 `_faux_models`，不渗进 Provider 或 Agent。脚本还能带
   `delay_ms`（配合 2.3）与 `error_message`。
3. **输出预算来自模型目录**。真实端点的请求体不写死 `max_tokens`，缺省用目录里的值；
   要压低时给 `--max-tokens N`（S23，见 [025](./025-max-output-budget.md)）。faux 不受影响。
4. **`FauxProvider` 加了 `chunk_delay_ms` 构造参数**（S02 模块的最小增强）。
   SIGINT 测试需要"确定慢"的流：每块之间 `sleep(delay)`，信号才能可靠落在流中。
   默认 0 等价于原来的 `sleep(0)`，既有测试不受影响。
5. **退出码集合**：0 成功；1 解析错误/请求失败/截断/模型未知；130 SIGINT；
   129/143 SIGHUP/SIGTERM（S30）；141 管道读端关闭（S31）。
6. **每条提示都输出**。上游在全部 `prompt` 跑完之后只读转录最后一条，`pi -p "A" "B"`
   的第一条回答不会出现在 stdout。S31 把输出挪进循环，退出码取第一条非零，
   见 [036](./036-terminal-output-boundaries.md)。

### 2.3 SIGINT 测试为什么用 JSON 模式

"信号落在流中"需要同步点。JSON 模式的 header 落盘（`readline` 读到第一行）就是
确定的同步点；text 模式在最终文本前没有 stdout 输出，只能猜时间，而进程启动的
模块导入耗时（jsonschema 等重依赖）让猜时间不可靠。所以 SIGINT 测试固定用
JSON 模式——abort → 130 → `agent_settled.aborted=true` 的语义与 text 模式共享
同一条实现路径（`run_cli` 的 handler 与退出码覆盖）。

## 3. 提炼出的 Agent 知识

- **stdout 是协议通道**：JSON 流里混进一行日志，`jq` 管道就整体失败。诊断一律
  stderr，这是"进程即接口"的 Agent Harness 与库形态最大的差别——库的消费者读
  返回值，进程的消费者读流和退出码。
- **delta-only 是体积契约**：SDK 事件为进程内消费者保留累积快照（读引用零成本），
  进程边界必须裁掉它们，只保留体积恒定的字段 + 增量。消费方用 `text_end`/
  `toolcall_end` 校正、`message_end` 终审。这是"流式 UI 想要便宜"与"协议想要
  便宜"的解法：同一事件流，两种形状按消费者分层。
- **`agent_end` ≠ `agent_settled`**：前者是循环的最后一个事件（一次 run 完成），
  后者是会话的最后一个事件（重试/压缩/队列都清空）。JSON 流两条都有——
  自动恢复机制（S14/S15）发生在两者之间的间隙。
- **退出码是 API**：`0` = 干活成功；`1` = 任何失败（解析、请求、截断）；
  `130` = 用户取消。CI 与脚本包装器只看这两样，读 stderr 拿原因。
- **测试进程级行为只能用 subprocess**：stdout 纯净性、退出码、信号、管道 stdin
  都是进程边界的性质，进程内调用测不到。

## 4. 如何验证

### 4.1 离线测试（14 个，全过）

```bash
uv run pytest tests/cli -q
# 14 passed in 5.42s
```

覆盖 PLAN S13 测试清单的每一条：`-p` 输出与退出码、JSON header+事件序列 golden、
无 `partial` 字段、工具往返（`toolcall_start.id/toolName`）、stdin 管道、`@file`、
SIGINT 130、stdout/stderr 分离、`--session-dir` 落盘 + `--session` 恢复、
错误路径（error 终态 → 1、缺 `--script` → 1、`--script` 给真实模型 → 1、
未知模型/未知 flag → 1）、`--help`/`--version`。

### 4.2 全量回归

```bash
make verify   # ruff check + ruff format --check + pyright + pytest -q
# pyright: 0 errors; ruff: all checks passed; pytest: 633 passed, 11 deselected
```

deselected 的 11 个是 `network` 标记的真实端点测试，默认离线（PLAN §2.3-5）。

### 4.3 真实端点实测（DeepSeek，.env 凭证，共 4 次请求）

实测 1 —— text 模式单发（1 次请求，exit 0）：

```bash
uv run --no-sync --env-file .env python -m braid_coding_agent.cli \
    -p "用一句话解释什么是 Agent Harness。" --model deepseek/deepseek-chat --no-session
# stdout:
# Agent Harness 是包在大模型外面的一层运行框架，负责把模型、工具、上下文、权限和
# 循环控制编排在一起，让模型能真正"动手干活"而不只是聊天。
```

实测 2 —— JSON 模式事件流（1 次请求，exit 0，stdout 重定向到文件）：

```bash
uv run --no-sync --env-file .env python -m braid_coding_agent.cli \
    --mode json "用一句话介绍会话树。" --model deepseek/deepseek-chat --no-session \
    > .scratch/pi-live/json_stream.jsonl
# 首行: {"type": "session", "id": "9234f731-…", "timestamp": "2026-10-28T08:30:27.058Z",
#        "cwd": "/Users/roy/Workspace/ppi", "version": 3}
# 共 46 行，其中 text_delta 34 条（真流式）；尾部依次为
# message_end(assistant) → turn_end → agent_end → agent_settled(aborted=false)
# 最终 usage: input 142, cacheRead 1664, output 34, cost.total ≈ $0.0000757
```

实测 3+4 —— 工具往返（2 次请求：第一次返回 `read(notes.txt)` 的 toolCall，工具真实
读文件后第二次请求携带工具结果回答，exit 0）：

```bash
printf 'ppi 是 Pi 的 Python 渐进式重构工作区，目标是学习 Agent Harness 的架构与关键机制。\n' \
    > .scratch/pi-live/notes.txt
uv run --no-sync --env-file /Users/roy/Workspace/ppi/.env python -m braid_coding_agent.cli \
    -p "读一下 notes.txt，用一句话概括内容。" --model deepseek/deepseek-chat \
    --tools read --cwd /Users/roy/Workspace/ppi/.scratch/pi-live --no-session
# stdout:
# `notes.txt` 的内容是：ppi 是 Pi 的 Python 渐进式重构工作区，目标是学习
# Agent Harness 的架构与关键机制。
```

两个只有真端点才能验证的点：

1. `--tools read` 的白名单 + 工具真实执行——回答里引用了文件原文，工具循环闭环；
2. `message_end` 里的 `"responseModel": "deepseek-flash"` 与请求的 `deepseek-chat`
   不同：DeepSeek 服务端把请求路由到了 flash 档，wire 如实记录"谁产生的这条消息"，
   这正是消息携带 `responseModel` 字段的意义。

### 4.4 尚未覆盖 / 已知限制

- `@file` 的图片路径生成了 `ImageContent`，但没有真实模型/图片的实测（DeepSeek
  `deepseek-chat` 是纯文本模型）；
- `--thinking` 只透传给 Agent，DeepSeek 端点未实测思考级别行为；
- RPC 模式（S17）会复用 `json_mode` 的事件形状，届时需要补"无 header"的断言；
- 二次 SIGINT 强退（`os._exit`）没有测试——进程内无法安全模拟"两次信号"且
  强退路径与首次共用同一个计数器分支，风险可接受。
