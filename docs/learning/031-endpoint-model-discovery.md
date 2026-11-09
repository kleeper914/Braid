# 031 — 端点模型清单：让目录跟着供应商走，而不是跟着上一次手抄

> 对应切片：S34（`plan/2026-10-30-existing-defects.md`）
> 实现：`packages/braid-coding-agent/src/braid_coding_agent/discovery.py`（拉清单、解析、缓存、合并）、
> `packages/braid-coding-agent/src/braid_coding_agent/config.py`（`discover` 开关、`thinking_levels`、
> 内置目录刷新）、`packages/braid-coding-agent/src/braid_coding_agent/cli.py:828-870,1019-1030`
> （`--refresh-models`、启动时合并缓存）、`modes/repl.py:480-500,663-682`（`/models` 的来源标记）
> 上游：`pi/packages/ai/src/models-store.ts:3-46`（目录持久化的形状）、
> `packages/ai/src/models.ts:283-288,516-560`（`refresh()` 与 `publishProviderModels` 的写穿）、
> `packages/ai/scripts/generate-models.ts:440-460,2946-2970`（官方价目表与 OpenAI 条目）、
> `packages/coding-agent/src/core/model-config.ts`（静态目录的入口）
> 外部事实：DeepSeek `/models`（2026-11-08 读取）、models.dev 的 `deepseek` 与 `openai` 条目、
> OpenAI 的模型页（`https://learn.chatgpt.com/api/docs/models`）
> 前置阅读：[006](./006-models-auth-facade.md)（`Models` / `Provider` 三层）、
> [030](./030-configurable-model-catalog.md)（目录文件与合并规则）

---

## 1. 上游与成熟工具怎么拿到"最新模型"

### 1.1 pi：静态目录是生成物，动态目录是刷新物

`pi` 的目录有两半。一半是生成物：`scripts/generate-models.ts` 从 models.dev 的清单出发，
叠加各家的价目表（`OPENAI_STANDARD_COSTS`）与逐模型的修补（上下文上限、推理档位、兼容开关），
写出 `models.generated.ts` 与 `providers/data/*.json`，文件头写着"不要手改"。

另一半是运行时刷新：provider 的 `getModels()` 返回"上次刷新的结果"，`refresh()` 去端点拉
新清单，结果经 `ModelsImpl.publishProviderModels` 写进 `ModelsStore`
（`models-store.ts:3-15` 的 `{models, lastModified, checkedAt, etag}`）。刷新失败不抛异常，
以 `ModelsRefreshResult` 的形式返回；`etag` / `lastModified` 用来让下次请求变成 304。

```mermaid
flowchart LR
  MD[models.dev 清单] --> GEN[generate-models.ts]
  GEN --> STATIC[models.generated.ts<br>静态目录]
  EP[端点 GET /models] --> REF[provider.refresh]
  REF --> PUB[publishProviderModels]
  PUB --> STORE[(ModelsStore<br>models+etag+checkedAt)]
  STORE --> RUNTIME[运行时 getModels]
  STATIC --> RUNTIME
```

两个来源的分工很清楚：**静态目录承担"能力与价格"，端点清单承担"现在有哪些 id"**。
静态那份会被生成脚本重写，端点那份每次刷新覆盖；两者按 provider 合并，静态优先。

### 1.2 Codex：模型清单来自账号侧，而不是配置文件

Codex 的 app-server 有 `model/list` 这个 RPC，但它可能用打包在二进制里的或缓存的目录。
要拿"当前账号能用哪些模型"，官方给的做法是拿 OAuth 访问令牌直接请求
`GET https://api.openai.com/v1/models`，筛 `visibility == "list"`，把 `display_name` 给人看、
把 `slug` 当 `model` 发出去；换账号时要重新拉一次。

这条做法说明一件事：**"能调用"是账号与套餐的函数，不是配置文件的函数**。同一个模型 id，
在这个账号下可选，在另一个账号下不存在；把它写死在目录里，换账号就会得到一个 404 或者
一个静默降级。

### 1.3 Claude Code 与 Anthropic

Anthropic 的 `GET /v1/models` 提供同样的能力（id、显示名、上下文与输出上限）。Claude Code
的 `/model` 既接受全名（`claude-sonnet-4-6`），也接受别名（`sonnet` / `opus`）；别名解析到
"当前推荐的那一版"，全名用来钉住具体版本。它的源码不公开，这里只把它当作"选择器读端点清单、
命令行接受别名"这个形状的旁证，不引用具体实现。

### 1.4 三条共同点

1. **清单与能力分开取**：端点给 id，能力（上下文、输出、价格、档位）来自静态目录或端点元数据；
2. **刷新有缓存**：没有一个工具在启动路径上无条件联网，缓存加条件请求是标准做法；
3. **账号是变量**：清单跟着凭证走，换 key 就该重拉。

