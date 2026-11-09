# 上游参考基线（Source Baseline）

本文件固定"我们照着哪一版 Pi 写 Python"。任何关于行为的争论，以这里记录的快照为准；
快照变了，先改本文件，再改代码。

## 1. 仓库与版本

| 项 | 值 |
|---|---|
| 上游仓库 | <https://github.com/earendil-works/pi> |
| 参考 commit | `911fbab32f2b4f98214c9043e788ad8aeb81c96e` |
| commit 时间 | 2026-10-25 08:43:53 +0100 |
| commit 标题 | `fix: unset all supported provider env vars in pi-test.sh --no-env (#11395)` |
| 位置 | `v1.4.0` 标签之后 63 个提交，`v1.5.0` 之前 245 个提交（`git describe` 为 `v1.5.0~245`） |
| 版本字段 | 1.4.0（四个核心包 `package.json` 的 `version` 尚未递增） |
| `packages` 子树哈希 | `4317f80417543108df80eddc3d3f9a22722223f4` |
| 核对日期 | 2026-11-06 |
| 本地路径 | `./pi/packages/`（已在 `.gitignore` 中排除，只读） |

包名与版本（来自各包 `package.json`）：

```text
@earendil-works/braid-ai            1.4.0
@earendil-works/braid-agent-core    1.4.0
@earendil-works/braid-coding-agent  1.4.0
@earendil-works/braid-mcp           1.4.0
```

版本字段停在 1.4.0，内容已经越过 `v1.4.0` 标签：上游在一个发布周期里连续提交，直到 `v1.5.0`
才统一递增四个包的版本。本仓库文档里出现的"Pi 1.4.0"指的是这个版本字段；精确身份看上面
的 commit 与 `packages` 子树哈希，两者一起才能指出唯一一份代码。

## 2. 快照指纹

同版本号也可能被重新发布，因此额外记录一份可复核的指纹
（`find <pkg> -path '*/src/*' -name '*.ts'`）：

| 包 | src 文件数 | src 行数 |
|---|---:|---:|
| agent | 6 | 2,541 |
| ai | 203 | 28,511 |
| chord | 41 | 15,193 |
| codemode | 19 | 3,094 |
| coding-agent | 254 | 76,403 |
| durable | 85 | 27,694 |
| env | 8 | 2,346 |
| evals | 5 | 1,446 |
| mcp | 18 | 3,287 |
| telemetry | 8 | 1,572 |
| tui | 46 | 19,674 |
| **合计** | **693** | **181,761** |

复核命令：

```bash
cd pi/packages && find . -path '*/src/*' -name '*.ts' | wc -l
cd pi/packages && find . -path '*/src/*' -name '*.ts' -exec cat {} + | wc -l
```

这张表由 `tests/test_provenance.py` 逐包重算并比对：改了 `pi/` 却没更新本文件时测试会红。

## 3. commit 是怎么确定的

上游 `v1.4.0` 标签指向 `4a080252f06caf63a525d7873c5d94d3c23887e0`（提交于 2026-10-21）。
拿这个提交去比对本地快照，`packages/` 下 195 个文件内容不同、30 个缺失、55 个多出，说明
本地快照不是标签那一份。

定位办法是把"目录"当成一个整体比对：在 `v1.4.0..v1.5.0` 的 308 个提交里，只有两个提交的
`packages` 子树哈希与本地相同，取较新的那个。两次提交之间只改了仓库根部的 `pi-test.sh`，
`packages/` 一字未动。

```bash
# 1. 取上游历史（只取提交与目录树，不下载文件内容）
git clone --filter=blob:none --bare https://github.com/earendil-works/pi /path/to/pi.git

# 2. 目标提交的 packages 子树哈希
git -C /path/to/pi.git rev-parse 911fbab32f2b4f98214c9043e788ad8aeb81c96e:packages
# 4317f80417543108df80eddc3d3f9a22722223f4

# 3. 本地快照的同一哈希：把 pi/packages 原样拷进一个空仓库再算
rsync -a pi/packages /path/to/snapshot/
cd /path/to/snapshot && git init -q . && git add -A \
  && git rev-parse "$(git write-tree):packages"
# 4317f80417543108df80eddc3d3f9a22722223f4
```

两边一致即"本地 `packages/` 与目标提交逐字节相同"：Git 的目录树哈希覆盖每个文件的路径、
权限与内容摘要，任何一处差异都会改变它。这比版本号强，也比行数统计强。

## 4. 已知限制（会影响文档引用）

本地 `pi/` 是**裁剪过的源码树**，只有 `packages/`：

- ✗ 没有根 `package.json` → 根级脚本组织（`scripts`/`workspaces`/精确版本策略）无法核对。
- ✗ 没有根 `AGENTS.md` → 本仓库自己的 `AGENTS.md` 覆盖了工程纪律这一职责。
- ✗ 没有 `.git` → 本地无法 `git log`、`git diff`、`git blame`。引用某个行为时，只能靠
  §3 的哈希证明"这份代码等于哪个提交"，再看上游仓库的提交说明。

## 5. 与重构计划的版本声明对照

`plan/refactor_plan.md` 文首写"基线 Pi 1.4.0" —— 版本字段**核对通过**：四个核心包均为
1.4.0。计划里没有记录包级代码规模，代码规模的唯一出处是 §2 的表。

## 6. 变更流程

1. 替换 `pi/` 快照后，按 §3 重算 `packages` 子树哈希，在公共仓库里找出匹配提交，先改 §1。
2. 重跑 §2 的复核命令，更新指纹表与本文件的核对日期。
3. 对比新旧快照在**当前切片**相关文件上的 diff，把行为差异写进该切片的学习文档"与 Pi 的差异"一节。
4. 差异影响 `PARITY.md` 的，同步更新 `PARITY.md` 与对应测试注释。
5. 运行 `uv run pytest tests/test_provenance.py -q`，指纹不符时先改本文件再改代码。
