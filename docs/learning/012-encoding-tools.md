# 012 — 编码工具集：让模型的手指能落在真实文件上（S10）

> 对应 PLAN.md：**S10 编码工具集**
> 上游基线：Pi 1.4.0（见 [source-baseline.md](./source-baseline.md)）
> 本次范围：`braid_coding_agent/tools/` 全部 16 个模块、`examples/s10_tools.py`、
> `packages/braid-coding-agent/tests/tools/` 12 份测试、PARITY P-38 至 P-42

---

## 0. 这次改动换来了什么

S09 之前，Agent 能"说话"，但改不动任何东西：工具是测试里的假函数。S10 之后，
七个真实工具接进 `AgentContext.tools`，模型可以读文件、改文件、跑命令、找文件。

| 能力 | 之前 | 现在 |
|---|---|---|
| 读文件 | 无 | `read`：offset/limit、2000 行 / 50KB 截断、`offset=<next>` 继续提示 |
| 写文件 | 无 | `write`：自动建父目录、整篇覆盖、返回给定路径 |
| 改文件 | 无 | `edit`：多段精确替换（对同一份原文匹配）、保留 CRLF/BOM、diff + unified patch |
| 跑命令 | 无 | `bash`：合并 stdout/stderr、流式 update、超时/取消杀进程组、尾部截断 + 完整输出落盘 |
| 找文件 | 无 | `grep`（正则/字面量/上下文/glob）、`find`（glob）、`ls`（排序 + 目录后缀） |
| 忽略规则 | 无 | `.gitignore` 语义（`pathspec`）+ 固定剪枝 `.git` / `node_modules` |
| 并发安全 | 无 | 同一路径的 `write`/`edit` 串行（`realpath` 作锁键） |

一条设计判断贯穿全部七个工具：**工具输出是"模型界面"**。模型看不见磁盘，只看见
`read` 返回的那段文本。所以每一处截断都必须附带"怎么继续"（`offset=2001` / `Use limit=200` /
`Full output: /tmp/braid-bash-xxx.log`），每一条错误都必须带路径与原因，每一个成功率都要
说清"改了几段"。

## 1. 上游（Pi 1.4.0）怎么实现

### 1.1 一个工具的四段结构

`core/tools/index.ts` 把七个工厂（`create*ToolDefinition(cwd, options)`）汇成
`createAllTools` / `createCodingTools` / `createReadOnlyTools` 三组。
每个 `ToolDefinition` 有固定的四段，执行顺序也固定：

```mermaid
flowchart LR
    D["声明<br>name / description / parameters(JSON Schema)"] --> P["prepareArguments<br>旧参数形态 → 当前 schema"]
    P --> V["validateToolArguments<br>失败 = is_error 结果，工具不执行"]
    V --> H["before_tool_call<br>可阻断"]
    H --> E["execute(toolCallId, args, signal, onUpdate, ctx)"]
    E --> R["AgentToolResult<br>content(给模型) / details(给 UI) / structuredContent(给程序)"]
    R --> A["after_tool_call<br>字段级覆盖"]
```

四段里只有 `execute` 是每个工具自己写的；前两段与后一段由 Agent 循环统一驱动（S06/S07）。
这个分工决定了工具的写法：**工具不负责校验、不负责发事件、不负责改转录**，它只负责
"把参数变成结果，失败就抛异常或返回 `isError`"。

每个工具还带 `promptSnippet` / `promptGuidelines`（例如 `read` 的
"Use read to examine files instead of cat or sed"）。那是 S11 系统提示词的素材，
不属于工具执行，本切片不移植。

### 1.2 `read`：截断必须可继续（`read.ts:102-217`）

```
access() → 是图片？→ 解码 + 缩放 → ImageContent + 说明文本
         → 否则按 UTF-8 解码 → 按 offset/limit 切片 → truncateHead
           ├─ 首行超字节上限 → "[Line 1 is 200KB, exceeds 50KB limit. Use bash: sed -n '1p' …]"
           ├─ 被行数截断     → "[Showing lines 1-2000 of 5000. Use offset=2001 to continue.]"
           ├─ 被字节截断     → "[Showing lines 1-1830 of 5000 (50.0KB limit). Use offset=1831 …]"
           └─ 用户 limit 提前停 → "[3200 more lines in file. Use offset=801 to continue.]"
```

四种提示对应四种"下一步动作"，模型不需要猜。上游对图片走 `processImage`（缩放 +
转 base64），ppi 只返回占位文本（P-41）。

