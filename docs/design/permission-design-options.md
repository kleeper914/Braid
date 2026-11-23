# 权限系统设计方案

设计时间：2026-11-21。依据：`docs/research/permission-competitor-research.md` 与 `docs/research/permission-current-architecture.md`。

## 1 设计目标与约束

目标：

1. 新增 `/permission` 指令，覆盖查看状态、切换模式、管理 allow / ask / deny 规则、重置、项目信任。
2. 把权限规则的来源、持久化与信任状态补齐，堵住项目配置静默放宽、复合命令绕过、符号链接绕过。
3. 保持现有工具执行链路与批准通道，不重写 Agent 循环。
4. 权限拒绝继续以模型可读的工具结果返回，与工具执行异常区分。
5. 所有判定保持可测试的纯函数语义。

约束：

- 现有 `PermissionEngine`、`evaluate_rules`、`build_request`、`ApprovalHandler`、`BeforeToolCallResult` 的形状已经稳定，四个通道与 2400 多个测试依赖它们。
- 配置在启动时读一次，运行中不重读文件；运行时的规则变更只通过命令发生。
- 不引入第三方依赖；命令解析用标准库 `shlex`。
- 不改变 `[permission]` 现有字段的含义，新增字段与文件作为扩展。

## 2 权限模型（三个方案共同）

三个方案采用同一套语义，差异在于这些语义放在哪些模块、由谁持有。

### 2.1 Permission Mode

保留四种模式，含义做一处收紧：

| 模式 | 模式级结论 | 模式默认动作 |
|---|---|---|
| `read-only` | 只放行 `READ_ONLY_TOOLS` 与 `NETWORK_TOOLS`，其余直接拒绝 | 只读工具兜底 `allow`；网络工具按 `default` 与域名规则；其余不进入规则判定 |
| `plan` | 在 `read-only` 基础上放行 `PLAN_TOOLS` 与 `plan.md` / `PLAN.md` 的写入 | 同 `read-only` |
| `accept-edits` | 不做模式级拒绝 | 写工具的兜底 `ask` 改成 `allow`；显式 `ask` 规则仍然询问 |
| `full` | 不做模式级拒绝 | 兜底 `ask` 改成 `allow`；显式 `ask` 规则仍然询问 |

收紧的地方是「模式只能放宽默认动作，不能改写显式规则」。当前实现里 `full` 会把任何 `ask` 改成 `allow`，`accept-edits` 会把写工具的任何非 deny 结论改成 `allow`，用户写下的 ask 规则因此失效。新语义把「没有规则命中时的兜底」与「用户明确要求询问」分开：

- 兜底由 `default` 与模式共同决定。
- 显式 ask 规则命中时，模式不能把它改成 allow。
- 显式 deny 规则命中时，任何模式都不能放行（`read-only` / `plan` 的模式级拒绝同样不能被规则放行）。

`full` 仍然是默认模式，行为变化只在「用户显式写了 ask 规则」这一种情况。

### 2.2 Permission Rule

一条规则由五个字段组成：

| 字段 | 取值 | 说明 |
|---|---|---|
| `table` | `tools` / `bash` / `paths` / `domains` | 规则作用的维度 |
| `pattern` | 字符串 | 工具名通配、命令模式、路径 glob、主机 glob |
| `effect` | `allow` / `ask` / `deny` | 规则效果 |
| `scope` | `builtin` / `global` / `project` / `session` | 规则来源层级，用于展示、信任过滤与持久化 |
| `source` | 文件路径或固定标签 | 具体来源，例如 `~/.braid/config.toml`、`builtin`、`/permission` |

规则的标识是 `(table, pattern, scope)`。同一个文件里同一模式只有一条规则，效果可以被替换；跨来源可以存在同模式不同效果，判定时按严重程度取最严。`/permission allow` 遇到同来源同模式的 deny 规则时要求 `--force`，替换该规则的效果。

规则表的含义：

| 表 | 匹配对象 | 匹配函数 |
|---|---|---|
| `tools` | 工具名，支持 `fnmatch` 通配 | `fnmatchcase` |
| `bash` | 命令段，按段匹配，整条命令不再直接匹配 | `fnmatchcase` + 分段 |
| `paths` | 词法路径与真实路径，支持相对与绝对写法 | `fnmatchcase` + `**/` 零层展开 |
| `domains` | 网络工具的目标主机 | `host_matches` |

MCP 工具名是 `mcp__<server>__<tool>`，`tools` 规则要写完整模式，例如 `mcp__filesystem__*`。没有单独的「按服务器批量授权」语法；需要时用通配模式表达。

### 2.3 Rule Effect

沿用 `PermissionAction` 的三个值。`deny` 是拒绝，`ask` 是请求批准，`allow` 是直接放行。效果不参与「是否允许某类工具」的模式判断，模式判断在前。

### 2.4 Rule Scope

`scope` 是来源标记，不直接决定胜负。它有三个用途：

1. `/permission show` 按来源分组展示。
2. 项目未信任时，只保留 `project` 来源的 `deny` 规则。
3. 运行时命令决定写哪个文件：`session` 只改内存，`project` 写 `.braid/permissions.local.toml`，`global` 写 `~/.braid/permissions.toml`。

胜负仍由「具体程度 + 严重程度」决定，与来源无关。这样保留现有 `.env.example` 与 `rm -rf build` 两种例外，不需要引入 `!` 否定语法。

### 2.5 Permission Decision

沿用 `PermissionDecision`，补三个字段：

| 字段 | 类型 | 用途 |
|---|---|---|
| `action` | `PermissionAction` | 最终结论 |
| `reason` | `str` | 回到模型的说明 |
| `rule` | `str` | 命中的规则标签，例如 `bash:git status*` |
| `scope` | `ApprovalScope \| None` | 批准作用域 |
| `origin` | `RuleScope \| None` | 规则来源层级 |
| `matched` | `tuple[RuleRef, ...]` | 所有命中的规则，按具体程度排序 |
| `tool_name` / `tool_call_id` / `fingerprint` | 现有字段 | 审计与批准记忆 |

`RuleRef` 是 `(table, pattern, effect, scope, source)` 的只读记录。`reason` 只写一条主规则，`matched` 供 `/permission show` 与审计使用。

### 2.6 Permission Context

一次判定需要的全部输入：

