# 权限命令与规则分层

> 切片：S51（`/permission` 与方案 B）
> 日期：2026-11-22
> 验证基线：`make verify` 2556 passed / 4 skipped / 68 deselected；针对性测试 220 passed

## 1 现状与目标

### 1.1 S36 留下的形状

S36 已经把权限判定接到 `Agent.before_tool_call` 上，一次工具调用在参数校验之后、执行之前经过 `PermissionEngine.authorize`。四种运行模式、四张规则表、四种批准通道与会话内批准记忆都已具备，判定核心 `evaluate_rules` 是纯函数。

S36 的缺口集中在五处：

- 规则合并后没有来源信息，`/permissions` 只能报总数，用户看不出某条 allow 来自哪里。
- 规则只能写在 `config.toml`，运行中不能增删；批准只有一次、本会话、拒绝三档，跨会话要重新批准。
- 项目配置没有信任门。一个仓库写 `mode = "full"`、`default = "allow"`，用户克隆后直接运行就按仓库的意愿放宽。
- `bash` 规则用 `fnmatchcase` 匹配整条命令。`git status* = allow` 会放行 `git status && rm -rf ~`。
- `full` 把任何 `ask` 降成 `allow`，`accept-edits` 把写工具的非 deny 结论降成 `allow`，用户显式写下的 ask 规则失效。

### 1.2 本次目标

新增 `/permission` 指令，覆盖查看状态、切换模式、管理 allow / ask / deny 规则、重置与项目信任。同时把规则来源、运行时持久化与信任状态补齐，修掉复合命令、绝对路径与符号链接三类绕过。

## 2 实现

### 2.1 模块分层

```mermaid
flowchart TD
    CFG[config.py] --> MODEL[permissions/model.py]
    CFG --> MATCH[permissions/matching.py]
    CFG --> STORE[permissions/store.py]
    MODEL --> EVAL[permissions/evaluate.py]
    MATCH --> EVAL
    POLICY[permissions/policy.py] --> EVAL
    EVAL --> ENG[permissions/engine.py]
    STORE --> ENG
    CMD[permissions/command.py] --> ENG
    CMD --> STORE
    REPL[modes/repl.py] --> CMD
    TUI[modes/tui.py] --> CMD
    ENG --> HOOK[AgentSession.before_tool_call]
    ENG --> APPROVAL[四种批准通道]
    ENG --> OBS[observability]
```

| 模块 | 职责 |
|---|---|
| `model.py` | 规则、请求、判定、模式、批准作用域等领域类型；内置规则与工具分组 |
| `matching.py` | 工具名、路径、主机匹配；shell 分段、包装器剥离、绝对路径变体；真实路径 |
| `policy.py` | 模式级放行与兜底动作 |
| `evaluate.py` | 纯判定：维度内具体度、维度间严重程度 |
| `store.py` | 运行时规则文件读写与项目信任记录 |
| `engine.py` | 运行时协调：规则集合、批准、会话记忆、最近判定 |
| `command.py` | `/permission` 参数解析与执行，返回与通道无关的行 |

`engine.py` 保留运行时协调的职责，约 500 行；判定、匹配、策略、存储、命令各自独立。`evaluate.py` 不依赖引擎，测试可以直接喂规则集合与上下文。

### 2.2 规则胜负分两层

这是本次最重要的语义变化。

S36 把所有命中规则放在一起，按具体度取最高，再在组内取最严。这个算法在单一维度里成立，跨维度会出问题：

- `[permission.tools] bash = "deny"` 的具体度是 4，某条 `bash "git status*" = "allow"` 的具体度是 10。全局按具体度排序时，allow 胜出，工具级拒绝被绕过。
- 复合命令里一段 `git status` 命中 allow（10），另一段 `rm -rf build` 命中 deny（7）。全局按具体度排序时，allow 胜出，危险的那一段没有生效。

新算法分两层：

1. **维度内按具体度。** 工具、命令、路径、域名各是一组。同一组里取具体度最高的一条，具体度相同再按 deny > ask > allow。
2. **维度之间按严重程度。** 任意一组 deny 就是 deny；没有 deny 时任意一组 ask 就是 ask；全部 allow 才 allow。具体度只在同一组内部起作用。

