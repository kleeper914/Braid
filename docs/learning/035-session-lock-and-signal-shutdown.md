# 035 — 会话文件的跨进程独占与终止信号收尾

对应切片 **S30**。上游基线 commit `911fbab32f2b4f98214c9043e788ad8aeb81c96e`
（2026-11-06 核对，见 `docs/learning/source-baseline.md`），本地快照在 `./pi/packages/`。

缺陷写在 `plan/2026-10-30-existing-defects.md` 的 S30 节，两件事：

- **会话文件没有跨进程锁**：两个 `braid --session <同一个文件>` 各自把文件读进内存、
  各自维护当前叶子、各自追加，父链交错成两棵树，恢复出来的上下文顺序不可预测；
- **RPC 只在 stdin EOF 时收尾**：`SIGTERM` / `SIGHUP` 走默认处置，进程立刻消失，
  在跑的 run 没有收尾，客户端收不到 `agent_settled`，会话文件可能停在半条记录上。

S30 给会话文件加一把 `flock` 独占锁，并把三种模式的终止信号收尾合并成一个函数。

---

## 1. 原项目如何实现

### 1.1 会话文件在 Pi 里没有任何锁

`pi/packages/coding-agent/src/core/session-manager.ts` 的写入路径只有三处：
`writeFileSync`（首次）+ `appendFileSync`（每次追加）+ 迁移时的整份重写。没有
锁原语，没有 pid 文件，没有"这个文件已经被打开"的检查。

上游确实用了 `proper-lockfile`，但只用在**共享配置**上：

| 上游位置 | 保护的东西 | 冲突时的行为 |
|---|---|---|
| `core/auth-storage.ts:86`、`:130` | `auth.json` 的读—改—写 | 等一下重试，最多几秒 |
| `core/settings-manager.ts:204` | `settings.json` | 同上 |
| `core/trust-manager.ts:147` | 信任目录 | 同步版本 `lockSync` |
| `extensions/mcp/oauth.ts:179` | 每个 MCP 服务器的 token 刷新 | 拿到锁才刷新 |

会话文件不在这个名单里。原因大概是：`pi` 的用法是"一个终端一个会话"，而会话文件
名带时间戳与 uuid，天然不重名。`--session` 这个入口打破了这条隐含前提——它让人
显式指向某个已有文件，于是"两个进程写同一个文件"变成可达状态。

### 1.2 终止信号在 Pi 里写了三遍

| 位置 | 模式 | 做了什么 |
|---|---|---|
| `src/modes/rpc/rpc-mode.ts:366-380` | RPC | `SIGTERM` + 非 Windows 的 `SIGHUP`，处理器调 `killTrackedDetachedChildren()` 与 `shutdown(143/129, signal)` |
| `rpc-mode.ts:726-743` | RPC | `shutdown()`：摘掉信号处理器 → 退订 → `runtimeHost.dispose()` → 停止读 stdin → `flushRawStdout()` → `process.exit(code)`；`SIGTERM` 那一支跳过 flush（终端可能已经没了） |
| `src/modes/print-mode.ts:50-66` | print / JSON | 同样的两个信号，`disposeRuntime()` 之后 `process.exit(143/129)` |
| `src/modes/interactive/interactive-mode.ts:4383-4410` | 交互 | 用 `prependListener` 抢在 `signal-exit` 之前，`shutdown({ fromSignal: true })` 先发扩展的 `session_shutdown`，再恢复终端 |

三份实现的形状一致：**装处理器 → 取消在跑的 run → dispose 运行时 → flush →
按 `128 + 信号编号` 退出**。差别只在"要不要先恢复终端"。

退出码 `143`（`SIGTERM`）与 `129`（`SIGHUP`）来自 `128 + signum`，这是 shell 与
systemd / supervisord 共同认的约定。

### 1.3 两种锁语义

| 方案 | 原子性来源 | 崩溃残留 | 适用 |
|---|---|---|---|
| `flock(LOCK_EX \| LOCK_NB)` | 内核在**打开文件描述**上加锁 | 描述符关闭即释放，被 `SIGKILL` 也不残留 | 同机、同文件系统的进程互斥 |
| `proper-lockfile` 的 `mkdir` 锁 | `mkdir` 的原子性 + 目录里的 mtime 心跳 | 靠"多久没心跳"判定过期，阈值内会误判 | 需要跨主机（NFS）或需要"锁持有者还活着吗"的判断 |

