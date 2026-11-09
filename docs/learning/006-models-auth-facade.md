# 006 — 模型注册、凭证与 Stream Facade（S04）：把"用哪个模型、以谁的身份、走哪条传输"拆开

> 对应 PLAN.md：**S04 模型注册、凭证与 Stream Facade**
> 上游基线：Pi 1.4.0（见 [source-baseline.md](./source-baseline.md)）
> 本次提交范围：`braid_ai/auth.py`、`braid_ai/models.py`、
> `braid_ai/providers/faux.py` 与 `braid_ai/providers/openai_compat.py` 的协议适配、
> `packages/braid-ai/tests/test_auth.py`、`test_models.py`、`conftest.py`、
> `examples/s04_models.py`、PARITY P-17/P-18

---

## 0. 一句话结论

`Models` 是一个薄对象：一张 provider 表、一条凭证解析链、两个流式入口。它的价值来自
**它没做的三件事**——不管理模型数据（那是 `Model`）、不发请求（那是 `Provider`）、
不存凭证（那是 `AuthResolver`）。三件事分开之后，同一个 Provider 在"环境变量 / 配置文件 /
显式传参"之间切换时，传输代码一行都不用改。

一次 `stream_simple` 调用穿过本切片的全部机制：

```mermaid
flowchart LR
    A["调用方<br/>Models.stream_simple"] --> B{"provider 在表里吗"}
    B -- 否 --> E1["ModelsError code=provider<br/>Unknown provider"]
    B -- 是 --> C{"上下文里有图片<br/>而模型不收图片"}
    C -- 是 --> E2["ModelsError code=provider<br/>does not accept image input"]
    C -- 否 --> D["凭证解析<br/>显式参数 → 环境变量 → 配置文件"]
    D -- 都解析不到 --> E3["ModelsError code=auth<br/>Provider is not configured"]
    D -- 拿到 Key 或 keyless --> F["思考级别钳制<br/>high 在非 reasoning 模型上变 off"]
    F --> G["Provider.stream_simple<br/>返回内层事件流"]
    G --> H["调用方消费事件流<br/>此后的失败都是流内 error 事件"]
```

---

## 1. 原项目如何实现

### 1.1 三张表，一条路径

上游把"模型"相关的东西分成三份，`models.ts`（1300 行，含接口注释与图像/分类器分支）只负责把它们接起来：

| 职责 | 上游落点 | 数据结构 |
|---|---|---|
| 模型目录 | `Model` 类型 + `providers/*.models.ts`（脚本从 JSON 生成） | 纯数据，无行为 |
| 传输 | `Provider` 接口 + 各 `api/*.ts` 适配器 | `stream`/`streamSimple` 返回事件流 |
| 凭证 | `auth/types.ts` 的 `CredentialStore` / `ApiKeyAuth` / `OAuthAuth` | 按 provider id 一份凭证 |

`ModelsImpl` 持有一个 `private providers = new Map<string, Provider>()`，
`setProvider` 就是 `providers.set(provider.id, provider)`——同 id 覆盖，没有"先删再插"。
`getModel(provider, id)` 到对应 provider 的 `getModels()` 里线性查找。
查不到返回 `undefined`，不抛异常：模型目录可能还没刷新，查询失败是常态。

`getModels` 的契约写得很明确（`models.ts` 接口注释）：**实现不允许抛异常；抛了由
`Models` 当作"没有模型"处理**。这条规则在 Python 侧被完整保留（`_safe_models`）——
一个目录暂时不可用的 provider 不应该让整个模型列表读取失败。

### 1.2 凭证解析：优先级，以及"每次请求前重新解析"

`auth/resolve.ts` 的 `resolveProviderAuthWithSignal` 是凭证解析的唯一入口，顺序是：

```mermaid
flowchart TD
    A["请求带来 apiKey 了吗"] -- 有 --> B["用请求里的<br/>（显式参数最高）"]
    A -- 没有 --> C{"credential store<br/>里有该 provider 的凭证吗"}
    C -- 有 --> D{"凭证类型"}
    D -- oauth --> E["必要时刷新 Token<br/>再派生请求头"]
    D -- api_key --> F["用存储的 key"]
    C -- 没有 --> G["ambient 来源<br/>环境变量 / AWS profile / ADC 文件"]
    G -- 解析到 --> H["用 ambient 的 key"]
    G -- 解析不到 --> I["返回 undefined<br/>Models 抛 Provider is not configured"]
```

