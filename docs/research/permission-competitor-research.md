# 竞品权限系统调研

调研时间：2026-11-21。对象：Claude Code、OpenAI Codex CLI、OpenCode。

## 证据标记

文中每个结论带一个来源标记：

| 标记 | 含义 |
|---|---|
| `[文档]` | 官方文档明确写出的行为 |
| `[源码]` | 从公开仓库读到的实现，附文件路径与标识符 |
| `[推断]` | 依据文档或源码做的设计判断，不代表产品行为 |
| `[待验证]` | 公开材料无法确认 |

Claude Code 是闭源产品，npm 包经过压缩混淆，本报告不根据压缩代码推测内部结构。Codex 与 OpenCode 是公开仓库，关键结论附源码路径。

---

## 1 Claude Code

### 1.1 权限模式

`[文档]` Claude Code 有六种权限模式：

| 配置值 | 界面标签 | 无需询问即可执行 |
|---|---|---|
| `default` | Manual | 工作目录内的文件读取，以及启动子代理之类本来就不需要批准的操作 |
| `acceptEdits` | Edit automatically | 读取、文件编辑、常见文件系统命令（`mkdir`、`touch`、`mv`、`cp` 等），仅限工作目录与 `additionalDirectories` 内的路径 |
| `plan` | Plan | 只读探索；编辑源码需要先批准计划 |
| `auto` | Auto | 由独立的分类器模型逐项审查后放行 |
| `dontAsk` | don't ask | 工作目录内读取与预先批准的工具；其余本应提示的调用直接拒绝 |
| `bypassPermissions` | Bypass permissions | 除"任何模式都不自动批准"的操作外全部放行 |

`[文档]` 任何模式都不自动批准的操作包括：命中显式 `ask` 规则的工具、组织设为 `ask` 的连接器工具、需要用户交互的工具、被识别的关键路径删除、开启目录外读写限制后的越界访问。`bypassPermissions` 仍然执行这些检查。

`[文档]` `acceptEdits` 不会自动批准工作目录外的路径、受保护路径的写入、关键路径删除、带选项或通配符的 `touch`。`dontAsk` 把每一次本应提示的调用变成拒绝，不调用 `canUseTool`。

### 1.2 规则语法

`[文档]` 规则格式是 `Tool` 或 `Tool(specifier)`。

| 规则 | 效果 |
|---|---|
| `Bash` | 匹配全部 Bash 调用；作为 deny 规则时把工具从模型上下文里移除 |
| `Bash(*)` | 与 `Bash` 等价 |
| `Bash(npm run build)` | 只匹配这一条命令 |
| `Bash(npm run *)` | 匹配 `npm run build`、`npm run test --watch`、`npm run`，不匹配 `npm install` |
| `Bash(git * main)` | 匹配 `git merge main`、`git push origin main`，不匹配 `git log` |
| `Bash(ls *)` | 匹配 `ls -la`、`ls`，不匹配 `lsof` |
| `Bash(ls*)` | 匹配 `ls -la`、`lsof` |
| `Read(./.env)` | 读取工作目录下的 `.env` |
| `Read(//Users/alice/secrets/**)` | 读取文件系统绝对路径 `/Users/alice/secrets` 下的内容 |
| `Read(~/Documents/*.pdf)` | 读取家目录下的 PDF |
| `Edit(/src/**/*.ts)` | 工作目录内 `src` 下的 TypeScript 文件 |
| `WebFetch(domain:example.com)` | 只匹配该域名 |
| `WebFetch(domain:*.example.com)` | 匹配任意深度的子域，不匹配 `example.com` 本身 |
| `mcp__puppeteer__*` | 某个 MCP 服务器的全部工具 |
| `mcp__puppeteer__puppeteer_navigate` | 单个 MCP 工具 |

`[文档]` 路径模式有四种锚点：`//path` 是文件系统根，`~/path` 是家目录，`/path` 相对设置文件来源，`path` 或 `./path` 相对当前目录。`Read(*.env)` 后跟 `Read(!sample.env)` 可以豁免样例文件。`Edit(path)` 管辖全部写文件的内置工具；写成 `Write(path)` 或 `Grep(path)` 不匹配任何调用。

