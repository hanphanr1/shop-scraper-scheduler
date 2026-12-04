# Architecture — shop-scraper-scheduler

This document describes the internal architecture, package boundaries, concurrency model, data schema, and testability seams of `shop-scraper-scheduler`.

---

## System Overview

```mermaid
flowchart TB
  subgraph host[Local Host or Docker Compose Network]
    subgraph triggers[Execution Triggers]
      CLI[shop-scraper run-once]
      SCHED[IntervalScheduler<br/>shop-scraper serve]
      TRIG[POST /runs/trigger<br/>Dashboard Run now]
      CI[Scheduled GitHub Action]
    end

    LOCK[(fcntl RunLock<br/>data/run.lock)]

    subgraph core[Synchronous Pipeline Run]
      ROBOTS[RobotsGate<br/>httpx + robotparser]
      SOURCE[PageSource<br/>PlaywrightSource Chromium]
      PARSE[selectolax DOM Parser]
      VALID[Pydantic v2 Validator]
      INGEST[Ingest + Dedupe]
      DETECT[Change Detector]
      EXPORT[CSV Exporters]
      ALERTS[Alert Rules + Dispatcher]
    end

    DB[(SQLite WAL / PostgreSQL 17)]
    CSVS[[exports/*.csv]]
    DASH[FastAPI + Jinja2 + htmx<br/>Read-only Dashboard :8610]
    SHOP[Bundled Demo Shop<br/>FastAPI + vanilla JS :8611]
    CHAT[Mock Chat API<br/>FastAPI :8612]
  end

  CLI --> LOCK
  SCHED --> LOCK
  TRIG --> LOCK
  CI --> CLI

  LOCK --> ROBOTS
  ROBOTS -- GET /robots.txt --> SHOP
  ROBOTS --> SOURCE
  SOURCE -- Same-origin browser --> SHOP
  SOURCE --> PARSE --> VALID --> INGEST --> DETECT
  VALID -- rejects --> DB
  INGEST --> DB
  DETECT --> DB
  DETECT --> EXPORT --> CSVS
  DETECT --> ALERTS
  ALERTS -- POST /bot.../sendMessage --> CHAT
  ALERTS --> DB
  DB -- read-only session --> DASH
```

---

## Package Layout

```text
src/
├── shop_scraper/
│   ├── config.py          # Environment-only Settings (SCRAPER_*) & ShopConfig (SHOP_*)
│   ├── schemas.py         # Strict Pydantic records and domain enums
│   ├── clock.py           # Clock protocol, SystemClock, FixedClock
│   ├── backoff.py         # Full-jitter exponential backoff
│   ├── netguard.py        # Loopback bind guard, host allowlist, userinfo rejection
│   ├── logging_setup.py   # Key=value formatting + final-output token redaction
│   ├── localserver.py     # Loopback ephemeral ASGI server context manager
│   ├── db/
│   │   ├── engine.py      # Engine/session factories, SQLite pragmas, insert_ignore
│   │   └── models.py      # ORM models + CHECK/UNIQUE constraints
│   ├── scraper/
│   │   ├── money.py       # Decimal-only currency & price parser
│   │   ├── parse.py       # selectolax HTML snapshot parser
│   │   ├── validate.py    # ProductRecord validation + reject classification
│   │   ├── robots.py      # robots.txt fetch + Crawl-delay evaluation
│   │   ├── source.py      # PageSource protocol, RenderedPage, PageFetchError
│   │   ├── playwright_source.py  # Sync Chromium driver with same-origin route guard
│   │   └── scrape.py      # Multi-attempt retry, backoff, and merge-by-id logic
│   ├── storage/
│   │   ├── ingest.py      # Product upsert, observation dedupe, reject storage
│   │   └── detect.py      # Price/stock/listing change detection
│   ├── export/
│   │   └── csv_export.py  # Append-only + snapshot CSV writers with formula neutralisation
│   ├── alerts/
│   │   ├── rules.py       # Threshold selection, idempotent enqueue, message formatting
│   │   ├── client.py      # Sync httpx chat API client with sanitized error codes
│   │   └── dispatch.py    # Due-alert delivery, retry scheduling, dead-letter, requeue
│   ├── dashboard/
│   │   ├── app.py         # FastAPI app, TrustedHost, CSP/security headers, query guard
│   │   ├── deps.py        # Read-only DB session helper, template rendering, secret redaction
│   │   ├── params.py      # Strict ASCII query/path validation
│   │   ├── sparkline.py   # Pure SVG polyline generator
│   │   ├── routes_*.py    # Runs, products, changes, and alerts routes
│   │   ├── templates/     # Autoescaped Jinja2 templates (no inline JS/CSS)
│   │   └── static/        # Stylesheet, favicon, vendored htmx 2.0.4 + license
│   ├── pipeline/          # Run lock, run orchestration, interval scheduler, offline demo
│   ├── cli.py             # argparse CLI entry point (shop-scraper)
│   └── __main__.py        # python -m shop_scraper entry point
├── demo_shop/             # Self-hosted JS-rendered demo shop + deterministic faults
└── mock_chat/             # In-memory Telegram-style mock chat API
```

