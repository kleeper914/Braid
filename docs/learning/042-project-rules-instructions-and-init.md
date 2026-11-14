# 042 项目规则、额外指令与 `/init`

> 切片：S35，规格见 [成熟 Agent Harness 开发计划](../../plan/2026-10-30-maturity-roadmap.md) 的 S35 节。
> 依赖：S22 项目上下文接线、S34 配置层级与模型目录。
> 日期：2026-11-14。
> 验证基线：`make verify` 1538 passed、45 deselected；DeepSeek 真实端点 4 次请求。

## 1 现状与目标

### 1.1 S22 留下的接缝

`prompt/context_files.py` 已经能沿父目录链找出 `AGENTS.override.md` / `AGENTS.md` /
`CLAUDE.md`，按「全局 → 最外层 → 当前目录」排序，按 32k 字符预算截断，再渲染成
`<project_context>` 分节。S22 把这个加载器接进了 `cli.py` 的 `build_session` 闭包，
print、json、REPL、RPC 四种入口共用同一份装配。

`PromptBuilder.context_files` 是装配期固定的一份数据。`cli.py` 当时的注释写着
「会话中途改文件属于资源重载，下一次进程启动才生效」。S35 的第四条实施内容要求改完
规则下一回合就能看到更新，接缝就在这里：需要把加载参数保留到会话生命周期里，在
每次 `prompt()` 之前重读磁盘，再把新快照交给既有的分节差分。

### 1.2 三家工具的规则文件行为

本次对照了三份官方文档与一份配置手册，检索日期 2026-11-14：

| 工具 | 发现与顺序 | 上限 | 规则变化 | `/init` |
|---|---|---|---|---|
| Claude Code | 从文件系统根到当前目录拼接 `CLAUDE.md`、`CLAUDE.local.md`，子目录的规则在读到该目录文件时才加载；仓库存在 `AGENTS.md` 时可替代 `CLAUDE.md` | 建议单文件 200 行以内 | 会话启动时读取 | 分析代码库生成 `CLAUDE.md`；已有文件时给出改进建议，不覆盖 |
| Codex CLI | 全局层读 `AGENTS.override.md` 或 `AGENTS.md`，项目层从 Git 根到当前目录逐级取一个文件，按从根到当前目录拼接 | `project_doc_max_bytes` 默认 32 KiB | 每次运行开始时构建指令链；官方手册明确要求改完文件后新开会话验证，不要假设当前会话会热重载 | 无对应命令 |
| OpenCode | 项目与全局 `AGENTS.md`，`CLAUDE.md` 作为兼容回退；配置里的 `instructions` 支持相对路径、glob 与远端 URL，与 `AGENTS.md` 合并 | 文档没有给出统一字符数 | 会话启动时读取 | `/init` 扫描仓库重要文件，聚焦构建、lint、测试命令与目录结构；已有 `AGENTS.md` 时在原处改进，不整篇替换 |

三条共同点决定了 S35 的形状：规则按目录层级拼接、总量要有上限、已有规则文件必须保留。
S35 额外做了三家默认都没有的一件事：同一个进程里检测到内容哈希变化后打一条系统消息补丁。
`/init` 的确认与增量写入借鉴 OpenCode 与 Claude Code 明确写出的行为；额外指令清单借鉴
OpenCode 的 `instructions` 字段，本次只做本地文件，远端 URL 留到后续切片。

### 1.3 本次补齐的能力

1. 配置增加 `instructions` 数组，支持相对路径、绝对路径与 glob，按路径排序去重。
2. 额外指令与自动发现的规则文件共用 32k 预算，渲染顺序为全局、外层、当前目录、
   `instructions`。
3. 每次 `prompt()` 之前比较原文内容哈希，变化时更新 `project_context` 分节。
4. `/context` 显示每个文件的来源、字符数、截断情况与最近变化时间。
5. `/init` 扫描仓库、识别验证命令、发送一次独立模型请求、展示 diff、确认后增量写入，
   结果存成 `custom` 条目。
6. 增加 `--no-instructions`，与已有的 `--no-project-context`（及其两个别名）组成
   两个独立的隔离开关。

## 2 实现

### 2.1 文件地图