`[文档]` deny 与 ask 规则可以用 `Tool(param:value)` 匹配工具顶层输入参数，例如 `Agent(model:opus)`、`Bash(run_in_background:true)`。`command`、`file_path`、`url` 这类主内容字段不能这样匹配。

`[文档]` Bash 规则会识别 shell 运算符：`Bash(safe-cmd *)` 不会放行 `safe-cmd && other-cmd`，每个子命令都必须被允许。`timeout`、`time`、`nice`、`nohup`、`stdbuf`、`command`、`builtin`、`noglob` 与裸 `xargs` 会被剥离后再匹配。`Bash(ls:*)` 等同 `Bash(ls *)`。

### 1.3 规则评估顺序

`[文档]` 一次工具调用按六步评估：

```mermaid
flowchart TD
    A[模型请求工具] --> B[1 运行 hooks]
    B --> C[2 deny 规则]
    C -->|命中| D[拒绝, 不调用 canUseTool]
    C -->|未命中| E[3 ask 规则]
    E -->|命中| F[下沉到 canUseTool]
    E -->|未命中| G[4 权限模式]
    G -->|模式放行| H[批准]
    G -->|模式未决| I[5 allow 规则]
    I -->|命中| H
    I -->|未命中| J[6 canUseTool]
    J -->|允许| H
    J -->|拒绝| D
```

关键语义：

- `[文档]` 规则按 deny、ask、allow 的顺序评估，先命中的决定结果；规则的具体程度不改变这个顺序。
- `[文档]` 宽泛的 deny 规则挡住它匹配的每一次调用，包括同时命中更窄 allow 规则的调用。allow 规则不能从 deny 规则里挖出例外。
- `[文档]` 跨作用域的 deny 同样绝对：任意层级写了 deny，其他层级都不能放行。
- `[文档]` `PreToolUse` hook 返回 allow 不会跳过 deny 与 ask 规则。
- `[文档]` 自动批准的工具不会到达 `canUseTool`。SDK 在 `bypassPermissions` 或仅有裸工具名 allow 条目时会发出 `CLAUDE_SDK_CAN_USE_TOOL_SHADOWED` 警告。

### 1.4 权限交互

`[文档]` 终端里按 `Shift+Tab` 在模式之间循环，状态栏显示当前模式。启动时可以用 `--permission-mode plan` 指定。`dontAsk` 不进入循环，只能用启动参数设置；`bypassPermissions` 需要以对应标志启动。

`[文档]` `/permissions` 是权限管理界面，列出规则与最近被拦截的操作；auto 模式下被拦截的操作会出现在 Recently blocked 标签页，可以在那里批准后让 Claude 重试。`/plan` 给单条提示加上规划前缀。

`[文档]` 批准提示的持久化分两类：

| 操作 | “不再询问”的保存位置 | 有效期 |
|---|---|---|
| Bash 命令 | `.claude/settings.local.json` | 跨会话，在该仓库内有效，包括子目录与工作树 |
| WebFetch 域名 | `.claude/settings.local.json` | 跨会话，按仓库与域名 |
| WebSearch | `.claude/settings.local.json` | 跨会话，按仓库 |
| 文件修改 | 不写入文件 | 到会话结束 |
| 复合命令 | 每个需要批准的子命令各存一条，最多 5 条 | 跨会话 |

`[文档]` 有些提示只提供一次性批准，没有“不再询问”选项；产品只在提示能完整展示授权范围时才提供持久选项。

### 1.5 配置层级

`[文档]` 设置文件有四个作用域：

| 作用域 | 路径 | 影响范围 |
|---|---|---|
| User | `~/.claude/settings.json` | 本机所有项目 |
| Shared project | `.claude/settings.json` | 仓库协作者 |
| Project local | `.claude/settings.local.json` | 本机、本项目 |
| Managed | `managed-settings.json`、MDM、服务端托管设置 | 组织内全部机器 |

`[文档]` 优先级从高到低是 managed、命令行、project local、shared project、user。`permissions.allow` 这类列表键在多个文件之间合并，不整体覆盖。托管层的权限规则不能被任何其他层覆盖。

