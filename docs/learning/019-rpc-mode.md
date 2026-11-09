# 019 — RPC 模式：让一个进程被另一个程序"握着"

对应切片：**S17**（PLAN §5）。上游源码：`pi/packages/coding-agent/src/modes/rpc/rpc-mode.ts`（819 行）、`rpc-types.ts`（303 行）、`jsonl.ts`（58 行）、`core/output-guard.ts`（stdout 接管与反压），协议文档 `docs/rpc.md`（193 行）、`docs/rpc-commands.md`（860 行）。

---

## 1. 原项目如何实现

### 1.1 三类记录、两条流

RPC 是一份**双向协议**：stdin 上是命令，stdout 上是两种不同性质的记录（响应与事件），它们共享同一条流却语义不同。

```mermaid
flowchart LR
    subgraph stdin["stdin（客户端 → Pi）"]
        C1["command<br/>{id?, type, ...}"]
    end
    subgraph pi["Pi 进程"]
        L["读循环<br/>handleCommand"]
        S["AgentSession<br/>+ Agent"]
    end
    subgraph stdout["stdout（Pi → 客户端）"]
        R["response<br/>{id?, type:'response', command, success, data|error}"]
        E["event<br/>与 --mode json 同形"]
    end
    C1 --> L
    L -->|"prompt 起后台 run"| S
    S -->|"subscribe"| E
    L -->|"命令处理完"| R
```

三类记录的分工决定了整个实现的形状：

| 记录 | 回答的问题 | 何时写 | 带 `id` 吗 |
|---|---|---|---|
| `response` | "这条命令收到了吗、结果是什么" | 命令处理完 | 命令有就原样带回 |
| event | "会话正在发生什么" | 事件发生时 | 不带（`bash_execution_update` 例外） |
| `extension_ui_request` | "扩展要用户输入" | 扩展调用时 | 自带一个新 id |

`docs/rpc.md` 把这条讲得很直白：**成功的 `prompt` 响应只代表"提示被接受/排队/处理"，不代表模型工作完成**。响应与事件因此不能合并成一条"最终答案"——客户端要在同一个连接上继续发 `abort`，就不能等 run 结束才收到响应。

### 1.2 读循环：为什么 `prompt` 不在循环里等

`rpc-mode.ts` 的 `handleCommand` 是一个 30 多个分支的 `switch`，但只有 `prompt` 分支**不返回响应**：

```ts
case "prompt": {
    let preflightSucceeded = false;
    void session.prompt(command.message, {
        preflightResult: (disposition) => {
            preflightSucceeded = true;
            output(success(id, "prompt", { disposition }));   // ← 响应在这里发
        },
    }).catch((e) => {
        if (!preflightSucceeded) output(error(id, "prompt", e.message));
    });
    return undefined;      // ← 循环不等待
}
```

三个后果，每个都是契约：

1. **响应由会话层回调发出**，所以 `disposition` 能区分 `handled`（扩展命令消费）/`queued`（流式中排队）/`started`（起了 run）；
2. **拒绝发生在回调之前时，`.catch` 里发一条错误响应**（`if (!preflightSucceeded)`），保证一个 `id` 只对应一条响应；
3. **接受之后的失败只能走事件流**。模型报错、被取消、工具失败，都以消息/事件形式出现，绝不会再冒出一条同 `id` 的 `success: false`。

### 1.3 响应之前发生了什么：三段预检

`AgentSession.prompt` 在真正起 run 之前依次判四件事，任何一件不过都抛异常（于是变成错误响应）：

