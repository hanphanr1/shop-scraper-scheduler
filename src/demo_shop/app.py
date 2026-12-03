"""FastAPI application for the bundled self-hosted demo shop."""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import logging
import os
import random
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

import uvicorn
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles

from demo_shop.faults import FaultPlan, missing_price_product_id
from demo_shop.market import MarketClock, ShopProduct, market_date, snapshot
from shop_scraper.config import ShopConfig, load_shop_config
from shop_scraper.logging_setup import (
    KeyValueFormatter,
    RedactingFilter,
    RedactingFormatterWrapper,
)
from shop_scraper.netguard import require_loopback_bind
from shop_scraper.schemas import PRODUCT_ID_PATTERN

MAX_PAGE_LIMIT: Final[int] = 50
MAX_MARKET_DAY: Final[int] = 10_000
MAX_CURSOR_LENGTH: Final[int] = 256

_ASCII_UINT_RE: Final[re.Pattern[str]] = re.compile(r"\A[0-9]+\Z")
_CURSOR_TOKEN_RE: Final[re.Pattern[str]] = re.compile(r"\A[A-Za-z0-9_-]{1,256}\Z")
_PRODUCT_ID_RE: Final[re.Pattern[str]] = re.compile(PRODUCT_ID_PATTERN)
_STATIC_DIR: Final[Path] = Path(__file__).resolve().parent / "static"

_ROBOTS_TXT: Final[str] = "User-agent: *\nAllow: /\nCrawl-delay: 1\n"

_SHELL_HTML: Final[str] = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Demo Shop Catalogue</title>
  <link rel="stylesheet" href="/static/styles.css">
  <script src="/static/app.js" defer></script>
</head>
<body>
  <header class="site-header">
    <div class="site-header-inner">
      <a class="site-brand" href="/" id="home-link">Demo Shop</a>
      <p class="site-subtitle">Self-hosted dynamic catalogue</p>
    </div>
  </header>
  <main id="catalogue" class="catalogue-shell" aria-live="polite">
    <section id="catalogue-view" class="catalogue-view">
      <div id="product-grid" class="product-grid"></div>
      <div id="list-status" class="list-status">
        <div id="list-error" class="list-error" hidden>
          <p class="list-error-text">Unable to load catalogue items.</p>
          <button type="button" id="list-retry" class="btn">Retry</button>
        </div>
        <button type="button" id="load-more" class="btn" hidden>Load more</button>
        <div id="scroll-sentinel" class="scroll-sentinel" aria-hidden="true"></div>
      </div>
    </section>
    <section id="detail-view" class="detail-view" hidden></section>
  </main>
