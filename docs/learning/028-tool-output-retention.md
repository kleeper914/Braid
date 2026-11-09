# 028 — 完整输出的归属：让 `braid-bash-*.log` 有目录、有上限、有寿命

> 对应切片：S32（`plan/2026-10-30-existing-defects.md`）
> 实现：`packages/braid-coding-agent/src/braid_coding_agent/tools/output_store.py`（新增）、
> `tools/output_accumulator.py`（改为向仓库要路径）、`tools/bash.py`（构造参数）、
> `tools/__init__.py`（`create_encoding_tools`）、
> `session/agent_session.py:643-665,1018-1040`（`tool_outputs` 与 `dispose` 释放）、
> `cli.py:190,276-283,396-401,820-930`（`--keep-tool-output` 与装配顺序）
> 上游：`pi/packages/coding-agent/src/utils/output-files.ts`（全文 34 行）、
> `core/tools/output-accumulator.ts:239-256`（`ensureTempFile`）、
> `core/bash-executor.ts:60-70`（同一套函数）
> 前置阅读：[012](./012-encoding-tools.md)（输出累积器怎么留尾部）、
> [014](./014-agent-session-orchestration.md)（`dispose` 的位置与顺序）、
> [026](./026-loop-guards.md)（另一类"资源必须有上界"的护栏）

---

## 1. 原项目如何实现

### 1.1 上游只有一个函数决定输出文件去哪

`output-files.ts` 是整个仓库里创建输出文件的唯一入口，注释写得很直白：

```ts
/** Every output file is created here, so where they are stored can change in one place. Today they
 * go to the OS temp directory. */
```

三行实现：`join(tmpdir(), `${prefix}-${randomBytes(8).toString("hex")}${extension}`)`，创建时
`mode: 0o600`、`flag: "wx"`（不跟随别人放在那个路径上的链接）。累积器
（`output-accumulator.ts:245-256`）与 bash 执行器（`bash-executor.ts:66`）都调它。

把"位置"收在一处是好设计：要改目录只改一个函数。这条设计的好处在一个切片之后才显出来，
S32 要做的正是改这个"一处"。

### 1.2 上游没有清理，也没有人负责

在 `pi/packages` 下搜索 `unlink`、`rmSync`、`rm(`，命中的全是测试与 evals 自己的临时目录。
产品代码里没有任何删除输出文件的路径。

上游的立场是"临时目录由操作系统收拾"。这个假设在 macOS 上大体成立（`/var/folders` 会在
重启或磁盘压力下被清），在 Linux 上不成立：`/tmp` 通常挂到重启，几十 GB 的机器跑一周长任务
就能攒出可观的一堆文件。更麻烦的是 `read_full_output` 的路径已经进了工具结果，也就进了
转录：一把 `braid-bash-a1b2c3d4.log` 的名字会跟着会话文件活很久，文件却没有人管。

### 1.3 两处成熟实现怎么处理同一件事

| | 目录 | 清理触发 | 保留窗口 |
|---|---|---|---|
| **OpenCode** | `$DATA_DIR/tool-output/tool_<id>`，所有项目共用一个目录 | 每小时一次的全局定时任务 | 7 天 |
| **Claude Code** | `~/.claude/projects/<project>/<session-uuid>/tool-results/` | 进程启动时扫描 | 30 天（`cleanupPeriodDays`） |
| **Pi（上游）** | `<tmpdir>/pi-bash-<hex>.log` | 没有 | 无 |

三处的目录形态各不相同，清理时机却指向同一条规则：**按时间清，不按"会话还在不在"清**。
Claude Code 的文档把这个理由写在明面上，那些路径已经进了会话记录，删早了，恢复会话时
模型拿到的就是一个打不开的路径。

两处还共享第二个特征：清理动作挂在**进程启动**或**定时器**上，不挂在每次写文件上。写文件
是热路径，一次 `stat` 加一次 `unlink` 就可能落在一条正在跑的大命令中间。

### 1.4 缺陷在 ppi 里的形状

三段代码凑出一条完整的泄漏链：

- `output_accumulator.py:198-203`（改前）的 `close()` 只 `handle.close()`；
- `bash.py:127-141`（改前）把 `full_output_path` 同时写进结果文本与 `details`；
- 全仓库没有第二处碰过这个路径。