---

## 2. 本次做了什么

### 2.1 文件地图

| 文件 | 职责 |
|---|---|
| `braid_coding_agent/discovery.py` | `GET /models`、解析元数据、缓存读写、与手写目录合并 |
| `braid_coding_agent/config.py` | `discover` / `discover_context_window` / `discover_max_tokens`、`thinking_levels`、内置目录 |
| `braid_coding_agent/cli.py` | `--refresh-models`、启动时合并缓存、刷新摘要写 stderr |
| `braid_coding_agent/modes/repl.py` | `/models` 给刷出来的条目加 `· 端点刷新` |
| `braid_coding_agent/modes/rpc.py` | `get_state` 的模型多一个 `thinkingLevels` |
| `packages/braid-ai/src/braid_ai/types.py`、`models.py` | `Model.thinking_levels` 与钳制规则 |

### 2.2 一次刷新的完整路径

```mermaid
sequenceDiagram
  participant CLI as --refresh-models
  participant Cfg as load_model_catalog
  participant Cache as models-cache.json
  participant EP as 端点 GET /models
  participant Cat as ModelCatalog
  CLI->>Cfg: 内置 + 两份 config.toml
  CLI->>Cache: 读旧缓存
  Cache-->>CLI: 上次的清单（可能为空）
  CLI->>EP: 逐个 discover 端点（带 env_key）
  EP-->>CLI: {"data": [{id, context_window, max_output_tokens, effort…}]}
  CLI->>Cache: 写回（失败的 provider 保留旧条目）
  CLI->>Cat: 合并（目录优先，新 id 追加）
  Cat-->>CLI: 带 discovered 标记的目录
```

不带 `--refresh-models` 时只做"读缓存 → 合并"两步，启动路径不联网。这是刻意的：CLI 的启动
延迟不该由供应商的可用性决定，测试也不该因为一份缓存去碰网络。

### 2.3 端点没给数字时，三级补齐

| 顺序 | 来源 | 用在哪 |
|---|---|---|
| 1 | 端点自己声明（`context_window` / `max_output_tokens`） | DeepSeek 这类带元数据的端点 |
| 2 | provider 的 `discover_context_window` / `discover_max_tokens` | 只回 id 清单的端点（OpenAI 的 `/models`） |
| 3 | 跳过，摘要里写原因 | 既没有元数据也没有声明 |

第三档是关键。给一条 `text-embedding-3-small` 套上"上下文 1M、输出 128K"，会让它出现在
`/models` 里、被 `--model` 选中、把一次分类请求算成一次百万上下文的对话。跳过它只是少了
一个选项，猜一个数字是给用户埋一个会花钱的错。

### 2.4 逐模型的思考档位

DeepSeek 现在的档位是 low/high/max，OpenAI 的 gpt-6 家族是 low…max，而本仓库有七档。
把 `medium` 发给 DeepSeek 是 400，把 `xhigh` 发给只支持到 `high` 的模型也是 400。所以
`Model` 多了一个 `thinking_levels`：

```python
Model(..., reasoning=True, thinking_levels=("off", "low", "high", "max"))
```

`clamp_thinking_level` 只在声明的档位里挑；没声明时退回旧规则（`off` 加 `minimal`…`high`）。
刷新时从端点的 `effort.supported_levels` 读，`off` 无条件加进去——它的意思是"请求里不带
思考参数"，对任何端点都成立。

`off` 不等于"模型不思考"。DeepSeek 的思考模式默认开着，实测一次 `thinkingLevel=off` 的请求，
回答里仍然有 `thinking` 块（见 §4.3）。要把思考真正关掉得发它自己的开关字段，本仓库的适配器
没有这个字段，这是已知限制。

### 2.5 内置目录换了什么

| 之前 | 现在 | 依据 |
|---|---|---|
| `deepseek-chat`（128K / 8K） | `deepseek-flash`（1M / 384K）、`deepseek-v4-pro`（1M / 384K） | 端点 `GET /models` 只列这两个；官方文档写明旧名仍受理但模型已下线 |
| `gpt-4o`（128K / 16K） | `gpt-6.1-sol`、`gpt-6.1-terra`、`gpt-6-astra`、`gpt-6-sol`、`gpt-6-luna`（1.05M / 128K） | models.dev 的 openai 条目与 OpenAI 模型页一致 |

`deepseek-chat` 还打不通吗？打得通——服务端把它当别名，回答的 `model` 字段回
`deepseek-flash`。内置目录改用它现在的真名，是因为"目录列出的 id"应该等于"端点列的 id"，
否则一次 `--refresh-models` 就会列出第二个名字一样的模型。

