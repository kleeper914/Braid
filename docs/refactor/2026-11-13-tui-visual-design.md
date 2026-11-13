# TUI 界面美化设计（第二阶段）

日期：2026-11-13
分支：`refactor/optimize-tui`
状态：设计与可预览 demo 已通过审查，集成结果见 `docs/refactor/2026-11-13-tui-integration.md`。
范围：终端界面的视觉结构与交互呈现。命令表、参数、输出契约沿用第一阶段的结果，agent 执行层没有改动。

## 1. 现状与约束

### 1.1 渲染链路

`cli.py` 用 `RenderStyle(width=_terminal_width(), color=sys.stdout.isatty())` 构造样式，宽度在 TTY 下夹到 40–120 列，非 TTY 固定 80 列。`StreamRenderer` 消费 `SessionEvent`，把每次会话写成连续的行：

- 助手文本按 delta 追加，用 `wcwidth` 计算显示宽度折行；`message_end` 到达时以官方消息校正。
- 工具调用折叠成一行摘要 `✓ read notes.txt · 12ms · 1.2KB`；并发执行时共用一行聚合 spinner，靠 `\r\x1b[K` 原地覆盖。
- `notice` 输出暗色的 `· ` 行，`warning` 输出黄色 `[注意]`，`error` 输出红色 `[错误]`，`write_user` 回显青色的 `braid> `。
- `status_line` 在每条助手消息结束后输出一行 `model · tokens/window · $cost`，仅在 TTY 下生效。

启动时 `_show_banner()` 打印三行纯文本：版本与模型、会话文件与工作目录、帮助提示。输入由 `PromptToolkitInput` 的 `PromptSession` 承载，提示符是 `braid> `，补全候选只在行首出现。`braid_tui` 包提供组件树、行 diff 与 CSI 2026 同步输出，目前只在 `examples/s20_tui.py` 里演示，没有接入 REPL。

### 1.2 必须保持的契约

| 契约 | 来源 | 美化后保持方式 |
|---|---|---|
| 非 TTY 输出不含 ANSI 控制字符与 `\r` | `tests/cli/test_repl.py` 逐字断言 | `color=False`、`live=False` 时只输出纯文本行，所有装饰走 `color=True` 分支 |
| 事件顺序不变 | `fixtures/events/` golden fixture、JSON 与 RPC 共用 | 只改 `StreamRenderer` 的行内容，事件消费顺序不动 |
| 命令名、参数、文本契约不变 | `modes/repl_commands.py` 的 `SPECS` | 面板呈现读取同一张表，不另建清单 |
| 宽度按显示宽度折行 | `render/stream.py` 的 `display_width` | 两列对齐、分隔线、进度条都复用 `display_width`，修复 `/help` 中文 usage 错列 |
| 测试固定 `width=80`、`color=False` 可逐字比对 | `ReplOptions` 与包内快照测试 | 视觉装饰只在 `color=True` 时增加，纯文本行的内容与顺序保持 |
| Tab 确认补全、方向键移动候选 | `docs/refactor/2026-11-13-tab-completion.md` | 补全菜单增加分组与状态标记，按键语义不变 |

### 1.3 参考的界面元素

参考 Claude Code 的交互模式文档（本会话已读取完整内容）、Codex CLI 与 Gemini CLI 常见的终端布局，取用三类元素：启动时的会话信息区、随输入显示的命令菜单、底部的模型与用量状态行。工具摘要、思考折叠、差异查看器按 Braid 现有的事件与命令输出重新组织。

## 2. 设计方案

### 2.1 总体形态

界面保持行式渲染，配合一条固定在屏幕最后一行原地刷新的状态行。会话内容继续追加进 scrollback，用户能向上翻看历史，管道重定向与日志收集仍然拿到纯文本。`braid_tui` 的全屏差分渲染器留在独立包里，本方案不接管终端 raw mode，也不与 `prompt_toolkit` 争夺屏幕控制权。这样的形态在现有架构内即可达到成熟工具的视觉信息密度。

### 2.2 屏幕分区

```mermaid
flowchart TB
    A["顶部会话卡：版本、模型、工作目录、会话文件、上下文占用"] --> B["对话区：用户消息、助手正文、工具摘要、折叠的思考块"]
    B --> C["命令面板：/help、/model、/context、/diff、/plan、/tasks 的分组视图"]
    C --> D["输入区：提示符、占位提示、命令补全菜单"]
    D --> E["底部状态行：模型、上下文百分比、费用、工具数、快捷键"]
```

顶部会话卡取代现有三行 banner，只在启动时显示一次。对话区按消息类型分区，命令面板是命令执行时插入的一段结构化行，输入区由 `PromptSession` 负责，底部状态行用 `\r\x1b[K` 原地覆盖。

### 2.3 主题与配色

提供浅色与深色两套主题，浅色是默认值。`cli.py` 增加 `--theme light|dark`，`RenderStyle` 增加 `theme` 字段；`NO_COLOR` 环境变量或非 TTY 直接采用无颜色路径。

