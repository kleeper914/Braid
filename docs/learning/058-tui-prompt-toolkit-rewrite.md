# 058 TUI 用 Rich + prompt_toolkit 重写：内容块渲染、可响应输入与审批浮层

## 1. 现状与问题

`--tui` 的全屏路径此前由 `braid_tui` 自研差分渲染驱动。逐行阅读实现后确认的失效点：

- 回合期间 `Tui.run()` 在主循环里 `await _turn()` → `await session.prompt()`，输入循环停住。Ctrl+C 的 `session.abort()`、退出、resize 都排到回合结束才生效；`_run_task` 从未赋值，`_cancel_run()` 恒为空操作。
- `TerminationHandler` 装了处理器却没有调用 `wait()` 或读取 `exit_code`，SIGTERM / SIGHUP 既不退出也不 `dispose()`，`run()` 恒返回 0。
- 用户消息在 `_submit` 与 `MessageStartEvent(UserMessage)` 两处写入历史。`run(initial=...)` 只走事件路径，两条入口结果不一致。
- 历史滚动用固定 80 列算内容高度，真实绘制按终端宽度折行，窄终端末尾历史不可达；没有 follow-end，新输出落在视口外。
- 矮终端（行数小于 9）会裁掉状态栏与输入框。`Screen.render` 超宽防御按 codepoint 切片，切断 ANSI 序列。
- `TerminalKeys` 按 32 字节读原始键流，残缺 UTF-8 与半截 CSI 被拆成独立键；没有 alternate screen，退出后终端停在最后一帧。
- 渲染只有纯文本与自绘面板：模型回答里的 Markdown、代码块、表格原样显示；工具只报一行摘要；没有 Diff 高亮；审批与提问通道未绑定，需要审批的工具一律拒绝。
- `TuiModel` 侧：思考卡跨回合残留、流式答案不进快照、重复 start 覆盖展开状态、缺 start 的 end 静默丢弃、`TextStartEvent` 无条件清答案、`ThinkingLevelChangedEvent` 与 `SummarizationRetry*Event` 无界面反馈。

## 2. 外部调研与设计取舍

Claude Code 用 React + Ink + Yoga（社区逆向资料，仅作模式参考）。Codex CLI 的 `codex-tui` 用 Ratatui + Crossterm，`Op` / `EventMsg` 把 UI 与 agent 循环解耦。opencode 的 Go TUI 用 Bubble Tea，事件与按键走同一队列，`rendering` / `dirty` 合并渲染，viewport 用 `AtBottom()` 决定跟随末尾。三种工具共同采用的模式是：单一事件队列、归约与绘制分离、agent 回合作后台任务、差分绘制、alternate screen、用户上滚时保持位置、尺寸变化使折行缓存失效。

两个库的分工按各自的长处划开：

- **prompt_toolkit** 负责交互与布局：`Application` 事件循环、`Layout` / `HSplit` / `FloatContainer`、`Buffer` 与补全、键绑定、alternate screen、折行与滚动、`invalidate()` 合并重绘。
- **Rich** 负责内容渲染：Markdown、代码语法高亮、Diff、Panel、进度条、表格，以及宽字符宽度计算。

实现依据读过的官方文档：

- https://python-prompt-toolkit.readthedocs.io/en/3.0.39/pages/full_screen_apps.html
- https://python-prompt-toolkit.readthedocs.io/en/3.0.39/pages/reference.html
- https://rich.readthedocs.io/en/stable/console.html

**桥接方式**：Rich 的 `Console.render_lines()` 返回 `list[list[Segment]]`，每个 `Segment` 带 `Style` 与文本。把 `Style` 翻成 prompt_toolkit 的 inline 样式字符串（`fg:#rrggbb bg:#rrggbb bold italic`），文本片段直接交给 `UIContent`。这条路径绕开"Rich 输出 ANSI 字符串再用 `ANSI()` 解析"的往返：没有转义序列进入文本，模型输出里的 ANSI 也不会被二次解释。

**宽度只算一次**：`RichControl.create_content(width, height)` 拿到窗口内容区的真实宽度，Rich 按这个宽度折行；窗口设 `wrap_lines=False`，prompt_toolkit 不再二次折行。Rich 用 `cell_len`（基于 `wcwidth`），prompt_toolkit 用同一套宽度表，中英文混排与 emoji 的列数一致。

**按块缓存**：会话记录被切成 `RenderBlock`，每块是一个 frozen dataclass。渲染结果以 `(block, width, theme, color)` 为键做 `lru_cache`；快照版本号决定内容来源的键，`RichControl` 再按 `(宽度, 键)` 只保留最近一帧。按键重绘命中全部缓存，流式增量只重渲染最后一块。

