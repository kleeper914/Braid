# 036 — 终端输出的四个边界

对应切片 **S31**。上游基线 commit `911fbab32f2b4f98214c9043e788ad8aeb81c96e`
（见 `docs/learning/source-baseline.md`），本地快照在 `./pi/packages/`。

S31 收的是四件事，全部发生在"事件流到人眼之间"那一层：

| 缺陷 | 现象 |
|---|---|
| 并发工具共用一行状态 | 第二个工具开始时两个状态片段挤在同一行，第一个结束时一个 `\r\x1b[K` 把两个都擦掉 |
| 多个文本块共用一个行缓冲 | 协议允许一条消息有多个 `text` 块，REPL 里它们拼成一句 |
| text 模式只输出最后一条助手消息 | `braid -p "A" "B"` 的第一条回答付过钱却不出现在 stdout |
| 管道读端关闭时没有处理 | `BrokenPipeError` 冒到进程边界，stderr 里出现追踪，退出码变成 120 |

---

## 1. 原项目如何实现

### 1.1 一个工具一个组件，并发由布局承担

`ToolExecutionComponent`（`pi/packages/coding-agent/src/modes/interactive/components/tool-execution.ts:31-65`）
每次工具调用一份实例，`updateDisplay()` 决定这张卡片占几行；`packages/tui` 的差分渲染器
把整棵组件树渲成新的一帧，与上一帧比对后只移动光标、重写变化的行。

并发在组件树里不构成问题：两个工具是两棵子树，各自占自己的行区间。一个工具结束只重画
它那几行，另一个的行不受影响。"状态行"这个概念在 Pi 里不存在——每个工具的状态就在它
自己的卡片里。

### 1.2 动画的节拍属于组件

`Loader`（`pi/packages/tui/src/components/loader.ts:10-30`）用固定帧表
`⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏`、`DEFAULT_INTERVAL_MS = 80`；`start()` 里起 `setInterval`，
每次推进 `currentFrame` 并请求重绘，`stop()` 清掉它。节拍放在组件里是因为组件持有
`TUI` 句柄，重绘是它的职责。

### 1.3 多个文本块各是一个组件

`assistant-message.ts:112-130` 遍历 `message.content`：每个 `text` 块
`addChild(new Markdown(content.text.trim(), ...))`，块之间
`addChild(new Spacer(1))`。块边界由布局保证，前面一块的最后一个字与后面一块的第一个字
不可能落在同一行。

### 1.4 print 模式只读最后一条助手消息

`print-mode.ts:139-160`：所有 `prompt` 跑完之后取 `state.messages` 的最后一条，是助手
消息就逐块打印 `text`。`pi -p "A" "B"` 的第一条回答因此不出现——上游没有把"每条提示
都输出"当成需求。

### 1.5 EPIPE 不在处理范围内

`core/output-guard.ts` 处理的是背压：`writeRawStdout` 把写入串成一条链，
`ENOBUFS` / `EAGAIN` / `EWOULDBLOCK` 重试；链上其他错误走
`void rawStdoutWriteTail.catch(() => process.exit(1))`，退出码 1，没有任何提示。
`EPIPE` 落在最后这条分支上。

Python 的默认处置不同：解释器启动时把 `SIGPIPE` 设成忽略（`signal` 文档 "General rules"：
*SIGPIPE is ignored (so write errors on pipes and sockets can be reported as ordinary Python
exceptions)*），写已关闭的管道抛 `BrokenPipeError`。同一份文档的 "Note on SIGPIPE" 给了
标准做法：捕获它、把 stdout 的文件描述符换成 `/dev/null`、以非零码退出。必须换描述符的
原因是解释器退出时还会刷一次标准流缓冲，那次刷写发生在 `sys.excepthook` 之后——只能看到
`Exception ignored` 与一段追踪，退出码被改写成 120。

---

## 2. 本次做了什么