OpenAI 这一代只认 `max_completion_tokens`，所以内置 provider 的 `max_tokens_field` 跟着改了；
`discover` 保持关闭，因为它的 `/models` 只回 id 清单（P-112）。

### 2.6 与上游的差异

| 差异 | 上游 | 这里 | 为什么 |
|---|---|---|---|
| 刷新触发 | 启动时按配置自动刷新动态 provider，后台进行 | 只有 `--refresh-models` 联网，启动只读缓存 | 启动延迟与离线可测试性优先（P-111） |
| 条件请求 | 存 `etag` / `lastModified`，下次发 `If-None-Match` | 每次全量拉，只记 `fetched_at` | `/models` 响应是几 KB，条件请求要多存两个字段与一条 304 分支（P-113） |
| 合并优先级 | 静态目录与动态目录按 provider 合并 | 手写条目永远优先，新 id 追加 | 用户写下的数值是对端点的判断（P-114） |
| 缺元数据 | 静态目录保证有值 | 跳过该条并在摘要里说明 | 猜出来的上下文长度会算错压缩阈值（P-115） |

---

## 3. 提炼出的 Agent 知识

### 3.1 "有哪些模型"是三个问题的叠加

目录里的每一条同时在回答三件事：这个 id 现在能不能调（账号与端点）、它有多能打（上下文、
输出、模态、档位）、它多贵（单价与分档）。三者的来源不同：第一个来自端点清单，后两个来自
静态目录或端点元数据。

把三者塞进同一个"拉清单"动作，会得到一个"技术上存在、实际上用不了"的目录；只用手写目录，
会得到一个"能算账、但供应商换代就失效"的目录。本切片的做法是让两者叠加，并且明确谁优先。

### 3.2 缓存的失败方式必须比请求便宜

启动路径上的缓存有三个要求：读不懂就当作没有（不能因为一份派生数据起不来）、写失败不影响
本次运行（清单已经在内存里）、失败的 provider 保留旧条目（一次 401 不该把上次成功的清单抹掉）。

`merge_cached` 对坏 JSON 的处理是直接返回原目录，不看版本号以外的任何字段；`_read_cache`
里每条模型单独校验，坏一条丢一条。这些都指向同一个判断：**缓存是加速器，不是事实来源**。

### 3.3 单价与上下文的量级决定"要不要相信端点"

同一个字段，端点给的与目录给的可靠性不同：DeepSeek 的 `/models` 给出 1048576 与 393216，
与官方文档一致；OpenAI 的 `/models` 只给 id。把两种情况塞进一套"缺就补默认"的逻辑，
就会给 embedding 模型配上对话模型的上下文。

这也是上游为什么保留两套机制：生成脚本负责静态数据的准确性，`refresh()` 只负责 id 的时效性。
一个只做 id 刷新的目录不会算错钱。

### 3.4 `off` 是"不发参数"，不是"关掉思考"

七档里 `off` 的语义是"请求体里不带 `reasoning_effort`"。对默认关闭思考的端点是"不思考"，
对默认开启思考的端点（DeepSeek 现在就是）只是"用它的默认档位"。目录无法表达"关掉"，
因为那要一个厂商特有的开关字段。

写文档时把这一点说清楚，比在代码里假装 `off` 等于关闭要好：用户看到 `thinkingLevel=off`
却拿到 `thinking` 块，至少能在文档里找到解释。

---

## 4. 如何验证

### 4.1 离线：包级契约

```bash
uv run pytest packages/braid-coding-agent/tests/test_model_config.py -q
uv run pytest packages/braid-coding-agent/tests/test_model_discovery.py -q
```

`test_model_config.py`（31 条）覆盖：内置目录的 7 条模型与它们的档位、`thinking_levels` 的
声明/校验/去重/与 `reasoning` 的一致性、`discover` 三个字段的读取、以及原有的合并与必填校验。

`test_model_discovery.py`（10 条）用 `httpx.MockTransport` 覆盖：带元数据的采纳、只回 id 时用
provider 兜底、两者都没有时跳过、目录条目优先、缓存往返、HTTP 401、缺 env_key 不发请求、
坏缓存被忽略、响应缺 `data` 时抛错。

本次会话的 pytest 起不来（见 §4.5），同一批**测试函数**被逐个直接调用，结果 31 + 10 条全通过；
`packages/braid-ai/tests/test_models.py` 里的思考档位三组用例（含新加的那条）同样直接调用通过。

### 4.2 进程级：本地端点

```bash
uv run pytest tests/cli/test_refresh_models.py -q
```

测试自己起一个 `ThreadingHTTPServer` 只实现 `GET /v1/models`，然后跑真正的 CLI 进程：
`--refresh-models` 之后 `/models` 里出现带 `端点刷新` 的条目、缓存文件里有两个模型；关掉端点
再跑一次，缓存顶上；端点拒绝连接时只在 stderr 留一行失败，进程照常退出 0；`--help` 里有
新参数；没写 `discover` 的 provider 不会被访问。6 条用例同样以直接调用的方式跑过，全通过
（子进程、本地服务、缓存文件都是真的）。

