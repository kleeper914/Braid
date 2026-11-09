# 022 — TUI：把"终端重绘"做成差分问题

对应切片 **S20**（PLAN §5，P6 可选轨道，交付物**方案 A：最小差分渲染器**）。
上游参考 `pi/packages/tui`（约 19.7k 行，Tier C，PLAN §2.4 明确"不要求一致，
允许全部不同"）。本切片新增 `packages/braid-tui`，约 900 行生产代码 + 600 行测试。

## 1. 这个切片拥有什么不变量？

**渲染不变量**：每次 `render()` 结束后，终端硬件光标停在"内容最后一行"
（内容长度 ≥ 终端高度时该行显示在屏幕底行，更早的内容已进入 scrollback）。
差分渲染的所有光标移动（`\x1b[nA/B`、`\r\n` 滚动）都建立在这条不变量上，
它是"上一帧在哪"这个问题的唯一事实来源。

## 2. 如果删掉它会怎样？

逐个做过的删分支实验：

- 删掉"变更行已滚出屏幕 → 全量重绘"守卫：长会话里改一行早期内容时，渲染器
  仍发 `\x1b[nA` 上移——但 ANSI 光标移动**不会滚出屏幕**，`\x1b[7A` 最多到
  屏幕顶行就停，于是"X"写在了屏幕顶行（本该在 scrollback 里的位置），屏幕
  顶部出现幽灵行。测试 `test_change_scrolled_off_screen_forces_full_redraw`
  精确变红，恢复后回绿。
- 删掉 `_full_render` 末尾的 `_cursor_row = len(new_lines) - 1`（开发中真实
  撞上的 bug）：渲染器以为光标还在第 0 行，此后所有差分的相对移动全部错位
  ——表现为"追加的行写在了屏幕顶上"。这也解释了为什么首帧必须同时提交
  光标位置。

## 3. 最难的失败模式是什么？

**光标不变量被中间状态破坏。** 触发条件与行为：

1. **超宽行**：组件违反契约给出行宽 > 终端宽度的行，差分写入后终端自动
   折行，后续每行的行号整体偏移 1，光标不变量作废，之后所有差分都在错误
   的行上覆盖。上游在此直接写 crash log 并 `throw`；本实现选择归一化阶段
   防御性截断 + warning——渲染器崩溃会把终端留在 raw 状态且差分历史全毁，
   代价高于一行截断（PARITY P-79）。
2. **scrollback 与光标的矛盾**：`\x1b[nB` 到屏幕底就停（不滚动），`\x1b[nA`
   到屏幕顶就停（不进入 scrollback）。所以"向下超底"必须用 `\r\n` 推动真实
   滚动（`_move_to` 的 scroll 分支），"向上出顶"根本不可达——只能全量重绘。
   差分渲染器的心智模型不是"行数组 diff"，而是"**行数组 diff × 可达性检查**"。

## 4. 如何无网络验证？

62 项离线测试（`uv run pytest packages/braid-tui/tests -q`）：

| 文件 | 数量 | 覆盖 |
|---|---|---|
| `test_layout.py` | 18 | 宽字符/ZWJ emoji/ANSI 零宽、CSI/OSC/APC 识别、词法换行（CJK 逐字、拉丁整词、ANSI 跨行）、截断/补齐/列切片 |
| `test_renderer.py` | 16 | 帧快照（80x24）、幂等、单行变化、追加、收缩、resize 40x10→100x30、宽字符对齐、滚出屏幕回退、光标标记、ScrollView 滚动不全量重绘 |
| `test_components.py` | 18 | Text 缓存/padding 收缩、Loader 帧循环、Input 键位/滚动/占位符/marker、ScrollView 钳制/follow、Container |
| `tests/test_import_boundary.py` | 1（新增） | braid_tui 零 pi_* 依赖（子进程探针） |

PLAN S20 的四条契约各有专门测试：帧输出幂等（`test_second_render_of_same_state_is_empty`）、
resize 重排不丢内容（`test_resize_reflows_content`）、宽字符列对齐
（`test_frame_lines_never_exceed_width_with_wide_chars`）、滚动不触发全量重绘
（`test_scrollview_scroll_does_not_full_redraw`）。

离线示例：`uv run python examples/s20_tui.py` —— 六幕 21 条检查全部通过。

### 4.1 真实端点实测（预算 4/5：2 次成功 + 2 次未达端）