---

## Concurrency Model and Run Lock

The codebase uses a **fully synchronous** execution model across Playwright (sync API), SQLAlchemy (sync sessions), `httpx` (sync client), and FastAPI route handlers.

- **Single-writer guarantee:** Every scrape trigger (`run-once`, `IntervalScheduler`, and dashboard `POST /runs/trigger`) acquires an exclusive non-blocking POSIX lock (`fcntl.flock`) on `<SCRAPER_DATA_DIR>/run.lock`.
  - If the lock is held, `run-once` exits `3`, `POST /runs/trigger` returns `409 Conflict`, and the scheduler skips the tick. No second `running` row is created.
  - Because the OS releases `flock` automatically if a process crashes, the next run safely marks any stale `running` rows as `failed` (`interrupted`) immediately after acquiring the lock.
- **SQLite vs PostgreSQL:**
  - SQLite runs with `PRAGMA foreign_keys = ON`, `PRAGMA journal_mode = WAL`, and `PRAGMA busy_timeout = 5000` so the read-only dashboard can serve queries while a write transaction commits.
  - PostgreSQL (`psycopg` 3 driver via the `postgres` extra) uses `SET TRANSACTION READ ONLY` on dashboard sessions and dialect-specific `ON CONFLICT DO NOTHING` via `insert_ignore()`.

---

## Run Lifecycle

1. **Acquire run lock** (`data/run.lock`); exit/return busy immediately if contended.
2. **Recover stale runs** by closing any leftover `running` rows as `failed` / `interrupted`.
3. **Create `runs` row** with `status="running"`.
4. **Check `robots.txt`** via `RobotsGate`; disallow or `5xx`/network failure terminates the run as `failed` before starting Chromium.
5. **Scrape, parse, and validate** for up to `SCRAPER_MAX_ATTEMPTS` passes, merging valid records across passes by `product_id` (valid records win over rejects from earlier passes).
6. **Persist atomically in one transaction:** upsert `products`, insert `observations` (`ON CONFLICT DO NOTHING` on `(product_id, obs_day)`), insert `rejects`, detect and insert `changes` (`ON CONFLICT DO NOTHING` on `(product_id, obs_day, kind)`), and enqueue matching `alerts` (`ON CONFLICT DO NOTHING` on `change_id`), then **commit** before post-commit side effects.
7. **Post-commit side effects (never roll back step 6 data):**
   - Export `observations.csv`, `changes.csv`, and `latest_prices.csv` atomically. Export failures record `error_code="export_failed"` on the run row without mutating stored database rows; CLI `run-once` exits `1`.
   - Dispatch due alerts sequentially within `SCRAPER_ALERT_MAX_WAIT_SECONDS`, committing each alert state transition before the next send or retry sleep. Unexpected dispatch errors roll back only the dispatch session and leave undelivered alerts `pending` for later runs or `shop-scraper alerts dispatch`.
