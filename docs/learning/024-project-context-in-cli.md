# 024 — 项目上下文进 CLI：让 `AGENTS.md` 真的走到模型手上

> 对应切片：S22（`plan/2026-10-30-existing-defects.md`）
> 实现：`packages/braid-coding-agent/src/braid_coding_agent/cli.py:242-353,468-482,706-727`、
> `packages/braid-coding-agent/src/braid_coding_agent/prompt/__init__.py:14-21,45-50`
> 上游：`pi/packages/coding-agent/src/core/resource-loader.ts:211-301`、
> `core/system-prompt.ts:172-173`、`cli/args.ts:216-217,304-305,336`、
> `core/agent-session.ts:1731-1738`、`config.ts:604-611`
> 前置阅读：[013](./013-system-prompt-loadout.md)（分节与工具装载）、
> [014](./014-agent-session-orchestration.md)（`PromptBuilder` 的基线/补丁两态）

---

## 1. 原项目如何实现

### 1.1 一个目录只取一份，沿父目录链向上

上游的文件名优先级写在 `loadContextFileFromDir`（`resource-loader.ts:211-230`）：

```ts
const candidates = ["AGENTS.override.md", "AGENTS.md", "AGENTS.MD", "CLAUDE.md", "CLAUDE.MD"];
```

命中第一个就返回，同一目录里不再看别的名字。`AGENTS.override.md` 排在最前，是留给
"临时盖掉仓库规则"用的；大小写两套名字都要认，是为了 macOS 与 Linux 上同一份文件
可能以不同大小写存在。

`loadProjectContextFiles`（`resource-loader.ts:259-301`）把三处结果拼成一个数组：

```text
~/.braid/agent/AGENTS.md       ← 全局，用户级偏好
/repo/AGENTS.md             ← 仓库级
/repo/packages/app/AGENTS.md ← 包级
```

祖先目录自内向外遍历、`unshift` 到数组头部（`289`），于是最终顺序是"由外向内"。
去重按路径（`seenPaths`），同一份文件不会因为父目录与子目录都能看到而出现两次。

### 1.2 从资源加载器到提示词分节

`DefaultResourceLoader.reload()` 在 `resource-loader.ts:677-684` 把结果存下来，
`--no-context-files` 就是把这个数组换成空：

```ts
agentsFiles: this.noContextFiles ? [] : loadProjectContextFiles({ cwd, agentDir })
```

`AgentSession` 取用时只做一次展开（`agent-session.ts:1731-1738`）：

```ts
const appendSystemPrompt = loaderAppendSystemPrompt.length > 0
  ? loaderAppendSystemPrompt.join("\n\n") : "";
const loadedContextFiles = this._resourceLoader.getAgentsFiles().agentsFiles;
this._baseSystemPromptOptions = normalizeBuildSystemPromptOptions({
  cwd: this._cwd, skills: loadedSkills, contextFiles: loadedContextFiles, ...
});
```

渲染只有两行（`system-prompt.ts:172-173`）：

```ts
if (appendSystemPrompt) promptSections.addendum = appendSystemPrompt;
if (contextFiles.length > 0) promptSections.project_context = renderProjectContext(contextFiles);
```

每个文件渲染成一段 `<project_instructions path="...">正文</project_instructions>`，
外面包一层 `<project_context>`。路径是绝对路径：模型要能直接用它去读原文件。

### 1.3 两个开关，方向相反

| 需求 | 上游参数 | 行为 |
|---|---|---|
| 不要项目规则（调试、最小上下文） | `--no-context-files`、`-nc`（`args.ts:216-217`） | 加载结果整体置空 |
| 额外补一段话（团队规范、临时约束） | `--append-system-prompt`（`args.ts:123-125`，可重复） | 值若是一个存在的文件就读正文，否则当字面文本；多次给出按 `\n\n` 拼接 |

`resolvePromptInput`（`resource-loader.ts:194-209`）实现"路径还是文本"这条判定：
`existsSync` 为真就读文件，读失败时打印一条黄色警告并退回原字符串。

### 1.4 上游可以运行中重载

`AgentSession.reload()`（`agent-session.ts:3720-3759`）会把设置、资源加载器、扩展
全部重建，`AGENTS.md` 随之重新读取。触发点是交互命令与扩展的 `ctx.reload()`。
ppi 没有扩展资源面，也没有设置管理器，这条路径属于后续切片。

