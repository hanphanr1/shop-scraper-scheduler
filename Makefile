.PHONY: help install check lint format typecheck test e2e

help: ## Show available make targets
	@grep -E '^[a-zA-Z0-9_-]+:.*?## ' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "  %-16s %s\n", $$1, $$2}'

install: ## Install locked dependencies
	uv sync --frozen

lint: ## Run ruff lint and format checks
	uv run ruff check . && uv run ruff format --check .

format: ## Format code and apply safe lint fixes
	uv run ruff format . && uv run ruff check --fix .

typecheck: ## Run mypy strict checks on src
	uv run mypy src

test: ## Run default offline test suite (no browser, no integration)
	uv run pytest -q -n auto -m "not browser and not integration"

check: lint typecheck test ## Run lint, typecheck, and default tests

e2e: ## Run real headless Chromium end-to-end tests
	uv run pytest -q -m browser -p no:xdist
