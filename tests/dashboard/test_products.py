"""Product list sparklines and price history (AC25)."""

from __future__ import annotations

from datetime import date

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session
from tests.storage.builders import make_record, seed_day

from shop_scraper.dashboard.sparkline import sparkline_points
from shop_scraper.db.models import Product
from shop_scraper.schemas import RunTrigger


def test_products_list_and_detail_show_prices_and_sparkline(
    session: Session,
    client: TestClient,
) -> None:
    seed_day(
        session,
        date(2026, 1, 1),
        [
            make_record("P0001", title="Trailhead Merino Beanie", price_minor=1999),
            make_record("P0002", title="Cedar Canvas Tent", price_minor=4500),
        ],
        trigger=RunTrigger.CLI,
    )
    seed_day(
        session,
        date(2026, 1, 2),
        [make_record("P0001", title="Trailhead Merino Beanie", price_minor=1599)],
        trigger=RunTrigger.CLI,
    )
    tent = session.get(Product, "P0002")
    assert tent is not None
    tent.active = False
    session.commit()

    page = client.get("/products")
    assert page.status_code == 200
    assert "Trailhead Merino Beanie" in page.text
    assert "15.99" in page.text
    assert "EUR" in page.text
    expected = sparkline_points([1999, 1599], 120, 32)
    assert f'points="{expected}"' in page.text
    assert "<polyline" in page.text

    filtered = client.get("/products", params={"q": "Cedar"})
    assert "Cedar Canvas Tent" in filtered.text
    assert "Trailhead Merino Beanie" not in filtered.text

    literal = client.get("/products", params={"q": "%"})
    assert "Trailhead" not in literal.text

    inactive = client.get("/products", params={"active": "false"})
    assert "Cedar Canvas Tent" in inactive.text
    assert "Trailhead Merino Beanie" not in inactive.text

    first_page = client.get("/products", params={"per_page": 1, "page": 1})
    assert "P0001" in first_page.text
    assert "P0002" not in first_page.text

    fragment = client.get("/products", headers={"HX-Request": "true"})
    assert "<!doctype html>" not in fragment.text.lower()
    assert "Trailhead Merino Beanie" in fragment.text

    detail = client.get("/products/P0001")
    assert detail.status_code == 200
    assert "Trailhead Merino Beanie" in detail.text
    assert "2026-01-01" in detail.text
    assert "2026-01-02" in detail.text
    assert "19.99" in detail.text
    assert "15.99" in detail.text
    assert f'points="{expected}"' in detail.text
