# 规划模式：从一次性的只读请求到有状态的 Plan Mode

本文记录 `/plan` 从"一次请求内的临时只读"变成**会话级规划模式**的那次改动。改动落在
`session/plan_mode.py`、`permissions/readonly.py`、`tools/submit_plan.py`、
`session/agent_session.py`、`assembly.py`、`modes/repl.py`、`modes/tui.py`、
`modes/rpc.py` 与 `server/service.py`。

---

## 1 现状：三样都叫 plan 的东西

改之前，仓库里已经有三个与"计划"相关的机制，它们管的事不一样，混在一起谈就会得出
错误的结论：

| 机制 | 管什么 | 落在哪 |
|---|---|---|
| `plan` 权限模式 | 工具层能不能写 | `permissions/model.py` 的 `PERMISSION_MODES` |
| `update_plan` 工具 | 执行阶段的步骤表与进度 | `session/plan.py` 的 `PlanStore` |
| `/plan` 命令 | 一次请求的只读规划 | `AgentSession.prompt_plan`（已删除） |

`prompt_plan` 的做法是：把权限引擎临时切到 `plan`，把一段规划指引临时追加到系统
提示词，请求结束在 `finally` 里把两者恢复。它能做"这一次帮我规划一下"，做不到
"从现在起我们处于规划模式"：

1. 模式只在一次 `prompt()` 内有效，用户接着追问一句就回到正常模式；
2. 没有"计划已提交、等用户批准"这个状态，模型产出的计划只是一段回答文本；
3. 批准之后要把计划交给执行阶段，没有承载它的数据结构；
4. 进程重启、压缩、`/resume` 之后模式消失——它只活在内存里的两个 `replace()` 上。

### 1.1 期望的行为

三家成熟实现的共同形状（Codex 的 plan 协作模板、Claude Code 的 Plan Mode、
OpenCode 的 plan 代理）是：**进入模式 → 只读探索 → 澄清 → 产出计划 → 用户批准 →
退出模式开始执行**。模式是一段会话的状态，不是一条提示词；计划是一份可以被批准的
文档，不是一段回答。

### 1.2 这次要补齐的四件事

1. 一个会话级、可持久化、可恢复的模式状态；
2. 工具执行路径上的只读硬约束，含命令行与子代理两条容易被绕开的路径；
3. 一份可以被提交、展示、批准的计划文档；
4. 三种入口的用户审批：REPL、TUI、RPC/HTTP。

---

## 2 状态：`PlanMode` 与它写的那条 custom 条目

`session/plan_mode.py` 的 `PlanMode` 每个会话一份，与 `PermissionEngine`、
`PlanStore` 同构。状态是 `PlanModeState`：

```python
active: bool          # 是否处于规划模式
goal: str             # 本次规划的目标（可为空）
plan: str             # 最近一次提交的完整 Markdown
revision: int         # 提交过几版
approved: bool        # 用户是否批准过这一版
restore_mode: str     # 进入规划模式之前的权限模式
```

写进会话树的 `custom` 条目（`customType == "plan_mode"`），投影对它返回零条消息：
它是"会话处于什么模式"的事实，不占模型上下文。恢复逻辑与 `PlanStore` 相同——扫
当前分支，最后一条合法条目胜出，坏条目跳过并留 warning。

### 2.1 生命周期

```mermaid
stateDiagram-v2
    [*] --> Idle
    Idle --> Planning: enter(goal)<br/>权限模式切到 plan
    Planning --> Planning: submit(plan)<br/>revision += 1
    Planning --> Planning: revise()<br/>用户要求修改
    Planning --> Idle: approve()<br/>approved=true，模式恢复到 restore_mode
    Planning --> Idle: leave()<br/>approved=false，模式恢复
    Idle --> Idle: submit 被拒绝（不在规划模式）
```

四条规矩：

1. **进入必须落盘**。进入时写一条条目，`restore_mode` 一起写：进程重启之后还要
   恢复回"用户原来所在的模式"，猜一个默认值等于擅自放宽权限。
