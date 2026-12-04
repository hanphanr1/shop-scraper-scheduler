# shop-scraper-scheduler

A self-contained, polite, permission-based scheduled web data extraction pipeline for **JavaScript-heavy / dynamic sites**, demonstrated end to end against a bundled self-hosted demo shop with synthetic data and fictional brands.

> JavaScript-rendered catalogue -> polite headless-browser extraction -> Pydantic validation -> SQLite / PostgreSQL storage with idempotent deduplication -> change detection -> spreadsheet-ready CSV exports -> chat alerts with retries and dead-letter handling -> loopback run-history dashboard.

Everything the pipeline talks to ships in this repository:

- **`shop_scraper`** — Playwright Chromium extraction driver, `selectolax` DOM parser, Pydantic v2 validator, SQLAlchemy 2.x storage and change detection, CSV exporters, alert dispatcher, interval scheduler, and FastAPI + htmx run-history dashboard.
- **`demo_shop`** — Self-hosted FastAPI + vanilla JS single-page catalogue with cursor pagination, deterministic seeded market clock, and counter-based fault injection for reproducible testing.
- **`mock_chat`** — Self-hosted in-memory Telegram-style bot API stand-in for testing alert delivery, retries, and dead letters locally.

See also: [Architecture](docs/architecture.md) · [Contributing](CONTRIBUTING.md) · [Changelog](CHANGELOG.md) · [License](LICENSE)

---

## Architecture

```mermaid
flowchart LR
  subgraph triggers[Triggers]
    CLI[CLI run-once]
    SCH[Interval scheduler]
    BTN[Dashboard Run now]
    GHA[Scheduled CI workflow]
  end
  subgraph pipeline[Pipeline - one run, under the run lock]
    ROB[robots.txt gate] --> DRV[Playwright driver<br/>scroll to end marker]
    DRV --> PAR[Parse DOM snapshot]
    PAR --> VAL[Validate - Pydantic]
    VAL --> ING[Store + dedupe]
    ING --> DET[Change detection]
    DET --> EXP[CSV export]
    DET --> ALR[Alert rules + dispatch]
  end
  SHOP[(Demo shop<br/>FastAPI + vanilla JS)]
  CHAT[(Mock chat API)]
  DB[(SQLite / Postgres)]
  CSV[[exports/*.csv]]
  DASH[Run history dashboard]
  CLI --> ROB
  SCH --> ROB
  BTN --> ROB
  GHA --> CLI
  DRV -- HTTP 127.0.0.1 --> SHOP
  VAL -- rejects --> DB
  ING --> DB
  DET --> DB
  EXP --> CSV
  ALR -- HTTP 127.0.0.1 --> CHAT
  ALR --> DB
  DB --> DASH
```

For package boundaries, testability seams, database constraints, and run lifecycle details, see [`docs/architecture.md`](docs/architecture.md).

---

## Quick Start

### Prerequisites

