# 030 — 可配置的模型目录：把"能用哪个模型"从代码搬到文件

> 对应切片：S26（`plan/2026-10-30-existing-defects.md`）
> **S34 之后**：两份文件、`[defaults]` 与嵌套的 `[[providers.X.models]]` 已被
> `[models."provider/id"]` 与 `AgentConfig` 取代，`load_model_catalog` 更名为 `load_config`。
> 本文描述的设计理由仍然成立，当前的形状、优先级与凭证链见
> [041](./041-config-hierarchy-and-model-catalog.md)。
> 实现：`packages/braid-coding-agent/src/braid_coding_agent/config.py`（内置目录、TOML 读取、
> 字段合并、校验、`create_models`）、
> `packages/braid-coding-agent/src/braid_coding_agent/cli.py`（目录装配、模型解析、
> 恢复会话的模型优先级）、
> `packages/braid-coding-agent/src/braid_coding_agent/models_view.py`（`/models` 的一行）
> 上游：`pi/packages/coding-agent/src/core/model-config.ts:158-219`（读 `models.json` 并校验）、
> `core/model-config.ts:48-115`（条目 schema 与默认值）、
> `core/provider-composer.ts`（配置条目 → Provider）、
> `core/model-resolver.ts`（`provider/id`、裸 id、歧义报错）、
> `cli/list-models.ts:40-110`（六列表格）、
> `packages/ai/src/models.ts:258-374,400-496`（`Models` 接口与 `ModelsImpl`）、
> `packages/ai/src/providers/deepseek.ts:8-17`（`createProvider` 的三件套）
> 前置阅读：[006](./006-models-auth-facade.md)（`Models` / `Provider` / 凭证三层）、
> [014](./014-agent-session-orchestration.md)（`set_model` 与 `model_change` 条目）、
> [025](./025-max-output-budget.md)（`max_tokens` 的去向）、
> [029](./029-source-provenance.md)（生成物与"照哪一版写"）

---

## 1. 原项目如何实现

### 1.1 目录是数据，Provider 是行为

上游把"模型有多能打"与"怎么连上它"分成两层：`packages/ai/src/providers/*.models.ts`
是纯数据（由 `scripts/generate-models.ts` 从 models.dev 的清单生成，文件头写着
"auto-generated … Do not edit manually"），`*.ts` 里的 `createProvider({ id, baseUrl,
auth, models, api })` 才是行为。`providers/all.ts` 把二十多家 provider 一次性注册进
`createModels()` 造出的 `ModelsImpl`，`getModels()` 是**同步、best-effort** 的读取：
抛错的 provider 贡献零个模型（`models.ts:442-462`）。

```mermaid
flowchart LR
  D[models.dev 清单] -->|generate-models.ts| G[data/*.json<br>models.generated.ts]
  G --> P[providers/*.ts<br>createProvider]
  P --> A[providers/all.ts]
  A --> M[ModelsImpl<br>setProvider / getModels / getModel]
  C[models.json] -->|ModelConfig.load| M2[ModelRuntime<br>按配置造 Provider]
  M2 --> M
  M --> CLI[CLI / REPL / RPC]
```

这样切分的好处很具体：加一家 OpenAI 兼容端点只写一个 `createProvider` 调用，换一批模型
只改数据；`Models` 不认识任何厂商名字，它只按 `model.provider` 找到拥有这个模型的
provider 并把凭证解析好（见 [006](./006-models-auth-facade.md)）。

### 1.2 `models.json`：配置的入口

`config.ts:618-621` 给出路径 `getAgentDir()/models.json`。`ModelConfig.load`
（`model-config.ts:158-219`）做四件事：读文件（`ENOENT` 视为"没有配置"）、
`stripJsonComments` + `stripBom`、用 typebox 编译出来的 schema 校验、
`deepFreeze(structuredClone(...))` 冻结结果。

解析失败或 schema 不通过时返回**空目录加一段错误文本**，CLI 在
`list-models.ts:34-37` 打一条警告继续跑。也就是"配置写坏 = 没有自定义 provider"，
进程本身不退。

条目 schema 里有两组字段（`model-config.ts:48-115`）：`models` 是完整定义，
`modelOverrides` 是同 id 模型的**字段级**补丁。`contextWindow` 默认 128000、
`maxTokens` 默认 16384，`reasoning` 默认假，`input` 默认 `["text"]`。默认值在这里
成立，因为它有一个图形界面在旁边引导填写。