2. **提交只追加、不覆盖历史**。每次 `submit` 写一条新条目，`revision` 自增。
   `/plan show` 与界面看到的是"第 N 版"，审计能看到改过几次。
3. **批准要同时改两处**：状态置 `approved`、`active=False`，权限引擎切回
   `restore_mode`。两件事在同一个方法里做，避免出现"界面说批准了、工具还拒绝"。
4. **恢复时对账**。构造 `PlanMode` 时如果状态是 `active` 且拿到了权限引擎，就把
   引擎切到 `plan`；没拿到引擎说明这次运行无法兑现只读，就地退出规划模式并留
   warning——留下一个只在提示词里存在的"规划模式"比退出更危险。

### 2.2 与 `update_plan` 的分工

两者名字都带 plan，职责不同，代码里刻意不互相引用：

| | 规划模式 | `update_plan` |
|---|---|---|
| 阶段 | 批准之前 | 批准之后执行时 |
| 内容 | 一份完整实施计划（Markdown） | 一张步骤表（三档状态） |
| 谁看 | 用户审批 | 用户看进度、模型看当前状态 |
| 存在哪 | `customType="plan_mode"` | `customType="plan"` |

一个任务可以只有其中一个：直接说"帮我改个 bug"不会有规划模式，但可能用
`update_plan`；一次 `/plan` 产出计划并批准后，执行阶段照样可以再用 `update_plan`
记步骤。

---

## 3 只读约束：模式先判，规则后判

`permissions/evaluate.py` 的判定顺序是"模式硬限制 → 规则维度"。规划模式的硬限制从
`mode_allows_tool(...) -> bool` 换成了 `mode_block_reason(...) -> str | None`：拒绝
理由要能回到模型上下文，一句"plan 模式拒绝调用 write"比一个布尔值有用。

### 3.1 放行与拒绝

| 类别 | 工具 | plan 模式 |
|---|---|---|
| 只读 | `read` `grep` `find` `ls` `lsp` | 放行 |
| 计划 | `update_plan` `question` `submit_plan` | 放行 |
| 上下文 | `skill`（只读技能正文）、`task`（派生子代理） | 放行 |
| 网络 | `webfetch` `websearch` | 按 `default` 与域名规则（不放宽出网） |
| 写入 | `write` `edit` `format` | 拒绝（`plan.md` / `PLAN.md` 例外） |
| 命令 | `verify` | 拒绝（跑项目命令，可能写缓存目录） |
| 命令 | `bash` | 只在**结构判定确认只读**时放行 |
| 其它 | MCP 工具、扩展工具 | 拒绝（副作用未知，失败关闭） |

### 3.2 命令行按 argv 判，不按关键词判

`permissions/readonly.py` 把命令拆成段（复用 `split_shell_command`），逐段检查：

1. 含动态求值（命令替换、heredoc、`bash -c` 等）→ 拒绝；
2. 含重定向（`>`、`>>`、`<`）→ 拒绝；文件描述符复制（`2>&1`、`>&2`）与
   `>/dev/null` 除外：它们只改变输出去处，不碰工作区；
3. 程序名（basename）必须在只读白名单里：`ls` `cat` `head` `tail` `wc` `stat`
   `file` `du` `df` `tree` `basename` `dirname` `realpath` `echo` `uname`
   `whoami` `grep` `diff` `sort` `jq` `rg` `find` `git`；
4. 逐程序检查危险参数：`find -delete/-exec*`、`sort -o`、`tree -o`、`file -C/-c`、
   `tail -f`、`rg --pre`、`git --output/--ext-diff/--textconv`；
5. `git` 的子命令必须在只读子命令表里（`status` `diff` `log` `show` `rev-parse`
   `ls-files` `cat-file` 等），`git -c` 这类能改配置的全局选项不在表里；
6. 命令行里出现的凭证文件名（`.env`、`*.pem`、`id_rsa*`）→ 拒绝：路径规则只管
   `read`/`write` 的 `path` 参数，命令里的路径要单独挡。

这套判定的目标是"能确认才放行"。漏掉一种写法的代价是规划模式被绕开，多拒绝一条
命令的代价只是模型换用 `read`——两边不对等，所以白名单是唯一的入口。

