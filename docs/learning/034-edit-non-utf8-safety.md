# 034 — edit 不再破坏非 UTF-8 文件：读写共用同一份编码

对应切片 **S29**。上游基线 commit `911fbab32f2b4f98214c9043e788ad8aeb81c96e`
（2026-11-06 核对，见 `docs/learning/source-baseline.md`），本地快照在 `./pi/packages/`。

缺陷写在 `plan/2026-10-30-existing-defects.md` 的 S29 节：`edit` 读文件用
`errors="replace"`，写回用 UTF-8，GBK 文件里的非法字节被换成 `U+FFFD` 后整篇写回，
工具还报告成功。S29 把这条链路改成严格解码、显式编码参数、二进制保护，以及按同一编码写回。

---

## 1. 原项目与成熟工具怎样处理非 UTF-8 文件

### 1.1 Pi：读写两端各自假设 UTF-8

| 上游文件 | 符号 | 行为 |
|---|---|---|
| `pi/packages/coding-agent/src/core/tools/edit.ts:92-96` | `defaultEditOperations` | `readFile` 返回 `Buffer`；`writeFile(path, content, "utf-8")` 固定 UTF-8 写回 |
| `pi/packages/coding-agent/src/core/tools/edit.ts:186-198` | `execute` 中的读—改—写 | `buffer.toString("utf-8")` → `splitBom` → `normalizeToLF` → `applyEditsToNormalizedContent` → `restoreLineEndings` → `writeFile` |
| `pi/packages/coding-agent/src/core/tools/edit.ts:21-41` | `editSchema` | 只有 `path` 与 `edits`，没有编码参数 |
| `pi/packages/coding-agent/src/core/tools/read.ts:155-156` | `buffer.toString("utf-8")` | 同样宽松解码，只影响返回给模型的文本 |
| `pi/packages/coding-agent/src/core/tools/grep.ts` | 交给 `rg --json` | `rg` 遇到 NUL 字节跳过整个文件 |

Node 的 `Buffer.toString("utf-8")` 把无法解码的字节换成 `U+FFFD`，与 Python 的
`errors="replace"` 同形。上游 `edit` 与修复前的 ppi 是同一个缺陷：`read` 宽松解码
只让模型看到乱码，`edit` 宽松解码会把乱码写进磁盘。

```mermaid
flowchart TD
    A["readFile → Buffer"] --> B["buffer.toString('utf-8')<br/>非法字节换成 U+FFFD"]
    B --> C["剥 BOM / 转 LF / 精确替换 / 还原换行"]
    C --> D["writeFile(path, content, 'utf-8')<br/>U+FFFD 编码成 EF BF BD 落盘"]
    D --> E["details: diff + patch<br/>工具报告成功"]
```

两处字节丢失发生在 B 与 D：B 把原始字节换成替换字符，D 把替换字符编码成三字节序列写回。
中间每一步都只看字符串，拿不到原始字节。

### 1.2 三份开源实现的对照

| 工具 | 非 UTF-8 文件 | 二进制判定 | 失败时的动作 |
|---|---|---|---|
| Aider | `--encoding` 默认 `utf-8`；`InputOutput.read_text()` 与 `write_text()` 都用 `open(..., encoding=self.encoding)` | 图片文件走 `read_image`，不按文本读 | `UnicodeError` 时输出 `tool_error(f"{filename}: {e}")` 与 `Use --encoding to set the unicode encoding.`，随后返回 `None` |
| `isbinaryfile`（Cline / Roo Code 的读文件链路使用） | `encoding` 提示支持 `gbk`、`shift-jis`、`latin1`、`utf-16`、`big5` 等 | 读前几千字节查 NUL 字节，再按非 ASCII「怪字符」数量判定 | 判为二进制就不把内容交给模型 |
| 本仓库 `tools/grep.py`（S10） | 不涉及写回 | `_BINARY_SNIFF_BYTES = 8192`，前 8KB 查 NUL | 跳过该文件，避免编译产物被当成几千行匹配 |

Aider 的 `--encoding` 由 PR #58 引入，默认值 `utf-8`，读写共用同一个 `self.encoding`。
`io.py` 的 `read_text` 在 `UnicodeError` 时给出「改用 `--encoding`」的下一步，
随后返回 `None`，文件不会被打开写。`isbinaryfile` 的编码提示表说明「非 UTF-8」
在这些工具里是显式输入，靠调用方给出。

