# 命令行安装包：把 workspace 变成可分发的本地产物

对应 `plan/2026-10-30-maturity-roadmap.md` 的 S48「安装、入口与发布」中的分发部分。目标是把五个成员包打包成可安装、可在干净环境运行的命令行程序，本次只产出本地 wheel 与 sdist，结构上为后续 PyPI 发布留好位置。

---

## 1. 改动前的现状与流程

入口与版本标志已经就位，缺的是分发链路的完整性。`braid-coding-agent/pyproject.toml` 已有 `braid = "braid_coding_agent.cli:main"`，`cli.py` 的 `main(argv: Sequence[str] | None = None) -> int` 符合 console_scripts 契约，`--version` 读的是包内 `__version__`。五个包都用 `uv_build` 后端，`uv build --all` 一次能产出五组 wheel 与 sdist。

发布层面存在四处缺口，构成本次处理的范围：

| 缺口 | 为什么影响安装 |
|---|---|
| 内部依赖 `braid-ai` 等无版本约束 | wheel 的 METADATA 写 `Requires-Dist: braid-ai`，pip 会去索引找同名包，找不到或版本错配都会让安装失败 |
| 版本号散落十处（五个 pyproject、五个 `__init__.py`） | 靠手工保持一致，缺少在交付前就能失败的校验 |
| 没有 LICENSE 文件 | 安装包不带许可证 |
| roadmap 的 S48 分发段写着没有 `[project.scripts]` | 文档与现状不符 |

包内没有任何非 Python 资源文件，模型目录硬编码在源码里。这一点免掉了打包后资源文件丢失的风险，也决定了本次不需要处理 `importlib.resources`。

## 2. 本次改动的文件映射与取舍

新增：

| 文件 | 职责 |
|---|---|
| `tests/test_packaging_contract.py` | 版本一致性、内部依赖区间约束、许可证声明与 CLI 入口的契约测试 |
| `LICENSE` 与五个包目录各一份 `LICENSE` 副本 | MIT 许可证；副本配合每个包的 `license-files` 声明进入 wheel |
| `plan/app-packaging-strategy.md` | 供审查的实施方案，审查通过后按其中顺序实施 |

修改：

| 文件 | 改动 |
|---|---|
| `packages/braid-agent/pyproject.toml` | `braid-ai` 改为 `braid-ai>=0.1.0,<0.2`；加 `license` 与 `license-files` |
| `packages/braid-mcp/pyproject.toml` | 同上，保留 `typing-extensions>=4.10` |
| `packages/braid-coding-agent/pyproject.toml` | 三个内部依赖各加同版本区间；加许可证声明 |
| `packages/braid-ai/pyproject.toml`、`packages/braid-tui/pyproject.toml` | 加许可证声明 |
| `Makefile` | 增加 `dist` 与 `smoke` 目标及对应 `.PHONY` |
| `plan/2026-10-30-maturity-roadmap.md` | S48 分发段改为现状；实施内容删掉已完成的入口条目 |
| `README.md` | 增加「本地产物安装」小节 |

`uv.lock` 没有变化。workspace 内部依赖在 lock 里以 editable 路径记录，pyproject 里加的版本区间约束不进 lock，`uv lock` 重新解析后输出 `Resolved 42 packages in 12ms`，文件保持原样。

几处取舍值得写清。

**内部依赖用区间约束，不用等号。** `>=0.1.0,<0.2` 让 0.1.x 的补丁版本能互相搭配，同时挡住跨小版本的混装。`[tool.uv.sources]` 里的 `workspace = true` 保证本地开发仍然解析到工作区的包，构建出的 METADATA 才写带约束的 `Requires-Dist`，两个场景各取所需。

**版本一致性用契约测试守住，不引入构建工具附加功能。** 五个包各有一份版本、五个模块各有一份 `__version__`。测试用 `tomllib` 读 pyproject、用正则读 `__init__.py`，断言参与构建的十处完全相等。`uv_build` 保持静态版本，测试失败时直接指出文件路径。

**许可证要包内副本加 `license-files` 声明才进 wheel。** 最初在仓库根目录放一份 LICENSE，构建后 wheel 里没有。uv 官方文档写明 wheel 只收录 `project.license-files` 引用的文件，且这些文件相对包目录。实测在包目录放副本并加 `license-files = ["LICENSE"]` 之后，`braid_tui-0.1.0.dist-info/licenses/LICENSE` 出现在 wheel 里。五个包照此处理，契约测试断言声明与副本同时存在。

**烟雾测试全程离线。** `make smoke` 在 `.scratch/smoke-venv` 建干净环境，用 `uv pip install --offline --find-links dist/` 安装 braid-coding-agent，验证依赖全部从本地缓存与 `dist/` 解析，没有任何对索引的请求。安装命令用 `--find-links dist/` 加顶层包名，让 pip 自己按约束解析同批的另外三个内部包。