`[文档]` `.claude/settings.local.json` 通常视为用户自己的文件，直接应用其 allow 规则；当它被纳入 git，或 `.claude` 是符号链接时，Claude Code 把它当作仓库提供的配置，规则要等用户信任该目录后才生效。

`[文档]` `permissions.disableBypassPermissionsMode` 与 `permissions.disableAutoMode` 可以禁用高风险模式。`permissions.blockReadsOutsideWorkingDirectories` 与 `permissions.blockWritesOutsideWorkingDirectories` 把目录边界变成硬阻断。

### 1.6 执行机制

`[文档]` 权限规则由 Claude Code 执行，提示词与 `CLAUDE.md` 只能影响模型尝试做什么，不能改变规则。

`[文档]` Agent SDK 暴露 `canUseTool` 回调、`allowed_tools`、`disallowed_tools`、`permission_mode`，流式会话里可以调用 `set_permission_mode()` 立即改变后续工具请求的模式。

`[文档]` 子代理继承规则：主会话在 `plan` 模式时，子代理即使声明 `permissionMode: "acceptEdits"` 也按 `plan` 运行；主会话在 `default` 或 `dontAsk` 时，子代理使用自己声明的模式；`bypassPermissions` 永远不会被应用到子代理。

### 1.7 安全边界

`[文档]` Claude Code 明确写出 Bash 规则只能作为提示，不能当作安全边界：

| 规则 | 能挡住 | 挡不住 |
|---|---|---|
| `Bash(curl *)` | `curl https://example.com` | `/usr/bin/curl https://example.com`、`sh -c 'curl https://example.com'` |
| `Bash(rm *)` | `rm -rf build/` | `/bin/rm -rf build/`、`bash -c 'rm -rf build/'` |
| `Bash(git push *)` | `git push origin main` | `git -C . push origin main`、`git -c push.default=current push origin main` |

`[文档]` 其它已知弱点：

- 前缀规则约束参数时很脆弱：`Bash(curl http://github.com/ *)` 挡不住 `curl -X GET ...`、`https://`、重定向、变量拼接。
- `direnv exec`、`devbox run`、`mise exec`、`npx`、`docker exec` 会把参数当作命令执行，`Bash(devbox run *)` 会连带放行 `devbox run rm -rf .`。
- `watch`、`setsid`、`ionice`、`flock` 与带 `-exec`、`-delete` 的 `find` 不能用前缀规则安全覆盖。
- `Read` / `Edit` 的 deny 规则不覆盖任意子进程：`grep -r pattern .` 与脚本自己打开文件都不经过这些规则。
- `bypassPermissions` 连 `.git`、`.claude` 这类受保护路径的写入也跳过。

`[文档]` 官方建议：文件系统与网络边界用沙箱；需要在执行前检查完整命令文本，用 `PreToolUse` hook；限制 Bash 网络工具后，用 `WebFetch(domain:...)` 提供受控的网络访问。

### 1.8 源码与文档索引

| 材料 | 位置 | 说明 |
|---|---|---|
| 权限规则 | `https://code.claude.com/docs/en/permissions.md` | 规则语法、优先级、持久化、安全警告 |
| 权限模式 | `https://code.claude.com/docs/en/permission-modes.md` | 六种模式、切换方式、模式限制 |
| 设置作用域 | `https://code.claude.com/docs/en/settings.md` | 四层设置与优先级 |
| SDK 权限 | `https://code.claude.com/docs/en/agent-sdk/permissions.md` | 六步评估、`canUseTool`、子代理继承 |
| 源码 | 没有公开的源码仓库 | npm 包是压缩后的产物，本报告不据此推断内部结构 |

---

## 2 OpenAI Codex CLI

### 2.1 两条独立的轴

`[源码]` Codex 把执行控制拆成两条轴：`AskForApproval` 决定什么时候问用户，`SandboxPolicy` 决定放行之后最多能做到什么。两者分别配置，互不替代。

```mermaid
flowchart LR
    A[模型请求执行命令] --> B{execpolicy 判定}
    B -->|allow| C[SandboxPolicy 限制下执行]
    B -->|prompt| D{AskForApproval}
    B -->|forbidden| E[拒绝]
    D -->|Never| E
    D -->|OnRequest 或 UnlessTrusted| F[请求用户批准]
    F -->|批准| C
    F -->|拒绝| E
    D -->|Granular| G[按细分开关决定询问或拒绝]
```