三个值得记住的细节：

1. **"存储的凭证拥有优先权，ambient 只在什么都没存时兜底"**（源码注释原话：
   *"A stored credential owns the provider: ambient/env is consulted only when
   nothing is stored"*）。这条规则避免"登录过之后又被机器上残留的旧环境变量覆盖"。
2. **解析发生在每次请求之前**，不是启动时一次。`Models.applyAuth` 在每个 stream 调用里
   都跑一遍 `getAuth`。原因写在 PLAN S04「学到什么」第二条：长任务里 OAuth Token 会在
   中途过期并轮换，启动时缓存一份等于把"启动时刻的凭证"用到进程结束。
3. **环境变量名由 Provider 声明**，不在解析器里硬编码。`envApiKeyAuth(name, ["DEEPSEEK_API_KEY"])`
   把一个清单交给 Provider 工厂，`deepseekProvider()` 因此只有 15 行。新增一家厂商不需要
   改解析代码，只需要在自己的 provider 定义里列出变量名。

### 1.3 `lazyStream`：为什么 `Models.stream` 永远返回一个合法流

上游 `Models.stream` / `streamSimple` 都不直接调用 Provider，而是包一层 `lazyStream`：

```mermaid
sequenceDiagram
    participant C as 调用方
    participant M as Models
    participant O as 外层流
    participant S as setup 任务
    participant P as Provider
    C->>M: stream(model, context, options)
    M->>O: 创建空流
    M->>S: setup() 不等待
    M-->>C: 立刻返回外层流
    S->>S: requireProvider + applyAuth
    alt setup 失败
        S->>O: push error 事件（一条 AssistantMessage）
        S->>O: end(message)
    else setup 成功
        S->>P: provider.stream(...)
        loop 每个事件
            S->>O: 转发
        end
        S->>O: end(最终消息)
    end
    C->>O: 异步迭代事件
```

`lazy.ts` 里 `lazyStream` 的注释说明了动机：*"Returns a stream synchronously while
running async setup (auth resolution, lazy module loading) behind it. Setup failures
terminate the stream with an error event."* 三件事被这层包装统一了：

- **调用方永远拿到流**，不用区分"同步失败"和"异步失败"两种错误形态；
- **失败是一条消息**（`createSetupErrorMessage` 构造 `stopReason: "error"` 的
  `AssistantMessage`），能直接写进转录——这正是 S05 的 Agent Loop 需要的形状；
- **动态导入的 API 模块**（`lazyApi`）也走同一条路，模块加载失败同样是流内错误。

### 1.4 能力钳制：`clampThinkingLevel` 的真实调用点

`models.ts` 导出两个公共函数：

- `getSupportedThinkingLevels(model)`：`reasoning: false` 只返回 `["off"]`；`true` 返回基础
  五档，`xhigh`/`max` 需要 `model.thinkingLevelMap` 显式声明（值为 `null` 表示明确禁用）。
- `clampThinkingLevel(model, level)`：**先向上找，再向下找**。请求 `high` 而模型支持
  `xhigh` 时结果会是 `xhigh`。

调用点不在 `Models` 里，而在每个 API 适配器共用的 `api/simple-options.ts`：
`resolveSamplingParams` 先钳制，再按级别取采样参数；`buildBaseOptions` 把
`SimpleStreamOptions` 展开成真正的请求选项。也就是说钳制发生在**"简单选项 → 厂商选项"
的翻译层**，`Models` 只负责把请求送达。

"记录实际级别"的落点在 `agent-loop.ts`：最终消息上
`Object.assign(await response.result(), { thinkingLevel: config.reasoning ?? "off" })`。
钳制后的级别跟着消息走，写进转录，事后能回答"这一轮到底用了多强的思考"。

---

## 2. 本次做了什么

### 2.1 文件映射