| 字段 | 说明 |
|---|---|
| `request` | 工具名、参数、路径、命令段、主机、`external`、`fingerprint` |
| `mode` | 当前模式 |
| `workspace` | 工作目录 |
| `project_trusted` | 项目配置是否已被信任 |
| `session_id` | 会话标识，用于审计 |
| `agent_depth` | 子代理深度，0 为主会话 |
| `now_ms` | 判定时间，用于审计与批准有效期 |

`PermissionContext` 是不可变数据类，判定函数只读它。

### 2.7 判定流程

```mermaid
flowchart TD
    A[ToolCall 参数已校验] --> B{模式级硬限制}
    B -->|read-only 或 plan 拒绝| C[deny]
    B -->|放行| D[按维度收集命中]
    D --> D1[工具维度]
    D --> D2[命令维度: 逐段命中]
    D --> D3[路径维度: 词法路径与真实路径]
    D --> D4[域名维度]
    D --> D5[external_directory ask]
    D1 --> E1[维度内: 取具体度最高, 组内 deny 优先]
    D3 --> E1
    D4 --> E1
    D2 --> E2[命令维度: 每段胜出项再按严重程度合并]
    E1 --> F[维度之间: deny > ask > allow]
    E2 --> F
    D5 --> F
    F --> G{有显式维度命中吗}
    G -->|没有| H[default 兜底]
    H --> I{结论}
    G -->|有| I
    I -->|deny| C
    I -->|ask| J{命中的是兜底吗}
    I -->|allow| K[allow]
    J -->|是, 且模式允许放宽| K
    J -->|否, 显式 ask| L[进入批准通道]
    L -->|once 或 session 或 project| K
    L -->|deny 或超时或通道缺失| C
```

### 2.8 规则冲突

| 场景 | 处理 |
|---|---|
| 同一维度内，具体度相同，deny 与 allow | deny 胜 |
| 同一维度内，具体度相同，ask 与 allow | ask 胜 |
| 同一维度内，更具体的 allow 与更宽泛的 deny | 更具体的 allow 胜；`/permission allow` 在可能覆盖 deny 时给出警告 |
| 跨维度，一组 deny 与另一组 allow | deny 胜；具体度只在同一维度内起作用 |
| 跨维度，一组 ask 与另一组 allow | ask 胜 |
| 跨来源同模式冲突 | deny > ask > allow；命令报告是哪一层挡住了新规则 |
| 同一来源同模式冲突 | 后写入的效果替换旧效果；旧效果是 deny、新效果是 allow 时要求 `--force` |
| 项目规则与全局规则冲突 | 按维度内具体度与维度间严重程度裁决；项目未信任时只保留 project 的 deny 规则 |
| 会话批准与 deny 规则 | 会话批准只能跳过 ask，不能跳过 deny |
| 模式级拒绝与任何 allow | 模式级拒绝胜 |

### 2.9 Shell 命令分析

`bash` 的命令按段判定：

1. 用 `shlex` 的 `punctuation_chars` 按 `;`、`&&`、`||`、`|`、换行、子 shell 括号切分。
2. 每段去掉前置环境变量赋值与包装器（`env`、`timeout`、`nice`、`nohup`、`command`、`builtin`、`time`），再取第一个词作为程序名。
3. 绝对路径的程序名同时用原样与 basename 匹配 **deny** 规则；allow 规则只匹配原样，避免 `/tmp/evil/git` 借用 `git` 的 allow 规则。
4. 出现 `$(...)`、反引号、heredoc、`eval`、`exec`、`source`、`.`、`bash -c`、`sh -c`、`zsh -c`、管道到解释器时，标记为动态命令。动态命令不自动 allow，除非命中显式 deny（直接拒绝）或用户批准。
5. 逐段判定后合并：任一段 deny 则整条 deny；任一段 ask 或动态则整条 ask；全部 allow 才 allow。
6. 分段失败（引号不匹配、无法识别的语法）按 ask 处理。

这套分析只能改进提示层，安全边界仍然是 `[sandbox]`。`/permission show` 与用户文档都要写明这一点。

`verify` 与 `format` 执行的是配置里的命令模板，模型只给文件名或空的参数。它们的命令不进入命令分段，按工具规则与路径规则判定；配置里的模板由用户自己审查。这条边界要写进用户文档：能编辑 `.braid/config.toml` 的人可以定义 `verify` 跑什么。

### 2.10 路径分析

`paths` 规则同时匹配两个路径：

- 词法路径：`resolve_to_cwd` 的结果，保持现有工具行为。
- 真实路径：`os.path.realpath` 的结果，用于识别符号链接指向。

任一形式命中 deny 就拒绝；`external` 判断也用真实路径，工作区内的链接指向工作区外时按外部路径询问。工具本身仍然使用词法路径，不改变 `path_utils.py` 的取舍。

### 2.11 批准作用域

| 作用域 | 有效期 | 存储 | 说明 |
|---|---|---|---|
| `once` | 本次调用 | 无 | 现有行为 |
| `session` | 本会话 | 引擎内存的指纹集合 | 现有行为 |
| `project` | 跨会话 | `.braid/permissions.local.toml` | 新增；写入一条 allow 规则 |
| `deny` | 本次调用 | 无 | 现有行为 |

`project` 选项只在两个条件同时成立时出现：引擎持有规则存储；项目已信任。`PermissionPrompt` 增加 `proposal: RuleProposal | None`，`options` 按是否可持久化动态给出。批准提示必须显示将要写入的规则，例如：

```text
允许？[y=一次 / s=本会话 / p=写入项目规则 bash "git status --short" = allow / n=拒绝]
```

持久化规则的生成规则：

| 表 | 生成的模式 | 理由 |
|---|---|---|
| `bash` | 完整命令原文 | 前缀会让 `rm -rf build` 变成 `rm -rf *`；窄规则更安全 |
| `paths` | 工作区内用相对路径，工作区外用绝对路径；精确文件，不生成目录 glob | 避免一次批准放行整个目录 |
| `domains` | 精确主机 | 与其他工具的指纹粒度一致 |
| `tools` | 工具名 | 只覆盖该工具 |

`websearch` 没有主机，持久化会覆盖该工具的全部搜索；提示里要写明这一点。

### 2.12 项目配置信任

新增 `~/.braid/permission_trust.json`：

```json
{
  "projects": {
    "/Users/roy/Workspace/ppi": {
      "fingerprint": "sha256:...",
      "trusted_at": "2026-11-21T21:00:00+08:00"
    }
  }
}
```

