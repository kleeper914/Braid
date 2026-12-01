# Braid

基于 Python 的 Agent Harness 客户端工具。Braid 连接 OpenAI 兼容的模型端点，把流式响应、工具调用、会话持久化、上下文压缩与终端交互组装成一条可运行的 Agent 循环，同时提供 Python API、命令行、JSON 事件通道与 stdin/stdout RPC。

重构计划与缺陷修复计划已全部完成，离线测试与静态检查由 `make verify` 统一执行。后续能力按 [成熟 Agent Harness 开发计划](./plan/2026-10-30-maturity-roadmap.md) 推进。

## 功能现状

| 能力 | 说明 |
|---|---|
| 流式对话 | 三套协议统一成一套事件：OpenAI 兼容端点（DeepSeek / OpenAI / Qwen / Moonshot / vLLM 等）的 `/chat/completions`、OpenAI `/responses`、Anthropic `/v1/messages`；text / thinking / toolCall 三类内容走同一条流，思考签名原样回传 |
| 提示词缓存 | 前缀稳定（补丁以追加消息进转录），OpenAI 兼容端点由服务端自动命中；Anthropic 用 `cache_breakpoints` 在工具、系统提示词与最后一条消息上放 `cache_control`，一次性请求（摘要、`braid init` 草稿）显式关断点；`/status` 显示缓存读/写与命中率 |
| 工具闭环 | 助手发起工具调用 → 参数校验 → 执行（可并发）→ 结果消息回传 → 下一回合；失败一律变 `is_error` 结果，不把异常抛穿循环 |
| 内建编码工具 | `read` / `write` / `edit`（diff/patch）/ `bash`（进程组）/ `grep` / `find` / `ls`，遵守 `.gitignore`，同路径修改串行；`edit` 严格按 UTF-8 解码、可传 `encoding` 改写 GBK 等文件，非 UTF-8 与含 NUL 的文件拒绝写入；大输出的完整内容按会话落盘（每会话留 20 个、7 天后清扫） |
| 计划与提问 | `update_plan` 把多步骤任务变成步骤表（存会话树、活过压缩、不占模型上下文），`plan_update` 事件驱动界面进度；`/plan` 进入会话级规划模式（只读探索 → `submit_plan` 提交计划 → 用户批准后开始实施），状态写会话树、`plan_mode` 事件驱动界面；`question` 在歧义处向用户发起结构化提问（选项 / 多选 / 补充文本），取消按 `is_error` 收尾并提示模型采用默认假设 |
| 有状态 Agent | 长期持有转录，支持 `steer`（运行中插入）、`follow_up`（停下接着跑）、`abort`、订阅事件 |
| 会话树 | 追加式 JSONL 树：分支、fork/clone、context_edit、跨版本迁移、按路径恢复；每个会话文件由 `<文件>.lock` 独占锁保护，第二个写入者直接报错 |
| 上下文压缩 | token 预算、安全切点（不落 toolResult）、LLM 摘要、压缩后重建转录 |
| 状态呈现 | `/status` 给出上下文占用、压缩触发线、剩余空间、累计用量、费用与缓存命中率；`/context` 把上下文拆成系统提示词、项目规则、工具、技能、MCP、子代理、压缩摘要与对话消息；`/statusline` 选择 TTY 状态行字段；`get_state` 四组字段、`agent_settled.usage`、接近阈值时的 `context_warning` 事件 |
| 失败恢复 | CLI 默认对瞬时错误自动退避重试（3 次、2 秒起、60 秒封顶），`--no-retry` / `--max-retries N` 与 `[retry]` 配置可调整；配额、账单与认证错误快速失败，上下文溢出自动触发压缩 |
| 长任务护栏 | 回合上限（默认 200）、请求预算、连续相同工具调用拦截；三者都发 `loop_guard_triggered` 说明卡在哪一步 |
| 完成证据 | 改了文件却没跑验证命令时追问模型一次；最终回答随 `completion_evidence` 事件标记「未验证」 |
| 命令行四通道 | 无参数默认交互（slash 命令）/ `-p` 非交互单发 / `--mode json` 事件流 / `--mode rpc` 长驻协议；`SIGTERM` / `SIGHUP` 会取消在跑的 run、写完会话再退出（143 / 129）；管道读端关闭时安静退出（141） |
| 扩展机制 | 7 类钩子（提示词补丁、工具拦截、上下文注入等）与 Python 扩展文件装载 |
| MCP 客户端 | JSON-RPC 2.0、initialize 握手、Tools / Resources / Prompts 发现、超时 / 取消 / 进程组清理；四种传输（stdio、Streamable HTTP、旧版 HTTP+SSE、WebSocket）、OAuth、`tools/list_changed` 动态刷新、延迟加载与工具目录、配置驱动的命令行接入（`mcp__<服务器>__<工具>`、`/mcp`、`mcp_status`、`braid mcp add / list / get / remove / login / logout`） |
| 网络工具 | `webfetch` 抓取 URL 并转成文本（每跳重定向重新校验主机、拒绝回环与链路本地地址、TTL + LRU 缓存）；`websearch` 按配置选来源（`bing` 免密钥，`tavily` / `brave` 走各自的 Key）；两者受 `[permission.domains]` 约束，结果包在 `<untrusted-content>` 里 |
| 安装与自检 | 一键安装脚本把 `braid` 放进 `~/.local/bin`；`braid doctor` 逐项检查 Python、配置版本、凭证来源、沙箱后端、MCP 服务器、会话目录与终端（`--json` 给脚本用）；`braid upgrade` 查包索引、核对 Python 依赖、确认后 `uv tool install`；`braid config init/path/migrate` 管理配置模板与旧版本迁移 |
| 终端界面 | 全屏 TUI：prompt_toolkit 负责布局、按键、补全与浮层，Rich 负责 Markdown、代码高亮、Diff、Panel 与进度条；agent 回合作后台任务，alternate screen、跟随末尾与审批浮层齐备。`braid_tui` 仍作为独立的零依赖差分渲染库提供 |