结果：每一条超过 50KB 的命令留一个文件，会话结束后它既不在任何索引里，也没有到期时间。
`docs/learning/012` §1.4 画过这条链路，当时只到"文件能被 `read` 回来"为止，没往后写。

---

## 2. 本次做了什么

### 2.1 三条策略，各管一件事

```mermaid
flowchart TD
  subgraph 会话开始
    A[create / open / in_memory] --> B[ToolOutputStore.for_session]
    B --> C{keep?}
    C -- 否 --> D[清扫同级会话里超过 7 天的 outputs]
    C -- 是 --> E[跳过清扫]
    D --> F[算出目录]
    E --> F
  end
  subgraph 每条大输出命令
    F --> G[open_output_file]
    G --> H[登记进 _paths 并标记为打开]
    H --> I{超过 20 个?}
    I -- 是 --> J[删最旧的、且不在打开集合里的]
    I -- 否 --> K[不删]
  end
  subgraph 会话结束
    K --> L{内存会话?}
    L -- 是 --> M[删除整个会话输出目录]
    L -- 否 --> N[保留，等 7 天清扫]
  end
```

**目录归属**。落盘会话用 `<会话目录>/<会话 id>/outputs/`，与 `.jsonl` 文件同级不同名，
这正是 Claude Code 的形状。内存会话（`--no-session`）用
`<系统临时目录>/braid-session-outputs/<会话 id>/outputs/`：它没有转录可恢复，退出即失去引用，
所以 `dispose` 直接删掉。

**数量收敛**。每个会话最多 20 个文件，新建时删最旧的。上限保护的是单次长会话，一个跑两小时
的 REPL 可以产生上百条大输出，靠时间窗口拦不住。

**时间清扫**。会话开始时扫一遍同级会话目录，删掉 `outputs` 修改时间超过 7 天的，空掉的
会话目录一起移除。清扫范围是当前 `--<cwd>--` 这一层，不是整个 `sessions` 树：启动路径上
只碰一个目录，不会因为用户攒了三年的会话而变慢。

### 2.2 文件映射

| 上游 | ppi | 差异 |
|---|---|---|
| `createOutputFilePath()`，`tmpdir()` 固定 | `ToolOutputStore.for_session()` 按会话算目录 | 目录从"全局一处"变成"会话一处"，`--session` 与 `--no-session` 走不同根 |
| `writeOutputFile` / `createOutputFileStream`（`mode 0o600`、`flag wx`） | `open_output_file()` 用 `tempfile.mkstemp` | `mkstemp` 本身即 `O_CREAT\|O_EXCL` 加 `0o600`，语义等价；多返回一个已打开的描述符，省掉一次 `open` |
| `OutputAccumulatorOptions.tempFilePrefix` | `OutputAccumulator(store=..., temp_prefix=...)` | 前缀保留，目录来源改成仓库 |
| 无 | `prune()` / `release()` / `sweep_expired_outputs()` | 新增的三条生命周期动作 |
| 无 | `--keep-tool-output` | 关掉全部三条删除路径 |
| `bash-executor.ts` 与工具各建一次流 | 只有 `bash` 一个生产者 | 本仓库没有独立的 bash 模式（P-61），入口本来就只有一个 |

### 2.3 装配顺序：工具跟着会话重建

改前的 `run_cli()` 先 `create_encoding_tools(cwd)`、再建 `SessionManager`。`bash` 的输出目录
属于会话，这条顺序就必须倒过来。连带的变化是 `build_session()` 内部重建工具与
`PromptBuilder`：

```python
store = ToolOutputStore.for_session(target, keep=args.keep_tool_output)
tools = [t for t in create_encoding_tools(cwd, output_store=store) if t.name in selected]
builder = PromptBuilder(cwd=cwd, tools=tools, ...)
```

`/clear`、`/resume`、RPC 的 `new_session` 都会换掉 `SessionManager`。旧的会话先 `dispose`
（REPL 的 `_switch_session` 与 RPC 的 `_new_session` 都是这个顺序），新的会话拿到新的输出
目录。工具实例随之重建，顺带保证了"工具闭包里捕获的目录"永远指向当前会话。

`--tools` 白名单的校验因此改成对着 `ENCODING_TOOL_NAMES` 常量做，不再需要先把七个工具造
出来。多造一次七个工具没有代价，但"校验用的工具"与"实际跑的工具"是两批对象，容易在日后
的改动里分叉。