| 文件 | 本次改动 |
|---|---|
| `prompt/context_files.py` | `ContextFile` 增加 `original_chars`、`truncated`、`kind`；新增 `load_instruction_files()` 与 `InstructionFileError`；`_apply_budget` 改名 `apply_budget` 并保留统计字段 |
| `prompt/project_context.py`（新增） | `ContextSnapshot` 与 `ProjectContext`：合并两类来源、共享预算、按原文算 SHA-256、记录变化时间、给 `/context` 提供文本 |
| `prompt/__init__.py` | 导出上述新符号 |
| `config.py` | `_TOP_LEVEL_KEYS` 与 `AgentConfig` 增加 `instructions`；`_merge_document` 校验数组并整体替换上一层的值 |
| `project_init.py`（新增） | `scan_repository`、`build_init_instruction`、`request_rules_draft`、`compose_draft`、`diff_lines` |
| `session/agent_session.py` | 新增 `project_context` 构造参数与只读属性；`_prepare_prompts` 在刷工具之后调用 `_refresh_project_context()` |
| `session/manager.py` | 新增公开 `flush()`，首次落盘逻辑从 `_persist_entry` 抽出来共用 |
| `modes/repl_commands.py` | `/init` 从 reserved 改为 ready，`/context` 的说明补上规则文件 |
| `modes/repl.py` | `/init` 的完整流程、`/context` 的规则明细 |
| `cli.py` | `--no-instructions` 解析、帮助文本、`ProjectContext` 构造与失败关闭、传给 `AgentSession` |
| `tests/` 下 7 个新文件 | 加载层、配置层、快照、会话刷新、REPL、CLI 边界、真实端点的契约 |

### 2.2 一份快照的生命周期

```mermaid
flowchart LR
    A[CLI 装配 load_config] --> B[ProjectContext 构造时读一次磁盘]
    B --> C[PromptBuilder.context_files 拿首份快照]
    C --> D[空会话写 baseline 系统消息]
    D --> E[每次 prompt 之前 refresh]
    E -->|原文哈希相同| F[不产生系统消息]
    E -->|原文哈希不同| G[替换两份 PromptBuilder 的 context_files]
    G --> H[patch_for 重放转录算分节差分]
    H --> I[追加只带 project_context 的补丁]
    I --> J[模型在用户消息之前看到新规则]
```

`_refresh_project_context()` 排在 `_refresh_tools()` 之后。`_refresh_tools()` 会用
`replace(self._base_prompt, tools=tools)` 重建 `_prompt`，只更新其中一份会在下一次工具
变化时被覆盖回旧规则。方法里同时替换 `_base_prompt` 与 `_prompt`，让两条路径都带上
新快照。

### 2.3 `instructions` 的取值与失败关闭

配置里写：

```toml
instructions = ["CONTRIBUTING.md", "docs/guidelines.md", "packages/*/AGENTS.md"]
```

相对路径与相对 glob 以 CLI 的 `cwd` 为基准，绝对路径与 `~` 展开后原样使用。命中结果
按解析后的绝对路径排序，`set` 去重；一个 glob 没有命中属于正常情况，字面路径不存在、
指向目录、文件不是 UTF-8 都会抛出 `InstructionFileError`，`cli.py` 在装配阶段把它翻成
`CliError`，退出码 1，且不留下会话文件。

自动发现的 `AGENTS.md` 属于可选输入，读不出来时按「这个目录没有」处理；显式写进配置的
清单属于人的意图，少读一份会让模型带着半套规则跑，因此在装配阶段就地失败。多份配置
文件都写了 `instructions` 时按 S34 的层次顺序整体替换，拼两层清单会让「删掉一条规则」
写不出来。

### 2.4 共享预算与原文哈希

`ProjectContext._load()` 先读取未经截断的项目规则与额外指令，跨两类按路径去重，然后才
调用 `apply_budget()`。预算从渲染顺序的末尾往前分配，排在最后的 `instructions` 优先
拿到额度，全局与仓库根的规则先被截断，截断处保留 `[... truncated N characters ...]`
标记，`ContextFile.original_chars` 记下原文长度供 `/context` 显示。

哈希按 `json.dumps([[path, content], ...])` 计算 SHA-256，用的是预算裁剪**之前**的原文。
被裁掉的后半段发生变化时，模型手上的文本没变，磁盘上的规则确实变了，此时也必须刷新。
`refresh()` 只在哈希不同时更新快照并把 `changed_at_ms` 置为当前时间；同一进程内多次
改动以最后一次为准，不做文件监听。

### 2.5 `/init` 的四段链路

1. **扫描**：`scan_repository()` 列出一级目录，读取 Makefile、pyproject.toml、
   package.json、pytest.ini、README.md 等配置片段，从 Makefile 的命令行与目标名、
   `[tool.*]` 表、npm scripts 里识别出 `make verify`、`uv run ruff check .`、
   `uv run pyright`、`uv run pytest -q` 这类命令。
