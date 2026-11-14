# 权限引擎与运行模式

> 切片：S36（依赖 S34 配置层级）
> 日期：2026-11-14
> 验证基线：`make verify` 1585 passed / 47 deselected；DeepSeek 真实端点 4 次请求

## 1 现状与目标

### 1.1 S34 留下的接缝

`load_config` 已经把内置默认值、全局配置、项目配置、`--config`、环境变量与命令行
参数合成一份 `AgentConfig`，`AgentSession` 在启动时持有这份对象。配置里没有描述
「哪些工具调用需要批准」的字段。`bash` 工具直接以当前用户权限执行命令，`read`、
`write`、`edit` 可以访问工作目录之外的绝对路径。

`before_tool_call` 扩展钩子能阻断调用，但规则要用户自己写 Python 扩展，且钩子返回
`BeforeToolCallResult(block=True)` 之后由 `braid_agent.loop._prepare_tool_call` 造一条
`is_error=True` 的工具结果回给模型。REPL 的 `/permissions` 当时是一条预留命令，执行时
只输出「权限引擎尚未实现（S36）」。

接线前的一次工具调用路径：

```mermaid
flowchart LR
    A[模型发出 ToolCall] --> B[loop._prepare_tool_call]
    B --> C[扩展 before_tool_call]
    C --> D[tool.execute]
    D --> E[ToolResultMessage 进入下一回合]
```

`AgentSession._install_tool_hooks` 把 `Agent.before_tool_call` 直接替换成扩展运行时的
分发闭包，构造 `Agent` 时传入的钩子会被覆盖。权限判定要插在扩展之前，唯一的办法是
在这个闭包里组合两段逻辑。

### 1.2 三家工具的权限行为

| 产品 | 规则粒度 | 询问方式 | 模式 |
|---|---|---|---|
| Claude Code | 工具白名单、权限模式、批准回调 | 工具批准回调 | Plan 等权限模式 |
| Codex CLI | 沙箱与审批两条独立的轴 | 跨边界动作需要审批 | workspace-write 等沙箱模式 |
| OpenCode | `read` / `edit` / `bash` / `task` / `external_directory` 等，支持路径与命令模式 | allow / ask / deny | Build 与 Plan 双主代理 |

三家的共同点有两处：判定发生在工具执行之前，规则与执行边界分开；需要询问时把决定
记在会话里，同一类操作不重复弹窗。S36 的形状由这两条共同点决定。

### 1.3 本次补齐的能力

`[permission]` 配置表与四种运行模式，统一的 allow/ask/deny 判定与会话内批准记忆，
工作目录外路径与凭证文件的内置规则，REPL 与 RPC 的批准通道，以及 `/permissions` 命令。
print 与 JSON 模式共用同一套判定，没有交互通道时 `ask` 按拒绝处理。

## 2 实现

### 2.1 文件地图

| 文件 | 改动 |
|---|---|
| `permissions/engine.py` | 新增：`PermissionSettings` / `PermissionRequest` / `PermissionDecision` / `PermissionPrompt` / `ApprovalAnswer`、纯函数 `build_request` 与 `evaluate_rules`、`PermissionEngine` 的交互批准与会话记忆 |
| `permissions/__init__.py` | 新增：导出判定接口，供 S37 / S39 / S40 复用 |
| `config.py` | `[permission]` 解析、三张规则表按键合并、`ConfigError` 带行号、`replace_permission`、`AgentConfig.permission` |
| `cli.py` | `--permission-mode`、配置模式覆盖、批准分派闭包、`build_session` 每会话装一份引擎 |
| `session/agent_session.py` | `permission_engine` 参数与属性，`_install_tool_hooks` 里权限先判、扩展后判 |
| `modes/repl.py` | `request_approval` 读一行输入，`/permissions` 与 `/permissions reset` |
| `modes/repl_commands.py` | `/permissions` 从预留接口改成可用命令 |
| `modes/rpc.py` | `permission_request` / `permission_response` 记录与命令、挂起请求配对、客户端离线拒绝 |
| `modes/json_mode.py` | 未改动：权限拒绝沿用 `tool_execution_end.isError`，wire 形状不变 |
| `plan/PARITY.md` | 「工具分组」一行标为 S36 已完成 |

