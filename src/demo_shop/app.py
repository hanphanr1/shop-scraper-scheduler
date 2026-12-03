"""FastAPI application for the bundled self-hosted demo shop."""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import random
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Final

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from demo_shop.faults import FaultPlan, missing_price_product_id
from demo_shop.market import MarketClock, ShopProduct, market_date, snapshot
from shop_scraper.config import ShopConfig
from shop_scraper.schemas import PRODUCT_ID_PATTERN

MAX_PAGE_LIMIT: Final[int] = 50
MAX_MARKET_DAY: Final[int] = 10_000
MAX_CURSOR_LENGTH: Final[int] = 256

_ASCII_UINT_RE: Final[re.Pattern[str]] = re.compile(r"\A[0-9]+\Z")
_CURSOR_TOKEN_RE: Final[re.Pattern[str]] = re.compile(r"\A[A-Za-z0-9_-]{1,256}\Z")
_PRODUCT_ID_RE: Final[re.Pattern[str]] = re.compile(PRODUCT_ID_PATTERN)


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


def _parse_limit(request: Request, default_limit: int) -> int | None:
    values = request.query_params.getlist("limit")
    if not values:
        return default_limit
    if len(values) > 1:
        return None
    raw = values[0]
    if _ASCII_UINT_RE.match(raw) is None:
        return None
    parsed = int(raw)
    if parsed < 1 or parsed > MAX_PAGE_LIMIT:
        return None
    return parsed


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
    if _ASCII_UINT_RE.match(raw) is None:
        return None
    parsed = int(raw)
    if parsed < 0 or parsed > MAX_MARKET_DAY:
        return None
    return parsed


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
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> FastAPI:
    """Create the self-hosted demo shop FastAPI application."""
    cfg = config if config is not None else ShopConfig()
    app = FastAPI(title="Demo Shop", docs_url=None, redoc_url=None, openapi_url=None)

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

    @app.get("/api/products")
    def list_products(request: Request) -> JSONResponse:
        limit = _parse_limit(request, cfg.page_size)
        if limit is None:
            return _bad_request()

        cursor_ok, cursor = _parse_cursor_param(request)
        if not cursor_ok:
            return _bad_request()

        faults.apply_latency(sleep)
        error_status = faults.check_error()
        if error_status is not None:
            return _fault_response(error_status)

        if cursor is None:
            day = market.current_day()
            offset = 0
            order_seed, missing_price = faults.begin_traversal()
        else:
            day = cursor.day
            offset = cursor.offset
            order_seed = cursor.order_seed
            missing_price = cursor.missing_price

        products = snapshot(cfg.seed, cfg.catalogue_size, day)
        total = len(products)
        if cursor is not None and (offset >= total if total > 0 else offset > 0):
            return _bad_request()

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