| 用途 | 浅色 | 深色 | ANSI 映射 |
|---|---|---|---|
| 窗口背景 | `#f7f8fa` | `#16181d` | 背景色 SGR |
| 面板背景 | `#ffffff` | `#1d2027` | 背景色 SGR |
| 正文 | `#1f2328` | `#e6e8eb` | 前景色 SGR |
| 次要文字 | `#6b7280` | `#8b949e` | `dim` |
| 强调色 | `#5b5bd6` | `#a78bfa` | 加粗前景 |
| 用户消息 | `#0969da` | `#79c0ff` | 前景色 SGR |
| 成功与完成 | `#1a7f37` | `#3fb950` | `green` |
| 警告 | `#9a6700` | `#d29922` | `yellow` |
| 错误 | `#cf222e` | `#f85149` | `red` |
| 分隔线 | `#d8dee4` | `#30363d` | `dim` |
| 选中项 | `#eef2ff` | `#2d2f45` | 反色 SGR |

`color=True` 时用 truecolor 序列 `\x1b[38;2;R;G;Bm` 输出主题色，`color=False` 时不写入任何 SGR。现有 `_COLORS` 字典扩展成主题表，调用点仍经过 `_paint()`。

### 2.4 组件规格

| 区域 | 内容 | 数据来源 | 刷新时机 |
|---|---|---|---|
| 会话卡 | 版本、模型、工作目录、会话文件名、上下文进度条、累计费用 | `__version__`、`session.model`、`SessionManager`、`context_status()` | 启动时一次；`/model`、`/clear`、`/resume` 切换后重画标题行 |
| 用户消息 | 左侧色条、`用户` 标签、正文 | `ReplInput.read_line` 的输入文本 | 每次提交输入 |
| 助手正文 | 无前缀正文，按显示宽度折行 | `TextDeltaEvent` 与 `MessageEndEvent` | 流式追加 |
| 工具行 | 运行中 `● tool args` 加 spinner，完成 `✓ tool args · 耗时 · 体积`，失败 `✗` | `tool_execution_start` / `tool_execution_end` | 工具状态变化 |
| 思考块 | `◌ 思考 N 字（已折叠）` | `ThinkingEndEvent` | 思考结束 |
| 命令面板 | 标题、分隔线、分组表、状态标记 | `SPECS`、`context_status()`、`git diff` 输出 | 命令执行时 |
| 输入区 | `❯ ` 提示符、灰色占位文字、分组补全菜单 | `PromptSession`、`_CommandCompleter` | 每次按键 |
| 状态行 | 模型、上下文百分比与进度条、费用、工具数、快捷键提示 | `context_status()` | 每条助手消息结束、工具状态变化、窗口尺寸变化 |

状态行的刷新沿用 `_close_status()` 的机制：输出任何内容之前先擦掉状态行，内容输出完成后再重画。这样流式文本、工具摘要与状态行不会插进同一行。

### 2.5 命令面板规格

| 命令 | 界面呈现 |
|---|---|
| `/help` | 两组标题「可用命令」「预留接口」，第二组标题带「未实现执行能力」说明；两列按 `display_width` 补齐，中文 usage 不再错列；预留条目末尾标注 `· 接口` |
| `/model` | 当前模型用 `●` 标记，按 provider 分组，列出 `provider/id`、上下文窗口、输出上限、输入能力与思考档位 |
| `/context` | 上下文占用进度条、百分比、窗口、触发线与剩余空间，超过阈值时进度条转为警告色 |
| `/diff` | 文件标题、行号、`+`/`-` 着色、末尾变更统计；超过 200 行时显示截断提示 |
| `/status` | 会话信息卡、累计用量、费用、工具清单 |
| `/plan` | 步骤清单，用 `●` 进行中、`✓` 完成、`○` 待办；当前阶段没有计划数据时给出一行说明 |
| `/tasks` | 后台任务列表，按运行中、完成分组；空列表给出一行说明 |
| `/branch` | 分支点列表带序号与角色预览，切换后重画会话卡标题行 |
| `/export` | 导出结果一行提示，包含消息数与文件路径 |
| `/effort` | 当前档位与模型支持的档位列表，钳制发生时用警告色标出实际档位 |
| `/hooks` | 已装载扩展与七个事件名的分组表 |
| `/mcp` | 服务器状态表，列出状态、工具数与最近错误 |
| 预留接口 | 一行说明，包含命令名、缺失能力与依赖切片，末尾用次要色标出 `接口` |

所有面板都读取 `SPECS` 的 `status` 与 `note`，面板呈现不会引入第二份命令清单。

### 2.6 交互细节