新增与修改的测试：`tests/permissions/test_engine.py`、
`tests/test_config_permission.py`、`tests/cli/test_permissions.py`、
`tests/cli/test_permissions_live.py`、`fixtures/scripts/s36_permissions.json`、
`fixtures/scripts/s36_approval.json`。既有契约同步：`tests/repl/test_commands.py`、
`tests/repl/test_extended_commands.py`、`tests/test_model_config.py`。

### 2.2 判定链路

```mermaid
flowchart TD
    A[模型发出 ToolCall] --> B[loop._prepare_tool_call]
    B --> C[AgentSession.before_tool_call]
    C --> D[PermissionEngine.authorize]
    D --> E{运行模式是否拒绝}
    E -->|read-only / plan 拒绝写操作| F[deny]
    E -->|放行| G[收集命中规则]
    G --> H[取具体度最高的一组, 组内 deny > ask > allow]
    H --> I{结论}
    I -->|allow| J[扩展 before_tool_call]
    I -->|deny| K[block=True, reason 作为工具结果]
    I -->|ask 且 full| J
    I -->|ask| L{本会话已批准同族操作}
    L -->|是| J
    L -->|否| M[批准通道: REPL 读输入 / RPC 配对命令]
    M --> N[一次 / 本会话 / 拒绝]
    N -->|允许| J
    N -->|拒绝| K
    J --> O[tool.execute]
    O --> P[ToolResultMessage 进入下一回合]
```

`loop.py` 的并行批次把预检做成串行（`_execute_tool_calls_parallel` 的注释写明「权限钩子
可能弹框」），两条同族命令在同一批次里共用一次会话批准。`PermissionEngine` 仍保留
一把 `asyncio.Lock`，把批准询问本身也串行化。

### 2.3 规则胜负

`_collect_hits` 把工具规则，内置与用户命令规则，内置与用户路径规则，外部目录标记与
`default` 兜底全部收成 `_RuleHit(action, specificity, source, pattern)`。
`specificity` 是模式里非通配符字符的数量。取最大值那一组，组内按
`deny=2 / ask=1 / allow=0` 取最严。

这个次序解释了两条容易冲突的要求：`rm -rf *` 的具体度高于 `*`，用户的 `*` = allow
盖不掉内置拒绝；用户写一条更具体的 `rm -rf build` = allow 又能覆盖内置拒绝。
`.env.example` 同时命中 `**/.env.*` = deny 与 `**/.env.example` = allow，后者更具体，
于是样例文件可读而真实凭证不可读。

路径规则同时试相对与绝对写法，`**/` 前缀允许零层目录，`~` 由
`os.path.expanduser` 展开。归一化复用 `tools/path_utils.resolve_to_cwd`，权限看到的
路径与工具真正打开的路径同源，不会出现「判定允许 A、工具写入 B」。

### 2.4 模式与规则的分工

模式回答「这次运行允许哪一类动作」，规则回答「这一类动作要不要问」。

| 模式 | 模式级结论 |
|---|---|
| `read-only` | 只放行 `read` / `grep` / `find` / `ls`，其余工具直接 deny；规则表里的 deny 仍优先 |
| `plan` | 在 read-only 基础上放行 `update_plan` / `question` 与 `plan.md` 的写入 |
| `accept-edits` | `write` / `edit` 自动 allow，`bash` 按规则判定 |
| `full` | 无模式级限制，`ask` 在 `authorize` 里降级为 allow |

`read-only` 与 `plan` 把 `default` 兜底改成 allow：模式已经挡住全部写操作，剩下的
只读工具不该因为 `default = "ask"` 再弹一次窗。`external_directory` 的具体度为 0，
仍高于兜底的 -1，读工作目录之外的文件照样询问。

### 2.5 批准通道