`proper-lockfile` 的做法是创建一个 `<path>.lock` **目录**，在里面写 mtime，定期
更新；第二个进程看到目录存在就重试，超过阈值没有心跳才认为对方死了。它必须这样
是因为 NFS 上 `flock` 不可靠，而"目录的 mtime"是它唯一能跨主机读到的存活信号。
代价是阈值内的误判：一个卡住 10 秒的进程会让别人以为它还活着。

本仓库的会话文件只在本机使用，用 `flock` 更合适：没有心跳、没有阈值、没有误判，
内核负责一切释放路径。

---

## 2. 本次做了什么

### 2.1 缺陷形状

修复前，两个进程并发追加同一份会话文件，得到的文件长这样（示意，条目用
`id/parentId` 表示）：

```mermaid
flowchart TD
    H["session 头"] --> A["u1（进程 A 的用户消息）"]
    A --> A2["a1（进程 A 的助手消息）"]
    A --> B2["a2（进程 B 的助手消息）"]
    A2 --> A3["u2（进程 A）"]
    B2 --> B3["u2'（进程 B）"]
    A3 --> X["……两条链各自续写"]
    B3 --> X
```

两个进程读到的叶子都是 `a1`，于是各自把下一条挂在 `a1` 下面。文件本身仍然合法
（每一行都是完整 JSON），但"当前分支"变成两条，恢复时取最后一条条目所在的路径，
另一条链上的消息凭空消失。没有任何报错，也没有任何日志。

### 2.2 文件映射

| 文件 | 改动 |
|---|---|
| `packages/braid-coding-agent/src/braid_coding_agent/session/lock.py` | 新增。`SessionFileLock`（`flock` / `msvcrt.locking` 非阻塞独占）、`SessionLockedError`、锁文件里的 pid 记录 |
| `session/manager.py` | `open()` 取锁（在读文件之前，锁对象传进构造器）；`_ensure_lock()` / `release_lock()` / `is_locked`；另两个取锁点是 `_persist_entry`（首次落盘之前）与 `_rewrite_file`（整份重写之前） |
| `session/agent_session.py` | `dispose()` 末尾 `self._session.release_lock()`：会话文件的交接点是 `dispose` |
| `modes/lifecycle.py` | 新增。`TerminationHandler`（SIGTERM/SIGHUP → 一次可等待的退出请求）、`shutdown_session()`（三种模式共用的收尾序列）、`exit_process()`、`exit_code_for()` |
| `modes/print_mode.py` | 收尾改走 `shutdown_session`；信号到达时取消当前 run，返回 143/129 |
| `modes/rpc.py` | `run()` 返回退出码；读循环抽成 `_read_loop()`；与 `TerminationHandler.wait()` 赛跑；`flush` 参数 |
| `modes/repl.py` | 装终止信号（banner 之前装）、`_on_termination()`；`/resume` 遇到锁给出可读错误；`_shutdown()` 改走 `shutdown_session` |
| `cli.py` | `--session` 撞锁转成 `CliError`（退出码 1）；RPC 信号退出后 `exit_process` |
| `examples/s09_session.py`、`s12_session.py` | 重开文件之前先交接锁；s12 的"恢复"改成 dispose → 重新打开 → 继续 |

### 2.3 取锁点：三个入口，一个不变量

```mermaid
flowchart TD
    subgraph open["open(path)：文件已存在"]
        O1["resolve 路径"] --> O2["SessionFileLock.acquire()"] --> O3["读 JSONL"] --> O4["迁移 / 建索引"]
    end
    subgraph create["create()：新会话"]
        C1["_new_session() 生成文件名"] --> C2["不取锁<br/>（一句话没说就不该落任何文件）"]
        C2 --> C3["append_message 出现 user/assistant"]
        C3 --> C4["_has_conversation() 为真"] --> C5["acquire()"] --> C6["O_EXCL 创建 + 一次写全"]
    end
    subgraph rewrite["_rewrite_file()：迁移与 fork"]
        R1["acquire()（已持有则跳过）"] --> R2["截断重写"]
    end
```

