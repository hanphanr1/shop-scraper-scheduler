"""Tests for the pure market snapshot evolution and market clock."""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from demo_shop.market import (
    MAX_MARKET_DAY,
    MAX_PRICE_MINOR,
    MIN_PRICE_MINOR,
    MarketClock,
    ShopProduct,
    market_date,
    snapshot,
)
from shop_scraper.schemas import StockState


def test_market_date_epoch_and_validation() -> None:
    assert market_date(0) == date(2026, 1, 1)
    assert market_date(3) == date(2026, 1, 4)
    assert market_date(31) == date(2026, 2, 1)
    with pytest.raises(ValueError):
        market_date(-1)


def test_snapshot_is_pure_deterministic_and_within_clamps() -> None:
    day0_a = snapshot(seed=20260101, size=60, day=0)
    day3 = snapshot(seed=20260101, size=60, day=3)
    day0_b = snapshot(seed=20260101, size=60, day=0)
    day3_b = snapshot(seed=20260101, size=60, day=3)

    assert day0_a == day0_b
    assert day3 == day3_b
    assert day0_a is not day0_b  # fresh list each call

    for d in (0, 1, 2, 3, 4, 5, 30, 120):
        products = snapshot(seed=20260101, size=60, day=d)
        assert products
        ids = [p.id for p in products]
        assert ids == sorted(ids)
        assert len(ids) == len(set(ids))
        for p in products:
            assert isinstance(p, ShopProduct)
            assert MIN_PRICE_MINOR <= p.price_minor <= MAX_PRICE_MINOR
            assert p.currency == "EUR"
            assert p.url == f"/product/{p.id}"
            if p.stock == StockState.OUT_OF_STOCK:
                assert p.stock_qty == 0
            elif p.stock == StockState.LOW_STOCK:
                assert 1 <= p.stock_qty <= 5
            else:
                assert p.stock == StockState.IN_STOCK
                assert p.stock_qty >= 6


def test_snapshot_price_step_bounds() -> None:
    """Consecutive listed days change price within +-20% (modulo clamping)."""
    prev_map = {p.id: p for p in snapshot(seed=20260101, size=60, day=0)}
    total_pairs = 0
    changed_pairs = 0
    for day in range(1, 15):
        curr_map = {p.id: p for p in snapshot(seed=20260101, size=60, day=day)}
        for pid, curr in curr_map.items():
            prev = prev_map.get(pid)
            if prev is None:
                continue
            total_pairs += 1
            if curr.price_minor != prev.price_minor:
                changed_pairs += 1
                low = max(MIN_PRICE_MINOR, int(prev.price_minor * 0.80) - 1)
                high = min(MAX_PRICE_MINOR, int(prev.price_minor * 1.20) + 1)
                assert low <= curr.price_minor <= high
        prev_map = curr_map
    # Roughly a quarter of product-days change price
    change_ratio = changed_pairs / total_pairs
    assert 0.12 <= change_ratio <= 0.40


