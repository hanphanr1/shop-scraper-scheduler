"""Tests for selectolax DOM parsing against S2 HTML fixtures and edge cases (AC6)."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest

from shop_scraper.scraper.parse import ParsedPage, parse_catalogue

FIXTURES_DIR = Path(__file__).resolve().parents[1] / "fixtures" / "catalogue"
BASE_URL = "http://127.0.0.1:8611/"


def _read_fixture(name: str) -> str:
    return (FIXTURES_DIR / name).read_text(encoding="utf-8")


def test_parse_day0_full_fixture() -> None:
    parsed = parse_catalogue(_read_fixture("day0_full.html"), BASE_URL)
    assert isinstance(parsed, ParsedPage)
    assert parsed.market_date == date(2026, 1, 1)
    assert parsed.end_of_list is True
    assert parsed.declared_total == 52
    assert len(parsed.items) == 52

    first = parsed.items[0]
    assert first.product_id == "P0001"
    assert first.title == "Trailhead Copper Beanie"
    assert first.brand == "Northwind Gear"
    assert first.price_text == "€18.95"
    assert first.stock_text == "In stock"
    assert first.href == "/product/P0001"


def test_parse_day1_full_fixture() -> None:
    parsed = parse_catalogue(_read_fixture("day1_full.html"), BASE_URL)
    assert parsed.market_date == date(2026, 1, 2)
    assert parsed.end_of_list is True
    assert parsed.declared_total is not None
    assert len(parsed.items) == parsed.declared_total


def test_parse_missing_price_fixture() -> None:
    parsed = parse_catalogue(_read_fixture("missing_price.html"), BASE_URL)
    assert parsed.market_date == date(2026, 1, 1)
    assert parsed.end_of_list is True
    assert parsed.declared_total == 52
    assert len(parsed.items) == 52

    missing = [item for item in parsed.items if item.price_text is None]
    assert len(missing) == 1
    assert missing[0].product_id == "P0029"


def test_parse_incomplete_fixture() -> None:
    parsed = parse_catalogue(_read_fixture("incomplete.html"), BASE_URL)
    assert parsed.market_date == date(2026, 1, 1)
    assert parsed.end_of_list is False
    assert parsed.declared_total is None
    assert len(parsed.items) == 12


def test_parse_duplicates_fixture() -> None:
    parsed = parse_catalogue(_read_fixture("duplicates.html"), BASE_URL)
    assert parsed.market_date == date(2026, 1, 1)
    assert parsed.end_of_list is True
    assert parsed.declared_total == 5
    assert len(parsed.items) == 7
    ids = [item.product_id for item in parsed.items]
    assert ids == ["P0001", "P0002", "P0003", "P0004", "P0005", "P0001", "P0002"]


def test_parse_missing_elements_returns_none() -> None:
    html = """<!doctype html>
    <html><body>
      <main id="catalogue">
        <article class="product-card"></article>
        <article class="product-card" data-product-id="  ">
          <h2 class="product-title">No Link Title</h2>
        </article>
      </main>
    </body></html>"""
    parsed = parse_catalogue(html, BASE_URL)
    assert parsed.market_date is None
    assert parsed.end_of_list is False
    assert parsed.declared_total is None
    assert len(parsed.items) == 2

    empty_card = parsed.items[0]
    assert empty_card.product_id is None
    assert empty_card.title is None
    assert empty_card.brand is None
    assert empty_card.price_text is None
    assert empty_card.stock_text is None
    assert empty_card.href is None

    no_link_card = parsed.items[1]
    assert no_link_card.product_id is None
    assert no_link_card.title == "No Link Title"
    assert no_link_card.href is None


@pytest.mark.parametrize(
    ("date_attr", "total_attr", "expected_date", "expected_total"),
    [
        ("2026-02-30", "10", None, 10),
        ("not-a-date", "5", None, 5),
        ("٢٠٢٦-٠١-٠١", "5", None, 5),
        ("2026-01-01", "٥٢", date(2026, 1, 1), None),
        ("2026-01-01", "-1", date(2026, 1, 1), None),
        ("2026-01-01", "9" * 30, date(2026, 1, 1), None),
        ("2026-01-01", "0", date(2026, 1, 1), 0),
        ("2026-01-01", "abc", date(2026, 1, 1), None),
    ],
)
def test_parse_bounded_date_and_declared_total(
    date_attr: str,
    total_attr: str,
    expected_date: date | None,
    expected_total: int | None,
) -> None:
    html = (
        f'<main id="catalogue" data-market-date="{date_attr}">'
        f'<p id="end-of-list" data-total="{total_attr}"></p>'
        "</main>"
    )
    parsed = parse_catalogue(html, BASE_URL)
    assert parsed.market_date == expected_date
    assert parsed.end_of_list is True
    assert parsed.declared_total == expected_total


def test_parse_rejects_malformed_and_userinfo_base_url() -> None:
    marker = "secret-parse-marker-771"
    malformed = "http://user:secret-parse-marker-771@127.0.0.1" + "\uff0f" + "path"
    with pytest.raises(ValueError, match="^invalid URL$") as exc_info:
        parse_catalogue("<main id='catalogue'></main>", malformed)
    assert marker not in str(exc_info.value)
    assert exc_info.value.__cause__ is None

    cred_url = "http://user:secret-parse-marker-771@127.0.0.1:8611/"
    with pytest.raises(ValueError, match="embedded credentials") as cred_exc:
        parse_catalogue("<main id='catalogue'></main>", cred_url)
    assert marker not in str(cred_exc.value)


def test_parsed_page_repr_excludes_raw_items_and_credentials() -> None:
    marker = "synth-parsed-marker-554"
    html = (
        '<main id="catalogue" data-market-date="2026-01-01">'
        '<article class="product-card" data-product-id="P0001">'
        '<h2 class="product-title">'
        '<a href="http://user:synth-parsed-marker-554@127.0.0.1:8611/product/P0001">'
        "Beanie token=synth-parsed-marker-554</a>"
        "</h2>"
        '<p class="product-brand">Northwind Gear</p>'
        '<p class="product-price">€19.99</p>'
        '<p class="product-stock">In stock</p>'
        "</article>"
        '<p id="end-of-list" data-total="1">Showing all 1 products</p>'
        "</main>"
    )
    parsed = parse_catalogue(html, BASE_URL)
    assert len(parsed.items) == 1
    assert marker not in repr(parsed)
    assert marker not in str(parsed)