```mermaid
flowchart TB
    A["prompt(text, opts)"] --> B{"扩展命令？"}
    B -- 是 --> B1["执行，disposition=handled"]
    B -- 否 --> C{"正在压缩？"}
    C -- 是 --> C1["抛错：Cannot submit a prompt while compaction is in progress"]
    C -- 否 --> D["输入处理器（扩展可改写/吞掉）"]
    D --> E{"正在流式？"}
    E -- 是 --> E1{"给了 streamingBehavior？"}
    E1 -- steer --> E2["入 steering 队列，disposition=queued"]
    E1 -- followUp --> E3["入 follow-up 队列，disposition=queued"]
    E1 -- 没给 --> E4["抛错：specify streamingBehavior ('steer' or 'followUp')"]
    E -- 否 --> F{"模型与凭证可用？"}
    F -- 否 --> F1["抛错：No API key / Authentication failed"]
    F -- 是 --> G["_startRun → preflightResult('started')"]
```

注意 `E1` 那两条分支：**流式中的 `prompt` 走排队**，它不会起第二次 run。这是 RPC 与 REPL 共享的同一条会话语义，区别只在 REPL 由键盘决定用哪条分支，RPC 由命令字段决定。

### 1.4 stdout 是独占资源

上游在 `runRpcMode` 第一行就 `takeOverStdout()`：把 `process.stdout.write` 换掉，**任何非协议写入被转到 stderr**。原因是这个进程里会跑扩展、工具、第三方库，其中任何一个"顺手打印一句"都会让客户端读到一行非 JSON，整条流就废了。

反压走另一条路：

```mermaid
sequenceDiagram
    participant A as Agent（事件生产者）
    participant S as 订阅者
    participant W as raw stdout
    A->>S: 事件
    S->>W: writeRawStdout(一行 JSON)
    W-->>S: 缓冲未排空
    S->>S: await waitForRawStdoutBackpressure()
    Note over A,W: 生产者被挂住，事件不会堆在内存里
    W-->>S: drain
    S-->>A: 返回，继续下一个事件
```

关键在于"等待"是**异步**的：进程仍在读 stdin、仍能处理 `abort`，只是模型侧被限速。Python 侧照这个语义实现，用的是"await 一个在线程里做的阻塞写"（§2.5）。

### 1.5 行切分只有三条规则，每条都对应一个真实故障

`jsonl.ts` 只有 58 行，注释比代码长，因为它修的是三个"看起来能用、边界上出错"的写法：

| 规则 | 不用它会怎样 |
|---|---|
| 只按 `\n` 切 | Node 的 `readline` 还会在 `U+2028`/`U+2029` 断行，而这两个字符在 JSON 字符串里合法——模型输出里就有，一条记录被劈成两条 |
| 去掉行尾 `\r` | CRLF 客户端发来的 `\r` 会进 JSON 解析，报"unexpected token" |
| 增量解码 UTF-8 | 一个中文字符可能跨两个 chunk，逐 chunk `decode` 直接抛错 |

还有一条收尾规则：EOF 时缓冲区里剩下的内容**照样产出一行**（客户端可能不发末尾换行）。

### 1.6 上游 30+ 条命令，S17 取 10 条

`rpc-types.ts` 的 `RpcCommand` 联合里有 33 个成员，按上游注释分组是：提示与生命周期 6（`prompt`/`steer`/`follow_up`/`abort`/`clear_queue`/`new_session`）、状态 1、模型 3、思考级别 3、队列模式 2、压缩 2、重试 2、bash 2、会话管理 10、消息与命令 2。它们的前置条件差别很大：`bash` 要有 `BashExecutionMessage`，`get_commands` 要有扩展/模板/技能，`fork`/`switch_session` 要有 runtime host 的多会话管理。

PLAN S17 因此只取 10 条：`prompt`、`steer`、`follow_up`、`abort`、`get_state`、`get_messages`、`set_model`、`set_thinking_level`、`compact`、`new_session`。这 10 条恰好覆盖"提交、排队、取消、观察、配置、压缩、换会话"——协议骨架的每一类都有一条代表，剩下的是同类扩展（`cycle_model` 之于 `set_model`、`clone` 之于 `new_session`）。

---

## 2. 本次做了什么

### 2.1 模块映射

