# Changelog

All notable changes to `shop-scraper-scheduler` are documented in this file.

The format follows [Keep a Changelog](https://github.com/olivierlacan/keep-a-changelog) and this project adheres to Semantic Versioning.

## [0.1.0] - 2026-12-04

### Added

- **Core configuration, schemas, and utilities (`src/shop_scraper/`):**
  - Environment-only Pydantic v2 `Settings` and `ShopConfig` with `SecretStr` tokens, host allowlists, embedded-credential rejection, and sanitized `ConfigError`.
  - Strict domain schemas (`ProductRecord`, `RawItem`, `RejectRecord`, enums), `Clock` (`SystemClock` / `FixedClock`), deterministic full-jitter exponential backoff, loopback bind guard (`netguard`), key=value logging with final-output token redaction, and `serve_in_thread` loopback server helper.
  - SQLAlchemy 2.x data model (`runs`, `products`, `observations`, `rejects`, `changes`, `alerts`) with `CHECK` and `UNIQUE` constraints, SQLite WAL/FK/busy-timeout pragmas, and dialect-aware `insert_ignore` for SQLite and PostgreSQL.
- **Bundled self-hosted demo shop (`src/demo_shop/`):**
  - FastAPI + vanilla JS single-page catalogue with empty HTML shell, cursor-paginated `/api/products`, History-API detail view, `robots.txt` (`Crawl-delay: 1`), and `/healthz`.
  - Deterministic Faker + fictional-brand catalogue generator, pure `snapshot(seed, size, day)` market walk, `fixed` and `wall` market clocks, and counter-based fault injection (`latency`, `error_burst`, `error_every`, `missing_price_loads`, `reorder`).
- **Mock chat API (`src/mock_chat/`):**
  - In-memory Telegram-style bot API (`sendMessage`, `getMe`, `messages`, `healthz`) with constant-time token verification, payload validation, and deterministic `fail_plan` status injection.
- **Polite headless-browser scraper (`src/shop_scraper/scraper/`):**
  - `Decimal`-only price parser (`EUR`, `USD`, `GBP`), `selectolax` DOM snapshot parser, strict Pydantic item validator with duplicate/conflict rejection, and `urllib.robotparser` robots gate with `Crawl-delay` support.
  - Synchronous `PlaywrightSource` (pinned `playwright==1.65.3` Chromium, transparent `User-Agent`, same-origin request guard, scroll + `#load-more` fallback, `#list-retry` in-page retries, bounded timeouts) and multi-attempt merge orchestrator.
- **Storage, deduplication, and change detection (`src/shop_scraper/storage/`):**
  - Idempotent product-day observation ingestion (`ON CONFLICT DO NOTHING`) and change detection (`new_product`, `price_up`, `price_down` with half-up basis points, `out_of_stock`, `back_in_stock`, and `removed_product` on complete runs only).
- **Spreadsheet-ready CSV exports and chat alerts (`src/shop_scraper/export/`, `src/shop_scraper/alerts/`):**
  - Atomic, idempotent append-only `observations.csv` and `changes.csv`, atomic `latest_prices.csv` snapshot, foreign-header refusal, and spreadsheet formula neutralisation.
  - Threshold/kind alert rules, per-change alert deduplication (`UNIQUE(change_id)`), sequential dispatch with backoff + `retry_after` support, dead-letter transitions, and `requeue_dead`.
- **Loopback run-history dashboard (`src/shop_scraper/dashboard/`):**
  - FastAPI + Jinja2 + vendored htmx 2.0.4 (pinned SHA-256 SRI) UI covering `/runs`, `/runs/{run_id}`, `/products` (with server-rendered SVG sparklines), `/products/{product_id}`, `/changes`, `/alerts`, and `POST /runs/trigger`.
  - Hardened with `TrustedHostMiddleware`, strict CSP, `Vary` / `Cache-Control: no-store`, ASCII-only query validation, read-only database sessions, and same-origin `HX-Request` trigger checks.
- **Pipeline, run lock, scheduler, CLI, and offline demo (`src/shop_scraper/pipeline/`, `cli.py`):**
  - Cross-process `fcntl.flock` `RunLock`, atomic run lifecycle orchestration with stale-run recovery and background dashboard trigger, start-to-start `IntervalScheduler`, `shop-scraper` CLI (`init-db`, `shop`, `chat`, `export`, `alerts dispatch|requeue-dead`, `run-once`, `serve`, `demo-offline`), and deterministic 9-step headless-Chromium offline demo.
- **Delivery, containers, CI, and documentation:**
  - Non-root Playwright Python `Dockerfile`, hardened `docker-compose.yml` (`postgres:17.12-alpine`, `demo-shop`, `mock-chat`, `app`), `Makefile` targets, SHA-pinned GitHub Actions CI (`check`, `browser`, `integration`, `compose`) and scheduled demo workflow, reproducible screenshot capture (`scripts/screenshots.py`), `docs/demo-output.txt`, plus `README.md`, `CONTRIBUTING.md`, `CHANGELOG.md`, and `docs/architecture.md`.
