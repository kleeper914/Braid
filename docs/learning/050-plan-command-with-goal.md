# /plan 带目标：一次只读规划请求的临时模式切换

本文记录一次 REPL 入口修复。用户执行 `/plan 给出一个贪吃蛇项目规划` 时，
Braid 报 `[错误] /plan 不接受参数`。修复后这条命令进入规划模式：只读探索、用
`update_plan` 产出步骤表、停下来等确认，磁盘上的源码一个字节都不改。改动落在
`repl_commands.py` / `repl.py` / `agent_session.py` / `permissions/engine.py`，
设计与验证按仓库根 `AGENTS.md` 第 4 条组织。

---

## 1 现状：命令解析挡住了目标参数

### 1.1 报错从哪来

`parse_slash_command`（`modes/repl_commands.py`）把一行输入拆成命令名与参数原文。
它查命令表 `SPECS`，每条命令带一个 `takes_args`。`/plan` 的条目是：

```python
CommandSpec("plan", "/plan", "查看当前计划与各步骤完成状态", False)
```

第 4 个位置参数 `False` 就是 `takes_args`。解析函数末尾有一条硬规则：

```python
args = rest.strip()
if args and not spec.takes_args:
    raise CommandError(f"{spec.usage} 不接受参数，收到：{args}")
```

于是 ` /plan 给出一个贪吃蛇项目规划` 在解析阶段就被挡下，REPL 打印错误后继续循环，
请求根本没有发出。这条规则本身是对的（`/quit now` 这类输入不该被静默忽略），
问题在于 `/plan` 的命令规格定错了：它只会查看已有计划，缺少"带目标发起规划"这一档。

### 1.2 三家产品怎么做

`terminal.space` 与 `agentscli.com` 的横向对比给出一致结论：`/plan` 是进入 Plan
模式的入口，可以带一个任务种子。Claude Code 的 `/plan fix the auth bug` 与 Shift+Tab
进的是同一个 Plan 模式；Codex 的 `/plan` 是原生命令，只读保证来自只读沙箱；OpenCode
用独立的 plan 代理，默认拒绝编辑。三家的共同语义是：**只读探索 → 产出计划 → 等人确认**，
计划留在当前会话里，切回执行模式后探索结果仍在上下文中。

Braid 的差异在持久层：计划存会话树的 `custom` 条目（S39，见 `046`），不进上下文，
压缩与恢复后仍在。本次修复沿用这套机制，规划产出照旧落进 `PlanStore`。

### 1.3 缺的那块能力

S39 已经有 `update_plan` 工具、`PlanStore`、plan 权限模式（`--permission-mode plan`），
但存在两个缺口：

1. `/plan` 不接受参数，用户没法从 REPL 入口发起一次带目标的规划；
2. plan 模式只能在启动时用 `--permission-mode plan` 定下，`PermissionEngine` 没有
   `set_mode`，运行中切不了模式。`046` §3.5 与 §11 把这条记为"后续工作"。

换会话（`--permission-mode plan` 重启）能把模式定成 plan，但那会丢掉当前已经探索出的
上下文，与"带着这份对话做规划"的诉求相悖。

---

## 2 设计取舍

### 2.1 命令层：让 `/plan` 收参数，两种入口共存

`CommandSpec` 改为 `takes_args=True`，用法写成 `/plan [目标]`。`Repl._handle_command`
的 `case "plan"` 按有无参数分流：

```python
case "plan":
    if command.args:
        await self._turn_planned(command.args)
    else:
        self._cmd_plan()
```

无参数时仍走原来的 `_cmd_plan()`，展示已有计划；带参数时走 `_turn_planned()`，发起
一次规划请求。这样 `/plan` 的两种用法都保留，旧的肌肉记忆不会失效。

`_turn_planned()` 与普通的 `_turn()` 同形：路由、`SIGINT` 安装、状态行 spinner 和异常
收口都一样，abort 排空也没差别；只把会话调用从 `prompt` 换成 `prompt_plan`。REPL 的边界
因此没有被打破，它依旧只调 `AgentSession` 的公开动作，不实现第二套回合判断。

### 2.2 会话层：一次请求内的临时切换

`AgentSession.prompt_plan(text)` 是新加的公开方法，做两件临时改动，然后复用 `prompt()`：

