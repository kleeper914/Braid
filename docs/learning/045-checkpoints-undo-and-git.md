# 检查点、撤销与 Git 集成

> 切片：S38（依赖 S36 权限引擎、S37 沙箱）
> 日期：2026-11-14
> 验证基线：`make verify` 1762 passed / 4 skipped / 50 deselected；DeepSeek 真实端点 4 次请求

## 1 现状与目标

### 1.1 前两刀留下的状态

S36 让"要不要执行"变成一句话，S37 让"执行之后最多能做什么"变成一个边界。两者都只回答
**能不能做**，没有回答 **做完之后怎么退回去**：

- `write` / `edit` 直接覆盖磁盘（`tools/write.py`、`tools/edit.py`）；
- `bash` 以当前用户权限跑任意命令（`tools/operations.py`）；
- 会话树能回退对话分支，但文件改动没有任何记录（`session/manager.py`）。

用户误删一个函数、模型整篇重写了一个文件、一条 `bash` 顺手改了三个文件——三条路径的
后果都只能靠用户自己的 git 或备份。README 当时对此只有一句"依赖 Git 工作流"。

### 1.2 三家工具的检查点形状

| 产品 | 存储 | 粒度 | 命令 | 与 Git 的关系 |
|---|---|---|---|---|
| Claude Code | 编辑前复制文件快照 | 每个被编辑的文件 | `/rewind`（会话与文件一起回退） | 不依赖 git |
| Codex CLI | 无独立检查点 | 补丁原子性 | 靠 git 手工回退 | 完全依赖 git 工作流 |
| OpenCode | 影子 git 仓库 | 每条消息一个提交 | `/undo`、`/redo` | 影子仓库，不碰用户 `.git` |
| Braid（本切片） | 影子 git 仓库 + 文件前像 | 每个用户回合 | `/undo`、`/redo`、`/diff` | 影子仓库 + 用户仓库的 `/commit` 等 |

三家共同的两条结论：**书签必须落在磁盘上**（否则进程一退就没了），**快照必须按内容
寻址**（否则一次会话结束时目录里堆满整份仓库的副本）。Braid 取 OpenCode 的影子仓库
路线，并补上 Claude Code 的文件前像：两条腿分别覆盖"树能看见的文件"与"树看不见的文件"。

### 1.3 本次补齐的能力

- 影子仓库：`<session_dir>/<session_id>/snapshots`，`GIT_DIR` 指它、`GIT_WORK_TREE` 指工作目录。
- 三层记录：会话基线树、每个用户回合的前后两棵树、`write`/`edit` 之前的文件前像。
- `CheckpointStore`：抓取、回合日志、撤销/重做栈、会话 diff、跳过规则。
- `GitWorkspace`：用户仓库上的 `status` / `commit` / `branch` / `worktree` / `log`。
- REPL：`/undo`、`/redo`、`/diff`、`/status` 的工作区一节、`/commit`、`/worktree`、`/git`。
- RPC：`undo`、`redo`、`get_diff`，`get_state.checkpoint`。
- 配置 `[checkpoint]` 与 `--no-checkpoint`。

## 2 实现

### 2.1 文件地图

| 文件 | 改动 |
|---|---|
| `checkpoint/git.py` | 新增：`Git` 运行器（argv 直传、`GIT_DIR`/`GIT_WORK_TREE` 隔离、超时、取消、固定配置） |
| `checkpoint/store.py` | 新增：`CheckpointStore`、`CheckpointTurn`、`FileChange`、`UndoResult`、`SessionDiff`、`CheckpointStatus`、`CheckpointSettings` |
| `checkpoint/workspace.py` | 新增：`GitWorkspace`、`CommitResult`、`WorktreeEntry` |
| `checkpoint/__init__.py` | 新增：对外导出装配与展示需要的东西 |
| `session/agent_session.py` | `checkpoints` 参数与属性；工具钩子里加"检查点先记、扩展后看"；`_run` 的开合回合；`dispose` 等会话级收尾 |
| `config.py` | `[checkpoint]` 解析与校验、`AgentConfig.checkpoint` |
| `cli.py` | `--no-checkpoint`、按会话构造 store、找不到 git 时的明确提示 |
| `modes/repl_commands.py` | 新增 `undo`/`redo`/`commit`/`worktree`/`git`；`diff` 接受 `--git`；`/rewind` 的说明改成"只剩会话树回退没做" |
| `modes/repl.py` | 五个新命令、`/diff` 改成会话 diff、`/status` 加工作区一节 |
| `modes/rpc.py` | `undo`/`redo`/`get_diff`、`get_state.checkpoint` |