### 1.3 `edit`：同一份原文上匹配，倒序替换（`edit-diff.ts:300-362`）

```mermaid
flowchart TD
    A["读文件 → 剥 BOM → 记下换行风格 → 全部转 LF"] --> B["每段 oldText 也转 LF"]
    B --> C["逐段在**同一份原文**上找位置<br>找不到 → Could not find edits[i]<br>出现多次 → Found N occurrences"]
    C --> D["按位置排序 → 相邻两段是否重叠<br>重叠 → merge them into one edit"]
    D --> E["**倒序**替换：后面的改动不影响前面的下标"]
    E --> F["新内容 == 原文 → No changes made"]
    F --> G["按原换行风格还原 + 补回 BOM → 写盘"]
    G --> H["details: 展示 diff（带行号）+ unified patch"]
```

三个细节值得记住：

- **匹配在原文上做，替换倒序做**。边改边匹配会让第二段的偏移量建立在已被改写的文本上；
  两段相邻且后段在前段之后时结果错位，重叠时重叠部分被改两次。
- **精确匹配失败后会退到模糊匹配**（`fuzzyFindText`，`edit-diff.ts:207`）：两边做 NFKC、
  去行尾空白、弯引号换 ASCII、长短破折号换 `-`，命中后按行把改动叠回原文
  （`applyReplacementsPreservingUnchangedLines`）。ppi 不做这一步，理由见 §2.3。
- **diff 是两套**：给人看的展示型（`+2 line` / `-2 line` / ` 3 context`，变化之间折叠成
  `...`）与给工具链的 unified patch（`--- / +++ / @@`）。

S29 之后，ppi 侧的 `edit` 在「读文件」这一步加了严格解码、NUL 保护与 `encoding`
参数，写回改用同一编码的字节写。上游形状不变，完整链路见
`docs/learning/034-edit-non-utf8-safety.md`。

### 1.4 `bash`：输出累积器是真正的核心（`bash.ts:243-415`、`output-accumulator.ts`）

命令输出有两个矛盾的要求：**只有尾部重要**（错误、统计、结果都在结尾），但**完整输出不能丢**
（模型可能还要 grep 它）。上游的解法是 `OutputAccumulator`：

```mermaid
flowchart LR
    C["stdout / stderr 字节块"] --> D["增量 UTF-8 解码器<br>（跨块半个字符留在缓冲里）"]
    D --> T["尾部文本<br>超过 4×50KB 就裁到 2×50KB<br>并丢掉被切断的半行"]
    D --> S["统计：总行数、总字节、当前行字节"]
    C --> W{"总量超过上限？"}
    W -->|"否"| M["留在内存 rawChunks"]
    W -->|"是"| F["临时文件<br>（先补写已缓冲的块）"]
    T --> N["snapshot()：truncateTail + 真实总数"]
    F --> N
    F --> P["readFullOutput(1MB)<br>头一半 + 尾一半 + 省略标记"]
```

执行侧还有三件事（`createLocalShellOperations`，`bash.ts:97-166`）：

- `spawn(shell, …, {detached: true})` 让命令成为新进程组组长；超时或取消时
  `killProcessTree(pid)` 杀整组。只杀 shell 的话，`bash -c 'sleep 100 &'` 的后台进程会
  继续持有管道，读端等不到 EOF。
- 被信号杀死时没有退出码，按 shell 惯例补成 `128 + 信号编号`。
- 非 0 退出码**仍是错误结果**，但内容保留完整输出，末尾追加 `Command exited with code N`。

### 1.5 `grep` / `find`：外包给 `rg` 与 `fd`

上游不自己遍历文件：`ensureTool("rg")` / `ensureTool("fd")` 找到（必要时下载）二进制，
用 `--json` 读匹配事件、用 `--glob` + `--max-results` 控制范围，忽略规则由它们读
`.gitignore` 实现。`grep` 到达 `limit` 时直接 `child.kill()`，已经拿到的匹配照样输出。

这条路径在 TS 里成立，是因为 npm 生态可以分发二进制；Python 侧照搬会要求用户先装
`ripgrep`/`fd`，测试也就无法离线跑。

### 1.6 文件修改队列：锁键是 `realpath`（`file-mutation-queue.ts`）

`withFileMutationQueue(path, fn)`：按 `realpath(path)` 分片，同一路径串行、不同路径并行，
没人用时删除分片。`realpath` 是关键——`a/../b`、`./b`、指向 `b` 的符号链接必须命中同一把锁，
否则换一种写法就绕过了互斥。