## 3. 提炼出的 Agent 知识

**分发链路上每个字段都要有一条能失败的断言。** 版本号、依赖约束、许可证声明都在 wheel 生成之前就能检查。测试放在 `make verify` 里，改动一旦破坏契约立即报错，不必等到用户安装失败再看 METADATA。

**wheel 内容取决于构建配置的收录规则。** uv 默认只收模块、`license-files`、`readme` 与 `data` 目录。根目录的 LICENSE 不会自动进入子项目的 wheel，源码里没有资源文件这件事也不会自动写进任何元数据。判断产物内容要看构建后端的收录规则，再看 wheel 的实际清单。

**本地可安装与可发布是同一套结构的两档。** 内部依赖带区间约束、wheel 自带许可证、五个包同批构建，这三件事同时服务本地 `--find-links` 安装和未来的 PyPI 上传。差别只在最后一步有没有上传动作与凭证，产物本身不需要为本地场景另做一套。

## 4. 如何验证

所有命令都在仓库根目录执行，uv 位于 `~/.local/bin/uv`。

红阶段，修改实现之前先运行契约测试，确认它确实能发现缺口：

```bash
export PATH="$HOME/.local/bin:$PATH"
TMPDIR="$(mktemp -d /Users/roy/Workspace/ppi-tmp/contract-red-XXXXXX)"
uv run pytest -q tests/test_packaging_contract.py
```

输出末尾为 `5 failed, 7 passed in 0.05s`，五条失败全部是内部依赖缺少区间约束。

同步锁文件并跑契约测试确认转绿：

```bash
uv lock
TMPDIR="$(mktemp -d /Users/roy/Workspace/ppi-tmp/contract-green-XXXXXX)"
uv run pytest -q tests/test_packaging_contract.py
```

输出 `Resolved 42 packages in 12ms`，测试 `12 passed in 0.03s`。补上许可证断言后为 `17 passed in 0.03s`。

构建与烟雾测试：

```bash
TMPDIR="$(mktemp -d /Users/roy/Workspace/ppi-tmp/make-smoke-XXXXXX)"
TMPDIR="$TMPDIR" make dist
TMPDIR="$TMPDIR" make smoke
```

`make dist` 产出十个文件：

```text
braid_agent-0.1.0-py3-none-any.whl      braid_agent-0.1.0.tar.gz
braid_ai-0.1.0-py3-none-any.whl         braid_ai-0.1.0.tar.gz
braid_coding_agent-0.1.0-py3-none-any.whl  braid_coding_agent-0.1.0.tar.gz
braid_mcp-0.1.0-py3-none-any.whl        braid_mcp-0.1.0.tar.gz
braid_tui-0.1.0-py3-none-any.whl        braid_tui-0.1.0.tar.gz
```

`make smoke` 输出 `braid 0.1.0` 与 `你好！我是 Braid 的 faux 模型。`，退出码 0。

wheel 内容抽查：

```bash
python3 -c "import zipfile,glob; z=zipfile.ZipFile(glob.glob('dist/braid_coding_agent-*.whl')[0]); print([x for x in z.namelist() if 'licen' in x.lower()])"
```

输出 `['braid_coding_agent-0.1.0.dist-info/licenses/', 'braid_coding_agent-0.1.0.dist-info/licenses/LICENSE']`。

全量检查：

```bash
TMPDIR="$(mktemp -d /Users/roy/Workspace/ppi-tmp/verify-final-XXXXXX)"
TMPDIR="$TMPDIR" make verify
```

`ruff check`、`ruff format --check`、`pyright` 三项无输出错误，pytest 结果 `1920 passed, 4 skipped, 52 deselected in 187.64s`。1920 比基线 1903 多出的 17 项正是新增契约测试。四个 skip 仍是本机 `sandbox-exec` 探测失败，与基线一致。

## 5. 尚未覆盖的场景与已知限制

- PyPI 上的包名占用情况本次没有核查，`braid-ai` 等名字可能已被占用，上传前必须逐个确认。
- `--find-links dist/` 的安装方式要求用户拿到完整的五个 wheel，缺一个都会解析失败。README 已写明。
- 烟雾测试的 faux 单发只验证启动与事件链路，不覆盖真实 provider 的联网调用。真实端点属于手工抽查。
- 沙箱后端在本机不可用，`make verify` 固定出现 4 个 skip。安装产物在装有 `sandbox-exec` 或 `bubblewrap` 的机器上才能启用沙箱。
- `braid doctor`、升级检查、配置迁移与 CI 自动发布属于 S48 的其余内容，本次没有实施。