### 1.3 配置条目 → Provider

`provider-composer.ts` 负责把一条 provider 配置折成运行时对象：`api` 决定用哪个适配器
（`openai-completions` / `anthropic-messages` / …），`baseUrl` 与模型级的 `baseUrl`
按"模型优先"解析，`apiKey` 支持字面值、`$NAME` 环境变量插值与 `!command` 命令输出三种
写法，`authHeader` 决定要不要发 `Authorization: Bearer`。

### 1.4 模型解析：三种写法与歧义

`model-resolver.ts` 的 `resolveModelReference` 先收集候选再选 provider：
`provider/id` 直接定位；裸 id 在整份目录里找；命中多家返回 `ambiguous` 并列出候选，
不会默默取第一个。名字匹配还支持 `:<thinking>` 后缀与模糊子串，那是为了让
`--model opus:high` 这种交互写法成立，本仓库没有做这两层。

---

## 2. 本次做了什么

### 2.1 文件地图

| 文件 | 职责 |
|---|---|
| `braid_coding_agent/config.py` | 内置目录、读两份 `config.toml`、字段合并、校验、`AgentConfig`、`create_models` |
| `braid_coding_agent/cli.py` | 装配目录 → `Models` → 选模型；`_select_model` 的三种写法；恢复会话的模型优先级 |
| `braid_coding_agent/modes/repl.py` | `/models` 每行带上下文、输出上限、输入能力与推理标记 |
| `packages/braid-coding-agent/tests/test_model_config.py` | 25 条：合并、覆盖、必填项、类型、默认值、`faux` 保留名 |
| `tests/cli/test_model_catalog.py` | 11 条进程级：`/models` 呈现、三种写法、错误文案、恢复会话 |
| `tests/cli/test_model_catalog_live.py` | 2 次真实请求：内置条目与"只存在于配置里的 provider" |

### 2.2 从三份来源到一份目录

```mermaid
flowchart TD
  B[内置条目<br>deepseek / openai] --> D[drafts: dict provider → 草稿]
  G["~/.braid/agent/config.toml"] -->|先读| M1[合并]
  J["<cwd>/.braid/config.toml"] -->|后读，按字段覆盖| M1
  D --> M1
  M1 --> V{校验}
  V -->|字段名 / 类型 / 必填| E[ConfigError<br>带文件路径与字段路径]
  V -->|通过| C[AgentConfig]
  C --> R[create_models<br>一家端点一个 OpenAICompatProvider]
```

合并的粒度是**字段**（PARITY P-106）：`[providers.deepseek]` 在项目文件里只写
`env_key`，`base_url` 与 `max_tokens_field` 仍取全局那份；`[models."deepseek/<模型 id>"]`
只写 `context_window`，`max_tokens`、`name`、`cost` 仍取内置那份。实现上草稿对象的每个
字段用 `None` 表示"这份文件没写"，所以"没写"与"写成 0"不会混淆。

`context_window` 与 `max_tokens` 是必填（PARITY P-107）。这两个数字分别喂给压缩阈值与
请求体：给一个默认值意味着 8K 输出的模型按 16K 发请求、或者压缩按 128K 算账。前者花
用户的钱，后者毁用户的上下文，都不是"能用就行"的量。

### 2.3 装配顺序：目录 → 注册表 → 选中项 → 会话

```mermaid
sequenceDiagram
  participant CLI as run_cli
  participant Cfg as load_config
  participant M as Models
  participant S as AgentSession
  CLI->>Cfg: agent_dir + cwd + --config
  Cfg-->>CLI: AgentConfig（或 ConfigError → 退出码 1）
  CLI->>S: SessionManager.open(--session) 并读记录的模型
  CLI->>M: create_models(config) (+ faux 若给了 --script)
  CLI->>M: _select_model(--model / 裸 id / --provider)
  CLI->>S: 构造会话（Agent 用这个模型）
  CLI->>S: set_model(...) 仅当显式给了 --model
```

三处顺序是必须的：

1. **目录在会话之前**。一条写错的 `base_url` 不该等到第一次提问才变成 404；一个未知
   模型也不该先建出一个会话文件再报错。`test_broken_config_stops_before_the_session_file`
   断言 `--session-dir` 里一个 `.jsonl` 都没有。