**样式主题**：braid 的 `Theme` 调色板映射到 Rich 的 `markdown.*` 样式名与 prompt_toolkit 的控件样式类。Rich 的 `Syntax` 用 `monokai`（代码块）与 `ansi_light`（Diff），两者在浅色与深色终端上都保持可读。

`prompt-toolkit>=3.0` 已由 `braid-coding-agent` 声明并锁定 3.0.53；新增 `rich>=14.0`。新界面放在 `braid_coding_agent/modes/`，`braid_tui` 保持零依赖独立库，源码、`pyproject.toml` 与 `__all__` 全部不动，从 CLI 运行路径移除导入。这样既复用了成熟工具，又守住 `tests/test_import_boundary.py` 的反向依赖约束。

## 3. 分层与 Python 文件映射

四层单向依赖，界面不进入 Agent 循环：

```mermaid
flowchart LR
    SESSION["AgentSession：回合、工具、审批、会话树"] -->|SessionEvent| MODEL["TuiModel：事件归约成 TuiSnapshot"]
    MODEL --> PLAN["tui_render：快照 → RenderBlock 计划"]
    PLAN --> RICH["tui_rich：RenderBlock → Rich 行片段"]
    RICH --> CONTROL["tui_control：RichControl 接 UIControl"]
    CONTROL --> TUI["tui：布局、按键、命令、审批浮层"]
    TUI -->|prompt / abort / set_model| SESSION
```

| 文件 | 作用 |
|---|---|
| `packages/braid-coding-agent/src/braid_coding_agent/modes/tui_model.py` | 事件归约成只读快照；新增 `revision`、`StatusView`、`diff` 条目与 `on_markdown` |
| `packages/braid-coding-agent/src/braid_coding_agent/modes/tui_render.py` | 新增 `RenderBlock` / `PromptView` / `TuiRenderState`；快照切成内容块，纯数据、零终端依赖 |
| `packages/braid-coding-agent/src/braid_coding_agent/modes/tui_rich.py` | 新增；Rich 渲染、主题映射、`Style → inline 样式`、按块缓存、状态栏单行布局 |
| `packages/braid-coding-agent/src/braid_coding_agent/modes/tui_control.py` | 新增；`RichControl(UIControl)`，按宽度渲染、缓存最近一帧，用 `scroll_hint` 把滚动位置写成光标行 |
| `packages/braid-coding-agent/src/braid_coding_agent/modes/tui_style.py` | 新增；主题调色板 → prompt_toolkit 控件样式类 |
| `packages/braid-coding-agent/src/braid_coding_agent/modes/tui.py` | 重写为 prompt_toolkit `Application` 装配器：控件树、键绑定、后台回合、审批与提问通道、命令 |
| `packages/braid-coding-agent/src/braid_coding_agent/cli.py` | TUI 构造后把 `channels.approval` / `channels.question` 接到 Tui |
| `packages/braid-coding-agent/tests/modes/test_tui_model.py` | 事件归约契约 |
| `packages/braid-coding-agent/tests/modes/test_tui_rich.py` | 缓存命中、状态栏宽度自适应、浮层高度一致、执行标识行渲染、帮助与状态表 |
| `packages/braid-coding-agent/tests/modes/test_tui_app.py` | 无头 Application 的并发回合、Ctrl+C 中断、执行标识生命周期、PageUp/PageDown 滚动与跟随末尾 |
| `packages/braid-coding-agent/tests/modes/test_tui_prompt.py` | 审批范围、提问解析、取消令牌 |
| `packages/braid-coding-agent/tests/modes/test_tui_golden.py` | 80 / 36 列 golden 帧、Markdown / Diff / 思考卡片折叠与展开 |
| `packages/braid-coding-agent/tests/modes/golden/tui_frame_80.txt`、`tui_frame_36.txt` | golden 帧常量 |
| `tests/cli/test_tui_pty_e2e.py` | 真实 pty：alternate screen、提示、补全、选择框、审批、执行标识、思考卡片、中断 |
| `fixtures/scripts/tui_transcript.json`、`tui_approval.json`、`tui_long.json`、`tui_slow_tool.json` | 会话记录、审批、长记录与慢工具的 faux 脚本 |

协议面不动：`session_event_to_wire`、`_dispatch` 顺序、收尾顺序、golden fixture 的事件形状与顺序全部保持原样。

## 4. 渲染规则

会话记录按 Claude Code 的标记组织，每条一块：