指纹覆盖 `.braid/config.toml` 的字节内容；`permissions.local.toml` 始终受信任门约束，未信任时只取 deny 规则。用户通过 `/permission` 写入运行时规则不会让项目退回未信任。形状与 `mcp/trust.py` 一致。

未信任项目的处理：

- `project` 来源的 `deny` 规则照常加载。
- `project` 来源的 `allow` 与 `ask` 规则不加载。
- 项目配置里的 `mode`、`default`、`approval_timeout_seconds` 不生效。
- 启动时在 stderr 写一行说明；`/permission` 显示「项目配置：未信任（只采用 deny 规则）」。
- 信任入口：启动参数 `--trust-project`，或 REPL 的 `/permission trust`。撤销用 `/permission trust --revoke`。

信任是一个放宽动作。`/permission trust` 执行前打印风险说明：项目配置此后可以添加 allow 规则、切换模式、调整批准超时；指纹变化后需要重新确认。这段说明与 `mcp/trust.py` 的 `risk_notice` 同一形状。

非交互模式默认未信任。这条默认保证克隆一个仓库不会自动放宽权限。

未信任项目只接受 `deny` 规则的写入。`/permission allow --project`、`/permission ask --project` 与 `/permission mode --project` 在未信任项目上拒绝执行，提示先运行 `/permission trust` 或加 `--force`。`deny` 是收紧动作，可以直接写入。

### 2.13 命令设计

命令名 `/permission`，`/permissions` 作为别名保留，现有 `/permissions reset` 继续可用。

| 命令 | 作用 |
|---|---|
| `/permission` | 状态概览：模式、默认动作、规则数按来源分组、项目信任状态、本会话批准数、最近 8 条判定 |
| `/permission show [tools\|bash\|paths\|domains\|all]` | 按来源列出规则与来源路径；默认 `all` |
| `/permission mode` | 列出四种模式与当前模式、模式来源 |
| `/permission mode <名称>` | 切换模式，只影响本会话 |
| `/permission mode <名称> --project` | 切换并写入 `.braid/permissions.local.toml` |
| `/permission mode <名称> --global` | 切换并写入 `~/.braid/permissions.toml` |
| `/permission allow <表> <模式> [--project\|--global] [--force]` | 添加 allow 规则；覆盖同来源 deny 或写入未信任项目时需要 `--force` |
| `/permission ask <表> <模式> [--project\|--global] [--force]` | 添加 ask 规则；写入未信任项目时需要 `--force` |
| `/permission deny <表> <模式> [--project\|--global]` | 添加 deny 规则；收紧动作，不需要 `--force` |
| `/permission remove <表> <模式> [--project\|--global]` | 删除规则；内置规则不能删 |
| `/permission reset [session\|project\|global] [--yes]` | 清空批准与规则；默认 `session` |
| `/permission trust [--revoke]` | 信任或撤销信任当前项目 |

参数解析用 `shlex.split`，模式可以带空格：

```text
/permission allow bash "git status*"
/permission deny paths "secrets/**"
/permission allow domains "*.example.com"
```

输出示例：

```text
> /permission
权限模式 full · 默认动作 ask · 规则 28 条（内置 24 / 全局 2 / 项目 1 / 会话 1）
项目配置：未信任（只采用 deny 规则）
本会话已批准 3 类操作 · 批准等待上限 60 秒
最近判定：
  10:31:02  bash  deny   bash:rm -rf *       rm -rf build
  10:30:55  read  allow  builtin:paths       src/main.py
```

```text
> /permission mode plan
权限模式已切换：full → plan（仅本次会话；加 --project 写入 .braid/permissions.local.toml）
```

```text
> /permission allow bash "make test*"
已添加会话规则：bash "make test*" = allow
提示：该规则比全局配置里的 1 条 deny 规则更具体，会覆盖后者。用 /permission show bash 查看。
```

```text
> /permission allow paths "secrets/**"
拒绝添加：同来源已有 paths "secrets/**" = deny（来源 项目配置）。
确认要替换请加 --force。
```

非法输入：

| 输入 | 输出 |
|---|---|
| `/permission bogus` | `未知子命令 bogus；可用：show、mode、allow、ask、deny、remove、reset、trust` |
| `/permission allow` | `用法：/permission allow <tools\|bash\|paths\|domains> <模式>` |
| `/permission allow foo x` | `未知规则表 foo；可用：tools、bash、paths、domains` |
| `/permission mode turbo` | `未知模式 turbo；可用：read-only、plan、accept-edits、full` |
| `/permission allow bash "unclosed` | `参数引号不匹配` |
| `/permission remove bash "rm -rf *"` | `不能删除内置规则 bash "rm -rf *"；可以添加一条更具体的 allow 覆盖它` |
| `/permission reset project` | `将删除 .braid/permissions.local.toml（3 条规则）。确认请加 --yes` |

不提供交互式菜单。理由有三条：命令要能被脚本与测试直接驱动；REPL 的命令处理是同步的，菜单要引入额外的输入循环；批准提示已经是唯一的交互面，权限管理用显式参数更快。

命令不进入模型上下文。`/permission` 只改会话状态与规则文件，不调用 `session.prompt`；这条与现有 slash 命令的契约一致。

通道范围：`/permission` 是行式 REPL 与全屏 TUI 的命令；RPC 与 HTTP 用各自的命令或端点；print 与 JSON 模式没有命令循环，只能在启动时用 `--permission-mode` 指定模式。

### 2.14 配置设计

现有 `[permission]` 保留。新增两个运行时规则文件：

```toml
# ~/.braid/permissions.toml 或 <cwd>/.braid/permissions.local.toml
version = 1
mode = "full"          # 可选，只允许这两个文件写

[[rules]]
effect = "allow"
table = "bash"
pattern = "git status*"
created_at = "2026-11-21T21:00:00+08:00"
```

用数组表：读取用标准库 `tomllib`，写入整份重写。这两个文件由工具生成，不承诺保留注释；用户手写的 `config.toml` 永远不被重写。

同一文件里同一 `(table, pattern)` 出现两次时，加载失败并指出行号。效果替换由写入方负责，加载方只做校验。

加载顺序与作用域：

