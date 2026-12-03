"""Tests for observation ingest, product upsert, reject persistence, and idempotency."""

from __future__ import annotations

from datetime import date

from sqlalchemy import func, select
from sqlalchemy.orm import Session
from tests.storage.builders import make_record, make_reject, make_run

from shop_scraper.clock import FixedClock
from shop_scraper.db.models import Observation, Product, Reject
from shop_scraper.schemas import RejectReason, StockState
from shop_scraper.storage.ingest import IngestStats, store_records


def test_store_records_inserts_products_observations_and_rejects(
    session: Session,
    fixed_clock: FixedClock,
) -> None:
    day0 = date(2026, 1, 1)
    run = make_run(session, clock=fixed_clock)
    records = [
        make_record(
            "P0001",
            title="Trailhead Merino Beanie",
            brand="Northwind Gear",
            price_minor=1999,
            currency="EUR",
            stock=StockState.IN_STOCK,
        ),
        make_record(
            "P0002",
            title="Alpine Fleece Gloves",
            brand="Bluefern Supply",
            price_minor=3450,
            currency="EUR",
            stock=StockState.LOW_STOCK,
        ),
    ]
    rejects = [
        make_reject(
            product_id="P0003",
            reason=RejectReason.MISSING_PRICE,
            detail="no price element",
            raw='{"product_id":"P0003"}',
        ),
        make_reject(
            product_id=None,
            reason=RejectReason.MISSING_ID,
            detail="missing data-product-id",
            raw="{}",
        ),
    ]

    stats = store_records(session, run, day0, records, rejects, fixed_clock)

    assert isinstance(stats, IngestStats)
    assert len(stats.inserted_ids) == 2
    assert stats.seen_product_ids == frozenset({"P0001", "P0002"})
    assert stats.rejects_count == 2
    assert run.obs_day == day0

    p1 = session.get(Product, "P0001")
    assert p1 is not None
    assert p1.title == "Trailhead Merino Beanie"
    assert p1.brand == "Northwind Gear"
    assert p1.url == "http://127.0.0.1:8611/product/P0001"
    assert p1.currency == "EUR"
    assert p1.first_seen_day == day0
    assert p1.last_seen_day == day0
    assert p1.active is True
    assert p1.latest_price_minor == 1999
    assert p1.latest_stock == StockState.IN_STOCK.value

    obs_rows = list(session.scalars(select(Observation).order_by(Observation.id)))
    assert [o.id for o in obs_rows] == list(stats.inserted_ids)
    assert [o.product_id for o in obs_rows] == ["P0001", "P0002"]
    assert all(o.run_id == run.id for o in obs_rows)
    assert all(o.obs_day == day0 for o in obs_rows)

    rej_rows = list(session.scalars(select(Reject).order_by(Reject.id)))
    assert len(rej_rows) == 2
    assert rej_rows[0].product_id == "P0003"
    assert rej_rows[0].reason == RejectReason.MISSING_PRICE.value
    assert rej_rows[1].product_id is None
    assert rej_rows[1].reason == RejectReason.MISSING_ID.value


def test_store_records_updates_existing_product_on_newer_day(
    session: Session,
    fixed_clock: FixedClock,
) -> None:
    day0 = date(2026, 1, 1)
    day1 = date(2026, 1, 2)

    run0 = make_run(session, clock=fixed_clock)
    store_records(
        session,
        run0,
        day0,
        [make_record("P0001", title="Original Title", price_minor=1999, stock=StockState.IN_STOCK)],
        [],
        fixed_clock,
    )

    run1 = make_run(session, clock=fixed_clock)
    stats1 = store_records(
        session,
        run1,
        day1,
        [
            make_record(
                "P0001",
                title="Updated Title",
                brand="Cedarline Co",
                price_minor=1599,
                stock=StockState.OUT_OF_STOCK,
            )
        ],
        [],
        fixed_clock,
    )

    assert len(stats1.inserted_ids) == 1
    p1 = session.get(Product, "P0001")
    assert p1 is not None
    assert p1.first_seen_day == day0
    assert p1.last_seen_day == day1
    assert p1.title == "Updated Title"
    assert p1.brand == "Cedarline Co"
    assert p1.latest_price_minor == 1599
    assert p1.latest_stock == StockState.OUT_OF_STOCK.value


def test_store_records_handles_empty_inputs_and_in_batch_duplicates(
    session: Session,
    fixed_clock: FixedClock,
) -> None:
    day0 = date(2026, 1, 1)
    run0 = make_run(session, clock=fixed_clock)
    empty_stats = store_records(session, run0, day0, [], [], fixed_clock)
    assert empty_stats == IngestStats(
        inserted_ids=(),
        seen_product_ids=frozenset(),
        rejects_count=0,
    )
    assert run0.obs_day == day0

    run1 = make_run(session, clock=fixed_clock)
    dup_stats = store_records(
        session,
        run1,
        day0,
        [
            make_record("P0001", price_minor=1999),
            make_record("P0001", price_minor=2500),
        ],
        [],
        fixed_clock,
    )
    assert len(dup_stats.inserted_ids) == 1
    assert dup_stats.seen_product_ids == frozenset({"P0001"})
    obs = session.scalars(select(Observation)).one()
    assert obs.price_minor == 1999
    assert session.scalar(select(func.count(Product.product_id))) == 1


def test_store_records_out_of_order_earlier_day_preserves_latest_fields(
    session: Session,
    fixed_clock: FixedClock,
) -> None:
    day2 = date(2026, 1, 3)
    day0 = date(2026, 1, 1)

    run_new = make_run(session, clock=fixed_clock)
    store_records(
        session,
        run_new,
        day2,
        [make_record("P0001", title="Day 2 Title", price_minor=2500, stock=StockState.LOW_STOCK)],
        [],
        fixed_clock,
    )

    run_old = make_run(session, clock=fixed_clock)
    stats_old = store_records(
        session,
        run_old,
        day0,
        [make_record("P0001", title="Day 0 Title", price_minor=1800, stock=StockState.IN_STOCK)],
        [],
        fixed_clock,
    )

    assert len(stats_old.inserted_ids) == 1
    p1 = session.get(Product, "P0001")
    assert p1 is not None
    assert p1.first_seen_day == day0
    assert p1.last_seen_day == day2
    assert p1.title == "Day 2 Title"
    assert p1.latest_price_minor == 2500
    assert p1.latest_stock == StockState.LOW_STOCK.value
