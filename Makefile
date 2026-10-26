# 唯一入口：所有检查都通过 uv 运行，保证与本机全局环境无关。
# 目标定义见 PLAN.md S00。

.DEFAULT_GOAL := verify

.PHONY: sync verify test lint fmt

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
