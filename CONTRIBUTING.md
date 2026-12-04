# Contributing to shop-scraper-scheduler

Thank you for contributing to `shop-scraper-scheduler`. This guide covers local environment setup, quality gates, test markers, wording rules, and commit conventions.

---

## Development Setup

### Requirements

- Python 3.11 or 3.12 (`.python-version` pins `3.12`)
- [`uv`](https://docs.astral.sh/uv/) (`0.13.12` in CI and Docker)
- Linux or macOS (for `fcntl` run locking)
- Optional: Docker Compose (for PostgreSQL integration tests and full container stack smoke runs)

### Install Dependencies

```bash
uv sync --frozen
```

Always use `--frozen` so `uv.lock` remains deterministic unless a dependency change is intentionally requested.

### Playwright Chromium

The project pins `playwright==1.65.3` so tests and containers share a single Chromium build. Before downloading anything, check whether Chromium is already installed on your machine:

```bash
uv run playwright install --dry-run chromium
```

If it is not installed yet on a fresh machine, install Chromium once:

```bash
uv run playwright install --with-deps chromium
```

---

## Quality Gates

Every change should pass the full local gate before opening a pull request:

```bash
make check
```

`make check` runs:

1. **`make lint`** — `uv run ruff check . && uv run ruff format --check .` (auto-fix with `make format`).
2. **`make typecheck`** — `uv run mypy src` (strict mode with the Pydantic plugin).
3. **`make test`** — `uv run pytest -q -n auto -m "not browser and not integration"`.

The default test suite runs completely offline (`pytest-socket` blocks non-loopback sockets via `--disable-socket --allow-hosts=127.0.0.1,::1 --allow-unix-socket`) and enforces a session runtime budget of 45 seconds (`SUITE_BUDGET_SECONDS`).

---

## Test Markers and Suites

| Suite | Command | Marker | Notes |
|---|---|---|---|
| Default offline unit/API/static suite | `make test` | `not browser and not integration` | Parallel (`-n auto`), no browser, no external network, `<= 45 s`. |
| Real headless Chromium end-to-end | `make e2e` | `browser` | Runs serially (`-p no:xdist`) against in-process loopback apps. |
| Offline 9-step deterministic demo | `make demo-offline` | — | Runs real headless Chromium; running twice in a row must print byte-identical summaries. |
| PostgreSQL integration suite | `make test-integration` | `integration` | Starts Compose `postgres` (`postgres:17.12-alpine`) and exports `TEST_POSTGRES_URL`. Skipped automatically when `TEST_POSTGRES_URL` is unset. |
| Documentation checks | `uv run pytest -q tests/docs` | — | Verifies README sections, configuration table completeness, Makefile targets, links, and wording compliance. |

When writing new tests:

- Prefer deterministic clocks (`FixedClock`), seeded `random.Random` instances, and injected `sleep` / `httpx.Client` / `PageSource` seams over real wall-clock sleeps or external calls.
- Never make live requests to third-party sites. Use in-process FastAPI apps (`TestClient` or `serve_in_thread` on `127.0.0.1:0`) and reserved domains (`127.0.0.1`, `localhost`, `example.com`, `.test`, `.invalid`).
- For database integration fixtures, isolate each test run in its own schema or database and drop only that isolated scope.

---

## Wording and Hygiene Policy

`shop-scraper-scheduler` is positioned strictly as a **polite, permission-based extraction scheduler for JavaScript-heavy / dynamic sites**, demonstrated against the bundled self-hosted demo shop.

All tracked text files and commit messages are checked automatically by [`tests/test_wording.py`](tests/test_wording.py) and [`scripts/check_commits.sh`](scripts/check_commits.sh):

- **Polite framing only:** Describe scraping strictly as polite, permission-based extraction on sites you own or are permitted to access. Access-control circumvention or identity-hiding terminology is forbidden across code, comments, templates, docs, and commits.
- **Synthetic data only:** Use fictional brand names (pinned in `src/demo_shop/words.py`) and synthetic fixtures generated from a fixed Faker seed. Never include real brands, trademarks, or logos.
- **No environment or private metadata leaks:** Never include personal home directory paths, non-loopback IPv4 addresses (other than `127.0.0.1` and `0.0.0.0`), unapproved external URLs, or automated attribution trailers.
- **No real secrets or `.env` files:** Never commit secrets, tokens, or real `.env` files. Only placeholder values belong in [`.env.example`](.env.example).

Run the commit wording check against your branch before submitting:

```bash
scripts/check_commits.sh main..HEAD
```

---

## Security Hygiene for Contributors

- Keep all servers bound to `127.0.0.1` by default; guard non-loopback binds with `require_loopback_bind`.
- Wrap secrets in `SecretStr`, mark credential-bearing URLs/DSNs with `Field(repr=False)`, and sanitize validation errors so raw secret inputs are never echoed.
- Apply final-output redaction to logs and tracebacks, compare tokens with `hmac.compare_digest`, and never store credential-bearing URLs or tokens in database rows, HTML responses, or CSV files.
- Keep dashboard templates free of inline `<script>`, `<style>`, `style=`, `on*=`, and `|safe` on data, and verify strict CSP compliance via `make e2e`.

---

## Commit Style

Use concise [Conventional Commits](https://github.com/conventional-commits/conventionalcommits.org) (`feat(scope): …`, `fix(scope): …`, `docs(scope): …`, `test(scope): …`, `chore(scope): …`, `ci(scope): …`) with atomic commits per logical change and no bot trailers.