| 上游 | Python | 行数（总/有效） | 职责 |
|---|---|---|---|
| `modes/rpc/rpc-mode.ts` | `modes/rpc.py`（`RpcServer`） | 544 / 346 | 读循环、命令分发、事件转发、写锁、生命周期 |
| `modes/rpc/rpc-types.ts` | 同上（`_success` / `_error` / `_model_to_wire` / `_state`） | — | 记录形状；类型联合换成一个 `match` |
| `modes/rpc/jsonl.ts` | 同上（`iter_json_lines`） | — | LF-only 切分 + CRLF 容错 + 增量解码 |
| `core/output-guard.ts` | `cli.py`（`_record_writer` / `redirect_stdout` / `_stdin_chunks` / `_rpc_new_session`） | RPC 分支净增约 130 行 | 协议写出绑流、杂散打印转 stderr、stdin 守护线程、新会话工厂 |
| `modes/json-event.ts`（复用） | `modes/json_mode.py`（`session_event_to_wire` / `transcript_message_to_wire` / `compaction_result_to_wire`） | 两个映射由私有改为公开 | 事件与消息的 wire 形状 |

`RpcServer` 的公开面就是 PLAN 要求的两条：`run(stdin, stdout)` 与 `handle(command)`。前者驱动一条流，后者是纯命令处理（测试可以只调它，不需要管道）。

### 2.2 一次 `prompt` 的三条去向

```mermaid
flowchart TB
    P["prompt 命令"] --> V{"message 是字符串？images 合法？"}
    V -- 否 --> E1["success:false，错误文案指明字段"]
    V -- 是 --> D{"会话已释放？"}
    D -- 是 --> E2["Session has been disposed"]
    D -- 否 --> C{"正在压缩？"}
    C -- 是 --> E3["Cannot submit a prompt while compaction is in progress…"]
    C -- 否 --> S{"已有 run 在进行<br/>或刚被接受？"}
    S -- 是 --> B{"streamingBehavior"}
    B -- steer --> Q1["session.steer(text, images)<br/>disposition=queued"]
    B -- followUp --> Q2["session.follow_up(text, images)<br/>disposition=queued"]
    B -- 缺省 --> E4["Agent is already processing. Specify streamingBehavior…"]
    S -- 否 --> R["起后台 run<br/>disposition=started"]
```

"S 已有 run 在进行或刚被接受"里的"刚被接受"是 Python 侧补的一处缝隙，理由见 §2.3。

四条错误文案与上游逐字一致（`_DISPOSED` / `_COMPACTING` / `_BUSY`），因为客户端的错误分支就是按这些字符串写的。**这是 RPC 层唯一使用英文文案的地方**：其余 CLI 提示仍是中文，那些是给人看的，这里是给程序读的。

### 2.3 响应早于 run，`handle()` 永不抛

`_prompt` 起一个 `asyncio.Task` 跑 `session.prompt` 就返回 `{"disposition": "started"}`。于是：

- 响应与 `agent_start` 的先后**由代码保证**（一个是 `handle` 的返回值，一个是后台任务里的事件），测试断言 `order.index("response") < order.index("agent_start")`；
- 后台任务的异常只进日志（`_on_run_done`）。走到那里说明响应早发出去了，再补一条响应会破坏"一个 `id` 一条响应"的契约。

`handle()` 自己用一层 `try/except Exception` 兜底，把任何失败变成 `success: false`。这与仓库"fast-fail"的风格相反，是**进程边界**的特例：调用方看不到我们的堆栈，异常穿出去只会让客户端读到半条流。诊断走 `logger.exception`（stderr 侧）。

### 2.3.1 一处必须自己补的缝隙："刚被接受"不等于"正在流式"

`is_streaming` 由 Agent 在任务真正跑起来时置位，而响应在 `create_task` 之后立刻发出。于是**同一拍到达的两条 `prompt`**：第二条读到的 `is_streaming` 还是 `False`，会再起一个 run——那个 run 在 `AgentSession.prompt` 里立刻抛 "already processing"，而客户端已经收到了 `started`。

