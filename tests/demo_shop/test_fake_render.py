"""Tests for fake_render DOM contract parity and checked-in HTML fixtures."""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
from selectolax.parser import HTMLParser
from tests.support.fake_render import format_price, render_catalogue

from demo_shop.app import create_app
from demo_shop.market import market_date, snapshot
from shop_scraper.config import ShopConfig

FIXTURES_DIR = Path(__file__).resolve().parents[1] / "fixtures" / "catalogue"


def _fetch_all_pages(client: TestClient) -> list[dict[str, Any]]:
    pages: list[dict[str, Any]] = []
    cursor: str | None = None
    while True:
        params: dict[str, str] = {}
        if cursor is not None:
            params["cursor"] = cursor
        resp = client.get("/api/products", params=params)
        assert resp.status_code == 200
        body: dict[str, Any] = resp.json()
        pages.append(body)
        cursor = body["next_cursor"]
        if cursor is None:
            break
    return pages


def test_format_price_matches_dom_contract() -> None:
    assert format_price(129900, "EUR") == "€1,299.00"
    assert format_price(1999, "EUR") == "€19.99"
    assert format_price(500, "USD") == "$5.00"
    assert format_price(1000000, "GBP") == "£10,000.00"


def test_render_catalogue_from_api_pages_and_products_matches_dom_contract() -> None:
    cfg = ShopConfig(seed=20260101, catalogue_size=60, page_size=12, day=0)
    client = TestClient(create_app(cfg))
    pages = _fetch_all_pages(client)
    day0 = snapshot(cfg.seed, cfg.catalogue_size, 0)

    html_from_pages = render_catalogue(pages, market_date(0), complete=True)
    html_from_products = render_catalogue(day0, market_date(0), complete=True)
    assert html_from_pages == html_from_products

    tree = HTMLParser(html_from_pages)
    main = tree.css_first("main#catalogue")
    assert main is not None
    assert main.attributes.get("data-market-date") == "2026-01-01"

    cards = tree.css("article.product-card[data-product-id]")
    assert len(cards) == len(day0)
    rendered_ids = [card.attributes["data-product-id"] for card in cards]
    assert rendered_ids == [p.id for p in day0]

    for card, product in zip(cards, day0, strict=True):
        link = card.css_first(".product-title a[href]")
        assert link is not None
        assert link.text(strip=True) == product.title
        assert link.attributes.get("href") == product.url

        brand = card.css_first(".product-brand")
        assert brand is not None
        assert brand.text(strip=True) == product.brand

        price = card.css_first(".product-price")
        assert price is not None
        assert price.text(strip=True) == format_price(product.price_minor, product.currency)

        stock = card.css_first(".product-stock")
        assert stock is not None
        assert stock.text(strip=True) in (
            "In stock",
            f"Only {product.stock_qty} left",
            "Out of stock",
        )

    end_marker = tree.css_first("#end-of-list")
    assert end_marker is not None
    assert end_marker.attributes.get("data-total") == str(len(day0))

    load_more = tree.css_first("#load-more")
    assert load_more is not None
    assert "hidden" in load_more.attributes


def test_render_catalogue_incomplete_omits_end_marker_and_shows_load_more() -> None:
    day0 = snapshot(20260101, 60, 0)[:12]
    html = render_catalogue(day0, date(2026, 1, 1), complete=False)
    tree = HTMLParser(html)
    assert len(tree.css("article.product-card")) == 12
    assert tree.css_first("#end-of-list") is None
    load_more = tree.css_first("#load-more")
    assert load_more is not None
    assert "hidden" not in load_more.attributes


def test_checked_in_html_fixtures_exist_and_match_contract() -> None:
    expected_files = (
        "day0_full.html",
        "day1_full.html",
        "missing_price.html",
        "incomplete.html",
        "duplicates.html",
    )
    for name in expected_files:
        path = FIXTURES_DIR / name
        assert path.is_file(), f"Missing HTML fixture: {path}"

    # day0_full.html matches live day 0 API rendering
    day0_pages = _fetch_all_pages(TestClient(create_app(ShopConfig(day=0))))
    assert (FIXTURES_DIR / "day0_full.html").read_text(encoding="utf-8") == render_catalogue(
        day0_pages, market_date(0), complete=True
    )

    # day1_full.html matches live day 1 API rendering
    day1_pages = _fetch_all_pages(TestClient(create_app(ShopConfig(day=1))))
    assert (FIXTURES_DIR / "day1_full.html").read_text(encoding="utf-8") == render_catalogue(
        day1_pages, market_date(1), complete=True
    )

    # missing_price.html has exactly one card missing .product-price
    mp_tree = HTMLParser((FIXTURES_DIR / "missing_price.html").read_text(encoding="utf-8"))
    mp_cards = mp_tree.css("article.product-card")
    assert len(mp_cards) == len(snapshot(20260101, 60, 0))
    missing_price_cards = [c for c in mp_cards if c.css_first(".product-price") is None]
    assert len(missing_price_cards) == 1
    assert mp_tree.css_first("#end-of-list") is not None

    # incomplete.html has 12 cards and no end marker
    inc_tree = HTMLParser((FIXTURES_DIR / "incomplete.html").read_text(encoding="utf-8"))
    assert len(inc_tree.css("article.product-card")) == 12
    assert inc_tree.css_first("#end-of-list") is None

    # duplicates.html has an identical duplicate and a conflicting duplicate
    dup_tree = HTMLParser((FIXTURES_DIR / "duplicates.html").read_text(encoding="utf-8"))
    dup_cards = dup_tree.css("article.product-card")
    assert len(dup_cards) == 7
    by_id: dict[str, list[str]] = {}
    for card in dup_cards:
        pid = card.attributes["data-product-id"]
        assert pid is not None
        price_el = card.css_first(".product-price")
        assert price_el is not None
        by_id.setdefault(pid, []).append(price_el.text(strip=True))
    identical_dups = [
        pid for pid, prices in by_id.items() if len(prices) == 2 and len(set(prices)) == 1
    ]
    conflict_dups = [
        pid for pid, prices in by_id.items() if len(prices) == 2 and len(set(prices)) == 2
    ]
    assert len(identical_dups) == 1
    assert len(conflict_dups) == 1
