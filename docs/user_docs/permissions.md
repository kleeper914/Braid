# 权限与 `/permission`

Braid 在工具执行之前做一次权限判定，结论是允许、询问或拒绝。判定覆盖模型发起的全部工具调用，包括内建工具、扩展工具与 MCP 工具。`/permission` 用来查看和修改这次运行的权限状态。

权限与沙箱是两条独立的边界。权限回答「要不要问用户」，沙箱回答「放行之后最多能做到什么」。权限规则依赖命令文本与路径匹配，挡不住刻意构造的绕过；需要文件系统或网络边界时，开启 `[sandbox]`。

## 运行模式

| 模式 | 模式级行为 | 兜底动作 |
|---|---|---|
| `read-only` | 只放行 `read`、`grep`、`find`、`ls`、`lsp` 与网络工具，其余直接拒绝 | 只读工具放行；网络工具按 `default` 与域名规则 |
| `plan` | 在 `read-only` 基础上放行 `update_plan`、`question`、`submit_plan`、`skill`、`task`、`plan.md` / `PLAN.md` 的写入，以及经结构判定确认只读的命令 | 同 `read-only` |
| `accept-edits` | 不做模式级拒绝 | 写工具的兜底 `ask` 改成 `allow` |
| `full` | 不做模式级拒绝 | 兜底 `ask` 改成 `allow` |

`plan` 模式的命令判定在 `permissions/readonly.py`：按命令段检查程序名与参数，程序必须
在只读白名单里，`find -delete`、`sort -o`、`git --output` 这类参数直接拒绝，含重定向或
动态求值也拒绝（`2>&1` 与 `>/dev/null` 除外）。白名单之外一律拒绝，所以 `make`、
`pytest`、`uv` 在规划模式下跑不了。

模式只放宽「没有规则命中时的兜底」。用户显式写下的 `ask` 规则在任何模式下都会询问，显式 `deny` 在任何模式下都不会放行。`read-only` 与 `plan` 的模式级拒绝不能被规则覆盖。

默认模式是 `full`。启动时用 `--permission-mode` 覆盖配置里的模式，会话内用 `/permission mode` 切换。

## 规则表

```toml
[permission]
default = "ask"
mode = "full"
approval_timeout_seconds = 60

[permission.tools]
read = "allow"
"mcp__filesystem__*" = "ask"

[permission.bash]
"git status*" = "allow"
"rm -rf *" = "deny"

[permission.paths]
"**/.env" = "deny"
"src/**" = "ask"

[permission.domains]
"*.example.com" = "allow"
```

| 表 | 匹配对象 | 写法 |
|---|---|---|
| `tools` | 工具名 | `fnmatch` 通配，MCP 工具写完整名字，例如 `mcp__filesystem__read_file` |
| `bash` | 命令段 | `fnmatch` 通配；命令先按 shell 运算符切段，再逐段匹配 |
| `paths` | 文件路径 | 相对与绝对写法都会尝试；`**/` 前缀允许零层目录；`~` 会展开 |
| `domains` | 网络工具的目标主机 | `example.com` 只匹配本身，`*.example.com` 匹配子域 |

内置命令规则：

| 规则 | 效果 |
|---|---|
| `git status*`、`git diff*`、`git log*`、`git show*`、`git branch*`、`git rev-parse*` | allow |
| `ls*`、`pwd*` | allow |
| `rm -rf *`、`rm -fr *` | deny |

没有命令规则命中时，`bash` 的兜底是 `ask`；`default = "deny"` 时兜底是 `deny`。

内置路径规则：

| 规则 | 效果 |
|---|---|
| `**/.env`、`**/.env.*` | deny |
| `**/.env.example`、`**/.env.sample` | allow |
| `**/id_rsa*`、`**/id_ed25519*`、`**/*.pem`、`**/*.key` | deny |
| `**/.npmrc`、`**/.pypirc`、`**/credentials.json` | deny |
| `~/.ssh/**`、`~/.aws/**`、`~/.config/gcloud/**` | deny |

## 规则胜负

判定分两层。

**同一维度内按具体度。** 具体度是模式里非 `*`、`?` 字符的数量。取最具体的一组，组内按 deny > ask > allow 取最严。这条规则让 `**/.env.example` 的 allow 压住 `**/.env.*` 的 deny，也让用户写的 `rm -rf build` 能覆盖内置的 `rm -rf *`。

