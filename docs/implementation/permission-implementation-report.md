# 权限系统实施报告

> 方案：B（规则层与策略层分离）
> 日期：2026-11-22
> 验证基线：`make verify` 2556 passed / 4 skipped / 68 deselected

## 1 最终架构

```mermaid
flowchart TD
    CFG[config.py 六层配置] --> MODEL[permissions/model.py 领域类型]
    CFG --> MATCH[permissions/matching.py 匹配与分段]
    CFG --> STORE[permissions/store.py 规则文件与信任]
    MODEL --> EVAL[permissions/evaluate.py 纯判定]
    MATCH --> EVAL
    POLICY[permissions/policy.py 模式策略] --> EVAL
    EVAL --> ENG[permissions/engine.py 运行时协调]
    STORE --> ENG
    CMD[permissions/command.py /permission] --> ENG
    CMD --> STORE
    REPL[modes/repl.py] --> CMD
    TUI[modes/tui.py] --> CMD
    RPC[modes/rpc.py] --> ENG
    HTTP[server/hub.py] --> ENG
    ENG --> HOOK[AgentSession.before_tool_call]
    ENG --> OBS[observability 审计]
```

判定发生在 `braid_agent.loop._prepare_tool_call` 的参数校验之后、`tool.execute` 之前。`AgentSession._install_tool_hooks` 把权限引擎、检查点与扩展钩子按顺序装到 `Agent.before_tool_call` 上：权限先判定，检查点再记录，扩展最后检查。串行与并行两条批次路径都经过同一个钩子。

## 2 核心模块

| 模块 | 职责 | 关键类型与函数 |
|---|---|---|
| `permissions/model.py` | 领域类型、工具分组、内置规则 | `ScopedRule`、`RuleSet`、`PermissionContext`、`PermissionDecision`、`RuleProposal`、`BUILTIN_BASH_RULES`、`BUILTIN_PATH_RULES` |
| `permissions/matching.py` | 工具名、路径、主机匹配；shell 分段；真实路径 | `match_tool`、`match_path`、`match_domain`、`split_shell_command`、`segment_variants`、`command_fingerprint` |
| `permissions/policy.py` | 模式级放行与兜底动作 | `mode_allows_tool`、`mode_default`、`mode_label` |
| `permissions/evaluate.py` | 维度内具体度、维度间严重程度的纯判定 | `compile_ruleset`、`collect_hits`、`evaluate`、`evaluate_rules` |
| `permissions/store.py` | 运行时规则文件与项目信任 | `PermissionStore`、`load_rule_file`、`write_rule_file`、`load_trust`、`save_trust` |
| `permissions/engine.py` | 运行时协调：规则集合、批准、会话记忆 | `PermissionEngine.authorize`、`add_rule`、`set_mode`、`reset_session_rules` |
| `permissions/command.py` | `/permission` 解析与执行 | `parse_permission_command`、`execute_permission_command` |
| `config.py` | 读取四层权限配置与信任过滤 | `load_config(trust_project=...)`、`_merge_permission`、`_merge_rule_file` |
| `assembly.py` | 为主会话创建规则存储 | `PermissionStore(agent_dir, cwd)` |
| `modes/repl.py`、`modes/tui.py` | 命令分发与四档批准提示 | `_cmd_permissions`、`_run_permission_command`、`request_approval` |

## 3 `/permission` 命令

`/permission` 与 `/permissions` 等价。

| 命令 | 作用 |
|---|---|
| `/permission` | 模式、默认动作、规则数按来源分组、项目信任状态、本会话批准数、最近 8 条判定 |
| `/permission show [表\|all]` | 按内置 / 全局 / 项目 / 会话列出规则与来源 |
| `/permission mode [名称]` | 查看或切换模式；加 `--project` / `--global` 写入规则文件 |
| `/permission allow\|ask\|deny <表> <模式>` | 添加规则；默认会话，加 `--project` / `--global` 写文件，`--force` 覆盖同模式旧规则 |
| `/permission remove <表> <模式>` | 删除会话规则或运行时文件里的规则；内置规则与 `config.toml` 规则拒绝 |
| `/permission reset [session\|project\|global] [--yes]` | 清空批准与规则；文件重置需要 `--yes` |
| `/permission trust [--revoke]` | 信任或撤销信任当前项目 |