| 文件 | 改动 |
|---|---|
| `render/stream.py` | 聚合状态行（`_running_tools` / `_render_status` / `_status_text` / `tick`）；`TextStartEvent` / `TextEndEvent` 强制行边界 |
| `modes/print_mode.py` | 每轮 prompt 结束立刻输出该轮文本；退出码取第一条非零；捕获 `BrokenPipeError` |
| `modes/repl.py` | 工具运行期间起 spinner 节拍任务；`_turn` 不把 `BrokenPipeError` 收成一行错误 |
| `modes/lifecycle.py` | `silence_broken_pipe()`、`BROKEN_PIPE_EXIT_CODE`（141） |
| `cli.py` | `main()` 捕获 `BrokenPipeError`；faux 脚本的 `text` 支持列表（多文本块 fixture） |

### 2.1 聚合状态行

行式渲染只有**一行**可以原地改写，所以并发的工具不能各占一行。状态行因此变成聚合的：

```mermaid
sequenceDiagram
    participant L as Agent Loop
    participant R as StreamRenderer
    participant T as 终端
    L->>R: tool_execution_start(read a.txt)
    R->>T: · 1 个工具运行中：read a.txt ⠋
    L->>R: tool_execution_start(bash ls)
    R->>T: \r\x1b[K · 2 个工具运行中：read a.txt、bash ls ⠋
    R->>T: （tick）\r\x1b[K · 2 个工具运行中：read a.txt、bash ls ⠙
    L->>R: tool_execution_end(read a.txt)
    R->>T: \r\x1b[K ✓ read a.txt · 2ms · 1B
    R->>T: · 1 个工具运行中：bash ls ⠙
    L->>R: tool_execution_end(bash ls)
    R->>T: \r\x1b[K ✓ bash ls · 5ms · 2B
```

三处细节都有理由：

1. **数量在最前**。一行只放得下两个标签（每个截到 28 列），总数告诉用户"还有几个没结束"。
2. **只列最近启动的两个**。`_running_tools` 是插入有序的字典，最后两项就是最近启动的；
   先启动的那些已经跑了一会儿，用户对它们的关注度低于刚起来的。
3. **结束时先擦、再写摘要、再重画余下的**。顺序反过来会把摘要和状态行写在同一行；
   只擦不重画，还在跑的第二个工具就没有状态了——这正是原来那条缺陷。

spinner 的节拍由 REPL 给：`Repl._turn` 在 prompt 期间起一个任务，每
`STATUS_TICK_SECONDS`（0.08 秒，与上游 `DEFAULT_INTERVAL_MS` 同值）调一次
`StreamRenderer.tick()`。渲染器自己不读时钟，理由写在模块注释里：一读时钟，"这一帧画
成什么样"就多了一个不可复现的输入，快照测试没法写。非 TTY 下 `tick()` 是空操作，
REPL 也就不起那个任务。

### 2.2 文本块边界

`TextStartEvent` 与 `TextEndEvent` 都调 `_finish_text()`：

- `TextStartEvent`：上一块可能停在半行（没有以换行结尾），先把它吐出去，新块从新行开始；
- `TextEndEvent`：块结束就是行结束，后面无论是第二块还是工具摘要，都不该接在这行后面。

只做其中一处会漏：只有 `TextEnd` 时，Provider 若没发 `text_end` 就进了下一块（协议允许
`text_end` 与 `text_start` 之间夹工具调用），两块仍然粘连；只有 `TextStart` 时，一条消息
只有一个块、块后紧跟工具摘要的情形仍然会粘。

### 2.3 每轮都输出

```mermaid
flowchart LR
    P1["prompt #1"] --> S1["记录 start=len(messages)"]
    S1 --> A1["await prompt"]
    A1 --> T1["_print_turn_text(start)<br/>打印第 1 轮文本块 + flush"]
    T1 --> P2["prompt #2"]
    P2 --> S2["记录 start"]
    S2 --> A2["await prompt"]
    A2 --> T2["_print_turn_text(start)<br/>打印第 2 轮文本块 + flush"]
    T2 --> C["exit_code = 第一条非零"]
```

按 `start` 切转录而不是看最后一条：第 n 轮的转录里仍有前 n-1 轮的内容，只看最后一条会把
历史重放一遍。`print(..., flush=True)` 是刻意的：管道断开要在这一轮就暴露出来，而不是
拖到退出时的收尾刷写（那时异常发生在 `finally` 里，收尾顺序会变得难读）。