```python
previous_mode = engine.set_mode("plan")
previous_append = self._base_prompt.append_system_prompt
combined = f"{previous_append}\n\n{PLAN_MODE_INSTRUCTION}".strip()
self._base_prompt = replace(self._base_prompt, append_system_prompt=combined)
self._prompt = replace(self._prompt, append_system_prompt=combined)
try:
    await self.prompt(text, images)
finally:
    engine.set_mode(previous_mode)
    self._base_prompt = replace(self._base_prompt, append_system_prompt=previous_append)
    self._prompt = replace(self._prompt, append_system_prompt=previous_append)
```

两点都放在 `finally` 里恢复，理由各自不同：

- **模式恢复**：一次规划不能把会话永久锁在 plan 模式，否则用户确认后想执行时写操作
  仍被拒。`previous_mode` 用返回值带回，切回的是用户原本的模式（full 也好、plan 也好）。
- **提示词恢复**：规划指引只属于这一次请求，不能泄漏进后续普通回合的系统提示词。
  恢复的是 `previous_append`，用户在启动时用 `--append-system-prompt` 加的内容原样保留。

复用的部分是：`prompt()` 里的工具刷新、扩展 `before_agent_start`、提示词补丁、压缩
阈值检查、事件顺序、护栏、落盘、完成证据。规划与普通回合的差别只在"模式 + 一段指
引"，其余行为一致，这保证 `plan_update` 事件顺序这类契约不被绕开。

`PLAN_MODE_INSTRUCTION` 是一段中文指引，要求模型：只用只读工具探索、用 `update_plan`
出计划、不要改源码或执行写操作、产出后停下来等确认。硬约束由权限引擎负责，提示词只
负责让模型理解意图。两者分工，与 S39 "模式是数据、提示词是引导"的既有做法一致。

### 2.3 权限层：原地 set_mode，让钩子读到新模式

`PermissionEngine.set_mode(mode)` 原地替换 `self._settings`：

```python
if mode not in PERMISSION_MODES:
    raise ValueError(f"未知权限模式：{mode}")
previous = self._settings.mode
self._settings = replace(self._settings, mode=mode)
return previous
```

这里有个容易踩空的细节。`_install_tool_hooks` 里的 `before` 闭包捕获的是**引擎对象引用**
（`engine = self._permission_engine`），而 `authorize()` 每次判定都读 `self._settings.mode`。
所以原地换 `settings` 就能让下一次工具判定按新模式走，无需重建 `AgentSession` 或重装钩子。
如果改成"造一个新引擎对象赋值给会话"，钩子捕获的旧引用不会跟着变，`write` 照样按
旧模式放行。这正是需要避开的做法。

未知模式直接抛 `ValueError`，不留静默兜底。模式名拼错时若落到更宽松的默认值，安全
属性就被悄悄侵蚀了。

### 2.4 失败关闭：没有权限引擎就拒绝规划

`prompt_plan` 开头检查 `self._permission_engine is None`，是则抛 `RuntimeError`。
plan 模式的只读保证依赖权限引擎在工具层拒绝写入。没有它，"规划模式"只剩提示词
软约束，模型仍可能改文件。CLI 的 `build_session` 无条件装配 `PermissionEngine`，所以
正常启动不受影响；通过库 API 自建会话、没装权限引擎的调用方会立刻拿到清晰错误。
让它在入口就失败。没有引擎的规划态仍可改盘，算不上安全。

---

## 3 Agent 知识

1. **slash 命令的参数规则要跟着能力走**。把"不接受参数"当作通用护栏没错，但命令一旦
   获得新能力，规格必须同步更新；否则护栏会把合法用法挡在解析层，用户只看到命令
   报错，猜不到真实原因是规格没跟上。
2. **临时模式切换的落点是握住状态的那个对象**。钩子捕获对象引用，判定读对象上的
   设置，那么切换就在这个对象上原地做。换对象而不改引用是这类场景最常见的失效方式。
3. **提示词补丁也是会话数据**。临时注入的指引会作为一条系统消息补丁落盘；恢复后在
   下一次 `prompt` 由 `patch_for` 算出反向补丁移除。这让"这次请求多了一条规则"成为可
   重放的事实，进程内存里不留暗状态。
4. **交互界面的规划与普通回合必须同形**。中断、状态行、异常收口在两处保持一致，用户
   才不会发现"/plan 时 Ctrl+C 不好使"这类割裂。把差异压到会话层的一个方法里，是让
   界面保持简单的关键。
5. **只读保证要落在工具层**。提示词让模型"不想改"，权限引擎让模型"改不了"。实测中
   模型试图运行 `bash ls -la; git status`，被 plan 模式拒绝，磁盘始终没有新文件。
   硬约束覆盖了软引导失效的情况。