- 行首输入 `/` 显示分组补全菜单，可用命令与预留接口分栏，预留条目带状态标记。Tab 把高亮候选写入输入行并收起菜单，方向键与 Shift+Tab 继续移动候选。
- 输入区占位文字显示「输入问题，/ 查看命令」，提交后清空。
- `Ctrl+C` 取消当前回答，`Ctrl+D` 退出，空闲时 `Ctrl+C` 退出，两级语义沿用 `InterruptRouter`。
- 聚合 spinner 由 `STATUS_TICK_SECONDS` 推进，工具摘要行带耗时与体积，失败行用错误色。
- 窄于 60 列时隐藏工作目录、费用与工具数，状态行只保留模型与上下文百分比；窄于 40 列时进度条退化为纯数字。
- 窗口尺寸变化时按新宽度重画会话卡与状态行，折行继续使用 `display_width`。

### 2.7 无颜色输出

管道与日志采集场景沿用现有纯文本行：没有色块、没有进度条图形、没有 `\r`，状态行整行省略。面板用空行与短横线分隔，两列对齐用空格补齐。`tests/cli/test_repl.py` 的断言继续成立。

## 3. 集成时的文件映射

下表是集成时的文件映射，实际改动与验证结果见 `docs/refactor/2026-11-13-tui-integration.md`。

| 文件 | 预计改动 |
|---|---|
| `render/theme.py`（新增） | 主题数据类、两套配色、ANSI 序列生成、按显示宽度补齐两列 |
| `render/stream.py` | `RenderStyle` 增加 `theme`；新增 `section()`、`key_value()`、`progress()`、`panel_row()`；`_paint()` 读取主题；`/help` 相关输出按显示宽度对齐 |
| `modes/repl.py` | `_show_banner()` 改成会话卡；`_status_line_text()` 扩展字段；状态行原地刷新；命令输出改成面板；消息前缀与图标 |
| `cli.py` | 增加 `--theme light|dark`，把主题传给 `RenderStyle` |
| `modes/repl_commands.py` | 保持不动，命令表继续是解析、补全、帮助与面板的单一事实源 |
| `braid_tui` | 保持独立，本方案不接入全屏差分渲染 |
| 测试 | 新增主题单测、面板纯文本快照、TTY 状态行刷新测试；补充中文 usage 列宽断言；保持非 TTY 纯文本断言 |

## 4. 提炼出的 Agent 知识

视觉层与协议层要分开。渲染器消费的是同一串 `SessionEvent`，美化只改变「这串事件写成什么行」，事件顺序、转录与 JSON/RPC 的 wire 映射保持不动。界面改动因此不会扩散到 agent 执行层。

命令表是界面呈现的单一事实源。面板分组、补全菜单、状态标记都读取 `SPECS` 的 `status` 与 `note`，新增命令时只需要登记一处。第一阶段把预留接口做成一等公民，正是为了让第二阶段的分组呈现有数据可用。

终端输出有两条互相独立的路径。TTY 下可以用颜色、原地覆盖与进度图形，管道下必须保持纯文本。把这条判断收敛到 `RenderStyle.color` 与 `live`，界面代码就不需要在每个输出点重复判断。

状态行的困难在于它与所有追加输出共用屏幕最后一行。输出内容前擦除、输出完成后重画，是行式渲染里能稳定维持固定信息区的做法；全屏渲染才需要接管光标与 resize。

## 5. 验证方式

本阶段只交付设计文档与可预览 demo，项目源码零改动，命令表与渲染实现保持上一阶段的状态。

- `docs/refactor/tui-preview.html` 是自包含的 HTML demo，浏览器打开即可切换主题与场景，并播放流式回答。
- demo 的结构检查使用标准库 `html.parser`，确认标签与脚本块完整，并检查八个场景节点与主题切换节点都存在。
- `git status --short` 与 `git diff --stat` 用来确认本阶段没有修改任何 `.py` 文件。
- 上一阶段代码定稿后的完整 `make verify` 结果为 `1403 passed, 40 deselected in 51.65s`。当前执行环境的安全中心阻止删除临时文件，会让依赖 `tmp_path` 的用例在 fixture 阶段报错，本阶段没有重跑全量测试。真实 provider 测试没有运行，没有发出付费请求。

## 6. 尚未覆盖的场景与已知限制

- demo 在浏览器里用 CSS 模拟终端窗口，字体度量、行高与 ANSI 着色和真实终端存在差异；集成时需要用主题表里的 SGR 序列复现同样的视觉层次。
- 主题色使用 truecolor SGR，只支持 16 色的终端会显示近似色；`NO_COLOR` 与非 TTY 输出保持纯文本。
- 状态行的原地刷新依赖 `live=True`，在部分多路复用终端里可能与窗口尺寸变化重排叠加，集成时会用现有 `resize` 处理路径覆盖。
- demo 展示的是静态场景与流式演示，没有接入真实的 faux provider 事件流；集成后用现有包内快照测试固定输出。
- 命令面板的分组呈现沿用现有命令文本，预留接口仍然只输出依赖说明，不会执行任何动作。

## 7. 后续步骤

设计已通过审查，按第 3 节的文件映射完成集成，先补充测试再改实现，接着运行最小相关测试与 `make verify`，并更新 `docs/learning/README.md` 索引与 graphify 图谱。集成的实现细节、验证结果与已知限制见 `docs/refactor/2026-11-13-tui-integration.md`。