- Python 3.11+ (`.python-version` pins `3.12`)
- [`uv`](https://docs.astral.sh/uv/) (`0.13.12` in CI and Docker)
- Linux or macOS (the cross-process run lock uses `fcntl`)
- Docker Compose (optional, for the multi-service container stack or PostgreSQL integration tests)

### 1. Install locked dependencies

```bash
uv sync --frozen
```

Check whether the pinned Chromium build for `playwright==1.65.3` is already present without downloading:

```bash
uv run playwright install --dry-run chromium
```

On a fresh environment where Chromium is not yet installed, install it once:

```bash
uv run playwright install --with-deps chromium
```

### 2. Run the self-contained offline demo

Runs a 9-step deterministic scenario against an in-process demo shop and mock chat server on `127.0.0.1` using real headless Chromium and a temporary SQLite database (`uv run shop-scraper demo-offline`):

```bash
make demo-offline
```

### 3. Run individual commands locally

```bash
# Single scrape against an ephemeral bundled demo shop
uv run shop-scraper run-once --with-demo-shop

# Run the bundled demo shop (http://127.0.0.1:8611)
uv run shop-scraper shop

# Run the mock chat server (http://127.0.0.1:8612) — requires a bot token
SCRAPER_CHAT_BOT_TOKEN=local-demo-token-change-me uv run shop-scraper chat

# Run the interval scheduler + run-history dashboard (http://127.0.0.1:8610)
uv run shop-scraper serve --interval-seconds 120

# Initialise database tables explicitly or trigger exports / alerts manually
uv run shop-scraper init-db
uv run shop-scraper export
uv run shop-scraper alerts dispatch
uv run shop-scraper alerts requeue-dead
```

> **Note for local alerts:** Any separately launched scraper or alert dispatcher (`run-once`, `serve`, or `alerts dispatch`) must use the **same** `SCRAPER_CHAT_BOT_TOKEN` value as the mock chat server, together with `SCRAPER_CHAT_BASE_URL=http://127.0.0.1:8612` and a synthetic `SCRAPER_CHAT_ID` (for example `local-demo-chat`).

### 4. Run with Docker Compose (PostgreSQL + dashboard + demo shop + mock chat)

```bash
make up     # Build image and start all services on 127.0.0.1
make demo   # Wait for health, run one scrape, copy CSVs to ./exports/, print URLs
make down   # Stop and remove containers
```

### 5. Run quality gates and tests

```bash
make check             # ruff lint + format check, mypy strict on src, default offline test suite
make lint              # uv run ruff check . && uv run ruff format --check .
make format            # uv run ruff format . && uv run ruff check --fix .
make typecheck         # uv run mypy src
make test              # uv run pytest -q -n auto -m "not browser and not integration"
make e2e               # uv run pytest -q -m browser -p no:xdist
make test-integration  # Requires Docker: start Compose Postgres and run -m integration
make screenshots       # Capture dashboard and demo-shop screenshots
scripts/check_commits.sh main..HEAD
```

---

## Demo Output

`make demo-offline` executes a 9-step deterministic verification against the bundled demo shop and mock chat API: baseline day 0 ingest, day 1 ground-truth change detection and alerts, day 2 error-burst + latency recovery with in-page retries, day 3 transient missing-price + reorder retry, day 4 alert retries and dead-letter transition, idempotent day 4 re-run, day 5 persistent missing-price partial run followed by a clean recovery run, concurrent lock rejection, and CSV-to-DB row parity. Running it twice in a row produces byte-identical summaries.

Captured verbatim in [`docs/demo-output.txt`](docs/demo-output.txt) from `make demo-offline`:

```text
Offline Demo Summary (seed=20260101, catalogue=60)
Step | Scenario           | Day | Status   | Att | Retry | Ins | Rej | Chg | Sent | Dead | Notes
-----+--------------------+-----+----------+-----+-------+-----+-----+-----+------+------+-----------------------------------
1    | day0-baseline      | 0   | success  | 1   | 0     | 52  | 0   | 52  | 0    | 0    | baseline new_product, 0 alerts
2    | day1-changes       | 1   | success  | 1   | 0     | 52  | 0   | 18  | 6    | 0    | ground-truth + alerts delivered
3    | day2-fault-burst   | 2   | success  | 1   | 1     | 51  | 0   | 17  | 4    | 0    | recovered via in-page retry
4    | day3-reorder-retry | 3   | success  | 2   | 0     | 56  | 0   | 16  | 3    | 0    | merged clean in 2 attempts
5    | day4-chat-faults   | 4   | success  | 1   | 0     | 57  | 0   | 22  | 2    | 1    | retried->sent + 1 dead-letter
6    | day4-idempotent    | 4   | success  | 1   | 0     | 0   | 0   | 0   | 0    | 0    | 0 new rows/export bytes
7    | day5-partial       | 5   | partial  | 2   | 0     | 55  | 1   | 21  | 9    | 0    | 1 missing_price reject, 0 removals
7    | day5-recovery      | 5   | success  | 1   | 0     | 1   | 0   | 2   | 1    | 0    | 1 missing product + removals
8    | lock-busy-check    | -   | refused  | 0   | 0     | 0   | 0   | 0   | 0    | 0    | concurrent run blocked by flock
9    | csv-parity-check   | -   | verified | 0   | 0     | 0   | 0   | 0   | 0    | 0    | obs=324 chg=148 latest=60

Totals: runs=8 products=60 observations=324 changes=148 alerts_sent=25 alerts_dead=1
CSV parity: observations.csv=324 changes.csv=148 latest_prices.csv=60 lock_refused=yes
Result: PASS (all 9 AC24 checks verified)
```

---

## Screenshots

Generated reproducibly from a real offline demo run via `make screenshots` at `1280x800` into `docs/screenshots/`:

### Run History Dashboard

![Run history list showing success and partial demo runs](docs/screenshots/runs.png)

### Run Detail (Partial Run with Reject and Changes)

![Run detail view with counts, missing_price reject, and detected changes](docs/screenshots/run-detail.png)

### Products Catalogue with SVG Sparklines

![Products list with server-rendered SVG price sparklines](docs/screenshots/products.png)

### Product Detail and Price History

![Product detail page showing multi-day price history table and sparkline](docs/screenshots/product-detail.png)

### Changes Feed

![Changes feed displaying price changes, stock transitions, and removals](docs/screenshots/changes.png)

### Alerts Delivery and Dead-Letter Status

![Alerts page showing sent alerts with retry counts and dead-letter status](docs/screenshots/alerts.png)

### Bundled Self-Hosted Demo Shop

![Bundled self-hosted JavaScript-rendered demo shop catalogue](docs/screenshots/demo-shop.png)

---

## Configuration

All settings are read **strictly from environment variables**. The application never auto-loads `.env` files. Copy or inspect [`.env.example`](.env.example) for a complete placeholder reference and export variables through your shell, process manager, or container runtime.

### Scraper, Storage, Alerts, Scheduler, and Dashboard (`SCRAPER_*`)

| Variable | Default | Description |
|---|---|---|
| `SCRAPER_DATABASE_URL` | `sqlite:///data/shop_scraper.db` | SQLAlchemy database URL (SQLite default; `postgresql+psycopg://…` with the `postgres` extra). |
| `SCRAPER_DATA_DIR` | `data` | Local directory for SQLite data and the `run.lock` file. |
| `SCRAPER_EXPORT_DIR` | `exports` | Output directory for `observations.csv`, `changes.csv`, and `latest_prices.csv`. |
| `SCRAPER_LOG_LEVEL` | `INFO` | Root log level (`DEBUG`, `INFO`, `WARNING`, `ERROR`, `CRITICAL`). |
| `SCRAPER_TARGET_URL` | `http://127.0.0.1:8611/` | Catalogue URL to extract; host must be in `SCRAPER_ALLOWED_TARGET_HOSTS` and carry no embedded credentials. |
| `SCRAPER_ALLOWED_TARGET_HOSTS` | `127.0.0.1,localhost` | Comma-separated host allowlist for `SCRAPER_TARGET_URL`. |
| `SCRAPER_USER_AGENT` | `shop-scraper-scheduler/0.1 (+https://example.com/bot)` | Transparent `User-Agent` sent on `robots.txt` and browser requests. |
| `SCRAPER_MIN_INTERVAL_SECONDS` | `1.0` | Minimum delay (seconds) between navigation attempts; raised automatically if `robots.txt` sets a larger `Crawl-delay`. |
| `SCRAPER_SCROLL_PAUSE_MS` | `250` | Pause (ms) between scroll / `#load-more` steps during a pass. |
| `SCRAPER_ROBOTS_TIMEOUT_SECONDS` | `5.0` | HTTP timeout (seconds) when fetching `robots.txt`. |
| `SCRAPER_NAV_TIMEOUT_SECONDS` | `15.0` | Playwright page navigation timeout (seconds). |
| `SCRAPER_ELEMENT_TIMEOUT_SECONDS` | `5.0` | Wait timeout (seconds) for initial cards and stall detection. |
| `SCRAPER_PASS_TIMEOUT_SECONDS` | `60.0` | Total time budget (seconds) for a single browser pass. |
| `SCRAPER_INPAGE_RETRIES` | `3` | Maximum `#list-retry` clicks inside a single browser pass. |
| `SCRAPER_MAX_ATTEMPTS` | `4` | Maximum scraping passes per run before settling on `partial` or `failed`. |
| `SCRAPER_BACKOFF_BASE_SECONDS` | `0.5` | Base delay (seconds) for full-jitter exponential backoff between passes. |
| `SCRAPER_BACKOFF_CAP_SECONDS` | `8.0` | Maximum backoff delay (seconds) between passes (`>=` base). |
| `SCRAPER_CHAT_BASE_URL` | _(unset)_ | Base URL for the chat API (e.g. `http://127.0.0.1:8612`); must be set with token and chat ID to enable alerts. |
| `SCRAPER_CHAT_BOT_TOKEN` | _(unset)_ | Bot token stored as `SecretStr` (never logged, rendered, or exposed in `repr`). |
| `SCRAPER_CHAT_ID` | _(unset)_ | Destination chat identifier for alert messages. |
| `SCRAPER_ALLOWED_CHAT_HOSTS` | `127.0.0.1,localhost` | Comma-separated host allowlist for `SCRAPER_CHAT_BASE_URL`. |
| `SCRAPER_ALERT_PRICE_DROP_PCT` | `10.0` | Minimum percentage drop on `price_down` changes to trigger an alert (blank disables). |
| `SCRAPER_ALERT_PRICE_RISE_PCT` | _(unset)_ | Minimum percentage rise on `price_up` changes to trigger an alert (unset disables). |
| `SCRAPER_ALERT_KINDS` | `back_in_stock` | Comma-separated non-price change kinds to alert on (`back_in_stock`, `out_of_stock`, `new_product`, `removed_product`). |
| `SCRAPER_ALERT_TIMEOUT_SECONDS` | `5.0` | HTTP timeout (seconds) per alert delivery request. |
| `SCRAPER_ALERT_MAX_ATTEMPTS` | `5` | Maximum delivery attempts before an alert transitions to `dead`. |
| `SCRAPER_ALERT_BACKOFF_BASE_SECONDS` | `1.0` | Base delay (seconds) for alert retry backoff. |
| `SCRAPER_ALERT_BACKOFF_CAP_SECONDS` | `60.0` | Maximum delay (seconds) for alert retry backoff (`>=` base). |
| `SCRAPER_ALERT_MAX_WAIT_SECONDS` | `30.0` | Maximum time budget (seconds) spent waiting for alert retries within one run. |
| `SCRAPER_INTERVAL_SECONDS` | `1800` | Scheduler interval in seconds (minimum `10`). |
| `SCRAPER_DASHBOARD_HOST` | `127.0.0.1` | Bind host for the run-history dashboard. |
| `SCRAPER_DASHBOARD_PORT` | `8610` | Bind port for the run-history dashboard. |
| `SCRAPER_DASHBOARD_ALLOWED_HOSTS` | `127.0.0.1,localhost` | `TrustedHostMiddleware` allowlist for dashboard HTTP `Host` headers. |
| `SCRAPER_CHAT_HOST` | `127.0.0.1` | Bind host for the bundled mock chat server (`shop-scraper chat`). |
| `SCRAPER_CHAT_PORT` | `8612` | Bind port for the bundled mock chat server. |
| `SCRAPER_ALLOW_CONTAINER_BIND` | `0` (`false`) | Set to `1` only inside container images to permit binding non-loopback interfaces (e.g. `0.0.0.0`). |

### Bundled Demo Shop (`SHOP_*`)

| Variable | Default | Description |
|---|---|---|
| `SHOP_HOST` | `127.0.0.1` | Bind host for `shop-scraper shop`. |
| `SHOP_PORT` | `8611` | Bind port for `shop-scraper shop`. |
| `SHOP_SEED` | `20260101` | Deterministic seed for Faker and market price/stock walks. |
| `SHOP_CATALOGUE_SIZE` | `60` | Number of synthetic products generated (`1..1000`). |
| `SHOP_PAGE_SIZE` | `12` | Default `/api/products` page size (`1..50`). |
| `SHOP_CLOCK` | `fixed` | Market clock mode: `fixed` (uses `SHOP_DAY`) or `wall` (advances every `SHOP_DAY_SECONDS`). |
| `SHOP_DAY` | `0` | Market day index when `SHOP_CLOCK=fixed` (market date = `2026-01-01 + day`). |
| `SHOP_DAY_SECONDS` | `60` | Elapsed wall-clock seconds per simulated market day when `SHOP_CLOCK=wall`. |
| `SHOP_FAULT_LATENCY_MS` | `0` | Fixed artificial delay (ms) added to each `/api/products` response. |
| `SHOP_FAULT_ERROR_BURST` | `0` | Number of initial API calls that fail (alternating HTTP 503 / 500). |
| `SHOP_FAULT_ERROR_EVERY` | `0` | When `> 0`, fail every *k*-th API call (alternating HTTP 503 / 500). |
| `SHOP_FAULT_MISSING_PRICE_LOADS` | `0` | Number of traversals where one seeded product omits `price_minor` (`-1` = always). |
| `SHOP_FAULT_REORDER` | `0` (`false`) | When `1`, vary item ordering across traversals while preserving full pagination. |

---

## Scheduling

Every trigger goes through the same `fcntl.flock` lock file (`<SCRAPER_DATA_DIR>/run.lock`), preventing overlapping writes even when mixing `serve`, dashboard manual triggers, and `cron`.

### 1. Built-in interval scheduler + dashboard (`serve`)

```bash
uv run shop-scraper serve --interval-seconds 120
```

- Runs one scrape on start, then repeats every interval measured start-to-start.
- Skips ticks that overlap an active run and logs exceptions without terminating the loop.
- Stops cleanly on `SIGINT` / `SIGTERM`.
- Pass `--no-scheduler` to run the read-only dashboard (with manual "Run now") without periodic ticks.

### 2. Cron (`run-once`)

`shop-scraper run-once` returns explicit exit codes for automation and monitoring:

| Exit code | Meaning |
|---|---|
| `0` | `success` — complete scrape with zero rejects and successful export |
| `1` | `failed` — scrape produced no valid records (e.g. robots disallow or persistent fetch failure), **or** CSV export failed (`error_code=export_failed`) after ingest committed, **or** an unexpected database/finalisation error occurred after ingest committed (`error_code=unexpected_error`; committed observations, changes, and queued alerts remain in the DB) |
| `2` | Usage or configuration error (e.g. disallowed target host) |
| `3` | Run lock busy — another run is already active |
| `4` | `partial` — valid records stored, but pass was incomplete or contained rejects (and export succeeded) |

Example crontab entry (runs every 30 minutes; creates `logs/` on first run):

```cron
*/30 * * * * cd /opt/shop-scraper-scheduler && mkdir -p logs && uv run shop-scraper run-once >> logs/cron.log 2>&1
```

### 3. Scheduled CI workflow

[`.github/workflows/scheduled-scrape.yml`](.github/workflows/scheduled-scrape.yml) runs on a `schedule` trigger (`17 */6 * * *`) and supports manual runs via `workflow_dispatch`. It runs with `permissions: contents: read`, executes `uv run shop-scraper run-once --with-demo-shop`, and uploads `exports/*.csv` as a 14-day workflow artifact. It contains no external target URL. Note that GitHub Actions automatically disables scheduled workflows after prolonged repository inactivity; trigger `workflow_dispatch` to run on demand.

---

## Exports

After every run with stored data (or via `uv run shop-scraper export`), three spreadsheet-ready CSV files are written to `SCRAPER_EXPORT_DIR` (`exports/` by default):

- **Encoding & formatting:** UTF-8 without BOM, comma delimiter, `\n` (LF) line endings, RFC 4180 quoting, ISO-8601 dates (`YYYY-MM-DD`), UTC timestamps (`YYYY-MM-DDTHH:MM:SSZ`), and plain two-decimal price strings (`19.99`).
- **Formula neutralisation:** Text cells starting with `=`, `+`, `-`, `@`, tab, or CR (including after leading whitespace for formula trigger characters) are prefixed with `'` so spreadsheets never evaluate scraped text as formulas.
- **Atomic & idempotent writes:** Append-only files read existing integer IDs, append only absent rows in ascending ID order, and replace the file atomically via a same-directory temp file + `fsync` + `os.replace`. Re-exporting unchanged data leaves all three files byte-identical, and any existing file with an unexpected header is refused (`ExportError` / `export_failed`) rather than overwritten.

| File | Mode | Key | Columns |
|---|---|---|---|
| `observations.csv` | Append-only | `observation_id` | `observation_id, run_id, obs_day, observed_at, product_id, title, brand, price_minor, price, currency, stock, url` |
| `changes.csv` | Append-only | `change_id` | `change_id, run_id, obs_day, detected_at, product_id, title, kind, old_price_minor, new_price_minor, pct_change, old_stock, new_stock` |
| `latest_prices.csv` | Snapshot (rewritten) | `product_id` (sorted) | `product_id, title, brand, price_minor, price, currency, stock, active, last_seen_day, url` |

---

## Alerts

Alerts are disabled by default and activate only when `SCRAPER_CHAT_BASE_URL`, `SCRAPER_CHAT_BOT_TOKEN`, and `SCRAPER_CHAT_ID` are all set and the chat host appears in `SCRAPER_ALLOWED_CHAT_HOSTS`.

- **Rules:** Enqueue on `price_down` when `|pct_change_bp| >= SCRAPER_ALERT_PRICE_DROP_PCT * 100` (default `10%`), optionally on `price_up` when `SCRAPER_ALERT_PRICE_RISE_PCT` is set, and on non-price change kinds listed in `SCRAPER_ALERT_KINDS` (default `back_in_stock`).
- **Deduplication:** Matching changes insert a `pending` alert row in the same database transaction using `ON CONFLICT DO NOTHING` on `UNIQUE(change_id)`, guaranteeing at most one alert row per change.
- **Message format:** Plain text (no markup mode), truncated cleanly to at most 4096 characters, e.g.:
  `Price drop: Trailhead Merino Beanie (Northwind Gear) 19.99 -> 16.99 EUR (-15.0%) http://127.0.0.1:8611/product/P0001`
- **Retries & dead letters:** `dispatch_due` sends due alerts sequentially with `SCRAPER_ALERT_TIMEOUT_SECONDS`. Timeouts, connection errors, HTTP 5xx, and HTTP 429 (honouring `retry_after` up to 60 s) reschedule with full-jitter exponential backoff up to `SCRAPER_ALERT_MAX_ATTEMPTS`, then transition to `dead`. Permanent 4xx responses (`400`/`401`/`403`/`404`) or `ok:false` transition to `dead` immediately.
- **CLI recovery:** Run `uv run shop-scraper alerts dispatch` to flush pending alerts outside a scrape run, or `uv run shop-scraper alerts requeue-dead` to reset `dead` alerts back to `pending` with zero attempts.
- **Local testing sink:** Start the bundled mock chat API with `SCRAPER_CHAT_BOT_TOKEN=local-demo-token-change-me uv run shop-scraper chat` (`POST /bot{token}/sendMessage`, `GET /bot{token}/getMe`, `GET /bot{token}/messages`, `GET /healthz`), passing the same token to the scraper/dispatcher.

---

## Security

- **Loopback-only by default:** The dashboard (`8610`), demo shop (`8611`), and mock chat server (`8612`) bind strictly to `127.0.0.1` and refuse non-loopback hosts unless `SCRAPER_ALLOW_CONTAINER_BIND=1` is set inside a container image. Even in [`docker-compose.yml`](docker-compose.yml), every published host port is bound to `127.0.0.1:<port>:<port>`.
- **Host allowlists & same-origin isolation:** Both `SCRAPER_TARGET_URL` and `SCRAPER_CHAT_BASE_URL` are validated against explicit host allowlists and reject embedded URL credentials (`user:pass@`). The Playwright context aborts any request whose origin differs from the target origin.
- **Dashboard HTTP hardening:**
  - `TrustedHostMiddleware` enforces `SCRAPER_DASHBOARD_ALLOWED_HOSTS` (unknown `Host` -> HTTP `400`).
  - Every response (including errors) sets `Content-Security-Policy: default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'`, `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`, and `X-Frame-Options: DENY`. HTML responses additionally send `Cache-Control: no-store` and `Vary: HX-Request, HX-History-Restore-Request`.
  - Jinja2 autoescaping is enabled across all templates with no inline `<script>`, `<style>`, `style=`, or `on*=` attributes. `htmx` 2.0.4 is vendored locally with pinned SHA-256 subresource integrity (`e209dda5c8235479f3166defc7750e1dbcd5a5c1808b7792fc2e6733768fb447`), `allowEval:false`, and `includeIndicatorStyles:false`.
  - Query parameters are validated from raw UTF-8 strings with ASCII-only rules (invalid/oversized/repeated -> `422`); path IDs outside valid bounds or missing -> `404`; dashboard database sessions are read-only.
  - `POST /runs/trigger` rejects `GET` (`405`), requires `HX-Request: true`, same-origin `Origin` (or `Referer`), and `Sec-Fetch-Site` in `{same-origin, absent}` (`403` otherwise), and returns `409` when the run lock is busy.
- **Secret hygiene:** `SCRAPER_CHAT_BOT_TOKEN` is a Pydantic `SecretStr` (`repr=False`), credential-capable URLs/DSNs are excluded from `repr`, validation errors are sanitized via `ConfigError`, tokens are compared with `hmac.compare_digest`, final formatted logs and tracebacks redact `/bot<token>/` across application and Uvicorn handlers, and `httpx` request logging stays at `WARNING`.
- **Container & CI hardening:** Containers run as non-root users (`pwuser`, `postgres`) with pinned image tags (no `latest`), `cap_drop: [ALL]`, `no-new-privileges:true`, and `init: true`. GitHub Actions workflows run with `permissions: contents: read`, `persist-credentials: false`, and every action pinned to a 40-character commit SHA.

---

## Limitations

- **Bundled demo shop & DOM contract:** Built and documented for the bundled demo shop. Scraping another site requires explicit operator opt-in in `SCRAPER_ALLOWED_TARGET_HOSTS`, permission from the site owner, and alignment with the target's DOM structure.
- **Single-target, single-writer design:** One target per database, one active run at a time (enforced by the run lock), and one browser page at a time.
- **Post-ingest failures and exit code `1`:** Ingest, change detection, and alert enqueueing commit in one database transaction before CSV export, alert dispatch, and final run-row update. Consequently, a CSV export failure (`error_code=export_failed`) exits `1` even though the scraped rows remain committed (and the run row retains its `success`/`partial` status), and a database error during finalisation can mark the run `failed` (`error_code=unexpected_error`) while committed observations, changes, and queued alerts remain in the database. Before re-running after exit `1`, inspect the run detail and logs to fix the root cause (e.g. export directory permissions, foreign CSV header, disk space, or database error); then run `uv run shop-scraper export` / `uv run shop-scraper alerts dispatch` or safely re-run `uv run shop-scraper run-once` (re-running is idempotent via `UNIQUE(product_id, obs_day)`, `UNIQUE(product_id, obs_day, kind)`, `UNIQUE(change_id)`, and append-only CSV ID deduplication).
- **Database reset with existing append-only CSVs:** `observations.csv` and `changes.csv` are append-only and skip database rows whose `observation_id` or `change_id` already appear in the CSV file. If you reset or recreate the database while leaving old CSV files in `SCRAPER_EXPORT_DIR`, new rows that reuse those integer IDs will be skipped silently. **Clear or move the export folder whenever you reset the database.**
- **At-least-once alert delivery on the wire:** The database enforces at most one alert row per change (`UNIQUE(change_id)`), but a crash between a successful HTTP delivery to the chat API and the subsequent database commit can resend one message on the next dispatch pass.
- **Mock chat API scope:** `mock_chat` implements only the Telegram-style endpoints exercised by this pipeline (`sendMessage`, `getMe`, `messages`, `healthz`).
- **Scheduled CI baseline:** `.github/workflows/scheduled-scrape.yml` starts from an empty database on every run, so its uploaded CSV artifact always reflects a single baseline day rather than multi-day diffs.
- **Out-of-order observations:** Observations arriving for an older `obs_day` than a product's latest stored day are saved without retroactively rewriting later change history.
- **No schema migrations or dashboard login:** Database tables are created with SQLAlchemy `create_all` (no Alembic migrations). The dashboard has no authentication and must remain bound to loopback (`127.0.0.1`).
- **POSIX run lock:** Cross-process locking uses `fcntl.flock` (Linux and macOS; Windows is not supported for locking).

---

## Responsible Use

`shop-scraper-scheduler` is built for **polite, permission-based extraction** from the bundled self-hosted demo shop and from JavaScript-heavy / dynamic sites that you own or have explicit permission to scrape.

- It always sends a transparent, identifiable `User-Agent` and never disguises client identity.
- It fetches and evaluates `robots.txt` before starting the browser, honours `Disallow` rules and `Crawl-delay`, and enforces a minimum interval and scroll pause on every run.
- It restricts browser requests to the target origin and blocks non-loopback targets unless explicitly added to `SCRAPER_ALLOWED_TARGET_HOSTS`.
- All bundled fixtures, demo products, brands, and documentation examples use synthetic data and reserved domains (`127.0.0.1`, `localhost`, `example.com`, `.test`, `.invalid`).

---

## License

MIT — see [`LICENSE`](LICENSE).
