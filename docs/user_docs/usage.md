# Braid 使用指南

这份文档讲安装之后怎么配置凭证、怎么选模型、五种运行模式各自怎么用，以及常见问题。安装步骤见[安装指南](./installation.md)：一条 `make install` 就能装好，装完在新终端里直接敲 `braid`。手动装进虚拟环境的用户，把文中的 `braid` 换成 `.venv/bin/braid` 这样的完整路径即可。

## 配置凭证

内置目录只有 DeepSeek 与 OpenAI 两组条目。接真实模型要先给对应 provider 配好密钥。密钥来源按优先级排列：进程环境变量、系统钥匙串、配置文件里的静态值。

### 方式一：写入系统钥匙串

推荐这种方式。密钥存在 macOS 钥匙串、Windows 凭据管理器或 Linux Secret Service 里，不出现在 shell 历史和配置文件中。

```bash
braid auth login deepseek      # 终端提示时粘贴 Key，回车
braid auth status              # 查看每个 provider 的凭证来自哪里
braid auth logout deepseek     # 移除
```

脚本里要自动写入时，用 `--key-stdin` 从标准输入读一行：

```bash
printf '%s\n' '<你的 Key>' | braid auth login deepseek --key-stdin
```

### 方式二：环境变量

在当前 shell 里导出一次：

```bash
export DEEPSEEK_API_KEY='sk-...'
braid -p --model deepseek/deepseek-flash "用一句话解释什么是会话树"
```

只给一条命令用时，把赋值写在命令前面：

```bash
DEEPSEEK_API_KEY='sk-...' braid -p --model deepseek/deepseek-flash "你好"
```

产品层不提供 `--api-key` 参数，密钥一旦出现在命令行里就会被 `ps` 与 shell 历史记录。

### 查看可用性

```bash
braid models
```

输出会列出每个模型的上下文窗口、输出上限、思考档位、价格与是否可用，末尾写明凭证来源。密钥没配好的模型标为「不可用」并给出原因。加 `--refresh` 会从声明了 `discover = true` 的端点拉取最新清单。

## 选模型

`--model` 接受 `provider/id` 形式，例如 `deepseek/deepseek-flash`。也可以只写裸 id，Braid 在整份目录里查找，命中多家时报错，此时补一个 `--provider`。

默认模型可以用配置文件设，也可以写在环境变量 `BRAID_MODEL` 里。两者都没设时，从命令行参数和会话记录决定。配置优先级从低到高：

```text
内置默认值 → 全局配置 → 项目配置 → --config 指定的文件 → 环境变量 → 命令行参数
```

全局配置在 `~/.braid/config.toml`，项目配置在当前工作目录的 `.braid/config.toml`。`--config PATH` 可以重复，按给出顺序后者覆盖前者。设置 `BRAID_AGENT_DIR` 可以把整个全局目录搬到别处。

## 五种运行模式

### 交互会话

不带模式参数时进入交互会话。可以直接输入任务，也可以用 slash 命令管理会话。

```bash
braid                          # 开一个空会话
braid "把 README 的错别字修掉"   # 开会话时先执行这个任务
braid --repl                   # 显式指定交互模式
```

输入 `/help` 查看全部命令。常用的几组：

| 命令 | 用途 |
|---|---|
| `/model`、`/models` | 查看目录、切换模型、检查每个模型为什么可用或不可用 |
| `/status`、`/context` | 会话状态、上下文占用、累计用量与费用 |
| `/compact` | 手动压缩上下文，可带一句摘要侧重点 |
| `/resume`、`/clear`、`/branch` | 切换会话、开新会话、从某条消息分叉 |
| `/export` | 把对话导出成 Markdown |
| `/diff`、`/undo`、`/redo` | 查看文件改动、回退与重做 |
| `/permission`、`/sandbox` | 查看或管理权限规则与沙箱状态 |
| `/quit` | 退出会话 |

空闲时按 Ctrl+C 或 Ctrl+D 退出；回答生成中按 Ctrl+C 取消当前任务并保留已产生的内容。

