# Braid 的检查点、撤销与 Git 集成

本文讲清楚一件事：**模型改了文件之后，用户怎么把它退回去。** 内容来自本仓库 S38 的实现（`packages/braid-coding-agent/src/braid_coding_agent/checkpoint/`），文中给出的文件与类名都能在源码里找到。

阅读前不需要了解 git 的内部结构。第 3 节把用到的几个概念单独说了一遍，后面遇到 `blob`、`tree`、`GIT_DIR` 时回头看那一节即可。

---

## 1 问题：Agent 改坏了东西，怎么退回去

一个编码 Agent 有三种方式改动磁盘：

| 来源 | 经过的代码 | 特点 |
|---|---|---|
| `write` | `tools/write.py` | 整篇覆盖，原有内容在打开文件那一刻就没了 |
| `edit` | `tools/edit.py` | 精确替换，但一次调用可以改多处 |
| `bash` | `tools/operations.py` | 任意命令，可能改任意文件，完全绕过工具层 |

前两种还能在工具内部留个心眼，第三种不行：`bash -c "sed -i ..."` 与用户自己在终端敲的命令没有区别。

让用户"自己用 git 管"在真实对话里站不住脚。原因有三条，都跟 git 无关：

1. **改动的时机不可预期。** 用户发出"修一下这个 bug"，模型可能连改八个文件。等用户反应过来，工作区已经被改得面目全非，而 `git status` 只告诉他"这八个文件都变了"。
2. **改动分散在多个回合里。** 第一回合改了 A，第二回合改了 B，第三回合发现 A 改错了。git 没有"第二回合之前"这个概念。
3. **`git` 需要用户先做对。** 工作区得是干净的，提交粒度得合理，还不能有正在进行的 rebase。这些条件在真实项目里经常不成立。

所以撤销必须由 Agent 自己记录，而且记录的粒度要跟对话对齐：**用户撤的是"我刚才让你做的那件事"，不是"某一个文件"或"某一次工具调用"。**

---

## 2 全景：一个回合，三层记录，两个方向

```mermaid
flowchart TB
    subgraph 记录["记录（写）"]
        B["会话基线树<br/>第一次使用时抓一次"]
        T["回合树<br/>每次 prompt 前后各一棵"]
        F["文件前像<br/>write / edit 执行前"]
    end
    subgraph 使用["使用（读）"]
        U["/undo<br/>恢复到本回合之前"]
        R["/redo<br/>重新应用被撤销的回合"]
        D["/diff<br/>基线 → 现在"]
    end
    P["用户 prompt"] --> T
    P --> L["Agent 循环"]
    L -->|"write / edit"| F
    L -->|"bash"| T2["命令前后各一棵树"]
    T2 --> T
    L --> S["agent_settled"]
    S --> T
    B --> D
    T --> U
    T --> R
    T --> D
    F --> U
    F --> R
    G["GitWorkspace<br/>用户自己的仓库"] --> C["/status /commit /worktree /git"]
```

图里下半部分是另一条线：`/commit`、`/worktree`、`/git branch` 操作的是**用户自己的**仓库，与上半部分的影子仓库没有交集。这个分工在 7.1 节展开。

三层记录分工明确，一层管一个范围：

- **基线树**回答"这次会话总共改了什么"，`/diff` 用它做起点；
- **回合树**回答"这一回合之前长什么样"，`/undo` 用它；
- **文件前像**回答"这个文件在被改之前是什么内容"，管的是 git 看不见的文件。

---

## 3 名词

### 3.1 内容寻址：blob 与 tree

git 的存储分两级。**blob** 是文件内容，文件名是内容算出来的哈希（`git hash-object`）。**tree** 是一份目录清单，每行记录路径、权限与 blob 哈希（`git write-tree`）。

同一个内容写两次，得到同一个 blob，磁盘上只有一份。改一个字节，blob 哈希就变，旧 blob 仍然在，新树指向新的那个。这种"只增不改"的结构让快照天然支持任意时刻的回看。

