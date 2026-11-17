# Braid 的 LSP、格式化与验证闭环

本文回答 Agent 面试里反复出现的一个问题：**模型改完代码，怎么知道自己改对了？** 全文结论来自本仓库源码（`packages/braid-coding-agent/src/braid_coding_agent/` 下的 `lsp/`、`verify/`、`formatting/` 三个包，以及 `config.py`、`tools/prompt_notes.py`、`session/`），给出具体文件与函数名，方便对照阅读。

需要先补齐 Agent 循环的整体流程，可以读同目录的 [braid-agent-loop.md](./braid-agent-loop.md)；想先看工具与外部能力怎么接入，读 [mcp-and-network-tools.md](./mcp-and-network-tools.md)。

---

## 1. 模型的自评为什么不可信

一个语言模型读完自己刚写的代码，说"这里没有问题"，这句话的依据是它自己刚才的输出。同一份上下文里的两次判断会互相印证，错误也会一起被继承。Anthropic 在 Claude Code 里给出的做法是把"能不能跑"交给外部程序：编辑之后运行测试、类型检查或 lint，把输出喂回模型。OpenAI 在 Codex 的智能体循环说明里也把"执行命令并观察结果"列为循环的基本组成。OpenCode 内置了一批语言服务器，文件一打开就启动，诊断直接回流成上下文。

这些产品的共同结构只有一层：**把判定权从模型手里拿走，交给一个结果可复现的程序**。测试要么通过要么失败，类型检查要么报错要么不报，编译器不会因为措辞好听就放过一处类型错误。

Braid 在 S43 之前缺少这一层。`bash` 能跑测试，但"跑哪些、按什么顺序、失败几次该停"每次都要模型临场决定；仓库里也没有任何机制获取编译器对某一行代码的判断。S43 补上三个工具：

| 工具 | 回答的问题 | 输出形态 |
|---|---|---|
| `lsp` | 这一行有错吗？这个符号定义在哪？谁会受影响？ | `文件:行:列 级别: 消息 [规则名]` |
| `format` | 这个文件的风格符合项目约定吗？ | 命令、退出码、文件有没有被改写 |
| `verify` | 整个项目现在过不过？ | 每条命令的退出码、耗时、输出尾部 |

三个工具都由配置驱动。没有 `[lsp.*]`、`[[verify.commands]]`、`[format.commands]` 中的相应条目，对应工具不会被创建，模型连声明都看不到。这条规则的理由在 `cli.py` 的 `build_session()` 里：提示词只列真的创建出来的工具（`created = [name for name in allowed if any(tool.name == name for tool in tools)]`）。一个声明了却没有服务器可用的工具，会让模型反复尝试同一件做不成的事。

---

## 2. LSP 客户端：让编辑器那套协议为模型服务

### 2.1 配置形状与路由

```toml
[lsp.python]
command = ["pyright-langserver", "--stdio"]
extensions = [".py", ".pyi"]
language_id = "python"
root_markers = ["pyproject.toml", "setup.cfg", ".git"]
timeout_seconds = 15
env = { PYTHONPATH = "src" }
initialization_options = { useLibraryCodeForTypes = true }
```

字段由 `lsp/settings.py` 的 `LspServerSettings` 定义，解析在 `config.py` 的 `_merge_lsp()`。三个决定值得说明。

`command` 是 argv 数组，不经过 shell。语言服务器由 Harness 直接 spawn，写成一段 shell 字符串只会多一层引号解析和一条多余进程，配置里多一个空格就变成"服务器起不来"。

`extensions` 决定路由。`LspSettings.server_for(path)` 按配置顺序找第一台 `enabled` 且声明了这个扩展名的服务器。多台抢同一个扩展名时先声明的赢，`enabled = false` 用于临时关掉一台而不删配置。