### 2.4 与缺陷计划的三处差异

**计划要求 `SessionManager` 记录输出文件条目。** 没有做。工具结果的 `details.full_output_path`
已经在会话文件的 `message` 条目里，再加一种 entry 类型等于把同一条信息存两遍，还要升
`CURRENT_SESSION_VERSION`（v3 → v4）并为旧文件写迁移。多存一份换来的能力是"清扫时能判断
文件是否还被引用"，而本实现按时间清，不需要这个判断。

**计划要求"会话退出时删除未被引用的文件"。** 没有做，理由见 §3.2：退出即删会与"恢复会话后
路径仍有效"直接冲突，而两条要求出自同一份计划。两处成熟实现都选择按时间清，这条要求按
它们的做法处理，差异记在 PARITY P-102。

**计划说"内存会话使用可配置临时目录"。** 做了，`for_session(..., memory_root=...)`。
默认值是系统临时目录下的 `braid-session-outputs`；参数存在的原因是测试要把产物圈在自己的
目录里，不去污染真实的临时根。

### 2.5 已知限制

- **清扫只覆盖当前 cwd 的会话目录。** 换到另一个项目跑，那个项目的历史输出要等到你在
  那里启动进程才会被清。这是"启动时清扫"这条设计的固有代价，Claude Code 的做法是扫整个
  `projects/` 树，代价是启动变慢。
- **`--session` 指向只读目录时 `bash` 落盘会失败。** 改前文件写到 `/tmp`，与工作区权限无关；
  改后目录跟着会话文件走。失败是立即的、消息里带 `EACCES` 与完整路径，模型能看到原因。
- **数量上限按"目录里的文件"算，不按"模型还在引用的文件"算。** 同一次会话里的第 21 条大
  输出会让第 1 条消失，前几轮工具结果里的那个路径就失效了。要按引用算就得解析整棵转录，
  收益不足以抵掉这个复杂度。
- **单个文件没有大小上限。** `yes` 跑十分钟能写出几十 GB 的一个 `.log`。上游也没有这个限制。
  这是输出累积器的问题（`max_bytes` 只约束展示，不约束落盘），本条切片不动它。

---

## 3. 提炼出的 Agent 知识

### 3.1 工具产物的所有权在 harness，不在工具

`bash` 工具知道"我需要一个地方写完整输出"，不知道"这个文件该活多久"。把两者分开之后，
工具只剩一句 `store.open_output_file(prefix)`，目录、上限、寿命集中在三十行里。

这条分工在别的工具上同样成立：MCP 的二进制资源、截图、导出文件、codemode 的中间产物，
都会遇到同一个问题。判断标准是"谁的生命周期更长"，文件活得比一次工具调用久，它的
生命周期就不该由工具决定。

### 3.2 引用即契约：为什么不能退出即删

工具结果里写了一个路径，模型下一轮就可能 `read` 它。这条引用关系一旦写进转录，就与
"进程还活着"脱钩了：会话文件可以存三天再恢复，恢复后的模型看到同一句话，会做同一个动作。

于是有两个选择。要么在会话结束时删掉文件，同时接受恢复后的 `read` 失败；要么让文件活过
进程，用时间窗口兜住增长。成熟实现都选后者，因为前者的失败是**静默的**：模型拿到一个
`File not found`，它不会说"这个文件被清理了"，它会换个办法猜，或者干脆编一段输出。

由此得到一条通用约束：**写进转录的外部标识符，必须有一个覆盖转录寿命的保留期。**
截图路径、导出文件、子代理的工作目录都适用。

### 3.3 两类上限解决两个不同的问题

时间窗口拦不住单次长会话，数量上限拦不住"每天开五个新会话"。两者的分工：

```mermaid
flowchart LR
  subgraph 单次会话
    A1[第 1 条大输出] --> A2[...] --> A3[第 100 条大输出]
    A3 -.-> A4["数量上限在这里生效<br/>20 个文件封顶"]
  end
  subgraph 多次会话
    B1[周一 5 个会话] --> B2[周二 5 个会话] --> B3[一个月后]
    B3 -.-> B4["时间窗口在这里生效<br/>7 天后整目录消失"]
  end
```

只做数量：会话一多，磁盘还是涨。只做时间：一个跑两小时的会话能在 7 天内写出几十 GB。

### 3.4 会话是资源的自然边界

