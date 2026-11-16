# Braid 打包发布策略

供审查的实施方案。审查通过后按「实施顺序」逐项执行。

## 目标与交付范围

把五个成员包打包成可安装、可在干净环境运行的命令行程序，对外提供 `braid` 命令。

本次交付为本地产物：生成 wheel 与 sdist，放在 `dist/`，用户从本地目录安装。仓库结构同时按可直接发布到 PyPI 的标准整理，上传动作留到后续决定。命令形态与发布路径按已确认的口径执行。

不纳入本次范围：`braid doctor`、升级检查与 CI 自动发布，以及实际上传 PyPI。这些属于 S48 的功能与分发部分，产物就绪后再推进。

## 现状检查结论

打包条件已经具备，以下结论来自本次真实执行。

| 检查项 | 命令 | 结果 |
|---|---|---|
| 全量构建 | `uv build --all --out-dir <临时目录>` | 退出码 0，产出 5 个 wheel 与 5 个 sdist |
| 静态检查与测试 | `make verify` | ruff / 格式 / pyright strict 全过；1903 passed, 4 skipped, 52 deselected |
| CLI 入口 | 读取 `braid-coding-agent/pyproject.toml` | `braid = "braid_coding_agent.cli:main"` 已存在 |
| 版本标志 | 读取 `cli.py` 与 `__init__.py` | `--version` 已实现，`__version__` 为 0.1.0 |
| 入口函数契约 | 读取 `cli.py` 的 `main` | 签名 `main(argv: Sequence[str] | None = None) -> int`，符合 console_scripts |
| 包内资源 | 扫描 `*/src/` 非 `.py` 文件 | 无资源文件，模型目录硬编码在源码里 |
| wheel 内容 | 解压 `braid_coding_agent-0.1.0-py3-none-any.whl` | 105 个文件，仅含包代码与 dist-info，无 tests 与缓存 |

沙箱相关的 4 个 skip 来自本机 `sandbox-exec` 探测失败（`Operation not permitted`），与打包无关。

发布层面还有四处缺口需要在本次处理。

1. 内部依赖没有版本约束。wheel 的 METADATA 里是 `Requires-Dist: braid-ai`，安装时会去 PyPI 找同名包，找不到或版本错配都会让安装失败。
2. 版本号散落在十处（五个包的 pyproject、五个 `__init__.py`），靠手工保持一致，缺少校验。
3. 仓库没有 LICENSE 文件，wheel 的 `.dist-info/licenses/` 为空。
4. roadmap 的 S48「分发」段落写着没有 `[project.scripts]` 入口，与现状不符。

## 产物设计

### 构建与产物清单

`uv build --all` 一次构建五个包，每个包产出一个 wheel 与一个 sdist。五个包必须同批构建、同批分发，内部依赖环把它们绑成一个整体。

```mermaid
flowchart LR
    A["五个成员包源码"] --> B["uv build --all"]
    B --> C["dist/：5 × wheel + 5 × sdist"]
    C --> D["干净 venv 从 dist/ 安装 braid-coding-agent"]
    D --> E["braid --version 与离线单发"]
```

Makefile 增加 `dist` 目标，固定构建命令与输出目录，避免临时目录里残留产物。

### 版本一致性

五个包的 `pyproject.toml` 与五个 `__init__.py` 各写了一份 `0.1.0`，根 `pyproject.toml` 另有一份且不参与构建。新增契约测试读取这些文件，断言参与构建的十处版本完全相等。测试在 `make verify` 中运行，版本漂移立即失败，失败信息指出具体的文件路径。

版本号在本次保持 `0.1.0`。统一来源由测试约束保证，不依赖构建工具附加功能。

### 内部依赖的版本约束

三处内部依赖关系需要加同版本约束。

| 包 | 依赖 |
|---|---|
| braid-agent | braid-ai |
| braid-mcp | braid-ai |
| braid-coding-agent | braid-ai、braid-agent、braid-mcp |

把依赖声明从 `braid-ai` 改成 `braid-ai>=0.1.0,<0.2`。`[tool.uv.sources]` 里的 `workspace = true` 保证本地开发仍然用工作区的包，不会去索引里找。构建出的 METADATA 会写入带约束的 `Requires-Dist`，用户从 `dist/` 安装时 pip 据此在同批产物里找到对应包，全程不联网。