`default` 只在没有任何显式维度命中时生效。`bash` 命令的兜底 `bash:*` 属于命令维度，按 `default` 推出：`default = "deny"` 时为 deny，其余为 ask。

这条语义保住了 S36 的两个例外：`.env.example` 在同一条路径维度里用更高的具体度压住 `.env.*` 的 deny；用户写的 `rm -rf build` 在命令维度里压住内置的 `rm -rf *`。同时堵住了跨维度与复合命令两类绕过。

### 2.3 复合命令分段

`matching.split_shell_command` 用标准库 `shlex` 的 `punctuation_chars` 按 `;`、`&&`、`||`、`|`、换行与子 shell 括号切段。换行在分词前替换成分号，引号内的换行也会被切开，判定更保守。

每段先剥离前置环境变量赋值与包装器 `env`、`timeout`、`nice`、`nohup`、`command`、`builtin`、`time`，再匹配：

- deny 与 ask 规则同时匹配有效段与绝对路径程序的 basename 版本。
- allow 规则只匹配有效段的原样。`/tmp/evil/git status` 不会借用 `git status*` 的 allow。
- 任一段 deny 则整条 deny；任一段 ask 或动态求值则整条 ask；全部 allow 才 allow。

动态求值包括 `$(...)`、反引号、`${...}`、heredoc、`eval`、`exec`、`source`、`bash -c`、`sh -c`、`xargs`、`find -exec` 等。动态命令额外加一条 ask，不会被宽泛的 allow 自动放行。

会话批准的指纹也跟着改：单段命令取前两个词，复合命令与动态命令取完整命令。否则批准一次 `git status` 会连带放行 `git status && echo hi`。

### 2.4 模式只放宽兜底

`policy.mode_default` 只改没有规则命中时的兜底：

- `read-only` 与 `plan`：放行的只读工具兜底 allow；网络工具仍按 `default`，因为它们会把数据发出去。模式级拒绝在判定之前，规则不能覆盖。
- `accept-edits`：写工具的兜底 ask 改成 allow。显式 ask 规则仍然询问。
- `full`：兜底 ask 改成 allow。显式 ask 规则仍然询问。

内置的 `bash "*" = ask` 被删掉，改成判定层按 `default` 生成的 `bash:*` 兜底。这样用户显式写的 `bash "*" = ask` 与内置兜底在类型上分开：前者是规则，`full` 不会放宽；后者是兜底，`full` 会放宽。

### 2.5 路径的真实形式

`build_request` 为每个路径同时保留词法形式与 `os.path.realpath` 结果。路径规则匹配两份，任一份命中 deny 就拒绝；`external` 判断也用真实路径。

工作区内的符号链接指向 `~/.ssh/id_rsa` 时，词法路径 `/repo/link` 不命中 `~/.ssh/**`，真实路径 `~/.ssh/id_rsa` 会命中。工具本身仍使用词法路径，`path_utils.py` 的取舍不变。

### 2.6 运行时规则与项目信任

运行时规则写在两个文件：

- `~/.braid/permissions.toml`：全局；
- `<cwd>/.braid/permissions.local.toml`：项目。

文件用 `[[rules]]` 数组表，读取用标准库 `tomllib`，写入整份重写。这两个文件由工具生成，不承诺保留注释；用户手写的 `config.toml` 永远不被重写。

项目信任记录在 `~/.braid/permission_trust.json`，形状与 `mcp/trust.py` 一致：项目路径、指纹、确认时间。指纹只覆盖 `.braid/config.toml`，因为运行时写入 `permissions.local.toml` 是用户的显式动作，不该让项目立刻退回未信任。

未信任项目的处理：

- `config.toml` 与 `permissions.local.toml` 里的 deny 规则照常加载；
- allow、ask 规则不加载；
- `mode`、`default`、`approval_timeout_seconds` 沿用全局设置；
- 启动参数 `--trust-project` 或 `/permission trust` 打开信任。

`load_config` 按「全局配置 → 全局运行时规则 → 项目配置 → 项目运行时规则 → `--config` → 环境变量」的顺序读取。项目配置的信任状态在调用 `_merge_permission` 时传入，未信任时只接受 deny 规则。

### 2.7 `project` 批准作用域