2. **独立请求**：`request_rules_draft()` 新建只含一条系统消息与一条用户消息的
   `TranscriptContext`，用会话的 `stream_fn` 发送一次请求，带 `CancelToken`、
   120 秒超时与 1200 token 输出上限。响应 `stop_reason` 为 `error`、`length`、
   `aborted` 或文本为空时抛出 `InitError`，不写盘。
3. **合成与审阅**：`compose_draft()` 生成草稿，验证命令章节由代码写入，模型文本负责
   项目约定。没有 `AGENTS.md` 时输出完整草稿；已有文件时返回值严格以原文开头，只在
   末尾追加 `## /init 补充` 章节。REPL 逐行展示 `difflib.unified_diff` 的结果，再读取
   一行 `y/N` 确认。
4. **落盘**：确认后写入 `AGENTS.md`，拒绝时磁盘保持不变；两种情况都写一条
   `custom_type="init_rules"` 条目，保存路径、模型、草稿、是否写入、验证命令与用量，
   然后调用 `SessionManager.flush()`。

`SessionManager` 原本只在出现 user/assistant 消息时才创建会话文件，纯 `custom` 条目
留在内存。用户执行 `/init` 后直接 `/quit` 时，条目若不显式刷盘就随进程消失，恢复会话
查不到这次生成。`flush()` 把首次落盘逻辑抽成公开方法，供这类「只有元数据」的命令调用，
其余会话的落盘条件保持不变。

### 2.6 两个隔离开关

`--no-project-context`（别名 `--no-context-files`、`-nc`）关闭自动发现的规则文件，
`--no-instructions` 关闭配置里的额外指令。两者独立生效，都关闭时 `project_context`
分节不存在；只关闭前者时 `instructions` 仍会渲染。禁用时 `ProjectContext` 完全不读磁盘，
便于调试与隔离场景。

## 3 设计取舍与 Agent 知识

### 3.1 提示词是转录里可重放的数据

S35 没有为规则变化新增协议字段或事件类型。刷新只改 `PromptBuilder.context_files`，
`patch_for()` 照旧重放转录、比较分节、算出差异。JSON 与 RPC 共用同一套事件顺序这条
契约因此保持不变；恢复旧会话时，磁盘上的规则与会话里记录的系统消息仍按同一套分节
重放规则合并。

### 3.2 事实与叙述分开，模型不负责生成命令

`/init` 的材料里既有扫描出的命令，也有让模型写约定的指令。最终草稿中的
`## 验证命令` 章节由 `compose_draft()` 从 `RepoFacts.verification_commands` 生成，
命令逐字来自构建文件。模型改写叙述时写错命令不会影响草稿的准确性，验收场景「生成的
草稿包含实际测试命令」因此有确定性的保证。

### 3.3 独立请求与会话条目的分工

`/init` 的材料与回答都不进主会话转录，主会话的 token 账单不含这次扫描材料；用量单独
打印给用户，并写进 `custom` 条目。`custom` 条目不参与模型上下文，恢复会话时按分支能
读回来，界面可以按它列出历史生成记录。这也是 `/btw`、`/review` 这类旁支请求可以复用
的形状。

### 3.4 增量写入的边界由实现层保证

提示词要求模型在已有 `AGENTS.md` 时只输出补充条目，实现层再把补充内容接到原文之后。
即使模型忽略提示词返回整篇新文件，原文仍然逐字保留在开头，`proposed.startswith(existing)`
由代码保证。把「不要覆盖」交给模型遵守属于愿望，交给代码才算约束。

## 4 验证

### 4.1 本阶段测试

```bash
TMPDIR="$(mktemp -d /Users/roy/Workspace/ppi-tmp/s35-XXXXXX)" uv run pytest -q \
  packages/braid-coding-agent/tests/prompt/test_instruction_files.py \
  packages/braid-coding-agent/tests/prompt/test_context_snapshot.py \
  packages/braid-coding-agent/tests/test_config_instructions.py \
  packages/braid-coding-agent/tests/session/test_context_refresh.py \
  packages/braid-coding-agent/tests/repl/test_init.py \
  tests/cli/test_project_context_s35.py
# 46 passed in 2.79s
```

覆盖五个验收场景：项目根与子目录的 `AGENTS.md` 同现且子目录规则在后；修改规则后
下一回合落盘出现只含 `project_context` 的补丁；glob 命中多文件时按路径排序去重；
`/init` 草稿包含实际测试命令且拒绝写入时磁盘不变；`/context` 显示字符数与截断标记。
另外覆盖了原文哈希能发现被截断部分的变化、新增与删除文件、两类隔离开关的四种组合、
字面路径缺失时退出码 1 且不留会话文件、`init_rules` 条目落盘、独立请求不产生主转录
用户消息。