不变量只有一条：**任何会写这个文件的动作，都发生在取到锁之后**。三个入口分别是
"读之前"（`open`）、"写之前"（首次追加）、"重写之前"（迁移与 fork）。

`create()` 刻意不在构造期取锁。会话是懒落盘的（S09 契约：只有出现过 user/assistant
消息才建文件），如果构造期就取锁，一个"只切了模型就退出"的进程会在会话目录里留下
一个 `.lock`，而它对应的会话文件根本不存在——目录里会慢慢堆满没人认领的锁文件。

### 2.4 锁文件为什么不删

`flock` 锁在打开文件描述上，不在路径上。`release()` 里如果顺手 `unlink` 锁文件，
下一个进程会创建一个**新的 inode** 并在上面加锁，而第一个进程仍然锁着旧 inode。
两边都认为自己独占，这正是锁要防的事。

代价是每个会话文件旁边多一个几十字节的 `.lock`。它里面的内容只有一行 JSON：

```json
{"pid": 54612, "acquiredAt": "2026-11-08T10:21:33Z"}
```

这行 JSON 只服务于报错文本（"会话文件已被进程 54612 占用"），不参与任何判定。
判定只看 `flock` 的返回值。

不用"`O_EXCL` 创建锁文件 + 退出时删除"的理由是崩溃残留：进程被 `SIGKILL` 之后
没人删文件，下一个进程会因为一个死进程的残留文件永久打不开会话。
`tests/cli/test_session_lock.py::test_a_killed_holder_does_not_leave_a_stale_lock`
把这条做成了会失败的断言。

描述符包在 `io.FileIO` 里。裸 `os.open` 返回的整数描述符在对象被回收时不会关闭，
锁会一直挂到进程结束；包一层之后，"管理器对象没了"等于"描述符关了"等于"锁放了"。
显式 `release_lock()` 仍是确定性路径。

### 2.5 三种模式的信号路径

```mermaid
flowchart TD
    S["SIGTERM / SIGHUP"] --> H["TerminationHandler._on_signal<br/>记编号 + 唤醒等待者"]
    H --> R{"哪种模式"}
    R -->|RPC| R1["读循环与 wait() 赛跑<br/>信号赢 → 取消读循环"]
    R1 --> T["shutdown_session()"]
    R -->|print / JSON| P1["提示序列任务与 wait() 赛跑<br/>信号赢 → session.abort()"]
    P1 --> T
    R -->|REPL| I1["取消在跑的 run<br/>（输入没有可取消的句柄）"]
    I1 --> T
    T --> T1["dispose：abort run、等它落盘、释放会话文件锁"]
    T1 --> T2["drain：等后台 run 任务"]
    T2 --> T3["unsubscribe"]
    T3 --> T4["flush stdout"]
    T4 --> E["RPC / REPL：exit_process(128+signum)"]
    T4 --> E2["print：返回 128+signum"]
```

REPL 那一支多一句话：它此刻要么停在 `prompt_toolkit` 的读键上，要么停在一个不会
再来的管道 `readline` 上，两者都没有"取消"这个动作可以等。上游在这里同样是
`dispose` 之后 `process.exit()`。

### 2.6 收尾顺序：先定稿再退订

`shutdown_session()` 的顺序是 `dispose → drain → unsubscribe → flush`。看起来更
自然的写法是"先退订，再收尾"——连接都要断了，谁还听事件？实际效果是信号退出时
客户端一条收尾事件都收不到：

```text
事件序列: response, agent_start, turn_start, message_start, message_end,
          message_start, message_update          ← 到此为止
```

`dispose()` 里的 abort 会让在跑的 run 走到自己的 `finally`，那里才发
`message_end(aborted)` / `turn_end` / `agent_end` / `agent_settled`。先退订等于把这些
事件全部丢掉——而这正是客户端判断"这一轮结束了"的唯一依据。

改到正确顺序之后，同一场景是：