退出码取**第一条**非零。一条提示被截断、被端点拒掉，进程整体就不算成功；用"最后一条
覆盖前面"的写法会让后面的正常回答掩盖掉前面的失败。

### 2.4 管道断开

`modes/lifecycle.py` 增加：

- `BROKEN_PIPE_EXIT_CODE = 128 + SIGPIPE`（141）。与 `SIGTERM` → 143 / `SIGHUP` → 129
  同一套约定：进程是被那个信号终止的，只不过在 Python 里它表现为异常。
- `silence_broken_pipe(stream)`：`os.open(os.devnull)` + `os.dup2` 换掉描述符，然后关掉
  多出来的那个 fd。此后剩下的写入落在空设备上，解释器退出时的刷写不再抛。

捕获点三处，缺一处就漏：`run_print_mode`（含 JSON 会话头那次写）、`Repl._turn`
（原本会被 `except Exception` 收成一行 `[错误]` 然后继续跑模型）、`cli.main`（兜住
事件循环收尾与 REPL 路径）。

---

## 3. 提炼出的 Agent 知识

### 3.1 行式渲染里，"状态"是唯一的全局资源

组件树里每个工具的状态是局部状态，冲突由布局消解。行式渲染只有一行能原地改写，所有
并发工具被迫共享它——共享就意味着要有一个聚合视图（数量 + 最近的标签）和一套"谁结束
谁重画"的协议。换成 TUI 之后这套聚合逻辑会整体消失，因为它解决的是渲染方式的限制，
不是工具执行的语义。

### 3.2 可测的渲染器不能读时钟

动画必须有节拍，节拍必须有时间源。把时间源留在渲染器里，任何一帧的输出都依赖"运行了
多久"，快照与逐字断言全部失效。让调用方推进（`tick()`）之后，渲染器仍然是"事件 → 文本"
的纯映射，节拍的正确性单独用一条实时用例覆盖。

### 3.3 输出的单位是"用户的一次输入"，不是"进程的一次运行"

上游的 print 模式把输出放在进程末尾，隐含假设是"一次运行一次提问"。多条提示是一等
需求（`-p A B`、`--mode json` 的事件流都是逐条推进的），输出就该跟着提示走。判断标准
只有一条：**用户为哪一次输入付了钱，哪一次输入就该有可见的结果**。

### 3.4 退出码是给管道另一端的返回值

`0` / `1` 只是最常见的两档。管道消费者（`head`、`jq`、CI 的 wrapper）能区分"正常结束"、
"业务失败"、"被信号打断"三类，前提是调用方按约定给出 `128 + signum`。把 `BrokenPipeError`
报成 1 会让"我看完了前几行"和"你的程序出错了"变成同一件事。

### 3.5 并发在 UI 层的两种代价模型

| 渲染方式 | 并发工具 | 代价 |
|---|---|---|
| 组件树 + 差分渲染 | 天然并行，各自一块区域 | 要维护每个组件占几行；估错就整屏错位 |
| 单行原地改写 | 必须聚合成一行 | 丢失"每个工具各自一行"的信息，只剩数量与最近两个 |

这条对比解释了 P-59 的取舍：不做全屏 TUI 就要接受聚合状态行这种折中，而不是"两条都占"。

---

## 4. 如何验证

### 4.1 定向测试

```bash
uv run pytest packages/braid-coding-agent/tests/repl/test_render.py \
  tests/cli/test_print_mode.py -q
# 53 passed

uv run pytest packages/braid-coding-agent/tests/repl/ tests/cli/test_repl.py -q
# 96 passed
```

| 文件 | 用例数 | 本切片新增覆盖 |
|---|---:|---|
| `tests/repl/test_render.py` | 34 | 第二工具改成聚合行（`\r\x1b[K` 原地替换）、第一个结束时重画剩余、三个工具只列最近两个、`tick()` 推进帧且空闲不写、非 TTY 并发全程静默、多文本块各占一行、块结束后工具摘要另起一行 |
| `tests/repl/test_repl_loop.py` | 17 | 工具卡住时 spinner 真的在动（REPL 起的节拍任务存在） |
| `tests/cli/test_print_mode.py` | 19 | 两条提示两条输出、首条失败决定退出码、多文本块各占一行、读端关闭退出 141 且 stderr 无追踪（text 与 JSON 各一条） |
| `tests/cli/test_repl.py` | 8 | 多文本块在 REPL 里分行、并发工具各得一条摘要且无控制字符 |

