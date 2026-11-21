# 唯一入口：所有检查都通过 uv 运行，保证与本机全局环境无关。

.DEFAULT_GOAL := verify

.PHONY: sync verify test lint fmt dist smoke install uninstall doctor release

sync: ## 按 uv.lock 安装/更新 workspace 环境
	uv sync

verify: ## 提交前必过：lint + 格式 + 类型 + 测试
	uv run ruff check .
	uv run ruff format --check .
	uv run pyright
	uv run pytest -q

test: ## 只跑测试（默认离线，排除 network 标记）
	uv run pytest -q

lint: ## 只跑静态检查
	uv run ruff check .
	uv run pyright

fmt: ## 自动修复格式与可自动修复的 lint
	uv run ruff format .
	uv run ruff check --fix .

dist: ## 构建五个成员包的 wheel 与 sdist 到 dist/
	uv build --all --out-dir dist

# 烟雾测试在 .scratch/smoke-venv 建干净环境，全程离线从 dist/ 解析依赖，
# 只验证本地产物能装能启动；真实 provider 的联网调用属于手工抽查。
smoke: dist ## 干净环境离线安装本地产物并验证 braid 可启动
	uv venv .scratch/smoke-venv --clear
	uv pip install --python .scratch/smoke-venv/bin/python --offline --find-links dist/ "braid-coding-agent==0.1.0"
	.scratch/smoke-venv/bin/braid --version
	.scratch/smoke-venv/bin/braid -p --model faux/faux-1 --script fixtures/scripts/hello.json --no-session "你好"

install: dist ## 一键安装 braid 命令到本机（等价于 ./install.sh）
	./install.sh

uninstall: ## 卸载本机 braid 命令
	uv tool uninstall braid-coding-agent

doctor: ## 检查本机安装：Python、配置、凭证、沙箱、MCP 与终端
	uv run braid doctor

# 发布前的门禁：静态检查与全量测试（含 wheel / sdist 内容契约），
# 再在干净环境里离线装一遍本地产物并跑一次 faux 单发。
release: verify smoke ## 发布前必过：全量检查 + 干净环境安装
