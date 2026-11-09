# 023 — 终值定稿：让 `result()` 在终态事件那一刻醒来

> 对应切片：S21（`plan/2026-10-30-existing-defects.md`）
> 实现：`packages/braid-ai/src/braid_ai/event_stream.py:75-195`
> 上游：`pi/packages/ai/src/utils/event-stream.ts:26-89`
> 前置阅读：[003 §1.3](./003-event-stream-faux.md)（`done` 与"关闭"为什么必须分开）、
> [004](./004-event-stream-design.md)（逐方法与状态机）

---

## 1. 原项目如何实现

### 1.1 一条 Promise 承担全部终值语义

上游用一条 Promise 表示"这次响应的最终结果"，构造时把 resolver 存起来
（`event-stream.ts:30-41`）：

```ts
private finalResultPromise: Promise<R>;
private resolveFinalResult!: (result: R) => void;

constructor(isComplete, extractResult) {
  this.finalResultPromise = new Promise((resolve) => {
    this.resolveFinalResult = resolve;
  });
}
```

`result()` 直接把它返回（`event-stream.ts:86-88`）：

```ts
result(): Promise<R> {
  return this.finalResultPromise;
}
```

Promise 的 settle 是**一次性且不可撤销**的：第一次 `resolveFinalResult(x)` 生效，
后续调用全部忽略。这条语言级保证同时解决三件事：一次只 settle（幂等）、多个
`await` 共享同一个值（广播），以及已 settle 的 Promise 不会让 `await` 挂起
（定稿后立即返回）。

### 1.2 两条路径都能 settle

```ts
push(event: T): void {
  if (this.done) return;
  if (this.isComplete(event)) {
    this.done = true;
    this.resolveFinalResult(this.extractResult(event));   // ← 路径①：终态事件
  }
  ...
}

end(result?: R): void {
  this.done = true;
  if (result !== undefined) {
    this.resolveFinalResult(result);                      // ← 路径②：显式关闭
  }
  while (this.waiting.length > 0) { ... }                 // 只叫醒事件等待者
}
```

路径①是主路径：Provider 收到 `finish_reason` 后推 `done` 事件，这一步就把终值定了。
路径②是兜底：取消、崩溃、转发场景里没有终态事件，生产者只能显式关闭。

**关键观察**：`end()` 里那段 `while` 只处理**事件等待者**（`Symbol.asyncIterator`
的 resolver），与终值通道无关。终值的可读性完全由 `resolveFinalResult` 决定。

### 1.3 一个 `end()` 不覆盖的场景

上游 `result()` 在"既没终态事件、也没 `end()`"时永久 pending。TS 里这是"泄漏的
Promise"，Node 与浏览器开发者工具会给出提示；Python 没有等价可见性，所以 ppi 在
S02 就把这条路径改成抛 `StreamEndedWithoutResult`（PARITY P-08）。这条差异只影响
"关闭但没结果"，不该影响"有结果但没关闭"。

---

## 2. 本次做了什么

### 2.1 缺陷的形状

S02 的 Python 移植用 `asyncio.Event` + `_has_result` 代替 Promise。问题出在等待条件
写成了"迭代是否关闭"：

```python
async def result(self) -> R:
    if not self._has_result:
        if not self._done:
            await self._closed.wait()     # ← 只由 end() 置真
        if not self._has_result:
            raise StreamEndedWithoutResult(...)
    return cast("R", self._result)
```

`_closed` 只在 `end()` 里 `set()`。生产者只推终态事件时，`_done` 与 `_has_result`
都变真，`_closed` 仍是假，于是**在 `push` 之前就挂起的 `result()` 永远不醒**。
仓库里已经有这种调用形态：`compaction/summarize.py:257-259` 建流之后立刻
`await result()`，不读任何事件。

现有测试没抓到它，是因为所有生产者都成对写"推终态事件 + `end(final)`"
（`faux.py`、`openai_compat.py:368-371`、`loop.py:1091`），隐式约定把缺陷盖住了。

### 2.2 改动（一个文件，六处）

`packages/braid-ai/src/braid_ai/event_stream.py`：

