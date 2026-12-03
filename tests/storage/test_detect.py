"""Tests for change detection rules, basis-point rounding, removals, and re-listings."""

from __future__ import annotations

from datetime import date

import pytest
from sqlalchemy.orm import Session
from tests.storage.builders import make_record, make_run

from shop_scraper.clock import FixedClock
from shop_scraper.db.models import Product
from shop_scraper.schemas import ChangeKind, StockState
from shop_scraper.storage.detect import compute_pct_change_bp, detect_changes
from shop_scraper.storage.ingest import store_records


@pytest.mark.parametrize(
    ("old_price", "new_price", "expected_bp"),
    [
        (1000, 1000, 0),
        (1000, 1100, 1000),
        (1000, 900, -1000),
        (1000, 2000, 10000),
        (2000, 1000, -5000),
        # Exact .5 halves round away from zero (ROUND_HALF_UP)
        (800, 801, 13),
        (800, 799, -13),
        (20000, 20001, 1),
        (20000, 19999, -1),
        # Just below .5 rounds toward zero
        (20001, 20002, 0),
        (20001, 20000, 0),
        # Repeating thirds
        (3, 4, 3333),
        (3, 5, 6667),
        (3, 2, -3333),
        (3, 1, -6667),
        # Realistic EUR minor-unit price changes
        (1999, 1699, -1501),
        (1999, 2299, 1501),
        (1_000_000_000, 900_000_000, -1000),
    ],
)
def test_compute_pct_change_bp_rounding_table(
    old_price: int,
    new_price: int,
    expected_bp: int,
) -> None:
    assert compute_pct_change_bp(old_price, new_price) == expected_bp


@pytest.mark.parametrize("bad_old_price", [0, -1, -500])
def test_compute_pct_change_bp_rejects_non_positive_old_price(bad_old_price: int) -> None:
    with pytest.raises(ValueError, match="old_price_minor must be positive"):
        compute_pct_change_bp(bad_old_price, 1000)


def test_detect_changes_new_product_on_first_observation(
    session: Session,
    fixed_clock: FixedClock,
) -> None:
    day0 = date(2026, 1, 1)
    run0 = make_run(session, clock=fixed_clock)
    stats0 = store_records(
        session,
        run0,
        day0,
        [
            make_record("P0001", price_minor=1999, stock=StockState.IN_STOCK),
            make_record("P0002", price_minor=3450, stock=StockState.OUT_OF_STOCK),
        ],
        [],
        fixed_clock,
    )

    changes = detect_changes(session, run0, stats0.inserted_ids, complete=True, clock=fixed_clock)

    assert len(changes) == 2
    by_pid = {c.product_id: c for c in changes}
    assert by_pid["P0001"].kind == ChangeKind.NEW_PRODUCT.value
    assert by_pid["P0001"].obs_day == day0
    assert by_pid["P0001"].old_price_minor is None
    assert by_pid["P0001"].new_price_minor == 1999
    assert by_pid["P0001"].pct_change_bp is None
    assert by_pid["P0001"].old_stock is None
    assert by_pid["P0001"].new_stock == StockState.IN_STOCK.value

    assert by_pid["P0002"].kind == ChangeKind.NEW_PRODUCT.value
    assert by_pid["P0002"].new_price_minor == 3450
    assert by_pid["P0002"].new_stock == StockState.OUT_OF_STOCK.value


def test_detect_changes_price_up_price_down_and_unchanged(
    session: Session,
    fixed_clock: FixedClock,
) -> None:
    day0 = date(2026, 1, 1)
    day1 = date(2026, 1, 2)

    run0 = make_run(session, clock=fixed_clock)
    stats0 = store_records(
        session,
        run0,
        day0,
        [
            make_record("P0001", price_minor=1999, stock=StockState.IN_STOCK),
            make_record("P0002", price_minor=800, stock=StockState.IN_STOCK),
            make_record("P0003", price_minor=2500, stock=StockState.IN_STOCK),
        ],
        [],
        fixed_clock,
    )
    detect_changes(session, run0, stats0.inserted_ids, complete=True, clock=fixed_clock)

    run1 = make_run(session, clock=fixed_clock)
    stats1 = store_records(
        session,
        run1,
        day1,
        [
            make_record("P0001", price_minor=1699, stock=StockState.IN_STOCK),
            make_record("P0002", price_minor=801, stock=StockState.IN_STOCK),
            make_record("P0003", price_minor=2500, stock=StockState.IN_STOCK),
        ],
        [],
        fixed_clock,
    )
    changes = detect_changes(session, run1, stats1.inserted_ids, complete=True, clock=fixed_clock)

    assert len(changes) == 2
    by_pid = {c.product_id: c for c in changes}

    drop = by_pid["P0001"]
    assert drop.kind == ChangeKind.PRICE_DOWN.value
    assert drop.obs_day == day1
    assert drop.old_price_minor == 1999
    assert drop.new_price_minor == 1699
    assert drop.pct_change_bp == -1501
    assert drop.old_stock is None
    assert drop.new_stock is None

    rise = by_pid["P0002"]
    assert rise.kind == ChangeKind.PRICE_UP.value
    assert rise.old_price_minor == 800
    assert rise.new_price_minor == 801
    assert rise.pct_change_bp == 13

    p1 = session.get(Product, "P0001")
    assert p1 is not None
    assert p1.latest_price_minor == 1699
    assert p1.last_seen_day == day1
    assert p1.active is True