`root_markers` 决定工作区根。语言服务器按根目录找项目配置与解释器，根定错时它仍会分析代码，只是按错误的 `pyrightconfig.json` 或错误的 Python 环境分析。`lsp/manager.py` 的 `_find_root()` 从文件所在目录向上找第一个含标记文件的目录，一个都没找到就用会话的工作目录。这一条在实测里很关键：只给 `rootUri` 时 pyright 会把工作区根落到自己的安装目录（日志里写着 `Server root directory: .../pyright/dist/dist`），补上 `workspaceFolders` 之后才变成项目目录。`LspClient._initialize_params()` 两个字段都给。

跨文件覆盖按字段合并：项目配置只写 `timeout_seconds = 5`，全局配置里的 `command` 与 `extensions` 继续生效；`env` 与 `initialization_options` 按键合并，加一个环境变量不必重抄整张表。

### 2.2 握手与一次诊断的完整时序

```mermaid
sequenceDiagram
    participant T as lsp 工具
    participant M as LspManager
    participant C as LspClient
    participant S as 语言服务器

    T->>M: diagnostics("src/app.py")
    M->>M: 按扩展名选服务器，向上找 root_markers
    alt 该根上还没有客户端
        M->>C: LspClient(settings, root)
        C->>S: spawn + initialize(workspaceFolders, capabilities)
        S-->>C: capabilities
        C->>S: initialized
    end
    M->>C: sync(path, text)
    C->>S: textDocument/didOpen 或 didChange(version+1, 全文)
    T->>C: 等一条更新的 publishDiagnostics
    S-->>C: publishDiagnostics(uri, version, diagnostics[])
    C-->>T: tuple[Diagnostic]
    T-->>T: 按 severity 过滤、排序、截断
```

### 2.3 文档同步：版本号加内容摘要

诊断是服务器**主动推送**的，中间没有请求与响应的配对，所以需要一套规则判断"这条推送对应我刚发的那一版内容"。`LspClient` 用了两层：

1. 每次推送记一个全局递增序号 `self._seq`。请求诊断前记下当前序号作为 baseline，只接受序号更大的推送。
2. 推送里带 `version` 时，还要求 `version >= ` 刚发出的文档版本。

第一层挡住"上一次分析的结果在这一次请求之后才到"，第二层挡住乱序到达的旧版本。pyright 会带上 `version`，规范里它是可选的，所以另一层必须保留。

内容摘要（`sync()` 里的 SHA-256）解决另一个问题：模型连问两次诊断，第二次的内容没变。如果每次都发 `didChange`，服务器会重新分析一遍，而结果与上一次相同；如果不发又去等新推送，就会一直等到超时。`sync()` 在摘要相同时直接返回当前版本，`diagnostics()` 发现内容没变就返回缓存。

`didChange` 一律发全文。服务器通常声明增量同步（`textDocumentSync = 2`），LSP 规范允许 `contentChanges` 只带 `text` 表示整篇替换，pyright、ruff、gopls 都接受。算增量 diff 需要维护一份镜像并处理 UTF-16 偏移，换来的只是少传几 KB。

### 2.4 为什么不声明"拉取诊断"

LSP 有两套诊断传递方式：服务器推送 `publishDiagnostics`，或者客户端用 `textDocument/diagnostic` 主动拉取。客户端能力里声明了拉取支持之后，部分服务器就不再推送。`_client_capabilities()` 只声明推送，兼容面最广。

服务器发来的请求（`client/registerCapability`、`window/workDoneProgress/create`、`workspace/configuration`）一律回 `null`。规范允许这个最小回应，主要作用是别让对面等在那里。测试里那条假服务器把"收到 null"当作推送诊断的前提，客户端不回包就会表现为诊断超时，这条路径因此被固定住。

### 2.5 行列基址

LSP 的行与列都从 0 开始，模型读过的 `grep -n` 输出从 1 开始。转换只在 `lsp/client.py` 的 `_position_params()` 与 `lsp/model.py` 的解析函数里做，工具参数按 1 基收。两处各转一次，总有一处会多减一，症状是模型跳到隔壁一行改错地方。

### 2.6 超时、崩溃与重启

一次请求的等待上限是 `timeout_seconds`，默认 15 秒。首次分析一个大项目可以花十几秒，这个值可以逐服务器调。

失败分四类，处置各不相同：

