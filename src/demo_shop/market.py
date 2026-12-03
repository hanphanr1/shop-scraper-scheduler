"""Pure day-by-day market evolution and fixed/wall market clock for the demo shop."""

from __future__ import annotations

import hashlib
import random
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, timedelta
from functools import lru_cache
from typing import Any, Final, Literal

from demo_shop.catalogue import MAX_PRICE_MINOR, MIN_PRICE_MINOR, build_catalogue
from shop_scraper.schemas import StockState

MARKET_EPOCH: Final[date] = date(2026, 1, 1)
MAX_MARKET_DAY: Final[int] = 3650


@dataclass(frozen=True, slots=True)
class ShopProduct:
    """One listed product on a specific market day."""

    id: str
    title: str
    brand: str
    price_minor: int
    currency: str
    stock: StockState
    stock_qty: int
    url: str

    def to_api_dict(self, *, omit_price: bool = False) -> dict[str, Any]:
        """Serialize this product into the JSON shape served by /api/products."""
        return {
            "id": self.id,
            "title": self.title,
            "brand": self.brand,
            "price_minor": None if omit_price else self.price_minor,
            "currency": self.currency,
            "stock": self.stock.value,
            "stock_qty": self.stock_qty,
            "url": self.url,
        }


def _validate_market_day(day: int, name: str = "day") -> None:
    if day < 0 or day > MAX_MARKET_DAY:
        raise ValueError(f"{name} must be between 0 and {MAX_MARKET_DAY}")


def market_date(day: int) -> date:
    """Return the calendar date corresponding to market day n (2026-01-01 + n)."""
    _validate_market_day(day)
    return MARKET_EPOCH + timedelta(days=day)


def stock_state_for_qty(stock_qty: int) -> StockState:
    """Map an integer stock quantity to the demo shop's three-state stock enum."""
    if stock_qty <= 0:
        return StockState.OUT_OF_STOCK
    if stock_qty <= 5:
        return StockState.LOW_STOCK
    return StockState.IN_STOCK


def _stable_rng(*parts: object) -> random.Random:
    payload = "|".join(str(part) for part in parts).encode("utf-8")
    digest = hashlib.sha256(payload).digest()
    return random.Random(int.from_bytes(digest[:8], "big"))


def _is_listed_on_day(seed: int, product_id: str, day: int) -> bool:
    rng = _stable_rng(seed, product_id, "lifecycle")
    roll = rng.randint(1, 100)
    if roll <= 8:
        listed_from = rng.randint(1, 4)
        return day >= listed_from
    if roll <= 20:
        delist_start = rng.randint(1, 5)
        delist_span = rng.randint(2, 3)
        return day < delist_start or day >= delist_start + delist_span
    return True


def _step_price(price_minor: int, rng: random.Random) -> int:
    if rng.random() >= 0.25:
        return price_minor
    magnitude_bp = rng.randint(300, 2000)
    sign = 1 if rng.random() < 0.5 else -1
    delta_bp = sign * magnitude_bp
    updated = (price_minor * (10_000 + delta_bp) + 5_000) // 10_000
    if updated == price_minor:
        updated = price_minor + sign
    return max(MIN_PRICE_MINOR, min(MAX_PRICE_MINOR, updated))


def _step_stock_qty(stock_qty: int, rng: random.Random) -> int:
    if rng.random() >= 0.22:
        return stock_qty
    if stock_qty <= 0:
        if rng.random() < 0.45:
            return rng.randint(4, 25)
        return 0
    if stock_qty <= 5:
        pick = rng.random()
        if pick < 0.35:
            return 0
        if pick < 0.70:
            return rng.randint(8, 30)
        return rng.randint(1, 5)
    pick = rng.random()
    if pick < 0.20:
        return 0
    if pick < 0.60:
        return rng.randint(1, 5)
    return rng.randint(6, 40)


@lru_cache(maxsize=64)
def _snapshot_cached(seed: int, size: int, day: int) -> tuple[ShopProduct, ...]:
    base_items = build_catalogue(seed, size)
    listed: list[ShopProduct] = []

    for item in base_items:
        if not _is_listed_on_day(seed, item.id, day):
            continue

        price_minor = item.base_price_minor
        stock_qty = item.base_stock_qty
        for step_day in range(1, day + 1):
            step_rng = _stable_rng(seed, item.id, "day", step_day)
            price_minor = _step_price(price_minor, step_rng)
            stock_qty = _step_stock_qty(stock_qty, step_rng)

        listed.append(
            ShopProduct(
                id=item.id,
                title=item.title,
                brand=item.brand,
                price_minor=price_minor,
                currency=item.currency,
                stock=stock_state_for_qty(stock_qty),
                stock_qty=stock_qty,
                url=item.url,
            )
        )

    return tuple(listed)


def snapshot(seed: int, size: int, day: int) -> list[ShopProduct]:
    """Pure function returning the listed catalogue with price and stock for a market day."""
    if seed < 0:
        raise ValueError("seed must be >= 0")
    if size < 1:
        raise ValueError("size must be >= 1")
    _validate_market_day(day)
    return list(_snapshot_cached(seed, size, day))


class MarketClock:
    """Thread-safe market day clock supporting fixed and wall-time modes."""

    def __init__(
        self,
        *,
        mode: Literal["fixed", "wall"] = "fixed",
        initial_day: int = 0,
        day_seconds: int = 60,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        _validate_market_day(initial_day, name="initial_day")
        if day_seconds < 1:
            raise ValueError("day_seconds must be >= 1")
        self._mode: Literal["fixed", "wall"] = mode
        self._day: int = initial_day
        self._day_seconds: int = day_seconds
        self._monotonic: Callable[[], float] = monotonic
        self._started_at: float = monotonic()
        self._lock = threading.Lock()

    @property
    def mode(self) -> Literal["fixed", "wall"]:
        return self._mode

    def current_day(self) -> int:
        with self._lock:
            if self._mode == "fixed":
                return self._day
            elapsed = max(0.0, self._monotonic() - self._started_at)
            return min(MAX_MARKET_DAY, self._day + int(elapsed // self._day_seconds))

    def set_day(self, day: int) -> None:
        _validate_market_day(day)
        with self._lock:
            self._day = day
            self._started_at = self._monotonic()

    def current_date(self) -> date:
        return market_date(self.current_day())