```text
事件序列: response, agent_start, turn_start, message_start, message_end,
          message_start, message_update, message_end, turn_end, agent_end, agent_settled
```

`unsubscribe` 仍然保留在序列里，它对"早该走"的订阅者有意义；会话自己在 `dispose`
末尾会 `clear()` 监听器，所以它对收尾事件没有影响。

### 2.7 为什么 RPC 与 REPL 收尾后直接结束进程

`exit_process()` 刷流出之后 `os._exit(code)`。理由在 `cli.py:_stdin_chunks` 的注释里
已经写过一半：RPC 的 stdin 读泵是一个**守护线程**，它阻塞在 `read1()` 上。

进程正常走到解释器收尾时，Python 会去清 `sys.stdin` 那块缓冲，而锁还握在那个线程
手里：

```text
Fatal Python error: _enter_buffered_busy: could not acquire lock for
<_io.BufferedReader name='<stdin>'> at interpreter shutdown, possibly due to daemon threads
```

进程因此以 `SIGABRT` 结束，退出码变成 `-6`，`143` 这个契约落不了地。
`asyncio.run()` 的收尾还要 join 默认线程池（`THREAD_JOIN_TIMEOUT` 是 300 秒），
等那个线程同样没有意义。

所以信号驱动的退出在**收尾做完之后**直接结束进程，与上游 `process.exit(143)` 是
同一个动作。MCP 子进程不会变成孤儿：`dispose()` 里的 `session_shutdown` 事件已经把
连接关掉（S25 的接线），外层 `finally` 的 `mcp_runtime.close()` 只是第二道保险。

print 模式没有这个线程，所以它按正常路径返回退出码。

### 2.8 与上游的有意差异

| 层面 | Pi 1.4.0 | ppi | 理由与代价 | 证据 |
|---|---|---|---|---|
| 会话文件并发 | 无锁，两个 `--session` 进程各自追加 | `<会话文件>.lock` 上的 `flock` 独占，第二个进程在装配阶段退出码 1 | 交错写产生的树无法恢复，而它不报错也不留日志；文件锁是唯一能在写入之前拦住的手段。代价：并发写同一文件从"静默损坏"变成"直接不能用"，多进程共享一个会话需要调用方自己排队 | `test_second_process_is_refused_and_names_the_holder` |
| 信号收尾 | 三份实现，各自 `dispose` + `process.exit` | 一个 `shutdown_session()` + `TerminationHandler`，三种模式共用 | 三份实现迟早分叉（上游 `CHANGELOG` 里 `#3212`、`#5080`、`#5724` 三次修补都是同一段逻辑）。代价：REPL 与 RPC 在信号路径上不能返回退出码，必须结束进程 | `test_repl_exits_on_sigterm_instead_of_hanging` |
| detach 子进程清理 | `killTrackedDetachedChildren()` | 没有这一步 | bash 工具没有 detach 模式（P-64），没有需要单独清理的进程组 | — |
| 退出码 | 143 / 129 | 143 / 129 | 一致 | `test_sighup_maps_to_129` |

---

## 3. 提炼出的 Agent 知识

### 3.1 会话文件是"单写者"资源

追加式 JSONL 看起来很适合并发追加：每行独立、O_APPEND 原子。危险的是**语义**层：
每行都带 `parentId`，写入者必须先知道"当前叶子是谁"。这个状态在内存里，读文件时
一次性建立，之后不再重读。两个进程各自持有一份快照，之后每次追加都在给自己的
快照续命。

所以并发安全的边界不在"行是否完整"，而在"树是否只有一棵"。锁保护的是这个不变量，
而它只能在写入之前保护——写完再检查已经晚了。

### 3.2 收尾顺序决定客户端看到什么

"退订 → 取消 → 释放"读起来最自然，实际会吞掉收尾事件。事件流的使用者靠
`agent_settled` 判断"这一轮结束了，可以发下一条"。收尾期间产生的每一条事件都属于
这一次 run 的结论，先退订等于把结论藏起来。

正确的顺序是"先让生产者把话说完，再摘掉耳朵"：`dispose → drain → unsubscribe`。
这条规则对所有"有订阅者 + 有生命周期"的组件都成立。