| 改动 | 内容 |
|---|---|
| 字段改名 | `_closed` → `_settled`，语义从"迭代已关闭"变成"终值已定稿" |
| `_resolve_result` | 写入终值后置真 `_settled`，与 TS 的 `resolveFinalResult` 对应 |
| `end` | 无条件置真 `_settled`（无结果时也要放行，让等待者收到异常） |
| `result` | 改为 `await self._settled.wait()` 后读 `_has_result`，不再看 `_done` |
| `push` | 终态分支在 `_deliver` 之后调 `_wake_waiters()` |
| `_wake_waiters` | 从 `end()` 里抽出的哨兵广播，两个调用点共用 |

`push` 的最终形状：

```python
def push(self, event: T) -> None:
    if self._done:
        return
    if self._is_complete(event):
        self._done = True
        self._resolve_result(self._extract_result(event))
    self._deliver(event)
    if self._done:
        self._wake_waiters()
```

### 2.3 为什么把 `_wake_waiters` 也搬进终态分支

终态事件只交给**一个**消费者（分摊语义），其余挂起的消费者拿不到它。而 `_done`
一旦为真，`push` 就是空操作，它们等的那条事件永远不会出现。

修 `result()` 时不修这一条，等于只补了两条通道中的一条：`await stream.result()` 醒
了，`async for` 还在原地。两者是同一个不变量的两个面。**`_done` 为真之后不再有
事件，任何还挂着的等待者都必须被主动放行。**

### 2.4 顺序约束：先投递，再放哨兵

```python
self._deliver(event)      # ① 终态事件交给最老的活等待者（或入缓冲）
if self._done:
    self._wake_waiters()  # ② 其余等待者收到 _END
```

顺序反过来会把终态事件推进缓冲，让已经挂起的消费者先收到哨兵、从而看不到 `done`。
REPL 与 JSON 模式都依赖这条事件收尾（`render/stream.py` 用它结束文本块、打印 usage）。

`_settled.set()` 放在 `_deliver` 之前是安全的：`asyncio.Event.set()` 只调度回调，
不会同步恢复等待中的 Task，因此不会插进投递过程。

---

## 3. 提炼出的 Agent 知识

### 3.1 一次响应是"两条通道的句柄"

```mermaid
flowchart LR
    P[生产者] -->|push 事件| E[事件通道]
    P -->|push 终态 / end| R[终值通道]
    E --> C1[UI：读增量]
    R --> C2[调用方：等结论]
```

两条通道必须能**独立**被消费：

- 只想拿结论的调用方（摘要、压缩，以及子代理）不该把 UI 的事件偷走；
- 只想看增量的 UI 不该被"等终值"阻塞。

这也是为什么 `result()` 不登记到 `_waiters`、不碰 `_events`。一旦让 `result()` 靠
"消费到终态事件"实现，两条通道就合并成一条，任何一方多吃一口都会让另一方失明。

### 3.2 三类挂起，只有两类是缺陷

| 形态 | 是否缺陷 | 判据 |
|---|---|---|
| 生产者还在跑，终值未定 | 否 | 这是"等待"的本来含义 |
| 终值已定，等待者没被叫醒 | 是 | 定稿动作与唤醒动作分裂 |
| 迭代已终止，等待者没被放行 | 是 | `_done` 与哨兵分裂 |

第二类的根因是把"某个别的东西发生了"当成唤醒条件。这次是"迭代关闭"；
同类错误还有"消息队列非空"（漏掉关闭）、"计数器归零"（漏掉异常路径）。可靠的写法
是让"定稿"与"放行"发生在同一个函数里，调用方无法只做一半。

### 3.3 幂等判断集中在写入侧

`_resolve_result` 有 `_has_result` 守卫，第二次调用直接返回；`_settled.set()` 重复
执行无害。所有幂等判断都在唯一写入点上，读取侧（`result()`）不需要任何防御。

反过来做，在 `result()` 里判断"是先 push 还是先 result"，就要为每种到达顺序写
一条分支，而分支数量随通道数指数增长。

### 3.4 `asyncio.Future` 不能直接替换 Promise

Promise 天生可广播（多个 `await` 共享同一个 settle），`Future` 只能有一个结果，且
第二次 `set_result` 抛 `InvalidStateError`。Python 里要复原 Promise 语义，只有两条
路：`asyncio.Event` + 值槽（本项目），或每个等待者各建一个 future 并在 settle 时
逐个 `set_result`。前者更简单，代价是"值槽"要自己维护幂等。