有真实终端时默认进入全屏界面；`--tui` 显式要求全屏，`--simple` 强制行式 REPL。全屏界面把用户消息、思考、工具调用、结果与模型回答放进**一条可滚动的会话记录**，按时间顺序排列，风格类似 Claude Code：

- `❯` 你的消息
- `✻` 思考过程，单独成一张卡片：默认折叠显示末尾三行，`Ctrl+T` 展开全文
- `●` 工具调用，`⎿` 缩进显示结果摘要
- 模型回答正文，按 Markdown 渲染

回答里的标题、列表、表格与代码块按 Markdown 排版，代码块带语法高亮。流式生成过程中先按纯文本逐段追加，收到完整文本后切换成排版结果，避免未闭合的语法标记让版面抖动。

会话记录常驻且可滚动，回答生成期间仍接受按键；手动上滚后新输出不再自动拉回底部，按 PageDown 回到底部继续跟随。底部输入框用边框圈起并显示 `braid> ` 提示；输入 `/` 开头的命令会即时弹出补全候选。

任务执行期间，状态栏与输入框之间会出现一行执行标识：

```
⠹ 执行 bash · 12s · Ctrl+C 中断
```

前面的帧按每秒 10 帧转动，阶段文案随当前动作切换：`准备工作区`、`思考中`、`执行 <工具名>`、`生成回答`、`等待权限确认`、`等待回答`。耗时从回合开始累计，超过一分钟显示 `4m 07s`，超过一小时显示 `1h 02m`。回合结束这一行整行收起，不占高度。

| 按键 | 用途 |
|---|---|
| Ctrl+C | 生成中取消当前任务，空闲时退出；等待审批或回答时等同拒绝 / 取消 |
| Ctrl+D | 退出 |
| ↑ / ↓ | 补全、选择或审批浮层出现时切换高亮项，否则逐行滚动会话记录 |
| PageUp / PageDown | 翻页滚动会话记录；上滚后停止自动跟随 |
| Tab | 接受补全 / 确认选择 / 提问多选时勾选当前项 |
| Enter | 提交消息；浮层打开时确认高亮项 |
| Ctrl+E | 展开最近一次工具调用的参数与输出位置 |
| Ctrl+T | 展开或收起最近一次思考卡片 |
| Esc | 关闭浮层（保留已输入文本）；等待审批时等同拒绝，等待提问时等同取消 |

`/model`（或 `/models`）会弹出模型选择框：`↑↓` 切换高亮，当前模型标 `●`，按 Enter 切换并关闭，按 Esc 取消。补全与选择框都画在输入框上方，不遮挡正在输入的位置。

工具被权限规则判定为 `ask` 时，记录上方弹出权限请求框：`↑↓` 选择、`Enter` 确认，也可直接按 `y` 允许一次、`s` 在本会话内允许、`n` 拒绝。模型通过提问工具追问时同样用浮层显示选项，多选按 `Tab` 勾选，直接输入文字则作为补充回答。`/diff` 展示本次会话的文件改动，增删行按 diff 语法着色；`/help` 与 `/status` 以表格形式出现在记录里。`/resume`、`/compact` 在全屏界面只给出提示，完整能力在行式 REPL。

### 单发模式

`-p` 让程序处理一条提示后退出，适合脚本和管道。

```bash
braid -p "用一句话解释差分渲染"
printf '把这段 JSON 格式化：%s' "$payload" | braid -p
```

不给提示时从 stdin 读取。输出是最终回答，事件流细节不打印。

### JSON 事件流

`--mode json` 把每一步事件按 JSONL 写到 stdout，适合程序化消费。stdout 永远是协议通道，诊断信息走 stderr。

```bash
braid --mode json -p "讲一下会话树" > events.jsonl
```

事件按 `agent_start → turn_start → message_* → tool_execution_* → turn_end → agent_end` 的顺序发出。最后一条 `agent_settled` 带整段会话的累计用量，消费端不必自己累加每条消息。