| 上游 | Python | 说明 |
|---|---|---|
| `models.ts` 的 `Models` / `Provider` | `braid_ai/models.py`（470 行） | 注册表、分发、错误类型、钳制函数 |
| `auth/types.ts` + `auth/resolve.ts` + `auth/helpers.ts` | `braid_ai/auth.py`（148 行） | 协议 + 三个解析器，OAuth 与凭证存储不移植 |
| `auth/credential-store.ts` | 无 | 登录流不移植（PLAN §2.6） |
| `models-store.ts`（目录持久化） | 无 | 目录刷新是 S04 非目标 |
| `api/simple-options.ts` 的 `clampThinkingLevel` 调用 | `models.py` 的 `clamp_thinking_level` + `Models.stream_simple` | 钳制放在分发前，见 §2.2-3 |
| `providers/deepseek.ts` 的 `envApiKeyAuth` | `Provider.env_keys` + `EnvAuthResolver` | 声明与解析分开 |

改动的现有文件：`providers/faux.py`（补 `id`/`env_keys`/`get_models`）、
`providers/openai_compat.py`（补三个构造参数与同名属性）、`braid_ai/__init__.py`（导出面）。

### 2.2 五个关键决策

**① `AuthResolver` 收 Provider 对象，不收 provider 名字符串。**

PLAN 草图写的是 `resolve(self, provider: str)`。按草图实现会立刻撞上一个问题：解析器要按
`env_keys` 查环境变量，只拿到一个字符串就没有 `env_keys`。绕过去的办法有两种——把
"provider 名 → 变量名"的映射复制进解析器，或者让 `Models` 先查表再把值传进来。前者把
Provider 的声明变成了两处维护，加一家厂商要改两个文件。所以这里让协议层表达依赖：

```python
class HasEnvKeys(Protocol):
    id: str
    env_keys: Sequence[str]

class AuthResolver(Protocol):
    def resolve(self, provider: HasEnvKeys) -> str | None: ...
```

`HasEnvKeys` 只含两个字段，`auth.py` 因此不依赖 `models.py`（避免循环导入），
凭证解析也不需要"能发请求"这个它用不到的能力。

**② `env_keys` 为空 = keyless，不算配置错误。**

faux 和本地推理服务没有 Key。上游用"每个 provider 都必须有 `apiKey` auth，由 `resolve()`
报告是否已配置"来表达这件事；Python 侧没有 auth 对象，用 `env_keys` 是否声明来表达：
声明了变量名却解析不到 → `Provider is not configured`；没有声明 → 免凭证，`api_key=None`
照常分发。这条规则让 `FauxProvider` 零改动就能注册（它本来就该是 keyless）。

**③ 钳制放在 `Models.stream_simple`，同时导出为公共函数。**

上游把钳制放在适配器的翻译层，因为它要按级别选采样参数。Python 侧 S03 的适配器只把
`reasoning` 翻成 `reasoning_effort`，没有按级别选参数的需求；把钳制放在 `Models` 让
"Provider 收到的就是钳制后的值"成为可断言的事实（`test_stream_simple_forwards_the_clamped_level`）。
`clamp_thinking_level` 同时是对外函数，S05 的 Agent Loop 要用它把实际级别写到消息上
（对应上游 `agent-loop.ts` 的那行 `Object.assign`）。

**④ 两个入口，两种错误纪律。**

`stream` 对应上游 `lazyStream`：同步返回流，setup 失败变成 `error` 事件。
`stream_simple` 把可判定的检查（provider、能力、凭证）提到返回流之前，失败同步抛
`ModelsError`。这条分歧是刻意的，PARITY P-17 记录了代价。它对应两类消费者：
Agent Loop 要"错误是数据"，应用代码要"启动前就知道配错了"。

**⑤ 注册时校验目录内 id 唯一，但目录读不出来就跳过校验。**

`provider/model` 是唯一标识，目录里出现两个同 id 会让查找结果取决于列表顺序，所以
`set_provider` 扫一遍。扫描用 `_safe_models`，与 `list_models` 同一条 best-effort 规则：
一个 `get_models()` 会抛的 provider 仍然能注册（它的目录此刻不可用，不代表它不能发请求）。

### 2.3 与 PLAN 草图的差异