### 2.2 AskForApproval

`[源码]` 定义在 `codex-rs/protocol/src/protocol.rs`：

```rust
pub enum AskForApproval {
    #[serde(rename = "untrusted")]
    UnlessTrusted,
    #[serde(alias = "on-failure")]
    #[default]
    OnRequest,
    Granular(GranularApprovalConfig),
    Never,
}
```

| 变体 | 序列化值 | 语义 |
|---|---|---|
| `UnlessTrusted` | `untrusted` | 针对不可信项目的策略：命令需要批准，除非显式 execpolicy 规则允许 |
| `OnRequest` | `on-request`，别名 `on-failure` | 由模型决定何时请求批准，是默认值 |
| `Granular` | `granular` | 用五个开关细分审批流程 |
| `Never` | `never` | 从不询问，失败直接返回模型 |

`[源码]` `GranularApprovalConfig` 的五个开关是 `sandbox_approval`、`rules`、`skill_approval`、`request_permissions`、`mcp_elicitations`。开关为真时该类请求可以提示；为假时直接拒绝。

### 2.3 SandboxMode 与 SandboxPolicy

`[源码]` `codex-rs/protocol/src/config_types.rs` 有 `SandboxMode`：

```rust
pub enum SandboxMode {
    #[default]
    ReadOnly,
    WorkspaceWrite,
    DangerFullAccess,
}
```

`[源码]` `codex-rs/protocol/src/protocol.rs` 有更细的 `SandboxPolicy`：

| 变体 | 序列化值 | 能力 |
|---|---|---|
| `ReadOnly` | `read-only` | 只读，`network_access` 默认 false |
| `WorkspaceWrite` | `workspace-write` | 工作区与临时目录可写；可追加 `writable_roots`；默认不收 `TMPDIR` 与 `/tmp` |
| `DangerFullAccess` | `danger-full-access` | 无限制 |
| `ExternalSandbox` | `external-sandbox` | 进程已在外部沙箱里，按给定网络设置 |

`[源码]` `WorkspaceWrite` 会把 `.codex`、`.git` 这类路径放进 `read_only_subpaths`，即使在工作区内也不允许写入。这一点与 Claude Code 的受保护路径思路相同。

### 2.4 补丁与命令的判定

`[源码]` `codex-rs/core/src/safety.rs` 定义：

```rust
pub enum SafetyCheck {
    AutoApprove,
    AskUser,
    Reject { reason: String },
}
```

`[源码]` `assess_patch_safety` 对补丁的处理：

- 空补丁直接拒绝。
- `UnlessTrusted` 直接询问用户。
- 补丁全部落在可写路径内，并且沙箱可用或配置文件本身不做外层沙箱时，自动批准。
- 超出可写路径时，`Never` 与关闭 `sandbox_approval` 的 `Granular` 直接拒绝，其余情况询问用户。
- 拒绝原因区分“只读沙箱挡住写入”与“写到项目外被审批设置拒绝”。

`[源码]` `codex-rs/core/src/exec_policy.rs` 把 execpolicy 的结论折成 `ExecApprovalRequirement`：

| 结论 | 含义 |
|---|---|
| `Skip { bypass_sandbox, proposed_execpolicy_amendment }` | 跳过审批；只有每个命令段都被显式 allow 规则匹配时才同时跳过沙箱 |
| `NeedsApproval { reason, proposed_execpolicy_amendment }` | 需要用户批准，可以附带一条可复用的规则修正建议 |
| `NeedsHumanApproval { reason }` | 需要人工批准，不提供规则修正 |
| `Forbidden { reason }` | 直接拒绝 |

`[源码]` 审批策略与规则冲突时，`prompt_is_rejected_by_policy` 决定拒绝原因：`Never` 一律拒绝；`Granular` 按 `rules` 与 `sandbox_approval` 开关拒绝；`OnRequest` 与 `UnlessTrusted` 不拒绝。

### 2.5 execpolicy

`[源码]` `codex-rs/execpolicy/README.md` 描述了一套 Starlark 规则语言：