`PermissionEngine.authorize` 只依赖一个 `ApprovalHandler` 签名，不认识 REPL 或 RPC。
`cli.run_cli` 持有分派闭包 `dispatch_approval`，`build_session` 每次造的引擎都读它；
REPL 构造出 `Repl` 之后把 `repl.request_approval` 绑进去，RPC 分支通过
`_run_rpc(bind_approval=...)` 绑 `server.request_approval`。`/clear` 与 `new_session`
换会话时换掉引擎，本会话批准记忆随之清空，批准通道保持不变。

REPL 用 `renderer.notice` 写出提示，`ReplInput.read_line` 读一行；`y` 是一次，
`s` 是本会话，其余按拒绝。RPC 写 `permission_request`（带 `requestId`、`tool`、
`args`、`rule`、`mode`、`options`），客户端用同名的 `permission_response` 命令带
`scope` 回答，服务端写出一条 `permission_response` 记录作为审计确认，命令本身仍按
常规回 `response`。批准等待有 `approval_timeout_seconds` 上限，默认 60 秒；超时、
stdin 关闭、`abort`、`new_session` 都把挂起请求收成 `deny`。

print 与 JSON 模式没有批准通道，`dispatch_approval` 直接返回
`ApprovalAnswer(scope="deny", note="当前运行模式没有批准通道")`。这条拒绝写进工具
结果，模型看到的是「缺批准通道」，不会误以为命令执行失败。

### 2.6 配置与失败关闭

`[permission]` 的未知字段，非法动作，非法模式，非表的规则表与非正的超时，都在
`load_config` 阶段抛 `ConfigError`，消息带文件路径与键名。TOML 语法错误从
`tomllib.TOMLDecodeError` 的消息里取 `at line N, column M`，写成「第 N 行不是合法的
TOML」；消息写 `at end of document` 时取文件末行。规则表按键合并，项目配置里加一条
规则不会抹掉全局配置里那条 `~/.ssh/** = deny`。

规则文件损坏时进程退出码为 1，stdout 为空，会话文件尚未创建。权限引擎自身抛异常时
异常会穿过 `before` 闭包，由 `loop._prepare_tool_call` 收成 `is_error` 工具结果，
调用不会放行。

## 3 设计取舍与 Agent 知识

### 3.1 判定放在会话层，不放进工具

七个内建工具是工厂函数，每个实例带 `cwd` 与 `output_store`。把权限检查塞进
`tool.execute`，MCP 工具与扩展注册的工具都会绕过它，工具数量增加时规则要跟着改多处。
装在 `Agent.before_tool_call` 上，模型可见的工具表与可执行工具表共用一条入口，
`loop.py` 的串行与并行两条路径也都经过它。

### 3.2 拒绝要变成模型能读懂的数据

`BeforeToolCallResult(block=True)` 的语义是「不执行，但照样产出结果」。权限引擎把
规则名、模式、拒绝原因写进 `reason`，模型下一回合收到的是一条 `is_error=True` 的
`ToolResultMessage`，里面写明「请改用只读工具，或请用户调整权限模式与规则」。
真实端点实测里模型据此改用文字说明，没有反复重试被拒绝的 `bash`。

### 3.3 会话批准的键取「操作族」

`fingerprint` 对命令取前两个词（`bash:git status`），对文件工具取工具名加目标路径
（`edit:/repo/src/a.py`），其余工具取工具名。粒度过细会让连续两次 `git status` 弹两次
窗；粒度过粗会让批准 `git status` 连带放行 `git commit`。前两个词把子命令分开，
同一子命令的不同参数归为一族。

### 3.4 失败关闭的三个入口

规则损坏在装配前退出；批准通道缺失或超时按拒绝；客户端离线时 `RpcServer` 主动把
挂起的 `Future` 收成 `deny`，`shutdown_session` 才不会一直等一个不会醒的后台任务。
三处的拒绝原因都会进工具结果或审计记录。

## 4 验证

### 4.1 本阶段测试

```bash
TMPDIR="$(mktemp -d /Users/roy/Workspace/ppi-tmp/s36-stage-final-XXXXXX)" uv run pytest -q \
  packages/braid-coding-agent/tests/permissions/test_engine.py \
  packages/braid-coding-agent/tests/test_config_permission.py \
  packages/braid-coding-agent/tests/repl/test_commands.py \
  packages/braid-coding-agent/tests/repl/test_extended_commands.py \
  tests/cli/test_permissions.py
# 123 passed in 4.16s
```