2. **恢复的会话先打开**。会话记录的模型是"这次该用哪个"的最后一条依据，而选模型要用到
   它；所以 `--session` 的打开提前到模型解析之前，`--no-session` 与新建会话仍留在原处
   （它们需要已经定下来的时钟）。
3. **`set_model` 在构造之后**。显式 `--model` 与恢复出来的旧模型不同时，这一调用把选择写
   成 `model_change` 条目；相同时库层自己早退，不会写重复条目。

优先级是 `--model` → 会话记录 → `default_model` → `faux/faux-1`。会话记录压在配置
默认之前，否则"配了个默认模型"会把每个恢复的旧会话悄悄换掉（PARITY P-108）。

### 2.4 与上游的五处差异

| 差异 | 上游 | 这里 | 为什么 |
|---|---|---|---|
| 文件形状 | `models.json`（JSON + 去注释） | `config.toml`（TOML） | 标准库有 `tomllib`；表数组正好表达"一家端点挂一批模型"（P-105） |
| 覆盖粒度 | `models` 整条替换，字段补丁只由 `modelOverrides` 提供 | 模型与 provider 都按字段覆盖 | 七个字段里抄错一个，错的往往就是压缩阈值（P-106） |
| 两个数字的默认值 | 128000 / 16384 | 必填 | 手写文件没有界面引导（P-107） |
| 写坏时的处理 | 空目录 + 警告，继续跑 | `ConfigError`，退出码 1 | "所有 provider 消失"会把配置错误伪装成用法错误（P-110） |
| 思考档位 | `thinkingLevelMap` 按模型声明 | 只有布尔 `reasoning` | `thinkingLevelMap` 不建模（PARITY §2），DeepSeek 的 low/high/max 与七档表对不上（P-109） |

### 2.5 `/models` 的六个信息

上游 `list-models.ts` 打的是 `provider | model | context | max-out | thinking | images`
六列表格；REPL 里没有表格排版空间，压成一行：

```text
模型目录（3 个 provider，8 个模型）：
  deepseek/deepseek-flash · DeepSeek V4.1 Flash · 上下文 1048576 · 输出 393216 · 输入 text+image · 思考 off/low/high/max · 价格 0.15/0.6
  openai/gpt-6.1-sol · GPT-6.1 Sol · 上下文 1050000 · 输出 128000 · 输入 text+image · 思考 off/low/medium/high/xhigh/max · 价格 2/10
* faux/faux-1 · Faux Model · 上下文 128000 · 输出 16384 · 输入 text+image · 不可用
默认模型：deepseek/deepseek-flash（来自 ~/.braid/agent/config.toml）
配置文件：/Users/roy/.braid/agent/config.toml
凭证：deepseek ← 环境变量 DEEPSEEK_API_KEY；openai ← 未配置：环境变量 OPENAI_API_KEY 为空…
```

前三项决定"装不装得下我的仓库"，后两项决定"能不能看图、要不要思考"。`*` 是当前选中项，
`/model <provider/id>` 切换。价格由 S34 加进来：切模型之前"这个模型贵不贵"和
"上下文装不装得下"同样重要；S27 的 `/status` 打的是**这次会话花了多少**，两件事不重叠。

### 2.6 `--model` 的三种写法

| 写法 | 解析 |
|---|---|
| `deepseek/deepseek-flash` | 直接定位；provider 不存在时报"未知 provider"并列出全部 provider |
| `--provider openai --model gpt-6.1-sol` | 在指定 provider 下找 |
| `gpt-6.1-sol` | 整份目录里找；命中多家报歧义，一个都没命中报"未知模型"并列出全部可选 |

三种失败消息都带可用清单。目录变成可配置之后，"我到底能填什么"必须能从错误里读出来。

---

## 3. 提炼出的 Agent 知识

### 3.1 模型目录是"能力声明"

一个 `Model` 里的每个字段都有明确的下游读者：