---

## 4 如何验证

### 4.1 本阶段测试（离线）

```bash
export PATH="/Users/roy/.local/bin:$PATH"
TMPDIR="$(mktemp -d /Users/roy/Workspace/ppi-tmp/plan-fix-green2-XXXXXX)" \
  uv run pytest -q \
  packages/braid-coding-agent/tests/repl/test_commands.py \
  packages/braid-coding-agent/tests/permissions/test_engine.py \
  packages/braid-coding-agent/tests/repl/test_plan_question.py
```

结果：`102 passed in 0.31s`。覆盖命令解析（`/plan` 带参数保留内部空格）、`set_mode`
返回旧值与即时生效、规划期间模式为 `plan` 且结束后恢复 `full`、规划指引注入系统提示词、
模型产出计划后 `/plan` 能看到它、无参数 `/plan` 保持旧行为。

### 4.2 全量测试

```bash
TMPDIR="$(mktemp -d /Users/roy/Workspace/ppi-tmp/plan-fix-verify3-XXXXXX)" make verify
```

`make verify` 的四步分别执行（合并运行时被默认 120 秒超时打断，改成单步运行）：

- `uv run ruff check .` → `All checks passed!`
- `uv run ruff format --check .` → `330 files already formatted`
- `uv run pyright` → `0 errors, 0 warnings, 0 informations`
- `TMPDIR="$(mktemp -d ...)" uv run pytest -q` →
  `1935 passed, 4 skipped, 52 deselected in 192.12s (0:03:12)`

4 个 skip 来自沙箱后端探测：本机 `sandbox-exec: sandbox_apply: Operation not permitted`，
与本次改动无关。52 个 deselected 是 `-m network` 标记的实测用例，单独跑。

### 4.3 真实端点实测（DeepSeek）

用工作区 `.env` 里的 `DEEPSEEK_API_KEY`，provider 与模型是 `deepseek/deepseek-flash`，
请求预算硬上限 5 次：

```bash
TMPDIR="$(mktemp -d /Users/roy/Workspace/ppi-tmp/plan-live2-XXXXXX)" \
  uv run --env-file .env pytest tests/cli/test_plan_command_live.py -m network -q -s
```

结果：`1 passed in 6.74s`。进程内计数 `runs=5`、会话文件里数出的 `assistant` 消息
`requests=5`，正好压在 5 次上限内。脚本以 stdin 驱动 REPL：

```
/plan 先调用 update_plan 给出一份贪吃蛇项目规划（至少三步：设计数据结构、实现移动与吃食物、运行验证），再读 notes.txt 补充细节，然后停下等确认，不要写任何文件
/quit
```

实测断言与观察：

- 不再出现 `不接受参数`；模型调用 `update_plan` 产出 3 步计划：设计数据结构、实现
  移动与吃食物、运行验证；
- 规划指引出现在会话记录的系统消息 `addendum` 分节里；
- 磁盘只读：预置的 `notes.txt` 内容未变，项目目录里没有多出任何文件。模型中途尝试
  `bash ls -la; git status` 被 plan 模式拒绝（输出里的 `✗ bash ...`）；
- 计划渲染到界面（`计划（第 …` 与 `[>]` 步骤行），`/quit` 正常退出。

第一次尝试用 `--max-turns 3` 且目标措辞较泛，模型把预算花在反复探索（ls/read/bash/
find/ls）上，没来得及出计划就撞上回合上限。只读约束同样生效，但没有满足"产出计划"
断言。把上限提到 4、目标改成"先调用 update_plan、再只读补充"后通过。这个调整涉及
测试输入与预算参数，生产行为未改。

---

## 5 尚未覆盖

- **RPC / JSON 模式**：`/plan` 是 REPL 的 slash 命令，只有交互模式解析。RPC 客户端想
  发起同样的规划，需要在协议层加一个 `plan` 命令或复用 `prompt` 加指引；本次未做。
- **规划中途切换模式**：当前是"一次请求临时切、结束即恢复"。若用户想在规划与执行之间
  反复往返（Claude Code 的 Shift+Tab 那种常驻切换），需要会话级的状态机与界面提示。
- **多模态目标**：`prompt_plan` 接受 `images` 参数，但 `/plan` 命令目前只传文本；从 REPL
  带图片规划没有入口。
- **预算精确控制**：依赖 `--max-turns` 间接约束请求数（一个回合内可能多次请求）。CLI
  没有暴露 `max_requests_per_run` 开关，实测靠事后数 `assistant` 消息核对上限。
