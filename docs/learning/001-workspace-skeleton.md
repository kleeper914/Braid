# 001 — 工作区骨架（S00）：让 `uv sync` 一次装好可验证的环境

> 对应 PLAN.md：**S00 工程骨架与验证基线**
> 上游基线：Pi 1.4.0（详见 [source-baseline.md](./source-baseline.md)）
> 本次提交范围：仓库根 `pyproject.toml`、三个成员包骨架、冒烟测试、Makefile、文档

---

## 1. 原项目如何实现

### 1.1 上游是怎么组织的

Pi 是一个 TypeScript/npm 多包仓库，`packages/` 下 11 个包，**依赖关系靠各包 `package.json` 里的精确版本**维持锁定：

```text
packages/agent/package.json
  dependencies: { "@earendil-works/braid-ai": "1.4.0", "typebox": "1.3.27" }

packages/coding-agent/package.json
  dependencies: { ".../braid-ai": "1.4.0", ".../braid-agent-core": "1.4.0",
                  ".../braid-mcp": "1.4.0", ".../braid-tui": "1.4.0",
                  ".../pi-codemode": "1.4.0", diff, ignore, minimatch, yaml, ... }
```

由此可以读出三件事，它们直接决定了 Python 侧怎么建 workspace：

1. **依赖方向是硬编码在清单里的**，不靠目录约定。`ai` 的 `package.json` 里没有 `braid-agent-core`，
   所以 `braid-ai` 在结构上不可能反向依赖 Agent。
2. **内部包用精确版本互相引用**（全部 `1.4.0`），即"同版本发布、一起升级"。
3. **`coding-agent` 的依赖面远大于前两个包**（还拉进 `braid-mcp` / `braid-tui` / `pi-codemode`），
   这正是 PLAN.md 把 `coding-agent` 定为"Tier A 核心 + Tier C 产品化"、而不是整体移植的原因。

对 Python 侧的映射：

| 上游机制 | Python 对应物 | 差别 |
|---|---|---|
| npm workspaces + 精确版本 | `[tool.uv.workspace]` + `[tool.uv.sources] workspace = true` | 版本号不再用于锁定内部包，成员直接解析到本地源码 |
| 每包独立 `package.json` | 每包独立 `pyproject.toml` | 同 |
| `npm install` | `uv sync` | 单一 `.venv`，一次装完全部成员 |
| `vitest` / `tsc` 各自安装 | 根 `[dependency-groups] dev` | 工具链只在根声明，成员不重复装 |

### 1.2 上游的"最小可验证单元"长什么样

读 `packages/agent/README.md` 与 `packages/agent/src/agent-loop.ts` 可以确认，
Pi 的验证基线是**事件序列**，不是"能跑起来"：

```text
agentLoop(prompts, context, config, signal, streamFn)
        → EventStream<AgentEvent, AgentMessage[]>

prompt("Hello")
├─ agent_start
├─ turn_start
├─ message_start {user}      ← 用户消息只有 start/end，没有 update
├─ message_end   {user}
├─ message_start {assistant}
├─ message_update {partial}  ← 仅助手消息有增量
├─ message_end   {assistant}
├─ turn_end      {message, toolResults: []}
└─ agent_end     {messages}
```

`EventStream` 本体（`packages/ai/src/utils/event-stream.ts`，135 行）只做四件事：
非阻塞 `push`、`end` 唤醒**所有**等待者、`result()` 返回最终结果的 Promise、
以及"只有亲眼看到 start 的响应才计时"的 `durationMs` 保护。这四件事就是 S02 的契约来源。

**为什么先讲这个**：骨架切片（S00）看起来"只是配置文件"，但它的验收标准必须和对齐目标同源——
后面每个切片的 `make verify` 都要跑在同一套事件/JSON 契约上。骨架一旦允许"先跑起来再说"，
后面 19 个切片就会各自发明验证方式。

---

## 2. 本次做了什么

### 2.1 文件与映射

```text
ppi/                                  ← uv workspace 根（本次新建/改写）
├── pyproject.toml                    ★ 改写：workspace + dev 工具链 + 四个工具的配置
├── .python-version                   保持 3.12（PLAN §3.3）
├── uv.lock                           ★ 生成并提交
├── Makefile                          ★ 新建：sync / verify / test / lint / fmt
├── packages/
│   ├── braid-ai/
│   │   ├── pyproject.toml            ★ httpx + jsonschema
│   │   └── src/braid_ai/__init__.py     ★ __version__
│   ├── braid-agent/
│   │   ├── pyproject.toml            ★ 依赖 braid-ai（workspace）
│   │   └── src/braid_agent/__init__.py  ★
│   └── braid-coding-agent/
│       ├── pyproject.toml            ★ 依赖 braid-ai + braid-agent（workspace）
│       └── src/braid_coding_agent/__init__.py  ★
├── tests/test_smoke.py               ★ 跨包冒烟：三包可导入且版本非空
└── docs/learning/                    ★ 本目录（文档纪律见 AGENTS.md）
```