```starlark
prefix_rule(
    pattern = ["cmd", ["alt1", "alt2"]],
    decision = "prompt",
    justification = "explain why this rule exists",
    match = [["cmd", "alt1"], "cmd alt2"],
    not_match = [["cmd", "oops"], "cmd alt3"],
)
```

- `decision` 取值 `allow`、`prompt`、`forbidden`，默认 `allow`。
- 多个规则命中时取最严的结论：`forbidden` > `prompt` > `allow`。
- `match` 与 `not_match` 是加载时校验的样例，相当于规则自带的单元测试。
- `host_executable(name, paths)` 约束某个可执行文件只能从指定绝对路径解析，防止同名程序替换。
- 命令行可以用 `codex execpolicy check --rules ... git status` 单独验证规则。

`[推断]` 这套设计把“命令文本匹配”从通配字符串提升为结构化前缀规则，并允许规则自带样例。代价是规则作者要理解 Starlark 与命令分词。

### 2.6 权限交互

`[源码]` `codex-rs/tui/src/bottom_pane/approval_overlay.rs` 的 `ApprovalOverlay` 按请求类型生成选项。命令执行的选项包括：

| 选项 | 作用 | 默认快捷键 |
|---|---|---|
| `Yes, proceed` | 只批准这一次 | `y` |
| `Yes, and don't ask again for commands that start with <前缀>` | 写入 execpolicy 前缀规则，跨会话生效 | `p` |
| `Yes, and don't ask again for this command in this session` | 本会话内同一命令不再询问 | `a` |
| `No, continue without running it` | 拒绝，对话继续 | `d` |
| `No, and tell Codex what to do differently` | 拒绝，并让模型换一种做法 | 无默认 |

`[源码]` 网络审批的选项不同：`Yes, just this once`、`Yes, and allow this host for this conversation`、`Yes, and allow this host in the future`、`No, and block this host in the future`。文件补丁的“不再询问”只在本会话内有效。

`[源码]` 批准请求进入队列，`ApprovalOverlay` 逐个展示；前缀包含换行符时不提供持久前缀选项。

### 2.7 配置与信任

`[源码]` `codex-rs/protocol/src/config_types.rs` 有 `TrustLevel`：

```rust
pub enum TrustLevel {
    Trusted,
    Untrusted,
}
```

`[推断]` 不可信项目对应 `AskForApproval::UnlessTrusted`：没有显式 allow 规则的命令都要批准。这是“项目本身不可信”在审批策略上的体现。

`[源码]` 默认值来自 Rust 的 `#[default]` 属性：`AskForApproval::OnRequest`、`SandboxMode::ReadOnly`。

`[待验证]` `developers.openai.com/codex/config-reference` 在调研时返回 403，配置键的完整清单与默认值未能从官方配置参考核对；上述默认值以源码为准。

### 2.8 源码索引

| 文件 | 职责 |
|---|---|
| `codex-rs/protocol/src/protocol.rs` | `AskForApproval`、`GranularApprovalConfig`、`SandboxPolicy` |
| `codex-rs/protocol/src/config_types.rs` | `SandboxMode`、`TrustLevel` |
| `codex-rs/core/src/safety.rs` | `SafetyCheck`、`assess_patch_safety`、补丁可写路径判定 |
| `codex-rs/core/src/exec_policy.rs` | `ExecApprovalRequirement`、命令审批结论、规则修正建议 |
| `codex-rs/execpolicy/` | Starlark `prefix_rule`、`host_executable`、规则校验 |
| `codex-rs/tui/src/bottom_pane/approval_overlay.rs` | 审批浮层与选项 |
| `docs/sandbox.md`、`docs/execpolicy.md` | 官方说明入口 |

---

## 3 OpenCode

### 3.1 规则模型

`[文档]` OpenCode 当前的权限配置是一组有序规则：

```jsonc
{
  "permissions": [
    { "action": "shell", "resource": "*", "effect": "ask" },
    { "action": "shell", "resource": "git status *", "effect": "allow" },
    { "action": "shell", "resource": "git diff *", "effect": "allow" },
    { "action": "shell", "resource": "git push *", "effect": "deny" }
  ]
}
```