上游没这个问题，因为它的响应是从 `session.prompt` 内部回调出来的：`prompt` 一进去就判 `isStreaming`，两条命令天然串行在同一个会话调用里。Python 侧把响应提前到 RPC 层，就得自己记住"已接受但未开始"这段状态：

```python
def _is_busy(self) -> bool:
    return self._session.is_streaming or self._run_pending

def _start_run(self, text, images):
    self._run_pending = True          # 接受即置位
    task = asyncio.create_task(self._session.prompt(text, images=images))
    ...
```

`_run_pending` 在任务收尾的回调里清掉。整段 run 期间 `is_streaming` 为真，两者不重叠：`_run_pending` 只覆盖"刚接受、还没开始"那几微秒。

另一个看起来可行的判据是"后台任务集合非空就算忙"。它把"任务对象还没被回收"也算成忙：`agent_settled` 之后紧跟的一条 `prompt` 就有被误拒的可能。"忙"的依据只应该有一个——这次提交还没有跑完。两个方向各有一条用例固定住：同一拍双提交被拒（不重叠地起两个 run），`agent_settled` 之后紧接提交被接受（不误判）。反向实验（§4.4 第四条）证明：只看 `is_streaming` 时，同一拍双提交的用例会红，日志里能看到"第二个 run 在 Agent 里炸掉"。

### 2.4 后台 run 与关闭顺序

关闭顺序是这个切片里最容易写反的地方。S30 之后的形状：

```mermaid
sequenceDiagram
    participant RD as 读循环
    participant SV as RpcServer
    participant S as AgentSession
    participant T as prompt 任务
    RD->>RD: stdin EOF 或终止信号
    RD->>SV: 停止读循环
    SV->>S: dispose()
    S->>S: abort() + wait_for_idle()
    Note over S: 转录里留下 aborted，message_end / turn_end / agent_settled 被 dispatch
    SV->>T: drain（此时任务已收尾）
    SV->>SV: 退订事件（会话已经清空监听器，这一步对早退的订阅者生效）
    SV->>SV: flush stdout → 清掉 stdout/锁
```

三处细节：

- **先 dispose 再 drain**：`dispose` 会取消在跑的 run，任务才有机会结束；反过来 `gather` 会一直等到模型自己说完；
- **先 dispose 再退订**：`agent_settled` 是在 `dispose` 期间 dispatch 的，先退订等于把收尾事件丢掉——客户端靠它判断"这一轮结束了"；
- **stdout 在最后才清**：早清就会在写事件时抛"未在运行"。

这里有一条容易踩的坑："先退订再 dispose"读起来更自然——连接都要断了，谁还听事件？实际效果是信号退出时客户端一条收尾事件都收不到。信号退出时客户端并没有断开，它等的是 `agent_settled`；同一段代码服务两条退出路径，就必须按"最需要事件的那条"来排。对应的回归用例是 `test_shutdown_keeps_the_subscription_until_the_session_settles` 与 `test_sigterm_mid_run_settles_the_session_and_still_reports_settled`。

### 2.4.1 终止信号（S30）

`SIGTERM` / `SIGHUP` 与 stdin EOF 走同一条收尾序列，差别只在"怎么打断读循环"：

```text
读循环任务  ─┐
             ├─ asyncio.wait(FIRST_COMPLETED) → 谁先完成
signal 任务 ─┘
```

信号赢时取消读循环任务、把退出码记为 `128 + 信号编号`，然后进 `finally` 收尾。信号本身只是"记录编号 + 唤醒等待者"（`modes/lifecycle.py` 的 `TerminationHandler`）：`loop.add_signal_handler` 的回调不能 `await`，真正的取消与落盘必须在主循环里做。