**维度之间按严重程度。** 工具、命令、路径、域名各是一组。任意一组明确拒绝，结果就是拒绝；没有拒绝时任意一组要求询问，结果就是询问；全部允许才允许。具体度只在同一组内部起作用，不能让一条更具体的 allow 盖掉另一组的 deny。

```text
[permission.tools]
bash = "deny"

[permission.bash]
"git status*" = "allow"
```

上面这份配置里，`bash` 命令结果是拒绝：工具组的 deny 压过命令组的 allow。

```text
[permission.bash]
"git status*" = "allow"
"rm -rf *" = "deny"
```

命令 `git status && rm -rf build` 被切成两段。第一段允许，第二段拒绝，整条命令拒绝。

`default` 只在没有任何显式规则命中时生效。模式只改这一条兜底，见上一节。

## 命令

`/permission` 与 `/permissions` 等价。

| 命令 | 作用 |
|---|---|
| `/permission` | 查看模式、默认动作、规则数、项目信任状态、本会话批准数与最近判定 |
| `/permission show [tools\|bash\|paths\|domains\|all]` | 按来源列出规则；默认 `all` |
| `/permission mode` | 列出四种模式与当前模式 |
| `/permission mode <名称>` | 切换模式，只影响本次会话 |
| `/permission mode <名称> --project` | 切换并写入 `.braid/permissions.local.toml` |
| `/permission mode <名称> --global` | 切换并写入 `~/.braid/permissions.toml` |
| `/permission allow <表> <模式>` | 添加会话 allow 规则 |
| `/permission ask <表> <模式>` | 添加会话 ask 规则 |
| `/permission deny <表> <模式>` | 添加会话 deny 规则 |
| `/permission remove <表> <模式>` | 删除会话规则或运行时文件里的规则 |
| `/permission reset [session\|project\|global] [--yes]` | 清空批准与规则；默认 `session` |
| `/permission trust [--revoke]` | 信任或撤销信任当前项目 |

`allow`、`ask`、`deny` 可以加 `--project` 或 `--global` 写入规则文件，加 `--force` 覆盖同来源同模式的已有规则。

```text
/permission allow bash "git status*"
/permission deny paths "secrets/**"
/permission allow domains "*.example.com"
/permission mode plan
/permission mode accept-edits --project
/permission show bash
/permission reset session
```

模式里可以有空格，加引号即可。不加引号时，剩余参数会用空格拼回一个模式。

写入项目规则或项目模式要求项目已信任。未信任项目只接受 deny 规则的写入；`allow`、`ask` 与 `mode` 会被拒绝，提示先运行 `/permission trust`。

内置规则不能删除。需要放宽时，添加一条更具体的 allow 覆盖它。

## 批准

判定结论为 `ask` 时，交互通道给出四档：

| 选择 | 作用 |
|---|---|
| 一次 | 只批准本次调用 |
| 本会话 | 本会话内同一类操作不再询问 |
| 写入项目规则 | 把一条精确的 allow 规则写进 `.braid/permissions.local.toml` |
| 拒绝 | 不执行，拒绝原因回到模型 |

「写入项目规则」只在项目已信任时出现。写入的规则按调用类型生成：

| 调用 | 保存的模式 |
|---|---|
| `bash` | 完整命令原文，例如 `echo hi` |
| 文件工具 | 目标路径，工作区内用相对路径，工作区外用绝对路径 |
| 网络工具 | 精确主机 |
| 其他工具 | 工具名 |

复合命令与动态命令不提供这一档：命令规则按段匹配，整条命令的规则不会命中任何一段。

保存完整命令是有意选择。按前两个词生成前缀会把 `rm -rf build` 变成 `rm -rf *`，一次批准放行一整类危险命令。需要更宽的前缀时，用 `/permission allow bash "..."` 显式写。

会话批准按操作族分组。单段命令取前两个词，`git status --short` 与 `git status` 属于同一族。复合命令与动态命令取完整命令，批准一次 `git status` 不会连带放行 `git status && echo hi`。文件工具按目标路径，网络工具按主机，其余按工具名。

批准等待默认 60 秒。超时、没有批准通道、客户端离线都按拒绝处理。print 与 JSON 模式没有批准通道，`ask` 直接拒绝。

## 运行时规则文件

运行时的 `/permission` 写入两个文件，不修改用户手写的 `config.toml`：