---

## 2. 本次做了什么

### 2.1 缺陷的形状：留了一个没人填的参数

`PromptBuilder` 从 S12 起就有 `context_files` 字段（`agent_session.py:280`），
`build_system_prompt_sections` 从 S11 起就会渲染 `project_context`
（`system_prompt.py:139-140`），`load_project_context_files` 也有 12 条包内测试。
缺的是最后一个动作：把加载结果传进 `PromptBuilder`：

```python
# 修复前（cli.py）
builder = PromptBuilder(cwd=cwd, tools=tools, tool_snippets=..., tool_guidelines=..., clock=clock)
```

后果是静默降级，没有任何一层报错。模型只看得到 preamble、工具清单、规则与 cwd 四节，
仓库里写下的编码规范、测试命令与架构约束一条都没进请求。本仓库自己有 `AGENTS.md`，
CLI 从来没有读过它。

### 2.2 装配点的六处改动

| 位置 | 改动 |
|---|---|
| `cli.py:242-243` | `CliArgs` 增加 `no_context_files` 与 `append_system_prompt: list[str]` |
| `cli.py:347-354` | 解析 `--no-context-files` / `-nc` / `--no-project-context` 与可重复的 `--append-system-prompt` |
| `cli.py:468-482` | `_prompt_input()`：存在的文件读正文（去 BOM），否则当字面文本 |
| `cli.py:519-525` | `_agent_dir()`：`~/.braid/agent`；`_history_path()` 改用它，去掉重复的路径字面量 |
| `cli.py:706-716` | 解析 `cwd` 之后加载上下文，拼接追加文本 |
| `cli.py:717-727` | 两处结果传给 `PromptBuilder(context_files=..., append_system_prompt=...)` |
| `prompt/__init__.py` | 导出 `strip_bom`（CLI 读追加文件时要用） |

装配路径：

```mermaid
flowchart TD
    A["run_cli()"] --> B["cwd 解析（--cwd 或进程工作目录）"]
    B --> C{"--no-context-files?"}
    C -->|是| D["context_files = []"]
    C -->|否| E["load_project_context_files(cwd, agent_dir=~/.braid/agent)"]
    E --> F["全局 → 外层 → … → cwd，超预算时截断最外层"]
    D --> G["PromptBuilder"]
    F --> G
    H["--append-system-prompt（可重复）"] --> I["_prompt_input：文件读正文 / 字面文本"]
    I --> J["按 \\n\\n 拼接"]
    J --> G
    G --> K["空会话：baseline() 全部分节"]
    G --> L["已有转录：patch_for() 只发变化的那几节"]
    K --> M["AgentSession → 请求"]
    L --> M
```

### 2.3 参数命名：上游名为主，计划名做别名

计划文档写的是 `--no-project-context`，上游写的是 `--no-context-files`、`-nc`。
三个名字指向同一个布尔值，全部接受：参数面与上游一致，照着计划文档操作的人也不会
撞上"未知选项"。帮助文本把别名写在同一行，用户看得见三种写法是同一件事。

读取时机只有一处：装配阶段读一次。REPL 的 `/clear` 与 RPC 的 `new_session` 复用
同一个 `PromptBuilder`，所以上下文文件不重新读取，会话中途改 `AGENTS.md`，
下一次进程启动才生效。这条限制与 S21 之前"提示词只在装配时算一次"的取舍同源，
写进 PARITY 而不是悄悄留着。

### 2.4 追加文本的取值判定

```python
def _prompt_input(value: str) -> str:
    path = Path(value).expanduser()
    if not path.is_file():
        return value
    try:
        return strip_bom(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError) as exc:
        raise CliError(f"无法读取 --append-system-prompt 文件 {value}: {exc}") from exc
```

三点与上游不同，都是刻意的：

- 相对路径按**进程工作目录**解析（`Path(value)` 的默认行为），与 `--cwd` 无关。
  `--cwd` 的语义是"工具与 `@file` 的基准"，一个命令行选项的取值不该被它改写。
- 读不出来直接报错退出，上游只是警告后把文件名当文本。提示词被静默替换成一段
  文件名，用户看到的是模型行为莫名变化，找不到入口排查。
- 去掉 BOM。Windows 编辑器写的 UTF-8 常带它，留在提示词开头会变成模型偶尔复述的
  一个不可见字符。