| 顺序 | 文件 | 作用域 | 备注 |
|---|---|---|---|
| 1 | 内置规则 | `builtin` | 代码常量 |
| 2 | `~/.braid/config.toml` 的 `[permission.*]` | `global` | 现有字段 |
| 3 | `~/.braid/permissions.toml` | `global` | 运行时写入 |
| 4 | `<cwd>/.braid/config.toml` 的 `[permission.*]` | `project` | 现有字段；未信任时只取 deny |
| 5 | `<cwd>/.braid/permissions.local.toml` | `project` | 运行时写入；未信任时只取 deny |
| 6 | `/permission` 添加的规则 | `session` | 只在内存 |

模式优先级：全局配置 → 项目配置 → 项目本地文件 → `--permission-mode` → 运行时 `/permission mode`。规则优先级不分层，全部参与「具体度 + 严重程度」裁决。

热更新：运行时命令立即生效；外部编辑文件后需要重启。不做文件监听，原因是规则变化会影响已有会话批准的有效性，需要一套失效策略，超出本次范围。

## 3 方案 A：在现有引擎上扩展

### 3.1 A 架构设计

核心模块：

```mermaid
flowchart LR
    CFG[config.py] -->|PermissionSettings + ScopedRule 列表| ENG[permissions/engine.py]
    ENG -->|RuleBook 判定| HOOK[AgentSession.before]
    CMD[permissions/command.py] -->|add/remove/set_mode| ENG
    CMD -->|写规则| STORE[config.py 的规则写入函数]
    REPL[modes/repl.py] --> CMD
    TUI[modes/tui.py] --> CMD
    ENG --> APPROVAL[ApprovalHandler]
    ENG --> OBS[observability]
```

新增内容集中在 `engine.py`：

- `RuleScope`、`RuleOrigin`、`RuleRef`、`ScopedRule` 数据类。
- `RuleBook`：持有全部规则，提供 `hits(request)` 与 `add/remove`。
- `_split_shell_segments`、`_dynamic_command`、`_program_name` 三个私有函数。
- `_real_paths(request)`：把请求里的路径补上真实路径。
- `PermissionEngine.add_rule`、`remove_rule`、`rules`、`reset`、`trust` 相关方法。
- `PermissionSettings` 增加 `rules: tuple[ScopedRule, ...]`，原来四张表在 `config.py` 组装时折成 `ScopedRule`，保留字段以兼容测试。`RuleBook` 只读 `rules`；四张表是派生视图，由 `config.py` 从 `rules` 生成，判定不再读它们。

新增文件只有 `permissions/command.py`：解析 `/permission` 参数并调用引擎方法，返回 `PermissionCommandResult`。REPL 与 TUI 共用它。

接口：

```python
@dataclass(frozen=True, slots=True)
class ScopedRule:
    table: RuleTable
    pattern: str
    effect: PermissionAction
    scope: RuleScope
    source: str

@dataclass(frozen=True, slots=True)
class PermissionCommandResult:
    lines: tuple[tuple[str, str], ...]   # (role, text)
    changed: bool
```

判定流程：`PermissionEngine.authorize` → `build_request`（补真实路径与命令段）→ `RuleBook.hits` → 现有 `evaluate_rules` 的具体度与严重程度逻辑 → 模式默认动作 → 批准。

集成方式：`assembly.py` 在构造引擎时传入 `RuleBook` 与可选的 `RuleStore`；`AgentSession` 的钩子不变。`config.py` 的 `_merge_permission` 在合并时给每条规则打上来源。

### 3.2 B 权限模型

| 概念 | 方案 A 的实现 |
|---|---|
| Permission Mode | 保留 `PermissionMode` 与 `_mode_allows_tool`；`authorize` 里把「显式 ask」与「兜底 ask」分开：`evaluate_rules` 返回 `origin == "default"` 时才允许模式放宽 |
| Permission Rule | `ScopedRule`，由 `config.py` 从四张表与两个运行时文件折成 |
| Rule Effect | 沿用 `PermissionAction` |
| Rule Scope | `RuleScope` 枚举；`RuleBook` 保留每条规则的来源 |
| Permission Decision | 增加 `origin` 与 `matched`；`PermissionDecision` 仍由 `_decision` 构造 |
| Permission Context | 新增 `PermissionContext`，由 `authorize` 组装；`RuleBook.hits` 只读它 |

模型概念都独立存在，实现集中在一个模块。代价是 `engine.py` 同时承担规则存储、匹配、判定、批准与会话状态。

### 3.3 C 命令设计

采用第 2.13 节的语法。`command.py` 的解析函数是纯函数，执行函数接受 `PermissionEngine` 与可选的 `RuleStore`：

```python
def parse_permission_command(args: str) -> PermissionCommand: ...
def execute_permission_command(
    command: PermissionCommand,
    engine: PermissionEngine,
    store: RuleStore | None,
) -> PermissionCommandResult: ...
```

REPL 的 `_cmd_permissions` 改为调用执行函数；TUI 的 `_handle_command` 增加 `permissions` 分支，把 `lines` 逐条写进记录。补全项加一条 `permissions`。

### 3.4 D 配置设计

采用第 2.14 节的文件与顺序。解析逻辑放在 `config.py` 的 `_merge_permission` 与新增的 `_read_permission_rules`；写入逻辑放在 `config.py` 的 `append_permission_rule`、`remove_permission_rule`、`write_permission_mode`。

`RuleStore` 是一个薄封装，持有 `agent_dir` 与 `cwd`，调用这些函数。信任记录复用 `mcp/trust.py` 的写法，新增 `permission_trust.json`。

未信任项目的过滤发生在 `load_config` 之后、`SessionAssembler.build` 之前：`config.py` 读项目文件时先查信任表，只保留 deny 规则。

### 3.5 E 安全性

- 默认动作仍是 `ask`；`full` 不再放宽显式 ask。
- deny 在同一具体度组内优先；更具体的 allow 可以覆盖更宽泛的 deny，与现有一致。
- 复合命令逐段判定，任一段 deny 则整条 deny。
- 绝对路径的程序名用 basename 匹配 deny。
- 路径规则匹配真实路径，堵住符号链接。
- 项目未信任时只加载 deny 规则。
- 批准状态写入放进 `_approval_lock` 内。
- 子代理继续用 `clamp_permission_mode`，并且 `RuleBook` 只读，子代理不能添加规则。
- 扩展命令与 MCP 启动不在覆盖范围，文档写明。