`[文档]` 每条规则有三个字符串字段：`action`、`resource`、`effect`。`effect` 取值 `allow`、`deny`、`ask`。`action` 的内置取值包括 `read`、`edit`、`glob`、`grep`、`shell`、`subagent`、`skill`、`question`、`webfetch`、`websearch`、`external_directory`、MCP 工具名与 `execute`。

`[文档]` 匹配使用整值通配：`*` 匹配零个或多个字符（包括 `/`），`?` 匹配一个字符，其余按字面匹配。模式匹配整个归一化路径；Windows 上不区分大小写。

`[文档]` 以 `*` 结尾的 shell 模式也匹配不带参数的命令：`git status *` 同时匹配 `git status` 与 `git status --short`。

`[源码]` `packages/schema/src/permission.ts` 定义数据结构：

```ts
export const Effect = Schema.Literals(["allow", "deny", "ask"])
export const Rule = Schema.Struct({
  action: Schema.String,
  resource: Schema.String,
  effect: Effect,
})
export const Ruleset = Schema.Array(Rule)
export const Reply = Schema.Literals(["once", "always", "reject"])
```

`[文档]` V1 使用 `permission`、`bash`、`task` 这些字段名；V2 改成 `permissions`、`shell`、`subagent`。两套语义不同，不能混用。

### 3.2 匹配与冲突

`[文档]` 规则按顺序合并，最后一条匹配的规则决定结果。低优先级配置先加载，全局规则追加在后面，代理规则最后追加。

`[文档]` 一次操作可能检查多个资源，例如一个补丁涉及多个文件：任意资源命中 `deny` 就拒绝；否则任意资源命中 `ask` 就询问；否则允许。

`[文档]` 没有规则匹配时使用 `ask`。

`[文档]` 每个代理都从一组基础策略开始：

```jsonc
[
  { "action": "*", "resource": "*", "effect": "allow" },
  { "action": "read", "resource": "*.env", "effect": "ask" },
  { "action": "read", "resource": "*.env.*", "effect": "ask" },
  { "action": "read", "resource": "*.env.example", "effect": "allow" }
]
```

`[文档]` `plan` 代理追加“拒绝除计划目录之外的全部编辑”；`explore` 代理拒绝除只读、搜索与网络工具之外的全部动作；`title`、`summary` 代理拒绝全部动作。后续的全局规则与代理规则可以覆盖这些默认值。

### 3.3 评估实现

`[源码]` `packages/core/src/permission.ts` 的关键函数：

| 标识符 | 职责 |
|---|---|
| `evaluate(action, resource, ...rulesets)` | 用 `findLast` 找最后一条匹配规则；没有匹配时返回 `{ action, resource: "*", effect: "ask" }` |
| `merge(...rulesets)` | 把多组规则按顺序拼成一个数组 |
| `configured(sessionID, agentID)` | 取代理规则与会话规则，拼成当前生效集合 |
| `savedRules()` | 取项目级已保存的 allow 规则 |
| `evaluateInput(input)` | 先检查配置规则里是否有 `deny`；然后把配置规则与保存规则合起来，任一资源为 `ask` 就询问，否则允许 |
| `ask(input)` | 需要询问时创建挂起请求，返回 `{ id, effect }` |
| `assert(input)` | 拒绝时抛出 `BlockedError`；询问时等待 `Deferred` |
| `assertNotDenied(input)` | 只在规则拒绝时失败，从不询问 |
| `allows(input)` | 只在规则已经允许时返回真，从不询问 |
| `reply(input)` | 处理 `once`、`always`、`reject`；`reject` 会把同一消息里的其它挂起请求一起拒绝 |

`[源码]` `evaluateInput` 先对所有配置规则做一次 `denied()` 检查，任意资源命中 `deny` 就直接拒绝；随后把保存的规则追加到配置规则之后，再按“任一 `ask` 则 `ask`，否则 `allow`”决定。这个顺序保证已保存的 allow 规则不能覆盖配置里的 deny。

`[源码]` `Unattended` 是一个上下文引用，给无人值守的定时任务提供一组兜底规则：请求没有被这组规则允许时直接拒绝，配置里的 deny 仍然优先。

### 3.4 权限交互与持久化

`[文档]` 规则结论为 `ask` 时，客户端可以回三种选择：