新增测试：`tests/checkpoint/{test_git_runner,test_store,test_session_hooks,test_workspace,test_config_checkpoint}.py`、
`tests/cli/test_checkpoints.py`、`tests/cli/test_rpc_checkpoints.py`、`tests/cli/test_checkpoints_live.py`、
`fixtures/scripts/s38_write.json`、`fixtures/scripts/s38_edit.json`。
既有契约同步：`tests/repl/test_commands.py`（命令表多五条）。

### 2.2 执行链路

```mermaid
flowchart TD
    P[prompt 进入 _run] --> B["checkpoints.begin_turn()<br/>抓 before_tree"]
    B --> L[Agent 循环]
    L --> T{工具调用}
    T -->|write / edit| PRE["before_tool：读文件 → hash-object -w<br/>失败则拒绝这次调用"]
    T -->|bash| SHELL["before_tool：抓当前树"]
    PRE --> EXEC[tool.execute]
    SHELL --> EXEC
    EXEC --> POST["after_tool：bash 再抓一棵树<br/>记下 diff 到回合"]
    POST --> L
    L -->|没有更多工具| E["_run finally：end_turn()<br/>抓 after_tree + 树差异 + 文件前像差异"]
    E --> S["agent_settled"]
    S --> U{用户命令}
    U -->|/undo| R["恢复本回合改动过的路径<br/>push 到重做栈"]
    U -->|/redo| R2["恢复 after_tree 的对应路径"]
    U -->|/diff| D["baseline_tree ↔ 当前树"]
```

### 2.3 影子仓库：为什么不是用户的 `.git`

`git` 的位置由两个环境变量决定：`GIT_DIR` 指影子仓库，`GIT_WORK_TREE` 指工作目录。这一层
隔离的作用是三条硬约束：

1. **不许改用户的索引。** 用户可能正把一堆改动 `git add` 好准备提交；检查点往里写一条
   `git add -A`，他的暂存区就没了。
2. **不许改用户的历史。** 每次工具调用一个提交，会把 `git log` 变成一堵墙。
3. **不许依赖用户仓库的状态。** 未提交的改动、分离头指针、`git rebase` 中途——检查点在
   这些状态下都必须能用。

影子仓库有六项固定配置（`checkpoint/git.py` 的 `SHADOW_CONFIG`），其中四项直接影响内容
正确性：`core.autocrlf=false`（否则一次撤销会把 LF 文件写回 CRLF，整篇文件的 diff 都变脏）、
`core.fsmonitor=false`、`core.quotePath=false`、`gc.auto=0`。它们通过 `GIT_CONFIG_COUNT`
与 `GIT_CONFIG_KEY_n` / `GIT_CONFIG_VALUE_n` 注入每条命令，优先级高于用户的全局配置，
也不需要为每个键多跑一次 `git config`。

这套环境变量是 git 2.31 起的能力，更老的版本**静默忽略**。`init()` 因此查一次
`core.autocrlf` 的实际取值：生效就跳过，不生效才逐条写进仓库配置。查一次的成本是 55 毫秒，
不查的代价是"行尾转换跟着用户的全局设置走"，而那是唯一会让撤销改写用户文件字节的路径。

`git init` 放在第一次 `await` 时（`ensure_ready`），不在构造函数里：组合根需要同步地造出
store，而进程创建是异步的。代价是"仓库建不起来"这件事在第一次提问时才报出来，所以
`begin_turn` 的失败会直接抛到 `prompt()`，由界面原样显示。

### 2.4 三层记录，各管一件事

| 层 | 时机 | 记什么 | 用途 |
|---|---|---|---|
| 基线树 | 第一次使用 | 工作区全部文件的内容树 | `/diff` 的起点 |
| 回合树 | 每个用户回合开始与结束 | 前后两棵树 | `/undo`、`/redo` |
| 文件前像 | 每次 `write` / `edit` 之前 | 目标文件的内容 blob | 被 `.gitignore` 排除的文件 |

第三层不是冗余。`git` 不跟踪被忽略的文件，而模型完全可能改一个 `.env.local`：没有文件
前像，撤销会漏掉它。反过来，只有文件前像也不行——`bash` 可以改任意文件，根本不经过工具
钩子。两层叠起来才覆盖"模型能改的一切"。

