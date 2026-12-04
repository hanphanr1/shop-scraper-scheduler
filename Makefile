.PHONY: help install check lint format typecheck test e2e demo-offline up down demo test-integration screenshots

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

demo-offline: ## Run the self-contained offline browser demo
	uv run shop-scraper demo-offline

up: ## Build and start the Docker Compose stack
	docker compose up -d --build --wait

down: ## Stop and remove the Docker Compose stack
	docker compose down

demo: up ## Start Compose stack, wait for health, run scrape, copy CSVs, print dashboard URL
	@curl -fsS http://127.0.0.1:8610/healthz >/dev/null
	@mkdir -p exports
	@rc=3; \
	for attempt in 1 2 3 4 5 6; do \
		rc=0; \
		docker compose exec -T app shop-scraper run-once || rc=$$?; \
		if [ "$$rc" -eq 0 ]; then break; fi; \
		if [ "$$rc" -ne 3 ]; then exit "$$rc"; fi; \
		if [ "$$attempt" -lt 6 ]; then sleep 5; fi; \
	done; \
	if [ "$$rc" -ne 0 ]; then \
		echo "run-once remained lock-busy after retries" >&2; \
		exit "$$rc"; \
	fi
	@docker compose cp app:/app/exports/. ./exports/
	@echo "Dashboard: http://127.0.0.1:8610"
	@echo "Demo shop: http://127.0.0.1:8611"
	@echo "Mock chat: http://127.0.0.1:8612"
	@echo "Exports copied to ./exports/"

test-integration: ## Start Postgres via Compose and run Postgres integration tests
	docker compose up -d --wait postgres
	TEST_POSTGRES_URL="$${TEST_POSTGRES_URL:-postgresql+psycopg://$${POSTGRES_USER:-shop_scraper}:$${POSTGRES_PASSWORD:-replace-with-local-db-password}@127.0.0.1:5432/$${POSTGRES_DB:-shop_scraper}}" uv run --frozen --extra postgres pytest -q -m integration

screenshots: ## Capture dashboard and demo-shop screenshots
	uv run python scripts/screenshots.py