`ApprovalScope` 增加 `project`。批准提示的选项按条件动态给出：

- 引擎持有规则存储；
- 项目已信任；
- 这次调用有可保存的规则。

三个条件同时成立时，选项是「一次 / 本会话 / 写入项目规则 / 拒绝」。写入项目规则按调用类型生成一条精确规则：

| 调用 | 保存的模式 |
|---|---|
| `bash` | 完整命令原文 |
| 文件工具 | 目标路径，工作区内相对、工作区外绝对 |
| 网络工具 | 精确主机 |
| 其他工具 | 工具名 |

保存完整命令是有意选择。按前两个词生成前缀会把 `rm -rf build` 变成 `rm -rf *`，一次批准放行一整类危险命令。需要更宽的前缀时，用 `/permission allow bash "..."` 显式写。

复合命令与动态命令没有可保存的单条规则：命令规则按段匹配，整条命令的规则不会命中任何一段。这两类调用只提供一次、本会话与拒绝。

项目批准写入规则时不允许把已有的 deny 静默改成 allow。`PermissionStore.append_rule` 在 `replace=False` 时遇到同模式不同效果会抛出错误，批准变成拒绝，提示用户先用 `/permission allow --project --force`。

### 2.8 `/permission` 命令

`command.parse_permission_command` 是纯函数，用 `shlex.split` 处理引号，支持 `--project`、`--global`、`--force`、`--yes`、`--revoke`。`execute_permission_command` 只依赖引擎与存储，返回 `(role, text)` 行，REPL 与 TUI 各自渲染。

支持的命令：

```text
/permission
/permission show [tools|bash|paths|domains|all]
/permission mode [read-only|plan|accept-edits|full] [--project|--global]
/permission allow|ask|deny <表> <模式> [--project|--global] [--force]
/permission remove <表> <模式> [--project|--global]
/permission reset [session|project|global] [--yes]
/permission trust [--revoke]
```

`/permissions` 是别名，旧的 `/permissions reset` 仍然可用。命令不进入模型上下文，只改会话状态与规则文件。

REPL 的批准提示增加第四档 `p=写入项目规则`，TUI 的审批浮层增加「写入项目规则并允许」并支持 `p` 快捷键。RPC 与 HTTP 的 `permission_request` 记录改用 `prompt.options`，并带上 `proposal`，客户端能看到将要写入的规则。

## 3 文件地图

| 文件 | 改动 |
|---|---|
| `permissions/model.py` | 新增：领域类型、工具分组、内置规则、`PermissionContext`、`RuleProposal`、`ScopedRule`、`RuleSet` |
| `permissions/matching.py` | 新增：工具、路径、主机匹配；shell 分段、包装器剥离、绝对路径变体、真实路径、指纹 |
| `permissions/policy.py` | 新增：模式级放行与兜底动作 |
| `permissions/evaluate.py` | 新增：维度内具体度、维度间严重程度、纯判定 |
| `permissions/store.py` | 新增：运行时规则文件读写、项目信任记录 |
| `permissions/command.py` | 新增：`/permission` 解析与执行 |
| `permissions/engine.py` | 改为运行时协调：规则集合、批准、`project` 作用域、会话记忆 |
| `permissions/__init__.py` | 导出新类型与命令接口 |
| `config.py` | 读取全局与项目运行时规则、信任过滤、`trust_project` 参数、规则来源 |
| `assembly.py` | 主会话创建 `PermissionStore` 并传给引擎；子代理不传 |
| `cli.py` | `--trust-project` 参数、写入信任记录、传给 `load_config` |
| `modes/repl.py` | `/permission` 分发、四档批准提示 |
| `modes/repl_commands.py` | `permission` 规范与 `permissions` 别名 |
| `modes/tui.py` | `/permission` 命令、审批浮层第四档、`p` 快捷键 |
| `modes/tui_model.py` | 命令名与补全项 |
| `modes/rpc.py` | `permission_request` 使用 `prompt.options` 与 `proposal` |
| `server/hub.py` | 同上 |
| `README.md`、`docs/user_docs/usage.md` | 命令与模式说明 |
| `docs/user_docs/permissions.md` | 新增：完整用户文档 |
| `fixtures/scripts/s51_permission_echo.json` | 新增：CLI 集成测试脚本 |