### 3.3 信号只是请求

`loop.add_signal_handler` 的回调排在事件循环里执行，不能 `await`。所以处理器只做
两件事：记住是哪个信号、唤醒等待者。真正的取消与落盘由主循环完成——那里才能
`await dispose()`，才能等 `wait_for_idle()`，才能保证 `aborted` 那条消息写完。

把"取消 run"直接写进信号回调（比如 `os._exit` 或 `sys.exit`）会让在跑的 run 停在
半途，会话文件最后一行可能是半条记录，客户端永远等不到 `agent_settled`。

### 3.4 退出码属于进程契约

`128 + 信号编号` 这个约定来自 shell 与进程管理器：`systemd`、`supervisord`、shell 的 `$?` 都按它
判断"是被信号带走的"。把它改成 1 或 0 会让进程管理器误判成"正常退出"或"应用错误"，
重启策略随之走错分支。

这条契约要落地，就不能让解释器在收尾时崩在别的地方。守护线程、未关闭的文件、
`asyncio` 的线程池 join，任何一处卡住都会把 143 变成 `-6` 或超时。

### 3.5 文件锁的语义要跟着文件系统走

`flock` 在 NFS 上不可靠，`proper-lockfile` 用 `mkdir` + mtime 心跳正是为了绕开这一点。
选型的第一步是回答"这个文件会不会被另一台机器打开"。本仓库的会话文件只在本机使用，
`flock` 的"描述符关闭即释放"就是最省心的语义；如果将来会话目录要放到共享盘上，
需要换成基于 `mkdir` 或 `fcntl.lockf`（POSIX 记录锁，NFS 上有实现）的方案。

---

## 4. 如何验证

### 4.1 本阶段测试

```bash
uv run pytest packages/braid-coding-agent/tests/session/test_lock.py -q        # 9 passed
uv run pytest packages/braid-coding-agent/tests/modes/test_lifecycle.py -q     # 5 passed
uv run pytest tests/cli/test_session_lock.py -q                             # 4 passed
uv run pytest tests/cli/test_signal_shutdown.py -q                          # 6 passed
uv run pytest packages/braid-coding-agent/tests/repl/test_repl_loop.py -q      # 16 passed
uv run pytest packages/braid-coding-agent/tests/session/test_agent_session.py -q  # 21 passed
```

新增用例 26 条：

| 文件 | 条数 | 覆盖 |
|---|---|---|
| `tests/session/test_lock.py` | 9 | 锁文件 pid 与 `0o600`、同进程第二个描述符被拒、释放后交接、幂等、`open` 撞锁、`create` 懒取锁、内存会话不取锁、`open` 一个不存在的路径会先占住 |
| `tests/modes/test_lifecycle.py` | 5 | 退出码约定、真信号（`os.kill` 本进程）唤醒等待者、信号先到再 `wait()` 不挂、收尾期间订阅仍在、`aborted` 消息写进文件且锁已释放 |
| `tests/cli/test_session_lock.py` | 4 | 真子进程占锁 → 第二个进程退出码 1 且指名 pid、文件字节不变、RPC 同样被拒、`SIGKILL` 不留死锁 |
| `tests/cli/test_signal_shutdown.py` | 6 | RPC 中途 SIGTERM（143 + `agent_settled` + `aborted` + 文件逐行可解析）、RPC 空闲 SIGTERM、SIGHUP→129、stdin EOF 仍是 0、print 模式 143、REPL 143 |
| `tests/repl/test_repl_loop.py` | +1 | `/resume` 撞锁时给出可读错误并留在原会话 |
| `tests/session/test_agent_session.py` | +1 | `dispose()` 之后锁已放开、文件能被重新打开 |

进程级用例覆盖的是"真信号"与"真子进程"。进程内递送信号与内核投递是两件事：
`loop.add_signal_handler` 的注册、`signal.set_wakeup_fd` 的唤醒、解释器收尾时守护
线程的锁竞争，只有真进程才会遇到。

### 4.2 全量测试

```bash
TMPDIR=/Users/roy/Workspace/ppi-tmp/s30-run5 uv run pytest -q
# 1336 passed, 39 deselected
```