| PLAN 草图 | 实现 | 原因 |
|---|---|---|
| `AuthResolver.resolve(provider: str)` | `resolve(provider: HasEnvKeys)` | 解析器需要 `env_keys`，见 §2.2-1 |
| `Provider` 协议只有 `id` + 两个 stream | 多 `env_keys` 与 `get_models()` | 凭证声明与目录来源都在 Provider 上；PLAN 的「坑」第一条本身要求 Provider 自带 `env_keys` |
| `Models.__init__(*, auth=None)` | 多一个 `clock` 参数 | 错误消息时间戳与流计时需要可控时钟（测试与 golden） |
| `list_models()` | `list_models(provider_id=None)` | 按 provider 过滤是注册表最自然的查询，调用方不需要自己 filter |
| — | `get_provider()` | 分发需要查表；公开出来让测试能断言"替换到底换掉了谁" |

### 2.4 与 Pi 的行为差异

两条，已记入 [PARITY.md](../../PARITY.md)：

- **P-17**：`stream_simple` 在返回流之前同步抛 `ModelsError`；上游 `streamSimple` 走
  `lazyStream`，同样的失败会变成一个 `error` 事件。
- **P-18**：凭证层级没有 OAuth 与凭证存储，配置文件顶替"存储凭证"那一级；链的形状
  （显式 > 环境 > 文件）不变。

`Model.thinkingLevelMap` 未建模，记在 PARITY §2「保留但未建模」：`xhigh`/`max` 因此永远
不可用，钳制时落到 `high`。

### 2.5 行数核算

| 文件 | 行数 | 构成 |
|---|---|---|
| `braid_ai/models.py` | 470 | 模块文档 40 + 错误 24 + 钳制 55 + Provider 协议 45 + `Models` 227 + 内部函数 55 + 导出 |
| `braid_ai/auth.py` | 148 | 模块文档 30 + 两个协议 + 三个解析器 |
| `test_models.py` | 544 | 33 个用例（含 8 个钳制参数化） |
| `test_auth.py` | 144 | 11 个用例 |
| `examples/s04_models.py` | 307 | 六个可独立阅读的演示段落 |

`models.py` 里真正的方法代码不到 200 行，其余是文档字符串——本项目的注释密度是按
"半年后能直接读懂为什么"设计的（PLAN §3.5）。

---

## 3. 提炼出的 Agent 知识

### 3.1 凭证为什么要在每次请求前解析

这是 Harness 与"一次性脚本"最明显的分界之一。脚本可以 `os.environ["KEY"]` 读完就用；
Harness 一次会话可能跑几小时，期间：

- OAuth access token 会过期，需要 refresh token 换新的；
- 企业网关的短期凭证（STS、SSO）会轮换；
- 用户可能在中途切模型、切 provider（S12），凭证来源随之改变。

把解析做成"请求前的函数"，这三点都不需要额外的失效机制：下一次请求自然拿到新值。
代价是每个请求多一次解析开销（读环境变量、读文件），可以忽略；换来的是"凭证永远是
当前有效的"这一条不需要验证的假设。`test_config_file_resolver_rereads_the_file_on_every_call`
固定了这条性质。

### 3.2 失败时机是 API 契约的一部分

同样是"缺凭证"，`stream` 与 `stream_simple` 给出两种失败形态，因为它们服务两种调用方式：

```mermaid
flowchart LR
    subgraph 同步抛
        A1["stream_simple"] --> A2["配置错误立刻暴露"]
        A2 --> A3["调用方决定 recover 还是退出"]
    end
    subgraph 流内 error
        B1["stream"] --> B2["错误成为一条消息"]
        B2 --> B3["写进转录，模型下一轮能看到<br/>上一次尝试失败了"]
    end
```

第一类调用方是应用代码：CLI 启动、按钮点击。配置错了就要立刻告诉用户，等待一个必然
报错的流没有意义。第二类调用方是 Agent Loop：它把每次模型调用的结果（成功或失败）都
写进转录，失败是对话历史的一部分，下一轮模型能看到"上次调用失败了"。如果这里抛异常，
Loop 的每一层都要 try/except，漏一层就丢消息。

**判断标准**：错误的判定是否依赖"流开始之后才能知道的信息"。auth、能力校验、未知
provider 都在发起请求前可判定；HTTP 500、SSE 断流、`finish_reason` 缺失都必须在流里。
前者可以提前，后者必须编码。