测试：

| 文件 | 覆盖 |
|---|---|
| `tests/permissions/test_rules.py` | 复合命令、绝对路径、动态命令、模式只放宽兜底、跨维度严重程度、符号链接、指纹 |
| `tests/permissions/test_permission_store.py` | 规则文件往返、冲突替换、删除、未信任过滤、信任指纹、非法文件 |
| `tests/permissions/test_command.py` | 解析、非法输入、会话规则、模式切换、展示、重置、项目写入、信任 |
| `tests/permissions/test_engine.py` | 新增 `project` 批准与未信任不提供持久化 |
| `tests/permissions/test_domains.py`、`test_engine.py` | 既有契约，随维度模型复核 |
| `tests/test_config_permission.py` | 新增未信任项目只取 deny |
| `tests/cli/test_permissions.py` | 新增模式切换集成、运行时规则集成、项目信任集成 |
| `tests/repl/test_commands.py`、`test_extended_commands.py`、`modes/test_tui_prompt.py` | 命令名、别名、输出与审批选项同步 |

## 4 设计取舍与 Agent 知识

### 4.1 维度分层比全局具体度更接近意图

用户的规则写在不同的表里，表达的是不同问题：`tools` 说「这个工具能不能用」，`bash` 说「这条命令能不能执行」，`paths` 说「这个文件能不能访问」。把它们放进同一个具体度排序，等于默认「更具体的允许可以推翻另一类拒绝」。维度分层承认这些是独立的约束，任一约束拒绝就拒绝。

这条语义也解释了为什么工具级 deny 必须压过命令级 allow：用户写 `tools: bash = deny` 是在关掉整个工具，命令级的 allow 只是在描述某条命令。前者是更强的意图。

### 4.2 复合命令必须逐段判定

`fnmatch` 的 `*` 会跨过 `&&`。这是匹配语义的必然结果。任何用整串通配做命令权限的系统都会遇到同一条绕过。分段之后，判定单位从「一条字符串」变成「一次执行」，与用户看到的命令结构一致。

分段只处理常见的命令结构，挡不住变量拼接、编码后的命令与脚本内部行为。这句话要写进用户文档，避免把权限规则当成沙箱。

### 4.3 模式放宽兜底，规则表达意图

`full` 的产品含义是「不要因为默认策略打断我」，用户显式写 `ask` 的含义是「这件事要问我」。两者冲突时，显式规则更接近用户此刻的意图。把 `full` 从「任何 ask 都放行」改成「只放行兜底 ask」，保住了规则的约束力。

`accept-edits` 同理：它放宽的是文件修改的默认询问，用户对某个路径写了 `ask`，仍然应该询问。

### 4.4 持久化批准要窄

批准提示保存完整命令，不保存前缀。前缀规则用起来方便，代价是一次批准放行一整类命令。Codex 与 Claude Code 都在提示里显示将要保存的前缀，并限制危险命令的建议。本项目的做法更窄：默认保存精确规则，需要宽规则时由用户显式用 `/permission allow` 写。

### 4.5 项目信任只覆盖手写配置

信任指纹覆盖 `config.toml`，不覆盖 `permissions.local.toml`。前者是仓库可能携带的配置，后者是用户在本机通过命令写入的规则。把后者纳入指纹会让每次 `/permission allow --project` 都让项目退回未信任，用户无法正常使用。

安全属性仍然成立：未信任时 `permissions.local.toml` 只取 deny 规则，仓库无法靠它放宽权限。

### 4.6 拒绝要变成模型能读懂的数据

权限拒绝继续走 `BeforeToolCallResult(block=True)`，`reason` 写明命中的规则与调整建议。模型下一回合收到的是一条 `is_error=True` 的工具结果，能据此改用只读工具或说明原因。权限拒绝与工具执行异常在类型上分开：前者是 `PermissionDecision.action == "deny"`，后者是 `tool.execute` 抛出的异常。

## 5 验证

### 5.1 针对性测试