| 情况 | 异常 | 处置 |
|---|---|---|
| 预算内没等到响应 | `LspTimeout` | 丢弃客户端，下次调用重新 spawn |
| 进程退出、管道关闭 | `LspServerGone` | 同上，错误消息带上 stderr 尾部 |
| 对面说的不是 LSP | `LspProtocolError` | 同上，说明哪一段不合规 |
| 服务器回了 `error` | `LspResponseError` | 原样把方法与错误码给模型 |

丢弃逻辑在 `LspManager._guard()`。一个卡在分析里的进程留着重用，后续每次调用都会连着超时；重启之后文档从 `didOpen` 重来，版本号清零，状态不会错位。诊断等待期间如果进程退出，`_await_publish()` 会立刻抛 `LspServerGone`，不必等到超时才报一个含糊的"没有诊断"。

关闭走 `shutdown` 请求加 `exit` 通知，超时后杀进程组。`start_new_session=True` 让服务器成为新进程组的组长，`killpg` 才能连它启动的子进程一起收掉。

### 2.7 工具输出

```text
lsp diagnostics: src/app.py — 2 shown of 3 (2 error, 1 warning)
src/app.py:12:5 error: "parse" is not defined [reportUndefinedVariable]
src/app.py:20:1 warning: "unused" is not used
```

首行给结论，之后一行一条。`文件:行:列` 的形状让模型可以直接跳到那一行；`[规则名]` 是 pyright 的规则标识（`reportAssignmentType` 这类），模型据此知道该改类型还是改调用。

默认只给 `error` 与 `warning`。一个中等规模的 Python 文件在 pyright 下常有几十条 `hint`，会挤掉真正要修的两条错误。`severity` 参数可以放宽到 `info`，也可以收紧到 `error`；`limit` 默认 50，超出的只报数量。

`definition`、`references` 需要 `line`，`column` 默认 1。`symbols` 给了 `path` 就列文档符号（保留嵌套），给了 `query` 就搜整个工作区。工作区搜索没有具体文件可依，用第一台启用的服务器与会话工作目录的根。

---

## 3. `format`：为什么做成工具

"保存后自动格式化"是一类常见设计。钩子在 `after_tool_call` 里拿到刚写完的文件，跑一遍格式化，模型完全感知不到。Braid 选择了工具，理由是可审计。

文件在模型看不见的地方被改动，会带来两个具体问题。模型下一回合读到的内容与它自己写的不一致，它以为行号还是原来的；`/diff` 里出现一段没人认领的改动，用户分不清是模型写的还是钩子改的。工具则是显式的：模型说"我要格式化这个文件"，权限引擎按 `format` 这个名字与路径判定，结果里写明跑了哪条命令、退出码是多少、文件有没有被改写。

```toml
[format.commands]
".py" = ["ruff", "format", "{path}"]
".ts" = ["npx", "prettier", "--write", "{path}"]
```

`{path}` 占位符是必填项，配置读取阶段（`config.py` 的 `_merge_format()`）就校验。没有占位符的命令（`prettier --write` 不带文件）会去格式化 stdin 或整个仓库，两种都不是"格式化我刚写的这个文件"。这类配置在启动阶段就被拒绝，不必等到第一次调用才发现它格式化了半个仓库。

同一扩展名只配一条命令。需要串两条（先 `isort` 再 `black`）时写成项目脚本由配置调用，工具里不引入"步骤数组"，那等于在配置里重写一遍 shell。

结果里的 `changed` 字段由执行前后的 SHA-256 比较得出。模型经常在格式化之后继续编辑同一个文件，它需要知道自己手上那份内容已经被重排过。

---

## 4. 验证闭环：把"做完了"绑在一次真实执行上

### 4.1 命令顺序由配置决定

```toml
[verify]
timeout_seconds = 600
fail_fast = false
max_consecutive_failures = 3

[[verify.commands]]
name = "lint"
command = "uv run ruff check ."

[[verify.commands]]
name = "types"
command = "uv run pyright"

[[verify.commands]]
name = "tests"
command = "uv run pytest -q"
```