`AgentSession.dispose()` 已经是"这次会话结束了"的唯一信号：取消在跑的 run、取消退避、
通知扩展、退订事件。输出目录的释放挂在这里，与 MCP 子进程的关闭（S25 的
`session_shutdown`）是同一个位置、同一条理由。

反过来说，`dispose` 里做删除必须保证"在此之前没有别的东西还在写"。这一点由
`await self._agent.wait_for_idle()` 提供，`release()` 排在它后面。把释放放在 `dispose`
开头，一次还没收尾的 `bash` 就会往一个刚被删掉的目录里写。

### 3.5 并发时删文件的顺序问题

并行工具调用（S07）意味着同一时刻可能有多个累积器各自持有打开的文件。数量上限要删"最旧
的"，而"最旧的"可能正是另一个累积器正在写的那一个。

删除之后 POSIX 仍然允许原持有者继续写（inode 还在），但 `read_full_output` 会先
`os.path.getsize(path)`，拿到的就是 `FileNotFoundError`，一次工具调用凭空变成失败。

处理办法是给仓库一个"打开集合"：`open_output_file` 把路径放进去，`close_output_file`
取出来，`prune` 跳过集合里的。上限因此可能被临时突破一两个文件，等它们关闭后下一次
`prune` 补上。宁可短暂超限，也不要删掉正在写的文件。

---

## 4. 如何验证

### 4.1 离线

```text
uv run pytest packages/braid-coding-agent/tests/tools/test_output_store.py -q
13 passed

uv run pytest packages/braid-coding-agent/tests/tools/test_bash.py -q
15 passed

uv run pytest tests/cli/test_tool_outputs.py -q
7 passed

uv run pytest -q
1168 passed, 27 deselected

make verify
ruff / format / pyright 全通过
```

新用例覆盖的面：

| 用例 | 固定了什么 |
|---|---|
| `test_persisted_session_writes_beside_its_session_file` | 目录等于 `<会话目录>/<id>/outputs`，路径是绝对路径 |
| `test_memory_session_writes_under_the_temp_root` | 内存会话落在 `braid-session-outputs/<id>/outputs` |
| `test_nothing_is_created_before_the_first_oversized_command` | 小命令不建目录 |
| `test_oldest_files_are_dropped_beyond_the_limit` | 上限 3、写 5 个，只剩后 3 个 |
| `test_a_file_still_being_written_survives_pruning` | 正在写的文件不被删 |
| `test_resuming_a_session_reclaims_the_files_already_there` | 新实例接管目录里已有的文件 |
| `test_expired_output_directories_are_swept` | 过期目录被删，空掉的会话目录一起移除 |
| `test_session_start_sweeps_before_writing` | 清扫挂在取仓库这一步 |
| `test_memory_session_deletes_its_outputs_on_release` | 内存会话退出后目录不存在 |
| `test_persisted_session_keeps_its_outputs_after_release` | 落盘会话退出后文件还在 |
| `test_keep_disables_pruning_sweeping_and_release` | `keep` 三条路径全关 |
| `tests/cli/test_tool_outputs.py`（7 条） | 进程边界：落盘位置、恢复时收敛、启动清扫、`--keep-tool-output`、内存会话退出即空、帮助文本 |
| `test_full_output_path_is_absolute_and_private`（bash） | 路径绝对、权限 `0o600` |

### 4.2 反向实验

三次都是手工改一行、跑测试、改回来。

**撤掉数量收敛**（`prune` 直接 `return []`）：

```text
FAILED test_output_store.py::test_oldest_files_are_dropped_beyond_the_limit
FAILED test_output_store.py::test_a_file_still_being_written_survives_pruning
FAILED test_output_store.py::test_resuming_a_session_reclaims_the_files_already_there
FAILED test_tool_outputs.py::test_resuming_a_session_prunes_the_output_directory
4 failed, 16 passed
```

进程级那条直接打出 `上限是 20，实际 25`，目录里连最早的 `braid-bash-old-00.log` 都还在。

**撤掉启动清扫**（把 `sweep_expired_outputs` 那行换成 `if keep: pass`）：

```text
FAILED test_output_store.py::test_session_start_sweeps_before_writing
FAILED test_tool_outputs.py::test_expired_session_outputs_are_swept_on_startup
2 failed, 18 passed
```

库层那条 `test_expired_output_directories_are_swept` 仍然通过，它直接调清扫函数，本来就不该
受装配影响。这也说明两个层次各自有独立的失败点。