```bash
TMPDIR="$(mktemp -d /Users/roy/Workspace/ppi-tmp/s51-target-XXXXXX)" uv run pytest -q \
  packages/braid-coding-agent/tests/permissions \
  tests/cli/test_permissions.py \
  packages/braid-coding-agent/tests/test_config_permission.py \
  packages/braid-coding-agent/tests/repl/test_commands.py \
  packages/braid-coding-agent/tests/repl/test_extended_commands.py \
  packages/braid-coding-agent/tests/modes/test_tui_prompt.py
# 220 passed in 20.67s
```

新增的关键用例：

- `test_compound_command_denies_when_any_segment_denies`：`git status && rm -rf build` 拒绝。
- `test_absolute_program_matches_deny_by_basename`：`/bin/rm -rf build` 拒绝。
- `test_allow_does_not_fall_back_to_basename`：`/tmp/evil/git status` 不被 `git status*` 放行。
- `test_tool_deny_cannot_be_overridden_by_a_specific_bash_allow`：工具级 deny 压过命令级 allow。
- `test_symlink_target_is_checked_against_path_rules`：工作区链接指向外部文件时按真实路径拒绝。
- `test_project_approval_writes_an_exact_rule`：`project` 批准写入精确命令规则。
- `test_untrusted_project_does_not_offer_persistence`：未信任项目不提供 `project` 选项，强制选择按拒绝处理。

### 5.2 全量

```bash
TMPDIR="$(mktemp -d /Users/roy/Workspace/ppi-tmp/s51-verify-XXXXXX)" make verify
# uv run ruff check .            → All checks passed!
# uv run ruff format --check .   → 496 files already formatted
# uv run pyright                 → 0 errors, 0 warnings, 0 informations
# uv run pytest -q               → 2556 passed, 4 skipped, 68 deselected in 328.79s
```

4 个跳过是沙箱后端探测失败，与本次改动无关；68 个 deselected 是默认排除的 network 标记。

### 5.3 CLI 集成

`tests/cli/test_permissions.py` 新增三个端到端用例：

- `test_permission_mode_command_switches_before_the_next_turn`：REPL 里先 `/permission mode read-only`，下一回合的 `write` 与 `bash` 被模式拒绝，`out.txt` 不存在，canary 目录仍然存在。
- `test_permission_allow_command_applies_to_the_next_turn`：在 `accept-edits` 下先 `/permission allow bash "echo S51-PERMISSION-OK"`，下一回合的同名命令直接执行，工具结果里有输出。
- `test_trust_project_enables_project_permission_rules`：同一份项目配置，不带 `--trust-project` 时 allow 规则不生效、命令被拒绝；带 `--trust-project` 时规则生效、命令执行。

## 6 行为变化与已知限制

### 6.1 行为变化

- **`full` 不再放宽显式 ask。** 用户写了 `[permission.bash] "*" = "ask"`，`full` 下仍然询问。默认模式仍是 `full`，但只有兜底 ask 被放宽。
- **`accept-edits` 不再放宽显式 ask。** 写工具上的 `ask` 规则仍然询问。
- **项目配置默认未信任。** 已有项目 `.braid/config.toml` 里的 allow / ask 规则与 `mode` 在升级后默认不生效，需要 `--trust-project` 或 `/permission trust`。
- **内置 `bash "*" = ask` 移到判定层。** `BUILTIN_BASH_RULES` 少一条，`rule_count` 的内置数量从 25 变成 24；`bash` 兜底仍按 `default` 生成。
- **复合命令不再整串匹配。** `git status* = allow` 不再放行 `git status && ...`。

### 6.2 已知限制

- 不做外部文件热更新。运行中编辑 `permissions.toml` 需要重启；通过 `/permission` 添加的规则立即生效。
- `bash` 命令里的路径不进入 `[permission.paths]`。`cat .env` 不受 `**/.env = deny` 约束。
- 规则挡不住刻意构造的变体：`git -C . push`、`sh -c`、编码后的命令、脚本内部行为。
- `verify` 与 `format` 执行配置里的命令模板，`[permission.bash]` 对它们不生效。
- 扩展命令与 MCP 服务器启动不经过权限引擎。
- RPC 与 HTTP 仍只处理批准响应，没有 `/permission` 的命令端点；模式切换通过启动参数 `--permission-mode` 控制。新增 HTTP 路由会改变 OpenAPI 契约与路由数量，留给下一批。
- 子代理没有批准通道与规则存储，`ask` 一律按拒绝处理，不能写入项目规则。