### 3.3 批准不能越过模式

`permissions/engine.py` 的 `authorize` 先调 `evaluate`，`ask` 才走批准通道。模式级
拒绝发生在规则判定之前，所以用户在批准提示里点"允许"也执行不了写工具。这一条有
专门的用例固定：`test_approval_cannot_lift_a_mode_level_deny`。

### 3.4 子代理不能再按启动配置跑

`task` 在规划模式放行（只读探索很有用），前提是子代理也受同样约束。
`SubagentRuntime` 派生时把**父会话当前**的权限模式写进 `SpawnRequest.permission_mode`，
装配层按 `clamp_permission_mode(parent_mode, spec.permission_mode)` 取更严的一个。

改之前比较的是 `options.permission.mode`（启动时的那份），于是"运行中 /plan 或
`/permission mode read-only`"对子代理不生效——这是真实的绕过路径，顺手修掉。

---

## 4 计划：`submit_plan` 与回合边界的审批

### 4.1 工具只登记，不做决定

`tools/submit_plan.py` 的 `submit_plan` 接收一份完整 Markdown，调用
`PlanMode.submit` 落盘，工具结果是一句"已提交、本轮到此为止"。它既不切模式也不
问用户：工具执行期间切权限模式，会让这一次 run 后面的请求带着"当前只读"的提示词
去调用已经放开的权限，两侧对不上。

### 4.2 审批放在回合结束之后

REPL 的 `_turn`、TUI 的 `_turn` 在 `session.prompt(...)` 返回之后调
`_ask_plan_decision`：如果规划模式里有一版还没问过的计划，就用现有的
`question` 通道问一次三选一：

| 选择 | 发生什么 |
|---|---|
| 批准并开始执行 | `approve_plan()` → 权限模式恢复 → 起一轮"按计划实施" |
| 继续修改计划 | 保持规划模式；没写意见就再问一句"要改什么"，把意见作为下一轮输入 |
| 退出规划模式 | `leave_plan_mode()`，计划不执行，权限模式恢复 |

三件事被明确排除：模型输出计划不等于批准；模型认为计划合理不等于批准；
用户在规划模式里说"开始做"不等于批准——那条消息只会让模型继续完善或说明当前
处于规划模式，写操作仍然被拒。

审批题面由事件先渲染：`PlanModeEvent(reason="submitted")` 在
`PlanMode.submit` 里发出，渲染器把计划正文完整打一遍，然后才轮到那句"以上计划
是否批准？"。事件顺序即阅读顺序。

### 4.3 计划怎么进执行阶段

两条通道，一条是当下的、一条是持久的：

- `submit_plan` 的工具结果带着"已提交"的结论；批准之后那一轮的输入是
  "计划已获批准，按计划开始实施"；
- `PlanMode.prompt_section()` 在 `approved=True` 时把完整计划作为
  `<approved_plan>` 追加到系统提示词。提示词分节是转录里可重放的数据，压缩之后
  重新算一次就回来，不依赖任何一条消息活下来。

第二条是"完整传递给执行阶段"的真正保证：不是一句"开始执行"，是整份计划。

### 4.4 提示词按状态重算

`AgentSession._apply_plan_section()` 每轮从用户给的 `--append-system-prompt` 原文
重算：规划中给指引与当前草稿，已批准给完整计划，其余情况为空。重算而不是追加，
是为了让进入、提交、批准、退出走同一条路径，顺序怎么变都不留残留。

---

## 5 界面：一个状态，四个出口

| 入口 | 进入 | 查看 | 批准 | 退出 | 状态显示 |
|---|---|---|---|---|---|
| REPL | `/plan [目标]` | `/plan show` | 审批提问或 `/plan approve` | `/plan off` | 状态行"规划模式（只读）"、`/status` 模式行 |
| TUI | `/plan [目标]` | `/plan show` | 审批浮层或 `/plan approve` | `/plan off` | 面板"▤ 规划 · 规划中"含计划正文、状态栏权限 plan |
| RPC | `{"type":"plan","action":"enter"}` | `get_state.planMode` | `action: "approve"` | `action: "leave"` | `plan_mode` 事件 + `get_state` |
| HTTP/SDK | `POST /sessions/{id}/plan` | 同上 | 同上 | 同上 | 同上 |