凭证来自工作区 `.env`（`uv run --env-file .env` 注入进程环境），全部通过
`examples/s20_tui.py --model ...` 走**与离线演示完全相同的渲染路径**：

| # | 命令 | 结果 |
|---|---|---|
| 1 | `--model deepseek/deepseek-chat --prompt "用两句话解释什么是差分渲染。"` | 39 帧，`usage input=12 output=39 cost=$0.000046`，最终帧两句话完整、折行正确 |
| 2 | `--model openai/gpt-4o-mini --prompt "In one sentence, ..."` | `502 Bad Gateway` → `ErrorEvent` 进流不抛异常（S03 契约现场验证），usage=0 未计费 |
| 3 | `--model deepseek/deepseek-chat --width 36`（中文 + 🎉 prompt） | 15 帧，`input=28 output=16 cost=$0.000025`，36 列窄视口下宽字符正确折行无错位 |
| 4 | 重试 OpenAI | 同样 502 |

OpenAI 的 502 用无凭证 `curl` 定位为本机代理问题（`CONNECT tunnel failed,
response 502`，请求未到达 api.openai.com；同法 DeepSeek 返回 401 = 连通）。
两次 DeepSeek 成功请求证明：真实流式 delta（含中文/emoji）经
`TextDeltaEvent → Text.set_text → Renderer.render` 的差分路径输出正确，
流式期间每帧只写变化行（与离线六幕的统计一致）。

## 5. 90 秒面试表述

> 问题：终端是"只能追加写 + 有一个光标"的流设备，怎么让它表现成一个可以
> 随时局部更新的 UI？
>
> 约束：不能全量重绘——内容进 scrollback 后就回不去，且全量重写在慢终端上
> 闪烁；ANSI 光标移动是相对的、受屏幕边界钳制；中文/emoji 占 2 列而 `len()`
> 是 1；渲染到一半的画面会被用户看见。
>
> 方案：组件树每帧输出"逻辑行数组"（宽度感知的 wrap/truncate 保证行宽 ≤ 视口）；
> 渲染器维护上一帧，逐行 diff 出 `[first_changed, last_changed]`，用清行
> （`\x1b[2K`）+ 相对光标移动只重写变更区间，全程包在 CSI 2026 同步输出里；
> 维护一条"光标停在内容尾行"的不变量，变更行在屏幕可达范围外就退化为全量
> 重绘；宽度测量剥离 ANSI 后按东亚宽度计算，ZWJ emoji 序列折叠为 2 列。
>
> 代价：多维护一份帧缓冲和光标状态，diff 是 O(行数)；但换来零闪烁、增量
> 字节数小一个数量级、且整个渲染器不依赖任何第三方库（纯标准库 900 行）。

## 6. 与 Pi 的差异

全部为有意差异（上游 Tier C，PLAN 允许全部不同），PARITY 记录在 P-78 至
P-82：

- **不做**：alt-screen、鼠标、图片协议、主题系统、overlay 合成、IME 焦点链、
  完整布局引擎（`layout.ts` 的盒模型）、3D 彩蛋——PLAN S20 非目标。
- **grapheme 分段**：Python 没有 `Intl.Segmenter`。宽度按 codepoint 计算
  （组合附标/格式字符 0 列、ZWJ 序列折叠 2 列），不追上游的 RGI emoji 正则
  与 spacing-mark 例外表（PARITY P-78）。
- **Loader 不自驱动**：上游用 `setInterval` 转帧；Python 版暴露 `advance()`
  由调用方（事件循环/测试）驱动，渲染库不拥有定时器（PARITY P-80）。
- **超宽行截断而非崩溃**：上游写 crash log 后抛异常；本实现截断 + warning
  （见第 3 节，PARITY P-79）。
- **换行处全量 SGR 重置**：上游只关下划线以保留背景色连续；本实现行尾
  `\x1b[0m` + 行首重开全部活跃码，行为更保守（PARITY P-78）。
- **渲染节流不内置**：上游 TUI 类带 16ms 合帧与输入泵；本切片渲染器是
  纯函数式的"帧进字节出"，节流/输入循环属交互层（S16 REPL 已有行式版本）。
- **文件映射**：上游 `utils.ts` 的宽度函数 → `layout.py`；`tui.ts` +
  `tui-main-screen.ts` 的 `doRender` → `renderer.py`；组件目录最小化为 5 个。
