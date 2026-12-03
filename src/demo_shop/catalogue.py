"""Deterministic synthetic catalogue builder backed by a seeded Faker instance."""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from typing import Final

from faker import Faker

from demo_shop.words import ADJECTIVES, BRANDS, ITEMS, MATERIALS

DEFAULT_CURRENCY: Final[str] = "EUR"
MIN_PRICE_MINOR: Final[int] = 100
MAX_PRICE_MINOR: Final[int] = 10_000_000
_PRICE_ENDINGS: Final[tuple[int, ...]] = (0, 49, 90, 95, 99)


@dataclass(frozen=True, slots=True)
class CatalogueItem:
    """Base synthetic product definition prior to day-by-day market evolution."""

    id: str
    title: str
    brand: str
    base_price_minor: int
    currency: str
    base_stock_qty: int
    url: str


@lru_cache(maxsize=32)
def build_catalogue(seed: int, size: int = 60) -> tuple[CatalogueItem, ...]:
    """Generate a deterministic tuple of fictional products from a seeded Faker instance."""
    if seed < 0:
        raise ValueError("seed must be >= 0")
    if size < 1:
        raise ValueError("size must be >= 1")

    fake = Faker("en_US")
    fake.seed_instance(seed)

    items: list[CatalogueItem] = []
    used_titles: set[str] = set()

    for idx in range(1, size + 1):
        product_id = f"P{idx:04d}"
        brand = str(fake.random_element(BRANDS))

        title = ""
        for _ in range(32):
            adj = str(fake.random_element(ADJECTIVES))
            mat = str(fake.random_element(MATERIALS))
            noun = str(fake.random_element(ITEMS))
            candidate = f"{adj} {mat} {noun}"
            if candidate not in used_titles:
                title = candidate
                break
        if not title:
            adj = str(fake.random_element(ADJECTIVES))
            mat = str(fake.random_element(MATERIALS))
            noun = str(fake.random_element(ITEMS))
            title = f"{adj} {mat} {noun} {idx}"
        used_titles.add(title)

        # Pick major price tier: ~10% four-digit major amounts so thousands formatting is tested.
        tier = fake.random_int(min=1, max=10)
        if tier == 10:
            major = fake.random_int(min=1000, max=1899)
        elif tier >= 7:
            major = fake.random_int(min=100, max=499)
        else:
            major = fake.random_int(min=12, max=99)
        cents = int(fake.random_element(_PRICE_ENDINGS))
        base_price_minor = max(MIN_PRICE_MINOR, min(MAX_PRICE_MINOR, major * 100 + cents))

        stock_roll = fake.random_int(min=1, max=100)
        if stock_roll <= 15:
            base_stock_qty = 0
        elif stock_roll <= 35:
            base_stock_qty = fake.random_int(min=1, max=5)
        else:
            base_stock_qty = fake.random_int(min=6, max=40)

        items.append(
            CatalogueItem(
                id=product_id,
                title=title,
                brand=brand,
                base_price_minor=base_price_minor,
                currency=DEFAULT_CURRENCY,
                base_stock_qty=base_stock_qty,
                url=f"/product/{product_id}",
            )
        )

    return tuple(items)