**撤掉内存会话释放**（`release` 直接 `return`）：

```text
FAILED test_output_store.py::test_memory_session_deletes_its_outputs_on_release
FAILED test_tool_outputs.py::test_memory_session_removes_its_outputs_when_the_process_exits
2 failed, 18 passed
```

第二条打出的残留路径正是 `.../T/braid-session-outputs/<uuid>/outputs/braid-bash-xq_ugqvr.log`。

### 4.3 真实端点

**一次真实命令行实测**（DeepSeek，2 次请求）：

```bash
uv run --env-file .env python -m braid_coding_agent.cli --mode json \
  "用 bash 工具原样运行这条命令：seq 1 20000。不要加管道、不要重定向，运行完只回答最后一行。" \
  --model deepseek/deepseek-chat --cwd .scratch/s32-live/cwd \
  --session-dir .scratch/s32-live/sessions --no-context-files
```

事件流里的关键三条：

```text
session 6dfd27fd-8469-4de8-8133-0c677b262ccf
tool bash isError False
full_output_path .scratch/s32-live/sessions/6dfd27fd-.../outputs/braid-bash-d5nc3gqj.log
assistant [{'type': 'text', 'text': '20000'}]  stop stop
```

第一次请求 `input=1762 output=41`（模型决定调用 `bash`），第二次 `input=6097 output=2`
（它读到了尾部快照，答出最后一行）。

磁盘状态：

```text
$ ls -lR .scratch/s32-live/sessions/*/outputs
-rw-------  1 roy  staff  108894  braid-bash-d5nc3gqj.log

$ wc -l .../braid-bash-d5nc3gqj.log
20000 .../braid-bash-d5nc3gqj.log

$ head -1 .../braid-bash-d5nc3gqj.log ; tail -1 .../braid-bash-d5nc3gqj.log
1
20000
```

108894 字节正好是 20000 行 `seq` 的原始字节；权限 `-rw-------` 说明 `mkstemp` 的 `0o600`
生效了。

**清扫的现场验证**：把这个 `outputs` 目录的修改时间改成 2026-10-01，再用 faux 跑一次同一个
`--session-dir`：

```text
$ touch -t 202610010900 .scratch/s32-live/sessions/6dfd27fd-.../outputs
$ uv run python -m braid_coding_agent.cli --mode json "hi" --model faux/faux-1 \
    --script fixtures/scripts/hello.json --cwd .scratch/s32-live/cwd \
    --session-dir .scratch/s32-live/sessions --no-context-files
exit=0

$ ls -la .scratch/s32-live/sessions
2025-10-09T08-53-20-000Z_812c712a-....jsonl
2026-11-05T01-57-40-931Z_6dfd27fd-....jsonl
```

`outputs` 与它上面空掉的会话目录都不在了，两份 `.jsonl` 原样保留。这一条同时说明清扫只碰
输出目录，不碰会话文件。

**实测用例**：

```text
uv run --env-file .env pytest tests/cli/test_tool_outputs_live.py -m network -q -s
[live] 落盘 braid-bash-bb6msde_.log · 会话 db5cca83-6681-42c1-aacd-a6b1d2a24dd0 · message_end=4
[live] 模型回答：["[{'type': 'text', 'text': '20000'}]"]
[live] 复用目录 .../sessions/a34ea21e-.../outputs
2 passed in 6.22s
```

两条用例、两个进程、4 次请求（每条 2 次），低于文件里写死的进程上限 3。第二条在同一个会话
里再跑一次同一条命令，两次落盘的父目录相同，证明目录跟着会话走。

### 4.4 尚未覆盖

- **几十 GB 的单个输出**：`yes` 这类命令会写出一份没有上限的 `.log`，本条切片没有拦。
- **跨进程并发写同一个会话目录**：两个进程用 `--session` 打开同一个文件时，会话本身的问题
  由 S30 的文件锁处理；输出目录这边 `mkstemp` 不会撞名，但两边的 `prune` 各自只认自己看到
  的文件，上限可能被突破。S30 合入后这条会随文件锁一起消失。
- **Windows**：`os.scandir`、`tempfile.mkstemp`、`os.utime` 在实现层面跨平台，但权限断言
  （`0o600`）只在 POSIX 上有意义，本仓库的测试目前也只跑 macOS。