### 3.5 取消窗口是这套设计的固有代价

`push` 已经把事件 `set_result` 给某个 future，而那个 Task 在恢复前被取消，
asyncio 会丢弃这个结果（L-02）。终值通道没有这个问题：它不投递事件，只置一个布尔
位，某个等待者被取消不影响其他等待者读到终值。**终值不会因为某个消费者取消而丢失**，
这是"终值用 Event、事件用 future 队列"的一个额外好处。

---

## 4. 如何验证

### 4.1 针对性测试

```bash
$ uv run pytest packages/braid-ai/tests/test_event_stream.py -q
.....................                                                    [100%]
21 passed in 0.30s
```

新增 4 条离线用例（`packages/braid-ai/tests/test_event_stream.py`）：

| 用例 | 钉住的性质 |
|---|---|
| `test_result_wakes_on_terminal_event_without_end` | 先挂起 `result()`，只 `push(终态)` 也返回 |
| `test_pending_result_raises_when_ended_without_result` | 已挂起的 `result()` 在无结果 `end()` 后立刻报错 |
| `test_terminal_event_wakes_remaining_consumers_without_end` | 第一个消费者拿到终态事件，第二个收到 `StopAsyncIteration` |
| `test_assistant_result_wakes_on_done_event_without_end` | 子类的计时钩子在同一条路径上仍然写 `duration_ms` |

### 4.2 两次反向实验（确认测试真的会红）

**实验一**：注释掉 `_resolve_result` 里的 `_settled.set()`。

```bash
$ timeout 30 uv run pytest packages/braid-ai/tests/test_event_stream.py -v
...
packages/braid-ai/tests/test_event_stream.py::test_drains_buffered_events_in_order_and_ignores_events_after_completion
EXIT=124
```

第一个用例就挂住直到超时被杀：`result()` 从此只等 `_settled`，而没有任何路径置真。
这条实验说明"置真点必须与终值写入同处"，把它挪走会立刻全线挂起。

**实验二**：把 `push` 里的 `_wake_waiters()` 去掉。

```bash
$ timeout 60 uv run pytest packages/braid-ai/tests/test_event_stream.py -q
FAILED packages/braid-ai/tests/test_event_stream.py::test_terminal_event_wakes_remaining_consumers_without_end
1 failed, 20 passed in 0.39s
E   TimeoutError
```

恰好一条用例变红，其余 20 条不受影响，这正是"哨兵广播与终值唤醒是两件事"的证据。

### 4.3 真实端点实测

```bash
$ uv run --env-file .env pytest packages/braid-ai/tests/test_event_stream_live.py -m network -q -s

[直接路径] stop_reason=stop duration_ms=1543
[直接路径] 回答：1 加 1 等于 2。
.
[转发路径] stop_reason=stop duration_ms=1415
[转发路径] 回答：4
.
2 passed in 3.20s
```

两次请求（预算 2、硬上限 3），`deepseek-chat`、`max_tokens=64`：

- **直接路径**：建流后不消费事件，直接 `await result()`，约 1.5 秒后拿到终值，`duration_ms` 已写入；
- **转发路径**：外层流只接收内层终态事件、**从不调用 `end()`**，先挂起的 `result()`
  在真实 SSE 流上同样醒来。这条用例在修复前会一直挂到 `wait_for` 超时。

离线用例证明的是"假事件下契约成立"，实测补充的是"真实 SSE 的分帧、多条 delta、
`finish_reason` 之后才出现终态事件"这些细节没有绕开这条路径。

### 4.4 全量检查

```bash
$ uv run pytest -q
1006 passed, 19 deselected in 26.58s
```

```bash
$ make verify
uv run ruff check .             All checks passed!
uv run ruff format --check .    191 files already formatted
uv run pyright                  0 errors, 0 warnings, 0 informations
uv run pytest -q                1006 passed, 19 deselected in 28.96s
```

### 4.5 尚未覆盖

- 生产者在 `push(终态)` 之后又调 `end(另一个值)`：终值仍取第一次（幂等守卫），
  但没有专门用例钉住"后到者被丢弃"的字段级行为；
- 多个 `result()` 同时挂起：设计上支持（`Event` 广播），仓库里还没有调用方需要它；
- 跨 loop / 跨线程（L-04，属误用）。