8. **Finalise `runs` row** (`success`, `partial`, or `failed`) with counts and sanitized error details, then release the run lock. If a database error occurs during finalisation (or any unexpected exception occurs after step 6 committed), the error handler attempts to mark the run `status="failed"` with `error_code="unexpected_error"` and CLI `run-once` exits `1`, while the observations, changes, and enqueued alerts committed in step 6 remain in the database. (If even that recovery commit fails, the next run closes the stale `running` row as `failed` / `interrupted` at step 2.)

**Operator recovery after exit `1`:** Inspect the run detail and logs to confirm whether `error_code` is `export_failed`, `unexpected_error`, or a pre-ingest scrape failure (`robots_*`, fetch error), and resolve the underlying cause (such as export directory permissions, a foreign CSV header, disk space, or DB connectivity). When step 6 already committed, you can run `uv run shop-scraper export` and/or `uv run shop-scraper alerts dispatch` directly, or safely re-run `uv run shop-scraper run-once` — re-running the same day is safe and idempotent because `observations`, `changes`, and `alerts` deduplicate on their `UNIQUE` keys, `products` only updates on newly inserted observations, and append-only CSV exports skip already-written IDs.

---

## Database Schema and Constraints

| Table | Primary Key | Uniqueness & Integrity |
|---|---|---|
| `runs` | `id` | `CHECK` constraints on `trigger`, `status`, and non-negative counters; index on `started_at`. |
| `products` | `product_id` | `CHECK` on `currency`, `latest_price_minor >= 1`, `latest_stock`. |
| `observations` | `id` | `UNIQUE(run_id, product_id)`, `UNIQUE(product_id, obs_day)`; `CHECK` on price/currency/stock. |
| `rejects` | `id` | `CHECK` on `reason`; index on `run_id`; `raw` JSON capped at 2000 chars. |
| `changes` | `id` | `UNIQUE(product_id, obs_day, kind)`; `CHECK` on `kind` and stock states; basis-point `pct_change_bp`. |
| `alerts` | `id` | `UNIQUE(change_id)`; `CHECK` on `status` and `attempts >= 0`. |

All timestamps use a custom `UTCDateTime` SQLAlchemy type decorator ensuring timezone-aware UTC round-trips identically on both SQLite and PostgreSQL.

---

## Testability Seams

To keep the default test suite fast (`<= 45 s`), deterministic, and completely offline:

- **`PageSource` protocol:** `PlaywrightSource` renders the real DOM in headless Chromium; unit and multi-day pipeline tests inject stub `PageSource` implementations or `tests/support/fake_render.py`. A browser parity test verifies that parsing the live Chromium DOM equals parsing `fake_render` output.
- **`Clock` protocol:** `SystemClock` for production and `FixedClock(start, step)` for deterministic timestamps in tests and the offline demo.
- **Injected `sleep` and `random.Random`:** Backoff, rate limiting, and alert retry waits never call global `time.sleep` or module-level `random` functions directly.
- **Injected `httpx.Client`:** `RobotsGate` and `ChatClient` accept an `httpx.Client`, allowing Starlette's `TestClient` to exercise real HTTP requests against in-process `demo_shop` and `mock_chat` FastAPI apps without opening sockets.

---

## Dashboard Security Model

The run-history dashboard (`src/shop_scraper/dashboard/`) is designed as a loopback-only operational UI:

- **Read-only queries:** Every GET route reads through a read-only database session (`PRAGMA query_only = ON` on SQLite; `SET TRANSACTION READ ONLY` on PostgreSQL).
- **Strict headers and CSP:** `SecurityHeadersMiddleware` attaches strict CSP (`default-src 'none'`, no inline scripts/styles/eval), `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`, `X-Frame-Options: DENY`, and `Cache-Control: no-store` + `Vary: HX-Request, HX-History-Restore-Request` on HTML responses, including error pages.
- **Trigger protection:** `POST /runs/trigger` enforces `HX-Request: true`, same-origin `Origin`/`Referer` comparison via `hmac.compare_digest`, and `Sec-Fetch-Site` validation before invoking the background run trigger.
- **Display-boundary redaction:** Error messages and run metadata pass through display sanitization so configured secrets or embedded credentials never appear in HTML output.
