# 上游参考基线（Source Baseline）

本文件固定"我们照着哪一版 Pi 写 Python"。任何关于行为的争论，以这里记录的快照为准；
快照变了，先改本文件，再改代码。

## 1. 仓库与版本

| 项 | 值 |
|---|---|
| 上游仓库 | <https://github.com/earendil-works/pi> |
| 参考版本 | **1.4.0**（`packages/{agent,ai,coding-agent,mcp}/package.json` 的 `version`） |
| 获取日期 | 2026-10-26 |
| 本地路径 | `./pi/packages/`（已在 `.gitignore` 中排除，只读） |
| 参考 commit SHA | **缺失** —— 见下方"已知限制" |

包名与版本（来自各包 `package.json`）：

```text
@earendil-works/pi-ai            1.4.0
@earendil-works/pi-agent-core    1.4.0
@earendil-works/pi-coding-agent  1.4.0
@earendil-works/pi-mcp           1.4.0
```

## 2. 快照指纹

同版本号也可能被重新发布，因此额外记录一份可复核的指纹（`find <pkg>/src -name '*.ts'`）：

| 包 | src 文件数 | src 行数 |
|---|---:|---:|
| agent | 6 | 2,541 |
| ai | 203 | 28,511 |
| chord | 41 | 15,193 |
| codemode | 17 | 3,037 |
| coding-agent | 254 | 76,403 |
| durable | 85 | 27,694 |
| env | 8 | 2,346 |
| evals | 5 | 1,446 |
| mcp | 18 | 3,287 |
| telemetry | 8 | 1,572 |
| tui | 46 | 19,674 |
| **合计** | **691** | **181,704** |

复核命令：

```bash
cd pi/packages && find . -path '*/src/*' -name '*.ts' | wc -l
cd pi/packages && find . -path '*/src/*' -name '*.ts' -exec cat {} + | wc -l
```

## 3. 已知限制（会影响文档引用）

本地 `pi/` 是**裁剪过的源码树**，只有 `packages/`：

- ✗ 没有根 `package.json` → PLAN.md S00 把它列为"上游源码"之一，实际读不到；
  根级脚本组织（`scripts`/`workspaces`/精确版本策略）无法核对。
- ✗ 没有根 `AGENTS.md` → PLAN.md S00 的"工程纪律"同样读不到，本仓库自己的 `AGENTS.md` 已覆盖该职责。
- ✗ 没有 `.git` → **无法记录 commit SHA**。当前基线是"1.4.0 发布快照 + 上表指纹"，
  不是某个 commit。若日后能拿到完整仓库，应补上 SHA 并重跑指纹。

## 4. 与 PLAN.md 的版本声明对照

PLAN.md 开头写"以当前 checkout 为准（`pi-ai` / `pi-agent-core` 1.4.x）"——**核对通过**：
四个核心包均为 1.4.0，PLAN 中的包级 LOC 表与上表逐项一致，`agent-session.ts` 也确实是 4458 行。

## 5. 变更流程

1. 若替换 `pi/` 快照：先更新本文件的版本、指纹、日期。
2. 对比新旧快照在**当前切片**相关文件上的 diff，把行为差异写进该切片的学习文档"与 Pi 的差异"一节。
3. 差异影响 `PARITY.md` 的，同步更新 `PARITY.md` 与对应测试注释。