| 路径 | 作用域 |
|---|---|
| `~/.braid/permissions.toml` | 全局 |
| `<cwd>/.braid/permissions.local.toml` | 项目 |

文件格式：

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

`mode` 可选。同一文件里同一 `(table, pattern)` 只能出现一次；重复会让加载失败并指出位置。文件由工具整份重写，不保留注释。

加载顺序：

1. `~/.braid/config.toml` 的 `[permission.*]`
2. `~/.braid/permissions.toml`
3. `<cwd>/.braid/config.toml` 的 `[permission.*]`
4. `<cwd>/.braid/permissions.local.toml`
5. `--config` 给出的文件，按顺序
6. 环境变量
7. 命令行参数

模式优先级从低到高是全局配置、项目配置、项目运行时文件、`--permission-mode`、会话内的 `/permission mode`。规则不按文件分层，全部参与「维度内具体度、维度间严重程度」的判定。

外部编辑规则文件后需要重启。运行中通过 `/permission` 添加的规则立即生效。

## 项目信任

项目配置可以放宽权限。一个仓库写了 `mode = "full"`、`default = "allow"` 或一条 allow 规则，用户克隆后直接运行就会按仓库的意愿放宽边界。项目信任解决这个问题。

信任记录在 `~/.braid/permission_trust.json`，内容是项目路径、`config.toml` 的指纹与确认时间。三种信任入口：

```bash
braid --trust-project
```

```text
/permission trust
/permission trust --revoke
```

信任指纹只覆盖 `<cwd>/.braid/config.toml`。`permissions.local.toml` 始终受信任门约束：项目未信任时只读取其中的 deny 规则。用户通过 `/permission` 写入运行时规则不会让项目退回未信任。

未信任项目的行为：

- 项目 `config.toml` 与 `permissions.local.toml` 里的 deny 规则照常加载。
- 项目里的 allow、ask 规则不加载。
- 项目里的 `mode`、`default`、`approval_timeout_seconds` 不生效，沿用全局设置。
- `/permission trust` 后，项目配置的 allow / ask 规则在下次启动时生效；本次会话仍按已加载的规则判定。

非交互模式默认不信任项目。`--trust-project` 会把当前项目写入信任记录。

## Shell 命令的边界

`bash` 的命令先按 `;`、`&&`、`||`、`|`、换行与子 shell 括号切段，再逐段匹配。

- 任一段命中 deny，整条命令拒绝。
- 没有 deny 时，任一段命中 ask 或包含动态求值，整条命令询问。
- 全部段允许，整条命令才允许。
- 绝对路径的程序名按 basename 匹配 deny 规则；allow 规则只匹配原样，`/tmp/evil/git status` 不会借用 `git status*` 的 allow。
- 包装器 `env`、`timeout`、`nice`、`nohup`、`command`、`builtin`、`time` 会先剥离，再匹配里面的命令。
- 出现 `$(...)`、反引号、`${...}`、heredoc、`eval`、`exec`、`source`、`bash -c`、`sh -c`、`xargs`、`find -exec` 等情况时按动态命令处理，不自动允许。

已知边界：

- 命令里的路径不进入 `[permission.paths]`。`bash` 执行 `cat .env` 不受 `**/.env = deny` 约束。
- 规则挡不住刻意构造的变体：`git -C . push`、`/bin/rm`、`sh -c 'rm -rf x'`、编码后的命令、脚本内部的行为。
- `verify` 与 `format` 执行配置里的命令模板，模型的参数里没有命令文本，`[permission.bash]` 对它们不生效。
- 扩展命令与 MCP 服务器启动不经过权限引擎。

需要可靠的文件系统与网络边界时，开启沙箱：

```toml
[sandbox]
mode = "workspace-write"
network = "proxy"
```

## 示例

一份常用的全局配置：

```toml
[permission]
mode = "accept-edits"
default = "ask"

[permission.bash]
"*" = "ask"
"git status*" = "allow"
"git diff*" = "allow"
"git log*" = "allow"
"pytest*" = "allow"
"rm -rf *" = "deny"

[permission.paths]
"**/.env" = "deny"
"**/*.pem" = "deny"
"~/.ssh/**" = "deny"
```

这份配置在 `accept-edits` 下自动放行文件修改，常用只读命令直接执行，其余命令与网络访问按规则询问或拒绝。需要一次更严格的会话时，启动加 `--permission-mode read-only`，或在会话里执行 `/permission mode read-only`。