### RPC 模式

`--mode rpc` 启动长驻进程，用 stdin/stdout 的 JSONL 协议驱动。每行一条命令，每行一条响应。

```bash
printf '%s\n' \
  '{"id":"1","type":"get_state"}' \
  '{"id":"2","type":"prompt","message":"你好"}' \
  | braid --mode rpc --no-session
```

`get_state` 返回模型、上下文占用、用量、费用、工具列表与计划状态。权限请求在这个模式下写成 `permission_request` 记录，客户端回一条 `permission_response` 继续。

### HTTP 服务

`braid serve` 启动一个长驻的 HTTP 服务，给编辑器、Web 前端与脚本用。默认监听
`127.0.0.1:4096`，接口定义在 `GET /openapi.json`。

```bash
braid serve --port 4096 --token local-dev --model deepseek/deepseek-flash
```

启动时 stdout 打一行 JSON，说明实际监听地址：

```json
{"type":"listening","url":"http://127.0.0.1:4096","host":"127.0.0.1","port":4096,"auth":"token"}
```

另开一个终端，用 SDK 发一句话：

```python
from braid_coding_agent.sdk import BraidClient

with BraidClient("http://127.0.0.1:4096", token="local-dev") as client:
    session = client.create_session(name="试试")
    print(client.run(session.id, "用一句话介绍这个仓库").text)
```

`GET /sessions/{id}/events` 是 SSE 事件流，与 `--mode json` 的事件同形，带序号，
断线可用 `Last-Event-ID` 补发。监听非本机地址时必须配置令牌，否则拒绝启动。完整
说明见 [HTTP 服务与 SDK](./braid-http-service-and-sdk.md)。

### 离线自检

没有密钥、没有网络时，用 faux provider 验证整条链路。先准备响应脚本 `reply.json`：

```json
{"provider":{"seed":0,"chunk_size":[4,4]},"script":[{"text":"安装验证通过。","stop_reason":"stop"}]}
```

然后：

```bash
braid -p --model faux/faux-1 --script ./reply.json --no-session "你好"
```

faux 模型必须有 `--script`，脚本文件要自己准备，安装包里不含示例脚本。输出 `安装验证通过。` 表示链路正常。

## 常用参数

| 参数 | 作用 |
|---|---|
| `--model provider/id` | 指定模型 |
| `--thinking LEVEL` | 思考档位：`off`、`minimal`、`low`、`medium`、`high`、`xhigh`、`max` |
| `--max-tokens N` | 单次回答的输出 token 上限 |
| `--max-turns N` | 单次任务的回合上限，默认 200 |
| `--no-retry`、`--max-retries N` | 关闭或调整自动重试，默认最多 3 次 |
| `--session PATH`、`--no-session` | 恢复指定会话、关闭会话落盘 |
| `--session-dir DIR` | 修改会话存放目录 |
| `--permission-mode MODE` | 运行模式：`read-only`、`plan`、`accept-edits`、`full` |
| `--trust-project` | 信任当前项目的权限配置，并写入项目信任记录 |
| `--sandbox MODE` | 沙箱：`off`、`network-only`、`workspace-write`、`read-only` |
| `--tools LIST` | 工具白名单，逗号分隔 |
| `--config PATH` | 额外配置文件，可重复 |
| `--cwd PATH` | 指定工作目录 |
| `--theme light\|dark` | 界面主题，非终端输出时自动退化为纯文本 |

完整清单用 `braid --help` 查看。

## 会话与文件改动

默认情况下每次会话都落盘，目录在 `~/.braid/sessions/` 下按工作目录归类。需要干净环境时用 `--no-session`。

Braid 有七个读写文件的内建工具：`read`、`write`、`edit`、`bash`、`grep`、`find`、`ls`，以及两个网络工具 `webfetch`、`websearch`。工具执行前经过权限引擎判定：