三层的公共底座是 git 的对象库：内容相同就是同一个 blob，一棵树只记录路径与哈希。
`test_objects_are_deduped_by_content` 钉住这一点：新增一个与已有文件内容相同的文件，
对象目录只多出树对象，不多出 blob。

### 2.5 抓取的四步与跳过规则

`_capture()` 每次做四件事：

1. `git ls-files -z --cached --others --exclude-standard` 列出候选（跟随 `.gitignore`
   与本仓库的 `info/exclude`）；
2. 逐个 `lstat`：符号链接、硬链接（`st_nlink > 1`）、超过 `max_file_bytes`、当前用户
   读不到的文件全部跳过，并记进 `SkippedFile`；
3. 把消失的与跳过的路径从索引里删掉（`git rm --cached --ignore-unmatch`），把留下的
   路径批量加入索引（`git add --pathspec-from-file=- --pathspec-file-nul`，一次进程）；
4. `git write-tree` 得到树哈希。

跳过四类文件的理由各不相同：符号链接在树里是"链接目标"而不是内容，写回时会把链接变成
普通文件；硬链接写回会让另一个名字留在旧内容上；超大文件会把影子仓库撑成用户的第二份
仓库；读不到的文件会让整批 `git add` 失败——一个 0600 的别人的文件不该让所有回合的起点
都抓不到。

**会话目录落在工作区里时**（`--session-dir ./.sessions`），影子仓库会在自己的工作树里。
不排除它，下一次抓取会把上一次的对象库再抓一遍，体积与耗时按平方增长。所以
`_exclude_patterns()` 总会把快照目录自己写进 `info/exclude`；`test_snapshot_directory_inside_the_workspace_is_ignored`
钉住它（这条是踩出来的：一个只读了大输出的用例从 1.4 秒变成 59 秒）。

### 2.6 撤销是"改回去"，不是"回到过去"

`_restore` 只碰 `turn.changes` 里的路径：

- 树里的改动：`git read-tree <target>` 把索引对齐到目标树，再 `git checkout-index -f`
  只写这次要改的路径；
- 被忽略的文件：按 blob 逐个写回（`before` 为 `None` 就删掉）；
- **不做整树覆盖**。

整树覆盖的后果在两个会话同时改一个仓库时立刻显现：A 的撤销会把 B 刚创建的文件一起删掉，
因为那棵树里没有它。撤销属于"把这一回合做的事改回去"，不属于"把工作区拨回某个时刻"——
后者只有一个写入者时才成立。

例外是**没有改动清单的中断回合**（进程死在半路）：我们只知道起点树，只能整树恢复，
并且对"当前抓取里被跳过的路径"额外保护，绝不在恢复时删掉符号链接与硬链接。

### 2.7 回合边界与日志重放

一个回合是 `prompt()` 到 `agent_settled` 的全过程，包含自动重试、溢出恢复与"未验证改动"
的追问。撤销的粒度因此是"用户的一次要求"，不是"某一次工具调用"——后者在真实对话里
没有意义（改一个文件往往要 `read` + `edit` + 验证三步）。

回合日志 `<snapshots>/turns.log` 是**只追加的 JSONL**（后缀故意不是 `.jsonl`：会话目录下
按 `*.jsonl` 扫描的工具会把任何同名文件当成一份会话）。记录类型：

```text
{"type":"checkpoint","version":1,...}          文件头
{"type":"baseline","tree":"..."}               会话基线
{"type":"turn","id":"t1","sequence":1,...}     回合开始
{"type":"file","turn":"t1","path":"...","before":"<blob>"}   文件前像
{"type":"shell","turn":"t1","beforeTree":"...","afterTree":"...","changes":[...]}  命令前后
{"type":"turn_end","id":"t1","status":"closed","changes":[...]}
{"type":"undo","turn":"t1"}  {"type":"redo","turn":"t1"}  {"type":"clear_redo"}
```

重放时按顺序建回合，再按 `undo`/`redo` 记录恢复两个栈的形状。三条崩溃语义：

- 最后一行是半行（写入中途被杀）→ 忽略，与会话文件同一套规则；
- 中间出现坏行 → 抛 `CheckpointError`，不猜；
- 有 `turn` 没有 `turn_end` → 标成 `broken`，**照样进撤销栈**（撤销只需要起点树），
  重做不可用（没有可信的结束状态）。

压缩、恢复会话、换进程都不影响这条链：日志与仓库都在磁盘上，`test_history_survives_a_new_store_on_the_same_session`
与 `test_undo_and_redo_across_processes` 从两个方向钉住它。

### 2.8 与权限、沙箱的顺序