`verify` 工具没有参数。跑哪些命令、什么顺序、各自超时多久，全部来自配置。把命令选择交给模型，等于让它挑几条容易通过的检查来证明自己做完了。

`fail_fast` 默认关闭，四条命令全部跑完再汇总，模型一次拿到三类错误比修一轮问一轮更省请求。把最慢的测试放前面时，打开 `fail_fast` 更合适。

### 4.2 输出怎么截

一条 `pytest` 失败可能打印几千行。每条命令的展示上限是尾部 40 行与 8KB，失败原因与统计都在尾部。整段输出超过 512KB 时，缓冲保留头尾各 256KB，中间插一行标记：`ruff` 的错误在头部，`pytest` 的结论在尾部，只留一边都会丢掉关键信息。

超时与"退出码 1"在摘要里分开写。前者表示这条命令的结果未知，后者表示它跑完了并报告有问题。模型据此判断该重跑还是该改代码。

### 4.3 失败预算：三次之后停下来

模型修 bug 的典型失败模式是"改一版、跑一次、还是红、再改一版"。三次之内这是正常迭代；三次之后继续同一个循环只是在消耗 token，而且它已经不再读错误信息了。`VerifyBudget`（`verify/runner.py`）把这个边界做成硬约束：

| 第几次调用 | 行为 |
|---|---|
| 第 1、2 次失败 | 结果带完整摘要与 `failure streak: n/3`，模型继续修 |
| 第 3 次失败 | 摘要写明"下一次调用会被拒绝，现在把剩余错误报给用户" |
| 第 4 次调用 | **不执行命令**，返回上一次的摘要并置 `terminate`，本次 run 到此结束 |

第 4 步用的是工具结果里的 `terminate` 建议。Agent 循环的约定是：整批调用的结果都为真时，这一批执行完就停，不再请求模型。这样"停"是真实的停止，不依赖模型自愿听话。`verify/tool.py` 的 `execute()` 里先查 `budget.exhausted`，命中就直接返回，命令一个字都不跑。

预算挂在会话上，用户发出新提示时清零（`AgentSession.prompt()` 调用 `budget.begin_turn()`）。换一个需求就是新的一轮，之前那个任务的失败次数不该继续压着它。同一回合内的自动重试与压缩续跑都属于同一个任务，不重置。

### 4.4 与完成证据的联动

S24 的完成证据（`session/evidence.py`）记录一次 run 里"改了哪些文件"与"跑过哪些检查"，收尾时如果改了文件却没跑过检查，会给模型补一句提醒。`verify` 必须被算进"跑过检查"，否则一个刚跑完 `verify` 的 run 会收到"请运行验证"的提醒，模型只好再跑一遍。

`RunEvidence.note_end()` 对 `verify` 的处理与 `bash` 不同：`verify` 被调用过就算跑过检查，与它自己的退出码无关。一条失败的 `bash` 命令可能只是普通命令出错，而 `verify` 的输出永远是检查结果。

---

## 5. 权限与沙箱：三个工具各自归哪一类

`permissions/engine.py` 里三张集合决定运行模式下的行为：

| 工具 | 分类 | `read-only` / `plan` | `accept-edits` |
|---|---|---|---|
| `lsp` | `READ_ONLY_TOOLS` | 放行 | 按 `default` 判定 |
| `verify` | `SHELL_TOOLS` | 拒绝（模式级） | 按 `default` 判定，通常询问 |
| `format` | `WRITE_TOOLS` | 拒绝（模式级） | 自动放行 |

`lsp` 归只读，因为它启动语言服务器并读取文件、计算诊断，不写工作区；规划模式正需要它判断"这么改会不会错"。路径规则对它同样生效，`**/.env` 会让一次诊断请求被拒绝。

`verify` 归命令执行，与 `bash` 同一类。它会执行外部程序、可能写缓存目录，规划模式不该跑它。

`format` 归写工具，`accept-edits` 自动放行，路径规则照样拦下 `.env` 这类文件。