渲染相关用例同时覆盖 `live=True`（交互终端）与 `live=False`（管道/日志）两种取值：
`test_live_mode_overwrites_the_status_line`、`test_second_concurrent_tool_rewrites_the_same_status_line`、
`test_first_tool_end_keeps_the_second_on_the_status_line`、`test_status_line_lists_only_the_two_most_recent_tools`、
`test_tick_advances_the_spinner_only_while_tools_run` 用 `live=True`；
`test_snapshot_text_and_tool_at_eighty_columns`、`test_parallel_tools_keep_their_own_labels`、
`test_concurrent_tools_stay_silent_outside_a_tty`、`test_text_blocks_are_rendered_on_separate_lines` 用 `live=False`。

管道断开那条用例的构造方式：先 `os.pipe()`，把读端交给 `head -c 0` 并等它退出，再把
CLI 的 stdout 设成写端。读端此时已关闭，写入必然 `EPIPE`——不依赖时序，也不依赖 `head`
的实现细节。

### 4.2 全量

```bash
make verify
# uv run ruff check .            → All checks passed!
# uv run ruff format --check .   → 239 files already formatted
# uv run pyright                 → 0 errors, 0 warnings, 0 informations
# uv run pytest -q               → 1351 passed, 40 deselected
```

### 4.3 反向实验

| 撤掉的改动 | 变红的用例 | 实际输出 |
|---|---|---|
| `TextStart`/`TextEnd` 不调 `_finish_text()` | `test_each_text_block_starts_on_its_own_line` | `['第一段。第二段。'] != ['第一段。', '第二段。']` |
| 状态行改回"追加写、结束时不再重画" | `test_second_concurrent_tool_rewrites_the_same_status_line`、`test_first_tool_end_keeps_the_second_on_the_status_line` | 屏幕内容变成 `· 1 个工具运行中：read a.txt ⠋ · 2 个工具运行中：read a.txt、bash ls ⠋ \r\x1b[K✓ read a.txt · 2ms · 1B`，第二个工具的状态被第一刀擦掉 |
| `_print_turn_text` 挪回"全部提示跑完只打印一次" | `test_text_mode_prints_every_prompt_answer`、`test_text_mode_keeps_the_first_failure_as_the_exit_code` | stdout 只剩 `第二条回答。`，退出码 `0`（首条的 `length` 丢失） |
| 去掉两处 `except BrokenPipeError` | `test_closed_pipe_exits_141_without_traceback`、`test_closed_pipe_in_json_mode_fails_before_the_model_runs` | `BrokenPipeError: [Errno 32] Broken pipe` 追踪 + `Exception ignored`，退出码 `120` |
| `_start_status_ticker` 恒返回 `None` | `test_status_ticker_animates_while_a_tool_runs` | 状态行只出现一次（`assert 1 >= 2` 失败） |

### 4.4 真实端点

```bash
uv run --env-file .env pytest tests/cli/test_print_mode_live.py -m network -q -s
# [live] requests=2 answers=['苹果', '香蕉']
# 1 passed
```

两次请求各要一个词的回答：两行都在 stdout，顺序与提示一致。这条补的是"真实端点下
两轮 run 之间转录会增长"这个离线断言碰不到的路径——`_print_turn_text` 按 `start` 切片，
切错就会把第一轮的答案重放或把第二轮的答案吞掉。

### 4.5 已知限制

- 状态行仍受 P-63 的折行宽度限制：40 列以下的终端会把 `· 2 个工具运行中：… ⠋` 折成两行，
  第二次重画只擦掉其中一行。
- 动画只在真实终端出现。重定向到文件、CI、`tmux capture-pane` 之外的抓取方式只能看到
  每个工具的摘要行。
- `head -c 0` 那条用例假设读端先于第一次写关闭；读端很慢时 CLI 会先把小量输出写进管道
  缓冲，那条路径退化成正常结束。
- 每块 `flush` 在超大输出的管道里多出 syscall；当前产物是对话文本，量级不构成瓶颈。