`PlanModeEvent` 是唯一的状态变化事件，带完整状态与原因（`entered` / `submitted` /
`approved` / `revised` / `left`）。JSON 模式把它写成 `plan_mode` 记录，RPC 与 HTTP
共用同一个 wire 形状。

---

## 6 Agent 知识

1. **"模式"要落在能活过进程的对象上。** 提示词是每轮算出来的，权限引擎是内存对象，
   会话树是磁盘上的事实。只有第三样能回答"用户上次批准到哪一步"。把模式写进
   `custom` 条目之后，压缩、`/resume`、重启都不需要额外补偿逻辑。
2. **提示词与权限的更新节奏必须一致。** 系统提示词按回合算，权限判定按每次调用算。
   在同一次 run 中间换模式，会出现"提示词说只读、权限已放开"的窗口。审批放在回合
   边界不是为了 UI 好看，是为了让两侧看到同一个事实。
3. **只读保证要能回答"为什么拒绝"。** 布尔返回值只能让模型看到一句通用拒绝；
   带上具体理由（"find 的 -delete 会写文件"）之后，模型会自己换工具，而不是反复
   重试同一条命令。
4. **默认拒绝是唯一可维护的白名单策略。** 只读命令的判定表不可能穷尽所有写法，
   所以未列出的程序与参数一律拒绝。这个方向上的错误是"多问一句"，反方向的错误是
   "规划模式被绕开"。
5. **子代理是权限边界上最容易被忘掉的一条路。** 父会话切了模式、子代理还按启动配置
   跑，等于给了一个后门。派生时把父会话当前模式带过去，比在子代理里再判一次简单。
6. **审批的三种结论要用数据表达。** 三选一的标签是协议的一部分（`PLAN_APPROVAL_*`），
   工具、REPL、TUI、RPC 都按标签判定结论；改文案等于改协议。

---

## 7 如何验证

### 7.1 相关测试

```bash
TMPDIR="$(mktemp -d /Users/roy/Workspace/ppi-tmp/plan-unit-XXXXXX)" uv run pytest -q \
  packages/braid-coding-agent/tests/session/test_plan_mode_state.py \
  packages/braid-coding-agent/tests/permissions/test_plan_readonly.py \
  packages/braid-coding-agent/tests/tools/test_submit_plan.py \
  packages/braid-coding-agent/tests/repl/test_plan_question.py \
  packages/braid-coding-agent/tests/modes/test_rpc_plan_question.py \
  packages/braid-coding-agent/tests/modes/test_tui_model.py \
  packages/braid-coding-agent/tests/modes/test_tui_golden.py \
  packages/braid-coding-agent/tests/subagents/test_subagent_runtime.py \
  tests/cli/test_plan_mode.py tests/serve/test_serve_http.py
```

结果见 §7.2 的全量输出与下表的覆盖点。

| 验收点 | 用例 |
|---|---|
| `/plan` 进入模式并持续生效 | `test_plan_command_enters_plan_mode`、`test_plan_mode_is_injected_into_every_turn` |
| 只读工具放行、写工具拦截 | `test_read_only_tools_are_allowed`、`test_write_tools_are_blocked` |
| 修改性命令拦截、只读命令放行 | `test_mutating_or_unprovable_commands_are_rejected`、`test_read_only_commands_are_allowed` |
| 未知副作用工具默认拒绝 | `test_verify_and_unknown_tools_are_blocked` |
| 批准不能越过模式 | `test_approval_cannot_lift_a_mode_level_deny` |
| 子代理不绕过限制 | `test_spawn_request_carries_the_live_parent_mode` |
| 计划落盘、多轮修改、批准 | `test_plan_mode_end_to_end_approval_unlocks_writing` |
| 批准后完整计划进执行阶段 | `test_plan_with_goal_sends_a_turn_and_asks_for_approval`（`<approved_plan>`）、`test_plan_mode_end_to_end_approval_unlocks_writing` |
| 恢复与压缩后状态不丢 | `test_restore_reactivates_plan_mode_on_the_engine`、`test_restore_survives_compaction` |
| 三种入口的审批 | REPL/TUI 用例、`test_plan_command_enters_and_reports_state`、`test_plan_mode_over_http` |