`CheckpointStore.capture()` 返回的就是一棵 tree 的哈希。它不包含时间信息，只包含"此刻工作区里每个文件是什么内容"。

### 3.2 影子仓库

`git` 默认在当前目录往上找 `.git`。改这个行为只需要两个环境变量：

- `GIT_DIR` 指向仓库目录；
- `GIT_WORK_TREE` 指向工作区。

Braid 的检查点用一组自己的值：`GIT_DIR=<session_dir>/<session_id>/snapshots`，`GIT_WORK_TREE=<cwd>`。于是同一个工作区上可以同时存在两个仓库，一个属于用户（`.git`），一个属于本次会话（`snapshots`），互不可见。

`checkpoint/git.py` 的 `Git` 类只做一件事：带着这两个变量跑 `git` 子进程。它还顺手固定了四项配置（`GIT_TERMINAL_PROMPT=0`、`LC_ALL=C`、`GIT_PAGER=cat`、`GIT_OPTIONAL_LOCKS=0`），并把仓库自身的 `core.autocrlf` 关掉。

### 3.3 回合（turn）

一个回合从 `AgentSession.prompt()` 开始，到 `agent_settled` 结束。中间可能包含多次模型请求和多次工具执行，也可能是自动重试、上下文溢出后的压缩，或者"改了文件却没验证"的追问。

撤销的粒度就是这个回合。用户说"帮我加个参数"，模型读了三个文件、改了两处、跑了一次测试，这些都属于同一个回合，`/undo` 一次全部退回去。

### 3.4 撤销栈与重做栈

`CheckpointStore` 内部维护两个列表。`/undo` 把最后一个回合从撤销栈移到重做栈，并把文件恢复成那个回合的起点。`/redo` 反过来。

新回合产生改动时清空重做栈，因为文件已经被改成别的样子，把更早的状态再"重做"上去只会覆盖用户后来的劳动。

只有**真的改了文件**的回合才进撤销栈。问一句"这个函数干什么用的"不该让 `/undo` 空转一次。

### 3.5 基线

基线是会话第一次抓取时的树，`/diff` 的起点。它在整个会话里不变。

`/diff` 因此回答的是"这次会话改了什么"，而不是"工作区相对 HEAD 改了什么"。两者在干净工作区上一致，在有未提交改动的工作区上不同。后者由 `/diff --git` 回答。

---

## 4 抓取：一次快照做了什么

### 4.1 四步

`CheckpointStore._capture()`（`checkpoint/store.py`）的顺序固定：

```mermaid
flowchart LR
    A["git ls-files -z<br/>--cached --others<br/>--exclude-standard"] --> B["逐个 lstat<br/>过滤四类文件"]
    B --> C["git rm --cached<br/>清掉消失的路径"]
    C --> D["git add<br/>--pathspec-from-file=-"]
    D --> E["git write-tree"]
```

第一步列出候选。`--cached` 给出索引里已有的文件，`--others` 给出还没进索引的文件，`--exclude-standard` 让 `.gitignore` 与仓库自己的 `info/exclude` 生效。

第二步是 `lstat` 与过滤，规则见 4.2。

第三步处理删除。文件从磁盘上消失了，索引里还留着它，不删掉的话下一棵树会把它算成"仍然存在"。

第四步一次性把留下的路径交给 `git add`。路径用 NUL 分隔从 stdin 传进去，避免超长参数列表，也避免文件名里的空格、换行、中文被 shell 拆开。

最后 `write-tree` 产出树哈希。整个过程最多四个 `git` 进程，`checkpoint/git.py` 里那条 `_POLL = 0.05` 的轮询保证任何一条都能被超时或用户取消打断。

### 4.2 四类被跳过的文件

| 类型 | 判据 | 跳过的理由 |
|---|---|---|
| 符号链接 | `stat.S_ISLNK` | git 记录的是链接目标，写回时会把链接变成普通文件 |
| 硬链接 | `st_nlink > 1` | 写回其中一份会让另一个名字留在旧内容上 |
| 超大文件 | `st_size > max_file_bytes`（默认 2MB） | 影子仓库会变成用户的第二份仓库 |
| 读不到的文件 | `os.access(path, R_OK)` 为假 | `git add` 是整批失败，一个别人的 0600 文件会让整次快照失败 |