## 快速开始

环境要求：[`uv`](https://docs.astral.sh/uv/) ≥ 0.11，Python 3.12（`.python-version` 已指定，uv 会自动准备）。

```bash
uv sync          # 安装全部成员包（可编辑）与开发工具链
make verify      # lint + 格式 + 类型 + 全部离线测试
```

`uv sync` 之后会生成 `braid` 命令，也可以继续用 `uv run python -m braid_coding_agent.cli` 启动。装完或改完配置后跑一次 `uv run braid doctor`，它会逐项报告 Python 版本、配置文件、凭证来源、沙箱后端与 MCP 服务器的状态。

### 本地产物安装

不安装工作区、只拿构建产物时，先构建五个包，再在干净环境里从 `dist/` 一次性安装齐：

```bash
export PATH="$HOME/.local/bin:$PATH"   # uv 不在默认 PATH 的机器上需要先加
make dist                              # 五个包各出一个 wheel 与一个 sdist，放在 dist/
python3 -m venv demo-venv
demo-venv/bin/python -m pip install --find-links dist/ "braid-coding-agent==0.1.0"
demo-venv/bin/braid --version          # 输出 braid 0.1.0
```

五个成员包版本一致、同批构建，内部依赖声明了同版本区间约束，`pip` 靠 `--find-links dist/` 在本目录里解析出 `braid-ai`、`braid-agent`、`braid-mcp`。安装缺少任意一个 wheel 都会解析失败，分发时要带上 `dist/` 里全部五个 wheel。仓库自带 `make smoke`，会在 `.scratch/smoke-venv` 建干净环境、离线安装并运行一次 faux 单发验证。

这一步产出的是本地可安装产物。发布到 PyPI 之前还要核查 `braid-ai` 等包名是否已被占用，并配置上传凭证。

### 零 Key 离线跑通

faux Provider 是脚本化的假模型，整条链路不需要网络：

```bash
# 交互式 REPL（管道 stdin 时逐行驱动，真实终端里可直接对话）
uv run braid --repl --model faux/faux-1 \
    --script fixtures/scripts/hello.json --no-session

# RPC 模式：一行一条 JSON 命令
printf '%s\n' '{"id":"1","type":"get_state"}' '{"id":"2","type":"prompt","message":"你好"}' \
  | uv run braid --mode rpc --model faux/faux-1 \
      --script fixtures/scripts/hello.json --no-session
```

每个切片还有一条离线演示，例如：

```bash
uv run python examples/s06_tool_loop.py   # 工具闭环与三种失败路径
uv run python examples/s20_tui.py         # 差分渲染六幕演示
```

### 接真实模型

复制 `.env.example` 为 `.env` 填入 Key（DeepSeek / OpenAI 任一即可），凭证由 `uv run --env-file .env` 注入进程环境：

```bash
# 单发模式问一个问题（流式输出到终端）
uv run --env-file .env braid -p \
    --model deepseek/deepseek-flash "用一句话解释什么是差分渲染"

# 拉一次端点自己的模型清单，再进交互模式用 /models 看
uv run --env-file .env braid --repl --refresh-models
```

内置目录只有 DeepSeek 与 OpenAI 两组核对过官方文档的条目。接别的端点（Qwen、Moonshot、本地 vLLM 等）在 `~/.braid/config.toml`、`<仓库>/.braid/config.toml` 或 `--config PATH` 指的文件里声明，不用改代码：

```toml
default_model = "local/qwen2.5-coder-32b"   # 顶层；没写就按命令行与会话记录决定
default_thinking = "off"

[providers.local]
base_url = "http://127.0.0.1:8000/v1"       # 免密端点省掉 env_key
env_key = "LOCAL_API_KEY"                   # 有环境变量就读它
discover = true                             # 允许 --refresh-models 拉它的 /models

[models."local/qwen2.5-coder-32b"]
name = "Qwen2.5 Coder"
context_window = 32768                       # 必填：压缩阈值按它算
max_tokens = 4096                            # 必填：请求体的输出上限
reasoning = true
thinking_levels = ["off", "low", "high"]     # 端点真正接受的档位
cost_input = 0.15                            # 美元 / 百万 token，只影响显示
cost_output = 0.6
```

`[providers.X]` 只描述怎么连上端点，`[models."provider/id"]` 描述这个模型有多能打。模型独立成表是因为覆盖只发生在模型这一层：项目配置想把 `max_tokens` 调小，不必再抄一遍 `base_url` 与其余六个字段。

优先级从低到高：内置默认值 → 全局配置 → 项目配置 → `--config`（可重复）→ 环境变量（`BRAID_MODEL`、`BRAID_THINKING`、`BRAID_RETRY_*`、`BRAID_COMPACTION_*`）→ 命令行参数。未知键、非法数字与缺失的必填项都在启动时报错，消息带文件路径与键名。

`braid models` 是目录的非交互入口，`braid models --refresh` 顺带刷端点清单；`/models` 在 REPL 里打同一份视图（上下文窗口、输出上限、输入能力、思考档位、价格、当前选中项与不可用原因）。`--model` 可以写 `provider/id`，也可以只写裸 id（在整份目录里找，命中多家就报错）。`--refresh-models` 拉到的条目在目录里带「端点刷新」，缓存落在 `~/.braid/models-cache.json`，下次启动离线复用。

密钥有三层来源：环境变量（`uv run --env-file .env`）、系统钥匙串、配置里的静态 `api_key`（只允许本机端点）。写钥匙串不用改配置文件：

```bash
braid auth login deepseek     # 从终端读一次 Key，写进 macOS Keychain / Windows 凭据管理器 / Linux Secret Service
braid auth status             # 每个 provider 的凭证从哪来
braid auth logout deepseek    # 删除
```

环境变量里没有同名值时，解析会落到钥匙串。产品层不提供 `--api-key`：它会出现在 `ps` 与 shell 历史里。

同一份 `config.toml` 还管自动重试与压缩。CLI 默认对 503、429 这类瞬时错误以及断流故障退避重试 3 次（2 秒起，逐次翻倍，封顶 60 秒）；配额和账单这类账户级错误直接交给用户，认证错误与上下文溢出也一样。

```toml
[retry]
enabled = true
max_retries = 3
base_delay_ms = 2000
max_agent_delay_ms = 60000

[compaction]
enabled = true          # 关掉只影响自动压缩，手动 /compact 仍然可用
reserve_tokens = 16384  # 触发线 = 上下文窗口 - 这个数
keep_recent_tokens = 20000

[statusline]
# 底部状态行显示哪些字段，顺序即显示顺序。项目配置里的这份清单整体替换全局值。
fields = ["model", "context-used", "cost", "tools", "permission", "plan", "background"]
```

全局文件先读，项目文件按字段覆盖，命令行 `--no-retry` 与 `--max-retries N` 最后生效。`[statusline]` 的 `fields` 例外，项目清单整体替换全局清单。编程调用方直接构造 `AgentSession` 时默认不重试，需要显式传 `RetryPolicy`。

同一份 `config.toml` 的 `[permission]` 表描述工具执行前的判定规则。`--permission-mode` 覆盖配置里的 `mode`，命令行优先级仍高于文件。

```toml
[permission]
default = "ask"
mode = "full"
approval_timeout_seconds = 60

[permission.tools]
read = "allow"

[permission.bash]
"*" = "ask"
"git status*" = "allow"
"rm -rf *" = "deny"

[permission.paths]
"~/.ssh/**" = "deny"
"**/.env" = "deny"
```

| 模式 | 行为 |
|---|---|
| `read-only` | 只放行 `read` / `grep` / `find` / `ls` 与网络工具，其余工具直接拒绝 |
| `plan` | 只读工具之外，另放行计划工具（`update_plan` / `question` / `submit_plan`）、`skill`、子代理、`plan.md` 的写入，以及经结构判定确认只读的命令 |
| `accept-edits` | 文件修改的兜底询问放行；显式 ask 与命令仍按规则 |
| `full` | 兜底询问放行；显式 ask 规则仍然询问 |

三张规则表（`tools` / `bash` / `paths`）与网络域名表（`domains`）按键合并。判定分两层：同一维度内按具体度排序，最具体的一组里 `deny` 优先于 `ask`、`ask` 优先于 `allow`；维度之间按严重程度合并，任意一组拒绝就是拒绝。凭证文件（`.env`、`*.pem`、`~/.ssh/**` 等）与 `rm -rf *` 有内置拒绝规则。返回 `ask` 时，REPL 在终端询问「一次 / 本会话 / 写入项目规则 / 拒绝」，RPC 写出 `permission_request` 记录并等待 `permission_response` 命令；print 模式与客户端离线时按拒绝处理。

`/permission` 查看模式、规则来源与最近判定，并管理规则：

```text
/permission
/permission show bash
/permission mode plan
/permission allow bash "git status*"
/permission deny paths "secrets/**"
/permission reset session
/permission trust
```

`/permissions` 是别名，旧的 `/permissions reset` 仍然可用。运行时规则写在 `~/.braid/permissions.toml` 与 `<cwd>/.braid/permissions.local.toml`，不改手写的 `config.toml`。项目配置默认未信任：项目里的 allow / ask 规则与 `mode` 不生效，只采用 deny 规则；`--trust-project` 或 `/permission trust` 打开。完整说明见 [权限与 `/permission`](./docs/user_docs/permissions.md)。

`BRAID_AGENT_DIR` 可以把整个全局目录搬走。MCP 服务器写在 `~/.braid/mcp.json`（全局）与 `<cwd>/.braid/mcp.json`（项目），形状是其它 MCP 客户端共用的 `mcpServers` 对象。本地服务器用 `command`，远程服务器用 `url`：

```json
{
  "mcpServers": {
    "fake": { "command": "python", "args": ["fixtures/mcp/fake_server.py"], "timeout": 60 },
    "issue-tracker": {
      "type": "http",
      "url": "https://mcp.example.com/mcp",
      "headers": { "X-Tenant": "${TENANT_ID}" },
      "oauth": { "scopes": ["issues.read"] }
    }
  }
}
```

服务器声明的工具以 `mcp__<服务器>__<工具>` 出现在模型面前，进程退出（`session_shutdown`）时子进程一起关掉，远程会话则发 `DELETE` 结束。服务端发 `notifications/tools/list_changed` 时工具表跟着刷新，下一回合的声明差异会告诉模型哪个工具没了。远程传输支持 `http`、`sse` 与 `ws`；非回环地址必须使用 `https` 或 `wss`，明文连接只允许回环地址。默认使用延迟加载，完整工具 Schema 留在本地目录里，模型通过 `mcp_search_tools` 与 `mcp_load_tool` 按需载入。

远程服务器的 OAuth 走标准发现链（受保护资源元数据 → 授权服务器元数据 → 动态注册 → 授权码 + PKCE），令牌存在 `~/.braid/mcp_oauth.json`（权限 0600），过期前 60 秒自动刷新：

```bash
braid mcp list                # 传输、信任与令牌状态
braid mcp login issue-tracker # 浏览器授权一次（--no-browser 只打印地址）
braid mcp logout issue-tracker
```

## 命令行

```text
braid                    开启交互会话
braid "任务"             开启交互会话，启动时先执行任务
braid -p                 非交互式启动，任务从 stdin 读取
braid -p "任务"          非交互式执行任务，输出后退出
braid models             列出模型目录、价格与凭证来源（--refresh 顺带刷端点清单）
braid auth status        查看凭证来源（login / logout 见 braid auth --help）
braid mcp list           查看 MCP 服务器的传输、信任与令牌状态（add / get / remove / login / logout 见 braid mcp --help）
braid [options] [--] [@files...] [message...]

  -p, --print            非交互式单发：处理完提示就退出；不给提示时读 stdin
  --repl                 交互模式（显式指定；与 -p / --mode 互斥）
  --mode text|json|rpc   显式输出模式（text=单发最终回答；json=事件 JSONL；rpc=长驻协议）
  --model provider/id    模型（provider/id 或裸 id；目录见 ~/.braid/config.toml）
  --provider NAME        提供商名（配合裸模型 id）
  --thinking LEVEL       off/minimal/low/medium/high/xhigh/max
  --max-tokens N         单次回答的输出 token 上限（默认取模型目录值）
  --max-turns N          单次 run 的回合上限（默认 200；超限以错误结束，写明用了几回合）
  --no-retry             关闭自动重试（默认开启，最多 3 次）
  --max-retries N        自动重试次数上限（默认 3，0 等于关闭）
  --config PATH          额外配置文件（可重复，按给出顺序后者覆盖前者）
  --session PATH         恢复指定会话文件（默认目录 ~/.braid/sessions/）
  -c, --continue         续接当前目录最近活动的会话
  --no-session           不落盘
  --tools LIST           工具白名单（默认全部十二个内建工具；可写 mcp__<服务器>__<工具>）
  --extension PATH       加载 Python 扩展文件（可重复）
  --mcp NAME             只启用指定的 MCP 服务器（配置文件里定义，可重复）
  --no-mcp               不连接任何 MCP 服务器
  --no-checkpoint        不记录文件快照（/undo、/redo 与会话 diff 不可用）
  --refresh-models       拉取 discover 端点的模型清单并写入缓存
  --theme light|dark     界面主题（默认 light；NO_COLOR 或非 TTY 输出纯文本）
  --script PATH          faux 响应脚本（testing-only）
```

不给 `-p`、`--repl`、`--mode` 时默认进入交互会话；显式给出 `--mode text` 仍保持单发语义。

REPL 内命令分两组。可用命令：`/help` `/model` `/models` `/mcp` `/status` `/context` `/statusline` `/init` `/compact` `/resume` `/clear` `/quit` `/branch` `/rewind` `/export` `/effort` `/plan` `/diff` `/undo` `/redo` `/commit` `/worktree` `/git` `/hooks` `/permission` `/sandbox`（别名 `?` `h` `q` `exit` `new` `ctx`；`/permissions` 是 `/permission` 的别名）。`/models` 列出目录与每个模型的可用性，`/model <provider/id>` 切换；`/context` 给出上下文明细与压缩余量，`/statusline [字段,...|reset]` 查看或修改底部状态行字段；`/resume` 不带参数列出最近 10 份会话（显示名、最后活动时间与条数），`/resume <序号>` 或 `/resume <路径>` 切换；`/branch` 从当前会话的某条消息开新会话，`/rewind` 回退到某一轮提问之前（`--conversation` 只退对话、`--files` 只恢复文件、`--all` 两个都退，不给范围会先列出影响再问一次），`/export [路径]` 把对话导出为 Markdown，`/effort [级别]` 设置推理强度，`/plan` 进入规划模式（只读探索 → `submit_plan` 提交计划 → 用户批准后开始实施；`/plan show` 看计划与步骤表，`/plan approve` 批准，`/plan off` 退出，状态行显示模式），`/diff` 列出本次会话改过的文件与 diff（`/diff --git` 退回工作树的 `git diff`），`/undo` 与 `/redo` 按用户回合回退与重做文件改动，`/commit` 确认后提交当前仓库，`/worktree` 与 `/git` 管工作树、分支与历史，`/hooks` 列出已装载扩展钩子与支持的事件，`/permission` 查看与管理权限模式、规则与项目信任，`/sandbox` 列出沙箱后端与最近的网络拒绝。在行首输入 `/` 会显示命令候选，按 Tab 把候选的命令名写入输入行；方向键与 Shift+Tab 在候选之间移动。

预留接口（只保留指令入口，未实现执行能力）：`/memory` `/btw` `/review` `/plugin`。执行时给出对应依赖说明，逐条记录见 `docs/refactor/`。全屏 TUI 的 `/sessions` 是会话选择框（↑↓ 选、Enter 切换），`/rewind` 是回退清单（↑↓ 选一轮、Enter 确认、Esc 取消，确认后再用提问浮层选回退范围）。`/status` 显示全部状态（含工作区与检查点计数），`/context` 显示上下文明细与压缩余量，`/statusline` 修改后立即刷新底部状态行。进程契约：stdout 永远是协议通道，诊断走 stderr；`SIGINT` 取消当前 run（退出码 130）。

交互终端用 `--theme light|dark` 切换主题，默认 `light`。TTY 下启动时显示会话卡，`/help` 等命令输出按显示宽度排成两列，底部状态行原地刷新，字段与顺序由 `[statusline]` 或 `/statusline` 决定，包含 `context-used` 时画进度条；`NO_COLOR` 或非 TTY 时全部退化为纯文本行，事件顺序与管道输出保持不变。实现见 `docs/refactor/2026-11-13-tui-integration.md`。

RPC `get_state` 在原有字段之外返回 `usage`、`context`、`cost`、`tools`、`plan`、`planMode` 六组；`--mode json` 的 `agent_settled` 带整段会话的累计 `usage`，客户端不必自己累加 `message_end`。模型调用 `update_plan` 会发出 `plan_update` 事件，规划模式的变化发出 `plan_mode` 事件（进入 / 提交 / 批准 / 退出）；`{"type":"plan","action":"enter|approve|leave"}` 是客户端侧的显式动作；`question` 工具在 RPC 与 REPL 里走 `question_request` / `question_response` 配对（`--mode json` 下没有交互通道，按取消收尾）。

## Python API

三种接入深度对应三个包。

**① 直接用 Provider 流**（`braid_ai` 层）：

```python
import asyncio
from braid_ai import (
    Model, ModelCost, OpenAICompatConfig, OpenAICompatProvider,
    SimpleStreamOptions, TranscriptContext, UserMessage, TextDeltaEvent,
)

model = Model(id="deepseek-flash", name="DeepSeek V4.1 Flash", api="openai-completions",
              provider="deepseek", base_url="https://api.deepseek.com/v1",
              context_window=1_048_576, max_tokens=393_216,
              cost=ModelCost(input=0.15, output=0.6))
provider = OpenAICompatProvider(OpenAICompatConfig(base_url=model.base_url))

async def main() -> None:
    stream = provider.stream(
        model,
        TranscriptContext(messages=[UserMessage(timestamp=0, content="你好")]),
        SimpleStreamOptions(max_tokens=512),
    )
    async for event in stream:
        if isinstance(event, TextDeltaEvent):
            print(event.delta, end="", flush=True)
    message = await stream.result()

asyncio.run(main())
```

**② 有状态 Agent**（`braid_agent` 层，工具 + 队列 + 取消）：

```python
import asyncio

from braid_agent import Agent
from braid_ai import (
    Model, Models, OpenAICompatConfig, OpenAICompatProvider,
    SimpleStreamOptions, SystemMessage,
)

provider = OpenAICompatProvider(
    OpenAICompatConfig(base_url=model.base_url),
    provider_id=model.provider,
    env_keys=("DEEPSEEK_API_KEY",),
    models=(model,),
)
models = Models()
models.set_provider(provider)

agent = Agent(
    stream_fn=models.stream,
    model=model,
    messages=[SystemMessage(timestamp=0, content="你是一个编码助手。")],
    tools=[...],
    stream_options=SimpleStreamOptions(max_tokens=8192),
)
agent.subscribe(lambda event: print(type(event).__name__))

async def main() -> None:
    await agent.prompt("把 README 里的错别字修掉")
    await agent.wait_for_idle()

asyncio.run(main())
```

**③ AgentSession**（`braid_coding_agent` 层，产品级编排）：会话落盘、恢复、换模型、压缩、扩展运行时。命令行就是它的驱动器；编程接入见 `braid_coding_agent.session`，用法示例见 `examples/s12_session.py`。

## 架构

五个包按依赖方向自底向上分层，`braid_mcp` 与 `braid_tui` 独立于内核。

```mermaid
flowchart TD
    CLI["命令行：print / json / rpc / repl"] --> SESSION["AgentSession：生命周期、持久化、压缩、扩展"]
    SESSION --> AGENT["Agent：转录、steering / follow-up 队列、订阅、abort"]
    AGENT --> LOOP["Agent Loop：请求准备 → 流式响应 → 工具 → 下一回合"]
    LOOP --> MODELS["Models / Provider：注册、凭证、请求归一化、事件协议"]
    SESSION -.-> TREE["会话树 / 工具 / 压缩 / 扩展 / MCP"]
    TUI["braid_tui：独立差分渲染库"] -.-> CLI
    UI["Rich + prompt_toolkit：CLI 全屏界面"] -.-> CLI
```

依赖是严格单向的：`braid_ai ← braid_agent ← braid_coding_agent ← CLI`。工具依赖 `Operations` 协议而非真实文件系统，SSH 或容器实现可以替换进入。子进程导入边界测试钉住了 `braid_mcp`、`braid_tui` 的独立性。

一次请求的完整链路：

```mermaid
flowchart LR
    A["用户输入"] --> B["AgentSession.prompt：user 消息先落盘"]
    B --> C["Agent.run：transform_context → convert_to_llm"]
    C --> D["Provider 请求：text / thinking / toolCall 事件"]
    D --> E["assistant 消息完成，写入转录"]
    E --> F["工具预检：查找 → Schema 校验 → before_tool_call"]
    F --> G["并发执行，结果按 assistant 源顺序写成 toolResult"]
    G --> H{"还有工具结果 / steering / follow-up？"}
    H -->|是| C
    H -->|否| I["agent_end → 持久化 → agent_settled"]
```

事件流是整个 Harness 的中枢，核心决策有五条：

1. **失败是数据。** Provider 的 HTTP 错误、SSE 中断、缺 finish_reason、工具异常、参数校验失败全部编码成 `ErrorEvent` 或 `is_error` 结果进流，不抛异常。调用方永远面对「流会正常结束」这个不变量；唯一的异常是「没有运行中的事件循环」。
2. **事件顺序是契约。** 每个切片的事件序列用 golden fixture（`fixtures/events/`、`fixtures/traces/`）锁住：UI、JSON 模式、RPC、测试消费的是同一套顺序，内部实现可以换，顺序不能变。
3. **取消是数据。** `CancelToken` 是只读标志位，顺着调用链传下去；取消后消息以 `stop_reason="aborted"` 收尾，已产生的部分内容保留在转录里。
4. **两层协议、一次归一。** Provider 层（`AssistantMessageEvent`）按 `start → 各内容块的 start/delta/end → done | error` 归一化不同端点的线上格式；Agent 层（`AgentEvent`）按 `agent_start → turn_start → message_* → tool_execution_* → turn_end → … → agent_end` 供 UI 与 RPC 消费。
5. **事件流可等待。** `stream.result()` 返回最终 `AssistantMessage`（含 usage 与成本），不必自己从事件里拼装。

其余几条设计约束：转录是事实来源，模型看到的内容由 active 分支上的消息与系统消息重放决定；工具执行并发、结果按源顺序写回，保证重放稳定；会话是带父指针的追加式 JSONL 树，分支与 fork 零拷贝；凭证链按「显式传入 > 进程环境 > 配置文件」解析，每次请求前重新取值；扩展钩子与 MCP 适配从边缘接入，内核对它们一无所知。

### 包一览

| 包 | 职责 | 依赖 |
|---|---|---|
| `braid-ai` | 模型边界：消息协议与 wire 映射、事件流（含消费者退出时的关闭）、faux / OpenAI 兼容 / OpenAI Responses / Anthropic Messages 四个 Provider、模型注册与凭证解析链、重试与溢出分类、工具参数校验 | 无内部依赖 |
| `braid-agent` | Agent 内核：回合状态机、工具闭环（预检 / 并发 / 钩子）、有状态 Agent（订阅、steer / follow_up / abort / wait_for_idle） | braid-ai |
| `braid-coding-agent` | 产品组装：JSONL 会话树、七个编码工具、两个网络工具、`lsp` / `verify` / `format`、系统提示词分节、AgentSession、命令行四模式、上下文压缩、扩展运行时、MCP 接入 | braid-ai, braid-agent, braid-mcp |
| `braid-mcp` | MCP 客户端：JSON-RPC 2.0、握手、工具 / 资源 / 提示词发现、stdio、Streamable HTTP、HTTP+SSE 与 WebSocket 传输、OAuth 令牌链、结果到 LLM 内容块的映射 | braid-ai |
| `braid-tui` | 差分渲染终端 UI：宽度 / 换行 / 截断（ANSI 感知）、行 diff 渲染器、Text / Input / Loader / ScrollView / Container | 无（纯标准库） |

## 开发计划

后续切片集中在配置、安全边界、任务规划、外部能力、交互与分发，完整验收场景与依赖顺序见 [开发计划](./plan/2026-10-30-maturity-roadmap.md)。

| 切片 | 目标 |
|---|---|
| S34 / S35（已完成） | 配置层级、模型目录、项目规则与 `/init` |
| S36 / S37 / S38（已完成） | 权限引擎与运行模式、操作系统沙箱与网络边界、检查点与撤销 |
| S39（已完成）/ S40（已完成） | 计划与任务清单、澄清工具；子代理与工作树 |
| S41（已完成）/ S42（已完成）/ S43（已完成） | MCP 与网络工具完整接入；Skills 发现与加载；LSP、格式化与验证闭环 |
| S44（已完成）/ S45（已完成） | TUI 产品化、HTTP 服务与 Python SDK |
| S46（已完成）/ S48（已完成）/ S47 | 可观测性与审计、安装入口与发布；行为评测集 |

开发约束：每个切片保持最小可验证范围，先补测试再改实现；涉及协议字段的改动先更新契约测试与行为差异台账，再改 wire 映射；新增依赖说明用途，配置读取优先使用标准库 `tomllib`；外部命令、网络请求与 MCP 调用必须可取消、可超时、可审计；安全相关默认值失败关闭；真实 provider 测试使用显式预算，禁止把 API Key 写入仓库。

## 测试与验证

```bash
make verify      # ruff check / ruff format --check / pyright (strict) / pytest
uv run pytest -q # 只跑测试（默认离线）
```

`.github/workflows/ci.yml` 在推送到 `main` 与每个 pull request 上跑同一条 `make verify`，`ubuntu-latest` 与 `macos-latest` 并行。流水线里没有任何密钥：真实端点用例带 `network` 标记，默认被排除。

测试金字塔从单元（解析 / 截断 / diff）、契约（golden fixture）、集成（faux 驱动 AgentSession）到端到端（子进程跑命令行与 RPC）。真实端点测试带 `@pytest.mark.network`，默认跳过；显式运行：

```bash
uv run --env-file .env pytest tests/test_mcp_live.py -m network -q -s
uv run --env-file .env python examples/s20_tui.py --model deepseek/deepseek-chat --prompt "你好"
```

`bash` 等工具执行前先经过 S36 权限引擎的规则与运行模式判定，再由 S37 沙箱决定「放行之后最多能做到什么」：`--sandbox workspace-write` 用 macOS Seatbelt / Linux bubblewrap 把写权限限制在工作区与临时目录，`--sandbox network-only` 只用本地出口代理按域名过滤。默认 `off`，沙箱要求后端可用，探测失败时进程拒绝启动而不是静默降级。设计与取舍见 [操作系统沙箱与网络边界](./docs/user_docs/os-sandbox.md)。

文件改动由 S38 的检查点兜住：每个会话在 `<会话目录>/<会话 id>/snapshots` 下有一个影子 git 仓库（`GIT_DIR` 指它、`GIT_WORK_TREE` 指工作目录，用户的 `.git` 完全不动），每个用户回合记录前后两棵内容树，`write` / `edit` 之前另外记一份文件前像——`.gitignore` 里的文件靠它才能还原。`/undo` 恢复上一回合的改动，`/redo` 重新应用被撤销的回合，`/diff` 看本次会话改了什么，`/commit`、`/worktree`、`/git branch` 操作的是用户自己的仓库。快照按内容寻址去重，符号链接、硬链接与 2MB 以上的文件跳过并在 `/status` 里列出。设计与取舍见 [检查点、撤销与 Git 集成](./docs/user_docs/checkpoints-and-undo.md)。

S43 把"改完怎么知道对不对"接成闭环：`lsp` 工具按扩展名路由到配置里的语言服务器（诊断、定义、引用、符号四个动作，行列 1 基），`verify` 按 `[[verify.commands]]` 的顺序跑 lint / 类型 / 测试并汇总退出码与输出尾部，连续三次失败后第四次调用直接拒绝并结束本次 run，`format` 按扩展名跑项目自己的格式化命令。三者都是**配置驱动**：没有 `[lsp.*]` / `[[verify.commands]]` / `[format.commands]` 就不创建对应工具，模型看不到一个没有实现可用途的入口。设计与取舍见 [LSP、格式化与验证闭环](./docs/user_docs/braid-lsp-and-verification.md)。

`braid serve` 把会话暴露成 HTTP 资源，给编辑器、Web 前端与脚本用：默认监听 `127.0.0.1:4096`，`/openapi.json` 是接口文档，`/sessions/{id}/events` 是带序号、可断线补发的 SSE 事件流。批准与提问在同一条流里请求、用普通 POST 回答。Python SDK（同步与异步）封装了请求、事件与最终消息，`client.run(session_id, "任务")` 一行拿到结果。设计、面试考点与实测记录见 [HTTP 服务与 SDK](./docs/user_docs/braid-http-service-and-sdk.md)。

## 仓库结构

```text
pyproject.toml            uv workspace 根与全部工具配置（ruff / pyright / pytest）
packages/                 五个成员包（见上表）
examples/                 每个切片一条可离线运行的演示命令
tests/                    跨包契约、导入边界、命令行端到端、MCP live
fixtures/                 golden：消息 wire、事件序列、SSE 录制、会话脚本、MCP 假服务端
docs/learning/            各切片的设计与验证记录
docs/user_docs/           面向使用者的架构讲解
plan/                     开发计划与行为差异台账
Makefile                  verify / test / lint / fmt
```

深入理解实现，按 `docs/learning/README.md` 的索引读对应切片文档，每份都写了设计取舍与真实跑过的验证命令。
