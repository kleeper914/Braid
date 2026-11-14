# 041 — 配置层级与模型目录：一份配置对象，五层来源加命令行

> 对应切片：S34（`plan/2026-10-30-maturity-roadmap.md`）
> 实现：`packages/braid-coding-agent/src/braid_coding_agent/config.py`（层级合并、模型目录、校验）、
> `credentials.py`（凭证链与钥匙串）、`models_view.py`（唯一目录视图）、
> `commands/models.py` 与 `commands/auth.py`（两个子命令）、
> `cli.py`（`--config`、子命令分流、装配）、`modes/repl.py`（`/models`）、
> `session/agent_session.py`（`config` / `credentials` 两个只读属性）
> 上游对照：[Claude Code 概述](https://code.claude.com/docs/zh-CN/overview)、
> [Claude Agent SDK 配置](https://code.claude.com/docs/zh-CN/agent-sdk/configuration)、
> [OpenCode 配置](https://opencode.ai/docs/config/)、[Codex 智能体循环](https://openai.com/zh-CN/index/unrolling-the-codex-agent-loop/)（均转引自开发计划的对比表）
> 前置阅读：[006](./006-models-auth-facade.md)（模型目录 / Provider / 凭证三层）、
> [014](./014-agent-session-orchestration.md)（会话装配）、
> [025](./025-max-output-budget.md)（`max_tokens` 的去向）、
> [030](./030-configurable-model-catalog.md)（模型目录的来源与字段级合并）、
> [033](./033-auto-retry-product-wiring.md)（`[retry]` 的产品接线）

---

## 1. 原状与目标

### 1.1 原状：能力都在，入口只有命令行

S26 与 S28 已经把模型目录与自动重试搬进 TOML，但那次只解决了"能不能配"：

- 配置分两份文件（`~/.braid/agent/config.toml`、`<cwd>/.braid/config.toml`），没有第三个入口；
- `[defaults] model` 决定默认模型，`[[providers.X.models]]` 把模型嵌在 provider 下面；
- `[retry]` 已经进了产品装配，压缩阈值仍是代码里的 `DEFAULT_COMPACTION_SETTINGS`；
- 凭证只有环境变量一条路，`EnvAuthResolver` 之外没有任何存储；
- 查看目录只能进 REPL 敲 `/model`，没有非交互入口。

结果是一份"能读配置的目录"，没有形成"配置层"。同一件事（这次用哪个模型、要不要重试、
压缩留多少余量）分散在代码常量、两份文件与命令行参数里，谁覆盖谁只能靠读 `cli.py`。

### 1.2 成熟工具的共性

开发计划的对比表里，三家都做了同一件事：**把"这次怎么跑"从命令行搬进有层级的配置文件**。

| 工具 | 分层与优先级 | 与本切片的对应 |
|---|---|---|
| Claude Code | 设置文件 + 权限模式 + SDK 配置；用户级与项目级分开放 | 全局 / 项目两层，`--config` 再补一层 |
| Codex CLI | `~/.codex/config.toml` 管模型、MCP、沙箱与遥测 | 单一 `config.toml`，TOML，标准库 `tomllib` |
| OpenCode | 远程 / 全局 / 项目 / 自定义目录 / 管理员配置，后加载覆盖先加载 | 后读的文件覆盖先读的文件，逐字段合并 |

三家的共同点决定了 S34 的形状：一个文件格式、多层来源、后者覆盖前者、启动时读一次。

### 1.3 目标

1. 配置来源统一成一条链，每一层都能被测试指出来；
2. 模型、凭证、重试、压缩都由这条链驱动，不再有"代码里的默认值"和"文件里的值"两套事实；
3. 配置写错立刻失败，消息能指回文件与键名；
4. 目录有非交互入口（`braid models`），交互入口（`/models`）读同一份对象；
5. 密钥有地方存，且不落在仓库里。

---

## 2. 本次做了什么

### 2.1 文件地图

| 文件 | 职责 |
|---|---|
| `config.py` | 内置默认值、文件与环境变量的分层合并、`[retry]` / `[compaction]` / `[providers.*]` / `[models.*]` 校验、`AgentConfig`、`create_models` |
| `credentials.py` | `SystemKeychain`（keyring 包装）、`Credentials`（环境变量 → 钥匙串 → 静态值的解析链与来源说明） |
| `models_view.py` | `catalog_lines`：`braid models` 与 `/models` 共用的唯一目录视图 |
| `commands/models.py` | `braid models [--refresh] [--config PATH] [--cwd PATH]` |
| `commands/auth.py` | `braid auth status / login / logout` |
| `cli.py` | `--config`、子命令分流、凭证与配置的装配、压缩设置接线 |
| `modes/repl.py` | `/models` 命令；`/model`（无参数）与它共用视图 |
| `session/agent_session.py` | `config` / `credentials` 两个只读属性，界面按会话读配置 |

### 2.2 五层来源，命令行压在最上面

```mermaid
flowchart TD
    B["内置默认值<br>deepseek / openai 两组条目"] --> M[合并草稿]
    G["~/.braid/agent/config.toml"] -->|按字段覆盖| M
    P["&lt;cwd&gt;/.braid/config.toml"] -->|按字段覆盖| M
    C["--config PATH（可重复）"] -->|按给出顺序覆盖| M
    E["环境变量<br>BRAID_MODEL / BRAID_THINKING / BRAID_RETRY_* / BRAID_COMPACTION_*"] -->|覆盖| M
    V["命令行<br>--model / --thinking / --no-retry / --max-retries / --max-tokens"]
    M --> V2{校验}
    V2 -->|未知键、非法值、必填缺失| X["ConfigError<br>文件路径 + 键路径<br>退出码 1"]
    V2 -->|通过| A["AgentConfig（启动时构造一次）"]
    V --> A
    A --> S["AgentSession.config"]
    A --> D["create_models → Models"]
```

五层合并与校验都在 `load_config()` 里一次完成；命令行是第六层，留在 `run_cli`，因为
`--model` 还要与会话记录比大小（`--model` → 会话记录 → `default_model` → faux）。
把它塞进配置对象会让"这一次的意图"变成"这台机器的偏好"。

环境变量排在文件之上、命令行之下，理由是使用场景：临时换一个模型跑一次不该编辑配置，
而一条命令里的显式参数比 shell 里遗留的导出更接近此刻的意图。九个变量列在
`config.ENV_VARS`，`/models` 与 `braid models` 会把生效的那几个列出来。

### 2.3 TOML 形状：provider 管连接，模型管能力

```toml
default_model = "deepseek/deepseek-flash"
default_thinking = "off"

[retry]
enabled = true
max_retries = 3
base_delay_ms = 2000
max_agent_delay_ms = 60000

[compaction]
enabled = true
reserve_tokens = 16384
keep_recent_tokens = 20000

[providers.deepseek]
base_url = "https://api.deepseek.com/v1"
env_key = "DEEPSEEK_API_KEY"

[providers.ollama]
base_url = "http://127.0.0.1:11434/v1"
api_key = "ollama"          # 静态值只允许本机端点

[models."deepseek/deepseek-flash"]
name = "DeepSeek V4.1 Flash"
context_window = 1048576
max_tokens = 393216
input = ["text", "image"]
reasoning = true
thinking_levels = ["off", "low", "high", "max"]
cost_input = 0.15
cost_output = 0.6
cost_cache_read = 0.003
```

配置的形状上有三处选择。

**模型独立成表，键是 `provider/模型 id`。** 这个字符串已经是全系统通用的标识：`--model`
这么写、会话里的 `model_change` 这么记、`/models` 这么显示。嵌在 provider 下面时，
项目配置想调小一个模型的 `max_tokens` 要重写整段 `[[providers.deepseek.models]]`，
把 `name`、`cost`、`thinking_levels` 一并抄对；独立成表之后只写要改的那个字段。

**`default_model` / `default_thinking` 放在顶层。** 原来它们在 `[defaults]` 里，
与 `[providers]`、`[retry]` 平级；但这两个键说的就是"默认用哪个模型"，多一层表只多一层
路径。放在顶层之后，配置文件的第一行就能看出这台机器的默认模型。

**`[compaction]` 进入配置。** 阈值原来写死在 `DEFAULT_COMPACTION_SETTINGS`；现在
`enabled` 关掉自动压缩、`reserve_tokens` 决定触发线、`keep_recent_tokens` 决定压缩时保留多少。
`enabled = false` 时 `context_status` 的 `reserveTokens` 与 `threshold` 都变成 `None`，
`/context` 显示"本次进程不设触发线"。"关了"与"设成 0"是两种状态。

### 2.4 校验：写错就停，消息指回原文

未知键、类型不对、必填缺失都在启动阶段抛 `ConfigError`，CLI 翻成退出码 1：

```text
braid: /repo/.braid/config.toml: providers.local: 未知字段 models（可用: api_key, base_url, discover, discover_context_window, discover_max_tokens, env_key, max_tokens_field）；模型现在写在独立的 [models."provider/模型 id"] 表里
```

`context_window` 与 `max_tokens` 继续必填（理由见 030 §3.2）。新增的两条校验是
"模型键必须带 provider"与"静态密钥只允许本机端点"：前者防止 `[models.deepseek-flash]`
这种看起来成立、实际谁也认不出的写法；后者让一把真 Key 不会躺在会被提交的文件里。

`[providers.X]` 里出现 `models` 时，错误消息直接给出新写法。这一条是给升级的人看的。
旧配置不会安静地不生效。

### 2.5 凭证：三层来源，钥匙串在中间

```mermaid
flowchart LR
    A["StreamOptions(api_key=...)"] -->|1| U[本次请求]
    B["环境变量<br>provider.env_key"] -->|2| U
    C["系统钥匙串<br>service=braid, account=provider id"] -->|3| U
    D["配置里的 api_key<br>只限本机端点"] -->|4| U
```

`Credentials` 每次请求都重走一遍这条链，不缓存密钥：在另一个终端跑完
`braid auth login`，当前会话的下一次请求就能用上。`status()` 只在启动时探一次，
探的是"有没有"，不是密钥值。

产品层不提供 `--api-key`。命令行参数会出现在 `ps` 的输出与 shell 历史里；需要一次性
覆盖的编程调用方有 `StreamOptions(api_key=...)`，交互式用户有 `braid auth login`。
两条路已经覆盖了全部场景，第三条只增加泄漏面。

钥匙串用 `keyring`（macOS Keychain、Windows 凭据管理器、Linux Secret Service），
服务名固定 `braid`，账户名是 provider id。`braid auth login` 从终端读一次 Key（不回显），
写进去之后 `config.toml` 里的 `env_key` 不必改：环境变量为空时解析链自然落到钥匙串。

钥匙串读不出来（主机没解锁、容器里没有 Secret Service）不会终止进程。
`/models` 与 `braid auth status` 把原因写在紧邻的一行；只有 `braid auth login` 把它当失败，
因为那是用户明确要求写钥匙串的动作。

### 2.6 一个目录，两个入口

`models_view.catalog_lines()` 是唯一的呈现函数：

```text
模型目录（3 个 provider，8 个模型）：
  deepseek/deepseek-flash · DeepSeek V4.1 Flash · 上下文 1048576 · 输出 393216 · 输入 text+image · 思考 off/low/high/max · 价格 0.15/0.6
* ds-alt/deepseek-flash · 上下文 1048576 · 输出 512 · 输入 text · 不可用
默认模型：ds-alt/deepseek-flash（来自 /tmp/extra.toml）
配置文件：/Users/roy/.braid/agent/config.toml → /repo/.braid/config.toml → /tmp/extra.toml
环境变量覆盖：BRAID_MODEL
凭证：deepseek ← 环境变量 DEEPSEEK_API_KEY；openai ← 未配置：环境变量 OPENAI_API_KEY 为空…
```

- `braid models` 把它逐行写到 stdout；
- `/models` 逐行交给渲染器，星号在彩色终端里换成 `●`。

两处读的是同一份 `AgentConfig`：`braid models` 新建进程时读一次，`/models` 读
`AgentSession.config`。`/models` 列的是运行时注册表，所以 `--script` 现场注册的
`faux` 也在里面；`braid models` 列的是配置里的目录，没有 `faux`。

价格只在声明过时出现：`0/0` 会被读成"免费"。不可用的模型只标一个"不可用"，
原因统一写在末尾的「凭证」一行，每个模型都重复一遍会把目录刷成一片红。

### 2.7 配置对象进会话

`AgentSession` 多了两个只读属性 `config` 与 `credentials`。装配时构造一次，之后
`/models`、将来的 `/status`、状态栏都读它。运行中不重读文件：一份中途被改过的配置会让
两个回合的压缩阈值、重试次数与模型互相矛盾，而用户看到的只是"回答突然变了"。

`config` 与 `credentials` 都是可选参数，缺省 `None`。库调用方自己拼的 `AgentSession`
没有配置层，`/models` 就只列注册表里的模型：这个会话本来没有那些字段的来源。

---

## 3. 提炼出的 Agent 知识

### 3.1 配置在启动时读一次

一个 Agent 进程的全部行为参数（模型、上下文窗口、压缩阈值、重试次数、凭证）在启动时
定稿，之后只读。原因有两个。

- **一致性**：压缩阈值取 `context_window - reserve_tokens`，重试次数决定一次失败要等多久。
  这两个数如果在回合之间变化，会话文件里记录的用量、压缩条目与最终行为就对不上；
- **可复现**：`/status`、`/models`、`braid models` 与真实请求读同一份对象，"界面显示的数字"
  与"实际生效的数字"没有分叉的机会。

代价是改配置要重启。这条与 `AGENTS.md` 的加载约定同源（P-85）：资源重载放到下一个进程，
比在运行中补齐"哪一半已经生效"便宜。

### 3.2 失败时机决定排查成本

配置错误有三个可能的发生位置，选最早的：

| 位置 | 用户看到 | 排查成本 |
|---|---|---|
| 读配置时（本切片） | `路径: providers.deepseek: 未知字段 baseUrl` | 一次编辑 |
| 装配后 | `未知模型: ds-alt/deepseek-flash（可用: …）` | 要想到"我的配置没生效" |
| 第一次请求 | `401 Unauthorized` / 连接超时 | 要分辨是写错了还是端点故障 |

`--config` 指了不存在的文件也归到第一类：显式给出的路径读不到，说明这次运行的前提不成立。
全局与项目配置不存在则是正常情况，两者都可以没有。

### 3.3 秘密与偏好分开存放

`config.toml` 属于"会被提交、会被分享、会被贴进 issue"的那类文件。密钥放进去，一次
`git add .` 就结束。所以静态 `api_key` 只允许本机端点，远端一律走环境变量或钥匙串。

环境变量也不是终点：CI 里它是最合适的形态，交互式开发机上它会被写进 shell 配置、
被 `ps` 看到、被 `--env-file` 复制到别的目录。钥匙串补的正是这一段：写一次，
按 `(service, account)` 定位，读取不需要用户再输入。

三层的顺序表达的是"这次请求以谁的身份发出"的优先级，与"哪一层更容易泄漏"无关。

### 3.4 目录视图要只有一个实现

`/models` 与 `braid models` 各写一份渲染的后果很具体：一边加了价格另一边没有；
一边改了字段名另一边还在打旧的。共享 `catalog_lines` 之后，"两处输出同一组模型"
由结构保证，不需要靠测试比对两段文本。

同一条道理适用于 `braid models --refresh`：它调的是 `--refresh-models` 用的同一个
`refresh_catalog`，缓存文件也是同一个，不存在"命令行刷新了、REPL 看不到"。

---

## 4. 如何验证

### 4.1 包级：合并、校验、凭证

```bash
uv run pytest packages/braid-coding-agent/tests/test_model_config.py \
    packages/braid-coding-agent/tests/test_config_merge.py \
    packages/braid-coding-agent/tests/test_credentials.py \
    packages/braid-coding-agent/tests/test_model_discovery.py \
    packages/braid-coding-agent/tests/test_retry_settings.py -q
# 106 passed in 1.35s
```

覆盖：内置目录、五层覆盖顺序、`--config` 只改一个字段、环境变量覆盖文件与空串视为未设置、
九个环境变量的合法值与非法值、`[compaction]` 三个字段、静态密钥的主机限制、
未知键与旧写法（`[[providers.X.models]]`）的报错文案、凭证三层顺序、钥匙串不可用与读失败、
`braid auth` 的占位符与空值拒绝、真钥匙串的写入-读回-删除。

### 4.2 进程级：优先级、退出码与两个入口

```bash
uv run pytest tests/cli/test_model_catalog.py tests/cli/test_config_precedence.py \
    tests/cli/test_auth_keychain.py -q
# 29 passed in 10.25s
```

断言点：`/models` 与 `braid models` 的模型集合一致且带价格；`--script` 注册的 `faux`
不被标成"不可用"；项目配置压过全局、`--config` 压过项目、`BRAID_MODEL` 压过 `--config`；
写错的键给出退出码 1 与"文件路径 + 键名"；缺 `--config` 文件时报"配置文件不存在"；
`[compaction]` 的阈值进到 RPC 的 `context`；`braid auth` 的 login → status → models → logout 闭环。

### 4.3 真实端点（5 次对话请求，分三次运行，每次都在 5 次以内）

```bash
uv run --env-file .env pytest tests/cli/test_config_live.py -m network -q -s
# 2 passed in 3.78s
# [live] 配置默认模型 requests=1 input=1745 output=97
# [live] 钥匙串密钥 requests=2 input=1748 output=42

uv run --env-file .env pytest tests/cli/test_model_catalog_live.py -m network -q -s
# 2 passed in 2.62s
# [live] 内置条目 requests=1 input=1747 output=84
# [live] 配置声明的 provider requests=2 input=1743 output=100

uv run --env-file .env pytest tests/cli/test_model_discovery_live.py -m network -q -s
# 2 passed in 2.49s
# [live] 刷新 request=0 cache={"models": [{"id": "deepseek-flash", …}, {"id": "deepseek-v4-pro", …}]}（节选）
# [live] 刷出来的模型 requests=1 input=2065 output=61
```

第一条走 `--config` 给出的文件里的 `default_model`（命令行不给 `--model`），回答的
`provider` 是 `ds-alt`，说明配置真的决定了这次用哪个模型。第二条把真 Key 写进系统钥匙串，
配置里给一个进程里不存在的环境变量名，请求照样成功，说明解析落到了钥匙串那一层；跑完
`braid auth logout` 删掉记录。第三条证明刷新拉到的模型能直接发请求，且内置条目与端点清单
一致（"新增 0 个"）。

另外跑了一次输出预算实测，确认实测文件与目录里的 id 一致：

```bash
uv run --env-file .env pytest tests/cli/test_max_tokens_live.py -m network -q -s
# 2 passed in 9.85s
# [live] 默认预算 runs=1 output_tokens=920
# [live] --max-tokens 120 runs=2 chars=28
```

### 4.4 反向实验

| 改动 | 结果 |
|---|---|
| `load_config` 不读 `extra_files` | 2 条红：`test_four_file_layers_apply_in_order`、`test_extra_file_patches_a_single_model_field`（后者打出 `393216 == 4096`） |
| `Credentials.secret` 先查钥匙串再查环境变量 | 1 条红：`test_env_wins_over_keychain_and_static_value`（`env-key` 变成 `keychain-key`） |
| 去掉 `api_key` 的主机校验 | 3 条红：`test_static_api_key_is_rejected_for_a_remote_endpoint` 三个参数 |

三条都指向"规则真的在代码里执行"，不是文档里的声明。

### 4.5 全量

```bash
TMPDIR="$(mktemp -d /Users/roy/Workspace/ppi-tmp/s34-XXXXXX)" make verify
# All checks passed!
# 1493 passed, 42 deselected in 67.75s
```

沙箱会拦截系统临时目录里 `pytest-of-root` 的创建，`TMPDIR` 必须指到工作区外的新建目录；
每次运行都要新目录，复用会撞上 `EEXIST`。源码改动之后 `tests/test_provenance.py` 会要求
重建图谱，`graphify extract . --code-only` 之后它是绿的。

---

## 5. 尚未覆盖的场景与已知限制

- **运行中不重读配置**：改完 `config.toml`、在另一个终端 `braid auth login` 之后
  key 会在下一次请求生效，其余字段要重启进程（§3.1）。
- **没有配置版本与迁移**：配置文件没有 `version` 字段，旧形状（`[defaults]`、
  `[[providers.X.models]]`）只会得到一条报错与一句新写法，不做自动改写。迁移逻辑排在
  S48 的"默认配置模板与迁移"。
- **静态密钥只有本机豁免**：局域网里的自建端点（`http://10.0.0.5:8000/v1`）即使不要鉴权，
  写 `api_key` 也会被拒绝；那种端点应当省掉 `api_key` 这一项（免密）或改用 `env_key`。
- **`braid models` 不列 `faux`**：`faux` 由 `--script` 现场注册，不在配置对象里。
  `/models` 列的是运行时注册表，所以它会出现在那里。
- **钥匙串读失败只降级成"不可用"**：状态行会写原因，进程继续跑。这样处理是为了让
  一台没解锁钥匙串的机器仍然能用环境变量里的 Key；代价是"钥匙串坏了"与"没配 Key"
  在退出码上无法区分，只能看那一行说明。
- **没有每个 provider 独立的超时与代理**：`OpenAICompatConfig` 目前只吃 `base_url` 与
  `max_tokens_field`，代理与 TLS 设置仍由环境变量（`HTTPS_PROXY`）决定。
- **Windows 上的钥匙串没有在本机验证**：`keyring` 走 Windows 凭据管理器，代码路径相同，
  但这台机器是 macOS，实测只覆盖了 macOS Keychain。