| 选择 | 回复 | 结果 |
|---|---|---|
| Allow once | `once` | 只批准当前请求 |
| Allow always | `always` | 批准当前请求，并把工具建议的模式保存为项目规则 |
| Reject | `reject` | 拒绝当前请求，并拒绝同一会话中其它挂起请求 |

`[文档]` 保存的批准是项目范围的 `allow` 规则，不会覆盖配置里的 `deny`。不同工具建议的保存模式不同：有的建议 `*`，shell 建议命令前缀，skill 与 subagent 建议自己的标识。

`[源码]` `packages/core/src/permission/saved.ts` 用 `PermissionTable` 保存 `project_id`、`action`、`resource` 三列，提供 `list`、`add`、`update`、`remove`。`add` 对重复项使用 `onConflictDoNothing`，`update` 遇到唯一索引冲突时抛出 `ConflictError`。

`[文档]` `policies` 可以在规则与保存的批准之后做硬拒绝，把 `allow` 或 `ask` 变成 `deny`，从不授予访问。全局策略与 Console 下发的策略覆盖项目配置。

### 3.5 目录与外部路径

`[文档]` 位于当前 Location 与项目工作树之外的路径，先检查 `external_directory`，再检查该路径的 `read` 或 `edit` 规则。

`[文档]` 默认策略允许 `external_directory`，外部路径不会自动询问。要让任何项目外访问都先询问，需要显式加一条 `{ "action": "external_directory", "resource": "*", "effect": "ask" }`。

`[文档]` `external_directory`、`read`、`edit` 的资源在配置加载时展开开头的 `~`、`~/`、`$HOME`、`$HOME/`；shell 资源保持原始命令文本，不做家目录展开。

### 3.6 子代理

`[文档]` 代理规则追加在全局规则之后，不替换全局数组。自定义子代理使用自己的权限，不使用父代理权限的子集。

`[推断]` 这一点与 Claude Code 的子代理继承相反。OpenCode 把子代理当作独立代理，权限由定义文件负责；Claude Code 把子代理当作父会话的延伸，模式只能收紧。两种做法各有代价：前者灵活，后者更难越权。

### 3.7 源码索引

| 文件 | 职责 |
|---|---|
| `packages/core/src/permission.ts` | `evaluate`、`merge`、`configured`、`savedRules`、`evaluateInput`、`ask`、`assert`、`assertNotDenied`、`allows`、`reply` |
| `packages/core/src/permission/saved.ts` | 项目级保存规则的增删改查 |
| `packages/core/src/permission/sql.ts` | 保存规则的表结构 |
| `packages/schema/src/permission.ts` | `Rule`、`Ruleset`、`Effect`、`Request`、`Reply` |
| `https://opencode.ai/docs/permissions/` | 规则、匹配、默认策略、批准、策略 |

调研时仓库地址为 `anomalyco/opencode`（`dev` 分支），文档站点仍是 `opencode.ai`。

---

## 4 横向对比

| 维度 | Claude Code | Codex CLI | OpenCode |
|---|---|---|---|
| 默认策略 | 工作目录内读取放行，其余按模式提示 | `OnRequest` + `ReadOnly` 沙箱 | 基础策略 `*/* allow`，`.env` 系列询问 |
| 规则结构 | `Tool(specifier)` 字符串 | Starlark `prefix_rule` 结构化前缀 | `{action, resource, effect}` 三元组 |
| 规则冲突 | deny 绝对优先，具体程度不改变顺序 | 多条前缀规则取最严结论 | 最后一条匹配的规则胜出；配置 deny 先检查 |
| 是否允许窄 allow 覆盖宽 deny | 不允许 | `forbidden` 最严，不能覆盖 | 配置 deny 不能被保存的 allow 覆盖；同层规则按顺序 |
| 模式数量 | 6 | 4 种审批策略 + 4 种沙箱策略 | 无独立模式字段，用代理规则表达 |
| 会话批准 | 有，文件修改到会话结束 | 有，`AcceptForSession` | 有，`once` |
| 持久批准 | 有，Bash 与 WebFetch 写入本地设置 | 有，execpolicy 前缀修正或网络策略修正 | 有，项目级保存规则 |
| 复合命令 | 解析 shell 运算符，每个子命令都要允许 | execpolicy 按命令段检查，`Decision` 取最严 | shell 扫描器拆分命令，逐段检查 |
| 绝对路径绕过 | 文档明确承认挡不住 | `host_executable` 限制 basename 回退 | 扫描器与规则覆盖每个子命令 |
| 项目配置信任 | 有，未信任仓库的本地设置规则要等信任 | 有，`TrustLevel::Untrusted` 对应 `UnlessTrusted` | 未在权限页看到项目信任步骤 |
| 子代理继承 | 父会话为 `plan` 时子代理仍为 `plan`；`bypassPermissions` 永不应用到子代理 | 由子代理配置与父策略共同决定 | 使用自己的权限，不取父代理子集 |
| 与沙箱的关系 | 权限提示与可选 Bash 沙箱 | 两条独立的轴，审批与沙箱分别配置 | 官方说明不做沙箱，权限用于提示 |
| 绕过模式 | `bypassPermissions`，仍执行 deny 与 ask | `Never` 把提示变成拒绝，不放宽 | `policies` 可硬拒绝，`allow` 不能覆盖 deny |

