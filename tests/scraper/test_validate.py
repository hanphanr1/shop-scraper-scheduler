"""Tests for item validation, URL resolution, same-origin checks, and duplicates (AC7)."""

from __future__ import annotations

from pathlib import Path

import pytest

from shop_scraper.schemas import RawItem, RejectReason, StockState
from shop_scraper.scraper.parse import parse_catalogue
from shop_scraper.scraper.validate import validate_items

FIXTURES_DIR = Path(__file__).resolve().parents[1] / "fixtures" / "catalogue"
TARGET_URL = "http://127.0.0.1:8611/"


def _make_item(**overrides: str | None) -> RawItem:
    defaults: dict[str, str | None] = {
        "product_id": "P0001",
        "title": "Trailhead Merino Beanie",
        "brand": "Northwind Gear",
        "price_text": "€19.99",
        "stock_text": "In stock",
        "href": "/product/P0001",
    }
    defaults.update(overrides)
    return RawItem(**defaults)


def test_validate_day0_fixture_all_valid() -> None:
    html = (FIXTURES_DIR / "day0_full.html").read_text(encoding="utf-8")
    parsed = parse_catalogue(html, TARGET_URL)
    records, rejects = validate_items(parsed.items, TARGET_URL)
    assert len(records) == 52
    assert rejects == []
    assert records[0].product_id == "P0001"
    assert records[0].price_minor == 1895
    assert records[0].currency == "EUR"
    assert records[0].stock is StockState.IN_STOCK
    assert records[0].url == "http://127.0.0.1:8611/product/P0001"


def test_validate_missing_price_fixture() -> None:
    html = (FIXTURES_DIR / "missing_price.html").read_text(encoding="utf-8")
    parsed = parse_catalogue(html, TARGET_URL)
    records, rejects = validate_items(parsed.items, TARGET_URL)
    assert len(records) == 51
    assert len(rejects) == 1
    assert rejects[0].product_id == "P0029"
    assert rejects[0].reason is RejectReason.MISSING_PRICE


def test_validate_duplicates_fixture() -> None:
    html = (FIXTURES_DIR / "duplicates.html").read_text(encoding="utf-8")
    parsed = parse_catalogue(html, TARGET_URL)
    records, rejects = validate_items(parsed.items, TARGET_URL)
    assert len(records) == 5
    assert [rec.product_id for rec in records] == ["P0001", "P0002", "P0003", "P0004", "P0005"]
    by_id = {rec.product_id: rec for rec in records}
    assert by_id["P0002"].price_minor == 4799
    assert len(rejects) == 1
    assert rejects[0].product_id == "P0002"
    assert rejects[0].reason is RejectReason.DUPLICATE_CONFLICT


@pytest.mark.parametrize(
    ("stock_text", "expected"),
    [
        ("In stock", StockState.IN_STOCK),
        ("  in stock  ", StockState.IN_STOCK),
        ("Out of stock", StockState.OUT_OF_STOCK),
        ("Only 1 left", StockState.LOW_STOCK),
        ("Only 14 left", StockState.LOW_STOCK),
    ],
)
def test_validate_stock_variants(stock_text: str, expected: StockState) -> None:
    records, rejects = validate_items([_make_item(stock_text=stock_text)], TARGET_URL)
    assert rejects == []
    assert len(records) == 1
    assert records[0].stock is expected