依赖方向由两份文件同时约束：`pyproject.toml` 的 `dependencies` 决定**能装到什么**，
将来的 `tests/test_import_boundary.py`（S01）决定**实际导入了什么**。

```text
braid_ai  ←  braid_agent  ←  braid_coding_agent
  │           │              │
httpx        (无第三方)      (暂无)
jsonschema
```

### 2.2 五个关键决策与取舍

**① 仓库根就是 workspace，不新建 `python/` 子目录**

PLAN §3.1 假设"TS 与 Python 同仓库并列"，所以把 Python 放在 `python/`。本仓库不成立：
TS 参考实现已经在 `pi/` 这个只读兄弟目录里，根目录也已有 `pyproject.toml` / `.python-version`，
且 `AGENTS.md` 要求学习文档写在根的 `docs/learning/`。
**取舍**：PLAN 里所有 `python/...` 路径在本文档体系中等价于仓库根 `.../`；换来的是
"在项目根敲 `uv sync`"这一条最短路。

**② 根项目 `package = false`，但把三个成员写成依赖**

uv 的默认行为是"只同步根项目及其依赖"，虚拟根不依赖成员时，`uv sync` 只会装工具链、
**不会装成员包**（实测：首轮只装了 10 个包，`braid-ai` 不在其中）。两种修法：
`uv sync --all-packages`（要用户记住额外参数），或让根依赖成员（裸 `uv sync` 即可）。
选后者。
**取舍**：根 `[project].dependencies` 变成一份"聚合清单"，不是真实运行时依赖——
用一个显式注释标明它的用途，避免后人误以为根是个可发布的伞包。

**③ 每个成员用 `src/<module>` + `uv_build`**

`uv_build` 随 uv 一起分发，不需要额外下载 hatchling/setuptools；`src` 布局让
"没装进环境就一定 import 失败"，边界问题在第一次运行时暴露，而不是在代码评审时。
**取舍**：`uv_build` 较新（0.11.x），若未来行为变化需回退到 hatchling；已在锁文件中固定版本。

**④ 内部依赖走 `workspace = true`，版本范围交给 `uv.lock`，不用 `==`**

PLAN §3.6-8 写"依赖用 `==` 精确版本"。这一条在 npm 语境下成立（内部包必须同版本），
但在 uv workspace 里**方向反了**：可复现性由 `uv.lock` 保证，`pyproject` 里的 `==`
只会在多包共享依赖时制造无法同时满足的约束，并阻断安全升级。
**取舍**：`pyproject.toml` 写 `>=0.28` 这类下界，`uv.lock` 锁精确版本；
`uv sync --frozen` + `uv lock --check` 在 CI 里防止漂移。

**⑤ 预置 `httpx` / `jsonschema`，但不预置 `rich` / `prompt_toolkit` / `wcwidth`**

前两个是 Tier A 主线**唯一**的第三方运行时依赖（S03 的流式 HTTP、S06 的工具参数校验），
现在锁定可以避免后续每个切片都改锁文件；后三个属于 S16/S20 的呈现层，
提前装进环境只会让"环境里躺着一堆没用的包"。
**取舍**：S00 的测试并不 import 它们，属于"为下一步预置"；如果后续接口变化，
用 `uv add` 调整即可，代价很小。

### 2.3 与 PLAN.md 的差异清单

> 下表是骨架落地时与 PLAN.md v1 的差异。**其中 5 条已回写进 PLAN.md v1.1**（仓库根即工作区、
> 文档路径、测试布局、依赖策略、`import-linter`），从 S01 起直接以 v1.1 为准；保留本表是为了记录"当时为什么这么定"。

| PLAN.md | 本次实现 | 原因 |
|---|---|---|
| `python/` 为 workspace 根 | 仓库根 | `pi/` 已是只读兄弟目录（见 ①） |
| `python/docs/notes/SXX.md` | `docs/learning/NNN-*.md` | 本仓库 `AGENTS.md` 的文档纪律优先 |
| 依赖 `==` 精确版本 | 范围 + `uv.lock` | 见 ④ |
| 根 `tests/test_wire.py` 等 | 包内 `packages/*/tests/`，根 `tests/` 只放跨包契约 | 见 §3 的布局说明 |
| S00 上游源码含根 `package.json`、`AGENTS.md` | 不可得 | 本地 `pi/` 只保留 `packages/`（见 source-baseline §3） |
| 可选 `import-linter` | 不引入，S01 用 subprocess 断言 | AGENTS.md 优先标准库，少一个依赖 |

---

## 3. 提炼出的 Agent 知识