### 1.7 `Operations`：七个部分视图

每个工具各自声明一个 `*Operations` 接口（`ReadOperations` 只有 `readFile` + `access`，
`WriteOperations` 只有 `writeFile` + `mkdir`，……），默认实现指向 `fs/promises`。
这层抽象让"把工具接到 SSH/容器"只需要替换一个对象。

## 2. 这次做了什么

### 2.1 文件映射

| 上游 | Python | 说明 |
|---|---|---|
| `truncate.ts`（314 行） | `tools/truncate.py` | 两条上限、`formatSize`、`truncateLine`；纯函数 |
| `path-utils.ts` + `utils/paths.ts` | `tools/path_utils.py` | Unicode 空格、`@` 前缀、`~` 展开、相对路径 |
| `file-mutation-queue.ts` | `tools/mutation_queue.py` | `asyncio.Lock` + 使用计数；键为 `realpath` |
| `read.ts` | `tools/read.py` | offset/limit、四种继续提示、图片占位 |
| `write.ts` | `tools/write.py` | 建父目录、整篇覆盖 |
| `edit.ts` | `tools/edit.py` | 参数修补（JSON 字符串/单对象/旧字段） |
| `edit-diff.ts`（556 行） | `tools/edit_diff.py` | 精确匹配、倒序替换、展示 diff、unified patch |
| `bash.ts`（442 行） | `tools/bash.py` | 输入校验、流式 update、三条失败路径 |
| `output-accumulator.ts` | `tools/output_accumulator.py` | 尾部保留 + 完整输出文件（目录由 `tools/output_store.py` 决定，见 [028](./028-tool-output-retention.md)） |
| `grep.ts` / `find.ts` / `ls.ts` | `tools/grep.py` / `find.py` / `ls.py` | 自己遍历，`pathspec` 解释 `.gitignore` |
| （7 个 `*Operations`） | `tools/operations.py` | 一个 `FileOperations` + 一个 `ShellOperations`（P-42） |
| `tools/index.ts` | `tools/__init__.py` | `create_encoding_tools` + `tool_declarations` |

额外两个模块不在上游文件清单里，但上游的对应逻辑散落在各工具内部：
`tools/ignore.py`（遍历 + 忽略规则，上游在 `rg`/`fd` 进程里）与 `tools/args.py`
（schema 校验后的类型收窄）。

新增依赖只有一个：`pathspec>=0.12`（写进 `packages/braid-coding-agent/pyproject.toml`）。
必要性：`.gitignore` 的匹配语义包含 `**`、否定模式、目录尾斜杠三种规则，手写翻译
迟早出错；`pathspec` 是它的成熟实现，纯 Python、无传递依赖，只被 `tools/ignore.py` 使用。
其余全部来自标准库（`difflib` 做 diff、`re` 做匹配、`asyncio` 做子进程与并发）。

### 2.2 关键实现选择

1. **`OutputAccumulator` 统计与快照分离**。`total_lines` / `total_bytes` 在 append 时增量维护，
   `snapshot()` 只负责把"尾部文本"截成展示片段。若反过来（每次数一遍快照），
   `[Showing lines 1998-2000 of 2000]` 里的 `2000` 会变成"快照里的行数"，模型据此算出的
   `offset` 就是错的。
2. **`_Reporter` 用"轮询 + 脏标记"，不用 `Task.cancel()`**。命令每秒可能产出几千块，
   逐块推会把事件流塞满；固定 100ms 推一次则与产量无关。停止时让循环自己看到标志退出，
   避免取消穿透 `on_update` 里的 `await`（S07 的"取消被 gather 吞掉"是同一类坑）。
3. **子进程等待用 50ms 轮询**。`Process.wait()` 等的是一个 `Future`，
   `asyncio.wait_for` 超时会把它取消掉，之后再 await 就永远拿不到结果。轮询没有任何
   取消语义陷阱，20 次/秒的空转成本可以忽略。
4. **`edit` 的取消检查放在队列内部**。在队列外检查完再排队，等锁期间可能被取消，
   于是"检查通过"变成一句过期的话；放进临界区与写入同一段代码，才真的成立。
5. **`bash` 先 `close()` 再 `read_full_output()`**。临时文件是缓冲写，不 close 就读只能
   读到写进内核的那部分——这个 bug 只在输出超过 50KB 时才显形。