被跳过的路径记进 `SkippedFile`，`/status` 显示前五个，`/undo` 之后也会提示。用户在 `/status` 里能看到"`link.txt`（符号链接）"这样的说明。

读不到的文件之所以要单独判一次，是因为 `git add` 的失败是整批的：一个文件读不了，整次快照就失败，而快照失败意味着这个回合没有起点。宁可少记一个文件，不能让每个回合都记不上。

### 4.3 会话目录落在工作区里

`--session-dir ./.sessions` 是一种常见配置：把会话文件与项目放在一起，方便一起备份。这时影子仓库位于自己的工作树内部。

不处理的话，下一次抓取会把上一次生成的对象库再抓一遍，体积与耗时都按平方增长。`_exclude_patterns()` 因此总会把快照目录的绝对路径换算成相对路径，写进 `info/exclude`：

```text
/.sessions/
```

测试 `test_snapshot_directory_inside_the_workspace_is_ignored` 连抓两次，断言两棵树相同、且树里没有任何 `.sessions/` 开头的路径。

这条规则是踩出来的。一个只读了几万行命令输出的用例，加上检查点之后从 1.4 秒变成 59 秒，原因就是它在反复抓自己的对象库。

### 4.4 行尾与编码：`core.autocrlf = false`

git 默认会对文本文件做行尾转换。Windows 上常见的配置是 `core.autocrlf=true`：提交时把 CRLF 转成 LF，检出时再转回去。

检查点不能有这个转换。`git add` 归一化、`git checkout-index` 还原，两条路必须严格对称。一侧做了一侧没做，一次撤销就会把整个 LF 文件写成 CRLF，`git diff` 里整篇文件都变脏。

影子仓库的六项固定配置写在 `checkpoint/git.py` 的 `SHADOW_CONFIG` 里，`core.autocrlf` 是其中第一项。它们通过 `GIT_CONFIG_COUNT` / `GIT_CONFIG_KEY_n` / `GIT_CONFIG_VALUE_n` 三个环境变量注入每条 git 命令，优先级高于用户的全局配置，也不用为每个键多跑一次 `git config`。

环境变量注入是 git 2.31 起的能力，更老的版本会静默忽略。所以 `init()` 会查一次 `core.autocrlf` 的实际取值：生效就跳过，不生效才退回逐条 `git config` 写入仓库。这一条不能省，行尾转换一旦跟着用户设置走，撤销就可能在用户不知情的地方改写他的文件。

---

## 5 撤销与重做

### 5.1 只碰本回合改动过的路径

`CheckpointStore._restore()` 的输入是"目标树 + 这个回合的改动清单"，输出是"这些路径现在是什么样"。

对清单里每个 `source="tree"` 的条目：

1. 目标树里没有这个文件 → 删掉工作区里的；
2. 目标树里有 → 记下来，稍后一起写回。

然后 `git read-tree <target>` 把索引对齐到目标树，`git checkout-index -f -- <路径...>` 只写刚才记下的那些路径。分批，每批 200 个，避免 argv 超过系统上限。

索引里其余文件不动，工作区里其余文件更不动。一次撤销只改这一回合碰过的文件，别的文件连 mtime 都不变。

### 5.2 为什么不做整树覆盖

整树覆盖（把工作区直接变成目标树的样子）在单写入者场景下等价，代码也少一半。它在两个场景下会出事。

**两个会话同时改一个仓库。** 会话 A 在 10:00 抓了基线，会话 B 在 10:05 新建了 `b.txt`。A 在 10:10 撤销自己的回合，目标树里没有 `b.txt`，整树覆盖会把它删掉。B 的成果凭空消失。

`test_two_sessions_on_one_workspace_do_not_share_records` 用两个 `CheckpointStore` 改同一个工作区，断言 A 的撤销留下 `b.txt`、B 的撤销栈不受影响。

