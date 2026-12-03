"""Tests for /api/products cursor pagination and /api/products/{id}."""

from __future__ import annotations

import base64
import json

import pytest
from fastapi.testclient import TestClient

from demo_shop.app import create_app
from demo_shop.market import MAX_MARKET_DAY, market_date, snapshot
from shop_scraper.config import ShopConfig


def _encode_raw_cursor(payload: object) -> str:
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


@pytest.mark.parametrize("limit", [1, 7, 12, 50])
def test_api_products_full_traversal_across_limits(limit: int) -> None:
    cfg = ShopConfig(seed=20260101, catalogue_size=60, page_size=12, day=0)
    app = create_app(cfg)
    client = TestClient(app)

    expected = snapshot(cfg.seed, cfg.catalogue_size, 0)
    collected_ids: list[str] = []
    collected_items: list[dict[str, object]] = []
    cursor: str | None = None
    pages = 0

    while True:
        params: dict[str, str | int] = {"limit": limit}
        if cursor is not None:
            params["cursor"] = cursor
        resp = client.get("/api/products", params=params)
        assert resp.status_code == 200
        body = resp.json()
        assert body["market_day"] == 0
        assert body["market_date"] == market_date(0).isoformat()
        assert body["total"] == len(expected)
        assert len(body["items"]) <= limit
        for item in body["items"]:
            collected_ids.append(item["id"])
            collected_items.append(item)
        pages += 1
        cursor = body["next_cursor"]
        if cursor is None:
            break

    assert pages >= 1
    assert collected_ids == [p.id for p in expected]
    assert collected_items == [p.to_api_dict() for p in expected]


def test_api_products_default_limit_and_spec_cursor_format() -> None:
    cfg = ShopConfig(seed=20260101, catalogue_size=60, page_size=12, day=3)
    app = create_app(cfg)
    client = TestClient(app)

    resp = client.get("/api/products")
    assert resp.status_code == 200
    body = resp.json()
    assert len(body["items"]) == 12
    assert body["market_day"] == 3
    assert body["market_date"] == "2026-01-04"
    assert body["next_cursor"] == "eyJkIjozLCJvIjoxMiwicyI6MH0"


def test_cursor_pins_market_day_across_mid_traversal_clock_change() -> None:
    cfg = ShopConfig(seed=20260101, catalogue_size=60, page_size=12, day=0)
    app = create_app(cfg)
    client = TestClient(app)

    expected_day0 = [p.to_api_dict() for p in snapshot(cfg.seed, cfg.catalogue_size, 0)]

    first = client.get("/api/products", params={"limit": 10})
    assert first.status_code == 200
    first_body = first.json()
    assert first_body["market_day"] == 0
    assert first_body["next_cursor"] is not None

    # Advance market clock to day 4 mid-traversal
    app.state.market.set_day(4)
    assert app.state.market.current_day() == 4

    items = list(first_body["items"])
    cursor = first_body["next_cursor"]
    while cursor is not None:
        resp = client.get("/api/products", params={"limit": 10, "cursor": cursor})
        assert resp.status_code == 200
        body = resp.json()
        assert body["market_day"] == 0
        assert body["market_date"] == "2026-01-01"
        items.extend(body["items"])
        cursor = body["next_cursor"]

    assert items == expected_day0

    # A fresh traversal without cursor sees day 4
    fresh = client.get("/api/products")
    assert fresh.status_code == 200
    assert fresh.json()["market_day"] == 4
    assert fresh.json()["market_date"] == "2026-01-05"


@pytest.mark.parametrize(
    "query",
    [
        "limit=0",
        "limit=-1",
        "limit=51",
        "limit=abc",
        "limit=",
        "limit=+10",
        "limit=%D9%A1%D9%A2",  # Arabic-Indic digits
        "limit=10&limit=12",
        "cursor=not-valid-base64!!!",
        "cursor=" + _encode_raw_cursor({"d": 0}),
        "cursor=" + _encode_raw_cursor({"d": -1, "o": 0, "s": 0}),
        "cursor=" + _encode_raw_cursor({"d": 0, "o": -5, "s": 0}),
        "cursor=" + _encode_raw_cursor({"d": 0, "o": 999, "s": 0}),
        "cursor=" + _encode_raw_cursor({"d": True, "o": 0, "s": 0}),
        "cursor=" + _encode_raw_cursor({"d": 0, "o": 1, "s": 0, "extra": 1}),
        "cursor=" + _encode_raw_cursor({"d": 99999999, "o": 0, "s": 0}),
        "cursor=" + _encode_raw_cursor([1, 2, 3]),
        "cursor=eyJkIjowLCJvIjoxLCJzIjowfQ&cursor=eyJkIjowLCJvIjoyLCJzIjowfQ",
    ],
)
def test_api_products_rejects_invalid_limit_or_cursor_with_400(query: str) -> None:
    client = TestClient(create_app())
    resp = client.get(f"/api/products?{query}")
    assert resp.status_code == 400
    assert resp.json() == {"error": "bad_request"}