收尾结束后不返回退出码，而是 `exit_process(code)`。原因是 stdin 的守护读线程（§2.6）在信号退出时仍阻塞在 `read1` 上，解释器收尾会撞上它的缓冲锁并以 `SIGABRT` 结束；`asyncio.run()` 还要 join 默认线程池 300 秒。上游在这里同样是 `dispose` 之后 `process.exit(143)`。

### 2.5 写锁与反压：谁在等谁

两个写者（事件转发、命令响应）共用一条流，而每次写都可能 `await`（写放线程里，避免写满的管道把事件循环卡住）。没有锁时，第二个写者可以在第一个的 `await` 处插入，两条记录交错。锁的粒度是**一条记录**，位置在 `_emit`：

```python
async with lock:
    await stdout(record)
```

反压是这样的链条：`AgentSession._dispatch` 逐个 `await` 监听器 → 监听器 `_on_event` 是协程 → `_emit` 等锁 → `await stdout(...)` 等线程里的阻塞写。于是"消费慢"一路传回模型流的消费端，**事件不会堆在内存里**，而事件循环始终可跑（`abort` 仍能被读到）。

这条链有个反直觉的取舍：`_on_event` 写成协程，没有采用"每条事件起一个任务转发"的写法。起任务会让顺序交给调度器（事件乱序落盘），还会丢掉反压——队列会无限增长。

### 2.6 stdin 为什么要独立守护线程

直觉写法是 `await asyncio.to_thread(sys.stdin.buffer.readline)`。问题在退出：`read1` 在管道上会一直阻塞到有数据，而 `asyncio.run()` 关闭时会 `shutdown_default_executor(constants.THREAD_JOIN_TIMEOUT)`，**这个常量在 Python 3.12 是 300 秒**。也就是说，如果读线程正阻塞在 `read1` 上，进程退出会卡五分钟——开发时按一次 Ctrl+C 就能看到。

所以 stdin 用一个显式的守护线程 + `loop.call_soon_threadsafe(queue.put_nowait, chunk)`：

- 守护线程随进程消失，不需要 join；
- 事件循环关闭后 `call_soon_threadsafe` 抛 `RuntimeError`，线程记一个 `closed` 标志就退出，不会在 stderr 上留 traceback。

stdout 侧仍用 `asyncio.to_thread`：写通常很快就返回，真卡住说明对端既不读也不关，那种情况下进程本来也没有正确的下一步。

### 2.7 换会话：先造后拆

```mermaid
flowchart LR
    N["new_session"] --> F["factory(current, parentSession)"]
    F -- 失败 --> E["错误响应，旧会话原样可用"]
    F -- 成功 --> U["退订旧会话"]
    U --> D["dispose 旧会话"]
    D --> S["self._session = 新会话"]
    S --> R["重新订阅"]
```

`new_session` 需要"同 cwd、同落盘策略、头记住父会话"，这些都是组合根的知识。所以 `RpcServer` 只收一个回调 `NewSessionFn = (current, parent) -> Awaitable[AgentSession]`（与 REPL 的 `build_session` 同一思路），`cli.py` 里用 `_rpc_new_session` 实现：落盘会话就 `SessionManager.create(cwd, session_dir, parent_session=...)`，内存会话就 `in_memory`。

传入 `current` 的理由：会话可以被换掉多次，回调每次都能拿到"现在这个"。如果让 RPC 层自己记 cwd，换过会话之后就可能是过期的目录。

### 2.8 与上游的有意差异

四条，台账见 `PARITY.md` P-64…P-67：

- **P-64 命令子集**：30+ → 10。其余命令各有前置能力（bash 消息、扩展、HTML 导出、多会话 host）。
- **P-65 扩展 UI 子协议**：不实现。没有扩展就没有生产者，写出"永远不会有实例的记录类型"只会让客户端实现空的处理分支。
- **P-66 关闭与信号**：只有 stdin EOF 一条路径；SIGTERM/SIGHUP 用默认行为。
- **P-67 `prompt` 响应的发出位置**：上游在会话层回调里发（能区分 `handled`），我们在 RPC 层预检之后发（只有 `started`/`queued`）。代价是预检与 `AgentSession.prompt` 内部重复判了一次 `is_streaming`。