| 字段 | 谁在读 | 读错了会怎样 |
|---|---|---|
| `context_window` | 压缩阈值（`compaction/prepare.py`）、`/context` | 阈值偏大 → 溢出；偏小 → 过早压缩，丢历史 |
| `max_tokens` | 请求体的输出预算（`openai_compat.py:688-692`） | 偏大 → 端点 400 或账单变长；偏小 → 回答被截断 |
| `input` | `Models._assert_input_supported` | 少写 `image` → 发图直接报错；多写 → 端点 400 |
| `reasoning` | `clamp_thinking_level` 与 `reasoning_effort` | 与端点支持的档位不符 → 400 |
| `cost` | 会话累计费用 | 只影响显示 |

所以"模型目录可配置"要给这五个下游读者提供**一份可信的声明**，光加一个 JSON 读取器不够。
这也是为什么必填项要报错：错误的声明比没有声明更危险。

### 3.2 默认值的方向性

同一个字段，"取默认值"和"要求必填"是两种立场：

- 只影响显示的（`name` 取 id、`cost` 取 0）→ 可以默认。默认值最坏让界面难看。
- 决定钱与上下文的（`context_window`、`max_tokens`）→ 不能默认。默认值会静默产生
  错误行为，而错误行为比启动失败贵得多。

上游在 `models.json` 里给了默认值，是因为它另有一层界面填这些数；把同一份 schema 搬到
手写文件上，默认值就从"省事"变成了"埋雷"。

### 3.3 配置默认与会话记录谁是事实

一个会话的"当前模型"有三个可能来源：命令行、会话记录（`model_change` 与助手消息）、
配置默认值。三者的强弱顺序是固定的：

```mermaid
flowchart LR
  A[--model] -->|最强| U[本次使用]
  B[会话记录] --> U
  C["default_model"] --> U
  D[faux] -->|最弱| U
```

会话记录压过配置默认，因为配置属于"这台机器上的默认偏好"，而会话记录属于"这段对话发生
过什么"。反过来会让一次改配置把所有旧会话迁移到另一个模型上，而用户看到的是"同一个会话，
回答变味了"。命令行压过一切，因为它是此刻的意图。

`AgentSession._restore_selection` 的行为与这条一致：会话记录的模型若不在目录里，库层只
记一条警告并保留当前模型。CLI 侧更严格，记录里的模型不在目录时直接报错并列出可用项
（P-108），因为"这个会话原先用的模型没了"是用户必须知道的事。

### 3.4 配置错误的诊断成本

同一条错误，写在哪个阶段决定排查成本：

| 阶段 | 用户看到 | 排查成本 |
|---|---|---|
| 读配置时（本切片） | `路径: providers.local.models.coder-32b.context_window: 必填` | 一次编辑 |
| 装配后（空目录 + 警告） | `未知模型: local/coder-32b（可用: deepseek/…）` | 要想到"我的配置没生效" |
| 第一次请求 | `400 Bad Request` / 连接超时 | 要分辨是自己写错还是端点故障 |

字段路径写全（`providers.<id>.models.<model id>.<field>`）比行号有用：TOML 的
`[[…]]` 数组表在编辑器里不显示下标，而模型 id 是人写进去的，认得出。

### 3.5 内置目录与配置目录叠加使用

内置目录给的是**能开箱跑通的起点**（两条核对过官方文档的条目），配置文件给的是
**扩展与覆盖**。两者叠加之后有三个性质：

- 内置条目可以被逐字段改（换 `base_url` 指向代理，其余不动）；
- 新 provider 追加在末尾，`/models` 的顺序稳定；
- 配置文件删掉不影响内置条目，所以"配置写坏回滚"不会把 DeepSeek 一起弄丢。

代价是"内置条目从哪来"成了一个维护问题：本仓库只放核对过官方文档的条目并把出处写在
注释里（`config.py:229-275`），其余端点交给配置文件。文档里给出完整写法，比内置一份过期
数据可靠。

---

## 4. 如何验证

### 4.1 离线：包级契约

```bash
uv run pytest packages/braid-coding-agent/tests/test_model_config.py -q
# 36 passed in 0.28s
```

覆盖：内置目录、项目文件追加 provider、同 id 模型只改写了字段、跨文件 provider 字段合并、
`default_model` / `default_thinking` 两份来源、未知字段/未知键、`context_window` 与
`max_tokens` 必填、正整数校验（`0`、`-1`、`1.5`、`"128000"` 四个取值）、
`max_tokens_field` 两个合法值、输入模态、负价格、坏 TOML 带路径、TOML 日期类型、
`faux` 保留名、缺 `base_url`、缺模型、默认模型不存在 / 不带 `provider/`、
旧写法 `[[providers.X.models]]` 的迁移提示、`create_models` 的注册结果与 `max_tokens_field`。