覆盖的入口：模型发起的工具调用（内建工具、由扩展运行时装载的 MCP 工具、扩展工具）与 `/permission` 命令。技能加载的预检复用同一套判定；子代理有自己的引擎，`task` 调用经过父引擎，子代理执行工具时经过子引擎，两侧都读同一份规则。批准有效期按第 2.11 节：`once` 只对本次调用，`session` 到会话结束，`project` 写入规则文件。扩展命令与 MCP 服务器启动不经过权限引擎，这是明确的边界。

### 3.6 F 改造成本

| 项目 | 内容 |
|---|---|
| 新增模块 | `permissions/command.py` |
| 修改模块 | `permissions/engine.py`、`config.py`、`assembly.py`、`modes/repl.py`、`modes/tui.py`、`modes/tui_model.py`、`modes/repl_commands.py` |
| 删除或替换 | `_collect_hits` 的内部实现替换为 `RuleBook.hits`；`identity` 不变的公开函数保留 |
| 兼容性 | `PermissionSettings` 增加字段，现有构造调用要补默认值；`/permissions` 保留为别名 |
| 实施复杂度 | 低到中 |
| 后续扩展 | 新增规则表要同时改 `engine.py`、`config.py`、`command.py` 与两处 UI；扩展成本随规则种类线性上升 |

## 4 方案 B：规则层与策略层分离

### 4.1 A 架构设计

核心模块：

```mermaid
flowchart TD
    CFG[config.py] --> MODEL[permissions/model.py]
    CFG --> MATCH[permissions/matching.py]
    CFG --> POLICY[permissions/policy.py]
    MODEL --> EVAL[permissions/evaluate.py]
    MATCH --> EVAL
    POLICY --> EVAL
    EVAL --> ENG[permissions/engine.py]
    STORE[permissions/store.py] --> ENG
    CMD[permissions/command.py] --> ENG
    CMD --> STORE
    REPL[modes/repl.py] --> CMD
    TUI[modes/tui.py] --> CMD
    ENG --> HOOK[AgentSession.before]
    ENG --> APPROVAL[ApprovalHandler]
    ENG --> OBS[observability]
```

| 模块 | 职责 | 核心类型与函数 |
|---|---|---|
| `model.py` | 领域类型 | `RuleTable`、`RuleScope`、`RuleRef`、`ScopedRule`、`RuleSet`、`PermissionContext`、`PermissionRequest`、`PermissionDecision` |
| `matching.py` | 纯匹配函数 | `match_tool`、`match_path`、`match_domain`、`split_shell_segments`、`program_name`、`real_path_variants` |
| `policy.py` | 模式策略表 | `MODE_POLICY`、`mode_allows_tool`、`mode_default`、`can_relax_default` |
| `evaluate.py` | 纯判定 | `evaluate(ruleset, context) -> PermissionDecision`、`collect_hits`、`resolve_hits` |
| `store.py` | 规则文件与信任 | `RuleStore`、`load_rule_file`、`append_rule`、`remove_rule`、`write_mode`、`PermissionTrust` |
| `engine.py` | 运行时协调 | `PermissionEngine.authorize`、`add_rule`、`remove_rule`、`set_mode`、`reset`、`recent` |
| `command.py` | 命令解析与执行 | `parse_permission_command`、`execute_permission_command`、`PermissionCommandResult` |

依赖方向：`model ← matching ← evaluate ← engine ← command`；`store` 只依赖 `model`；`config.py` 依赖 `model` 与 `store` 的读取函数。`evaluate` 不依赖 `engine`，可以在测试里直接喂规则集合与上下文。

接口：

```python
def evaluate(ruleset: RuleSet, context: PermissionContext) -> PermissionDecision: ...

class PermissionEngine:
    async def authorize(self, tool_name, tool_call_id, args, signal=None) -> PermissionDecision: ...
    def add_rule(self, rule: ScopedRule) -> None: ...
    def remove_rule(self, rule: ScopedRule) -> None: ...
    def set_mode(self, mode: PermissionMode) -> PermissionMode: ...
    def reset(self, scope: RuleScope) -> int: ...
```

判定流程：

1. `engine.authorize` 用 `build_request` 构造请求，补真实路径与命令段。
2. `engine` 组装 `PermissionContext`，调用 `evaluate(ruleset, context)`。
3. `evaluate` 先查模式硬限制，再 `collect_hits`，再 `resolve_hits`。
4. `resolve_hits` 取最高具体度，组内取最严。
5. 若命中项是 `default`，按 `policy.mode_default` 放宽；若命中项是显式 `ask`，保持 `ask`。
6. `engine` 处理 `ask`：会话批准、取消、批准通道、超时、`project` 持久化。

集成方式：`assembly.py` 构造 `RuleSet` 与 `PermissionEngine`；`AgentSession` 的钩子签名不变；`config.py` 读取四层文件并编译 `RuleSet`；`store.py` 负责运行时写入与信任记录。

### 4.2 B 权限模型

| 概念 | 方案 B 的实现 |
|---|---|
| Permission Mode | `policy.py` 的 `MODE_POLICY` 表：每个模式有 `allowed_tools`、`hard_deny`、`default_override` 三栏；`mode_allows_tool` 与 `mode_default` 是纯函数 |
| Permission Rule | `model.ScopedRule`；`RuleSet` 是 `tuple[ScopedRule, ...]` 的只读包装，提供 `by_table` 与 `hits` |
| Rule Effect | `model.RuleEffect = Literal["allow", "ask", "deny"]`，与 `PermissionAction` 同义，导出时保留两个名字 |
| Rule Scope | `model.RuleScope`；`RuleSet` 保留来源，`store` 按 scope 选择写入文件 |
| Permission Decision | `model.PermissionDecision` 带 `origin` 与 `matched`；`evaluate` 是唯一构造点 |
| Permission Context | `model.PermissionContext`；`evaluate` 只读它，`engine` 负责组装 |

概念各自有独立类型，规则、匹配、模式策略、判定、运行时状态分开。新增一条规则表只需要在 `RuleTable`、`matching`、`policy`、`command` 四处加分支，`engine` 不动。

### 4.3 C 命令设计

采用第 2.13 节的语法。`command.py` 的结构：