`verify` 与 `format` 的命令走 `ShellOperations`，沙箱开启时与 `bash` 受同一条边界约束：`--sandbox workspace-write` 下写工作区可以，写 `~/.ssh` 被拒。语言服务器是独立进程，不受沙箱约束，它的风险等级与 MCP 服务器同一档：配置里写了哪条命令，那条命令就以当前用户权限运行。

---

## 6. 用户看到什么

### 6.1 配置

项目里的 `.braid/config.toml` 加上三段，重启 `braid` 即生效：

```toml
[lsp.python]
command = ["pyright-langserver", "--stdio"]
extensions = [".py"]
language_id = "python"
root_markers = ["pyproject.toml", ".git"]

[[verify.commands]]
name = "lint"
command = "uv run ruff check ."

[[verify.commands]]
name = "tests"
command = "uv run pytest -q"

[format.commands]
".py" = ["ruff", "format", "{path}"]
```

`--tools` 白名单里出现 `lsp,verify,format` 三个名字；`/status` 的上下文信息里工具数从 13 变到 16。

### 6.2 一次修复回合

模型接到"把 `calc.py` 的类型错误修掉"，典型轨迹是四步：

```text
[lsp] calc.py                       → calc.py:1:14 error: Type "Literal['text']" is not
                                       assignable to declared type "int" [reportAssignmentType]
[read] calc.py                      → value: int = "text"
[edit] calc.py                      → Successfully replaced 1 block(s)
[lsp] calc.py                       → No diagnostics. The file parses and type-checks clean.
```

工具卡片上显示工具名与最能说明意图的那个参数（`path` 优先）。模型在回答里引用的是 `文件:行:列` 与规则名，用户可以照着核对。

### 6.3 验证失败与停下来的那一刻

```text
verify: 1/3 passed in 12.4s — types failed (exit 1), tests failed (exit 1)
[1/3] lint — uv run ruff check . → passed (0.8s)
[2/3] types — uv run pyright → failed (exit 1) (3.1s)
    src/app.py:12:5 - error: "parse" is not defined ...
[3/3] tests — uv run pytest -q → failed (exit 1) (8.5s)
    ... 3 failed, 41 passed ...
failure streak: 1/3
Fix the errors above, then call verify again. 2 attempt(s) left.
```

第三次失败后的那段文字会变成"下一次调用会被拒绝，请把剩余错误报给用户"。第四次调用得到的是：

```text
verify refused: 3 consecutive verification runs already failed, so it will not run again
in this turn. Stop editing and report the remaining errors to the user.

verify: 0/3 passed in 12.3s — ...
```

同时 `terminate` 让这一批工具执行完之后直接收尾，用户看到的最后一条助手消息就是模型在报告剩余错误，不会再有第五轮"我再试试"。

### 6.4 退出时的清理

`braid` 进程退出前会 `await lsp_manager.close()`，把 `shutdown` / `exit` 发出去，再确保进程组被清理。Ctrl+C 走同一条路径，语言服务器不会留在后台。

---

## 7. 与其他产品的对照

| 能力 | Claude Code | Codex CLI | OpenCode | Braid |
|---|---|---|---|---|
| 诊断来源 | 编辑器集成与工具 | 主要靠命令与搜索 | 内置多种 LSP，诊断回流 | 配置化的 LSP 客户端，四个动作 |
| 触发时机 | 编辑后 | 模型主动跑命令 | 文件打开时启动 | 模型按需调用 `lsp` |
| 验证命令 | 由模型决定 | 由模型决定 | 由模型决定 | 配置声明顺序，工具无参数 |
| 失败重试上限 | 无硬边界 | 无硬边界 | 无硬边界 | 连续 3 次后第 4 次拒绝并结束 run |

OpenCode 的文档自己写了一句值得引用的话：LSP 会占内存、可能失步，很多项目直接跑 lint 或类型检查更稳。这也是 Braid 同时提供 `lsp` 与 `verify` 的原因，两个工具解决的是同一类问题的两种尺度：单行级别的即时反馈，与整个项目的最终判定。

---

## 8. 已知限制