```text
PermissionEngine.authorize  →  allow / ask / deny
        ↓ allow
CheckpointStore.before_tool →  文件前像 / 命令前树
        ↓
扩展 before_tool_call       →  可改写结果或拦下
        ↓
tool.execute
        ↓
CheckpointStore.after_tool  →  命令后树与 diff
        ↓
扩展 after_tool_call
```

检查点排在权限之后：被拒绝的调用不该产生任何快照。排在扩展之前：扩展可能在钩子里拦下
调用，而检查点记的应该是**即将被执行**的那份参数。

`Git` 自己跑的 `git` 命令**不经过权限引擎，也不进沙箱**。这些命令是记账动作，由检查点发起，
与模型无关：`GIT_DIR` 在 agent 目录下，`write` 往往落在沙箱的白名单之外。把它们塞进沙箱只会
让"开了沙箱就没有撤销"。这一条写在 `checkpoint/git.py` 的模块文档里。

### 2.9 用户面

REPL 五个新命令，输出都以"改了什么"开头，而不是以"成功"开头：

```text
braid> /undo
撤销
· 已撤销第 1 回合 · 2 个文件 · 13:26:36
+ generated.txt
~ notes.txt
· 可撤销 0 个回合 · 可重做 1 个回合
```

`/diff` 默认看"本次会话改了什么"（会话基线 → 现在），`/diff --git` 退回工作树相对索引的
原始差异。`/status` 追加一节"工作区"，给出分支、改动处数、检查点计数与未纳入快照的文件。
`/commit` 的顺序固定为：看状态 → 看差异 → 问确认 → `git add -A` → `git commit`；不确认
就不暂存，`--no-verify` 一律不加。`/worktree` 与 `/git branch` 覆盖工作树与分支的基本操作，
`/git` 里没有 `commit`——它已经在顶层了。

### 2.10 RPC

`undo` / `redo` 返回 `{applied, message, files[{path,status}], undoDepth, redoDepth, turn?}`。
`applied=false` 是正常结果（栈空、回合没有结束状态），不是错误码：客户端据 `message`
决定提示什么。`get_diff` 返回 `{patch, files, baseline, truncated}`，`get_state` 多一个
`checkpoint` 字段。检查点没启用时三个命令都回 `success:false` 与
`Checkpointing is disabled in this runtime`——不让客户端以为"撤销成功但什么都没变"。

### 2.11 配置与失败方向

```toml
[checkpoint]
enabled = true
max_file_bytes = 2097152
exclude = ["node_modules/**", "*.log"]
```

两个失败方向是刻意相反的：

- **`write` / `edit` 之前拿不到前像 → 拒绝这次调用。** 一次改不动的编辑，好过一次撤不回
  的编辑。错误文本由 `CheckpointError` 带出来，进模型上下文。
- **`bash` 之后拿不到结束树 → 记录、继续。** 命令已经跑完、副作用已经发生，把它翻成错误
  只会让模型以为命令失败。错误进 `CheckpointStatus.last_error`，`/status` 说出来。

`end_turn` 本身**永不抛异常**：它在 `_run` 的 `finally` 里，抛出去会跳过 `agent_settled`。
这条约束是被一次真实故障逼出来的（见 4.3）。

## 3 设计取舍与 Agent 知识

### 3.1 用影子仓库，而不是复制文件

复制文件的做法（Claude Code）实现简单，但每份快照都是完整副本：一个 200KB 的文件改十次，
备份目录里就有 2MB。内容寻址把"同一份内容只存一次"变成存储层的性质，不需要任何清理策略。
代价是需要一个 `git` 可执行文件，以及所有读回都要过一次子进程。

选 git 还有第二个收益：`/diff` 的 unified diff 不需要自己实现。手写 diff 是另一类经典
错误来源（上下文行数、二进制文件、无换行结尾），交给 `git diff` 只要两棵树。

### 3.2 撤销按回合，不按工具调用

按工具调用撤销听起来更精细，实际不可用：模型完成一件事通常要 `read` + `edit` + `bash`
三步，用户想撤的是"这件事"，不是"第二步"。按回合也让撤销栈的形状与对话历史对齐——
用户看到的是问答，撤销的单位就该是问答。

### 3.3 撤销只碰本回合的文件

这条决定了一半的正确性。整树覆盖在单写入者场景下等价，但在两个会话同时改一个仓库时会
删掉别人的成果。`test_two_sessions_on_one_workspace_do_not_share_records` 用两个 store
改同一个工作区，A 的撤销必须留下 B 创建的文件。