def test_default_seed_days_0_to_5_satisfies_ac3_and_demo_events() -> None:
    """AC3: default seed over days 0..5 has every required change kind."""
    days = [{p.id: p for p in snapshot(seed=20260101, size=60, day=d)} for d in range(6)]

    price_up_count = 0
    price_down_10pct_count = 0
    out_of_stock_count = 0
    back_in_stock_count = 0
    newly_listed_count = 0
    delisted_count = 0

    alertable_by_day: dict[int, int] = {}
    delisted_by_day: dict[int, int] = {}

    for d in range(1, 6):
        prev = days[d - 1]
        curr = days[d]
        day_alertable = 0
        day_delisted = 0

        for pid, item in curr.items():
            old = prev.get(pid)
            if old is None:
                newly_listed_count += 1
                continue
            if item.price_minor > old.price_minor:
                price_up_count += 1
            elif item.price_minor < old.price_minor:
                drop_bp = ((old.price_minor - item.price_minor) * 10_000) / old.price_minor
                if drop_bp >= 1000:
                    price_down_10pct_count += 1
                    day_alertable += 1

            was_oos = old.stock == StockState.OUT_OF_STOCK
            now_oos = item.stock == StockState.OUT_OF_STOCK
            if not was_oos and now_oos:
                out_of_stock_count += 1
            elif was_oos and not now_oos:
                back_in_stock_count += 1
                day_alertable += 1

        for pid in prev:
            if pid not in curr:
                delisted_count += 1
                day_delisted += 1

        alertable_by_day[d] = day_alertable
        delisted_by_day[d] = day_delisted

    assert price_up_count >= 1
    assert price_down_10pct_count >= 1
    assert out_of_stock_count >= 1
    assert back_in_stock_count >= 1
    assert newly_listed_count >= 1
    assert delisted_count >= 1

    # Demo scenario (AC24) expects alerts on day 1, >=2 alerts on day 4, and a removal on day 5
    assert alertable_by_day[1] >= 1
    assert alertable_by_day[4] >= 2
    assert delisted_by_day[5] >= 1


@pytest.mark.parametrize(("seed", "size", "day"), [(-1, 10, 0), (0, 0, 0), (0, 10, -1)])
def test_snapshot_rejects_invalid_args(seed: int, size: int, day: int) -> None:
    with pytest.raises(ValueError):
        snapshot(seed=seed, size=size, day=day)


def test_market_clock_fixed_mode() -> None:
    clock = MarketClock(mode="fixed", initial_day=2, day_seconds=60)
    assert clock.current_day() == 2
    assert clock.current_date() == date(2026, 1, 3)

    clock.set_day(5)
    assert clock.current_day() == 5
    assert clock.current_date() == date(2026, 1, 6)

    with pytest.raises(ValueError):
        clock.set_day(-1)


def test_market_clock_wall_mode_with_injected_time() -> None:
    now = 100.0

    def fake_monotonic() -> float:
        return now

    clock = MarketClock(
        mode="wall",
        initial_day=0,
        day_seconds=30,
        monotonic=fake_monotonic,
    )
    assert clock.current_day() == 0

    now = 129.9
    assert clock.current_day() == 0

    now = 130.0
    assert clock.current_day() == 1
    assert clock.current_date() == date(2026, 1, 2)

    now = 195.0
    assert clock.current_day() == 3

    # set_day rebases the wall clock cleanly
    clock.set_day(10)
    assert clock.current_day() == 10
    now = 225.0
    assert clock.current_day() == 11


def test_market_clock_rejects_invalid_init() -> None:
    with pytest.raises(ValueError):
        MarketClock(initial_day=-1)
    with pytest.raises(ValueError):
        MarketClock(initial_day=MAX_MARKET_DAY + 1)
    with pytest.raises(ValueError):
        MarketClock(day_seconds=0)


def test_supported_day_boundary_is_consistent_across_market_and_wall_clock() -> None:
    assert market_date(MAX_MARKET_DAY) == date(2026, 1, 1) + timedelta(days=MAX_MARKET_DAY)
    with pytest.raises(ValueError):
        market_date(MAX_MARKET_DAY + 1)
    with pytest.raises(ValueError):
        snapshot(seed=20260101, size=10, day=MAX_MARKET_DAY + 1)

    now = 0.0

    def fake_monotonic() -> float:
        return now

    clock = MarketClock(
        mode="wall",
        initial_day=MAX_MARKET_DAY - 1,
        day_seconds=60,
        monotonic=fake_monotonic,
    )
    assert clock.current_day() == MAX_MARKET_DAY - 1

    now = 60.0
    assert clock.current_day() == MAX_MARKET_DAY

    # Advancing far past the boundary clamps at MAX_MARKET_DAY
    now = 60.0 * 500
    assert clock.current_day() == MAX_MARKET_DAY
    assert clock.current_date() == market_date(MAX_MARKET_DAY)

    with pytest.raises(ValueError):
        clock.set_day(MAX_MARKET_DAY + 1)