| 模式 | 行为 |
|---|---|
| `read-only` | 只放行读类工具与网络工具；网络工具仍按规则询问 |
| `plan` | 只读工具之外，另放行计划工具（`update_plan` / `question` / `submit_plan`）、`skill`、子代理、`plan.md` 的写入，以及经结构判定确认只读的命令 |
| `accept-edits` | 文件修改的兜底询问放行；显式 ask 与命令仍按规则 |
| `full` | 兜底询问放行；显式 ask 规则仍然询问 |

`plan` 权限模式与 `/plan` 是两件事：前者只回答"能不能写"，后者进入会话级的规划模式
（只读探索 → 提交计划 → 用户批准 → 开始实施），状态写进会话树。`/plan` 的用法见
[计划、规划模式与澄清工具](./plan-and-questions.md)。

判定分两层。同一维度内按规则的具体程度排序，最具体的一组里 deny 优先于 ask、ask 优先于 allow；维度之间按严重程度合并，工具、命令、路径、域名任意一组拒绝就是拒绝。`bash` 命令先按运算符切段，再逐段匹配，一段拒绝则整条拒绝。

`/permission` 查看模式、规则来源与最近判定，也可以切换模式、增删规则、信任项目：

```text
/permission
/permission show bash
/permission mode plan
/permission allow bash "git status*"
/permission deny paths "secrets/**"
/permission reset session
/permission trust
```

`/permissions` 是别名。运行时规则写在 `~/.braid/permissions.toml` 与 `<cwd>/.braid/permissions.local.toml`。项目配置默认未信任：项目里的 allow / ask 规则与 `mode` 不生效，只采用 deny 规则；`--trust-project` 或 `/permission trust` 打开。完整说明见 [权限与 `/permission`](./permissions.md)。

网络工具的目标主机由 `[permission.domains]` 判定，批准「本会话同类操作」之后，同一主机的后续抓取不再询问。`webfetch` 默认拒绝回环与私有网段（`[web] allow_private_hosts = true` 可以打开内网访问，链路本地地址永远拒绝），结果按 `<untrusted-content source="…">` 包裹。

文件改动由检查点兜住：每个用户回合记录前后两棵内容树，交互会话里用 `/diff` 查看改动、`/undo` 回退、`/redo` 重做。加 `--no-checkpoint` 会关掉这套能力。

沙箱决定「放行之后最多能做到什么」。`--sandbox workspace-write` 把写权限限制在工作区和临时目录，`--sandbox network-only` 按域名过滤网络出口。默认是 `off`。沙箱后端不可用时程序拒绝启动并给出安装说明，不会静默降级。

## 配置文件

配置文件用 TOML。下面这份示例覆盖模型、重试、权限、网络工具四组常用设置，存成 `~/.braid/config.toml` 或项目里的 `.braid/config.toml`：

```toml
config_version = 1
default_model = "deepseek/deepseek-flash"
default_thinking = "off"

[retry]
enabled = true
max_retries = 3
base_delay_ms = 2000
max_agent_delay_ms = 60000

[permission]
default = "ask"
mode = "full"

[permission.tools]
read = "allow"

[permission.bash]
"git status*" = "allow"
"rm -rf *" = "deny"

[permission.domains]
"*.internal.example" = "deny"
"docs.python.org" = "allow"

[web]
search_provider = "bing"
search_max_results = 5
fetch_max_chars = 20000
allow_private_hosts = false
```

接非内置端点时，在同一个文件里声明 provider 与模型：

```toml
[providers.local]
base_url = "http://127.0.0.1:8000/v1"
env_key = "LOCAL_API_KEY"

[models."local/qwen2.5-coder-32b"]
name = "Qwen2.5 Coder"
context_window = 32768
max_tokens = 4096
```

`context_window` 与 `max_tokens` 是必填项，分别用于上下文压缩阈值和请求体的输出上限。未知键、非法数字与缺失必填项都在启动时报错，消息带文件路径与键名。远端端点的密钥只走环境变量或系统钥匙串；配置里的静态 `api_key` 只接受 `127.0.0.1`、`localhost` 或 `::1` 这类本机地址。

