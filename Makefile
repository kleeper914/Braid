# 唯一入口：所有检查都通过 uv 运行，保证与本机全局环境无关。

.DEFAULT_GOAL := verify

.PHONY: sync verify fast-check platform-check test-all test-fast test-integration test-slow test-sandbox-linux test-sandbox-macos test lint fmt-check fmt dist smoke install uninstall doctor setup checksums release-check release

TAG ?=
PYTEST_WORKERS ?= auto
PYTEST_DIST ?= loadfile
PYTEST = uv run pytest -q -n $(PYTEST_WORKERS) --dist $(PYTEST_DIST)
FAST_TESTS = not slow and not integration and not sandbox and not network

sync: ## 按 uv.lock 安装/更新 workspace 环境
	uv sync

verify: lint fmt-check test-all ## 提交前必过：lint + 格式 + 类型 + 测试

fast-check: lint fmt-check test-fast test-sandbox-linux ## 提交快速检查：静态检查 + 普通测试 + Linux 沙箱

platform-check: test-sandbox-macos ## macOS 平台检查：Seatbelt 沙箱

test-all: ## 只跑离线全量测试
	$(PYTEST)

test-fast: ## 普通单元测试与核心逻辑测试
	$(PYTEST) -m "$(FAST_TESTS)"

test-integration: ## 多模块组合、MCP 生命周期与 CLI 端到端
	$(PYTEST) -m "integration and not slow and not sandbox and not network"

test-slow: ## 构建产物、安装脚本与伪终端等长时间用例
	$(PYTEST) -m "slow and not network"

test-sandbox-linux: ## Linux 沙箱：bubblewrap、策略与 CLI 边界
	$(PYTEST) -m "not network" packages/braid-coding-agent/tests/sandbox tests/cli/test_sandbox.py

test-sandbox-macos: ## macOS 沙箱：Seatbelt profile、探测与真实执行
	$(PYTEST) -m "not network" \
		packages/braid-coding-agent/tests/sandbox/test_backend.py \
		packages/braid-coding-agent/tests/sandbox/test_sandbox_enforcement.py \
		packages/braid-coding-agent/tests/sandbox/test_seatbelt_profile.py
	$(PYTEST) -m "not network" \
		packages/braid-coding-agent/tests/sandbox/test_sandbox_operations.py \
		-k seatbelt

test: ## 只跑测试（默认离线，排除 network 标记）
	$(PYTEST)

lint: ## 只跑静态检查
	uv run ruff check .
	uv run pyright

fmt-check: ## 只检查格式
	uv run ruff format --check .

fmt: ## 自动修复格式与可自动修复的 lint
	uv run ruff format .
	uv run ruff check --fix .

dist: ## 构建六个成员包的 wheel 与 sdist 到 dist/
	rm -rf dist
	uv build --all-packages --out-dir dist

# 烟雾测试在 .scratch/smoke-venv 建干净环境。第三方依赖按 uv.lock 导出精确版本后
# 从包索引安装，六个本地产物从 dist/ 显式安装；真实 provider 的联网调用属于手工抽查。
smoke: dist ## 干净环境安装本地产物并验证 braid 可启动
	mkdir -p .scratch
	uv export --frozen --no-dev --no-emit-workspace -o .scratch/smoke-requirements.txt
	uv venv .scratch/smoke-venv --clear
	uv pip install --python .scratch/smoke-venv/bin/python \
		-r .scratch/smoke-requirements.txt \
		dist/braid_ai-*.whl \
		dist/braid_agent-*.whl \
		dist/braid_coding_agent-*.whl \
		dist/braid_durable-*.whl \
		dist/braid_mcp-*.whl \
		dist/braid_tui-*.whl
	.scratch/smoke-venv/bin/braid --version
	rm -rf .scratch/smoke-agent
	BRAID_AGENT_DIR=.scratch/smoke-agent .scratch/smoke-venv/bin/braid setup
	BRAID_AGENT_DIR=.scratch/smoke-agent .scratch/smoke-venv/bin/braid -p --model faux/faux-1 --script fixtures/scripts/hello.json --no-session "你好"

install: dist ## 一键安装 braid 命令到本机（等价于 ./install.sh）
	./install.sh

uninstall: ## 卸载本机 braid 命令
	uv tool uninstall braid-coding-agent

setup: ## 创建全局目录与默认配置（可重复执行）
	uv run braid setup

doctor: ## 检查本机安装：Python、配置、凭证、沙箱、MCP 与终端
	uv run braid doctor

checksums: ## 为 dist/ 与安装脚本生成 SHA256SUMS
	uv run python scripts/generate_checksums.py dist --extra install.sh install.ps1

release-check: ## 检查六个包版本，TAG=v0.1.1 时同时检查 Git 标签
	uv run python scripts/check_release_version.py --tag "$(TAG)"

# 发布前的门禁：静态检查与全量测试（含 wheel / sdist 内容契约），
# 再在干净环境里装一遍本地产物并跑一次 faux 单发。
release: verify smoke release-check checksums ## 发布前必过：全量检查 + 干净环境安装 + 校验文件