1. **只支持推送式诊断**。声明了拉取能力的服务器（部分新版服务器默认走拉取）在这里仍然会被要求推送；不推送的实现拿不到诊断。
2. **一个扩展名一台服务器**。同一门语言想同时用 `ruff server` 与 `pyright` 时只能选一台，另一台的检查通过 `verify` 补。
3. **不做增量文档同步**。每次内容变化发全文，超大文件（几 MB 的单文件）会多传一些字节。
4. **语言服务器不受沙箱约束**。它以当前用户权限运行，信任边界与 MCP 服务器相同。
5. **`verify` 的输出只保留尾部**。需要看完整日志时，模型要用 `bash` 重跑那条命令，或读 `bash` 落盘的完整输出。
6. **子代理默认不带这三个工具**。自定义代理定义可以在 `tools` 里写它们，前提是本次运行真的启用了对应配置。
7. **`format` 只处理单个文件**。批量格式化用 `bash` 跑项目脚本，工具不提供目录参数。

---

## 9. 面试追问与回答要点

**问：为什么不让模型自己判断代码对不对，非要接一个语言服务器？**

自评的依据是模型自己的输出，同一份上下文里的两次判断会互相印证。编译器的判定结果是可复现的：同一份代码、同一套配置，报错与否每次都一样。把判定权交出去，模型才有可能在"我以为对"和"实际不对"之间发现自己错了。这也是这三个工具存在的全部理由。

**问：为什么诊断要等服务器推送，不直接请求？**

LSP 的推送模型没有请求与响应配对，等待需要额外的匹配规则。Braid 用"全局递增序号 + 文档版本"两层判断，只有序号在本次请求之后、版本不低于刚发出的版本的推送才被采纳。内容没变时读缓存，否则连问两次的第二次必然超时。

**问：`verify` 为什么不给模型参数？**

参数化会带来两种退化。模型可以挑几条容易过的命令，也可以把顺序调成"先跑最慢的"。命令顺序是项目约定，属于配置；模型只决定"什么时候验证"。

**问：三次失败就停，会不会太早？**

这个上限约束的是"同一个循环里反复改"。三次失败之后模型已经拿到了完整错误摘要，继续改的依据只剩它自己的猜测。停下来的动作由工具结果里的 `terminate` 触发，是真实的停止，不靠模型自觉。用户换一个需求继续说时预算清零，不会被上一个任务牵连。

**问：为什么 `format` 不做成钩子？**

钩子会在模型看不见的地方改文件。模型下一回合读到的内容与它写的不一致，行号也对不上；`/diff` 里出现一段没人认领的改动。做成工具之后，这次改动有调用方，有权限判定，也能在结果里查到。

**问：怎么防止模型假装跑过测试？**

三层。提示词里有一条硬规则（没有在本会话里跑过就不能说通过）；完成证据记录真实的工具事件，改了文件却没跑检查时补一句提醒；`verify` 的结果里带着每条命令的退出码与输出尾部，用户能直接核对。三层里最可靠的是第三层，前两层只是把"没有证据"这件事说出来。

**问：LSP 客户端和 MCP 客户端有什么共同点？**

两者都是 JSON-RPC 2.0 加子进程，都要处理超时与取消，都要清理进程组，也都要给失败分类。Braid 没有把两者合成一个"通用 JSON-RPC 客户端"：MCP 的消息面是 `tools/*`，LSP 是 `textDocument/*` 加服务器主动推送，合起来只会得到一个两边都要写条件的抽象。共用的部分（`Content-Length` 分帧、错误类型）各自实现一份，代码量比抽象层还少。

---

## 10. 想自己跑一遍

```bash
# 离线：假服务器覆盖协议行为，真实 pyright 覆盖"改完文件再问一次"
uv run pytest -q packages/braid-coding-agent/tests/lsp/

# 真实端点（会花钱；每个用例最多 5 次请求）
uv run --env-file .env pytest packages/braid-coding-agent/tests/tools/test_s43_tools_live.py \
    -m network -q -s
```

设计记录与逐条验证结果见 `docs/learning/053-lsp-format-and-verification-loop.md`。
