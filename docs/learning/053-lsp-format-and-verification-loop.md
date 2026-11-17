# LSP、格式化与验证闭环：让模型拿到编译器的判定（S43）

本切片对应 `plan/2026-10-30-maturity-roadmap.md` 的 S43。目标是把"改完怎么知道对不对"接成一条闭环：语言服务器回答单行级别的对错，格式化统一风格，验证命令给出整个项目的最终判定，三次失败之后由工具强制停下来。

---

## 1. 改动前的现状与流程

| S43 要求 | 改动前 |
|---|---|
| 新增 `lsp` 工具，支持 `diagnostics` / `definition` / `references` / `symbols` | 仓库里没有任何 LSP 客户端，`bash` 只能跑 `pyright` 并读它的终端输出 |
| 配置启用语言服务器（命令、扩展名、初始化参数、环境变量） | 无对应配置段；`config.py` 只认 provider、模型、权限、沙箱、检查点、子代理、网络七组 |
| 文件修改后按需请求诊断，把错误位置与消息返回 | 无 |
| 新增 `format` 工具或保存后格式化钩子 | 无 |
| 系统提示词加入验证规则 | 只有一条"没跑过就不能说通过"，没有工具可跑 |
| 新增 `verify` 工具，按配置顺序运行并汇总 | 无 |
| 验证失败最多重试 3 次后停止 | 只有 `max_turns` 与 S24 的循环护栏，不针对验证 |

三处既有实现决定了这次的形状。

1. **`ShellOperations` 已经是可替换的执行协议**（`tools/operations.py`）。`bash`、沙箱、`verify`、`format` 共用同一条命令执行路径：超时杀进程组、取消抛 `OperationAborted`、输出按块回调。新增的两个命令类工具直接复用它，不另写一套进程管理。
2. **配置层的合并/校验模式稳定**（`config.py` 的 `_merge_*` + `_build_config`）。三组新配置按同一套写法接入：逐字段覆盖、数组整体替换、未知字段报错、启用即必须有必填字段。
3. **完成证据按工具事件记账**（`session/evidence.py`）。它已经能区分"改了文件"与"跑过检查"，新增的 `verify` 只要在 `note_end` 里认下来，就不会触发多余的"请验证"提醒。

上游对照基线（`.scratch/s33/snapshot`）没有 LSP 客户端，OpenCode 的 `lsp` 工具是这次的主要参照：它按文件扩展名启动服务器、把诊断回流成上下文。本切片按路线图的四个动作实现，并补上"失败后重启"与"三次失败停下"两条产品规则。

## 2. 对比来源