### 2.9 RPC 逼出来的四处配套改动

四处改动都由 RPC 的直接需要决定，没有顺手改无关代码：

1. **`json_mode` 公开两个映射**：`transcript_message_to_wire`、`compaction_result_to_wire`。`get_messages` 与 `compact` 必须和 JSON 模式输出同一种形状，否则客户端要写两套解析器。
2. **`AgentSession.is_compacting` / `compaction_settings`**：`get_state` 要读"正在压缩吗""自动压缩开着吗"。原来是私有字段，RPC 层不该伸手进去。
3. **`AgentSession.steer` / `follow_up` 收 `images`**：协议的 `steer`/`follow_up` 命令带 `images` 字段。原来这两个方法固定传 `None`，等于静默丢掉用户附件。
4. **`cli.py` 少造一个会话**：原来 `--repl` 会先 `build_session(manager)` 再造一个 `build_session(manager, compaction=True)`，第一个成了没人释放的孤儿。RPC 也要 compaction，于是把会话只造一次、按模式决定 compaction 标志。

---

## 3. 提炼出的 Agent 知识

### 3.1 "已被接受"与"已完成"是两个不同的状态

几乎所有 agent 产品都会在这里出错：把"提交成功"实现成"跑完返回"，于是客户端在整个 run 期间既不能取消，也看不到进度。RPC 的 `disposition` 字段把这层语义显式化：

| 值 | 含义 | 客户端该做什么 |
|---|---|---|
| `started` | 起了 run | 等事件，`agent_settled` 才是真结束 |
| `queued` | 进了队列 | 等 `queue_update` 与后续回合 |
| `handled` | 被扩展消费，没有 run | **不要**等 `agent_settled` |

对应的实现要求是：**响应必须在 run 之前发出，且之后的失败只能走事件**。把响应攒到 run 结束再发，等于把长连接退化成请求-响应，取消与插话就没有入口了。

### 3.2 事件流的反压意味着让生产者慢下来

三种做法，只有一种对：

- **不处理**：写不动就丢 → 客户端看到的故事中间缺一段，而且它无法察觉；
- **缓冲到内存**：写不动就攒 → 慢客户端会把进程撑爆，长会话必炸；
- **await 排空**：让读事件的那一环等 stdout → 模型流被限速，语义完整，内存恒定。

Pi 用 `waitForRawStdoutBackpressure()` 实现第三种，Python 侧用"`await asyncio.to_thread(写)`"。共同点：等待是异步的，进程仍然响应 stdin。事件转发因此必须留在 await 链上——另起任务发出去，反压就断链了。

### 3.3 进程边界要把异常翻译成数据

库内部该 fast-fail，进程边界相反：客户端拿到的必须是**协议内**的失败。判断标准很简单——"对方能不能看懂"。一个 traceback 对人是诊断，对程序是垃圾。所以 `handle()` 整体兜底成 `success: false`，堆栈进日志；而 `iter_json_lines` 遇到坏 UTF-8 只发一条 `parse` 错误就停。

同理，`stdout` 必须独占：任何第三方的一句 `print` 都会污染协议。上游用 monkey-patch 拿到独占权，Python 侧用 `contextlib.redirect_stdout`（等价范围：Python 层的 `sys.stdout`）。

### 3.4 长驻进程的退出路径要和输入路径一样被设计

RPC 进程有三种结束方式：stdin EOF（正常）、信号（异常）、对端关闭管道（半异常）。每一种都要回答："在跑的 run 怎么办、会话写不写收尾、退出码是多少"。

Python 侧的两个具体坑：