### 3.3 能力钳制为什么向上优先

`clamp_thinking_level` 的查找顺序是"从请求档位向上找到顶，再向下退"。上游能出现的典型
场景：请求 `minimal`，模型目录把 `minimal` 标成不可用（`thinkingLevelMap` 里为 `null`）
但保留 `low`，结果是 `low`。先向下的做法会得到 `off`——用户想要一点思考，结果得到完全
关闭，"降一档"变成了"关掉能力"。

Python 侧没有 `thinkingLevelMap`，`xhigh`/`max` 永远不可用，向上分支的唯一表现是
"`xhigh` 找不到更强的档位，退回 `high`"。规则与上游一致，行为落在"宁可强"这一侧：
代价是可能比预期贵一点，收益是用户表达的"我要更强"不会悄悄消失。

### 3.4 面试问题

1. **为什么 `Models` 不直接持有 HTTP 客户端？** 因为模型切换、重试、测试注入都需要
   替换传输层，而目录与凭证不该跟着换。`Model` 是数据（可序列化、可比较），
   `Provider` 是行为（持有连接池、超时策略）。
2. **凭证解析为什么不做缓存？** 见 §3.1。缓存需要失效策略，而"每次解析"让失效问题
   消失。文件读写的开销在毫秒级，相对一次模型请求可以忽略。
3. **`set_provider` 同 id 覆盖、不报错，风险是什么？** 静默替换会让"我注册了但没生效"
   变成可能。上游接受这个风险，因为注册表是运行时拼装的（扩展、测试、动态 provider），
   替换是正常操作；真正需要防的是目录内 id 重复，那会破坏唯一标识。
4. **`stream` 的 setup 失败为什么要构造一条完整的 `AssistantMessage`？** 因为转录里
   只存消息。错误如果只存在于异常对象里，恢复会话后没人知道这一轮发生过什么。

---

## 4. 如何验证

### 4.1 命令与真实输出

```bash
$ uv run pytest packages/braid-ai/tests/test_models.py -q
.................................                                        [100%]
33 passed in 0.14s

$ uv run pytest packages/braid-ai/tests/test_auth.py -q
...........                                                              [100%]
11 passed in 0.23s

$ uv run python examples/s04_models.py
注册后目录: ['deepseek/deepseek-chat', 'deepseek/deepseek-reasoner']
替换后目录: ['deepseek/deepseek-reasoner']
...
显式参数   → Provider 收到的 api_key = key-explicit
环境变量   → Provider 收到的 api_key = key-from-env
配置文件   → Provider 收到的 api_key = key-from-file
...
code = auth
message = Provider is not configured: deepseek。三种设置方式：StreamOptions(api_key=...)，
环境变量（DEEPSEEK_API_KEY, DEEPSEEK_ALT_KEY），或在 AuthResolver 的配置文件里给 "deepseek" 一项。
...
deepseek-chat: 支持 ['off']
  请求 high   → 实际 off
deepseek-reasoner: 支持 ['off', 'minimal', 'low', 'medium', 'high']
  请求 high   → 实际 high
...
stream() 事件: ['error']
stream_simple() 同步抛出: code=auth
faux 分块: 2 段，拼回 -> 从注册表里找到我，然后我回答了这句话。
完成：以上全部离线运行，没有发出任何网络请求。

$ make verify
uv run ruff check .            All checks passed!
uv run ruff format --check .   33 files already formatted
uv run pyright                 0 errors, 0 warnings, 0 informations
uv run pytest -q               244 passed in 1.23s
```

### 4.2 覆盖了什么