**用户在会话之外手动改文件。** 用户一边让 Agent 改 A，一边自己在编辑器里改 C。整树覆盖会连 C 一起退回去。按清单恢复只碰 A。

例外只有一个：**没有改动清单的中断回合**。进程死在半路时我们只知道起点树，只能用整树恢复，并且对"这次抓取中被跳过的路径"额外保护，绝不在恢复时删掉符号链接与硬链接（`_restore_tree` 里的 `protected` 集合）。

### 5.3 重做什么时候失效

重做栈在三个时刻失效：

- 新回合产生了改动：重做栈清空，日志里追加一条 `clear_redo`；
- 目标回合的结束状态缺失（进程在回合中途被杀）：`after_tree` 是 `None`，重做会明确报"没有记录结束状态，无法重做"，文件保持现状；
- 手动撤销之后又手动改了文件：重做栈还在，但重做会把用户的手动改动覆盖掉。这是语义上的限制，`/redo` 的提示里会写清它恢复的是哪一回合。

### 5.4 撤销是"改回去"，不是"回到过去"

这句话值得单独说一遍，因为它决定了一半的正确性。

`/undo` 的语义是"把这一回合做过的事撤销掉"。它不承诺工作区回到某个时刻的样子，也不删除这一回合之外产生的东西。用户想要"回到过去"的完整体验（包括对话历史一起退），需要的是 `/rewind`，那是另一件事（见 11.3）。

---

## 6 崩溃与恢复：日志重放

### 6.1 日志形状

回合日志在 `<snapshots>/turns.log`，只追加，每行一条 JSON：

```text
{"type":"checkpoint","version":1,"cwd":"/repo","createdAt":"..."}
{"type":"baseline","tree":"4b825dc6..."}
{"type":"turn","id":"t1","sequence":1,"startedAt":"...","beforeTree":"..."}
{"type":"file","turn":"t1","path":"notes.txt","before":"9f18d5e0..."}
{"type":"shell","turn":"t1","beforeTree":"...","afterTree":"...","changes":[...]}
{"type":"turn_end","id":"t1","afterTree":"...","status":"closed","finishedAt":"...","changes":[...]}
{"type":"undo","turn":"t1","at":"..."}
```

文件名故意不带 `.jsonl` 后缀。会话目录下按 `*.jsonl` 扫描的工具会把任何同名文件当成一份会话，这个坑在 `tests/cli/test_mcp_cli.py` 里真实发生过。

写入用 `open(..., "a")` 加 `flush()` 加 `os.fsync()`。一次工具调用的记录丢了，撤销历史就断在那里，而用户完全看不出来。

### 6.2 三条崩溃语义

`_load_log()` 的容错方向与会话文件一致：

1. **最后一行是半行**（写入中途被 SIGKILL）：忽略。进程死在写盘那一刻，那条记录本来就没有生效。
2. **中间出现坏行**：抛 `CheckpointError`，不猜。已经终止的坏行说明文件真的损坏了，静默跳过等于悄悄丢历史。
3. **有 `turn` 没有 `turn_end`**：标成 `broken`，并且**照样进撤销栈**。

第三条是崩溃恢复的关键。一个回合有开始没有结束，说明进程死在了半路，工作区可能停在任意中间状态。这时唯一有意义的撤销就是"回到这个回合开始之前"，而起点树恰好是有的。重做需要可信的结束状态，那个状态从来没被记录过，所以重做不可用。

`test_interrupted_turn_is_still_undoable` 构造这个场景：第一个 store 先开回合，改文件，不结束；第二个 store 打开同一会话，断言 `undoable == 1`、`broken == 1`，撤销后文件回到原样。

### 6.3 跨进程、跨压缩

快照与日志都在磁盘上，与会话文件同级。压缩只改对话的投影，不碰文件，也不碰日志。恢复会话（`--session`）时 `CheckpointStore` 用同一个 `session_id` 找到同一个目录，日志重放后撤销栈原样还在。