- **默认线程池会拖住退出**：`shutdown_default_executor` 等 300 秒，任何"读永远阻塞"的线程都不能放进去；
- **`dispose` 必须先于 `gather`**：等待在跑的任务自己结束，等于等模型说完——而用户已经关掉了 stdin。

### 3.5 面试问题的答案（PLAN §7.4「RPC 如何关联命令和响应？」）

三层：

1. **协议层**：命令带可选的 `id`，响应原样带回；事件不带 `id`（它们描述会话活动，不属于某条命令）。`id` 由客户端生成，因为并发命令的响应顺序不可依赖（`prompt` 就是异步的）。
2. **实现层**：读循环按到达顺序处理命令，只有 `prompt` 起后台任务；因此"响应顺序"与"到达顺序"只在非 `prompt` 命令之间一致，跨类型必须靠 `id`。
3. **边界层**：一个 `id` 至多一条响应（成功或失败）。接受之后的失败只走事件——否则客户端无法区分"命令被拒绝"和"命令被接受但模型失败了"。

追问："为什么事件不带 `id`？"——因为一条事件可能由多条命令共同引起（steering 注入后的事件属于哪条命令？），强行关联只会制造错误的因果。

---

## 4. 如何验证

### 4.1 本阶段测试

```bash
uv run pytest packages/braid-coding-agent/tests/modes/test_rpc.py -q
uv run pytest tests/cli/test_rpc_mode.py -q
```

```
26 passed in 0.50s
8 passed in 3.56s
```

进程内 26 条覆盖：状态与消息形状（2）、`prompt` 的三条去向与图片与两种相邻提交（5）、`steer`/`follow_up` 排队（1）、`abort`（1）、错误路径（4，含坏 JSON、空行、缺字段、已释放）、模型与思考级别（2）、压缩（2）、换会话（3，含工厂失败时旧会话仍可用）、写锁（1）、生命周期（2）、行切分（3）。

进程级 8 条覆盖：framing 与退出码、响应早于事件、坏输入不致命、多行/引号往返、慢流中途 abort、换会话、模式互斥、反压不丢事件。

### 4.2 全量测试

```bash
uv run pytest -q
```

```
857 passed, 16 deselected in 21.40s
```

`make verify`（ruff check + ruff format --check + pyright + pytest）在本切片结束时全绿，`pyright` 报 `0 errors, 0 warnings, 0 informations`。

### 4.3 真实端点实测（DeepSeek `deepseek-chat`，共 3 次请求）

```bash
uv run --env-file .env pytest tests/cli/test_rpc_live.py -m network -q -s
```

实测做了一件离线测不了的事：**一个真实进程被当成长驻服务连着用了三次**（两次提问 + 一次中途取消），中间穿插状态查询、思考级别设置与换会话。用例用 `--tools ""` 关掉了工具：留出工具时，模型可能自己决定先读个文件再回答，请求次数就随它的判断浮动，而这里要验的是协议与会话行为（工具链路另有 live 用例）。

```
[live] 模型 deepseek/deepseek-chat，请求数 3/3
[live] usage.input：119 -> 156（第二次带上历史）
[live] 回答 1：'我通过 pi agent harness 的工具调用协议与客户端通信（读取文件、执行命令、编辑代码等）。'
[live] 回答 2：'我通过 pi agent harness 的工具调用协议与客户端通信（读取文件、执行命令、编辑代码等）。'
[live] 取消的那次：aborted，已收到 2 字
[live] 事件总数 89，最后一条 response
[live] sessionId：17beea71-46b5-4b63-968b-171393c2a3a8 -> e578e4b4-5c8d-4425-b991-b8268590ccfe
```

四条结论：