顶部的 `config_version` 是文件格式版本。手写配置可以省略它：读取时程序按版本 0 处理并就地迁移，磁盘上的文件不动。要把迁移结果写回磁盘、保留注释并留一份 `.bak`，运行：

```bash
braid config migrate
braid config path        # 看程序实际读哪几份文件、各自什么版本
braid config init        # 需要一份带注释的模板时
```

MCP 服务器写在 `~/.braid/mcp.json` 或 `<工作目录>/.braid/mcp.json`，形状是其它 MCP 客户端共用的 `mcpServers` 对象。本地服务器用 `command`，远程服务器用 `url`：

```json
{
  "mcpServers": {
    "fake": { "command": "python", "args": ["server.py"], "timeout": 60 },
    "issue-tracker": {
      "type": "http",
      "url": "https://mcp.example.com/mcp",
      "headers": { "X-Tenant": "${TENANT_ID}" },
      "oauth": { "scopes": ["issues.read"] }
    }
  }
}
```

服务器声明的工具以 `mcp__<服务器>__<工具>` 出现在模型面前。首次连接会做风险确认，`--trust-mcp` 跳过确认。非回环地址必须用 `https`。远程服务器的授权与令牌由子命令管理：

```bash
braid mcp status              # 传输、信任与令牌状态
braid mcp login issue-tracker # 浏览器授权一次（--no-browser 只打印地址）
braid mcp logout issue-tracker
```

## 自检与升级

装好之后、改完配置之后、或者报错不知道从哪查起时，先跑自检：

```bash
braid doctor
braid doctor --json          # 脚本用，输出同一份结论
```

它按固定顺序检查 Python 版本、安装方式与命令入口、全局与项目配置（含版本）、每个 provider 的凭证来源、默认模型、沙箱后端、MCP 服务器、会话目录与终端能力。`fail` 让退出码变成 1，`warn` 只提示不失败。自检不联网、不发模型请求。

```bash
braid upgrade --check        # 当前版本与索引里的最新版本
braid upgrade                # 询问后升级
```

升级只装 `uv tool` 那一份；`uv run braid` 的源码安装会被拒绝，那种情况用 `git pull` 加 `uv sync`。完整说明见[安装指南](./installation.md)的「升级」一节。

## 故障排查

| 现象 | 原因与处理 |
|---|---|
| `braid: command not found` | 虚拟环境未激活，用完整路径或先激活 |
| 模型显示「不可用」 | 运行 `braid models` 查看原因，按提示配密钥 |
| 提示 `faux 模型需要 --script` | faux 模式必须给响应脚本，真实端点改用 `--model <provider>/<模型>` |
| 配置报错带字段路径 | 字段名拼错或必填项缺失，按消息改配置文件 |
| 权限请求在 `-p` 下直接拒绝 | 非交互模式没有批准通道，改用交互会话或用 `--permission-mode` 调整 |
| 沙箱启动失败 | 系统缺少 `sandbox-exec` 或 `bubblewrap`，按提示安装，或保留默认 `off` |
| 会话文件被占用 | 另一个进程正写同一个会话，等它结束或换 `--session-dir` |
| 输出是纯文本没有颜色 | `NO_COLOR` 已设置或 stdout 不是终端，这是预期行为 |
| 不知道哪一项没配好 | 先跑 `braid doctor`，它会把缺失的凭证、沙箱后端与配置问题逐条列出来 |
| 改完配置没生效 | `braid config path` 看程序读的是哪几份文件；项目配置会覆盖全局配置 |
| `braid config path` 显示配置需要迁移 | 读取时已就地迁移，磁盘上的文件还是旧格式 | `braid config migrate` 写回磁盘（保留注释，另存 `.bak`） |

真实模型调用按 token 计费。控制成本用 `--max-tokens` 限制单次输出、`--max-turns` 限制回合数，必要时加 `--no-retry`。