`test_undo_and_redo_across_processes` 走完整链路：第一个进程用脚本化的 faux 模型改文件，第二个进程恢复会话执行 `/undo`，第三个进程执行 `/redo`。三次都是独立进程。

---

## 7 与 Git 的分工

### 7.1 影子仓库不碰用户的 `.git`

这条前面提过，这里说清它避免了什么。

如果检查点直接用用户仓库，第一件事是 `git add -A`。用户可能正把一堆改动暂存好准备提交，这一条命令就把他的暂存区覆盖了。第二件事是每次工具调用一个提交，`git log` 会变成一堵墙，`git rebase` 与 `git bisect` 都没法用。第三件事是检查点从此依赖用户仓库的状态：分离头指针、rebase 中途、`git worktree` 子目录里，行为都会不一样。

`checkpoint/workspace.py` 的 `GitWorkspace` 是另一条线，它操作用户仓库，只做用户明确要求的事：看状态、提交、建分支、加工作树。两个类之间没有共享状态，也没有共享的 git 仓库。

### 7.2 `/diff` 与 `git diff`

两者回答的问题不同，结论在会话内改动上必须一致。

| 命令 | 比较的两端 | 回答的问题 |
|---|---|---|
| `/diff` | 会话基线树 ↔ 当前树 | 这次会话改了什么 |
| `/diff --git` | 索引 ↔ 工作区 | 工作区相对暂存区改了什么 |
| `git diff` | 索引 ↔ 工作区 | 同上 |

`test_session_diff_matches_git_diff_name_list` 用 `git status --porcelain -uall` 对拍：会话里改一个文件、加一个文件，`/diff` 的改动文件集合必须与 git 的完全一致，`/diff` 的 patch 里必须出现与 `git diff` 相同的新行。

未跟踪的新文件是一个容易忽略的点。`git diff` 不显示它，`/diff` 显示，因为会话确实创建了它。对拍时用 `git status` 而不是 `git diff --name-only`，就是为了这一条。

### 7.3 `/commit` 的顺序

```mermaid
sequenceDiagram
    participant U as 用户
    participant R as REPL
    participant W as GitWorkspace
    U->>R: /commit 更新 app.py
    R->>W: status --short --branch
    R->>W: diff --stat
    R-->>U: 改动清单 + 提交消息
    R->>U: 提交这些改动？[y/N]
    U-->>R: y
    R->>W: add -A
    R->>W: commit -m 更新 app.py
    W-->>R: 短哈希
    R-->>U: 已提交 abc1234 · 更新 app.py
```

先问再暂存的理由很实际：`git add -A` 之后用户即使反悔，暂存区也已经变了。而一次未确认的暂存会让下一次 `git diff` 的输出跟他记忆里的不一样。

`--no-verify` 一律不加。跳过用户自己配的 pre-commit 钩子等于替他做了"这些检查不重要"的决定。钩子失败就把失败原文交回去，路径是 `GitError`，消息里带 `git commit ... 失败（退出码 1）：...`。

提交消息没给时用 `更新 N 个文件`，N 是改动处数。它先显示出来、等用户确认，所以用户看到一条不满意的默认消息时可以按 `n` 重来。

### 7.4 工作树

`/worktree add <路径> <分支>` 走 `git worktree add -b <分支> <路径>`，`remove` 走 `git worktree remove`。删除不加 `--force`：有未提交改动的工作树让 git 自己拒绝，比替用户决定要不要丢这些改动安全。

分支名在交给 git 之前先过一遍 `git check-ref-format --branch`，错误消息是"分支名不合法"。空名字、带空格、以 `-` 开头的名字在这一步就被拦住，不会走到 `git branch` 那里变成一个看不懂的报错。

---

## 8 和权限、沙箱的接线顺序