**① 包边界不是洁癖，是测试策略的前提。**
PLAN §3.2 把边界写成三条禁令，但真正的收益在测试侧：`braid_ai` 不认识 Agent，所以 Provider
可以用 `MockTransport` 单独测；`braid_agent` 不认识文件系统，所以 Agent Loop 可以在纯内存里测；
编码工具只依赖 `Operations` 协议，所以同一套工具能在本地目录、内存 FS、SSH 环境之间替换。
**没有边界，这三类测试都得靠 mock 大对象，最终没人写。**

**② "能导入到不该导入的东西"是最廉价的边界腐化路径。**
Python 不像 npm 有严格的包解析清单：单一 `.venv` 里所有成员互相可达，`import braid_agent`
在 `braid_ai` 里**运行时不会报错**。所以 npm 的 `package.json` 天然提供的隔离，Python 需要额外机制补：
`pyproject.toml` 的依赖声明（安装期）+ 子进程 `sys.modules` 断言（运行期）。
后者放在 S01，理由是"先有包，才谈得上边界"。

**③ 可复现构建的四个要素，缺一个就回到"在我机器上能跑"。**
解释器固定（`.python-version` = 3.12）+ 锁文件（`uv.lock`）+ 工具链固定在项目里
（dev group 里的 ruff/pyright，而不是 `brew install` 的全局版本）+ 离线默认
（`pytest` 默认 `-m "not network"`）。这四条在 S00 定下，后面每个切片都白拿。

**④ 骨架切片的价值随时间指数上升。**
19 个后续切片、每个至少跑一次 `make verify`：骨架里一个"格式检查永远红"的坏配置，
会在每次提交时消耗一次注意力，并被逐渐训练成"忽略红色输出"。所以本次宁可多花时间
把 ruff/pyright/pytest 三条链路都调到 0 error，也不留 `# noqa`。

**⑤ 事件流是 Harness 的公共 API，不是 UI 的实现细节。**
`EventStream` 只有 135 行，却承担了"Provider 失败不抛穿透""消费者慢不丢事件""最终结果只设置一次"
三个不变量。S02 要重写它时，判断标准不是"能 `async for`"，而是这三条在并发/取消下仍然成立。

---

## 4. 如何验证

### 4.1 命令与真实输出

```bash
$ uv sync
Resolved 26 packages
Prepared 5 packages
Installed 14 packages      # 含 braid-ai / braid-agent / braid-coding-agent 三个可编辑安装
```

（耗时行随机器变化，故略去；关键是最后三行出现 `braid-ai` / `braid-agent` / `braid-coding-agent`
且标注为本地路径，见下。）

```bash
$ make verify
uv run ruff check .              → All checks passed!
uv run ruff format --check .     → 4 files already formatted
uv run pyright                   → 0 errors, 0 warnings, 0 informations
uv run pytest -q                 → 3 passed in 0.05s
```

pyright 确实解析了文件（不是"空跑 0 error"）：

```bash
$ uv run pyright --outputjson | python3 -c "import json,sys; print(json.load(sys.stdin)['summary'])"
{'filesAnalyzed': 3, 'errorCount': 0, 'warningCount': 0, 'informationCount': 0, ...}
```

（`filesAnalyzed: 3` 证明真的分析了三个 `__init__.py`，不是"没有文件所以 0 error"。）

干净环境复现（把 `pyproject.toml`/`uv.lock`/`packages`/`tests` 拷到临时目录）：

```bash
$ uv sync --frozen   # 不解析索引，只用锁文件
$ uv run pytest -q   # 3 passed
```

### 4.2 尚未覆盖 / 已知限制

- **未验证 Windows**：PLAN 把 Windows 后置（路径与进程组差异大），本次同样跳过。
- **未接 CI**：PLAN §6.6 的 workflow 等 S13 有 CLI 之后再建，现在建等于空转。
- **pyright 只覆盖 `src`**：测试里大量 fixture 会让 strict 噪音盖过收益；
  若要强制，可后续用 execution environment 单独放宽。
- **`pi/` 快照不含 `.git`**：本地无法 `git log`。基线靠"commit SHA + `packages` 子树哈希
  + 指纹表"三件套固定（见 source-baseline §1–§3），换快照时按该文件 §6 的流程重算。
- **没有 `PARITY.md` 和 ADR**：契约差异目前记录在 `PLAN.md` §2.4 与本文档；
  S01 开始写第一条 wire 映射时再建 `PARITY.md`，避免空文件占位。

---

## 5. 下一步

1. **S01 协议类型与 JSON 往返**：`braid_ai/types.py` + `wire.py` + 8 份 fixture，
   同时补上 `tests/test_import_boundary.py`（子进程 `sys.modules` 断言）。
2. ~~开工前先修 PLAN.md 的命令/路径不一致~~ —— **已完成**：PLAN.md 已升到 v1.1，
   路径、测试目录、`--script`、trace 形态、停止原因表、`Models` 设计均已按
   [../plan-review.md](../plan-review.md) §0 的对照表修正，S01 的验证命令现在可以直接复制执行。