约束取区间版本，让 0.1.x 的补丁版本能互相搭配。测试会断言每个内部依赖都带区间约束，防止声明回退。

### 包元数据补全

仓库根目录新增 LICENSE 文件。`uv_build` 会把它写进每个 wheel 的 `.dist-info/licenses/`，满足安装包携带许可证的要求。许可证种类由你确定，建议 MIT。

五个成员包缺少 per-package README，根 `README.md` 内容完整。本次不加 per-package README，把根目录文档作为产物说明的单一来源。

## 安装与烟雾测试

烟雾测试在干净虚拟环境里完成，验证对象取 `dist/` 中的 wheel。

```bash
uv venv /path/to/demo-venv
/path/to/demo-venv/bin/python -m pip install --find-links dist/ "braid-coding-agent==0.1.0"
/path/to/demo-venv/bin/braid --version
/path/to/demo-venv/bin/braid -p --model faux/faux-1 \
    --script fixtures/scripts/two_prompts.json --no-session "你好"
```

验收标准：`braid --version` 输出 `braid 0.1.0`；离线单发正常结束并退出码 0；`pip install` 的日志里没有任何对外部索引的请求。安装命令用 `--find-links dist/` 加顶层包名，让 pip 自己按版本约束解析同批内部包。

Makefile 增加 `smoke` 目标封装这几步，临时虚拟环境建在被 gitignore 的 `.scratch/` 下。

## 现有文档修正

roadmap 的 S48「分发」段落改写为现状：入口已经存在，命令可以直接生成；本次补齐许可证与版本一致性，并加上内部依赖约束、安装烟雾测试。README 增加一节本地产物安装说明，写清 `dist/` 的来源、`--find-links` 的用法与干净环境验证命令。改动只保留最终状态，不留旧描述的痕迹。

## 面向 PyPI 的结构预留

本次不上传，产物结构按可发布标准整理，后续发布只需补分发动作。

- 内部依赖带版本区间，安装解析不依赖 workspace 配置。
- 每个 wheel 自带 LICENSE 与元数据。
- 五个包同版本、同批构建，契约测试守住一致性。
- `dist/` 里有 sdist 与 wheel 两类产物，覆盖 PyPI 的上传要求。

后续发布要补的两件事：包名可用性核查（`braid-ai` 等名字在 PyPI 上可能已被占用）、上传凭证与 CI 的 trusted publishing 配置。

## 实施顺序

1. 新增版本一致性与内部依赖约束的契约测试，先让它失败。
2. 修改依赖声明与版本校验测试，补上 LICENSE，让测试转绿。
3. Makefile 增加 `dist` 与 `smoke` 目标。
4. 生成产物，运行干净环境烟雾测试。
5. 修正 roadmap 的 S48 分发段落，更新 README 安装说明。
6. 新增 `docs/learning/048-app-packaging.md` 并更新 `docs/learning/README.md` 索引，记录命令与真实输出。

每步先补测试再修改实现，最小相关测试通过后运行 `make verify`。

## 验证命令

```bash
export PATH="$HOME/.local/bin:$PATH"
TMPDIR="$(mktemp -d /Users/roy/Workspace/ppi-tmp/pkg-verify-XXXXXX)"
make verify
make dist
make smoke
TMPDIR="$(mktemp -d /Users/roy/Workspace/ppi-tmp/pkg-fresh-XXXXXX)" \
    uv run pytest -q tests/test_packaging_contract.py
```

`make verify` 与 pytest 都带独立的 `TMPDIR`，避开本机沙箱对系统临时目录的拦截。

## 风险与已知限制

- PyPI 上的包名占用情况本次不核查，上传前必须逐个确认。
- `--find-links dist/` 的安装方式要求用户拿到完整的五个 wheel，缺一个都会解析失败。README 会写明这点。
- 烟雾测试的 faux 单发只验证启动与事件链路，不覆盖真实 provider 的联网调用。真实端点属于手工抽查。
- 沙箱后端在本机不可用，`make verify` 固定出现 4 个 skip。安装产物在装有 `sandbox-exec` 或 `bubblewrap` 的机器上才能启用沙箱。