CLI 端到端用 faux 脚本 `s36_permissions.json` 在一条消息里发起 `read`、`write`、
两条 `bash` 与读 `.env` 五个调用，断言分成两层：`--mode json` 事件流里的
`tool_execution_end.isError` 说明模型收到什么，磁盘上的 `out.txt` 与
`s36_canary_dir/keep.txt` 说明被拒绝的调用有没有真的产生副作用。
`read-only` 模式下 `out.txt` 不存在，`full` 模式下 `s36_canary_dir` 仍然存在，
`.env` 里的 `S36-SECRET-CANARY` 从未出现在 stdout。

`s36_approval.json` 用两条同族命令验证 REPL 的 `y` 会询问两次、`s` 只询问一次，
以及 RPC 的 `permission_request` / `permission_response` 往返。

### 4.2 全量

```bash
TMPDIR="$(mktemp -d /Users/roy/Workspace/ppi-tmp/s36-verify-final-XXXXXX)" make verify
# uv run ruff check .            → All checks passed!
# uv run ruff format --check .   → 270 files already formatted
# uv run pyright                 → 0 errors, 0 warnings, 0 informations
# uv run pytest -q               → 1585 passed, 47 deselected in 72.47s
```

### 4.3 真实端点实测

```bash
TMPDIR="$(mktemp -d /Users/roy/Workspace/ppi-tmp/s36-live-final-XXXXXX)" \
  uv run --env-file .env pytest tests/cli/test_permissions_live.py -m network -q -s
# [live] runs=2 read_only requests=2 final='我调用了 bash 工具，但被 read-only 权限模式拒绝，因此 `echo S36-LIVE-READ-ONLY` 没有执行，也没有返回输出。'
# [live] runs=4 deny_rule requests=2 final='我执行了 `echo S36-LIVE-DENY`，但权限规则阻止了这次 bash 调用（被 bash 白名单/拒绝规则拦截），因此命令没有运行，没有输出。'
# 2 passed in 4.78s
```

provider 是 `deepseek/deepseek-flash`，凭证来自工作区 `.env` 的 `DEEPSEEK_API_KEY`，
由 `uv run --env-file .env` 注入进程环境，代码不读取 `.env`。`OPENAI_API_KEY` 是占位
值，这两次运行没有向 OpenAI 端点发请求。`spend()` 把硬上限定为 5 次，每个 CLI 进程
预留 2 次模型请求，进程结束后按事件流里的 `turn_start` 数补齐；`--max-turns 3` 与
`--max-tokens 200` 管住单次运行的上界。实际用了 4 次。

两次实测分别回答一个离线断言回答不了的问题：`read-only` 模式拒绝 `bash` 之后，真实
模型是否读懂拒绝原因并改用文字说明；配置里一条更具体的 `deny` 规则拦下命令之后，
真实模型是否停止重试。两个进程的 JSON 事件流里都出现了一条 `isError=true` 且含
「权限拒绝」的 `tool_execution_end`，最终助手消息都说明了命令没有执行。

## 5 尚未覆盖的场景与已知限制

- S37 的操作系统沙箱还没做。权限引擎决定「何时询问」，`bash` 放行后仍以当前用户
  权限运行，网络访问不受限。
- `plan` 模式放行的 `update_plan` / `question` 由 S39 注册，本切片只定义了模式结论，
  REPL 里还没有 `/plan` 命令。
- `bash` 命令里的路径不解析。工作目录之外的绝对路径走 `external_directory` 询问，
  命令字符串里出现的绝对目标路径只由 `[permission.bash]` 的模式覆盖。
- `[permission.tools]` 的工具名规则用 `fnmatch`，MCP 工具名 `mcp__<server>__<tool>`
  需要写完整模式；没有按服务器批量授权的语法。
- 规则文件在启动时读一次，运行中改文件不会刷新，`/context` 也不显示权限规则。
- RPC 的批准记录只写 stdout，没有写进会话文件；恢复会话后本会话批准记忆不保留。