`TMPDIR` 指向工作区同级的新建目录：沙箱不允许在系统临时目录里创建 `pytest-of-root`
（S27 记录过同一个环境问题），同一个临时根只能跑一次。

### 4.3 真实端点实测

```bash
TMPDIR=/Users/roy/Workspace/ppi-tmp/s30-live-final \
  uv run --env-file .env pytest tests/cli/test_signal_shutdown_live.py -m network -q -s
```

3 次请求（一次完整问答 + 一次被 `SIGTERM` 打断的问答 + 一次恢复后的追问），硬上限 3：

```text
[live] 模型 deepseek/deepseek-flash，请求数 3/3
[live] SIGTERM 退出码 143，收到 agent_settled=True
[live] 会话文件 2026-11-08T11-05-41-960Z_3b47e220-….jsonl：6 行 → 8 行
[live] stop     input=213 output=45
[live] aborted  input=0 output=0
[live] stop     input=243 output=796
[live] 恢复后的回答：'上一轮的对话是：你说"用一句话说明你在做什么"，我回答自己尚未开始…'
```

三处只能由真实端点证明的事：

- 被信号打断的那条助手消息 `stop_reason=aborted`，它的 `usage` 是 `0/0`——真实流被取消时没有任何一次完整的用量结算，这和"模型自己说完"的 45 / 796 个 token 区分得很清楚；
- 文件从 6 行变成 8 行：打断前的用户消息与打断后的 aborted 消息都落了盘，进程死掉之后另一个进程还能接着写；
- 恢复出来的上下文里有被打断那一轮的痕迹，模型在回答里复述了第一轮的问题与回答。

一个实测细节：`deepseek-flash` 默认开思考，`--max-tokens 200` 会被思考预算吃光、正文一个字都不出（`stop_reason=length`，text 模式退出码 1）。实测用 `--max-tokens 1500`，断言只要求收到任意一条 `message_update`。

### 4.4 反向实验

| 改动 | 结果 |
|---|---|
| 撤掉 `open()` 里的 `lock.acquire()` | `tests/cli/test_session_lock.py` 3 条 + `tests/session/test_lock.py` 2 条变红，5 条的失败信息都是 `DID NOT RAISE SessionLockedError`——第二个进程顺利打开并写进去了 |
| `shutdown_session` 改回"先退订再 dispose" | 2 条变红：`test_shutdown_keeps_the_subscription_until_the_session_settles` 与 `test_sigterm_mid_run_settles_the_session_and_still_reports_settled`，后者打出"事件序列停在 message_update" |
| 撤掉 `_run_rpc` 里的 `exit_process(code)` | 3 条 RPC 用例变红，退出码变成 `-6`（`SIGABRT`：解释器收尾撞上守护线程持有的 stdin 缓冲锁） |

三处改动均已手动恢复，恢复后相关用例全绿。

---

## 5. 尚未覆盖

- **锁只保证跨进程互斥，不保证"同一进程内两个管理器"安全**：第二个管理器同样会被
  拒（`flock` 认的是打开文件描述），但这条规则没有在 `SessionManager` 的文档字符串
  之外加运行时兜底。想在同一进程里"看一眼正在写的会话"，目前需要先 `release_lock()`
  或者读一份拷贝。
- **没有读锁**：`flock` 支持 `LOCK_SH`，本切片只用独占模式。会话列表、导出这类
  只读场景将来可以考虑共享锁。
- **Windows 分支没有实测**：`msvcrt.locking` 的代码路径与 POSIX 对称，但本机没有
  Windows 环境，`test_signal_shutdown.py` 在 Windows 上整体跳过（没有 `SIGHUP`）。
- **SIGINT 在 RPC 里仍是默认处置**：Ctrl+C 会直接结束进程，不做收尾。上游同样没有
  为 RPC 注册 `SIGINT`——服务的正常停止信号是 `SIGTERM`。
- **`exit_process` 跳过 atexit 与缓冲刷新的其余部分**：只显式刷了 stdout / stderr。
  会话文件在 `dispose` 里已经 `fsync` 过，不受影响。