def test_api_product_detail_returns_product_and_handles_missing_and_day() -> None:
    cfg = ShopConfig(seed=20260101, catalogue_size=60, day=0)
    app = create_app(cfg)
    client = TestClient(app)

    day0 = {p.id: p for p in snapshot(cfg.seed, cfg.catalogue_size, 0)}
    day1 = {p.id: p for p in snapshot(cfg.seed, cfg.catalogue_size, 1)}

    listed_id = next(iter(day0))
    resp = client.get(f"/api/products/{listed_id}")
    assert resp.status_code == 200
    body = resp.json()
    expected = day0[listed_id].to_api_dict()
    for key, val in expected.items():
        assert body[key] == val
    assert body["market_day"] == 0
    assert body["market_date"] == "2026-01-01"

    # Explicit ?day=1 returns day 1 state
    both_id = next(pid for pid in day0 if pid in day1)
    resp_day1 = client.get(f"/api/products/{both_id}", params={"day": "1"})
    assert resp_day1.status_code == 200
    assert resp_day1.json()["market_day"] == 1
    assert resp_day1.json()["price_minor"] == day1[both_id].price_minor

    # Unknown product -> 404
    assert client.get("/api/products/P9999").status_code == 404
    assert client.get("/api/products/not$valid").status_code == 404

    # Product not listed on day 0 -> 404 on day 0, 200 on the day it appears
    unlisted_day0 = next(pid for pid in day1 if pid not in day0)
    assert client.get(f"/api/products/{unlisted_day0}", params={"day": "0"}).status_code == 404
    assert client.get(f"/api/products/{unlisted_day0}", params={"day": "1"}).status_code == 200

    # Invalid day query param -> 400
    for bad_day in ("-1", "abc", "+1", "1&day=2", "99999999"):
        bad_resp = client.get(f"/api/products/{listed_id}?day={bad_day}")
        assert bad_resp.status_code == 400
        assert bad_resp.json() == {"error": "bad_request"}


@pytest.mark.parametrize("oversized", ["9" * 5000, "0" * 5000 + "1"])
def test_api_rejects_oversized_numeric_params_with_400(oversized: str) -> None:
    cfg = ShopConfig(seed=20260101, catalogue_size=60, day=0)
    client = TestClient(create_app(cfg))
    listed_id = snapshot(cfg.seed, cfg.catalogue_size, 0)[0].id

    limit_resp = client.get("/api/products", params={"limit": oversized})
    assert limit_resp.status_code == 400
    assert limit_resp.json() == {"error": "bad_request"}

    day_resp = client.get(f"/api/products/{listed_id}", params={"day": oversized})
    assert day_resp.status_code == 400
    assert day_resp.json() == {"error": "bad_request"}


def test_supported_day_boundary_full_traversal_wall_clamp_and_detail_lookup() -> None:
    # Out-of-range configured day is rejected upfront
    with pytest.raises(ValueError):
        create_app(ShopConfig(day=MAX_MARKET_DAY + 1))

    # Wall clock advancing past MAX_MARKET_DAY clamps and supports full multi-page traversal
    now = 0.0

    def fake_monotonic() -> float:
        return now

    cfg = ShopConfig(
        seed=20260101,
        catalogue_size=30,
        page_size=7,
        clock="wall",
        day=MAX_MARKET_DAY - 1,
        day_seconds=60,
    )
    app = create_app(cfg, monotonic=fake_monotonic)
    client = TestClient(app)

    # Push wall clock far beyond MAX_MARKET_DAY -> clamps to MAX_MARKET_DAY
    now = 60.0 * 250
    assert app.state.market.current_day() == MAX_MARKET_DAY

    expected = snapshot(cfg.seed, cfg.catalogue_size, MAX_MARKET_DAY)
    collected: list[dict[str, object]] = []
    cursor: str | None = None
    pages = 0
    while True:
        params: dict[str, str | int] = {"limit": 7}
        if cursor is not None:
            params["cursor"] = cursor
        resp = client.get("/api/products", params=params)
        assert resp.status_code == 200
        body = resp.json()
        assert body["market_day"] == MAX_MARKET_DAY
        assert body["market_date"] == market_date(MAX_MARKET_DAY).isoformat()
        collected.extend(body["items"])
        pages += 1
        cursor = body["next_cursor"]
        if cursor is None:
            break

    assert pages > 1
    assert collected == [p.to_api_dict() for p in expected]

    # Detail lookup accepts MAX_MARKET_DAY and rejects MAX_MARKET_DAY + 1
    sample_id = expected[0].id
    ok_detail = client.get(f"/api/products/{sample_id}", params={"day": str(MAX_MARKET_DAY)})
    assert ok_detail.status_code == 200
    assert ok_detail.json()["market_day"] == MAX_MARKET_DAY

    bad_detail = client.get(f"/api/products/{sample_id}", params={"day": str(MAX_MARKET_DAY + 1)})
    assert bad_detail.status_code == 400
    assert bad_detail.json() == {"error": "bad_request"}