| 内容 | 渲染 |
|---|---|
| 启动横幅 | Rich `Panel`：版本与模型、工作目录、快捷键 |
| 用户消息 | `❯` 前缀，主题的 user 色 |
| 思考 | `Panel` 卡片：`✻ 思考` 标题，默认折叠显示末尾三行与 `Ctrl+T 展开全文（N 行）`；展开后显示全文，由记录区滚动查看 |
| 工具调用 | `●` + 工具名与参数摘要；运行中 `⠋`，错误用 err 色；`Ctrl+E` 展开参数与输出位置 |
| 工具结果 | `⎿` 缩进摘要；错误用 err 色 |
| 模型回答 | Markdown 渲染；流式阶段用纯文本追加，`TextEndEvent` 后换成排版结果 |
| 通知 | `·` 前缀，按 ok / warn / err 着色 |
| `/diff` | `⎿` 摘要 + `Syntax(patch, "diff")` 增删行着色 |
| `/help`、`/status` | Markdown 表格 |

状态栏固定一行：模型、上下文进度条、百分比、费用、工具数、权限模式、计划、后台任务。渲染前按显示宽度算一遍，放不下的字段直接省略，模型名过长时按宽字符边界截断，进度条在窄终端收起。

状态栏与输入框之间是执行标识行，只在回合进行中出现：

```
⠹ 执行 bash · 12s · Ctrl+C 中断
```

帧取自盲文点阵（与 Codex CLI、opencode 同一组），由 `_tick_activity` 每 100ms 推进；阶段文案按"最能解释在等什么"排序：等待权限确认、等待回答、执行中的工具、思考中、生成回答、准备工作区。耗时从回合开始累计，格式为 `47s` / `4m 07s` / `1h 02m`，超过一小时后省略秒。回合结束整行收起，不占高度。空闲时 ticker 只唤醒、不重绘；状态栏与会话记录的缓存键不变，因此每秒只有这一行重新渲染。

**记录区滚动由界面层维护位置。** prompt_toolkit 的无折行滚动算法会把 `vertical_scroll` 拉回光标所在行；`UIContent` 的默认光标在 `(0,0)`，于是每次上滚都被重置回顶部。`RichControl` 因此把 `scroll_hint` 写进 `cursor_position.y`，外层 `_scroll_top` 保存用户选定的位置，`None` 表示跟随末尾。每帧渲染前，`Tui._before_render` 用控件当前帧的行数与窗口高度算出最大滚动量，同时写进 `Window.vertical_scroll` 与 `scroll_hint`；`PageUp` / `PageDown` / `↑` / `↓` 通过 `_scroll_by` 修改 `_scroll_top`。

内容行数必须取当前帧：流式输出一帧里可能增长几十行，沿用上一帧的 `content_height` 会让视口停在旧底部。窗口高度沿用上一帧即可，布局变化远没有内容增长频繁。

审批与提问使用 `Panel` 浮层，画在状态栏与输入框之上：

- 审批：`↑↓` 选择，`Enter` 确认，`y` / `s` / `n` 直达三档，`Esc` 与 `Ctrl+C` 等同拒绝。
- 提问：`↑↓` 选择，多选时 `Tab` 勾选，`Enter` 确认；输入框里有文字时按 Enter 作为补充回答，解析规则与行式 REPL 一致（全部合法序号 → 选项，其余 → 原文，空 → 高亮项或取消）。

浮层高度取实际渲染行数（`overlay_line_count`），布局与渲染共用同一份 `RenderBlock`，不会出现截断或留白。

## 5. Agent 知识