@pytest.mark.parametrize(
    ("overrides", "expected_reason"),
    [
        ({"product_id": None}, RejectReason.MISSING_ID),
        ({"product_id": "   "}, RejectReason.MISSING_ID),
        ({"product_id": "bad id!"}, RejectReason.MISSING_ID),
        ({"product_id": "A" * 65}, RejectReason.MISSING_ID),
        ({"title": None}, RejectReason.MISSING_TITLE),
        ({"title": "   "}, RejectReason.MISSING_TITLE),
        ({"title": "T" * 201}, RejectReason.MISSING_TITLE),
        ({"brand": None}, RejectReason.MISSING_BRAND),
        ({"brand": "   "}, RejectReason.MISSING_BRAND),
        ({"brand": "B" * 101}, RejectReason.MISSING_BRAND),
        ({"price_text": None}, RejectReason.MISSING_PRICE),
        ({"price_text": "   "}, RejectReason.MISSING_PRICE),
        ({"price_text": "€0.00"}, RejectReason.INVALID_PRICE),
        ({"price_text": "-€12.00"}, RejectReason.INVALID_PRICE),
        ({"price_text": "free"}, RejectReason.INVALID_PRICE),
        ({"stock_text": None}, RejectReason.UNKNOWN_STOCK),
        ({"stock_text": "Available"}, RejectReason.UNKNOWN_STOCK),
        ({"stock_text": "Only 0 left"}, RejectReason.UNKNOWN_STOCK),
        ({"stock_text": "Only ٥ left"}, RejectReason.UNKNOWN_STOCK),
        ({"stock_text": "Only " + "9" * 20 + " left"}, RejectReason.UNKNOWN_STOCK),
        ({"href": None}, RejectReason.INVALID_URL),
        ({"href": "   "}, RejectReason.INVALID_URL),
        ({"href": "javascript:alert(1)"}, RejectReason.INVALID_URL),
        ({"href": "https://other.test/product/P0001"}, RejectReason.INVALID_URL),
        ({"href": "http://127.0.0.1:9999/product/P0001"}, RejectReason.INVALID_URL),
        ({"href": "//other.test/product/P0001"}, RejectReason.INVALID_URL),
        ({"href": "http://user:pass@127.0.0.1:8611/product/P0001"}, RejectReason.INVALID_URL),
        (
            {"href": "http://user:pass@127.0.0.1" + "\uff0f" + "product/P0001"},
            RejectReason.INVALID_URL,
        ),
        ({"href": "/product/" + "a" * 2000}, RejectReason.INVALID_URL),
    ],
)
def test_validate_reject_reasons(
    overrides: dict[str, str | None],
    expected_reason: RejectReason,
) -> None:
    records, rejects = validate_items([_make_item(**overrides)], TARGET_URL)
    assert records == []
    assert len(rejects) == 1
    assert rejects[0].reason is expected_reason


def test_validate_same_origin_default_port_normalization() -> None:
    item = _make_item(href="http://127.0.0.1:80/product/P0001")
    records, rejects = validate_items([item], "http://127.0.0.1/")
    assert rejects == []
    assert len(records) == 1
    assert records[0].url == "http://127.0.0.1:80/product/P0001"


def test_validate_rejects_bad_target_url_without_leaking_credentials() -> None:
    marker = "secret-validate-marker-882"
    malformed = "http://user:secret-validate-marker-882@127.0.0.1" + "\uff0f" + "path"
    with pytest.raises(ValueError, match="^invalid URL$") as exc_info:
        validate_items([], malformed)
    assert marker not in str(exc_info.value)
    assert exc_info.value.__cause__ is None

    cred_url = "http://user:secret-validate-marker-882@127.0.0.1:8611/"
    with pytest.raises(ValueError, match="embedded credentials") as cred_exc:
        validate_items([], cred_url)
    assert marker not in str(cred_exc.value)


def test_validate_sanitizes_secret_in_rejected_item_href() -> None:
    marker = "secret-item-marker-449"
    bad_href = (
        "http://user:secret-item-marker-449@127.0.0.1" + "\uff0f" + "botsecret-item-marker-449/item"
    )
    item = _make_item(href=bad_href)
    records, rejects = validate_items([item], TARGET_URL)
    assert records == []
    assert len(rejects) == 1
    assert rejects[0].reason is RejectReason.INVALID_URL
    assert marker not in rejects[0].detail
    assert marker not in rejects[0].raw