```python
@dataclass(frozen=True, slots=True)
class PermissionCommand:
    verb: Literal["show", "mode", "allow", "ask", "deny", "remove", "reset", "trust"]
    table: RuleTable | None = None
    pattern: str | None = None
    mode: PermissionMode | None = None
    scope: RuleScope | None = None
    force: bool = False
    yes: bool = False

def parse_permission_command(args: str) -> PermissionCommand: ...
def execute_permission_command(
    command: PermissionCommand,
    engine: PermissionEngine,
    store: RuleStore | None,
) -> PermissionCommandResult: ...
```

`execute_permission_command` 只依赖 `engine` 与 `store`，不依赖 REPL 或 TUI。REPL 与 TUI 各自把 `lines` 渲染成自己的样式。TUI 增加 `permissions` 命令名与补全项。

### 4.4 D 配置设计

采用第 2.14 节的文件与顺序。

- `config.py` 负责读取与校验：`_read_permission_document` 返回 `tuple[ScopedRule, ...]` 与可选的 `mode`；`_merge_permission` 保留现有 `[permission]` 字段的解析。
- `store.py` 负责写入与信任：`RuleStore(agent_dir, cwd)`，方法 `append`、`remove`、`write_mode`、`trust`、`is_trusted`、`fingerprint`。
- `RuleStore.append` 使用文本级追加：读取现有文本，在末尾追加一个 `[[rules]]` 段；不解析再序列化，保留用户注释与顺序。
- `RuleStore.remove` 按 `(table, pattern, effect)` 定位并删除对应的 `[[rules]]` 段；找不到时报错，不做模糊匹配。
- 信任指纹覆盖 `.braid/config.toml`；`permissions.local.toml` 始终受信任门约束，未信任时只取 deny 规则；文件不存在时用空串参与计算。

未信任过滤在 `config.py` 组装 `RuleSet` 时执行：`project` 来源只保留 `deny`。

### 4.5 E 安全性

- 判定语义与第 2 节一致：模式只放宽默认动作，显式 ask 保留，deny 在组内优先。
- `matching.split_shell_segments` 对每段判定，动态命令不自动 allow。
- 绝对路径用 basename 匹配 deny；allow 只匹配原样。
- 路径规则匹配词法路径与真实路径，符号链接不能再绕过。
- 未信任项目只贡献 deny 规则。
- `engine` 的 `_approval_lock` 覆盖批准与会话状态写入；`RuleSet` 不可变，运行时替换整个对象，避免半更新。
- 子代理拿到只读 `RuleSet` 与 `cwd`，没有 `RuleStore`，不能持久化规则；`ask` 继续按拒绝处理。
- `evaluate` 是纯函数，可以用属性测试覆盖规则组合，不需要构造引擎与批准通道。

覆盖的入口：模型发起的工具调用、`/permission` 命令、技能加载预检。子代理通过自己的引擎判定，规则集合从父会话继承并且只读；`task` 调用本身经过父引擎。批准有效期按第 2.11 节。扩展命令与 MCP 服务器启动不经过权限引擎，这是明确的边界。

### 4.6 F 改造成本

| 项目 | 内容 |
|---|---|
| 新增模块 | `model.py`、`matching.py`、`policy.py`、`evaluate.py`、`store.py`、`command.py` |
| 修改模块 | `permissions/engine.py`、`permissions/__init__.py`、`config.py`、`assembly.py`、`session/agent_session.py`（技能预检改用同一判定）、`modes/repl.py`、`modes/tui.py`、`modes/tui_model.py`、`modes/repl_commands.py`、`modes/rpc.py`（模式命令）、`server/service.py`（模式端点） |
| 删除或替换 | `engine.py` 的 `_collect_hits`、`_specificity`、`_path_matches` 移到 `matching.py` 与 `evaluate.py`；`PermissionSettings` 的四张表保留为配置输入，编译后不再参与判定 |
| 兼容性 | `PermissionSettings` 的字段与 `evaluate_rules` 的公开签名保留一层适配；现有 59 个权限测试里，依赖模式放宽的用例针对的是兜底 ask，新语义下仍然通过；显式 ask 在 `full` 与 `accept-edits` 下的行为用新增用例覆盖 |
| 实施复杂度 | 中 |
| 后续扩展 | 新增规则表在 `RuleTable`、`matching`、`policy`、`command` 各加一处；新增判定维度（技能、子代理）在 `matching` 加函数；新增存储后端只替换 `store` |

## 5 方案 C：独立权限管理器与执行门

### 5.1 A 架构设计

核心模块：

```mermaid
flowchart TD
    ASM[assembly.py] --> MGR[permissions/manager.py PermissionManager]
    MGR --> POLICY[permissions/policy.py]
    MGR --> EVAL[permissions/evaluate.py]
    MGR --> BROKER[permissions/broker.py 批准代理]
    MGR --> STORE[permissions/store.py 规则与信任]
    MGR --> AUDIT[permissions/audit.py 判定出口]
    SESS[AgentSession] --> GATE[permissions/gate.py ExecutionGate]
    GATE --> MGR
    LOOP[braid_agent.loop] --> GATE
    SKILL[skills/loader.py] --> GATE
    SUB[subagents/runtime.py] --> GATE
    MCP[mcp/runtime.py] --> GATE
    EXT[extensions/runner.py] --> GATE
    REPL[modes/repl.py] --> CMDS[permissions/command.py]
    TUI[modes/tui.py] --> CMDS
    RPC[modes/rpc.py] --> CMDS
    HTTP[server/service.py] --> CMDS
    CMDS --> MGR
```

| 模块 | 职责 |
|---|---|
| `manager.py` | 进程级 `PermissionManager`：全局规则集合、项目信任表、每个会话的 `PermissionSession`、规则变更通知 |
| `gate.py` | `ExecutionGate`：`check_tool`、`check_skill`、`check_spawn`、`check_mcp_connect`、`check_extension_command` |
| `broker.py` | `ApprovalBroker`：按会话路由批准请求、挂起队列、超时、客户端离线拒绝 |
| `store.py` | 规则文件、信任记录、规则变更的原子写入 |
| `command.py` | 命令解析与执行，返回与通道无关的结果 |
| `audit.py` | 判定出口，向 `observability` 与审计文件写记录 |
| `model.py` / `matching.py` / `policy.py` / `evaluate.py` | 与方案 B 相同 |

`PermissionManager` 的关键接口：