- 界面的正确性先于美观。回合期间按键失效属于功能性缺陷，根因是主循环被 agent 等待占住。把长任务交给 `Application.create_background_task()`，事件循环才一直可读键。
- 状态归约与绘制分离后，同一份 `TuiSnapshot` 既能驱动终端控件，也能直接做 golden 断言，不需要假终端。
- 内容块是渲染与前端之间的稳定接口。换成 Web 前端时，`tui_model` 与 `tui_render` 可以原样复用，只需要重写"块 → 节点"的最后一层。
- 两套渲染库合作时，选择结构化数据（`Segment`）作为交接面比拼接 ANSI 字符串可靠：样式、宽字符、行边界都不需要再解析。
- 缓存键要覆盖真正影响输出的输入。块内容、宽度、主题、颜色四项缺一不可；状态版本号负责让"同样的块"在内容变化时失效。
- `UIControl` 返回的 `UIContent` 不只是内容容器：它的 `cursor_position` 参与滚动计算。内容控件不显示光标时，仍要让光标行落在期望的视口位置，否则滚动会被"保证光标可见"的规则抵消。
- 滚动位置要有唯一来源。窗口、内容控件、界面层各存一份会在帧之间互相覆盖；这里由 `Tui._scroll_top` 决定，其余两处每帧从它派生。
- 长文本按"一条记录 + 可展开"处理。思考按增量逐行写记录会产生成百上千条碎片，折叠卡片只需要保存整段文本，渲染时取末尾几行。
- 执行标识要同时回答"在做什么、过了多久、怎么打断"。只有转动的帧不提供信息量；我们的场景能准确分辨在等工具、在等审批还是在生成回答，用真实阶段比随机动词更有用。
- 动画由独立节拍任务驱动，并且只在活动期间重绘。把动画塞进每个事件的处理路径，会让空闲时也在烧 CPU。
- `invalidate()` 是线程安全的重绘触发，多个事件在同一帧合并；`min_redraw_interval` 与 `max_render_postpone_time` 控制节流。
- `full_screen=True` 负责 alternate screen、CSI 2026 同步块与退出恢复。运行期禁止直接 `print`，需要输出时走 `run_in_terminal()`。
- 上下文统计要遍历整棵会话树。流式增量每片都算会拖住事件循环，按 250ms 节流后按键与渲染都不受影响。

## 6. 如何验证

TUI 相关全量（真实输出）：

```bash
cd /Users/roy/Workspace/ppi && TMPDIR="$(mktemp -d /Users/roy/Workspace/ppi-tmp/tui-wide-XXXXXX)" uv run pytest -q \
  packages/braid-tui/tests packages/braid-coding-agent/tests/modes \
  tests/cli/test_tui.py tests/cli/test_tui_pty_e2e.py \
  tests/test_import_boundary.py tests/test_packaging_contract.py
# 260 passed, 1 deselected in 16.50s
```

渲染耗时（400 块会话记录、80 / 140 列、流式增量与纯缓存重绘，一次性基准脚本测得）：

```text
blocks 400
full frame 80: median 0.50ms max 0.67ms
full frame 140: median 0.49ms max 6.57ms
streaming frame: median 0.66ms max 28.83ms
repaint (all cached): median 0.489ms max 7.180ms
```

按键重绘只走缓存，耗时在半毫秒量级；流式增量的中位数也低于 1 毫秒，尖峰来自新块首次渲染。

全量 `make verify`（真实输出）：

```bash
TMPDIR="$(mktemp -d /Users/roy/Workspace/ppi-tmp/tui-verify-XXXXXX)" make verify
# ruff check / ruff format --check / pyright 全部通过
# 2489 passed, 4 skipped, 68 deselected in 307.77s (0:05:07)
```

四个跳过都来自沙箱强制用例：本机的 `sandbox-exec` 探测失败（`sandbox_apply: Operation not permitted`），与本次 TUI 改动无关。

真实端点（DeepSeek deepseek-flash，请求预算 5）：

```bash
TMPDIR="$(mktemp -d /Users/roy/Workspace/ppi-tmp/tui-live-XXXXXX)" \
  uv run --env-file .env pytest packages/braid-coding-agent/tests/modes/test_tui_live.py -m network -q -s
# [live] requests=4/5
# [live] tool_cards=[('call_00...', 'update_plan', 'done'), ('call_00...', 'read notes.txt', 'done'), ('call_00...', 'update_plan', 'done')]
# [live] 思考卡出现帧数=46
# [live] plan=PlanView(revision=2, total=2, completed=2, lines=('[x] 1. 读取 notes.txt 全部内容', '[x] 2. 汇报文件内容概括'))
# 1 passed in 4.34s
```

reasoning 模型的输出有波动：没有返回 reasoning 时"思考卡出现帧数"为空会让断言失败，复跑即可。`.env` 的 `OPENAI_API_KEY` 是占位值，未向 OpenAI 端点发请求。

## 7. 尚未覆盖与限制

- 鼠标、图片协议、子代理后台任务卡未做；`braid_tui` 仍保留为独立发布的差分渲染库，其 ZWJ 吞宽字符、跨行丢 SGR、收缩路径等库级限制本次不修，CLI 不再走到这些代码。
- `/resume`、`/compact` 维持"请在 --simple 模式下使用"的提示；`/diff` 只读当前会话的检查点差异，`--git` 形式的完整工作树差异仍在行式 REPL。
- 非主线程或 Windows 环境 resize 有约 0.5 秒轮询延迟。
- 全屏界面的退出码只区分 0 与信号对应的编码；`TerminationHandler` 在无信号环境下不安装 watcher。