空值（全是空白）被过滤掉：`build_system_prompt_sections` 用
`if append_system_prompt` 判断是否渲染 `addendum`，一个只有空白的字符串会渲染出
一对空标签，白占上下文。

### 2.5 预算沿用既有上限

`DEFAULT_MAX_TOTAL_CHARS = 32_000`（`context_files.py:53`）在加载器里生效，
超限时从最外层开始截断并留下 `[... truncated N characters ...]` 标记。CLI 不另设
上限：预算属于"提示词能装多少"，不属于"哪个入口在用"。

---

## 3. 提炼出的 Agent 知识

### 3.1 提示词是"装配期快照 + 转录补丁"

`PromptBuilder` 把提示词拆成两件事：空会话时的完整分节（`baseline`），以及已有转录
时按名字替换的差量（`patch_for`）。项目上下文只在 `sections()` 里出现一次，两种形态
自动共享。恢复会话时若上一版提示词没有 `project_context`，差异计算会补发一条只
包含这一节的系统消息，模型立刻拿到规则，不必重发整份提示词。

这条性质由 S22 的恢复用例钉住：先 `--no-context-files` 建会话，再恢复，落盘的
第二条系统消息只有 `{"project_context": ...}` 一个键。

### 3.2 顺序即优先级

上下文文件按"全局 → 最外层 → cwd"渲染，越具体的规则越靠后。模型顺序读提示词，
后出现的内容更容易覆盖前面的判断，所以最具体的放最后。这条规则与工具规则、
`addendum` 的位置是同一套排序思路：

```text
preamble → tools → rules → docs → addendum → project_context → skills → cwd
```

`addendum` 排在 `project_context` 之前：用户临时补的话先读，项目规则随后细化。

### 3.3 "库有能力"与"产品有能力"之间隔着装配点

S11 交付了分节渲染，S12 交付了 `PromptBuilder`，S09 交付了会话落盘，每一层的测试
都绿。用户拿到的 CLI 却一条项目规则都读不到，因为装配点没人调用。这类缺陷的特征
是**没有任何一层报错**：默认参数把缺口填成了一个合法值（`context_files=()`）。

排查手法是反向的：从产品行为出发，问"这条能力有没有一个从进程入口出发的调用链"。
`grep load_project_context_files` 当时只命中示例与测试，没有任何 CLI 调用点，
十秒就能定位。测试也应当落在同一边界，会话文件里有没有这一节，只有真进程能看到。

### 3.4 负向开关与显式追加是两个方向的控制

`--no-context-files` 让用户能关掉自动行为，`--append-system-prompt` 让用户能加东西。
只做前者，调试最小上下文时够用；只做后者，用户没法排除"是不是项目规则把模型带偏了"。
两者都提供，提示词才是可实验的：同一句提问，开一次关一次，差异就是规则的作用。

---

## 4. 如何验证

### 4.1 针对性测试

```bash
$ uv run pytest tests/cli/test_project_context.py -q
............                                                             [100%]
12 passed in 5.70s
```

| 用例 | 钉住的性质 |
|---|---|
| `test_agents_md_reaches_the_first_system_message` | 不传 `--cwd`（进程工作目录）也能加载，路径与正文都进 `sections.project_context`；用 `system_message_text` 渲染回请求文本后规则仍在，且排在 `<rules>` 之后 |
| `test_claude_md_is_used_when_agents_md_is_absent` | 候选名回退到 `CLAUDE.md` |
| `test_order_is_global_then_outer_then_inner` | 三段 `path=` 的顺序是全局、仓库、包 |
| `test_disable_flags_remove_the_section`（3 个参数） | 三种写法都让该节消失 |
| `test_append_system_prompt_takes_text_and_file` | 字面文本与文件正文都进 `addendum`，顺序保持，BOM 被去掉，`addendum` 排在 `project_context` 之前 |
| `test_missing_append_prompt_file_is_literal_text` | 路径不存在时按字面文本处理（上游同一语义） |
| `test_unreadable_append_prompt_file_is_a_cli_error` | 解码失败 → 退出码 1、stdout 为空、不落会话文件 |
| `test_resume_patches_project_context_in` | 恢复时补发的系统消息只含 `project_context` 一个键 |
| `test_repl_session_records_project_context` | REPL 走同一条装配，落盘内容一致 |
| `test_help_lists_the_new_flags` | 帮助文本列全三个别名与追加参数 |