```mermaid
sequenceDiagram
    participant L as Agent 循环
    participant P as PermissionEngine
    participant C as CheckpointStore
    participant X as 扩展
    participant T as tool.execute
    L->>P: before_tool_call
    P-->>L: deny → is_error 结果，结束
    P-->>L: allow
    L->>C: 记前像（write/edit）或前树（bash）
    C-->>L: 失败 → 异常 → is_error 结果，结束
    L->>X: before_tool_call 扩展
    X-->>L: block → is_error 结果，结束
    L->>T: 执行
    L->>C: after_tool：bash 记后树与 diff
    L->>X: after_tool_call 扩展
```

顺序有两条依据。

**权限先于检查点。** 被拒绝的调用不该产生任何快照。反过来，如果检查点先记，被拒的 `rm -rf` 也会在日志里留下一条记录，用户看到的是"撤销栈里有一个什么都没做的回合"。

**检查点先于扩展。** 扩展可能在钩子里拦下调用，也可能改写参数。检查点记的应该是即将真的被执行的那一份。

`git` 子进程本身不经过权限引擎，也不进沙箱。这些命令是记账动作，由检查点发起，与模型无关：`GIT_DIR` 在 agent 目录下，`write` 往往落在 `workspace-write` 沙箱的白名单之外。把它们塞进沙箱的结果是"开了沙箱就没有撤销"，而沙箱的意图是限制模型，不是限制工具自身。

---

## 9 用户看到什么

### 9.1 `/undo` 与 `/redo`

```text
braid> /undo
撤销
· 已撤销第 1 回合 · 2 个文件 · 13:26:36
+ generated.txt
~ notes.txt
· 可撤销 0 个回合 · 可重做 1 个回合
```

符号沿用 diff 的习惯：`+` 是这一回合新建的（撤销意味着删掉），`~` 是改过的（撤销意味着恢复），`-` 是删掉的（撤销意味着还原）。

```text
braid> /redo
重做
· 已重做第 1 回合 · 2 个文件 · 13:26:36
+ generated.txt
~ notes.txt
· 可撤销 1 个回合 · 可重做 0 个回合
```

没有可撤销的回合时它只说一句"没有可撤销的回合：本次会话还没有改过文件"，不弹错误。

### 9.2 `/diff`

```text
braid> /diff
本次会话的文件改动：
· 2 个文件（相对会话开始时的工作区）
+ generated.txt
~ notes.txt
diff --git a/notes.txt b/notes.txt
--- a/notes.txt
+++ b/notes.txt
@@ -1,2 +1,2 @@
-line one
+EDITED
 line two
```

默认最多显示 200 行，超出时给出总行数。

### 9.3 `/status` 的工作区一节

```text
工作区：
· main · 改动 2 处
 M notes.txt
?? generated.txt
检查点：1 个回合 · 1 可撤销
未纳入快照：link.txt（符号链接）
```

这一段给出当前分支与改动处数、改动明细，以及检查点计数和被跳过的文件。最后一行是"我知道有些东西没记下来"的交代，缺了它，用户会以为撤销一定能把所有改动退回去。

### 9.4 `/commit` 的交互

```text
braid> /commit 更新 app.py
待提交的改动：
 M app.py
· app.py | 2 +-
提交消息：更新 app.py
提交这些改动？[y/N] y
· 已提交 3f9c1a2 · 更新 app.py
```

### 9.5 RPC

`undo` 与 `redo` 的响应体：

```json
{
  "applied": true,
  "message": "已撤销第 1 回合 · 2 个文件 · 13:26:36",
  "files": [{"path": "generated.txt", "status": "added"}, {"path": "notes.txt", "status": "modified"}],
  "undoDepth": 0,
  "redoDepth": 1,
  "turn": {"id": "t1", "sequence": 1}
}
```

`applied: false` 是正常结果（栈空、回合没有结束状态），客户端据 `message` 决定提示什么。检查点没启用时三个命令都回 `success: false` 与 `Checkpointing is disabled in this runtime`，不让客户端以为"撤销成功但什么都没变"。

`get_state` 多一个字段：

```json
"checkpoint": {"enabled": true, "turns": 1, "undoable": 1, "redoable": 0, "broken": 0}
```

### 9.6 事件流没有变化