```python
class PermissionManager:
    def session(self, session_id: str, *, cwd: str, mode: PermissionMode) -> PermissionSession: ...
    def add_rule(self, rule: ScopedRule) -> None: ...
    def set_mode(self, session_id: str, mode: PermissionMode) -> None: ...
    def rules(self, scope: RuleScope | None = None) -> tuple[ScopedRule, ...]: ...

class PermissionSession:
    async def check(self, request: PermissionRequest) -> PermissionDecision: ...
```

`ExecutionGate` 是所有执行入口的唯一通道。`AgentSession` 不再直接持有 `PermissionEngine`，持有一个 `PermissionSession`。`task` 工具在派生会话前调用 `check_spawn`，子会话通过 `manager.session` 拿到收紧后的模式与只读规则集合。MCP 连接前调用 `check_mcp_connect`，扩展命令执行前调用 `check_extension_command`。

判定流程：与方案 B 相同，区别在 `evaluate` 之上多一层 `gate`，所有入口先构造 `PermissionRequest` 再调用 `PermissionSession.check`。

集成方式：`assembly.py` 创建一个进程级 `PermissionManager`，`SessionAssembler.build` 为每个会话创建 `PermissionSession`；`server/hub.py` 与 `rpc.py` 通过 `manager` 处理模式切换与规则查询；`observability` 从 `audit.py` 取记录。

### 5.2 B 权限模型

| 概念 | 方案 C 的实现 |
|---|---|
| Permission Mode | `policy.py` 的表；模式是会话属性，`PermissionSession` 持有当前值；切换由 `manager.set_mode` 统一处理 |
| Permission Rule | `model.ScopedRule`；`manager` 持有全局 `RuleSet`，会话持有增量规则集合；`check` 时合并 |
| Rule Effect | 同方案 B |
| Rule Scope | 同方案 B；`manager` 额外维护 `trusted_projects` |
| Permission Decision | 同方案 B；`audit.py` 在返回前统一记录 |
| Permission Context | 增加 `entry` 字段，标明来自 `tool`、`skill`、`spawn`、`mcp`、`extension`，用于审计与不同入口的策略差异 |

模型与方案 B 相同，多一个「入口类型」维度。这个维度让 `check_skill` 可以要求「不发起交互」，`check_mcp_connect` 可以要求「只允许 deny 或 ask」，而不需要每个调用方自己记得。

### 5.3 C 命令设计

采用第 2.13 节的语法。命令由 `command.py` 解析后交给 `manager`，REPL、TUI、RPC、HTTP 共用同一套结果。RPC 增加 `permission_command` 请求，HTTP 增加 `POST /sessions/{id}/permissions/command`，请求体是原始参数字符串或结构化字段。

交互式菜单不在本次范围。管理器可以让多个客户端看到同一份状态，命令仍然是显式的。

### 5.4 D 配置设计

采用第 2.14 节的文件与顺序。差异：

- `manager` 在启动时加载全部规则，运行中只通过命令修改；`/permission reload` 可以重新读文件，并把会话批准清空，避免旧批准匹配新规则。
- 信任表由 `manager` 持有，`check_spawn` 与 `check_mcp_connect` 可以复用同一份信任状态。
- 多个会话共享全局规则，项目规则按 `cwd` 分组；`/permission show` 可以显示「本会话规则」与「进程规则」两部分。

### 5.5 E 安全性

- 覆盖范围最广：模型工具调用、技能加载、子代理派生、MCP 连接、扩展命令都经过 `ExecutionGate`。
- 默认动作仍是 `ask`；deny 在同一具体度组内优先；模式只放宽默认动作，显式 ask 保留。批准有效期按第 2.11 节：`once` 本次调用、`session` 本会话、`project` 持久化到规则文件。
- `PermissionSession` 的规则集合不可变，`manager` 替换整个对象；并发会话读到的是完整快照。
- `ApprovalBroker` 串行化同一会话的批准，跨会话并行；超时与离线统一拒绝。
- 未信任项目只加载 deny 规则；`check_mcp_connect` 复用信任表，MCP 启动也有门。
- 子代理通过 `check_spawn` 拿到收紧后的模式；子会话没有 `RuleStore`，不能持久化。
- 代价是入口多，任何一处忘记调用 `gate` 都会留下缺口；需要一组「入口清单」测试，逐个断言调用路径。

### 5.6 F 改造成本

| 项目 | 内容 |
|---|---|
| 新增模块 | `model.py`、`matching.py`、`policy.py`、`evaluate.py`、`store.py`、`command.py`、`manager.py`、`gate.py`、`broker.py`、`audit.py` |
| 修改模块 | `assembly.py`、`session/agent_session.py`、`subagents/runtime.py`、`mcp/runtime.py`、`extensions/runner.py`、`modes/repl.py`、`modes/tui.py`、`modes/tui_model.py`、`modes/repl_commands.py`、`modes/rpc.py`、`server/hub.py`、`server/service.py`、`observability/collector.py` |
| 删除或替换 | `PermissionEngine` 的运行时职责移到 `PermissionSession` 与 `ApprovalBroker`；`Channels` 的批准字段移到 `broker` |
| 兼容性 | `AgentSession.permission_engine` 属性保留为适配视图，返回 `PermissionSession` 的只读包装；RPC 与 HTTP 的事件形状要增加新记录；现有权限测试需要重写引擎构造部分 |
| 实施复杂度 | 高 |
| 后续扩展 | 新增入口只需实现 `check_*`；新增规则表只改 `matching` 与 `command`；多会话策略集中在一处 |

## 6 方案对比

| 维度 | 方案 A | 方案 B | 方案 C |
|---|---|---|---|
| 架构复杂度 | 低 | 中 | 高 |
| 对现有代码的侵入性 | 低：engine、config、repl、tui | 中：增加 assembly、技能预检、RPC/HTTP 模式命令 | 高：assembly、session、subagents、mcp、extensions、server |
| 代码复用程度 | 高：引擎全部保留 | 高：判定核心保留，拆成纯函数 | 中：引擎被管理器包装，部分职责迁移 |
| 安全性 | 中高：语义补齐，覆盖模型工具调用 | 高：语义补齐，技能预检同源，批准持久化 | 高：多覆盖扩展命令、MCP 连接、子代理派生 |
| 可扩展性 | 低：新增规则表要改多处 | 高：新增规则表集中在 matching 与 command | 高：集中策略，所有入口统一 |
| 可测试性 | 中：规则、批准、命令混在引擎 | 高：纯函数分层，命令行独立 | 高：纯函数加管理器，需要更多集成测试 |
| 实施成本 | 低 | 中 | 高 |
| 兼容性影响 | 小 | 小到中 | 中 |
| 主要风险 | `engine.py` 变成巨型模块 | 配置读取与写入分散在两处 | 入口多，漏接一处就留下缺口 |
| 适合的场景 | 只想尽快有 `/permission`，接受后续再拆 | 要在不重写循环的前提下把权限做成可扩展子系统 | 要多客户端、多会话、多入口统一治理 |