来源（2026-11-08 读取）：

- Aider `aider/io.py` 固定 commit
  <https://github.com/Aider-AI/aider/blob/61165164d8014c76eadefdab81aa281225564be4/aider/io.py>
- Aider PR #58 <https://github.com/Aider-AI/aider/pull/58>
- `isbinaryfile` README <https://github.com/gjtorikian/isBinaryFile>
- 本仓库 `packages/braid-coding-agent/src/braid_coding_agent/tools/grep.py:49-50`

### 1.3 三条共同点

1. 编码是参数，读写必须同源。Aider 把同一个 `self.encoding` 交给 `open` 的读与写；
   `isbinaryfile` 把编码提示交给二进制判定。
2. 失败要给出下一步。Aider 的错误文本直接告诉用户改哪个参数；`isbinaryfile` 命中 NUL
   后跳过内容，不塞乱码给模型。
3. 二进制按 NUL 判定，宁可拒绝也不改写。Git 与 `rg` 用同一条规则，前几千字节足够判定。

S29 的形状由这三条决定：默认 `utf-8` 且严格解码、`encoding` 进 schema 与 `details`、
错误文本带字节偏移与编码建议、含 NUL 的文件直接拒绝、写回用读时同一个编码。

---

## 2. 本次做了什么

### 2.1 缺陷形状

修复前用一份 GBK 文件复现（`.scratch/s29/repro.py`，20 字节）：

```text
原始字节: ... 0d 0a b1 b8 d7 a2 a3 ba d6 d0 ce c4 c4 da c8 dd
写回字节: ... 0d 0a ef bf bd ef bf bd d7 a2 ef bf bd ...
工具结果: Successfully replaced 1 block(s) in gbk.txt.
```

原本要改的 `A1 → A2` 确实生效，整行中文同时被换成一串 `U+FFFD`。工具报告成功，
模型与用户都拿不到任何信号。

`read` 宽松解码只影响展示，`edit` 宽松解码等于持久破坏。同一行代码在两类工具里的
风险等级不同，S29 只改 `edit`。

### 2.2 文件映射

| 文件 | 改动 |
|---|---|
| `packages/braid-coding-agent/src/braid_coding_agent/tools/edit.py` | `DEFAULT_EDIT_ENCODING`；`encoding` 进 schema 与工具描述；`decode_edit_source()` / `encode_edit_content()`；`execute` 改用严格解码与 `write_bytes`；`details.encoding` |
| `packages/braid-coding-agent/src/braid_coding_agent/tools/operations.py` | `FileOperations` 增加 `write_bytes`；`LocalFileOperations` 实现 `_write_bytes`（二进制覆盖写） |
| `packages/braid-coding-agent/tests/tools/test_edit.py` | 新增 15 条：UTF-8 往返、BOM/CRLF、GBK、Shift-JIS、Latin-1、非法字节、NUL、未知编码、空编码、替换文本无法编码、schema、纯函数 |
| `packages/braid-coding-agent/tests/tools/test_operations.py` | `MemoryFileOperations` 补 `write_bytes`；新增一条「GBK 字节穿过协议仍按 GBK 写回」 |
| `tests/cli/test_edit_utf8_live.py` | 真实端点实测，两条用例，整份 4 次请求，硬上限 5 次 |
| `PARITY.md` | 新增 P-126 至 P-129 |
| `plan/2026-10-30-existing-defects.md` | S29 修复记录与状态 |
| `README.md`、`docs/learning/012-encoding-tools.md`、本文档索引 | 能力表、测试数量与索引 |

### 2.3 读—改—写链路

```mermaid
flowchart TD
    A["read_bytes → raw bytes"] --> B{"含 NUL 字节？"}
    B -->|是| X["EditError：二进制，拒绝编辑"]
    B -->|否| C["raw.decode(encoding) 严格解码"]
    C -->|UnicodeDecodeError| Y["EditError：路径 + 坏字节 + 偏移 + 编码建议"]
    C -->|LookupError| Z["EditError：未知编码名"]
    C --> D["split_bom / detect_line_ending / normalize_to_lf"]
    D --> E["apply_edits：同一份原文上匹配、倒序替换"]
    E --> F["补回 BOM + 还原换行"]
    F --> G["final_content.encode(encoding)"]
    G -->|UnicodeEncodeError| W["EditError：替换文本无法编码"]
    G --> H["write_bytes(path, final_bytes)"]
    H --> I["details: diff / patch / first_changed_line / encoding"]
    X --> J["不接触写句柄，磁盘字节不变"]
    Y --> J
    Z --> J
    W --> J
```