</body>
</html>
"""


def _env_allow_container_bind() -> bool:
    raw = os.environ.get("SCRAPER_ALLOW_CONTAINER_BIND", "").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def validate_bind_host(host: str, *, allow_container: bool | None = None) -> str:
    """Validate that the shop bind host is loopback unless container binding is allowed."""
    allowed = _env_allow_container_bind() if allow_container is None else allow_container
    return require_loopback_bind(host, allow_container=allowed)


@dataclass(frozen=True, slots=True)
class _Cursor:
    day: int
    offset: int
    order_seed: int
    missing_price: bool = False


def _bad_request() -> JSONResponse:
    return JSONResponse(status_code=400, content={"error": "bad_request"})


def _not_found() -> JSONResponse:
    return JSONResponse(status_code=404, content={"error": "not_found"})


def _fault_response(status_code: int) -> JSONResponse:
    code = "service_unavailable" if status_code == 503 else "internal_error"
    return JSONResponse(status_code=status_code, content={"error": code})


def _encode_cursor(cursor: _Cursor) -> str:
    payload: dict[str, int] = {"d": cursor.day, "o": cursor.offset, "s": cursor.order_seed}
    if cursor.missing_price:
        payload["m"] = 1
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _decode_cursor(token: str) -> _Cursor | None:
    if len(token) > MAX_CURSOR_LENGTH or _CURSOR_TOKEN_RE.match(token) is None:
        return None
    padding = "=" * ((-len(token)) % 4)
    try:
        raw = base64.urlsafe_b64decode(token + padding)
        parsed = json.loads(raw.decode("utf-8"))
    except (binascii.Error, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return None
    if not isinstance(parsed, dict):
        return None
    keys = set(parsed.keys())
    if keys not in ({"d", "o", "s"}, {"d", "o", "s", "m"}):
        return None

    day = parsed["d"]
    offset = parsed["o"]
    order_seed = parsed["s"]
    if type(day) is not int or type(offset) is not int or type(order_seed) is not int:
        return None
    if day < 0 or day > MAX_MARKET_DAY or offset < 0 or order_seed < 0:
        return None

    missing_price = False
    if "m" in parsed:
        raw_m = parsed["m"]
        if type(raw_m) is not int or raw_m != 1:
            return None
        missing_price = True

    return _Cursor(day=day, offset=offset, order_seed=order_seed, missing_price=missing_price)


_MAX_UINT_PARAM_DIGITS: Final[int] = 10


def _parse_bounded_uint(
    raw: str,
    *,
    min_value: int,
    max_value: int,
    max_digits: int = _MAX_UINT_PARAM_DIGITS,
) -> int | None:
    if not raw or len(raw) > max_digits or _ASCII_UINT_RE.match(raw) is None:
        return None
    parsed = int(raw)
    if parsed < min_value or parsed > max_value:
        return None
    return parsed


def _parse_limit(request: Request, default_limit: int) -> int | None:
    values = request.query_params.getlist("limit")
    if not values:
        return default_limit
    if len(values) > 1:
        return None
    return _parse_bounded_uint(values[0], min_value=1, max_value=MAX_PAGE_LIMIT)


def _parse_cursor_param(request: Request) -> tuple[bool, _Cursor | None]:
    """Return (ok, cursor_or_none). ok=False indicates an invalid cursor query."""
    values = request.query_params.getlist("cursor")
    if not values:
        return True, None
    if len(values) > 1:
        return False, None
    raw = values[0]
    if raw == "":
        return True, None
    decoded = _decode_cursor(raw)
    if decoded is None:
        return False, None
    return True, decoded


def _parse_day_param(request: Request, default_day: int) -> int | None:
    values = request.query_params.getlist("day")
    if not values:
        return default_day
    if len(values) > 1:
        return None
    raw = values[0]
    if raw == "":
        return default_day
    return _parse_bounded_uint(raw, min_value=0, max_value=MAX_MARKET_DAY)


def _order_products(
    products: list[ShopProduct],
    *,
    seed: int,
    day: int,
    order_seed: int,
) -> list[ShopProduct]:
    if order_seed == 0:
        return products
    ordered = list(products)
    digest = hashlib.sha256(f"{seed}|{day}|reorder|{order_seed}".encode()).digest()
    rng = random.Random(int.from_bytes(digest[:8], "big"))
    rng.shuffle(ordered)
    return ordered


def create_app(
    config: ShopConfig | None = None,
    *,
    allow_container: bool | None = None,
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> FastAPI:
    """Create the self-hosted demo shop FastAPI application."""
    cfg = config if config is not None else load_shop_config()
    validate_bind_host(cfg.host, allow_container=allow_container)
    app = FastAPI(
        title="Demo Shop",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        redirect_slashes=False,
    )

    @app.exception_handler(RequestValidationError)
    def handle_request_validation_error(
        request: Request,
        exc: RequestValidationError,
    ) -> JSONResponse:
        _ = (request, exc)
        return _bad_request()

    market = MarketClock(
        mode=cfg.clock,
        initial_day=cfg.day,
        day_seconds=cfg.day_seconds,
        monotonic=monotonic,
    )
    faults = FaultPlan.from_config(cfg)
    app.state.config = cfg
    app.state.market = market
    app.state.faults = faults
    app.mount("/static", StaticFiles(directory=str(_STATIC_DIR)), name="static")

    @app.get("/", response_class=HTMLResponse)
    def index() -> HTMLResponse:
        return HTMLResponse(content=_SHELL_HTML, status_code=200)

    @app.get("/product/{product_id}", response_class=HTMLResponse)
    def product_page(product_id: str) -> HTMLResponse:
        _ = product_id
        return HTMLResponse(content=_SHELL_HTML, status_code=200)

    @app.get("/robots.txt", response_class=PlainTextResponse)
    def robots_txt() -> PlainTextResponse:
        return PlainTextResponse(content=_ROBOTS_TXT, status_code=200)

    @app.get("/healthz")
    def healthz() -> JSONResponse:
        return JSONResponse(
            status_code=200,
            content={"status": "ok", "market_day": market.current_day()},
        )

    @app.get("/api/products")
    def list_products(request: Request) -> JSONResponse:
        limit = _parse_limit(request, cfg.page_size)
        if limit is None:
            return _bad_request()

        cursor_ok, cursor = _parse_cursor_param(request)
        if not cursor_ok:
            return _bad_request()

        if cursor is not None:
            day = cursor.day
            offset = cursor.offset
            products = snapshot(cfg.seed, cfg.catalogue_size, day)
            total = len(products)
            if offset >= total if total > 0 else offset > 0:
                return _bad_request()
        else:
            day = market.current_day()
            offset = 0
            products = snapshot(cfg.seed, cfg.catalogue_size, day)
            total = len(products)

        faults.apply_latency(sleep)
        error_status = faults.check_error()
        if error_status is not None:
            return _fault_response(error_status)

        if cursor is None:
            order_seed, missing_price = faults.begin_traversal()
        else:
            order_seed = cursor.order_seed
            missing_price = cursor.missing_price

        omit_id = missing_price_product_id(cfg.seed, day, products) if missing_price else None
        ordered = _order_products(products, seed=cfg.seed, day=day, order_seed=order_seed)
        page_items = ordered[offset : offset + limit]
        next_offset = offset + len(page_items)
        next_cursor = (
            _encode_cursor(
                _Cursor(
                    day=day,
                    offset=next_offset,
                    order_seed=order_seed,
                    missing_price=missing_price,
                )
            )
            if next_offset < total
            else None
        )

        body: dict[str, Any] = {
            "items": [item.to_api_dict(omit_price=(item.id == omit_id)) for item in page_items],
            "next_cursor": next_cursor,
            "market_day": day,
            "market_date": market_date(day).isoformat(),
            "total": total,
        }
        return JSONResponse(status_code=200, content=body)

    @app.get("/api/products/{product_id}")
    def get_product(product_id: str, request: Request) -> JSONResponse:
        if _PRODUCT_ID_RE.match(product_id) is None:
            return _not_found()
        day = _parse_day_param(request, market.current_day())
        if day is None:
            return _bad_request()

        faults.apply_latency(sleep)
        error_status = faults.check_error()
        if error_status is not None:
            return _fault_response(error_status)

        products = snapshot(cfg.seed, cfg.catalogue_size, day)
        match = next((item for item in products if item.id == product_id), None)
        if match is None:
            return _not_found()

        body = match.to_api_dict()
        body["market_day"] = day
        body["market_date"] = market_date(day).isoformat()
        return JSONResponse(status_code=200, content=body)

    return app


def _install_uvicorn_redaction() -> None:
    """Apply final-output redaction to Uvicorn's effective error and server handlers."""
    redactor = RedactingFilter()
    seen: set[int] = set()
    for logger_name in ("uvicorn", "uvicorn.error", "uvicorn.asgi", ""):
        logger: logging.Logger | None = logging.getLogger(logger_name)
        while logger is not None:
            for handler in logger.handlers:
                handler_id = id(handler)
                if handler_id in seen:
                    continue
                seen.add(handler_id)
                handler.filters = [f for f in handler.filters if not isinstance(f, RedactingFilter)]
                handler.addFilter(redactor)
                current = handler.formatter
                if isinstance(current, (KeyValueFormatter, RedactingFormatterWrapper)):
                    continue
                inner = current if current is not None else logging.Formatter()
                handler.setFormatter(RedactingFormatterWrapper(inner))
            if not logger.propagate:
                break
            logger = logger.parent


def run_shop(
    config: ShopConfig | None = None,
    *,
    allow_container: bool | None = None,
) -> None:
    """Run the demo shop with uvicorn after enforcing the loopback bind guard."""
    cfg = config if config is not None else load_shop_config()
    safe_host = validate_bind_host(cfg.host, allow_container=allow_container)
    app = create_app(cfg, allow_container=allow_container)
    server_config = uvicorn.Config(
        app=app,
        host=safe_host,
        port=cfg.port,
        log_level="info",
        access_log=False,
    )
    _install_uvicorn_redaction()
    uvicorn.Server(server_config).run()