示例：

```text
/permission
/permission show bash
/permission mode plan
/permission allow bash "git status*"
/permission deny paths "secrets/**"
/permission allow domains "*.example.com" --global
/permission reset session
/permission trust
```

模式里可以有空格，加引号即可。命令不进入模型上下文，只改会话状态与规则文件。

TUI 的命令表与补全已加入 `permission`；REPL 的审批提示支持 `y` / `s` / `p` / `n`，TUI 的审批浮层支持方向键与同名快捷键。

## 4 配置文件

### 4.1 手写配置

`~/.braid/config.toml` 与 `<cwd>/.braid/config.toml` 的 `[permission]` 表：

```toml
[permission]
default = "ask"
mode = "full"
approval_timeout_seconds = 60

[permission.tools]
read = "allow"

[permission.bash]
"git status*" = "allow"
"rm -rf *" = "deny"

[permission.paths]
"**/.env" = "deny"

[permission.domains]
"*.example.com" = "allow"
```

### 4.2 运行时规则

`~/.braid/permissions.toml` 与 `<cwd>/.braid/permissions.local.toml`：

```toml
version = 1
mode = "accept-edits"

[[rules]]
effect = "allow"
table = "bash"
pattern = "git status*"

[[rules]]
effect = "deny"
table = "paths"
pattern = "secrets/**"
```

文件由工具整份重写，不保留注释。同一文件里同一 `(table, pattern)` 只能出现一次。用户手写的 `config.toml` 不被重写。

### 4.3 信任

`~/.braid/permission_trust.json`：

```json
{
  "projects": {
    "/Users/roy/Workspace/example": {
      "fingerprint": "sha256...",
      "trusted_at": "2026-11-22T09:00:00+08:00"
    }
  }
}
```

指纹覆盖项目的 `.braid/config.toml`。未信任项目的 allow / ask 规则与 `mode` 不生效，只采用 deny 规则。

### 4.4 加载顺序

1. `~/.braid/config.toml`
2. `~/.braid/permissions.toml`
3. `<cwd>/.braid/config.toml`
4. `<cwd>/.braid/permissions.local.toml`
5. `--config` 文件，按顺序
6. 环境变量
7. 命令行参数

模式优先级从低到高是全局配置、项目配置、项目运行时文件、`--permission-mode`、会话内 `/permission mode`。

## 5 权限决策流程

```mermaid
flowchart TD
    A[ToolCall 参数已校验] --> B{模式级硬限制}
    B -->|read-only 或 plan 拒绝| C[deny]
    B -->|放行| D[构造 PermissionRequest]
    D --> D1[词法路径与真实路径]
    D --> D2[bash 命令分段]
    D --> D3[目标主机]
    D1 --> E[按维度收集命中]
    D2 --> E
    D3 --> E
    E --> F[工具维度: 具体度 + 严重程度]
    E --> G[命令维度: 每段胜出项, 再按严重程度合并]
    E --> H[路径维度: 具体度 + 严重程度]
    E --> I[域名维度: 具体度 + 严重程度]
    E --> J[external_directory ask]
    F --> K{维度之间按严重程度合并}
    G --> K
    H --> K
    I --> K
    J --> K
    K -->|deny| C
    K -->|ask| L{兜底还是显式 ask}
    L -->|兜底且模式放宽| M[allow]
    L -->|显式 ask| N{本会话已批准同类操作}
    N -->|是| M
    N -->|否| O[批准通道]
    O -->|once / session / project| M
    O -->|deny / 超时 / 无通道| C
    K -->|allow| M
    M --> P[tool.execute]
    C --> Q[is_error 工具结果回到模型]
```