所有失败分支都汇到同一个出口：`EditError` 由 Agent 循环转成 `is_error=True` 的工具结果
（`packages/braid-agent/src/braid_agent/loop.py:836-844`），模型能读到原因，文件一次都没有被打开写。

### 2.4 四类失败

| 触发条件 | 消息里的关键信息 | 固定它的测试 |
|---|---|---|
| 文件含 NUL 字节 | `NUL bytes`、`appears to be binary` | `test_nul_byte_file_is_rejected_as_binary` |
| 按指定编码解码失败 | 路径、`not valid utf-8`、坏字节 `0xNN`、`offset N`、`left unchanged`、`encoding="gbk"` | `test_gbk_file_is_rejected_by_default_and_bytes_are_unchanged`、`test_invalid_utf8_byte_reports_its_offset_and_leaves_file_untouched` |
| 编码名不存在或为空 | `Unknown encoding`、可用编码示例 | `test_unknown_encoding_is_reported_without_writing`、`test_empty_encoding_is_rejected_instead_of_falling_back` |
| 替换文本无法用该编码表示 | `cannot be encoded as gbk`、不可编码字符与位置 | `test_replacement_that_cannot_be_encoded_leaves_file_untouched` |

### 2.5 协议改动与字节保真

`FileOperations` 增加 `write_bytes(path, data)`，与既有的 `read_bytes` 对称。`edit` 自己完成
编码，`LocalFileOperations._write_bytes` 用 `open(path, "wb")` 按字节覆盖；`write_text` 仍留给
`write` 工具的整篇 UTF-8 覆盖，语义不变。内存实现 `MemoryFileOperations` 同步补上
`write_bytes`，`test_edit_preserves_non_utf8_bytes_through_the_protocol` 证明工具没有绕过协议。

编码放在打开写句柄之前有个具体原因：`open(path, "w", encoding="gbk")` 会先截断文件，
再在 `handle.write()` 里遇到 `UnicodeEncodeError`。那样一次失败的编辑会留下一个空文件。
现在 `final_content.encode(encoding)` 先跑完，失败时文件句柄还没有被打开。

BOM 与换行策略保持原样：`split_bom` 剥掉 U+FEFF，`detect_line_ending` / `restore_line_endings`
还原 CRLF。严格解码配合同编码编码，让未触及的字节逐一回到原值。UTF-8、GBK、Shift-JIS、
Latin-1 与 CRLF / BOM 组合都有字节级断言。

---

## 3. 提炼出的 Agent 知识

### 3.1 工具输出的去向决定解码策略

读工具的输出进模型上下文，替换字符只让模型看到乱码，下一轮还能重新读。写工具的输出进
磁盘，替换字符会覆盖用户数据。宽松解码在两个位置的风险不同，不能因为 `read` 这么写就
让 `edit` 照抄。判断一个工具能不能用有损变换，先看它的输出落在哪儿。

### 3.2 编码是模型可见的契约

`encoding` 同时出现在 schema、工具描述、`details` 与错误文本里。模型要能在一次调用里给出
正确参数，也要能在失败后从错误文本里拿到 `encoding="gbk"` 这样的下一步。只把编码做成
Python 函数参数，模型看不见，等于没有。实测第二条用例里 DeepSeek 按提示传了
`encoding="gbk"`。

### 3.3 副作用之前先完成全部可能失败的变换

一次编辑至少有四次可能失败：权限检查、严格解码、精确匹配、写回编码。把它们全部排在写句柄
之前，失败与「文件没变」才是同一件事。Agent 工具的错误结果要能安全重试，这条是前提；
否则模型每重试一次就多破坏一次文件。

### 3.4 严格解码不等于编码识别

`"状态".encode("gbk")` 恰好是合法 UTF-8 字节序列，严格解码会得到两个乱码字符，但
`decode` 加 `encode` 往返字节无损，`oldText` 匹配不上时报 `Could not find the exact text`，
文件同样不变。这条边界由 `test_gbk_bytes_that_happen_to_be_valid_utf8_are_not_corrupted`
固定。要正确编辑这类文件仍然得显式给 `encoding`；自动猜编码需要统计判定，本切片没有引入。

