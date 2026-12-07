# Changelog

本项目的主要变更记录在此文件中。格式参考 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，版本号遵循 [语义化版本](https://semver.org/lang/zh-CN/)。

## [0.1.1] - 2026-12-07

### Added

- **权限规则**：新增 `allow`、`ask`、`deny` 三类显式规则，兼容 Claude Code 规则语法，覆盖工具名、Bash 命令前缀、文件路径、网络域名、MCP 工具与工具参数。判定顺序固定为 `deny > ask > allow`，复合命令逐段判定，动态求值命令强制询问。
- **权限管理**：新增 `/permission-rules` 面板，支持在 REPL 与 TUI 中查看、添加、删除和移动规则，作用域包括会话、项目与全局。`braid setup` 会写入默认规则，项目未信任时只采用项目来源的 `deny` 规则。
- **权限模式**：新增 `default`、`auto`、`full` 三种模式，并拆分出 `normal`、`read-only`、`plan` 限制层。支持 `/permission-mode`、`/permission mode` 与 `braid --permission-mode`，可通过 `--project` 或 `--global` 持久化。
- **风险判断与审批**：审批请求增加工作描述、执行目录、访问路径、真实路径、目标主机、执行边界、风险等级、命中规则与申请理由。风险等级为 `low`、`medium`、`high`、`critical`。审批卡片支持 `PageUp` 与 `PageDown` 滚动。
- **Reviewer Agent**：`auto` 模式使用独立模型调用审核需要批准的调用。Reviewer 不读取主 Agent 的隐藏推理，只读取有限的工作区证据，最多进行 3 轮工具调用；超时、调用失败、解析失败与功能关闭时按拒绝处理。
- **沙箱边界**：权限模式与沙箱联动，`default` 与 `auto` 使用工作区沙箱，`full` 默认关闭沙箱。支持模型通过 `sandbox_permissions` 申请越过沙箱并附带理由；凭据路径默认拒绝读取，代理允许列表为空时失败关闭。
- **Core Memory**：新增用户级、项目级与会话级长期记忆，使用 Markdown 与 YAML frontmatter 存储，支持原子写入、范围隔离、基础检索、提示词注入与 `/memory` 管理命令。新增 `--no-memory` 与 `/context` 记忆占用展示，子代理按定义范围只读访问父会话记忆。
- **Durable Memory**：新增 `braid-durable` 包，提供记忆提取、候选、整合提案、审批、来源追踪与 SQLite 持久化。作为可选依赖安装，未安装时基础记忆命令继续可用。
- **高级检索与生命周期**：Durable 支持 exact、keyword、fulltext、semantic 与 hybrid 检索，混合检索使用 RRF 融合。新增可替换 Embedding Provider、SQLite 向量索引、可选 Reranker、Token 预算、版本历史、重要性衰减、有效期、归档、恢复、替代与永久删除。
- **记忆自动化与协作**：新增持久任务队列，支持自动提取、自动整合、Curator 与维护任务，具备去重、认领、重试、超时、取消、心跳恢复与任务链深度限制。新增多 Agent 身份、共享授权、贡献、冲突处理、审计与质量统计。
- **思考强度**：新增 `/effort` 命令、`--effort` 启动参数与模型思考档位映射，支持 `auto` 与具体档位，并按模型能力钳制实际发送值。
- **开发与发布**：workspace 扩展为六个包，新增每日全量测试工作流，提交 CI 拆分为 Linux 快速检查与 macOS Seatbelt 检查，发布流程覆盖 `braid-durable`。

### Changed

- 权限配置从 `permissions.toml` 与 `permissions.local.toml` 改为 `permissions.json`，旧文件在启动时明确报错。
- 默认权限模式改为 `default`，默认启用工作区沙箱。原来的 `read-only`、`plan`、`accept-edits` 模式名改为权限模式与限制层的组合，旧写法继续读取。
- 会话状态、审批提示与 RPC/HTTP 事件补充权限模式、限制层、风险、沙箱与越过沙箱的字段。
- 发布产物从五个包扩展为六个包，安装脚本、版本检查、校验文件与 GitHub Release 同步更新。

### Fixed

- 修复 macOS Seatbelt 代理规则使用数字回环地址导致 profile 无法编译的问题，改为 `localhost:<port>`。
- 修复审批卡片内容超过终端高度时无法滚动、底部选项不可见的问题。
- 修复权限模式接入后 `make verify` 的 36 个失败用例，覆盖沙箱摘要、MCP 与网络工具审批、旧模式名、TUI 浮层与思考档位断言。
- 修复技能清单测试依赖临时目录路径长度的问题。
- 修复发布工作流在标签触发与手动调度下的版本检查与安装验证问题。

### Security

- 权限判定、沙箱启动与 Reviewer 审核默认失败关闭。规则文件损坏、沙箱不可用、Reviewer 超时或返回内容非法时拒绝执行。
- 工作区之外的写入、动态命令、凭据读取与显式 `deny` 规则不会因更具体的 `allow` 规则被绕过。
- Reviewer 的证据读取限制在工作区内，跳过凭据路径，并受文件数量、字节数与轮次上限约束。
- 记忆访问按身份、范围与命名空间隔离，共享授权不能授予审批权限，审计记录不保存记忆正文。

## [0.1.0] - 2026-12-03

### Added

- **模型访问**：支持 OpenAI 兼容端点与 Anthropic 适配器，覆盖流式响应、工具调用、模型注册、凭证解析与 faux provider。
- **Agent 运行时**：实现模型交互、工具执行、顺序与并行工具调用、轮次状态、消息队列、任务取消、自动重试与溢出恢复。
- **会话管理**：支持会话树、持久化、跨进程文件锁、恢复、回退、快照、撤销与重做，以及阈值、溢出和手动三种上下文压缩。
- **编码工具**：提供读写文件、编辑、Bash、搜索、目录浏览等内置工具，并接入 LSP、格式化与验证流程。
- **扩展机制**：提供 7 个生命周期钩子、扩展注册面与错误隔离。
- **MCP 客户端**：支持 stdio、Streamable HTTP、HTTP+SSE 与 WebSocket 四种传输，包含握手、分页、取消、超时、重连、OAuth 令牌刷新、信任确认与工具目录缓存。
- **子代理**：通过内置 `task` 工具派发子任务，支持独立会话、后台任务、工作树隔离、并发限制、结果摘要、关键文件与独立用量统计。
- **技能系统**：支持全局与项目技能发现、渐进式披露、斜杠调用与技能工具。
- **计划模式**：新增 `update_plan` 与提问工具，计划保存在会话树中，规划期间限制写入操作，并提供 `/plan` 查看与审批流程。
- **权限与沙箱**：提供基础工具权限判断，以及 macOS Seatbelt 与 Linux Bubblewrap 沙箱后端，支持工作区写入、只读与网络边界。
- **交互接口**：提供命令行、行式 REPL、全屏 TUI、JSON 事件、stdin/stdout RPC、HTTP 服务与 Python API。
- **配置系统**：使用 `settings.json` 管理全局与项目配置，支持自定义 Provider 与模型、配置合并顺序、环境变量、系统钥匙串与项目信任。
- **规则文件**：支持全局与项目 `AGENTS.md`、`CLAUDE.md`、额外指令文件与 `/init`。
- **可观测性**：记录每次运行的模型输入、工具调用、审批来源与费用，并提供 `/monitor` 查看启动过程与后台任务。
- **启动优化**：启动流程拆分为 bootstrap、first_render、background 与 on_demand 四个阶段，延迟初始化非关键任务。
- **安装与发布**：新增 `braid setup`、`braid doctor`、`braid auth`、`braid uninstall`、一键安装脚本、五个包的构建与校验流程，以及 GitHub Actions 发布工作流。
- **持续集成**：新增 Linux 与 macOS 的提交检查、发布前全量验证与安装冒烟测试。

### Changed

- 项目完成从 pi 到 Braid 的命名与目录重构，workspace 拆分为 `braid-ai`、`braid-agent`、`braid-coding-agent`、`braid-mcp`、`braid-tui` 五个包。
- 配置从 TOML 迁移为 `settings.json`，旧配置在初始化时给出迁移提示。
- 模型目录从内置 TOML 改为可配置目录。

### Fixed

- 修复会话文件跨进程并发写入与 SIGTERM 退出时的落盘问题。
- 修复 `edit` 工具破坏非 UTF-8 文件的问题。
- 修复 EventStream 终值唤醒、项目上下文加载、MCP 产品装配与终端输出边界问题。
- 修复 `/monitor` 信息展示、`/rewind` 历史选择与恢复会话后的 TUI 展示问题。

### Security

- 工具执行接入权限判断与操作系统沙箱，网络访问通过代理与允许列表控制。
- 凭证支持环境变量与系统钥匙串，项目配置中的静态 API Key 只允许用于本机地址。

[0.1.1]: https://github.com/kleeper914/Braid/releases/tag/v0.1.1
[0.1.0]: https://github.com/kleeper914/Braid/releases/tag/v0.1.0