### 7.2 全量

```bash
TMPDIR="$(mktemp -d /Users/roy/Workspace/ppi-tmp/plan-verify-XXXXXX)" uv run pytest -q
```

实测输出（2026-11-24）：

```text
2670 passed, 4 skipped, 69 deselected in 332.41s (0:05:32)
```

四条静态检查各自的结果：

```text
$ uv run ruff check .
All checks passed!
$ uv run ruff format --check .
502 files already formatted
$ uv run pyright
0 errors, 0 warnings, 0 informations
```

4 个 skip 来自沙箱后端探测（本机 `sandbox-exec: sandbox_apply: Operation not
permitted`），与本次改动无关；69 个 deselected 是 `-m network` 标记的实测用例。

### 7.3 真实端点

```bash
uv run --env-file .env pytest tests/cli/test_plan_command_live.py -m network -q -s
```

两条路径，合计 14 次请求（预算上限 18）：

```text
[live] requests=4 revisions=[0, 1, 1]
[live] plan_head='## 贪吃蛇实现计划'
[live] output_tail='... braid> 3\n· 已退出规划模式\n· 已退出规划模式，权限模式恢复为 full\nbraid> /quit'
.
[live] requests=10 approved=True
[live] report='# 报告\n\n报告需要写一句话。'
2 passed in 47.38s
```

第一条：模型自己读到 `notes.txt`、调用 `submit_plan` 交出一份完整计划，规划期间没有
创建任何文件；选"退出"之后权限模式恢复为 `full`，计划不执行。第二条：批准之后那一轮
模型按计划 `update_plan`、写 `report.md`、回读校验，文件内容与 `notes.txt` 一致。

实测里暴露过两个真实问题，都已修掉：

1. `--max-tokens 250/1200` 时输出被截断，`submit_plan` 的参数不完整、工具调用直接失败。
   一份完整 Markdown 计划加上思考过程需要更大的输出预算（实测 3000 稳定）。
2. 模型在空目录里会去读上级目录的 `pyproject.toml`，触发 `external_directory` 的批准
   提示；提示读走了测试脚本里预置的审批答案。真实使用里这不是问题（用户就在旁边），
   但它说明"读工作目录之外"仍然需要一次批准——规划模式没有绕过这条规则。

---

## 8 尚未覆盖与已知限制

1. **只读命令白名单是有限的。** `make`、`pytest`、`uv` 这类"看起来只读、实际会写
   缓存或产物"的命令一律拒绝；需要跑验证的规划请让模型改用 `read` 与 `grep`，
   或退出规划模式再跑。文件描述符复制与 `>/dev/null` 单独放行，其余重定向一律拒绝。
2. **MCP 与扩展工具在规划模式一律拒绝。** 没有可靠的副作用标注，无法确认就不放行。
   将来如果要放开，需要工具声明自己的只读属性，而不是加一条 allow 规则。
3. **批准只恢复权限模式，不放宽规则。** 启动时是 `read-only` 的会话，批准计划后
   仍然不能写——这是刻意的：批准计划与授权写文件是两件事。
4. **审批只在 REPL / TUI 自动弹出。** 非交互入口（`print`、`json`）提交的计划停在
   "待批准"，需要 RPC / HTTP 的显式 `approve`，或者在有交互的入口里 `/plan approve`。
5. **计划正文常驻系统提示词。** 批准之后每一轮都带 `<approved_plan>`，直到用户
   `/plan off` 或提交新计划。这是"完整传递给执行阶段"的代价，换掉它的前提是有
   更好的"计划何时算完成"的判据。
6. **TUI 不在计划面板内滚动。** 计划正文长于面板高度时只能看到开头；完整正文
   仍可以用 `/plan show` 打进会话记录。