### 4.2 进程级：CLI 端到端

```bash
uv run pytest tests/cli/test_model_catalog.py -q
# 13 passed in 4.20s
```

`/models` 列出配置声明的条目并带上下文与输出上限；项目文件覆盖全局；`BRAID_AGENT_DIR`
搬走全局目录；`default_model` 与 `default_thinking` 在 RPC `get_state` 里可读；未知 provider /
未知模型都列出可用项；裸 id 与 `--provider` 两种写法都能定位；写坏的配置在会话文件出现
之前退出；显式 `--model` 在恢复时写进 `model_change`，之后的恢复沿用它；没有配置时默认
模型仍是 faux 且缺 `--script` 会得到指引。

### 4.3 真实端点（2 次请求，硬上限 3）

```bash
uv run --env-file .env pytest tests/cli/test_model_catalog_live.py -m network -q -s
# 2 passed in 2.62s
# [live] 内置条目 requests=1 input=1747 output=84
# [live] 配置声明的 provider requests=2 input=1743 output=100
```

第一条走内置的 `deepseek/deepseek-flash`，回答的 `model` 字段与 `stopReason=stop` 说明请求
真的发给了目录里那个 id、输出预算 393216 也没有被服务端拒绝。第二条走只存在于
`<cwd>/.braid/config.toml` 的 `ds-alt`（同一个 DeepSeek 端点、不同 provider id）。修复前这里
得到的是 `未知 provider: ds-alt（当前注册: faux, deepseek）`，现在它拿到了一条真实回答。
token 数每次略有出入，两条断言的结论不变。

预算之外还有一次零请求的实际观察：DeepSeek 的 `GET /models` 只列 `deepseek-flash` 与
`deepseek-v4-pro`。这个端点把旧名字 `deepseek-chat` 当别名受理（回答里的 `model` 字段回的是
`deepseek-flash`），但目录里没有它，`--model deepseek/deepseek-chat` 会直接报"未知模型"。
S34 把全部实测文件统一到了目录里真实存在的 id。

### 4.4 反向实验

| 改动 | 结果 |
|---|---|
| `_merge_model` 改成整条替换（丢掉字段继承） | 2 条红：`test_model_entry_overrides_only_the_fields_it_writes`、`test_project_config_overrides_a_global_entry`（后者打出 `models."local/coder-32b".max_tokens: 必填`） |
| `load_config` 只读全局文件 | 31 条红、5 条绿（包级 25 条 + 进程级 11 条里的绝大多数，因为用例把配置写在项目目录） |
| 删掉 `await session.set_model(...)` | 1 条红：`test_explicit_model_on_resume_is_recorded_and_reused`（`'local' != 'openai'`） |

第三个实验值得记下：`set_model` 的早退条件让"新会话 + `--model`"不会写条目，所以这条用例
必须先造一个"上一轮用的是另一个模型"的会话文件（`make_session` 用库追加
`model_change`）。写成"新会话也能红"的断言根本碰不到那段代码，删掉接线也不会变红。

### 4.5 已知限制

- **运行中不重读配置**：与 `AGENTS.md` 同一条约定，改完 `config.toml` 要重启进程（P-85
  的同类取舍）。`models.json` 的热重载是上游的回归测试对象之一，这里没有做。
- **没有写入路径**：`/model` 只切当前会话，不会把选择写回 `config.toml`；上游有
  `models.json` 的写入与管理界面。
- **没有远程刷新**：`models-store.ts` 的 ETag 缓存与 `refresh()` 未移植（PARITY §3）。
- **思考档位只有布尔**：`reasoning=true` 表示"支持 minimal…high"，模型若只支持 low/high/max
  就会发出端点不认的 `reasoning_effort`；内置条目因此写 `false`（P-109）。
- **新会话的模型要等到第一条回答才记录**：`--model` 在空会话上是"Agent 的初值"，
  `set_model` 因为相等而早退；进程在这之前退出时，恢复会话只能靠配置默认或命令行。
- **`--script` 与真实模型互斥**：faux 只由 `--script` 注册，配置文件里不能声明同名 provider
  （否则测试入口被配置顶掉，症状是"脚本怎么不生效"）。