| 来源 | 用到的结论 |
|---|---|
| [OpenCode LSP Servers](https://opencode.ai/docs/lsp/) | 按文件启动服务器、诊断作为上下文回流；官方同时写明 LSP 占内存、可能失步，很多项目直接跑 lint 更稳 |
| [Claude Code 概览](https://code.claude.com/docs/zh-CN/overview) | 编辑后运行测试与检查，把结果交回模型 |
| [深入解析 Codex 智能体循环](https://openai.com/zh-CN/index/unrolling-the-codex-agent-loop/) | 循环的基本组成包含"执行命令并观察结果" |
| [LSP 规范：textDocument/publishDiagnostics](https://microsoft.github.io/language-server-protocol/specifications/lsp/3.17/specification/#textDocument_publishDiagnostics) | 诊断推送的 `version` 可选、`severity` 缺省按 error 处理 |
| [LSP 规范：textDocument/didChange](https://microsoft.github.io/language-server-protocol/specifications/lsp/3.17/specification/#textDocument_didChange) | `contentChanges` 省略 range 表示整篇替换 |
| [LSP 规范：initialize](https://microsoft.github.io/language-server-protocol/specifications/lsp/3.17/specification/#initialize) | `workspaceFolders` 与 `rootUri` 的关系；服务器到客户端的请求需要回应 |

本机实测补充了一条文档里查不到的事实：只给 `rootUri` 时 pyright 1.1.414 会把工作区根落到自己的安装目录（stderr 日志 `Server root directory: .../pyright/dist/dist`，随后 `File or directory "/<default workspace root>" does not exist`），补上 `workspaceFolders` 之后才变成项目目录并输出 `Found N source files`。

## 3. Python 文件映射

新增：

| 文件 | 职责 |
|---|---|
| `braid_coding_agent/lsp/settings.py` | `LspServerSettings` / `LspSettings`：路由、扩展名归一化、一行摘要 |
| `braid_coding_agent/lsp/protocol.py` | `Content-Length` 分帧、四类失败异常、消息长度上限 |
| `braid_coding_agent/lsp/model.py` | 诊断、位置、符号的模型与线上格式收窄（0 基转 1 基、URI 解码） |
| `braid_coding_agent/lsp/client.py` | 一台服务器的进程、握手、文档同步、诊断等待、关闭 |
| `braid_coding_agent/lsp/manager.py` | 按扩展名路由、按根复用、失败丢弃重启、文件读取 |
| `braid_coding_agent/lsp/tool.py` | `lsp` 工具：四个动作、过滤、截断、错误措辞 |
| `braid_coding_agent/verify/settings.py` | `VerifyCommand` / `VerifySettings`：顺序、超时、失败上限 |
| `braid_coding_agent/verify/runner.py` | `VerifyRunner`、`VerifyReport`、`VerifyBudget`、输出头尾缓冲 |
| `braid_coding_agent/verify/tool.py` | `verify` 工具：执行、预算判定、`terminate` |
| `braid_coding_agent/formatting/settings.py` | `FormatSettings`、`{path}` 替换与 shell 引号化 |
| `braid_coding_agent/formatting/tool.py` | `format` 工具：执行、前后摘要比较、`changed` |
| `braid_coding_agent/tools/prompt_notes.py` | 三个工具在提示词里的四段文字（放在无依赖模块里，见 4.1） |
| `fixtures/lsp/server.py` | 测试用的真 LSP 服务器：真 stdio 分帧、真 JSON-RPC，按文档内容产出诊断与符号 |
| `fixtures/scripts/s43_verify.json`、`s43_format.json` | CLI 端到端的 faux 脚本 |

修改：

| 文件 | 改动 |
|---|---|
| `config.py` | 新增 `[lsp.<name>]`、`[verify]`、`[[verify.commands]]`、`[format]`、`[format.commands]` 的解析与 `_build_lsp()`；`AgentConfig` 增加三个字段 |
| `permissions/engine.py` | `lsp` 进 `READ_ONLY_TOOLS`，`format` 进 `WRITE_TOOLS`，`verify` 进 `SHELL_TOOLS` |
| `tools/__init__.py` | 三个工具名分组、`PROMPT_SNIPPETS` / `PROMPT_GUIDELINES` 条目 |
| `tools/truncate.py` | 新增 `clip_tail()`：尾部截断并在开头注明丢了多少行 |
| `cli.py` | 建 `LspManager`；`build_session()` 按配置注入三个工具；提示词只列真的创建出来的工具；`finally` 里关服务器 |
| `session/agent_session.py` | 新增 `verify` 参数与 `verify_budget` 属性；`prompt()` 开头 `begin_turn()` |
| `session/evidence.py` | `verify` 被调用即计入验证证据 |
| `tests/cli/test_subagents.py` | 内建工具数量 13 → 16 |

## 4. 设计取舍

### 4.1 提示词文字单独放一个无依赖模块

`tools/__init__.py` 是提示词表的唯一汇总点。它需要三个新工具的 snippet 与 guidelines，而这三个工具的实现模块都要 import `tools.args` / `tools.path_utils` / `tools.truncate`。汇总点反过来 import 实现模块，就会在"谁先初始化"上互相等待：先 import `lsp.tool` 时 `tools.__init__` 还没跑完，汇总点去读 `lsp.tool.PROMPT_SNIPPET` 只能读到半截模块，报 `partially initialized module`。

`tools/prompt_notes.py` 不 import 任何东西，两边都能安全取用。文字仍然只有一处，改措辞不用改两个文件。

### 4.2 语言服务器懒启动、按根复用

第一次用到某个扩展名时才 spawn。同一个 `(服务器名, 根)` 上复用同一个客户端，十次诊断调用共享一个进程；每次调用重启会让每次等待都变成冷启动。操作失败时（超时、进程退出、协议错乱）丢弃客户端：卡在分析里的进程留着重用只会让后续调用连着超时。

### 4.3 全文同步，靠摘要决定要不要发

服务器通常声明增量同步，规范允许 `didChange` 只带 `text` 做整篇替换，pyright、ruff、gopls 都接受。算增量 diff 要维护镜像并处理 UTF-16 偏移，换来的只是少传几 KB。

内容没变时什么都不发，直接返回缓存。否则模型连问两次诊断，第二次一定等到超时。这条在写测试时被专门固定住（`test_repeating_the_same_query_reads_the_cache_instead_of_waiting`）。

### 4.4 诊断匹配用序号加版本

诊断是推送，没有请求-响应配对。`LspClient.diagnostics()` 记下请求前的全局序号作为 baseline，只接受序号更大、且 `version` 不低于刚发出的版本的推送。只靠版本会漏掉不带版本号的服务器，只靠序号会在乱序时采纳旧结果。

### 4.5 行列只在两处转换

LSP 用 0 基，工具参数与输出用 1 基。转换集中在 `_position_params()` 与 `model.py` 的解析函数里。两处各转一次，总有一处会多减一，症状是模型跳到隔壁一行改错地方。

### 4.6 `format` 做成工具，不做保存钩子

钩子会在模型看不见的地方改文件：下一回合读到的内容与它写的不一致，行号对不上，`/diff` 里出现没人认领的改动。工具则带调用方、带权限判定、带结果记录（命令、退出码、`changed`）。

`{path}` 占位符在配置读取阶段强制校验。没有占位符的命令会去格式化 stdin 或整个仓库，在启动时拒绝这份配置比在第一次调用时才发现便宜得多。

### 4.7 `verify` 没有参数，顺序由配置决定

参数化会让模型挑几条容易通过的检查，或者把顺序调成"先跑最慢的"。命令顺序是项目约定，属于配置。`fail_fast` 默认关闭：四条命令全跑完再汇总，模型一次拿到三类错误比修一轮问一轮更省请求。

输出截断用头尾缓冲：单条命令展示尾部 40 行 / 8KB（失败原因与统计都在尾部）；整段输出超过 512KB 时保留头尾各 256KB，因为 `ruff` 的错误在头部、`pytest` 的结论在尾部。

### 4.8 失败预算的三步与回合边界

`VerifyBudget` 记连续失败次数。第 1、2 次失败给完整摘要与"还剩几次"；第 3 次失败明确写"下一次调用会被拒绝"；第 4 次调用不执行命令，返回上一次的摘要并置 `terminate`。`terminate` 是循环层的约定：整批结果都为真时，这一批执行完就停，不再请求模型，因此"停"是真实的停止。

拒绝放在第 4 次，理由是给模型一次机会把剩余错误说出来。三次失败之后它手上已经有完整摘要，多一次模型回合换来的是给用户的交代，代价是一次请求。

预算在 `AgentSession.prompt()` 开头清零。换一个需求就是新的一轮；同一回合内的自动重试与压缩续跑属于同一个任务，不重置。

### 4.9 `verify` 计入完成证据

`RunEvidence.note_end()` 对 `verify` 的处理与 `bash` 不同：只要被调用过就算跑过检查，与退出码无关。一条失败的 `bash` 命令可能只是普通命令出错，`verify` 的输出永远是检查结果。不这样处理的话，刚跑完 `verify` 的 run 会收到"改了文件却没验证"的提醒，模型只好再跑一遍。

### 4.10 权限分类

`lsp` 归只读（启动服务器、读文件、算诊断，不写工作区），规划模式放行；`verify` 归命令执行，与 `bash` 同类，规划与只读模式拒绝；`format` 归写工具，`accept-edits` 自动放行，路径规则（`**/.env`）照样生效。

`verify` 与 `format` 的命令走 `ShellOperations`，沙箱开启时与 `bash` 受同一条边界约束。语言服务器是独立进程，不受沙箱约束，风险等级与 MCP 服务器相同，按配置里的 `command` 以当前用户权限运行。

## 5. 如何验证

### 5.1 最小相关测试

```bash
TMPDIR="$(mktemp -d /Users/roy/Workspace/ppi-tmp/s43-min-XXXXXX)" \
  uv run pytest -q \
    packages/braid-coding-agent/tests/lsp/ \
    packages/braid-coding-agent/tests/verify/ \
    packages/braid-coding-agent/tests/formatting/ \
    packages/braid-coding-agent/tests/permissions/test_s43_tools.py \
    packages/braid-coding-agent/tests/prompt/test_s43_tool_prompts.py \
    packages/braid-coding-agent/tests/session/test_verify_budget_turn.py \
    packages/braid-coding-agent/tests/test_config_lsp_verify_format.py \
    tests/cli/test_verify_and_format_cli.py
```

结果：`88 passed in 13.50s`。覆盖分帧与四类失败、URI 解码与 0 基转 1 基、路由与根探测、文档同步与缓存、超时与崩溃、真 pyright 的诊断与符号、验证顺序与超时、失败预算的三步、格式化的改动检测、权限分类、提示词文字、预算的回合边界、CLI 端到端。

### 5.2 全量验证

```bash
TMPDIR="$(mktemp -d /Users/roy/Workspace/ppi-tmp/s43-verify-XXXXXX)" make verify
```

结果（7 分 13 秒）：

```text
uv run ruff check .          → All checks passed!
uv run ruff format --check . → 402 files already formatted
uv run pyright               → 0 errors, 0 warnings, 0 informations
uv run pytest -q             → 2141 passed, 4 skipped, 61 deselected in 433.92s
```

S42 结束时是 2049 passed；本次新增 92 项，其中 3 项是 `-m network` 的真实端点用例（因此 deselected 从 58 变成 61）。4 个 skip 来自沙箱后端探测（本机 `sandbox-exec` 不可用），与本切片无关。

### 5.3 真实端点实测

```bash
TMPDIR="$(mktemp -d /Users/roy/Workspace/ppi-tmp/s43-live-XXXXXX)" \
  uv run --env-file .env pytest \
    packages/braid-coding-agent/tests/tools/test_s43_tools_live.py -m network -q -s
```

三个用例各自单独跑过：

```text
[live-s43-lsp]    requests=4 lsp_args=[{'action': 'diagnostics', 'path': 'calc.py'}, ...]
                  fixed='value: int = 0'                          → 1 passed in 4.61s
[live-s43-verify] requests=4 verify_calls=2
                  first='verify: 0/1 passed in 0.1s — done-check failed (exit 1)'
                  last='verify: 1/1 passed in 0.1s'               → 1 passed in 3.08s
[live-s43-format] requests=2
                  result='format: messy.py — ruff format ... → exit 0 (0.1s), changed'
                                                                  → 1 passed in 1.92s
```

模型是 `deepseek/deepseek-chat`（直接构造的 `Model` 带 `base_url`，走 `DEEPSEEK_API_KEY`），`max_tokens=320`、`temperature=0`，每个用例硬上限 5 次请求，第 6 次在发出前抛错。三次实测共 10 次请求。

另外用产品路径跑了一次 CLI（`braid -p`，`deepseek/deepseek-flash`，非交互）：

```bash
braid -p "调用 verify 跑一次项目验证，然后用一句话报告结果。" \
  --model deepseek/deepseek-flash --config <临时配置> --cwd <临时目录> --no-context-files --no-session
# 输出：验证通过：2/2 项检查全部成功（files、tests），没有失败。
```

这次跑通的是完整装配：配置文件 → `build_session()` 注入 `verify` → 权限引擎（`full` 模式不询问）→ `ShellOperations` 执行两条命令 → 汇总进助手消息。print 模式不打印请求数，按轨迹至少两次（一次 `verify`、一次收尾回答），没有单独计数。

## 6. 真实端点实测结果

三次实测各自证明一件事。

**`lsp` 的第一条实测暴露了一个真 bug。** 模型按最自然的方式写了 `path: "calc.py"`，工具回"文件不存在：calc.py"。原因是工具把模型的相对路径原样交给管理器，而管理器最终把它交给文件读取，落到了进程的当前目录上。修法是 `resolve_to_cwd(path, cwd)` 在 `lsp/tool.py` 的三个动作入口各做一次，并补一条回归测试（`test_tool_accepts_paths_relative_to_the_session_cwd`）。修完之后的轨迹是模型的一次真实选择：`lsp`（拿到 `reportAssignmentType`）→ `read`（确认原文）→ `edit`（改值）→ 再问一次 `lsp` 确认干净，共 4 次请求。

**`verify` 的实测是完整的两段。** 第一次 `verify` 返回 `0/1 passed`，`done-check failed (exit 1)`；模型用 `write` 创建 `done.txt`；第二次返回 `1/1 passed`。这说明模型读懂了"哪条命令失败、退出码是多少"，并据此采取动作。

**`format` 的实测只有 2 次请求。** 模型直接调用 `format`，拿到 `exit 0 ... changed`，用一句话复述。它没有多余尝试，说明工具描述与参数声明足够清楚。

三次实测都受 5 次请求的硬上限保护：计数在 `stream_fn` 外层，第 6 次直接抛错让用例失败，不会静默超支。

## 7. 尚未覆盖与已知限制

1. **只支持推送式诊断**。客户端能力不声明 `textDocument/diagnostic`，只走 `publishDiagnostics`。默认走拉取的新版服务器拿不到诊断。
2. **不做增量同步**。每次内容变化发全文，几 MB 的单文件会多传一些字节。
3. **一个扩展名一台服务器**。同门语言想同时用两个检查器时只能选一个，另一个通过 `verify` 补。
4. **语言服务器不受沙箱约束**。它以当前用户权限运行，信任边界与 MCP 服务器相同，配置里写什么命令就执行什么命令。
5. **`workspace/symbol` 固定用第一台启用的服务器**。多语言项目里搜别的语言要显式给 `path`，走文档符号。
6. **`verify` 只保留输出尾部**。需要完整日志时模型得用 `bash` 重跑，或读 `bash` 落盘的完整输出。
7. **`format` 只处理单个文件**。批量格式化用 `bash` 跑项目脚本。
8. **子代理默认不带三个新工具**。自定义定义可以写进 `tools`，但本次运行必须真的启用对应配置（没配置时工具不会被创建，子代理拿到"工具不存在"）。
9. **`/status` 不显示验证预算**。当前只能从工具结果里的 `failure streak` 读到。