6. **`matches_glob` 按目录段递归**。`fnmatch` 的 `*` 会跨过 `/`，于是 `src/*.ts` 错误命中
   `src/deep/a.ts`。拆段之后 `**` 是唯一能跨层的段，并且可以匹配零层
   （`src/**/*.ts` 命中 `src/a.ts`）。

### 2.3 与上游的行为差异（详见 PARITY.md）

- **P-38 只做精确匹配**。上游的模糊匹配会写入模型没有逐字给出的内容，而
  `details.diff` 是给人确认"要改什么"的——两者不一致时确认就失去意义。代价是模型写错
  空白时多一次失败往返；实测 DeepSeek 读完文件后一次通过。
- **P-39 `details` 用 snake_case**。`details` 不进 wire，只给 UI/程序化调用方；Python 侧
  统一一种命名比逐字段翻译更不容易写错。
- **P-40 `grep`/`find` 自己遍历**。依赖 `rg`/`fd` 二进制的工具在干净环境里不可用，也无法
  离线测试；`.gitignore` 交给 `pathspec`（成熟实现），不手写解析。代价是大仓库明显更慢，
  glob 语义"接近但不逐字相同"。
- **P-41 `read` 图片只给占位文本**。PLAN S10 非目标写明"不做图片缩放"。
- **P-42 Operations 合成两个协议**。七个部分视图是同一个对象的七份切片，接远端实现要填
  七遍重复方法；一个 `FileOperations`（8 个方法）+ 一个 `ShellOperations` 覆盖同一组能力。
  代价：单个工具无法只替换"读文件"这一个动作。

## 3. 提炼出的 Agent 知识

1. **工具的输出是模型唯一的感官**。模型看不见磁盘，它只看见 `read` 返回的那段文本。
   所以"截断了"必须变成一句话（`Use offset=2001`），"命令失败了"必须带退出码与输出尾部，
   "改了几段"必须写清楚。把截断做成静默的字符串切割，模型就会在缺失的上下文里自信地
   编造下半段。
2. **可继续性 > 完整性**。2000 行 / 50KB 的硬上限让输出**可预测**：模型知道每次
   最多拿到多少，就能自己规划"分几次读完"。真正的完整性由 `full_output_path`（bash）
   与 `offset`（read）承担。
3. **失败要变成"可行动的文本"**。`Could not find the exact text in a.txt. The old text must
   match exactly including all whitespace and newlines.` 这句话同时告诉模型三件事：
   哪个文件、哪一类失败、下一步该怎么做（重新读、逐字抄）。只说 `EditError` 的错误信息
   会让模型重试同样的参数。
4. **副作用的并发控制只需要一把按路径的锁**。读—改—写不是原子的，两个 `edit` 同时落在
   一个文件上，后写的会覆盖前一个。锁键必须是 `realpath`，否则 `a/../b` 就绕过了互斥；
   锁只在有人用时存在，否则长会话会把锁表留成泄漏。
5. **"外包给专用命令"与"自己实现"是两种权衡**。`rg`/`fd` 更快、更懂 `.gitignore`，
   但它们把"工具能否运行"绑在外部二进制上；自带实现更慢，却让安装、测试、远端执行都
   只依赖 Python。选哪一边取决于这个 Harness 要部署到哪里；代码行数不参与决策。

## 4. 如何验证

### 4.1 离线测试（102 个用例）

```bash
uv run pytest packages/braid-coding-agent/tests/tools -q
```

结果：`102 passed, 1 deselected in 6.57s`（deselect 的是 network 标记的实测）。
分工与关键断言：

| 文件 | 用例 | 固定什么 |
|---|---:|---|
| `test_truncate.py` | 12 | 两条上限、UTF-8 字节（中文/emoji）、不返回半行、尾部半行例外 |
| `test_read.py` | 11 | 四种继续提示、首行超限的 `sed` 回退、图片占位、二进制替换字符、错误带绝对路径 |
| `test_write.py` | 6 | 建父目录、整篇覆盖、字节保真、只读文件失败 |
| `test_edit.py` | 33 | 多段对同一原文、重叠/重复/未命中/无变化、CRLF、BOM、diff/patch、参数修补、非 UTF-8 与编码边界（S29） |
| `test_bash.py` | 14 | 合并输出、非 0 退出、超时、取消杀进程组、尾部截断 + 完整输出文件、流式 update |
| `test_grep.py` | 14 | `path:line:` 形状、上下文 `-` 分隔、`ignoreCase`/`literal`/`glob`、`.gitignore`（含否定与嵌套）、二进制跳过 |
| `test_find.py` | 6 | 文件名 vs 路径 glob、`**` 跨层、忽略规则、上限 |
| `test_ls.py` | 6 | 排序、目录后缀、点文件、空目录、错误 |
| `test_mutation_queue.py` | 5 | 同路径串行、不同路径并行（barrier 证明）、异常释放、锁表不增长 |
| `test_operations.py` | 5 | 换内存文件系统后六个工具照样工作（证明没有绕过协议），含 GBK 字节穿过协议 |
| `test_tools_in_loop.py` | 6 | Faux Provider 驱动：read→edit→bash 的转录、非法参数变 `is_error`、声明与可执行工具一致 |