### 3.4 拒绝必须是数据

`is_error=True` 只告诉模型"失败了"。带上"为什么"——文件读不出来、大小超过上限、工作区
之外的文件只能按绝对路径记——模型下一回合才有机会改方案（换路径、拆文件、请用户处理）。
这与 S36、S37 是同一条：**边界的存在方式，是它拒绝时交出的那份数据。**

工作区之外的文件不拒绝。`write`/`edit` 的路径来自参数，读它、存进对象库、撤销时按绝对
路径写回，这条路与前像机制完全一样；拒绝只会让"用 `--cwd` 指向子目录"的用户无法使用
检查点。`bash` 的跨目录改动仍然记不到，因为树的作用域就是工作目录。

### 3.5 隐藏的耦合：`/diff` 的基线

`/diff` 的基线是**会话第一次抓取时的树**，不是 `HEAD`。这带来一个必须说清的差异：会话
开始前就脏的工作区，`git diff` 会显示，`/diff` 不会。这是刻意的——"本次会话改了什么"
才是用户要问的问题；`git diff` 的问题由 `/diff --git` 回答。两边对同一批会话内改动的
结论必须一致，`test_session_diff_matches_git_diff_name_list` 用 `git status --porcelain`
对拍。

### 3.6 一个被检查点放大的老缺陷

`AgentSession.dispose()` 原来只等 `agent.wait_for_idle()`，也就是**内核** run 结束。会话层
的 `finally`（完成证据、`agent_settled`）在这之后才跑，而 `dispose` 紧接着就清空了监听器。
两者之间的窗口原来只有几个不产生 I/O 的 `await`，所以 `agent_settled` 通常还赶得上。

检查点在 `finally` 的最前面加了一次磁盘往返（`end_turn` 的抓取），窗口从微秒级变成几十
毫秒，RPC 的 SIGTERM 用例因此稳定地收不到 `agent_settled`：进程 0.23 秒后就退出，事件
还在 `end_turn` 里排队。

修法是把"会话层收尾"也纳入等待范围：`_run` 记住 `asyncio.current_task()`，`dispose` 在
`wait_for_idle` 之后 `gather` 它。这条约束写进了 `_run_task` 的注释：谁在 `finally` 里加
I/O，谁就得保证 `dispose` 等得到。

这是本切片唯一一处改动会话层关闭顺序的地方，也是最容易被忽略的一处：它不是检查点的功能，
而是检查点让一个既有的竞态变得必然发生。

## 4 验证

### 4.1 本阶段测试

```bash
TMPDIR="$(mktemp -d /Users/roy/Workspace/ppi-tmp/s38-stage-XXXXXX)" uv run pytest -q \
  packages/braid-coding-agent/tests/checkpoint \
  tests/cli/test_checkpoints.py tests/cli/test_rpc_checkpoints.py
# 74 passed in 55.73s
```

这些用例都是真进程、真 git、真文件系统：

- `test_store.py` 覆盖内容寻址、去重、删除恢复、忽略文件、符号链接与硬链接、超大文件、
  工作区之外的文件、排除模式、跨进程恢复、中断回合、两个会话互不覆盖、日志形状与重放；
- `test_session_hooks.py` 用真实 `AgentSession` + 真工具 + 脚本化模型，覆盖 `write`/`edit`
  前像、`bash` 归因、回合开合、压缩之后撤销仍可用、不可读目标被拒绝；
- `test_git_runner.py` 覆盖环境隔离、超时杀组、取消、stdin 直传、对象去重、`core.autocrlf`
  压过用户的全局配置；
- `tests/cli/*` 覆盖跨进程撤销/重做、`/diff` 与 git 对拍、`/status`、`/commit` 的确认与
  拒绝、非仓库报错、`/git`、`/worktree`、RPC 三个命令。

### 4.2 全量

```bash
TMPDIR="$(mktemp -d /Users/roy/Workspace/ppi-tmp/s38-final4-XXXXXX)" make verify
# uv run ruff check .            → All checks passed!
# uv run ruff format --check .   → 302 files already formatted
# uv run pyright                 → 0 errors, 0 warnings, 0 informations
# uv run pytest -q               → 1766 passed, 4 skipped, 50 deselected in 192.58s (0:03:12)
```