## 6 测试结果

### 6.1 针对性测试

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

覆盖：

- 单元：规则冲突、模式切换、复合命令、绝对路径、动态命令、符号链接、未信任项目、规则文件往返、信任指纹、命令解析、非法输入、`project` 批准。
- 集成：REPL `/permission mode read-only` 后下一回合的写与命令被拒绝；`/permission allow` 后下一回合的同名命令执行；`--trust-project` 打开项目 allow 规则。
- 安全：工具级 deny 压过命令级 allow；复合命令任一段 deny 则整条 deny；allow 不做 basename 回退；未信任项目只取 deny；未信任项目不提供 `project` 持久化。

### 6.2 全量

```bash
TMPDIR="$(mktemp -d /Users/roy/Workspace/ppi-tmp/s51-verify-XXXXXX)" make verify
# uv run ruff check .            → All checks passed!
# uv run ruff format --check .   → 496 files already formatted
# uv run pyright                 → 0 errors, 0 warnings, 0 informations
# uv run pytest -q               → 2556 passed, 4 skipped, 68 deselected in 328.79s
```

4 个跳过是本机沙箱后端不可用；68 个 deselected 是默认排除的 network 标记。

## 7 未实现功能

- RPC 与 HTTP 没有 `/permission` 的命令端点。它们仍能回答批准请求，模式通过启动参数 `--permission-mode` 控制。新增 HTTP 路由会改变 OpenAPI 契约与路由数量，留到下一批。
- 不做规则文件热更新。运行中编辑 `permissions.toml` 需要重启。
- 扩展命令与 MCP 服务器启动不经过权限引擎。MCP 服务器有独立的首次连接信任确认。
- `verify` 与 `format` 的命令模板来自配置，`[permission.bash]` 对它们不生效。
- 没有规则否定语法。需要例外时，用更具体的 allow 模式。
- 没有按服务器批量授权 MCP 工具的语法，需要写 `mcp__<server>__*`。
- `read-only` / `plan` 的只读工具集合是固定常量，不能按项目配置调整。

## 8 已知限制

- Shell 分段是启发式。它能挡住 `&&`、`;`、管道、绝对路径程序名、包装器与常见动态求值，挡不住变量拼接、编码后的命令、脚本内部行为。
- `bash` 命令里的路径不进入 `[permission.paths]`。`cat .env` 不受 `**/.env = deny` 约束。
- 更具体的 allow 仍可覆盖更宽泛的 deny，这是保留 `.env.example` 与 `rm -rf build` 两种例外的代价。跨维度的 deny 不能被覆盖，同一维度内的具体度例外仍然存在。
- 项目信任默认关闭。升级后已有项目的 allow / ask 规则需要 `--trust-project` 或 `/permission trust` 才生效。
- 子代理没有批准通道与规则存储，`ask` 按拒绝处理，不能写入项目规则。
- 会话批准只在内存里，`/clear`、`new_session` 或进程退出后清空。跨会话持久化需要选择「写入项目规则」。
- 批准等待默认 60 秒，超时按拒绝处理。

## 9 后续建议

1. 给 RPC 与 HTTP 增加 `permission_command` 端点，复用 `command.py` 的解析与执行，避免两套语法。
2. 增加 `/permission reload`，重新读取运行时规则文件；重载时清空会话批准，避免旧批准匹配新规则。
3. 把 shell 分段换成更完整的命令分析，覆盖 `git -C`、`sh -c` 嵌套与脚本文件内容。这项工作的边界要写清：分析器只改提示层，执行边界仍然由沙箱负责。
4. 在审计记录里写入命中的全部规则与来源，而不只是主规则，方便事后回答「为什么允许」。
5. 给项目信任增加一次启动提示；`/permission` 里的状态展示保留。提示文案要说明项目配置会放宽哪些权限。