全量回归：

```bash
make verify
```

结果：`ruff check` / `ruff format --check` 通过、`pyright(strict)` **0 errors**、
`pytest` **521 passed, 9 deselected**。

### 4.2 离线演示

```bash
uv run python examples/s10_tools.py
```

六段输出对应六个行为：write 建 `notes/2026/plan.md`（`details.bytes=23`）、
read 在 2000 行处给出 `[Showing lines 1-2000 of 2601. Use offset=2001 to continue.]`、
edit 两段替换打出行号 diff、bash `exit 4` 得到 `is_error=True` 且输出完整、
`seq 1 100` 截断到 20 行并把 100 行完整输出写进 `/var/folders/…/braid-bash-*.log`、
`grep` 对 gitignore 掉的内容返回 `No matches found`。

### 4.3 真实端点实测（4 次请求，DeepSeek）

```bash
uv run --env-file .env pytest \
    packages/braid-coding-agent/tests/tools/test_tools_live.py -m network -q -s
```

结果：`1 passed in 3.41s`。**请求预算 5 次，实际用掉 4 次**（第 6 次会被
`counting_stream` 直接拒绝，宁可测试失败也不继续花钱）：

| 请求 | 模型动作 | prompt_tokens | output_tokens |
|---|---|---:|---:|
| 1 | `read("notes.txt")` | 1571 | 37 |
| 2 | `edit(oldText="修 TODO 标记" → "修 DONE 标记")` | 1638 | 78 |
| 3 | `bash("cat notes.txt")` | 1739 | 38 |
| 4 | 文本汇报 | 1808 | 20 |

三件事只有真机才能证明：

1. **工具声明真的到了服务端**：`SystemMessage.tools_added` → `convert_tools` → 请求体
   `tools` 数组，模型按 `edit` 的嵌套 `edits[].oldText` 形状作答；
2. **模型写的参数通过 schema 校验并精确命中文件**：`oldText` 逐字匹配成功，
   文件从 `# 待办\n- 修 TODO 标记\n- 保持缩进\n` 变成 `# 待办\n- 修 DONE 标记\n- 保持缩进\n`，
   缩进与其它行一个字节没动；
3. **`bash` 读到的是改后的内容**：第三个 `toolResult` 里是 `修 DONE 标记`，
   这段文本由 `cat` 从磁盘读出，说明前一步真的落盘了。

`prompt_tokens` 逐次增长（1571 → 1638 → 1739 → 1808）是"工具结果作为消息进入下一回合"
的直接证据：每次请求都带着前面所有工具结果。

## 5. 尚未覆盖

- **图片输入**：`read` 只返回占位文本；图片解码、缩放、`ImageContent` 下发属可选轨道。
- **PowerShell**：PLAN S10 明确不做；`ShellOperations` 已经能承载（换一个 shell 路径）。
- **远端 Operations**：协议已留好（`FileOperations` / `ShellOperations`），但没有 SSH/容器
  实现，也没有"远端列目录"的测试。
- **`grep` 的性能**：纯 Python 遍历 + 逐行 `re.search`；百万行仓库会明显慢于 `rg`。
  真要优化，第一步是"按扩展名/大小预筛 + 并发读文件"。
- **工具分组**：上游的 `createCodingTools`（read/bash/edit/write）与 `createReadOnlyTools`
  （read/grep/find/ls）对应权限模式，属 S18（扩展与信任）的话题，这里只提供
  `create_encoding_tools` 一个入口。
- **`promptSnippet` / `promptGuidelines`**：每个工具都带这两项，用来拼系统提示词。
  S11 落地时随 `build_system_prompt_sections` 一起引入，现在加进来没有调用方。
- **`bash` 的 `PI_*` 环境变量**：上游把会话 id、模型、思考级别注入环境供命令读取，
  需要 `AgentSession`（S12）才能填值。