全部用例把 `HOME` 指到临时目录：`~/.braid/agent/AGENTS.md` 是用户个人偏好，让它参与
断言会让测试依赖跑测试那个人的 home 目录。

### 4.2 反向实验：把装配改回空列表

```python
context_files = []  # 反向实验：临时不加载
```

```bash
$ uv run pytest tests/cli/test_project_context.py -q
FAILED tests/cli/test_project_context.py::test_agents_md_reaches_the_first_system_message
FAILED tests/cli/test_project_context.py::test_claude_md_is_used_when_agents_md_is_absent
FAILED tests/cli/test_project_context.py::test_order_is_global_then_outer_then_inner
FAILED tests/cli/test_project_context.py::test_append_system_prompt_takes_text_and_file
FAILED tests/cli/test_project_context.py::test_resume_patches_project_context_in
FAILED tests/cli/test_project_context.py::test_repl_session_records_project_context
6 failed, 6 passed in 5.78s
```

六条正向用例全红，六条（三个禁用参数、追加文本的字面回退、读文件失败、帮助文本）
保持绿色，它们断言的正是"不依赖项目上下文"的行为。实验结束后立即恢复。

### 4.3 真实端点实测

```bash
$ uv run --env-file .env pytest tests/cli/test_project_context_live.py -m network -q -s

[live] runs=3 with_context='S22-PROJECT-RULES-OK\n我是一个能在 pi 编码代理环境中读写文件、执行命令并协助你完成编程任务的 AI 助手。' without_context='我是 Pi 里的编程助手，可以读文件、跑命令、改代码，帮你完成编码任务。' appended='S22-APPEND-RULES-OK\n我是运行在 pi 编码代理框架中的 AI 编程助手，可以读取和修改代码、执行命令，并帮你完成开发任务。'
.
1 passed in 4.93s
```

三次请求（硬上限 5），`deepseek-chat`，每次都只发一条提示：

1. 临时项目里放一份要求"第一行写 `S22-PROJECT-RULES-OK`"的 `AGENTS.md`，回答第一行
   确实是这个口令；
2. 同一句提问加 `--no-context-files`，口令消失，对照组排除了"模型本来就爱这么说"；
3. 换成 `--append-system-prompt` 给另一个口令，回答第一行随之改变。

再手工跑一次仓库自身的规则（第 4 次请求）：

```bash
$ uv run --env-file .env python -m braid_coding_agent.cli \
    -p "本项目的核心规则第 3 条要求什么？只用一句话回答。" \
    --model deepseek/deepseek-chat --no-session
每次逻辑改动都必须在同一任务中新增 `docs/learning/NNN-<topic>.md` 学习文档并更新
`docs/learning/README.md` 索引，文档需涵盖：原项目实现方式、本次改动内容与取舍、
提炼出的 Agent 知识、验证方式与限制。
```

模型复述的正是本仓库 `AGENTS.md` 第 3 条，一字不差。这条实测同时也是缺陷的复现：
修复前同一命令只会得到泛泛而谈的项目介绍。

### 4.4 全量检查

```bash
$ make verify
uv run ruff check .             All checks passed!
uv run ruff format --check .    193 files already formatted
uv run pyright                  0 errors, 0 warnings, 0 informations
uv run pytest -q                1017 passed, 20 deselected in 33.20s
```

### 4.5 尚未覆盖

- **全局目录不可配置**：上游 `getAgentDir()` 认 `BRAID_AGENT_DIR`，ppi 固定
  `~/.braid/agent`（PARITY P-84）。配置模型是 S26 的范围。
- **运行中重载**：改 `AGENTS.md` 后要重启进程（PARITY P-85）。
- **符号链接去重**：去重只按路径比较，两份路径指向同一文件会各出现一次；
  上游对 git worktree 有额外的 shadow 判定（`resource-loader.ts:241-257`），
  本仓库没有 worktree 场景。
- **超预算截断的端到端观测**：加载器的截断由 `test_context_files.py` 的包内用例
  覆盖，CLI 层没有构造 32k 以上的文件去断言标记文本。
- **`--system-prompt`**：上游可整段替换提示词，本切片只做追加（PARITY P-86）。