### 4.3 真实端点（实测记录）

配置里声明一个只在配置里存在的 provider `ds-alt`（同一个 DeepSeek 端点），挂一个占位模型，
然后刷新：

```bash
BRAID_AGENT_DIR=.scratch/s34/agent uv run --env-file .env python -m braid_coding_agent.cli \
  --repl --no-context-files --session-dir .scratch/s34/sessions \
  --model ds-alt/placeholder --refresh-models --cwd .scratch/s34/project
```

```text
模型目录已刷新：新增 2 个模型（缓存 /Users/roy/Workspace/ppi/.scratch/s34/agent/models-cache.json）
  deepseek：新增 0 个
  ds-alt：新增 2 个（deepseek-flash、deepseek-v4-pro）
```

`deepseek：新增 0 个` 是这条输出里最有信息的一行：内置目录与端点清单一致，说明内置条目不是
拍脑袋写的。第二次运行去掉 `--refresh-models`（端点不再被访问），`/models` 仍然列出：

```text
模型目录（3 个 provider，10 个模型）：
·   deepseek/deepseek-flash · DeepSeek V4.1 Flash · 上下文 1048576 · 输出 393216 · 输入 text+image · 思考 off/low/high/max
...
·   ds-alt/deepseek-flash · DeepSeek-V4.1-Flash · 上下文 1048576 · 输出 393216 · 输入 text+image · 思考 off/low/high/max · 端点刷新
·   ds-alt/deepseek-v4-pro · DeepSeek-V4-Pro · 上下文 1048576 · 输出 393216 · 输入 text · 思考 off/low/high/max · 端点刷新
```

用刷出来的模型发一条真实请求（JSON 模式，2 次请求之一）：

```text
{"type": "turn_end", "message": {"role": "assistant", ..., "provider": "ds-alt",
 "model": "deepseek-v4-pro", "thinkingLevel": "off",
 "usage": {"input": 29, "output": 30, "cacheRead": 1920, "reasoning": 28,
           "totalTokens": 1979}, "stopReason": "stop"}}
```

`stopReason=stop` 说明 393216 这个输出上限没有被端点拒绝；`reasoning=28` 说明档位是 `off`
时端点仍然在思考（§2.4 那条限制的现场证据）。

### 4.4 反向实验

| 改动 | 实际结果 |
|---|---|
| `added` 改回"端点返回的全部条目" | `test_configured_values_win_over_the_endpoint` 在 `assert local_result(report).added == ()` 变红——报告说"新增 1 个"，目录里一条也没加 |
| `_levels_from_effort` 去掉无条件加入的 `off` | `test_refresh_adopts_endpoint_metadata` 在 `thinking_levels == ("off","low","high","max")` 变红 |
| `_read_cache` 去掉 `json.JSONDecodeError` 的捕获 | `test_corrupt_cache_is_ignored` 直接抛 `JSONDecodeError`，用户会看到"模型目录读不出来"而不是"忽略缓存" |

三次改动都只撤掉一处判断，对应测试立刻变红，改回去立刻变绿。

### 4.5 已知限制与未完成项

- **启动不自动刷新**：目录会随供应商换代而过期，需要用户手动跑 `--refresh-models`。上游是
  后台刷新，本仓库不想让启动路径依赖网络。
- **没有条件请求**：每次全量拉 `/models`。响应小，但缺 `etag` / `304`。
- **OpenAI 不能发现**：`/models` 只回 id，`discover` 默认关闭；打开它必须同时给
  `discover_context_window` / `discover_max_tokens`，全部模型共用这两个数。
- **只有一种适配器**：内置的 OpenAI 条目走 `openai-completions`（这一代模型同时支持
  `/chat/completions` 与 `/responses`），Responses 专属特性（`prompt_cache_options`、
  hosted tools）没有接。
- **`off` 关不掉思考**：见 §3.4。
- **本次未能跑 `pytest`**：会话后段沙箱的删除操作被安全策略整体拒绝，`tempfile` 的
  "创建探测文件再删掉"失败，`tempfile.gettempdir()` 于是找不到任何可用目录，pytest 的
  `tmp_path` 与 ruff 的磁盘缓存都随之不可用。绕开的办法是：静态检查改用
  `ruff check --no-cache` 与 `pyright`（均通过），测试改用 `.scratch/` 下的临时脚本
  **直接调用测试函数**（每个用例一个真实目录），共 47 条断言全通过；真实端点链路另外用
  CLI 手工跑通（§4.3）。环境恢复后仍需跑一次 `make verify`，它会把这些断言纳入常规回归。