| 契约 | 证据 |
|---|---|
| 注册、查找、同 id 替换 | `test_set_provider_registers_models_for_lookup`、`test_set_provider_replaces_on_same_id` |
| 目录内重复 id 报错 | `test_set_provider_rejects_duplicate_model_ids` |
| 目录读取 best-effort | `test_list_models_skips_a_provider_that_raises` |
| 分发到正确的 Provider | `test_stream_simple_dispatches_to_the_owning_provider`、`test_stream_dispatches_to_the_owning_provider_and_forwards_events` |
| 凭证四级优先级 | `test_explicit_api_key_wins_over_env_and_file`、`test_env_wins_over_config_file`、`test_config_file_is_used_when_env_is_missing` |
| 不传 options 也把凭证送到 Provider | `test_stream_passes_resolved_credentials_when_caller_gives_no_options` |
| 缺凭证错误可行动、不含密钥 | `test_missing_credentials_raise_an_actionable_error` |
| keyless provider 免凭证 | `test_keyless_provider_needs_no_credentials` |
| `stream` 的 setup 失败进流 | `test_unknown_provider_becomes_an_error_event_for_stream`、`test_provider_failure_before_returning_a_stream_becomes_an_error_event` |
| 能力钳制 | `test_clamp_thinking_level`（8 组参数）、`test_stream_simple_forwards_the_clamped_level` |
| 图片能力校验 | `test_image_input_is_rejected_by_text_only_models`、`test_image_input_becomes_an_error_event_for_stream`、`test_image_input_is_allowed_for_vision_models` |
| 选项不被原地修改 | `test_stream_simple_does_not_mutate_caller_options` |
| 真实 Faux Provider 的协议适配 | `test_faux_provider_satisfies_the_provider_protocol_end_to_end` |

### 4.3 反向验证

两处实际发生过的"先失败后修复"：

1. `set_provider` 的第一版实现直接调 `provider.get_models()` 做重复 id 校验；
   `test_list_models_skips_a_provider_that_raises` 立刻报错（`BrokenProvider` 在注册阶段
   就抛了）。这暴露出"注册校验"与"目录读取"用了两套错误规则，改成统一的 `_safe_models`
   后两条同时通过——测试抓到的是设计不一致，不是测试写错。
2. 写完 `_forward` 后审阅发现：调用方不传 `options` 时，解析出的凭证无处安放
   （`merged = None` 直接送给 Provider），"用环境变量"这条路只走通了一半。
   `test_stream_passes_resolved_credentials_when_caller_gives_no_options` 固定修复结果；
   修复前的代码在这个用例里 `provider.calls[0][2]` 是 `None`，断言必然失败。

`test_missing_credentials_raise_an_actionable_error` 里的 `sk-should-never-leak` 是
**防御性断言**：它在另一个 provider 的环境里真实存在，断言的是"错误消息只写变量名、
不写值"这条实现约定。这条没有做故障注入验证，属于人工复核后固化成测试。

### 4.4 尚未覆盖 / 已知限制

- **没有真实的厂商目录**：`DEEPSEEK_MODELS` 写在示例里，字段值是手填的。上游的目录由
  `scripts/generate-models.ts` 从 JSON 生成，含 40+ 家厂商的完整数据。本切片验证的是
  "注册与分发"机制，不验证目录数据准确性。
- **`stream` 的外层转发没有做背压**：内层流生产多快，外层就缓冲多少（S02 的
  `EventStream` 本身无上限）。上游 `lazyStream` 同样没有，属于 S14 的可选优化。
- **取消只在内层生效**：`stream` 的转发任务不额外检查 `signal`，取消由 Provider 感知并
  产生 `aborted` 事件；转发层只是搬运。S08 做外部取消时需要复查这里。
- **`baseUrl` 与 headers 的覆盖**：上游 `applyAuth` 支持凭证派生出的 `baseUrl`
  （GitHub Copilot）与请求头，Python 侧没有建模——目标端点不需要。
- **测试临时目录**：`tmp_path` fixture 在限制了文件系统写入范围的环境里会失败（它要在
  `/private/var/folders` 下建固定目录），所以 `conftest.py` 提供了基于 `tempfile` 的
  `config_dir`。这条限制属于运行环境，不影响生产代码。

---

## 5. 下一步

S05 最小 Agent Loop 会第一次消费本切片：

- 它调用的是 `Models.stream`（流内错误），需要在 `stop_reason="error"` 时把消息写进转录；
- `thinking_level` 要由 Loop 写到最终消息上（对应上游 `agent-loop.ts` 的
  `Object.assign`），`clamp_thinking_level` 已经就位；
- `StreamFn` 的签名与本切片的 `stream` 一致，S05 可以先用 faux，再把真实 Provider 接上做对照。