### 3.5 NUL 判定的代价

`grep.py` 只读前 8KB，遍历时性能要紧；`edit` 已经把整篇读进内存而且要写回，所以扫描全篇。
代价是 UTF-16 文本含大量 NUL，也被拒绝，即使显式写 `encoding="utf-16"`。UTF-16 需要先
转成 UTF-8 才能编辑，这是当前实现的已知限制。

---

## 4. 如何验证

### 4.1 离线测试

```bash
uv run pytest -q packages/braid-coding-agent/tests/tools/test_edit.py \
  packages/braid-coding-agent/tests/tools/test_operations.py
```

```text
38 passed in 0.64s
```

`test_edit.py` 33 条、`test_operations.py` 5 条。覆盖 UTF-8 多字节往返、BOM、CRLF、GBK、
Shift-JIS、Latin-1、非法字节、NUL、未知编码、空编码、替换文本无法编码、schema 接受
`encoding`、纯函数边界。每个失败路径都断言 `read_bytes()` 与编辑前完全相同。

### 4.2 反向实验

| 临时改动 | 结果 |
|---|---|
| `decode_edit_source` 改回 `errors="replace"` | `test_edit.py` 3 failed, 30 passed：GBK 拒绝、非法字节偏移、纯函数严格解码三条变红 |
| 把 `if b"\x00" in raw` 改成恒假 | `test_edit.py` 1 failed, 32 passed：NUL 二进制保护那条变红 |

两处改动都已手动恢复，恢复后 38 passed。

### 4.3 真实端点实测

```bash
uv run --env-file .env pytest tests/cli/test_edit_utf8_live.py -m network -q -s
```

`.env` 里的 `DEEPSEEK_API_KEY` 由 `uv run --env-file .env` 注入，模型
`deepseek/deepseek-flash`，`--tools edit` 只给一个工具，`--max-turns 3`、`--no-retry`、
`--no-context-files`、`--max-tokens 256`。整份实测的硬上限 `MAX_REAL_REQUESTS = 5`，
`assistant_messages()` 只数助手消息，两个进程之间累计。

```text
2 passed in 6.26s
```

拒绝路径 2 次请求（`input=856 output=243 cacheRead=128 stopReason=toolUse`；
`input=147 output=43 cacheRead=1152 stopReason=stop`）。DeepSeek 调用 `edit`，
工具结果 `isError=true`：

```text
Could not edit file: gbk.txt. The file is not valid utf-8: byte 0xa3 at offset 4
(invalid start byte). The file was left unchanged. Pass the matching encoding
(for example encoding="gbk") or convert the file to UTF-8 before editing.
```

20 字节原文件完全不变。成功路径 2 次请求（`input=854 output=115 cacheRead=128`；
`input=226 output=3 cacheRead=896`），模型传 `encoding="gbk"`，`edit` 成功一次，
`details.encoding=gbk`，写回字节按 GBK 解码为 `'状态：完成\n编号：A1\n'`。
整份实测 4 次真实请求。

### 4.4 全量与静态检查

```bash
uv run pytest -q
make verify
```

```text
uv run pytest -q      1310 passed, 38 deselected in 59.02s
make verify           ruff / ruff format / pyright 全通过，
                      1310 passed, 38 deselected in 58.09s
```

两条 pytest 命令各用工作区同级新建的 `TMPDIR`，原因见 S27 记录：`tempfile` 落在系统
临时目录时沙箱会拒绝 `pytest-of-root` 的创建。

图谱：`graphify extract . --code-only` 后 6478 节点 / 19699 边，`graph_status.py` 报
`fresh: yes`、`code_files_newer_than_graph: 0`。

### 4.5 尚未覆盖与已知限制

- 不做编码自动识别。严格解码保证「不破坏」，不保证「看得懂」；猜编码需要统计判定，会引入新依赖。
- 含 NUL 的文本（含 UTF-16）一律拒绝，见 §3.5。
- `write_bytes` 用 `open(path, "wb")` 覆盖，临时文件加原子替换没有采用。写一半遇到磁盘故障时
  文件仍会受损，与上游 `fsWriteFile` 的形状一致。
- `read` 工具继续使用 `errors="replace"`；`write` 工具继续按 UTF-8 整篇覆盖。两者都没有
  本次的编码参数。
- 没有验证非双射 codec 的往返，测试只用能往返的字符串。