1. **同一个进程能连续对话**：第二次 `usage.input` 从 119 涨到 156（历史进了请求），更硬的证据是"把上一句原样复述"逐字成功——模型确实看到了自己的上一轮输出。
2. **`abort` 在真实流上生效**：`stopReason` 是 `aborted`，`agent_settled.aborted` 为真，而且只收到 2 个字就停了——取消确实发生在流的中途。
3. **换会话只换树**：`new_session` 之后 `messageCount` 回到 1、`sessionId` 变了，进程没重启（后续命令照常响应）。
4. **stdout 干净**：89 条记录全部是协议记录，`stderr` 为空。

`usage.input` 只有 119/156，是因为 DeepSeek 把命中 prompt cache 的部分单独记账（`cache_read`），`input` 只算未命中的部分。

### 4.4 四次反向实验（确认测试真会红）

| 改动 | 结果 |
|---|---|
| `_emit` 去掉写锁 | `test_concurrent_writes_never_interleave` 失败（`overlapped` 为真）：两条记录确实会交错 |
| `iter_json_lines` 改用 `splitlines()` | `test_reader_splits_on_lf_only` 失败：`U+2028` 处被劈成两条 |
| `_prompt` 在起 run 后 `await` 到结束 | 进程内与进程级两条"响应早于 run"的用例同时失败（`response` 掉到 `agent_start` 之后） |
| `_is_busy` 只看 `is_streaming` | `test_second_prompt_in_the_same_tick_is_rejected` 失败：第二条 `prompt` 拿到 `started`，日志里是"第二个 run 在 Agent 里炸掉" |

### 4.5 尚未覆盖 / 已知限制

- **`redirect_stdout` 没有专门用例**。要验证它得往 CLI 进程里塞一条"杂散打印"，而当前代码里没有任何组件会写 stdout；等 S18 做出扩展机制后补一个"扩展 print 一句"的用例。现有的间接证据是：所有进程级用例都断言 `stderr == []` 且每行都能解析成 JSON。
- **SIGTERM/SIGHUP 无清理**（P-66）：收到这两个信号时在跑的 run 不会写会话收尾。
- **`new_session` 的 `parentSession` 只写进头**：会话树上的父子关系没有对应的条目，`get_tree` 之类的能力也不在切片内（P-64）。
- **`get_state` 的 `sessionName` 永远是空的**：`set_session_name` 不在 10 条命令里。
- **背压只测了"客户端停读"**：没有测"客户端读到一半退出"（对端关闭管道），那种情形走 `BrokenPipeError` 分支：读循环静默结束、会话被释放、退出码 0。

---

## 5. 改动文件清单

新增：

- `packages/braid-coding-agent/src/braid_coding_agent/modes/rpc.py`（544 行）：`RpcServer`、`iter_json_lines`、记录构造函数
- `packages/braid-coding-agent/tests/modes/test_rpc.py`（748 行）：26 条进程内契约测试
- `tests/cli/_rpc_process.py`（135 行）：子进程驱动（线程泵 + 超时）
- `tests/cli/test_rpc_mode.py`（238 行）：8 条进程级用例
- `tests/cli/test_rpc_live.py`（160 行）：真实端点实测（3 次请求的预算）

修改：

- `packages/braid-coding-agent/src/braid_coding_agent/modes/json_mode.py`：`_message` → `transcript_message_to_wire`、`_compaction_result_to_wire` → `compaction_result_to_wire` 并导出
- `packages/braid-coding-agent/src/braid_coding_agent/modes/__init__.py`：导出 `RpcServer` 等
- `packages/braid-coding-agent/src/braid_coding_agent/session/agent_session.py`：新增 `is_compacting`、`compaction_settings`；`steer`/`follow_up` 收 `images`
- `packages/braid-coding-agent/src/braid_coding_agent/cli.py`：`--mode rpc`、`_stdin_chunks`、`_record_writer`、`_run_rpc`、`_rpc_new_session`；REPL 复用同一个会话
- `README.md`：进度打勾、新增 RPC 能力与演示命令
- `PARITY.md`：P-64…P-67 与范围表一行
- `docs/learning/README.md`：本文件入索引