检查点不产生新的 Agent 事件，也不改 `--mode json` 的输出。撤销是用户命令，不进入会话转录，模型不会知道"用户刚刚撤销了一次"。

这是刻意的：撤销属于用户对工作区的操作，把它塞进对话会让模型对"文件现在是什么样"产生错误的推断（它记得自己刚改过，但文件已经回去了）。用户想让模型知道，重新说一句即可。

---

## 10 三家产品的做法

| 维度 | Claude Code | Codex CLI | OpenCode | Braid |
|---|---|---|---|---|
| 存储 | 文件副本 | 无 | 影子 git 仓库 | 影子仓库 + 文件前像 |
| 粒度 | 每个文件 | 补丁原子性 | 每条消息 | 每个用户回合 |
| 命令 | `/rewind` | 手工 git | `/undo`、`/redo` | `/undo`、`/redo`、`/diff` |
| 会话历史 | 一起回退 | 不回退 | 不回退 | 不回退（`/rewind` 预留） |
| 依赖 | 无 | git | git | git（缺失时关闭并提示） |

Claude Code 的做法最直接：编辑前把文件复制一份。它不依赖 git，代价是磁盘占用随编辑次数线性增长，且没有"这次会话改了什么"这种跨文件的视图。

OpenCode 用影子仓库，思路与本文一致。它的 `/undo` 以消息为单位，一个回合里改的多个文件一起回退。

Codex 把这件事留给 git 工作流：补丁是原子的，失败就整体不生效，但已经成功的改动没有回退手段。

Braid 取影子仓库的原因在 5.2 与 7.1 已经说过：需要跨文件视图，也需要不碰用户的仓库。补上文件前像，是为了覆盖 git 看不见的那些文件。

---

## 11 边界与失败模式

### 11.1 哪些改动不会被记录

| 情形 | 结果 |
|---|---|
| 符号链接、硬链接、超大文件、当前用户读不到的文件 | 不进快照，`/status` 列出 |
| 工作目录之外的文件，被 `write`/`edit` 改过 | 按绝对路径记进文件前像，能撤销，但不进树 |
| 工作目录之外的文件，被 `bash` 改过 | 完全不记录，树装不下它 |
| `.gitignore` 里的文件，只被 `bash` 改过 | 不进快照。被 `write`/`edit` 改过才走文件前像 |
| 会话关闭时的内存会话（`--no-session`） | 全程不启用，`/undo` 明说 |
| 找不到 `git` | 启动时 stderr 提示一行，全程不启用 |

第三行是这套设计里唯一真正无法覆盖的情形。`write`/`edit` 的路径来自参数，我们可以直接读它、把内容存进对象库、撤销时按绝对路径写回，工作区边界在这里没有意义。`bash` 改了什么完全不可知，只能靠树，而树的作用域就是工作目录。

### 11.2 快照失败的方向

两个方向是刻意相反的。

**`write`/`edit` 之前拿不到前像：拒绝这次调用。** 错误文本进模型上下文（`is_error` 结果），模型可以换路径、拆文件、或者告诉用户"这个文件我改不了"。

**`bash` 之后拿不到结束树：记录、继续。** 命令已经跑完，副作用已经发生。把它翻成错误只会让模型以为命令失败，然后重试一条已经生效的命令。错误进 `CheckpointStatus.last_error`，`/status` 说出来。

`end_turn` 本身永不抛异常，因为它在 `_run` 的 `finally` 里，抛出去会跳过 `agent_settled`。

### 11.3 `/rewind` 还是预留

`/rewind` 要的是"会话与文件一起回到某个检查点"。文件那一半已经有了（`/undo`），会话那一半没有：把对话树拨回某一轮、丢弃之后的条目、并让模型下次看到的历史与文件状态对齐，这套逻辑属于会话层与 TUI 的共同改造。当前实现只把它的说明改成"只剩会话树回退没做"。

### 11.4 性能

抓取一次的开销取决于工作区文件数。本项目（约 440 个文件）单次抓取约 55 毫秒，一个回合两次，一次 `bash` 两次。一个包含三次工具调用的回合大约多花 0.3 秒。

