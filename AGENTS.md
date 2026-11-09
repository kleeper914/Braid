# AGENTS.md

## 项目定位

Braid 是独立的、基于 Python 的 Agent Harness 客户端工具。它连接 OpenAI 兼容的模型端点，把流式响应、工具调用、会话树、上下文压缩、扩展钩子、MCP 客户端与终端渲染组装成一条可运行的 Agent 循环，对外提供 Python API、命令行、JSON 事件通道与 RPC。

重构计划与缺陷修复计划已完成，设计与验证记录保存在 `docs/learning/`。后续开发的唯一依据是 [成熟 Agent Harness 开发计划](./plan/2026-10-30-maturity-roadmap.md)，范围覆盖 S34 至 S48：配置层级、项目规则、权限引擎、沙箱、检查点、计划与任务、子代理、MCP 与网络工具、Skills、LSP 与验证、TUI 产品化、HTTP 服务与 SDK、可观测性、行为评测、安装与发布。切片顺序按开发计划里的依赖图执行：S34 先完成配置结构；S36 先完成权限判定接口；S44 等 S36、S41、S39 的事件面稳定后开始；S45 等 S44 的会话装配函数稳定后开始。

## 命名与目录约定

新增代码、文档、脚本与配置一律使用下表名称。

| 位置 | 名称 |
|---|---|
| 项目名与命令 | `braid` |
| 五个包 | `braid-ai`、`braid-agent`、`braid-coding-agent`、`braid-mcp`、`braid-tui` |
| 五个 Python 模块 | `braid_ai`、`braid_agent`、`braid_coding_agent`、`braid_mcp`、`braid_tui` |
| 全局配置目录 | `~/.braid/agent/`（会话、REPL 历史、MCP 与模型目录） |
| 项目配置目录 | `<cwd>/.braid/` |
| 全局目录覆盖变量 | `BRAID_AGENT_DIR` |
| 程序化启动 | `uv run braid`，或 `uv run python -m braid_coding_agent.cli` |

包目录在 `packages/<包名>/src/<模块名>/`。模块依赖方向为 `braid_ai ← braid_agent ← braid_coding_agent ← CLI`，`braid_mcp`、`braid_tui` 保持独立，`tests/test_import_boundary.py` 用子进程导入边界钉住这条约束。

## 核心规则

1. **一次只完成一个最小、完整、可验证的功能切片。** 每次改动聚焦单一目标，顺手重构无关代码与提前实现未需要的功能都不允许。先跑通核心链路，再逐步扩展。
2. **先补测试再改实现。** 每个切片先写针对性测试与契约断言，再动实现；改动完成后先运行最小相关测试，再按项目条件运行更广范围检查。
3. **涉及协议字段的改动先更新契约测试、golden fixture 与行为差异台账，再改 wire 映射。** JSON/RPC 共用同一套事件顺序，内部实现可以换，事件顺序不能变。
4. **每次功能改动配套设计文档。** 在同一任务中新增 `docs/learning/NNN-<topic>.md` 并更新 `docs/learning/README.md` 索引。文档写清：相关实现的现状与流程、本次改动的 Python 文件映射与取舍、提炼出的 Agent 知识、验证命令与真实结果、尚未覆盖的场景与已知限制。
5. **新增依赖说明用途与替代方案，配置读取优先使用标准库 `tomllib`。** I/O 使用适当的异步设计，不为「异步」引入不必要的复杂度。优先使用标准库，保持代码简单可读。
6. **所有外部命令、网络请求与 MCP 调用必须可取消、可超时、可审计。** 安全相关默认值失败关闭：规则文件损坏、沙箱不可用、权限服务离线时拒绝执行。
7. **真实 provider 测试使用显式预算。** 禁止把 API Key、个人数据或付费请求写入测试；模型调用优先用 faux provider 做确定性回归。
8. **错误在出现位置就地失败。** 禁止捕获错误后静默降级，禁止用 mock、假实现或只为通过测试的 workaround 欺骗验证。
9. **注释与文档使用中文，术语保留英文。** 代码里只写必要的 docstring 与解释非显然设计决策的关键注释；重构过程、学习记录、切片编号与历史背景写进 `docs/learning/`，不要写进源码。
10. **保护工作区。** 修改前检查 `git status` 与现有实现，保留用户未提交的改动；不执行 `git reset --hard`、`git clean`、`git stash`，不擅自提交、推送或覆盖文件。禁止用 Git 回滚代码，需要恢复时用文件编辑工具手动改回。
11. **禁止用程序化方式修改代码。** 不用脚本、heredoc、sed、perl 等批量改写源码，统一使用文件编辑工具。
12. **索引与源码同步。** 每次改动结束更新 `docs/learning/README.md`，并重建 graphify 图谱索引；`tests/test_provenance.py` 会检查图谱不比源码旧，`make verify` 因此会拦住过期索引。

## 每项任务的执行流程

1. 检查 `git status` 与当前测试结果，确认没有覆盖用户改动。
2. 阅读开发计划中对应切片的实施内容、验收场景与依赖，再读相关实现与测试；需要全局定位时使用 graphify。
3. 先补测试与契约，再实现最小改动。
4. 运行最小相关测试，再运行 `make verify`；检查 diff 是否只触及本次切片。
5. 编写或更新学习文档与索引，重建 graphify 索引。
6. 遇到重大架构歧义、不可逆操作或需求冲突时先询问；其余情况采用最小合理假设并写进文档。

## 验证要求

三条静态检查与测试统一由根目录 Makefile 驱动：

```bash
uv sync                     # 安装五个成员包与开发工具链
make verify                 # ruff check / ruff format --check / pyright (strict) / pytest
uv run pytest -q            # 只跑测试（默认离线，排除 network 标记）
uv run --env-file .env pytest tests/test_mcp_live.py -m network -q -s   # 真实端点测试
```

真实端点测试默认跳过，`-m network` 显式开启。交付时写出完整的测试指令与实际输出，未运行的测试不得声称通过；真实模型调用结果单独标注使用的 provider 与预算。

## 回答与交付

始终使用中文回答。每次交付简要说明**完成内容、修改文件、关键设计、验证结果、风险与限制、下一步建议**；验证结果包含完整测试指令与真实结果。解释重点放在设计原因以及该实现体现的 Agent 原理，保持简洁，不输出冗长的泛化教程。