---

## 5 可借鉴的做法

1. **拒绝规则的绝对性与例外语法要一起设计。** Claude Code 用 `!` 否定模式给 allow 留例外，因此可以让 deny 绝对优先。本项目当前用“具体程度”给 `.env.example` 与 `rm -rf build` 留例外，代价是 deny 不再是绝对边界。两种做法都能成立，关键是把语义写清并测试到。

2. **复合命令必须逐段判定。** 三家都处理了 `&&`、`;`、管道与包装器。只用整串通配匹配时，`git status*` 会放行 `git status && rm -rf ~`。这是本项目当前最明显的绕过路径。

3. **批准的作用域要分成一次性、会话、持久三层。** Codex 的 `AcceptForSession` 与会话级文件补丁、OpenCode 的 `once` / `always`、Claude Code 的会话内文件修改与跨会话 Bash 规则，都是这三层。持久层需要独立的存储位置，不能改写用户手写的配置文件。

4. **项目配置要有信任门。** Claude Code 对纳入 git 的本地设置要求先信任目录；Codex 用 `TrustLevel::Untrusted` 把审批策略切到 `UnlessTrusted`。本项目的项目配置当前可以直接把模式改成 `full`，这是需要补的口子。

5. **模式只能放宽默认策略，不能改写显式规则。** Claude Code 的 `bypassPermissions` 仍然执行 ask 规则；Codex 的 `Never` 把提示变成拒绝。把“用户明确要求询问”的规则交给模式静默放行，会让规则失去意义。

6. **Shell 规则要承认自己的边界。** Claude Code 用一整节说明 Bash 前缀规则挡不住 `/bin/rm`、`sh -c`、`devbox run`。本项目也应当在用户文档与 `/permission show` 里写明：权限规则是提示层，真正的边界是沙箱。

7. **解释性输出比规则数量更有用。** Codex 的 `reason` 与 `proposed_execpolicy_amendment`、Claude Code 的 `/permissions` 最近拦截页，都让用户能看到“为什么被拦、怎么改”。本项目当前的 `PermissionDecision.reason` 已经回到模型，但用户侧只有最近 8 条，缺来源与规则分层。

8. **保存规则要限制宽度。** OpenCode 明确写出不同工具建议的保存模式不同，shell 建议命令前缀，skill 建议标识；Claude Code 的复合命令最多保存 5 条子命令规则。持久化一条 `bash: *` 等于关掉整个命令审批，必须在生成规则时就拒绝。

9. **子代理的权限要有明确的继承规则。** Claude Code 让 `plan` 贯穿到子代理，并且永远不把 `bypassPermissions` 应用到子代理；OpenCode 让子代理使用自己的权限。本项目已经用 `clamp_permission_mode` 做了模式收紧，缺的是把规则来源与批准能力一起传下去。

10. **权限与沙箱要分别解释。** Codex 的两条轴最清楚：审批回答“要不要问”，沙箱回答“问过之后最多能做到什么”。本项目的 `[sandbox]` 与 `[permission]` 已经是两条轴，文档与 `/permission` 输出应当保持这个区分。