这个数字可以接受，但它不是免费的。文件数上到十万级时需要改成增量抓取（比对 mtime 与 inode，只重算变化的路径），当前实现每次都全量 `ls-files` 加 `lstat`。

### 11.5 撤销不会保护用户的手动改动

用户在 Agent 改完 A 之后手动改了 A，然后 `/undo`，A 会回到回合开始时的内容，用户的手动改动丢掉。

这是"撤销"这个词本身的意思，也是 git 的 `git checkout -- .` 的行为。要保护手动改动，用户要么先提交，要么在 `/undo` 之前用 `/diff` 看清会退掉什么。

---

## 12 面试里经常追问的几个问题

**为什么用 git 对象库，不自己存 patch？**

patch 是相对的，应用它需要精确的上下文。模型改过的文件下一次可能被别人改，patch 会失配。存完整内容（blob）加一棵树，恢复时不需要任何上下文，直接写字节。去重交给内容寻址，`git hash-object` 已经做了这件事。另外 `/diff` 的 unified diff 不用自己实现。

**为什么按回合撤销，不按工具调用？**

工具调用是实现的细节，回合是用户的意图。用户不会想"我要撤销第二次 `edit`"，他想的是"我要撤销刚才那件事"。按工具调用还会让撤销栈与对话历史对不上。

**两个会话同时改一个仓库会怎样？**

快照互相独立（不同 `session_id` 对应不同目录），日志互相独立，撤销只碰各自回合里的路径。测试用两个 store 验证过。真正会冲突的是"手动改同一个文件"，那是文件系统的语义，不是检查点能解决的。

**撤销需要模型参与吗？**

不需要。`/undo` 是一次纯文件操作，不发模型请求。这也是它便宜的原因：真实端点实测里，撤销本身花了 0 次请求。

**怎么保证不丢数据？**

三层。日志每次追加都 `fsync`；写入是只追加，不改历史行；坏行的处理是"尾部忽略、中间报错"，不静默跳过。用户删掉 `snapshots` 目录等于放弃撤销历史，会话本身不受影响。

**快照会不会把仓库变成两份？**

会，但有上限。默认跳过 2MB 以上的文件，`git` 的对象库只存变化过的内容，重复内容只存一份。一个会话通常只增加几 MB。会话目录不自动清理，需要用户自己删（S46 会做保留期）。

**如果重新设计，会改什么？**

三处。抓取改成增量（`mtime` + `inode` 缓存）以支持十万文件级仓库；回合记录改成从树差异派生，日志只存树哈希（当前重复存了一份 changes）；`/undo` 之前自动跑一次抓取并对比，检测"工作区在回合之后被手动改过"并提示，而不是静默覆盖。

---

## 13 代码阅读路线

按这个顺序读，每一步都能独立看懂：

1. `checkpoint/git.py`：`Git.run()` 与环境隔离，理解 `GIT_DIR` / `GIT_WORK_TREE` 的作用；
2. `checkpoint/store.py` 的模块文档与 `_capture()`：抓取的四步与跳过规则；
3. 同文件的 `begin_turn` / `end_turn`：回合边界与改动清单的计算；
4. 同文件的 `undo` / `redo` / `_restore`：撤销栈与按路径恢复；
5. 同文件的 `_load_log` / `_replay_undo_records` / `_close_open_drafts`：崩溃恢复；
6. `session/agent_session.py` 的 `_install_tool_hooks` 与 `_run`：接线的两条边；
7. `checkpoint/workspace.py`：用户仓库上的提交、分支与工作树；
8. `modes/repl.py` 的 `_cmd_undo` 与 `_cmd_commit`：用户面的最后一公里；
9. `modes/rpc.py` 的 `_undo` / `_get_diff` 与 `_undo_to_wire`：协议形状。

配套的切片文档是 `docs/learning/045-checkpoints-undo-and-git.md`，里面有验证命令、真实端点结果与踩过的坑。Agent 循环本身见 `docs/user_docs/braid-agent-loop.md`。