基线是 S37 的 1691 passed / 4 skipped / 49 deselected，本次新增 75 项（74 项离线 + 1 项真实端点）。
4 个 skip 仍是 S37 的内核沙箱验收用例，本机 `sandbox-exec` 无法应用 profile。
全量耗时从 82 秒涨到 193 秒，涨幅来自每个 CLI 子进程用例多付的一次 `git init` 与两三次快照
（性能边界见 5）。`Git` 的固定配置改用 `GIT_CONFIG_*` 环境变量注入之后，新建会话
从 1.47 秒降到 1.17 秒（`--no-checkpoint` 为 0.25 秒）。

其中两个用例是修 bug 时补的：

- `test_sigterm_mid_run_settles_the_session_and_still_reports_settled`：`dispose` 只等内核 run
  结束，会话层的 `finally` 还在跑，监听器已经被清空，`agent_settled` 因此丢失（见 3.6）；
- `test_snapshot_directory_inside_the_workspace_is_ignored`：会话目录在工作区里时影子仓库会
  抓自己，一次只读大输出的用例从 1.4 秒变成 59 秒（见 2.5）。

### 4.3 真实端点实测

```bash
TMPDIR="$(mktemp -d /Users/roy/Workspace/ppi-tmp/s38-live2-XXXXXX)" \
  uv run --env-file .env pytest tests/cli/test_checkpoints_live.py -m network -q -s
# [live] turns=4 total=4 tools=['edit', 'bash', 'bash']
#        final='**Unverified (no project check exists).** 该目录下只有 `notes.txt` 和 `generated.txt`...'
# [live] undo tail=['· 已撤销第 1 回合 · 2 个文件 · 14:39:24', '+ generated.txt', '~ notes.txt',
#                   '· 可撤销 0 个回合 · 可重做 1 个回合', 'braid> /quit', '· 再见']
# 1 passed in 7.87s
```

provider 是 `deepseek/deepseek-flash`，凭证来自工作区 `.env` 的 `DEEPSEEK_API_KEY`，由
`uv run --env-file .env` 注入进程环境，代码不读 `.env`；`OPENAI_API_KEY` 是占位值，没有向
OpenAI 端点发请求。这一次运行一共 4 次模型请求，在 5 次上限内。

用例做的事：真模型在同一条提示下调用 `edit` 改 `notes.txt`、调用 `bash` 创建
`generated.txt`；会话层发现"改了文件但没跑验证"，追问一次，模型又跑了一条 `cat` 确认内容；
之后**换一个进程**（faux 模型，零请求）恢复会话执行 `/undo`，两个文件同时还原。

第一次写这个用例时用了 `--max-turns 3`，一次运行花掉 7 个回合。原因是回合预算按**每次
run** 计算，而"未验证改动"的追问会起一个新的 run，新的 run 又有完整预算。改成
`--max-turns 2` 并在进程结束后按事件流里的 `turn_start` 补齐，2 次 run × 2 回合 = 4 次，
既覆盖了两条记录路径，又守住了预算。

## 5 尚未覆盖的场景与已知限制

- **`bash` 跨目录的改动记不到。** 树的作用域是工作目录，`bash` 改了 `../other/file` 之后
  快照里没有它。`write`/`edit` 不受这条限制（前像按绝对路径记）。
- **符号链接与硬链接不记录。** 判据与理由见 2.5。用户能在 `/status` 看到被跳过的路径，
  但 `/undo` 不会还原它们。
- **撤销会覆盖回合之后的手动改动。** 这是"撤销"这个词本身的语义，与 `git checkout -- .`
  一致。`/diff` 在撤销之前能看出会退掉什么。
- **快照目录不自动清理。** 一个会话一个影子仓库，大小随改动量增长。保留期策略与
  `ToolOutputStore` 的清扫放在一起做更合适（S46）。
- **抓取是全量的。** 每回合两次 `ls-files` 加逐文件 `lstat`，本项目约 55ms。文件数上到
  十万级时要改成增量（mtime + inode 缓存）。
- **会话树回退没做。** `/rewind` 仍是预留：文件那一半在 `/undo`，对话那一半要把树拨回
  某一轮并让模型看到的历史与文件对齐，属会话层与 TUI 的共同改造。
- **Windows 原生不可用。** `Git` 的取消路径用 `os.killpg`，`LocalShellOperations` 同样。
  与 S37 一致，Windows 首版要求 WSL2。
- **并发会话共享工作区时会互相看见。** 两个会话的快照互相独立，但都读同一个工作区：
  A 的 `/diff` 会显示 B 在会话期间创建的文件。这是"同一个目录"的固有性质，不是检查点
  的缺陷，`/undo` 只碰自己回合的路径。