### 4.2 全量

```bash
TMPDIR="$(mktemp -d /Users/roy/Workspace/ppi-tmp/s35-XXXXXX)" make verify
# uv run ruff check .            → All checks passed!
# uv run ruff format --check .   → 265 files already formatted
# uv run pyright                 → 0 errors, 0 warnings, 0 informations
# uv run pytest -q               → 1538 passed, 45 deselected in 67.33s
```

第一次全量收集时报过一次 `import file mismatch`：包内新测试文件与
`tests/cli/test_project_context.py` 同名。把包内文件改名为
`test_context_snapshot.py` 后收集通过，最终 1538 项通过、45 项 network 标记被排除。

### 4.3 真实端点实测

```bash
TMPDIR="$(mktemp -d /Users/roy/Workspace/ppi-tmp/s35-live-XXXXXX)" \
  uv run --env-file .env pytest tests/cli/test_s35_live.py -m network -q -s
# [live] runs=1 layered='S35-OLD-RULES-OK\nS35-EXTRA-INSTRUCTIONS-OK'
# [live] runs=3 first='S35-OLD-RULES-OK\n\n规则里的口令是 S35-OLD-RULES-OK。' second='S35-NEW-RULES-OK\n规则里的口令是 S35-NEW-RULES-OK。' patch_keys=['project_context']
# [live] runs=4 init_draft_lines=3 total=4
# 3 passed in 7.04s
```

provider 为 `deepseek/deepseek-flash`，凭证来自工作区 `.env` 的
`DEEPSEEK_API_KEY`。预算 4 次请求，硬上限 5 次由 `spend()` 在每次真实请求前校验：

1. 临时仓库里同时放置 `AGENTS.md` 与 `docs/extra.md`（通过 `instructions = ["docs/*.md"]`
   装入），模型按两处规则在第一行、第二行分别写出两个口令，证明分层规则与额外指令
   都进了请求且被遵守。
2. 同一个 RPC 进程发送两次 `prompt`，中途改写 `AGENTS.md` 的口令。第一次回答出现旧口令，
   第二次出现新口令且不再出现旧口令；会话文件里第二条系统消息的键只有
   `project_context`，证明刷新与分节补丁在真实端点上生效。
3. 真实模型生成 `/init` 草稿，输出中出现 3 次 `uv run pytest -q`，输入 `n` 拒绝后
   `AGENTS.md` 未创建，证明增量草稿与确认流程可用。

### 4.4 反向实验

| 临时改动 | 结果 |
|---|---|
| 去掉 `_prepare_prompts()` 里的 `_refresh_project_context()` | 刷新用例 2 条红：`assert 1 == 2`（没有第二条系统消息） |
| `compose_draft()` 丢掉原文，直接返回补充内容 | 增量写入用例 1 条红：`updated.startswith(original)` 为假 |

合计 `3 failed, 7 passed in 0.44s`。两处代码用文件编辑工具恢复后，对应测试
`10 passed in 0.37s`，静态检查恢复为 `All checks passed!`、格式检查
`265 files already formatted`、`pyright` 0 errors。

## 5 尚未覆盖的场景与已知限制

- `/init` 只在 REPL 提供命令入口，RPC 与 print 模式没有对应协议命令。
- `instructions` 只支持本地文件，OpenCode 支持的远端 URL 与 5 秒拉取超时未实现。
- `AGENTS.md` 里的 `@path` 导入语法与 `CLAUDE.local.md` 未实现，额外指令完全依赖
  `instructions` 清单。
- 运行中不重读 `config.toml`：增删 `instructions` 条目要重启进程，已经列出的文件
  内容变化会在下一回合刷新。
- 哈希按内容比较，不做文件系统事件监听；同一秒内连续改动以最后一次为准，
  `/context` 只显示最近一次变化时间，不保留历史。
- 已有 `AGENTS.md` 时只追加章节，遇到同名章节不去重；验证命令只跳过原文里已经
  出现的字符串。
- 写入目标固定为当前目录的 `AGENTS.md`。仓库只用 `CLAUDE.md` 时，`/init` 会新建
  `AGENTS.md`，两者同时存在时自动发现逻辑仍按 S22 的文件名优先级选一份。
- 32k 预算按字符计算，中文与英文的字符权重不同，token 数只是粗估。
- `/init` 的独立请求固定 120 秒超时与 1200 token 输出上限，端点返回更长草稿时会
  按 `length` 放弃写入。
- 真实端点实测只覆盖 DeepSeek `deepseek-flash`；工作区 `.env` 里的
  `OPENAI_API_KEY` 是占位值，本次没有向 OpenAI 端点发送请求。
