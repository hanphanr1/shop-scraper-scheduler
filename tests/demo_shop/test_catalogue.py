"""Tests for fictional word lists and deterministic demo-shop catalogue generation."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from dataclasses import asdict
from pathlib import Path

import pytest

from demo_shop.catalogue import CatalogueItem, build_catalogue
from demo_shop.words import ADJECTIVES, BRANDS, ITEMS, MATERIALS
from shop_scraper.schemas import PRODUCT_ID_PATTERN

EXPECTED_BRANDS: tuple[str, ...] = (
    "Northwind Gear",
    "Bluefern Supply",
    "Cinderpeak Goods",
    "Alderbrook Craft",
    "Stoneharbor Works",
    "Copperleaf Co.",
    "Mistvale Outfitters",
    "Sunridge Workshop",
    "Pinehollow Makers",
    "Frostbrook Field",
    "Silvercreek Studio",
    "Bramblewood Supply",
)

FIXTURE_PATH = (
    Path(__file__).resolve().parents[1] / "fixtures" / "catalogue" / "catalogue_seed.json"
)


def test_brand_list_is_pinned_and_word_lists_are_clean() -> None:
    assert BRANDS == EXPECTED_BRANDS
    assert len(BRANDS) == 12
    assert len(set(BRANDS)) == 12
    for pool in (ADJECTIVES, MATERIALS, ITEMS):
        assert len(pool) >= 12
        assert len(set(pool)) == len(pool)
        assert all(isinstance(word, str) and word.strip() == word and word for word in pool)


def test_build_catalogue_fields_and_boundaries() -> None:
    items = build_catalogue(seed=20260101, size=60)
    assert len(items) == 60
    id_re = re.compile(PRODUCT_ID_PATTERN)

    seen_ids: set[str] = set()
    seen_titles: set[str] = set()
    has_four_digit_major = False

    for idx, item in enumerate(items, start=1):
        assert isinstance(item, CatalogueItem)
        expected_id = f"P{idx:04d}"
        assert item.id == expected_id
        assert id_re.match(item.id)
        assert item.brand in BRANDS
        assert 1 <= len(item.title) <= 200
        assert 100 <= item.base_price_minor <= 10_000_000
        assert item.currency == "EUR"
        assert item.base_stock_qty >= 0
        assert item.url == f"/product/{expected_id}"
        seen_ids.add(item.id)
        seen_titles.add(item.title)
        if item.base_price_minor >= 100_000:
            has_four_digit_major = True

    assert len(seen_ids) == 60
    assert len(seen_titles) == 60
    assert has_four_digit_major


def test_build_catalogue_is_deterministic_across_calls_and_processes() -> None:
    first = build_catalogue(seed=20260101, size=60)
    second = build_catalogue(seed=20260101, size=60)
    assert first == second

    other_seed = build_catalogue(seed=9999, size=60)
    assert other_seed != first

    script = (
        "import json; from dataclasses import asdict; "
        "from demo_shop.catalogue import build_catalogue; "
        "print(json.dumps([asdict(x) for x in build_catalogue(20260101, 60)]))"
    )
    proc = subprocess.run(
        [sys.executable, "-c", script],
        check=True,
        capture_output=True,
        text=True,
    )
    assert json.loads(proc.stdout) == [asdict(item) for item in first]


def test_catalogue_matches_pinned_snapshot_fixture() -> None:
    assert FIXTURE_PATH.is_file(), f"Missing snapshot fixture: {FIXTURE_PATH}"
    expected = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    actual = [asdict(item) for item in build_catalogue(seed=20260101, size=60)]
    assert actual == expected


@pytest.mark.parametrize(("seed", "size"), [(-1, 10), (0, 0), (0, -5)])
def test_build_catalogue_rejects_invalid_args(seed: int, size: int) -> None:
    with pytest.raises(ValueError):
        build_catalogue(seed=seed, size=size)
