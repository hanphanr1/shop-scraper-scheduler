"""Tests for counter-deterministic demo-shop faults (AC4)."""

from __future__ import annotations

import base64
import json

import pytest
from fastapi.testclient import TestClient

from demo_shop.app import create_app
from demo_shop.faults import FaultPlan
from demo_shop.market import snapshot
from shop_scraper.config import ShopConfig


def _traverse_all(client: TestClient, limit: int = 12) -> list[dict[str, object]]:
    items: list[dict[str, object]] = []
    cursor: str | None = None
    while True:
        params: dict[str, str | int] = {"limit": limit}
        if cursor is not None:
            params["cursor"] = cursor
        resp = client.get("/api/products", params=params)
        assert resp.status_code == 200
        body = resp.json()
        items.extend(body["items"])
        cursor = body["next_cursor"]
        if cursor is None:
            break
    return items


def test_no_faults_never_fails() -> None:
    sleeps: list[float] = []
    app = create_app(ShopConfig(), sleep=sleeps.append)
    assert isinstance(app.state.faults, FaultPlan)
    client = TestClient(app)

    for _ in range(3):
        items = _traverse_all(client, limit=12)
        assert len(items) == len(snapshot(20260101, 60, 0))
        assert all(item["price_minor"] is not None for item in items)
    assert sleeps == []


def test_latency_fault_uses_injected_sleep() -> None:
    sleeps: list[float] = []
    cfg = ShopConfig(fault_latency_ms=75)
    app = create_app(cfg, sleep=sleeps.append)
    client = TestClient(app)

    resp = client.get("/api/products", params={"limit": 50})
    assert resp.status_code == 200
    assert sleeps == [0.075]

    app.state.faults.latency_ms = 120
    resp2 = client.get("/api/products/P0001")
    assert resp2.status_code in (200, 404)
    assert sleeps == [0.075, 0.12]

    app.state.faults.reset()
    resp3 = client.get("/api/products", params={"limit": 50})
    assert resp3.status_code == 200
    assert sleeps == [0.075, 0.12]


def test_error_burst_alternates_503_and_500_then_recovers() -> None:
    cfg = ShopConfig(fault_error_burst=4)
    app = create_app(cfg, sleep=lambda _: None)
    client = TestClient(app)

    statuses = [client.get("/api/products").status_code for _ in range(6)]
    assert statuses == [503, 500, 503, 500, 200, 200]

    # Mutating faults in-process triggers another burst
    app.state.faults.error_burst = 2
    assert [client.get("/api/products").status_code for _ in range(3)] == [503, 500, 200]


def test_error_every_k_alternates_503_and_500() -> None:
    cfg = ShopConfig(fault_error_every=3)
    app = create_app(cfg, sleep=lambda _: None)
    client = TestClient(app)

    statuses = [client.get("/api/products", params={"limit": 10}).status_code for _ in range(9)]
    assert statuses == [200, 200, 503, 200, 200, 500, 200, 200, 503]


def test_missing_price_for_n_traversals_and_always_mode() -> None:
    cfg = ShopConfig(fault_missing_price_loads=2)
    app = create_app(cfg, sleep=lambda _: None)
    client = TestClient(app)

    # First 2 full traversals each have exactly 1 product (same seeded choice) with price_minor=None
    first = _traverse_all(client, limit=12)
    second = _traverse_all(client, limit=12)
    third = _traverse_all(client, limit=12)

    missing_first = [item["id"] for item in first if item["price_minor"] is None]
    missing_second = [item["id"] for item in second if item["price_minor"] is None]
    missing_third = [item["id"] for item in third if item["price_minor"] is None]

    assert len(missing_first) == 1
    assert missing_second == missing_first
    assert missing_third == []

    # -1 means every traversal has the missing price
    app.state.faults.missing_price_loads = -1
    for _ in range(3):
        items = _traverse_all(client, limit=12)
        missing = [item["id"] for item in items if item["price_minor"] is None]
        assert missing == missing_first

    # Reset clears it
    app.state.faults.reset()
    clean = _traverse_all(client, limit=12)
    assert all(item["price_minor"] is not None for item in clean)


def test_error_burst_on_first_page_does_not_burn_missing_price_traversal() -> None:
    cfg = ShopConfig(fault_error_burst=1, fault_missing_price_loads=1)
    app = create_app(cfg, sleep=lambda _: None)
    client = TestClient(app)

    assert client.get("/api/products").status_code == 503

    first = _traverse_all(client, limit=12)
    second = _traverse_all(client, limit=12)
    assert sum(1 for item in first if item["price_minor"] is None) == 1
    assert sum(1 for item in second if item["price_minor"] is None) == 0


def test_reorder_fault_changes_order_per_traversal_without_losing_items() -> None:
    cfg = ShopConfig(fault_reorder=True)
    app = create_app(cfg, sleep=lambda _: None)
    client = TestClient(app)

    expected_ids = [p.id for p in snapshot(cfg.seed, cfg.catalogue_size, 0)]

    t1 = [str(item["id"]) for item in _traverse_all(client, limit=12)]
    t2 = [str(item["id"]) for item in _traverse_all(client, limit=12)]
    t3 = [str(item["id"]) for item in _traverse_all(client, limit=12)]

    assert sorted(t1) == expected_ids
    assert sorted(t2) == expected_ids
    assert sorted(t3) == expected_ids
    assert t1 != expected_ids
    assert t1 != t2
    assert t2 != t3

    # Determinism: a fresh app with the same config produces the exact same sequence of orders
    client_b = TestClient(create_app(cfg, sleep=lambda _: None))
    t1_b = [str(item["id"]) for item in _traverse_all(client_b, limit=12)]
    t2_b = [str(item["id"]) for item in _traverse_all(client_b, limit=12)]
    assert t1_b == t1
    assert t2_b == t2


def test_fault_plan_reset_restores_defaults_and_counters() -> None:
    plan = FaultPlan(
        latency_ms=50,
        error_burst=3,
        error_every=2,
        missing_price_loads=2,
        reorder=True,
    )
    assert plan.check_error() == 503
    plan.reset()
    assert plan.latency_ms == 0
    assert plan.error_burst == 0
    assert plan.error_every == 0
    assert plan.missing_price_loads == 0
    assert plan.reorder is False
    assert plan.check_error() is None
    assert plan.begin_traversal() == (0, False)


def test_fault_plan_rejects_invalid_values() -> None:
    plan = FaultPlan()
    with pytest.raises(ValueError):
        plan.latency_ms = -1
    with pytest.raises(ValueError):
        plan.error_burst = -1
    with pytest.raises(ValueError):
        plan.error_every = -1
    with pytest.raises(ValueError):
        plan.missing_price_loads = -2


def test_out_of_range_cursor_returns_400_without_consuming_fault_burst() -> None:
    app = create_app(ShopConfig(fault_error_burst=1), sleep=lambda _: None)
    client = TestClient(app)
    raw = json.dumps({"d": 0, "o": 999, "s": 0}, separators=(",", ":")).encode("utf-8")
    bad_cursor = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")

    assert client.get("/api/products", params={"cursor": bad_cursor}).status_code == 400
    assert client.get("/api/products").status_code == 503
    assert client.get("/api/products").status_code == 200