## 7 推荐方案

推荐方案 B。

### 7.1 为什么适合当前项目

当前项目的判定核心与钩子位置已经正确：`evaluate_rules` 是纯函数，`Agent.before_tool_call` 覆盖了全部模型发起的工具调用，四个批准通道已经统一到 `ApprovalHandler`。缺的是规则来源、持久化、命令入口与三处语义修正。方案 B 把这四件事放进独立模块，保留判定核心与钩子，改动面比方案 C 小得多。

方案 A 会让 `engine.py` 从 511 行增长到接近一千行，规则匹配、shell 分析、信任、持久化、命令执行都堆在一个文件里。现有测试依赖 `evaluate_rules` 的纯函数特性，继续堆下去会让「规则错了」与「批准逻辑错了」重新耦合。

方案 C 的额外覆盖是真实的，主要收益在扩展命令与 MCP 启动。这两个入口当前的风险已经有别的措施：MCP 有 `mcp/trust.py` 的首次确认，扩展命令是用户自己装载的 Python。为这两个入口改动 assembly、session、subagents、mcp、extensions、server 六个模块，回归风险高于收益。

### 7.2 相比其他方案的优势

- 相比方案 A：命令解析与执行只有一份，REPL 与 TUI 不用各写一遍；shell 分析、路径分析、模式策略都能单独测试；新增规则表只改一处。
- 相比方案 C：不动会话装配与四个通道的核心接口；`PermissionEngine` 的公开方法保留，现有 59 个权限测试大部分可以沿用；不需要为多会话引入管理器与代理两层间接。

### 7.3 设计上的妥协

- 配置读取仍在 `config.py`，写入在 `store.py`，两个文件都碰权限文件。用共享的 `ScopedRule` 与契约测试约束两端，避免格式漂移。
- Shell 分析是启发式。分段、包装器剥离、动态命令识别能挡住常见绕过，挡不住刻意构造的混淆。用户文档与 `/permission show` 要写明「权限规则是提示层，沙箱是执行边界」。
- 不做热更新。运行中修改文件需要重启；运行中通过命令添加的规则立即生效。
- 扩展命令与 MCP 启动不在覆盖范围，文档写明边界。
- `full` 与 `accept-edits` 的语义有行为变化：显式 ask 规则不再被模式放宽。这是语义修正，现有测试只有一处依赖 `full` 放宽兜底 ask，仍然通过。

### 7.4 分阶段实施路径

按依赖顺序拆成七个工作包，每个包交付一项完整可验证的能力，先补测试再改实现。这个顺序由模块依赖决定，前面的包不完成，后面的包没有稳定的接口可用。

1. `model.py`、`matching.py`、`policy.py`、`evaluate.py`：领域类型、匹配、模式策略、纯判定。测试覆盖规则冲突、复合命令、绝对路径、真实路径、模式默认动作。
2. `config.py` 的规则编译与信任门：读取四层文件，编译 `RuleSet`，未信任项目只保留 deny。测试覆盖来源标记、合并顺序、信任指纹变化。
3. `engine.py` 接入 `RuleSet` 与 `evaluate`：保留 `authorize` 签名，批准状态写入放进锁内。测试覆盖现有 59 个用例加新增语义。
4. `store.py` 与 `project` 批准作用域：规则文件读写、模式写入、批准提示动态选项、持久化规则生成。测试覆盖文件往返、并发写入、非法规则。
5. `command.py`：解析与执行，覆盖全部子命令与非法输入。测试是纯函数，不需要终端。
6. `repl.py` 与 `tui.py`：REPL 替换 `_cmd_permissions`，TUI 增加命令与补全。测试覆盖两边输出与命令表。
7. `rpc.py` 与 `server/service.py`：模式切换与规则查询端点；更新 `docs/learning/` 与 `docs/user_docs/`；跑 `make verify`。

## 8 需要用户决策的问题

| 编号 | 问题 | 可选做法 | 推荐 |
|---|---|---|---|
| 1 | deny 规则的优先级 | 保持「具体程度优先，同组 deny 优先」，允许更具体的 allow 覆盖更宽泛的 deny；或改成 deny 绝对优先，另加 `!` 否定语法 | 保持现语义，用项目信任门与 `--force` 控制放宽 |
| 2 | `full` 模式是否放宽显式 ask | 继续放宽；或只放宽兜底 ask，显式 ask 仍然询问 | 只放宽兜底 ask |
| 3 | `accept-edits` 是否放宽显式 ask | 继续放宽；或只放宽写工具的兜底 ask | 只放宽兜底 ask |
| 4 | 项目配置默认信任状态 | 默认未信任，只采用 deny 规则；或默认信任，启动时提示一次；或只在 `--trust-project` 时读取项目权限配置 | 默认未信任 |
| 5 | 持久化文件 | 新建 `permissions.toml` 与 `permissions.local.toml`；或直接改写 `config.toml` | 新建文件 |
| 6 | 批准提示的持久化粒度 | 保存完整命令；或保存前两个词加 `*` 的前缀 | 保存完整命令 |
| 7 | `/permission` 与 `/permissions` 的关系 | `/permission` 为主，`/permissions` 作为别名；或保留 `/permissions` 为主 | `/permission` 为主，保留别名 |
| 8 | 本次是否包含 TUI 与 RPC/HTTP | 只做 REPL；或 REPL 加 TUI；或 REPL、TUI、RPC、HTTP 全做 | REPL 与 TUI 必做，RPC/HTTP 的模式端点同批完成 |
| 9 | shell 分析的深度 | 分段加动态命令识别；或引入完整 shell 解析器 | 分段加动态命令识别，文档写明边界 |
| 10 | 是否支持外部文件热更新 | 不支持，运行时命令生效；或增加 `/permission reload` 并清空会话批准 | 不支持，列入后续 |

确认方案与上述决策后，再进入实施阶段。
